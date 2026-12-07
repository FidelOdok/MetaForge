"""``python -m metaforge.mcp`` — standalone MCP server entrypoint (MET-337).

Boots the unified MCP server (every enabled adapter under one process)
on the chosen transport. Three modes today:

* ``--transport stdio`` (default) — line-delimited JSON-RPC on
  stdin/stdout. The Claude Code default. Writes a ``ready`` log line
  to stderr on launch so subprocess harnesses (MET-340) have a
  deterministic readiness signal.
* ``--transport http`` — minimal FastAPI on ``127.0.0.1`` (configurable
  ``--host``). ``POST /mcp`` accepts a JSON-RPC request body and
  returns the response as JSON.
* ``--transport sse`` — same FastAPI app plus a streaming
  ``GET /mcp/sse`` endpoint that emits each tool-call response as a
  server-sent event. Suitable for Codex / generic harnesses that
  expect SSE.

API-key auth is wired in MET-338 (next ticket); not in scope here.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shlex
import sys
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Mapping
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import structlog

if TYPE_CHECKING:
    from twin_core.api import InMemoryTwinAPI
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)

from mcp_core.auth import AUTH_DENIED, AuthPosture, redact, verify_api_key
from mcp_core.context import HEADER_SESSION
from mcp_core.elicitation import (
    ElicitAction,
    ElicitResult,
    cancelled_notification,
    result_from_payload,
)
from mcp_core.guardrails import Caller
from mcp_core.protocol import AUTH_DENIED as AUTH_DENIED_CODE
from mcp_core.protocol_versions import (
    HEADER_MISMATCH,
    PROTOCOL_VERSION_HEADER,
    UNSUPPORTED_PROTOCOL_VERSION,
    header_mismatch,
    is_modern,
    is_subscription_listen,
    modern_header_problem,
    modern_status,
    request_protocol_version,
    subscription_ack,
)
from mcp_core.service_auth import HEADER_SERVICE_KEY, ServiceRunVerifier
from metaforge.mcp.http_elicitation import (
    ElicitationHub,
    HttpElicitor,
    HttpNotifier,
    is_jsonrpc_response,
    session_uuid,
)
from metaforge.mcp.oauth import OAuthError, OAuthProvider
from metaforge.mcp.origin import OriginPolicy
from metaforge.mcp.server import UnifiedMcpServer, build_unified_server
from metaforge.version import package_version
from observability.metrics import collector_for

logger = structlog.get_logger("metaforge.mcp")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m metaforge.mcp",
        description="MetaForge unified MCP server — stdio + HTTP/SSE transports.",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "http", "sse"),
        default="stdio",
        help="Transport to bind to (default: stdio).",
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help=f"Bind host for http/sse transports (default: {DEFAULT_HOST}).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"Bind port for http/sse transports (default: {DEFAULT_PORT}).",
    )
    parser.add_argument(
        "--adapters",
        default=None,
        help=(
            "Comma-separated adapter id allow-list "
            "(e.g. ``cadquery,calculix``). Default: every enabled adapter."
        ),
    )
    parser.add_argument(
        "--profile",
        default=None,
        help=(
            "Serve only one tool profile (core, mechanical, mechanical_product, "
            "simulation, electronics, robotics, client_run), or 'all' for "
            "every tool (FORGE-588). Every client caps how many tools it "
            "carries, and most drop the overflow without saying so, which "
            "leaves the model behaving as though the missing capability does "
            "not exist. A profile keeps the set inside that cap on purpose. "
            "Default: every registered tool (FORGE-339)."
        ),
    )
    parser.add_argument(
        "--allow-twin-mutations",
        action="store_true",
        default=False,
        help=(
            "Permit mutating Cypher (CREATE / MERGE / SET / DELETE) through "
            "``twin.query_cypher`` so work-products can be created and the "
            "digital thread built over MCP (MET-488). Off by default; every "
            "mutating call is audit-logged. Do NOT enable on a publicly "
            "reachable endpoint without API-key auth."
        ),
    )
    parser.add_argument(
        "--capture-sessions",
        action="store_true",
        default=False,
        help=(
            "Record every tool call as an action event in an agent session "
            "so MCP/CLI work shows up in /sessions with no client cooperation "
            "(MET-496). Requires a DATABASE_URL-backed session store; degrades "
            "to a no-op without one."
        ),
    )
    parser.add_argument(
        "--reload",
        action="store_true",
        default=False,
        help=(
            "Development: restart the server whenever a Python file in the "
            "source tree changes, so an edit is live without a rebuild or "
            "deploy. Also set by METAFORGE_MCP_RELOAD=1. Never use in "
            "production."
        ),
    )
    parser.add_argument(
        "--no-knowledge",
        action="store_true",
        default=False,
        help=(
            "Development: do not start the knowledge store (LightRAG over "
            "pgvector), which is most of the start-up time (minutes on a slow "
            "disk), so a --reload restart takes seconds. knowledge.* tools are "
            "then absent. Also set by METAFORGE_MCP_SKIP_KNOWLEDGE=1."
        ),
    )
    return parser.parse_args(argv)


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


#: Source packages a ``--reload`` server watches. Relative to the repository
#: root (the parent of the ``metaforge`` package); missing ones are skipped.
RELOAD_WATCH_PACKAGES = (
    "metaforge",
    "mcp_core",
    "tool_registry",
    "api_gateway",
    "shared",
    "observability",
    "twin_core",
    "orchestrator",
    "digital_twin",
    "skill_registry",
    "domain_agents",
)


def _reload_watch_paths() -> list[str]:
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return [
        os.path.join(root, pkg)
        for pkg in RELOAD_WATCH_PACKAGES
        if os.path.isdir(os.path.join(root, pkg))
    ]


def _without_reload_flag(argv: list[str]) -> list[str]:
    return [a for a in argv if a != "--reload"]


def _run_with_reload(argv: list[str]) -> int:
    """Supervise the server, restarting it when the source changes.

    The server runs its bootstrap and uvicorn in one event loop (MET-477), so
    uvicorn's own reloader, which imports an app factory, cannot supervise
    it. ``watchfiles`` restarts the whole process instead: slower than an
    in-place reload, but it re-runs the real bootstrap, so what is served is
    exactly what a fresh start would serve.
    """
    from watchfiles import PythonFilter, run_process

    paths = _reload_watch_paths()
    logger.info("mcp_reload_watching", paths=[os.path.basename(p) for p in paths])
    # The child must not supervise in turn, and reports that it reloads.
    os.environ["METAFORGE_MCP_RELOAD_CHILD"] = "1"
    # A command, not a function: the server runs as ``python -m``, so its
    # module is ``__main__`` and a function target cannot be found by the
    # child that ``multiprocessing`` spawns.
    command = shlex.join([sys.executable, "-m", "metaforge.mcp", *_without_reload_flag(argv)])
    run_process(
        *paths,
        target=command,
        target_type="command",
        watch_filter=PythonFilter(),
        callback=lambda changes: logger.info(
            "mcp_reload_restarting",
            changed=sorted({os.path.relpath(path) for _, path in changes})[:10],
        ),
    )
    return 0


def _adapter_ids_from_args(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    return [a.strip() for a in raw.split(",") if a.strip()]


# ---------------------------------------------------------------------------
# Stdio transport
# ---------------------------------------------------------------------------


def _auth_error_response(request_id: str, reason: str) -> str:
    """JSON-RPC error envelope for an auth failure."""
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {
                # FORGE-388: the shared table, not a literal. -32002 is
                # the spec's "Resource not found"; a rejected credential
                # is AUTH_DENIED.
                "code": AUTH_DENIED_CODE,
                "message": "Authentication failed",
                "data": {"error_type": AUTH_DENIED, "reason": reason},
            },
        }
    )


def _stdio_auth_check() -> tuple[bool, str]:
    """Enforce API-key auth at stdio launch (MET-338).

    Returns ``(ok, reason)``. ``ok=False`` means the caller should
    write a single ``auth_error`` JSON-RPC message and exit.
    """
    expected = os.environ.get("METAFORGE_MCP_API_KEY") or ""
    if not expected:
        return True, "open_mode"
    provided = os.environ.get("METAFORGE_MCP_CLIENT_KEY") or ""
    result = verify_api_key(provided, expected)
    if not result.ok:
        logger.warning(
            "mcp_auth_denied",
            transport="stdio",
            reason=result.reason,
            redacted=result.redacted or redact(provided),
        )
        return False, result.reason
    logger.info("mcp_auth_ok", transport="stdio", redacted=result.redacted)
    return True, "match"


# MET-450: default stdio readline cap. 16 MiB is generous for text
# ingest (real payloads run 10-500 KB; PDFs ride in via filesystem
# paths, not inline bytes). Bumped from the asyncio default of 64 KiB
# which crashed the loop mid-readline on any real datasheet ingest.
_DEFAULT_STDIO_MAX_LINE_BYTES = 16 * 1024 * 1024


def _stdio_max_line_bytes() -> int:
    """Return the asyncio StreamReader ``limit`` for stdio reads (MET-450).

    Reads ``METAFORGE_MCP_MAX_LINE_BYTES`` from env to let ops cap or
    raise the ceiling without code changes; falls back to 16 MiB. A
    non-positive / unparseable value falls back to the default so a
    misconfigured env can't deadlock the stdio loop with a 0-byte cap.
    """
    import os

    raw = os.environ.get("METAFORGE_MCP_MAX_LINE_BYTES", "").strip()
    if not raw:
        return _DEFAULT_STDIO_MAX_LINE_BYTES
    try:
        value = int(raw)
    except ValueError:
        logger.warning(
            "mcp_stdio_max_line_bytes_invalid",
            value=raw,
            fallback=_DEFAULT_STDIO_MAX_LINE_BYTES,
        )
        return _DEFAULT_STDIO_MAX_LINE_BYTES
    if value <= 0:
        logger.warning(
            "mcp_stdio_max_line_bytes_non_positive",
            value=value,
            fallback=_DEFAULT_STDIO_MAX_LINE_BYTES,
        )
        return _DEFAULT_STDIO_MAX_LINE_BYTES
    return value


class StdioElicitor:
    """Ask the connected client a question over stdio (FORGE-360).

    stdio is a single duplex pipe, so a server-to-client request is just a
    JSON-RPC request written to stdout with an id, and the answer is
    whichever inbound line carries that id. The read loop routes it here;
    this class only owns the correlation and the wait.

    A client that never answers is not a refusal. The timeout resolves to
    ``cancel``, which :func:`mcp_core.elicitation.elicitation_gate` maps to
    ``TIMED_OUT`` -- so the agent is told nobody looked, rather than that a
    reviewer said no.
    """

    def __init__(
        self,
        write: Callable[[str], None],
        *,
        timeout_seconds: float = 180.0,
    ) -> None:
        self._write = write
        self._timeout = timeout_seconds
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        #: Questions withdrawn (FORGE-472), so a late answer is ignored.
        self._ended: set[str] = set()
        #: FORGE-780: a durable hold's question keeps where its late answer goes.
        self._late_sinks: dict[str, Any] = {}
        self._next = 0

    def resolve(self, message_id: str, payload: dict[str, Any]) -> bool:
        """Hand an inbound response to whoever is waiting for it.

        Returns False when nothing is waiting, so the caller can treat the
        line as an ordinary request rather than dropping it silently. A late
        answer to a withdrawn question (FORGE-472) is consumed and ignored.
        """
        future = self._pending.pop(message_id, None)
        if future is None or future.done():
            if message_id in self._ended:
                sink = self._late_sinks.pop(message_id, None)
                if sink is not None:
                    # FORGE-780: the answer decides the durable approval record.
                    logger.info("mcp_elicitation_late_answer_to_record", message_id=message_id)
                    sink(result_from_payload(payload))
                    return True
                logger.warning("mcp_elicitation_late_response_ignored", message_id=message_id)
                return True
            return False
        self._late_sinks.pop(message_id, None)
        future.set_result(payload)
        return True

    async def __call__(self, message: str, requested_schema: dict[str, Any]) -> ElicitResult:
        self._next += 1
        message_id = f"elicit-{self._next}"
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[message_id] = future
        from mcp_core.elicitation import current_late_answer_sink

        sink = current_late_answer_sink()
        if sink is not None:
            if len(self._late_sinks) > 256:
                self._late_sinks.clear()
            self._late_sinks[message_id] = sink
        self._write(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": message_id,
                    "method": "elicitation/create",
                    "params": {"message": message, "requestedSchema": requested_schema},
                }
            )
        )
        from mcp_core.elicitation import current_prompt_lifetime

        # A prompt kept open past its call waits as long as its approval lives.
        timeout = current_prompt_lifetime() or self._timeout
        try:
            payload = await asyncio.wait_for(future, timeout=timeout)
        except TimeoutError:
            self._pending.pop(message_id, None)
            logger.warning("mcp_elicitation_timeout", message_id=message_id)
            self._withdraw(message_id, "approval request timed out")
            return ElicitResult(ElicitAction.CANCEL)
        except asyncio.CancelledError as exc:
            self._pending.pop(message_id, None)
            reason = str(exc.args[0]) if exc.args and exc.args[0] else "approval window ended"
            self._withdraw(message_id, reason)
            raise

        # FORGE-423: shared with the HTTP elicitor. The three defaults here
        # are the easy part to get wrong, and getting them wrong on one
        # transport and not the other is worse than getting them wrong on
        # both.
        return result_from_payload(payload)

    def _withdraw(self, message_id: str, reason: str) -> None:
        """Take the question down on the client (FORGE-472)."""
        if len(self._ended) > 256:
            self._ended.clear()
        self._ended.add(message_id)
        self._write(json.dumps(cancelled_notification(message_id, reason)))
        logger.info("mcp_elicitation_withdrawn", message_id=message_id, reason=reason)


def _is_response(raw: str) -> tuple[bool, str, dict[str, Any]]:
    """Is this inbound line an answer to something *we* asked?

    A JSON-RPC response carries an id and a result/error and no method. The
    stdio loop treated every line as a request, which was correct while the
    traffic was one-directional and becomes a silent misroute the moment it
    is not: our own answer would have been dispatched as a method call and
    come back as "Unknown method: None".

    Anything unparseable is reported as "not a response" so it still reaches
    ``handle_request``, which already turns it into a proper parse error.
    """
    try:
        msg = json.loads(raw)
    except (ValueError, TypeError):
        return False, "", {}
    if not isinstance(msg, dict) or "method" in msg:
        return False, "", {}
    if "result" not in msg and "error" not in msg:
        return False, "", {}
    message_id = msg.get("id")
    if not isinstance(message_id, str):
        return False, "", {}
    return True, message_id, msg


async def run_stdio(server: UnifiedMcpServer) -> None:
    """Read line-delimited JSON-RPC requests from stdin; reply on stdout.

    Mirrors the per-adapter pattern in
    ``tool_registry.mcp_server.server.McpToolServer.start_stdio`` so
    transport semantics stay consistent across the codebase.

    MET-338: API-key auth happens once at launch — stdio is a single
    persistent channel from one client, so checking the env-supplied
    key at startup matches the spec ("require key in env at spawn
    time"). Mismatch emits a single auth_error response on stdout
    and the process exits, mirroring the contract MCP harnesses
    expect on rejection.
    """
    ok, reason = _stdio_auth_check()
    if not ok:
        sys.stdout.write(_auth_error_response("auth", reason) + "\n")
        sys.stdout.flush()
        return
    # FORGE-332: the check above already knows whether a key was in force
    # (`reason == "open_mode"` means there was none). Tell the server, so
    # health/check can say so too -- stdio launched from a plugin manifest
    # is the commonest way to end up in open mode without deciding to.
    server.declare_auth_posture(
        AuthPosture(api_key=reason != "open_mode", oauth=False, transport="stdio")
    )
    # FORGE-387: stdio is a subprocess this user launched on their own
    # machine, so it really is them. Declared rather than defaulted, now
    # that the default is the conservative one.
    server.declare_caller(Caller.LOCAL)

    # MET-387: stdio installs the call context from env vars at boot —
    # one stdio process = one harness session, so a single context
    # applies to every subsequent request on this stream.
    from mcp_core.context import context_from_env, set_context

    set_context(context_from_env())

    logger.info(
        "mcp_stdio_ready",
        adapter_count=len(server.adapters),
        tool_count=len(server.tool_ids),
    )
    # MET-340 looks for this exact line on stderr to know the
    # subprocess is alive before it pushes the first request.
    print("metaforge-mcp ready", file=sys.stderr, flush=True)

    loop = asyncio.get_event_loop()
    # MET-450: ``asyncio.StreamReader``'s default ``limit`` is 64 KiB
    # (``2**16``). A single ``knowledge.ingest`` JSON-RPC request line
    # easily exceeds that — the ESP32-WROOM-32 fixture is ~61 KB, real
    # datasheet payloads run 10-500 KB. Default behaviour was a hard
    # ``ValueError`` mid-``readline()`` that killed the stdio loop with
    # no JSON-RPC response, collapsing the SSH-piped harness. Bump to
    # 16 MiB by default; ``METAFORGE_MCP_MAX_LINE_BYTES`` lets ops
    # tighten or loosen the cap without code changes.
    max_line_bytes = _stdio_max_line_bytes()
    reader = asyncio.StreamReader(limit=max_line_bytes)
    transport, _ = await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin
    )
    # FORGE-360: stdout now has two writers -- replies to the client's
    # requests, and our own elicitation requests -- so framing needs a lock.
    # Interleaved partial lines would corrupt the stream for both.
    write_lock = asyncio.Lock()

    async def write_line(text: str) -> None:
        async with write_lock:
            sys.stdout.write(text + "\n")
            sys.stdout.flush()

    pending_writes: set[asyncio.Task[None]] = set()

    def write_soon(text: str) -> None:
        task = asyncio.ensure_future(write_line(text))
        pending_writes.add(task)
        task.add_done_callback(pending_writes.discard)

    elicitor = StdioElicitor(write_soon)
    server.attach_elicitor(elicitor)
    server.attach_notifier(_StdioNotifier(write_soon))

    in_flight: set[asyncio.Task[None]] = set()

    async def dispatch(raw: str) -> None:
        response = await server.handle_request(raw)
        # FORGE-603: a subscription is acknowledged before it is closed.
        try:
            message = json.loads(raw)
        except ValueError:
            message = None
        if is_subscription_listen(message) and '"result"' in response:
            await write_line(json.dumps(subscription_ack(message["id"])))
        # JSON-RPC notifications return an empty body — writing a
        # blank line breaks the client's JSON line framing.
        if response:
            await write_line(response)

    try:
        while True:
            line = await reader.readline()
            if not line:
                break
            raw = line.decode("utf-8").strip()
            if not raw:
                continue
            # Our own answer, not a new request. Before elicitation the
            # stream was one-directional and this could not happen.
            is_response, message_id, payload = _is_response(raw)
            if is_response and elicitor.resolve(message_id, payload):
                continue
            # Dispatched as a task rather than awaited. A call held for
            # approval waits on an elicitation response that arrives on
            # *this* stream: awaiting it here means never reading the line
            # that would release it, which is a deadlock rather than a
            # slow approval.
            task = asyncio.ensure_future(dispatch(raw))
            in_flight.add(task)
            task.add_done_callback(in_flight.discard)
    except asyncio.CancelledError:
        pass
    finally:
        # Let anything mid-flight finish writing before the pipe closes,
        # so a client does not see a truncated reply on shutdown.
        if in_flight:
            await asyncio.gather(*in_flight, return_exceptions=True)
        if pending_writes:
            await asyncio.gather(*pending_writes, return_exceptions=True)
        transport.close()
        logger.info("mcp_stdio_stopped")


# ---------------------------------------------------------------------------
# HTTP / SSE transport
# ---------------------------------------------------------------------------


#: The session header the Streamable HTTP transport defines. Distinct from
#: MetaForge's own ``X-MetaForge-Session``: that one is ours and a client has
#: to be told about it, this one every spec-compliant client already sends
#: back once the server has issued it.
MCP_SESSION_HEADER = "Mcp-Session-Id"


def _is_initialize(raw_body: bytes) -> bool:
    """Whether this POST body is the ``initialize`` request.

    Unparseable bodies answer False: ``handle_request`` turns them into a
    proper JSON-RPC parse error, and minting a session for a request that
    was never valid would leave a binding nothing will ever claim.
    """
    try:
        message = json.loads(raw_body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return False
    return isinstance(message, dict) and message.get("method") == "initialize"


#: How many issued session ids an HTTP server remembers (see build_http_app).
MAX_ISSUED_SESSIONS = 10_000


def _unknown_session(
    session_id: str | None,
    raw_body: bytes,
    inbound: Any,
    issued: Mapping[str, None],
) -> bool:
    """Whether a request names a session this process never issued.

    Only for a request that carries ``Mcp-Session-Id`` and is not itself an
    ``initialize``. A handshake-free (2026-07-28) request never initialises,
    so its session is never ours to know and it is always served.
    """
    if session_id is None or _is_initialize(raw_body) or session_id in issued:
        return False
    if isinstance(inbound, dict) and is_modern(request_protocol_version(inbound.get("params"))):
        return False
    return True


def _session_for_request(headers: dict[str, str], raw_body: bytes) -> str | None:
    """The session id this request belongs to, minting one at initialize.

    Returns None when there is nothing to do -- a non-initialize request
    from a client that is not carrying a session. That client keeps the old
    behaviour (a fresh context per call, and ``session.start`` telling it so)
    rather than being handed a session it never asked for and will not echo.
    """
    folded = {k.lower(): v for k, v in headers.items()}
    existing = folded.get(MCP_SESSION_HEADER.lower())
    if existing:
        # Already in a session. Only accept a well-formed one: our context
        # keys bindings by UUID, and a value we cannot parse would silently
        # become "no session" one layer down.
        try:
            UUID(existing)
        except ValueError:
            logger.warning("mcp_session_header_unparseable", value=existing[:64])
            return None
        return existing
    if _is_initialize(raw_body):
        return str(uuid4())
    return None


def _has_progress_token(payload: dict[str, Any]) -> bool:
    """Whether a request asked for progress (``params._meta.progressToken``)."""
    params = payload.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    return isinstance(meta, dict) and meta.get("progressToken") is not None


class _StdioNotifier:
    """Notifications for the stdio client (FORGE-465). stdout always reaches it."""

    def __init__(self, write: Callable[[str], None]) -> None:
        self._write = write

    def available(self) -> bool:
        return True

    def send(self, message: dict[str, Any]) -> bool:
        self._write(json.dumps(message))
        return True


def _accepts_event_stream(accept: str | None) -> bool:
    """Whether the client said it can read an SSE response (FORGE-464).

    Explicit only. ``*/*`` is what a client sends when it has not thought
    about it, and answering that with a stream would hand a plain JSON
    client something it cannot parse.
    """
    if not accept:
        return False
    return any(
        part.split(";", 1)[0].strip().lower() == "text/event-stream" for part in accept.split(",")
    )


def build_http_app(
    server: UnifiedMcpServer,
    *,
    enable_sse: bool,
    api_key: str | None = None,
    oauth: OAuthProvider | None = None,
    service_key: str | None = None,
    service_verifier: ServiceRunVerifier | None = None,
    login: Any = None,
) -> Any:
    """Construct a FastAPI app exposing the unified server.

    Defined as a function (not module-level) so callers can build a
    fresh app per test without binding a port. Lazy imports keep the
    stdio path free of FastAPI cost when running as a Claude Code
    subprocess.

    MET-338: when ``api_key`` is non-empty, every request to
    ``/mcp`` and ``/mcp/sse`` must carry ``Authorization: Bearer <key>``.
    ``/health`` is exempt — readiness checks must work without
    credentials so orchestrators can probe the server.

    MET-480: when ``oauth`` is provided, the app also serves an OAuth 2.1
    + PKCE authorization server (``/.well-known/*``, ``/register``,
    ``/authorize``, ``/token``) and ``/mcp`` accepts a valid OAuth bearer
    token **or** the static key. This is what the claude.ai web connector
    requires — it cannot send a static bearer header.

    FORGE-332: whichever of those two is live, the server is told, so
    ``health/check`` reports the auth mode instead of leaving
    /metaforge:doctor to guess. Open mode is what an unset
    ``METAFORGE_MCP_API_KEY`` gives you, so it is the state most likely to
    be in force without anyone having chosen it.
    """
    identifies = bool(oauth and oauth.config.verified_identity)
    server.declare_auth_posture(
        AuthPosture(
            api_key=bool(api_key),
            oauth=oauth is not None and oauth.config.enabled,
            transport="http",
            identifies_caller=identifies,
        )
    )
    # FORGE-387: an HTTP caller is not the engineer at the keyboard, whether
    # they are next door or through a tunnel. REMOTE only when the login
    # establishes who they are; a shared credential, or none, is UNTRUSTED.
    # Both hold writes -- the difference is what a reviewer is told.
    server.declare_caller(Caller.REMOTE if identifies else Caller.UNTRUSTED)
    # FORGE-859 part B: tokens bound to a person, and a provider that can say
    # which projects that person may touch, confine their calls to those
    # projects. Neither alone does anything: the shared secret and API keys
    # identify nobody, and a provider without project scope has one account.
    from api_gateway.auth.scope import supports_project_scope

    if identifies and login is not None and supports_project_scope(login):
        gateway_url = (os.environ.get("METAFORGE_GATEWAY_URL") or "").strip() or None
        server.attach_project_scope(
            login, gateway_url=gateway_url, library_in_process=gateway_url is None
        )
    # FORGE-487: the design-flow worker is the one HTTP caller that can be
    # something other than untrusted/remote, and only per request: it must
    # present ``service_key`` AND name a run the gateway confirms. Off unless
    # both are supplied, in any auth mode.
    server.attach_service_auth(service_key, service_verifier)
    # FORGE-584: scoped writes for a client working a claimed phase task.
    # Off unless the owner sets METAFORGE_CLIENT_TASK_WRITES, and only with a
    # gateway to confirm each claim against.
    server.attach_client_task_grant(_client_task_verifier_from_env())
    app = FastAPI(
        title="MetaForge MCP",
        version=package_version(),
        description=(
            "Unified MCP server aggregating every MetaForge tool adapter. "
            "POST /mcp with a JSON-RPC body. /mcp/sse streams responses "
            "as server-sent events when ``--transport sse`` is enabled."
        ),
    )

    # FORGE-604: refuse a browser request whose Origin is not ours, so a page
    # that re-points its own name at this host (DNS rebinding) cannot drive
    # the tools. Only the MCP routes: /health is probed by orchestrators and
    # the OAuth pages are this server's own.
    origin_policy = OriginPolicy.from_env(issuer=oauth.config.issuer if oauth else None)

    @app.middleware("http")
    async def _check_origin(request: Request, call_next: Any) -> Any:
        if request.url.path == "/mcp" or request.url.path.startswith("/mcp/"):
            origin = request.headers.get("origin")
            if not origin_policy.allows(origin):
                logger.warning(
                    "mcp_origin_rejected",
                    origin=(origin or "")[:200],
                    path=request.url.path,
                    method=request.method,
                )
                metrics = getattr(server, "_metrics", None)
                if metrics is not None:
                    metrics.record_mcp_origin_rejected()
                return JSONResponse(
                    {
                        "jsonrpc": "2.0",
                        "error": {"code": -32600, "message": "Origin not allowed"},
                    },
                    status_code=403,
                )
        return await call_next(request)

    def _issuer_for(request: Request) -> str:
        """Public base URL of this server.

        Behind the Cloudflare tunnel (MET-482) TLS is terminated at the
        edge, so the request the app sees is plain HTTP — we trust the
        ``X-Forwarded-*`` headers Cloudflare sets to reconstruct the
        public ``https://host`` the client actually used. An explicit
        ``METAFORGE_OAUTH_ISSUER`` always wins.
        """
        if oauth and oauth.config.issuer:
            return oauth.config.issuer.rstrip("/")
        proto = request.headers.get("x-forwarded-proto", request.url.scheme)
        host = request.headers.get("x-forwarded-host") or request.headers.get("host")
        if host:
            return f"{proto}://{host}".rstrip("/")
        return str(request.base_url).rstrip("/")

    def _bearer(authorization: str | None) -> str | None:
        if authorization and authorization.lower().startswith("bearer "):
            return authorization.split(None, 1)[1].strip()
        return None

    def _check_auth(request: Request, authorization: str | None) -> str | None:
        """Accept the static API key (MET-338) OR an OAuth token (MET-480).

        Open mode (no key, no OAuth) passes everything. When either
        mechanism is configured, an unauthenticated request gets a 401
        carrying ``WWW-Authenticate: Bearer`` with a pointer to the
        protected-resource metadata so the claude.ai connector can begin
        the OAuth dance.
        """
        provided = _bearer(authorization)
        oauth_on = oauth is not None and oauth.config.enabled

        # OAuth token path (only when configured).
        #
        # FORGE-330: the actor this token is bound to used to be thrown away
        # here — `validate_token` returns it and the call site tested it for
        # truthiness. Everything downstream then took `actor_id` from the
        # client-supplied X-MetaForge-Actor header instead, so over HTTP a
        # caller could claim to be anyone and that is what landed in the
        # session record. Self-asserted attribution is not an audit trail.
        if oauth is not None and oauth_on and provided:
            actor = oauth.validate_token(provided)
            if actor:
                return actor

        # Static API-key path — authoritative only when a key is set.
        reason = "invalid_token"
        if api_key:
            result = verify_api_key(provided, api_key)
            if result.ok:
                # A shared API key authorises the call but identifies nobody.
                # Returning None keeps that distinction: authorised is not
                # the same as attributable.
                return None
            reason = result.reason
        elif not oauth_on:
            # Neither mechanism configured → open mode, everything passes.
            return None

        # At least one mechanism is on and the request failed it.
        logger.warning(
            "mcp_auth_denied",
            transport="http",
            reason=reason,
            oauth_enabled=oauth_on,
            redacted=redact(provided or ""),
        )
        headers: dict[str, str] = {}
        if oauth and oauth.config.enabled:
            meta_url = f"{_issuer_for(request)}/.well-known/oauth-protected-resource"
            headers["WWW-Authenticate"] = f'Bearer resource_metadata="{meta_url}"'
        raise HTTPException(
            status_code=401,
            detail={"error_type": AUTH_DENIED, "reason": reason},
            headers=headers or None,
        )

    # Signed links (files.link, files.request_upload) are issued by the
    # gateway but reached here, on the address the client knows. The link is
    # its own credential, checked by the gateway, so these take no API key.
    gateway_for_links = (os.environ.get("METAFORGE_GATEWAY_URL") or "").strip().rstrip("/")

    @app.api_route("/v1/links/{rest:path}", methods=["GET", "POST", "PUT"])
    async def proxy_link(rest: str, request: Request) -> Response:
        if not gateway_for_links:
            raise HTTPException(status_code=404, detail="no gateway behind this server")
        import httpx

        url = f"{gateway_for_links}/v1/links/{rest}"
        keep = {"content-type", "content-length"}
        headers = {k: v for k, v in request.headers.items() if k.lower() in keep}
        async with httpx.AsyncClient(timeout=600.0) as http:
            upstream = await http.request(
                request.method,
                url,
                params=dict(request.query_params),
                content=await request.body(),
                headers=headers,
            )
        passed = {
            k: v
            for k, v in upstream.headers.items()
            if k.lower()
            in {
                "content-type",
                "content-disposition",
                "content-security-policy",
                "x-content-type-options",
                "referrer-policy",
                "cache-control",
            }
        }
        return Response(upstream.content, status_code=upstream.status_code, headers=passed)

    @app.get("/health")
    async def health() -> JSONResponse:
        raw = await server.handle_request(
            '{"jsonrpc":"2.0","id":"health","method":"health/check","params":{}}'
        )
        body = json.loads(raw)
        return JSONResponse(body.get("result", body))

    async def _job_in_scope(actor: str | None, job: Any) -> bool:
        """FORGE-859: a signed-in account reaches only its own projects' jobs.

        Answered as "not known here" otherwise, the same as a job that does
        not exist. Unconfined callers (no scoper, an API key) are unaffected.
        """
        scoper = server.project_scoper
        if scoper is None or not actor or not identifies:
            return True
        from mcp_core.context import McpCallContext

        ctx = McpCallContext(actor_id=actor, actor_verified=True)
        visible = await scoper.visible_projects(ctx)
        project = getattr(job, "project_id", None)
        return visible is None or (bool(project) and str(project) in visible)

    # FORGE-788: a slow tool job runs in the process it was called on, so a
    # job started here is cancelled or retried here. The gateway's operations
    # view relays to these with the same credential as /mcp.
    @app.post("/v1/jobs/{job_id}/cancel")
    async def cancel_job(
        job_id: str,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> JSONResponse:
        actor = _check_auth(request, authorization)
        from tool_registry.jobs import active_job_runner

        runner = active_job_runner()
        job = runner.get(job_id) if runner is not None else None
        if job is not None and not await _job_in_scope(actor, job):
            job = None
        if runner is None or job is None:
            return JSONResponse({"detail": f"job '{job_id}' is not known here"}, status_code=404)
        if not runner.owns(job_id):
            return JSONResponse(
                {"detail": f"job '{job_id}' is {job.status}, not running", "status": job.status},
                status_code=409,
            )
        ended = runner.cancel(job_id, reason="cancelled from the operations view")
        status = ended.status if ended is not None else job.status
        logger.info("mcp_job_cancel_relayed", job_id=job_id, status=status)
        return JSONResponse({"job_id": job_id, "status": status}, status_code=202)

    @app.post("/v1/jobs/{job_id}/retry")
    async def retry_job(
        job_id: str,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> JSONResponse:
        actor = _check_auth(request, authorization)
        from tool_registry.jobs import JobNotRetryableError, active_job_runner

        runner = active_job_runner()
        job = runner.get(job_id) if runner is not None else None
        if runner is None or job is None or not await _job_in_scope(actor, job):
            return JSONResponse({"detail": f"job '{job_id}' is not known here"}, status_code=404)
        try:
            new = await runner.retry(job_id)
        except JobNotRetryableError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=409)
        logger.info("mcp_job_retry_relayed", job_id=new.job_id, retry_of=job_id)
        return JSONResponse(
            {"job_id": new.job_id, "retry_of": job_id, "status": new.status}, status_code=202
        )

    # FORGE-423: the server-to-client direction. Without it `can_elicit` is
    # false for every HTTP client -- which is every plugin -- so FORGE-360's
    # inline approvals existed only on stdio and every held write went to the
    # dashboard queue.
    hub = ElicitationHub()
    # Session ids this process issued at initialize (Streamable HTTP). A
    # request carrying any other id belongs to a session this process never
    # opened, typically one from before a restart, and gets 404 so the client
    # initialises again and re-declares what it can do. Bounded: the oldest
    # are dropped, and their clients then start a new session too.
    issued_sessions: OrderedDict[str, None] = OrderedDict()
    server.attach_elicitor(HttpElicitor(hub))
    server.attach_notifier(HttpNotifier(hub))

    @app.get("/mcp")
    async def mcp_stream(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> StreamingResponse:
        """The long-lived SSE stream the server pushes requests down.

        Distinct from ``GET /mcp/sse``, which is a request/response
        convenience (queue work as ``?request=`` params, server closes with
        ``event: done``). This one carries server-initiated messages and
        stays open, which is what the Streamable HTTP spec means by the
        server-to-client direction.

        A stream with no session id is refused rather than opened on an
        invented one: an approval pushed down a stream nobody can be
        correlated with is a question asked into the void.
        """
        _check_auth(request, authorization)
        session_id = request.headers.get(MCP_SESSION_HEADER)
        if session_uuid(session_id) is None:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{MCP_SESSION_HEADER} is required to open the event stream, and "
                    "must be the id this server issued at initialize. Without it an "
                    "approval request cannot be routed back to the connection that "
                    "asked for it."
                ),
            )
        assert session_id is not None  # narrowed by session_uuid above
        if session_id not in issued_sessions:
            # Opened before a restart, or never: initialise again.
            logger.info("mcp_session_unknown", session_id=session_id, stream=True)
            raise HTTPException(status_code=404, detail="Session not found: initialize again.")
        return StreamingResponse(
            hub.stream(session_id),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/mcp")
    async def mcp_post(
        request: Request,
        authorization: str | None = Header(default=None),
        # FORGE-422: `Response`, not `JSONResponse` -- a 204 is returned as a
        # bare Response (no body), and JSONResponse is a subclass, so this
        # widens to cover both rather than the 204 being forced into a shape
        # that must carry one.
    ) -> Response:
        verified_actor = _check_auth(request, authorization)
        # files.link and files.request_upload return links on the address
        # this request came in on, which is the one the person can reach.
        from metaforge.mcp.remote_files import PUBLIC_BASE

        PUBLIC_BASE.set(_issuer_for(request))
        raw_body = await request.body()
        # MET-387: install per-request McpCallContext from headers so
        # downstream handlers see the project / actor / session via
        # ``current_context()``.
        from mcp_core.context import context_from_headers, with_context

        headers = dict(request.headers)
        # FORGE-334: adopt the transport's own session. The Streamable HTTP
        # spec says a server MAY assign a session id on the InitializeResult
        # via ``Mcp-Session-Id``, and that a client which receives one MUST
        # echo it on every subsequent request. We were issuing none, so every
        # HTTP client without our proprietary X-MetaForge-Session header got
        # a freshly invented session per call -- which is why a project
        # picked with ``/metaforge:use`` did not stick for them.
        issued_session = _session_for_request(headers, raw_body)
        if issued_session is not None:
            headers[HEADER_SESSION] = issued_session
        ctx = context_from_headers(headers)
        # FORGE-410: `?profile=core` on the MCP URL. A plugin manifest can set
        # it where it cannot pass a command-line flag, and one sidecar then
        # serves a capped set to the plugin and everything to the dashboard --
        # rather than a single `--profile` shrinking the tool list for every
        # consumer at once.
        requested_profile = request.query_params.get("profile")
        if requested_profile:
            ctx = ctx.model_copy(update={"profile": requested_profile.strip()})
        # FORGE-330: a verified token outranks whatever the client put in
        # X-MetaForge-Actor. The header is a convenience for unauthenticated
        # local use; it must never be able to overwrite an identity the
        # server established cryptographically, or the audit trail records
        # whoever the caller said they were.
        if verified_actor:
            # FORGE-330: the actor comes from a token this server issued,
            # so it outranks the header -- but "issued by us" is not the
            # same as "we know who this is". With the shared-secret login
            # anyone holding the secret can type any name, so
            # actor_verified stays False and the name is a label on the
            # timeline. An upstream identity provider is what makes it an
            # identity; `OAuthConfig.verified_identity` is where that
            # switches on.
            proven = bool(oauth and oauth.config.verified_identity)
            ctx = ctx.model_copy(update={"actor_id": verified_actor, "actor_verified": proven})
        # FORGE-423: the client answering something *we* asked. Routed by id
        # rather than dispatched -- sending our own answer to handle_request
        # comes back as "Unknown method: None", the same misroute the stdio
        # loop had to learn to avoid.
        try:
            inbound = json.loads(raw_body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            inbound = None
        if is_jsonrpc_response(inbound) and hub.resolve(inbound):
            # Accepted, and there is nothing to say back.
            return Response(status_code=202)

        if _unknown_session(issued_session, raw_body, inbound, issued_sessions):
            logger.info("mcp_session_unknown", session_id=issued_session)
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": inbound.get("id") if isinstance(inbound, dict) else None,
                    "error": {
                        "code": -32001,
                        "message": "Session not found: initialize again to start a new session.",
                    },
                },
                status_code=404,
            )
        if issued_session is not None and _is_initialize(raw_body):
            issued_sessions[issued_session] = None
            while len(issued_sessions) > MAX_ISSUED_SESSIONS:
                issued_sessions.popitem(last=False)

        # FORGE-599: the version header must agree with the version the body
        # names, or an intermediary routing on one and this server acting on
        # the other disagree about what was asked.
        if isinstance(inbound, dict) and "id" in inbound:
            mismatch = header_mismatch(
                request.headers.get(PROTOCOL_VERSION_HEADER), inbound.get("params")
            )
            # FORGE-600: a handshake-free request also has to carry the
            # method (and, for a named call, its target) in headers that match.
            modern = is_modern(request_protocol_version(inbound.get("params")))
            if not mismatch and modern:
                mismatch = modern_header_problem(request.headers, inbound)
            if mismatch:
                logger.info("mcp_protocol_header_mismatch", detail=mismatch)
                return JSONResponse(
                    {
                        "jsonrpc": "2.0",
                        "id": inbound.get("id"),
                        "error": {"code": HEADER_MISMATCH, "message": mismatch},
                    },
                    status_code=400,
                )

        # FORGE-487: the design-flow worker's calls. After the answer-routing
        # above, which must not be delayed by a gateway lookup, and before the
        # context is used anywhere (including the SSE path below).
        ctx = await server.authenticate_service_caller(
            ctx, request.headers.get(HEADER_SERVICE_KEY), inbound
        )

        # FORGE-464: a tools/call that may be held is answered on its own SSE
        # stream when the client can read one, so the approval question can
        # travel on the call it is about. Claude Code never opens GET /mcp,
        # so without this every held write it made went to the dashboard.
        #
        # FORGE-465: a call carrying a progressToken gets the stream too,
        # whatever the client can elicit, so a write held for the dashboard
        # can say so on it. Nothing switches to SSE unless something is sent.
        if (
            issued_session is not None
            and isinstance(inbound, dict)
            and inbound.get("method") == "tools/call"
            and _accepts_event_stream(request.headers.get("accept"))
            and (hub.call_stream_allowed(issued_session) or _has_progress_token(inbound))
        ):
            return await _call_with_stream(raw_body.decode("utf-8"), ctx, issued_session)

        if is_subscription_listen(inbound):
            # FORGE-603: the acknowledgement, then the graceful close, on the
            # request's own stream (2026-07-28 has no GET stream).
            with with_context(ctx):
                closing = await server.handle_request(raw_body.decode("utf-8"))
            if '"result"' in closing:
                assert isinstance(inbound, dict)
                ack = json.dumps(subscription_ack(inbound["id"]))

                async def subscription_events() -> AsyncIterator[bytes]:
                    yield f"event: message\ndata: {ack}\n\n".encode()
                    yield f"event: message\ndata: {json.dumps(json.loads(closing))}\n\n".encode()

                logger.info("mcp_subscription_closed", subscription_id=inbound["id"])
                return StreamingResponse(
                    subscription_events(),
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                )
            return _json_reply(closing, None, modern=True)

        with with_context(ctx):
            response = await server.handle_request(raw_body.decode("utf-8"))
        # FORGE-423: record what this session declared, from its own
        # handshake. The server's copy is whichever client initialised last,
        # and routing an approval on that would ask the wrong person.
        if issued_session is not None and _is_initialize(raw_body):
            negotiated = ""
            try:
                negotiated = str(json.loads(response)["result"]["protocolVersion"])
            except (ValueError, KeyError, TypeError):
                pass
            hub.note_initialize(
                issued_session,
                capabilities=(inbound or {}).get("params", {}).get("capabilities"),
                negotiated_protocol=negotiated,
            )
        # JSON-RPC notifications produce no body — return 204 so the
        # client doesn't try to json-parse an empty string.
        #
        # FORGE-422: a bare Response, not JSONResponse(content=None). The
        # latter serialises None to b"null" -- four bytes on a status that
        # MUST carry none -- so uvicorn sets Content-Length 0 and then raises
        # "Response content longer than Content-Length". The client still got
        # its 204, so it looked fine from outside while the server logged an
        # ASGI traceback on every connection: `notifications/initialized` is
        # the first thing a spec-compliant client sends.
        return _json_reply(
            response,
            issued_session,
            modern=isinstance(inbound, dict)
            and is_modern(request_protocol_version(inbound.get("params"))),
        )

    def _json_reply(response: str, session_id: str | None, *, modern: bool = False) -> Response:
        if not response:
            return Response(status_code=204)
        payload = json.loads(response)
        # FORGE-599: the Streamable HTTP binding answers an unsupported
        # revision with 400 as well as the JSON-RPC error, so a dual-era
        # client probing us sees a recognised modern error on a 400.
        error = payload.get("error") if isinstance(payload, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        if modern:
            # FORGE-600: the 2026-07-28 binding's statuses (404, 400).
            status = modern_status(code)
        else:
            status = 400 if code == UNSUPPORTED_PROTOCOL_VERSION else 200
        out = JSONResponse(payload, status_code=status)
        if session_id is not None:
            out.headers[MCP_SESSION_HEADER] = session_id
        return out

    #: Handler tasks whose POST stream closed before they finished. Held so
    #: the loop does not garbage-collect a running call; the done callback
    #: lets each one go.
    detached: set[asyncio.Task[str]] = set()

    async def _call_with_stream(body: str, ctx: Any, session_id: str) -> Response:
        """Run one tools/call, switching to SSE only if it asks a question.

        FORGE-464. Most calls are never held, and those keep the plain JSON
        response they always had: the handler runs as a task and the
        transport waits for whichever comes first, the result or a message
        pushed onto this call's stream. A result first means nothing was
        asked, so it is returned as JSON. A message first means the call is
        waiting on the client, and the response becomes the stream: the
        question, then (once the client POSTs its answer, routed by id) the
        result, then the stream closes.
        """
        from mcp_core.context import with_context

        with with_context(ctx), hub.call_stream(session_id) as call:
            task: asyncio.Task[str] = asyncio.create_task(server.handle_request(body))
        first: asyncio.Task[str] = asyncio.create_task(call.queue.get())
        await asyncio.wait({task, first}, return_when=asyncio.FIRST_COMPLETED)
        if not first.done():
            first.cancel()
            hub.close_call_stream(call)
            return _json_reply(task.result(), session_id)

        logger.info("mcp_call_stream_opened", session_id=session_id)

        def frame(message: str) -> bytes:
            return f"event: message\ndata: {message}\n\n".encode()

        async def events() -> AsyncIterator[bytes]:
            try:
                yield frame(first.result())
                while True:
                    getter: asyncio.Task[str] = asyncio.create_task(call.queue.get())
                    await asyncio.wait(
                        {task, getter}, timeout=15.0, return_when=asyncio.FIRST_COMPLETED
                    )
                    if getter.done():
                        yield frame(getter.result())
                        continue
                    getter.cancel()
                    if not task.done():
                        # A reviewer is still reading. Keep intermediaries
                        # from reaping a connection that looks idle.
                        yield b": keep-alive\n\n"
                        continue
                    while not call.queue.empty():
                        yield frame(call.queue.get_nowait())
                    break
                result = task.result()
                if result:
                    # Re-serialised so the event is one line whatever the
                    # handler's formatting.
                    yield frame(json.dumps(json.loads(result)))
                # The stream ends with the response, as Streamable HTTP
                # requires; a prompt still open on it is cancelled by the
                # close below, which decides nothing. Prompts outlive a call
                # only on the session's GET /mcp (see ElicitationHub.persistent).
                hub.close_call_stream(call)
                logger.info("mcp_call_stream_completed", session_id=session_id)
            finally:
                # Normal end, or the client hung up mid-question. Either way
                # nothing more can be read here, so an unanswered question is
                # cancelled now rather than at the elicitation timeout.
                hub.close_call_stream(call)
                if not task.done():
                    logger.warning("mcp_call_stream_client_gone", session_id=session_id)
                    detached.add(task)
                    task.add_done_callback(detached.discard)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={
                MCP_SESSION_HEADER: session_id,
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @app.delete("/mcp")
    async def mcp_delete(request: Request) -> Response:  # FORGE-422: 204 has no body
        """Explicit session termination, per the Streamable HTTP spec.

        A client that is done SHOULD send DELETE with its ``Mcp-Session-Id``.
        Releasing the project binding here is what keeps a long-lived sidecar
        from holding one for a client that has gone away -- the registry is
        capped and evicts oldest-first, so without this a departed client's
        binding can outlive an active client's.
        """
        from uuid import UUID

        from mcp_core.context import clear_session_project

        raw = request.headers.get(MCP_SESSION_HEADER)
        if not raw:
            return JSONResponse({"error": "Mcp-Session-Id required"}, status_code=400)
        try:
            clear_session_project(UUID(raw))
        except ValueError:
            return JSONResponse({"error": "Mcp-Session-Id is not a known session"}, status_code=404)
        logger.info("mcp_session_terminated", session_id=raw)
        # FORGE-422: same reason as the notification path above -- a 204
        # must not carry a body.
        return Response(status_code=204)

    if enable_sse:

        @app.get("/mcp/sse")
        async def mcp_sse(
            request: Request,
            authorization: str | None = Header(default=None),
        ) -> StreamingResponse:
            """Stream tool-call results as server-sent events.

            The client sends one or more JSON-RPC requests as query
            params (``request=<urlencoded JSON>``) — repeat the param to
            queue multiple. Each response is emitted as a separate
            ``data:`` event so generic SSE clients can consume them.
            """
            verified_actor = _check_auth(request, authorization)
            queries = request.query_params.getlist("request")
            # MET-387: install per-stream context from headers; every
            # queued request runs under the same ctx (one SSE connection
            # = one harness session).
            from mcp_core.context import context_from_headers, with_context

            ctx = context_from_headers(dict(request.headers))
            # FORGE-859: the token's actor, as on POST /mcp, so a signed-in
            # account's calls here are confined to its projects too.
            if verified_actor:
                ctx = ctx.model_copy(
                    update={"actor_id": verified_actor, "actor_verified": identifies}
                )

            async def _events() -> AsyncIterator[bytes]:
                with with_context(ctx):
                    for raw in queries:
                        response = await server.handle_request(raw)
                        yield f"event: response\ndata: {response}\n\n".encode()
                    yield b"event: done\ndata: \n\n"

            return StreamingResponse(
                _events(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache"},
            )

    # -- OAuth 2.1 + PKCE authorization server (MET-480) -------------------
    # Only mounted when configured. These endpoints are intentionally
    # unauthenticated — they ARE the auth handshake the claude.ai connector
    # runs before it can present a bearer token to /mcp.
    if oauth and oauth.config.enabled:
        _mount_oauth_routes(app, oauth, _issuer_for, login=login)

    return app


def _form_params(raw: bytes) -> dict[str, str]:
    """Parse an ``application/x-www-form-urlencoded`` body into a flat map.

    Parsed by hand so the OAuth endpoints don't pull in ``python-multipart``
    just to read a handful of fields.
    """
    from urllib.parse import parse_qsl

    return dict(parse_qsl(raw.decode("utf-8")))


_LOGO_PATH = os.path.join(os.path.dirname(__file__), "assets", "metaforge-lockup-light.svg")
_LOGO_ROUTE = "/brand/metaforge-lockup.svg"

# MetaForge brand tokens, the same as the marketing site and the dashboard's
# sign-in page: ink and muted text, brand orange, hairline borders, on white.
_LOGIN_CSS = """
  @import url('https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;600;700&family=Space+Grotesk:wght@500;600&display=swap');
  :root { --ink:#111319; --muted:#636672; --orange:#ff5a0a; --orange-deep:#e64d00;
          --line:#e1e2e5; --panel:#f7f7f8; --error:#c22a1e; color-scheme: light; }
  * { box-sizing: border-box; }
  body { margin:0; min-height:100vh; display:flex; flex-direction:column;
         align-items:center; justify-content:center; padding:40px 16px;
         background:#fff; color:var(--ink);
         font-family:'DM Sans', Arial, sans-serif; font-size:16px; line-height:1.55; }
  .logo { display:block; width:200px; height:auto; margin:0 auto 28px; }
  .card { width:100%; max-width:400px; padding:32px 28px; border:1px solid var(--line);
          border-radius:10px; background:#fff; }
  .eyebrow { display:flex; align-items:center; gap:10px; margin:0 0 14px;
             font-family:'Space Grotesk', monospace; font-size:11px; font-weight:500;
             letter-spacing:1.5px; text-transform:uppercase; color:var(--ink); }
  .rule { width:23px; height:3px; background:var(--orange); }
  h1 { margin:0; font-size:26px; line-height:1.15; font-weight:650; letter-spacing:-0.015em; }
  .sub { margin:8px 0 22px; font-size:14px; color:var(--muted); }
  label { display:flex; flex-direction:column; gap:6px; margin-bottom:16px;
          font-family:'Space Grotesk', monospace; font-size:11px; font-weight:500;
          letter-spacing:1.2px; text-transform:uppercase; color:var(--muted); }
  input[type=password], input[type=email], input[type=text] {
          width:100%; height:44px; padding:0 14px; border:1px solid var(--line);
          border-radius:6px; background:#fff; color:var(--ink);
          font-family:'DM Sans', Arial, sans-serif; font-size:15px;
          letter-spacing:normal; text-transform:none; }
  input:hover { border-color:#c9cbd0; }
  input:focus { outline:none; border-color:var(--orange);
                box-shadow:0 0 0 3px rgba(255,90,10,.18); }
  button { width:100%; height:46px; margin-top:4px; border:0; border-radius:6px;
           background:var(--orange); color:#fff; font:inherit; font-size:15px;
           font-weight:600; cursor:pointer; }
  button:hover { background:var(--orange-deep); }
  button:focus-visible { outline:3px solid var(--orange); outline-offset:3px; }
  .err { margin:0 0 16px; font-size:14px; color:var(--error); }
  .note { margin:18px 0 0; padding-top:16px; border-top:1px solid var(--line);
          font-size:13px; color:var(--muted); }
  .foot { margin-top:22px; font-family:'Space Grotesk', monospace; font-size:11px;
          letter-spacing:1px; color:#8a8d95; text-align:center; }
"""


def _login_page(
    action: str, fields: dict[str, str], *, error: str = "", identity: bool = False
) -> str:
    """The sign-in page for ``/authorize``, in MetaForge's branding.

    ``identity`` (FORGE-859): the deployment's auth provider checks the
    person's own email and password, and the token is bound to them.
    Otherwise it is the shared-secret form, with a name recorded as a label.

    Carries the original OAuth request parameters as hidden inputs so the
    POST can re-validate and mint the code without server-side session
    state.
    """
    from html import escape

    hidden = "\n".join(
        f'<input type="hidden" name="{escape(k)}" value="{escape(v)}">'
        for k, v in fields.items()
        if v
    )
    banner = f'<p class="err" role="alert">{escape(error)}</p>' if error else ""
    title = "Sign in to MetaForge" if identity else "Authorize MetaForge MCP"
    sub = (
        "Connect your AI assistant to your MetaForge account."
        if identity
        else "Connect your AI assistant to this MetaForge gateway."
    )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sign in | MetaForge</title>
<style>{_LOGIN_CSS}</style></head>
<body>
<img class="logo" src="{_LOGO_ROUTE}" alt="MetaForge" width="200" height="55">
<main class="card">
<div class="eyebrow"><span class="rule" aria-hidden="true"></span>MetaForge MCP</div>
<h1>{title}</h1>
<p class="sub">{sub}</p>
<form method="post" action="{action}">
  {banner}
  {_identity_fields() if identity else _secret_fields()}
  {hidden}
  <button type="submit">{"Sign in" if identity else "Authorize"}</button>
</form>
</main>
<p class="foot">Hardware from intent</p>
</body></html>"""


def _identity_fields() -> str:
    return """<label>Email
    <input type="email" name="email" required autofocus autocomplete="username">
  </label>
  <label>Password
    <input type="password" name="password" required autocomplete="current-password">
  </label>
  <p class="note">
    The same account you use in the MetaForge dashboard. This connection
    can reach only your account's projects.
  </p>"""


def _secret_fields() -> str:
    return """<label>Your name
    <input type="text" name="operator" autofocus placeholder="e.g. ana"
           autocomplete="username">
  </label>
  <label>Access secret
    <input type="password" name="login_secret" required>
  </label>
  <p class="note">
    Your name is recorded against your work so a reviewer can see who did
    what. This login is a shared secret, so the name is not verified.
  </p>"""


def _mount_oauth_routes(
    app: Any,
    oauth: OAuthProvider,
    issuer_for: Callable[[Request], str],
    login: Any = None,
) -> None:
    from urllib.parse import urlencode

    @app.get(_LOGO_ROUTE, include_in_schema=False)
    async def brand_logo() -> Response:
        try:
            with open(_LOGO_PATH, "rb") as fh:
                body = fh.read()
        except OSError:
            return Response(status_code=404)
        return Response(
            body,
            media_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/.well-known/oauth-protected-resource")
    async def oauth_protected_resource(request: Request) -> JSONResponse:
        return JSONResponse(oauth.protected_resource_metadata(issuer_for(request)))

    @app.get("/.well-known/oauth-authorization-server")
    async def oauth_authorization_server(request: Request) -> JSONResponse:
        return JSONResponse(oauth.authorization_server_metadata(issuer_for(request)))

    @app.post("/register")
    async def oauth_register(request: Request) -> JSONResponse:
        try:
            metadata = json.loads(await request.body() or b"{}")
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail={"error": "invalid_request"}) from exc
        try:
            registration = oauth.register_client(metadata)
        except OAuthError as exc:
            return JSONResponse(exc.as_dict(), status_code=exc.status)
        logger.info("oauth_client_registered", client_id=registration["client_id"])
        return JSONResponse(registration, status_code=201)

    identity = bool(getattr(oauth.config, "identity_login", False))
    if identity and login is None:
        raise RuntimeError("identity login is configured but no provider can check passwords")

    def _authorize_fields(params: dict[str, str]) -> dict[str, str]:
        keys = (
            "client_id",
            "redirect_uri",
            "response_type",
            "code_challenge",
            "code_challenge_method",
            "scope",
            "state",
        )
        return {k: params.get(k, "") for k in keys}

    @app.get("/authorize")
    async def oauth_authorize_get(request: Request) -> Any:
        params = dict(request.query_params)
        try:
            oauth.validate_authorize(
                client_id=params.get("client_id"),
                redirect_uri=params.get("redirect_uri"),
                response_type=params.get("response_type"),
                code_challenge=params.get("code_challenge"),
                code_challenge_method=params.get("code_challenge_method"),
                scope=params.get("scope"),
            )
        except OAuthError as exc:
            return _authorize_error(exc, params)
        return HTMLResponse(_login_page("/authorize", _authorize_fields(params), identity=identity))

    @app.post("/authorize")
    async def oauth_authorize_post(request: Request) -> Any:
        params = _form_params(await request.body())
        try:
            client = oauth.validate_authorize(
                client_id=params.get("client_id"),
                redirect_uri=params.get("redirect_uri"),
                response_type=params.get("response_type"),
                code_challenge=params.get("code_challenge"),
                code_challenge_method=params.get("code_challenge_method"),
                scope=params.get("scope"),
            )
        except OAuthError as exc:
            return _authorize_error(exc, params)
        subject: str | None = None
        if identity:
            from api_gateway.auth.provider import AuthUnavailable, InvalidToken

            try:
                principal = await login.verify_password(
                    (params.get("email") or "").strip(), params.get("password") or ""
                )
            except InvalidToken:
                logger.warning("oauth_login_denied", client_id=params.get("client_id"))
                return HTMLResponse(
                    _login_page(
                        "/authorize",
                        _authorize_fields(params),
                        error="Wrong email or password",
                        identity=True,
                    ),
                    status_code=401,
                )
            except AuthUnavailable:
                logger.error("oauth_login_unavailable", client_id=params.get("client_id"))
                return HTMLResponse(
                    _login_page(
                        "/authorize",
                        _authorize_fields(params),
                        error="Sign-in is unavailable right now; try again shortly",
                        identity=True,
                    ),
                    status_code=503,
                )
            subject = principal.subject
        elif not oauth.verify_login(params.get("login_secret")):
            logger.warning("oauth_login_denied", client_id=params.get("client_id"))
            return HTMLResponse(
                _login_page("/authorize", _authorize_fields(params), error="Invalid secret"),
                status_code=401,
            )
        redirect_uri = params["redirect_uri"]
        code = oauth.issue_code(
            client,
            redirect_uri,
            params["code_challenge"],
            params.get("scope"),
            operator=params.get("operator"),
            subject=subject,
        )
        query = {"code": code}
        if params.get("state"):
            query["state"] = params["state"]
        logger.info("oauth_code_issued", client_id=client.client_id)
        sep = "&" if "?" in redirect_uri else "?"
        return RedirectResponse(f"{redirect_uri}{sep}{urlencode(query)}", status_code=302)

    def _authorize_error(exc: OAuthError, params: dict[str, str]) -> Any:
        # Redirectable errors bounce back to the (already-validated)
        # redirect_uri per RFC 6749 §4.1.2.1; the rest render inline.
        if exc.redirectable and params.get("redirect_uri"):
            query = {"error": exc.error}
            if exc.description:
                query["error_description"] = exc.description
            if params.get("state"):
                query["state"] = params["state"]
            redirect_uri = params["redirect_uri"]
            sep = "&" if "?" in redirect_uri else "?"
            return RedirectResponse(f"{redirect_uri}{sep}{urlencode(query)}", status_code=302)
        return JSONResponse(exc.as_dict(), status_code=exc.status)

    @app.post("/token")
    async def oauth_token(request: Request) -> JSONResponse:
        params = _form_params(await request.body())
        try:
            tokens = oauth.exchange(params)
        except OAuthError as exc:
            return JSONResponse(exc.as_dict(), status_code=exc.status)
        logger.info("oauth_token_issued", grant_type=params.get("grant_type"))
        return JSONResponse(
            tokens,
            headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )


def run_http(server: UnifiedMcpServer, host: str, port: int, *, enable_sse: bool) -> None:
    """Block on uvicorn until shutdown.

    Kept as a synchronous entry-point for back-compat with callers that
    pre-built the server. Production HTTP launch goes through
    :func:`serve_http_async` so the bootstrap + uvicorn loop share the
    same event loop (MET-477 / G3 — fixes the asyncpg pool-binding bug
    where pools created during ``_bootstrap`` were attached to a dead
    loop by the time uvicorn served requests on a new one).
    """
    import asyncio

    asyncio.run(serve_http_async(server, host, port, enable_sse=enable_sse))


async def serve_http_async(
    server: UnifiedMcpServer,
    host: str,
    port: int,
    *,
    enable_sse: bool,
) -> None:
    """Run uvicorn in the **current** event loop (MET-477 G3).

    Critical for the bootstrap path: ``_bootstrap`` creates asyncpg
    pools (memory experience store, consolidation insight store) bound
    to whichever event loop is running. If uvicorn then spins up its
    own loop via ``uvicorn.Server.run()``, every query against those
    pools fails with ``"another operation is in progress"`` because
    the pool's connection is tied to the dead bootstrap loop. Serving
    via ``uvicorn.Server.serve()`` (the async variant) keeps the
    pools and the request handlers in the same loop.
    """
    import uvicorn

    from metaforge.mcp.oauth import OAuthConfig
    from metaforge.mcp.oauth_store import create_oauth_persistence

    api_key = os.environ.get("METAFORGE_MCP_API_KEY") or None
    login = _password_login_from_env()
    oauth_config = OAuthConfig.from_env(identity_login=login is not None)
    oauth = None
    if oauth_config:
        # FORGE-697: clients and tokens outlive a restart when DATABASE_URL is set.
        oauth = OAuthProvider(oauth_config, persistence=await create_oauth_persistence())
        await oauth.load()
    service_key, service_verifier = _service_auth_from_env()
    app = build_http_app(
        server,
        enable_sse=enable_sse,
        api_key=api_key,
        oauth=oauth,
        service_key=service_key,
        service_verifier=service_verifier,
        login=login,
    )
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="info",
        loop="asyncio",
    )
    server_runner = uvicorn.Server(config)
    logger.info(
        "mcp_http_ready",
        host=host,
        port=port,
        sse_enabled=enable_sse,
        auth_enforced=bool(api_key),
        oauth_enabled=bool(oauth),
        adapter_count=len(server.adapters),
        tool_count=len(server.tool_ids),
    )
    await server_runner.serve()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


async def _build_knowledge_service() -> Any:
    """Mirror ``api_gateway/server.py``'s ``create_knowledge_service`` wiring.

    Returns ``None`` when ``DATABASE_URL`` is unset — the L1 knowledge
    layer requires Postgres + pgvector, and the rest of the MCP surface
    (cadquery / freecad / calculix / twin / project) must stay usable
    in that mode. Errors during init are logged and swallowed for the
    same reason.

    When the service is returned, ``initialize()`` has already been
    called — callers register it directly into ``build_unified_server``.
    Teardown is the caller's responsibility (see ``main`` below).
    """
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        return None
    try:
        from digital_twin.knowledge import create_knowledge_service

        # LightRAG's pgvector client wants ``postgresql://``; the gateway
        # publishes the asyncpg URL because SQLAlchemy needs that prefix.
        dsn = db_url.replace("postgresql+asyncpg://", "postgresql://")
        reranker_enabled = os.environ.get("KNOWLEDGE_RERANKER_ENABLED", "false").lower() in (
            "1",
            "true",
            "yes",
        )
        service = create_knowledge_service(
            "lightrag",
            working_dir=os.environ.get("METAFORGE_LIGHTRAG_WORKDIR", "./.lightrag-storage"),
            postgres_dsn=dsn,
            reranker_enabled=reranker_enabled,
        )
        await service.initialize()  # type: ignore[attr-defined]
        logger.info(
            "mcp_knowledge_service_initialised",
            reranker_enabled=reranker_enabled,
        )
        return service
    except Exception as exc:
        logger.warning("mcp_knowledge_service_init_failed", error=str(exc))
        return None


async def _close_knowledge_service(service: Any) -> None:
    """Best-effort teardown — mirrors twin.aclose() semantics."""
    if service is None:
        return
    close = getattr(service, "close", None)
    if close is None:
        return
    try:
        await close()
    except Exception as exc:
        logger.warning("mcp_knowledge_service_close_failed", error=str(exc))


async def _build_component_catalog_store() -> Any:
    """Construct + initialize the parametric component catalog (MET-436).

    Uses the local SQLite index when DATABASE_URL is unset. A configured
    but unavailable PostgreSQL store is reported rather than silently
    replacing its data with an empty local index.
    """
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        from digital_twin.catalog.local_store import SqliteComponentCatalogStore

        return SqliteComponentCatalogStore()
    try:
        from digital_twin.catalog import ComponentCatalogStore

        dsn = db_url.replace("postgresql+asyncpg://", "postgresql://")
        store = ComponentCatalogStore(dsn=dsn)
        await store.initialize()
        logger.info("mcp_component_catalog_store_initialised")
        return store
    except Exception as exc:
        logger.warning("mcp_component_catalog_store_init_failed", error=str(exc))
        return None


async def _close_component_catalog_store(store: Any) -> None:
    """Best-effort teardown — mirrors ``_close_knowledge_service``."""
    if store is None:
        return
    close = getattr(store, "close", None)
    if close is None:
        return
    try:
        await close()
    except Exception as exc:
        logger.warning("mcp_component_catalog_store_close_failed", error=str(exc))


def _build_component_intent_llm() -> Any:
    """Reuse the OpenRouter ``PropertyLLM`` client for intent translation (MET-436).

    ``OpenRouterPropertyLLM`` already satisfies ``IntentLLM`` structurally
    (both are a single ``async def complete(prompt: str) -> str``) — no
    adapter class needed. Returns ``None`` (no ``OPEN_ROUTER_API_KEY``)
    when unconfigured; ``component.search_intent`` just stays
    unregistered in that case, same degrade-gracefully contract as
    every other runtime-injected adapter.
    """
    if not os.environ.get("OPEN_ROUTER_API_KEY"):
        return None
    try:
        from digital_twin.knowledge.openrouter_property_llm import (
            OpenRouterPropertyConfig,
            OpenRouterPropertyLLM,
        )

        cfg = OpenRouterPropertyConfig.from_env()
        logger.info("mcp_component_intent_llm_initialised", model=cfg.primary_model)
        return OpenRouterPropertyLLM(cfg)
    except Exception as exc:
        logger.warning("mcp_component_intent_llm_init_failed", error=str(exc))
        return None


async def _build_memory_client(knowledge_service: Any = None) -> tuple[Any, Any, Any]:
    """Construct ``MemoryClient`` + experience store + embedder for the MCP entrypoint.

    Mirrors ``api_gateway/server.py``'s memory wiring (MET-453). Returns
    ``(client, store, embeddings)`` so the caller can close the pgvector pool
    on shutdown and reuse the embedder for the session→experience bridge
    (MET-567). Returns ``(None, None, None)`` when no embedding backend is
    available — the rest of the MCP surface stays usable.

    ``knowledge_service`` is passed through to the client so
    ``memory.search_design_rationale`` / ``get_component_context`` work here
    too, instead of raising the way they did with the L1 service omitted.
    """
    try:
        from digital_twin.knowledge.embedding_service import create_embedding_service
        from digital_twin.memory.client import MemoryClient
        from digital_twin.memory.pgvector_store import PgVectorExperienceStore
        from digital_twin.memory.store import InMemoryExperienceStore

        openai_key = os.environ.get("OPENAI_API_KEY")
        if openai_key:
            embeddings = create_embedding_service("openai", api_key=openai_key)
        else:
            embeddings = create_embedding_service("local")

        db_url = os.environ.get("DATABASE_URL")
        store: PgVectorExperienceStore | InMemoryExperienceStore | None = None
        if db_url:
            try:
                dsn = db_url.replace("postgresql+asyncpg://", "postgresql://")
                pg_store = PgVectorExperienceStore(dsn=dsn)
                await pg_store.initialize()
                store = pg_store
                logger.info("mcp_memory_store_pgvector_initialised")
            except Exception as exc:
                logger.warning("mcp_memory_store_pgvector_failed", error=str(exc))
        if store is None:
            store = InMemoryExperienceStore()
            logger.info("mcp_memory_store_in_memory_initialised")

        client = MemoryClient(store, embeddings, knowledge_service=knowledge_service)
        return client, store, embeddings
    except Exception as exc:
        logger.warning("mcp_memory_client_init_failed", error=str(exc))
        return None, None, None


async def _close_memory_store(store: Any) -> None:
    """Best-effort teardown of the pgvector pool."""
    if store is None:
        return
    close = getattr(store, "close", None)
    if close is None:
        return
    try:
        await close()
    except Exception as exc:
        logger.warning("mcp_memory_store_close_failed", error=str(exc))


async def _build_agent_session_store() -> Any:
    """Build the agent-session store for MET-496 auto-capture.

    Returns a ``DATABASE_URL``-selected store (Pg in the sidecar, where it
    shares Postgres with the gateway so captured sessions surface in
    ``/sessions``; in-memory otherwise). Errors degrade to ``None`` — capture
    must never block server boot.
    """
    try:
        from api_gateway.sessions.backend import create_agent_session_store

        return await create_agent_session_store()
    except Exception as exc:  # noqa: BLE001 — degrade gracefully
        logger.warning("mcp_agent_session_store_init_failed", error=str(exc))
        return None


async def _build_insight_store() -> Any:
    """Construct the consolidation insight store (MET-477 / G1).

    Mirrors ``api_gateway/server.py``'s lighter wiring: prefer
    pgvector when ``DATABASE_URL`` is set, otherwise fall back to
    in-memory. Without this, ``memory.list_insights`` raises
    "insight_store was called before set_insight_store()". Returns
    ``None`` only on import / init failure — the caller passes that
    straight to ``build_unified_server`` and MemoryServer falls back
    to its old "no store bound" error envelope (no regression).

    Note: this builder only stands up the *read* side of the
    consolidation flow. The full pipeline (orchestrator + Neo4j
    dual-write) lives in the gateway. The standalone MCP server is
    a read consumer, so pgvector alone is enough.
    """
    try:
        from digital_twin.memory.consolidation import (
            InMemoryInsightStore,
            PgVectorInsightStore,
        )

        db_url = os.environ.get("DATABASE_URL")
        if db_url:
            try:
                dsn = db_url.replace("postgresql+asyncpg://", "postgresql://")
                pg_store = PgVectorInsightStore(dsn=dsn)
                await pg_store.initialize()
                logger.info("mcp_insight_store_pgvector_initialised")
                return pg_store
            except Exception as exc:  # noqa: BLE001 — degrade to in-memory
                logger.warning("mcp_insight_store_pgvector_failed", error=str(exc))
        logger.info("mcp_insight_store_in_memory_initialised")
        return InMemoryInsightStore()
    except Exception as exc:  # noqa: BLE001 — degrade gracefully
        logger.warning("mcp_insight_store_init_failed", error=str(exc))
        return None


async def _close_insight_store(store: Any) -> None:
    """Best-effort teardown of the insight-store pool (MET-477)."""
    if store is None:
        return
    close = getattr(store, "close", None)
    if close is None:
        return
    try:
        await close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("mcp_insight_store_close_failed", error=str(exc))


async def _bootstrap(
    args: argparse.Namespace,
) -> tuple[UnifiedMcpServer, InMemoryTwinAPI, Any, Any, Any, Any]:
    """Return the unified MCP server, the twin, knowledge service, memory store,
    insight store, and component catalog store.

    Callers must close the twin (``await twin.aclose()``), the
    knowledge service (``await _close_knowledge_service(svc)``), the
    memory store (``await _close_memory_store(store)``), the
    insight store (``await _close_insight_store(store)``), and the
    component catalog store (``await _close_component_catalog_store(store)``)
    when the transport loop exits — otherwise the Neo4j driver, aiohttp
    sessions, the LightRAG pgvector pool, the memory pgvector pool,
    the insight pgvector pool, and the component catalog pgvector pool
    leak across subprocess restarts (MET-425, MET-453, MET-477, MET-436).
    """
    from api_gateway.projects.backend import create_project_backend
    from twin_core.api import InMemoryTwinAPI

    twin = await InMemoryTwinAPI.create_from_env()
    # MET-427: bring up the same project backend the gateway uses so
    # `project.*` MCP tools see / write the same store. Falls back to
    # in-memory when DATABASE_URL is not set, matching the gateway.
    project_backend = await create_project_backend()
    # MET-433: close the bootstrap gap so ``python -m metaforge.mcp``
    # exposes ``knowledge.*`` tools when ``DATABASE_URL`` is set.
    # ``build_unified_server`` already accepts the kwarg — until now
    # only the gateway wired it.
    knowledge_service = (
        None
        if getattr(args, "no_knowledge", False) or _env_flag("METAFORGE_MCP_SKIP_KNOWLEDGE")
        else await _build_knowledge_service()
    )
    if knowledge_service is None and getattr(args, "no_knowledge", False):
        logger.info("mcp_knowledge_service_skipped", reason="--no-knowledge")
    # MET-433: bind the twin so ``knowledge.extract`` can resolve MPN
    # → current Datasheet. ``set_twin`` is duck-typed (only the
    # production LightRAG impl needs it); the unit-test fakes used
    # in ``test_mcp_entrypoint`` mock it out.
    if knowledge_service is not None:
        set_twin = getattr(knowledge_service, "set_twin", None)
        if set_twin is not None:
            set_twin(twin)
    # MET-453: build the memory client so `memory.retrieve_similar_experience`
    # is exposed alongside knowledge.* when the standalone stdio MCP
    # server is the entrypoint (Claude Code / Cursor talking direct).
    memory_client, memory_store, memory_embeddings = await _build_memory_client(knowledge_service)
    # MET-477 / G1: build the consolidation insight store so
    # ``memory.list_insights`` doesn't error out with
    # "set_insight_store was never called". The gateway has the full
    # consolidation pipeline; the MCP server only needs the read side.
    insight_store = await _build_insight_store()
    # MET-496: the agent-session store the auto-capture middleware writes to.
    # Shares the DATABASE_URL-selected backend with the gateway so captured
    # sessions land in the same Postgres the /sessions routes read.
    agent_session_store = await _build_agent_session_store()
    # MET-567: the sidecar is where Layer-A auto-capture runs, so it closes
    # more sessions than the gateway does — wrap the store so each completion
    # (including an idle rollover) deposits an experience.
    try:
        from api_gateway.sessions.experience_bridge import wrap_with_experience_bridge

        agent_session_store = wrap_with_experience_bridge(
            agent_session_store, memory_store, memory_embeddings
        )
    except Exception as exc:  # noqa: BLE001 — capture must never block boot
        logger.warning("mcp_session_experience_bridge_failed", error=str(exc))
    # MET-567: publish WORK_PRODUCT_CREATED from the twin recorders onto an
    # in-process bus carrying the KnowledgeConsumer, so a decision recorded
    # over MCP becomes searchable knowledge here too (not only in the gateway).
    try:
        from api_gateway.twin.work_product_events import init_work_product_events
        from orchestrator.event_bus.subscribers import create_default_bus

        init_work_product_events(
            create_default_bus(knowledge_service=knowledge_service)
            if knowledge_service is not None
            else None
        )
    except Exception as exc:  # noqa: BLE001 — indexing is best-effort
        logger.warning("mcp_work_product_events_wiring_failed", error=str(exc))
    # MET-495: the decision recorder composes twin + project backend + MinIO
    # blob store; built here (api_gateway is importable) and injected so the
    # twin adapter exposes twin.record_decision without layer violations.
    decision_recorder = None
    try:
        from api_gateway.twin.decision_recorder import make_decision_recorder

        decision_recorder = make_decision_recorder(twin, project_backend)
    except Exception as exc:  # noqa: BLE001 — degrade; record_decision just absent
        logger.warning("mcp_decision_recorder_init_failed", error=str(exc))
    # MET-529: mirror the decision recorder so twin.commit_geometry works over
    # the sidecar too — without it, agents/chat that author CAD over MCP get
    # "Tool execution failed" (the recorder is None). MinIO is configured in the
    # sidecar env, so authored STEP persists to the shared bucket.
    geometry_recorder = None
    try:
        from api_gateway.twin.geometry_recorder import make_geometry_recorder

        geometry_recorder = make_geometry_recorder(twin, project_backend)
    except Exception as exc:  # noqa: BLE001 — degrade; commit_geometry just absent
        logger.warning("mcp_geometry_recorder_init_failed", error=str(exc))
    # MET-618: mirror the recorders above so twin.stage_work_product_file works
    # over the sidecar — without it, an agent whose freecad session has expired
    # has no way back to a committed work product's actual STEP/mesh content.
    blob_stager = None
    try:
        from api_gateway.twin.blob_stager import make_blob_stager

        blob_stager = make_blob_stager(twin)
    except Exception as exc:  # noqa: BLE001 — degrade; stage_work_product_file just absent
        logger.warning("mcp_blob_stager_init_failed", error=str(exc))
    # MET-436: the parametric component catalog + the intent-translation
    # LLM. Both are None-able independently — component.* just stays
    # unregistered (component_mcp_adapter_skipped) unless the catalog
    # store, the LLM, AND knowledge_service (reused for the intent-search
    # fuzzy fallback) are all available. Built before component_recorder
    # below so the recorder can auto-fill image/footprint/CAD/cost from an
    # already-indexed catalog row.
    component_catalog_store = await _build_component_catalog_store()
    component_intent_llm = _build_component_intent_llm()
    # MET-436 follow-up: mirror the decision recorder so
    # twin.record_component_selection works over the sidecar too — without
    # it, a component.search_* result stays pure chat output here even
    # though the gateway-hosted API already persists it as a BOMItem.
    component_recorder = None
    try:
        from api_gateway.library.organisation_lookup import make_organisation_resolver
        from api_gateway.twin.component_recorder import make_component_recorder

        # FORGE-450: the sidecar asks the gateway's library when it has one.
        component_recorder = make_component_recorder(
            twin,
            project_backend,
            catalog_store=component_catalog_store,
            organisations=make_organisation_resolver(),
        )
    except Exception as exc:  # noqa: BLE001 — degrade; record_component_selection just absent
        logger.warning("mcp_component_recorder_init_failed", error=str(exc))
    # FORGE-337: without this the sidecar registers no project resources at
    # all -- resources/list came back empty while /metaforge:use, :status and
    # :new all tell the agent to read metaforge://twin/brief/<project_id>.
    # Registration is conditional on the provider, so the absence was silent:
    # the resources did not fail, they were never there.
    brief_provider = None
    try:
        from api_gateway.projects.brief_provider import make_brief_provider

        # The same project store the project tools use. The gateway's
        # ``get_project_backend()`` is never set up in this process, so a brief
        # built on it found no project at all: every metaforge://twin/brief and
        # /requirements read said "no project", locally and on staging.
        brief_provider = make_brief_provider(twin, project_backend)
    except Exception as exc:  # noqa: BLE001 — degrade to no resources, loudly
        logger.warning("mcp_brief_provider_unavailable", error=str(exc))

    approval_gate = _build_approval_gate()
    approval_ledger = _build_approval_ledger()

    # FORGE-413: without this the MCP server holds `metrics=None`, every
    # recorder returns at its `if counter is not None` guard, and all four
    # FORGE-379 metrics plus FORGE-411's two emit nothing -- so six alert
    # rules cannot fire, and Prometheus showed zero series for every one of
    # them. Exactly the shape of the MET-433 note a few lines above
    # (`build_unified_server` already accepted the kwarg; only the gateway
    # wired it) and of FORGE-406's approval gate.
    metrics = collector_for("metaforge-mcp")

    # FORGE-415: the Engineering Intent & Requirements Harness and the
    # document/constraint recorders registered in the gateway and never here,
    # so `twin.record_engineering_entity`, `approve_engineering_entity`,
    # `record_document` and `record_constraint_set` were absent from every
    # external MCP client. They need only the twin and the project backend,
    # both of which this function already has.
    #
    # `proposal_recorder` is deliberately not in this list: it takes the
    # gateway's `ApprovalWorkflow`, which the sidecar has no equivalent of --
    # its approvals go out through the remote gate instead. Wiring it would
    # mean inventing a second approval path, which is the opposite of what
    # FORGE-406 was about.
    from api_gateway.twin.constraint_recorder import make_constraint_recorder
    from api_gateway.twin.document_recorder import make_document_recorder
    from api_gateway.twin.engineering_entity_approval import (
        make_engineering_entity_approver,
    )
    from api_gateway.twin.engineering_entity_recorder import (
        make_engineering_entity_recorder,
    )
    from api_gateway.twin.item_revisions import make_item_history_reader

    entity_recorder = make_engineering_entity_recorder(twin, project_backend)

    # FORGE-647: placements reach the viewer through the gateway, which holds
    # the live stream; this process posts them there.
    from mcp_core.live_events import set_live_event_publisher
    from metaforge.mcp.live_publisher import http_live_publisher

    set_live_event_publisher(http_live_publisher())
    # FORGE-785: tool jobs this process runs report their state on the
    # project's operation stream, which also lives in the gateway.
    from mcp_core.operation_events import set_operation_event_publisher
    from metaforge.mcp.live_publisher import http_operation_publisher

    set_operation_event_publisher(http_operation_publisher())
    # FORGE-793: a head this process moves walks its interface edges with the
    # same approval policy, pin map diff and operation event as the gateway.
    from api_gateway.twin.impact_service import install_impact_hooks

    install_impact_hooks()
    # FORGE-788: a job whose target item moved on while it ran ends stale here
    # too, against the same twin the sidecar's tools write to.
    from api_gateway.operations.heads import make_item_head_resolver
    from tool_registry.jobs import set_job_head_resolver

    _jobs_twin = twin
    set_job_head_resolver(make_item_head_resolver(lambda: _jobs_twin))

    # FORGE-462: flow.* and run.* registered in the gateway and never here, so
    # no harness plugin could list, propose or start a design flow.
    flow_bindings = _build_flow_bindings()
    # FORGE-546: evidence, claims, promotion, the evaluators and the
    # commit_* recorders registered in the gateway and never here, so every
    # plugin client lacked them while every profile advertised
    # twin.record_evidence.
    evidence_bindings, lazy_bridges = _build_evidence_bindings(twin, project_backend)

    server = await build_unified_server(
        **flow_bindings,
        # FORGE-451: the machine library lives in the gateway.
        machine_library=_build_machine_library(),
        # FORGE-427: vendor connectors live in the gateway.
        vendor_service=_build_vendor_service(),
        # Uploads, files and the link secret live in the gateway too.
        files_service=_build_files_service(args.transport),
        **evidence_bindings,
        engineering_entity_recorder=entity_recorder,
        engineering_entity_approver=make_engineering_entity_approver(twin),
        document_recorder=make_document_recorder(twin, project_backend),
        constraint_recorder=make_constraint_recorder(twin, project_backend),
        # Under --reload the process picks up source changes by itself, so
        # health/check must not call a SHA difference stale.
        reloads=_env_flag("METAFORGE_MCP_RELOAD_CHILD"),
        adapter_ids=_adapter_ids_from_args(args.adapters),
        approval_gate=approval_gate,
        approval_ledger=approval_ledger,
        metrics=metrics,
        brief_provider=brief_provider,
        # FORGE-371: unset means no links, reported by health/check. The
        # server cannot know where the dashboard is served from.
        dashboard_url=os.environ.get("METAFORGE_DASHBOARD_URL"),
        knowledge_service=knowledge_service,
        twin=twin,
        constraint_engine=twin.constraints,
        project_backend=project_backend,
        memory_client=memory_client,
        memory_insight_store=insight_store,
        twin_allow_mutations=getattr(args, "allow_twin_mutations", False),
        profile=getattr(args, "profile", None),
        agent_session_store=agent_session_store,
        capture_sessions=getattr(args, "capture_sessions", False),
        decision_recorder=decision_recorder,
        geometry_recorder=geometry_recorder,
        blob_stager=blob_stager,
        component_catalog_store=component_catalog_store,
        component_intent_llm=component_intent_llm,
        component_recorder=component_recorder,
        # FORGE-523: twin.item_history, so a plugin can read revisions too.
        item_history_reader=make_item_history_reader(twin),
    )
    # FORGE-859: what a signed-in account's calls are checked against.
    server.attach_ownership_sources(
        twin=twin, agent_session_store=agent_session_store, project_backend=project_backend
    )
    # FORGE-724: tell a client's person about approvals waiting for them, and
    # (with the decider approvals.decide uses) put each to them in a prompt.
    if flow_bindings.get("design_flow_approvals_lister") is not None:
        server.attach_approval_notices(
            flow_bindings["design_flow_approvals_lister"],
            flow_bindings.get("design_flow_gate_decider"),
        )
    # The evaluators' tier-2 calls (calculix.run_fea, run_thermal,
    # freecad.list_named_faces) go through this server's own registry, which
    # only exists now -- the same late binding the gateway does.
    if lazy_bridges and server.tool_registry is not None:
        from skill_registry.registry_bridge import RegistryMcpBridge
        from twin_core.library.material_resolver import fill_material_arguments

        registry_bridge = RegistryMcpBridge(
            server.tool_registry, argument_filler=fill_material_arguments
        )
        for lazy in lazy_bridges:
            lazy.bridge = registry_bridge
    return server, twin, knowledge_service, memory_store, insight_store, component_catalog_store


class _LateBridge:
    """An MCP bridge whose backing registry is bound after the server exists."""

    def __init__(self) -> None:
        self.bridge: Any = None

    async def invoke(
        self, tool_id: str, params: dict[str, Any], timeout: int | None = None
    ) -> dict[str, Any]:
        if self.bridge is None:
            raise RuntimeError(f"no MCP bridge bound yet for {tool_id!r}")
        result: dict[str, Any] = await self.bridge.invoke(tool_id, params, timeout=timeout)
        return result


def _build_evidence_bindings(twin: Any, project_backend: Any) -> tuple[dict[str, Any], list[Any]]:
    """The gateway's evidence and recorder collaborators, for the sidecar (FORGE-546).

    Each needs only the twin and the project backend, plus (for the three
    evaluators) a bridge to this server's own registry, bound once it exists.
    A collaborator that cannot be built is logged and left out, so its tool is
    simply absent rather than registered and broken.
    """
    bindings: dict[str, Any] = {}
    bridges: list[Any] = []

    def _try(name: str, build: Any) -> None:
        try:
            bindings[name] = build()
        except Exception as exc:  # noqa: BLE001 - one missing tool, not a dead sidecar
            logger.warning("mcp_collaborator_init_failed", collaborator=name, error=str(exc))

    from api_gateway.twin import (
        claim_recorder,
        design_sketch_recorder,
        evidence_recorder,
        sketch_reading,
        structured_document_recorder,
    )

    _try(
        "evidence_recorder", lambda: evidence_recorder.make_evidence_recorder(twin, project_backend)
    )
    _try("claim_recorder", lambda: claim_recorder.make_claim_recorder(twin))
    _try(
        "design_sketch_recorder",
        lambda: design_sketch_recorder.make_design_sketch_recorder(twin, project_backend),
    )
    # FORGE-762: twin.interpret_sketch and twin.confirm_sketch_reading.
    _try(
        "sketch_interpreter",
        lambda: sketch_reading.make_sketch_interpreter(twin, project_backend),
    )
    _try("sketch_reading_decider", lambda: sketch_reading.make_sketch_reading_decider(twin))
    for name in (
        "hazard_analysis_recorder",
        "system_architecture_recorder",
        "technical_drawing_recorder",
        "compliance_checklist_recorder",
        "procurement_record_recorder",
    ):
        factory = getattr(structured_document_recorder, f"make_{name}")
        _try(name, lambda f=factory: f(twin, project_backend))

    # FORGE-761: twin.render_concept_image. Registered whether or not an image
    # provider is configured; an unconfigured one fails the call clearly.
    def _concept_image() -> Any:
        from api_gateway.twin.concept_image import make_concept_image_recorder

        return make_concept_image_recorder(twin, project_backend)

    _try("concept_image_renderer", _concept_image)

    # FORGE-924: twin.record_component_photo, photos kept as evidence.
    def _component_photo() -> Any:
        from api_gateway.twin.component_photo import make_component_photo_recorder

        return make_component_photo_recorder(twin, project_backend)

    _try("component_photo_recorder", _component_photo)

    # FORGE-772: twin.critique_concept_image. Registered whether or not a
    # vision model is configured; without one the verdict is "unchecked".
    def _concept_image_critic() -> Any:
        from api_gateway.twin.image_critique import make_concept_image_critic

        return make_concept_image_critic(twin, project_backend)

    _try("concept_image_critic", _concept_image_critic)

    # FORGE-778: twin.generate_concept_mesh. Registered whether or not a mesh
    # provider is configured; an unconfigured one fails the call clearly.
    def _concept_mesh() -> Any:
        from api_gateway.twin.concept_mesh import make_concept_mesh_recorder

        return make_concept_mesh_recorder(twin, project_backend)

    _try("concept_mesh_generator", _concept_mesh)

    # Concept parts: twin.segment_concept_mesh, twin.regenerate_concept_part
    # and twin.complete_concept_part. Registered whether or not a mesh provider
    # is configured; an unconfigured one fails the call clearly.
    def _concept_parts() -> Any:
        from api_gateway.twin.concept_parts import make_concept_parts_service

        return make_concept_parts_service(twin, project_backend)

    _try("concept_parts_service", _concept_parts)

    # C3D slice 2: twin.render_structured_mesh, the concept's block layout as
    # simple 3D parts (L1). Deterministic and free; no provider.
    def _structured_mesh() -> Any:
        from api_gateway.twin.structured_mesh import make_structured_mesh_recorder

        return make_structured_mesh_recorder(twin, project_backend)

    _try("structured_mesh_renderer", _structured_mesh)

    # C3D slice 4: twin.evaluate_dfm and twin.get_dfm_findings. A geometry head
    # this process moves recomputes the affected components' findings.
    def _dfm_service() -> Any:
        from api_gateway.twin.dfm_findings import make_dfm_service
        from api_gateway.twin.dfm_findings import register as register_dfm

        register_dfm()
        # DFM reads the selected machine's limits from this process's machine
        # library, which outside the gateway starts empty: a machine stated in
        # the manufacturing context ("Bambu Lab P1S") then found nothing and
        # every machine limit read as unknown. The seed's published models are
        # loaded here too (idempotent; never overwrites an entry).
        try:
            from api_gateway.library.routes import get_machine_library
            from twin_core.library.machine_seed import seed_machine_library

            seed_machine_library(get_machine_library())
        except Exception as exc:  # noqa: BLE001 - a seed failure must not stop the sidecar
            logger.warning("mcp_machine_seed_failed", error=str(exc))
        # R8: the release checklist reads library estimate gaps from here.
        from api_gateway.library.estimate_gaps import project_estimate_gaps
        from twin_core.dfm.release_checklist import set_estimate_gap_source

        set_estimate_gap_source(project_estimate_gaps)
        return make_dfm_service(twin)

    _try("dfm_service", _dfm_service)

    # FORGE-794: twin.generate_sketch. Registered whether or not an image
    # provider is configured; an unconfigured one fails the call clearly.
    def _sketch_generator() -> Any:
        from api_gateway.twin.sketch_generation import make_sketch_generator

        return make_sketch_generator(twin, project_backend)

    _try("sketch_generator", _sketch_generator)
    # CDE slice 6: twin.build_exact_cad and twin.export_cad_step, whose
    # cadquery.* calls go through this server's own registry once it exists.
    try:
        from api_gateway.twin.exact_cad import ExactCadService
        from api_gateway.twin.geometry_recorder import make_geometry_recorder

        exact_bridge = _LateBridge()
        exact_cad = ExactCadService(
            twin, bridge=exact_bridge, recorder=make_geometry_recorder(twin, project_backend)
        )
        exact_cad.register_retries()
        bindings["exact_cad_service"] = exact_cad
        # FORGE-834: the process-wide CAD service, as the gateway binds it.
        # twin.measure_dfm, twin.evaluate_dfm's exact pass and the release
        # path's twin.run_item_fea read it through get_exact_cad_service();
        # unbound, each reported "the CAD adapter is not available" while
        # the cadquery adapter was reachable.
        from api_gateway.twin.dfm_exact import register as register_exact_dfm
        from api_gateway.twin.exact_cad import set_exact_cad_service

        set_exact_cad_service(exact_cad)
        # A validated exact revision schedules its exact DFM checks here too.
        register_exact_dfm()
        # The CAD design loop: twin.design_cad_loop, over the same bridge.
        from api_gateway.twin.cad_design_loop import make_cad_design_loop_service

        bindings["cad_design_loop_service"] = make_cad_design_loop_service(
            twin, exact_cad=exact_cad
        )
        # CDE slice 9: a CAD head this process moves re-finds the faces sketch
        # planes sit on, reading them through this service.
        from api_gateway.twin.face_attachment import register as register_face_attachment

        register_face_attachment(exact_cad)
        bridges.append(exact_bridge)
    except Exception as exc:  # noqa: BLE001
        logger.warning("mcp_collaborator_init_failed", collaborator="exact_cad", error=str(exc))

    # FORGE-630: twin.render_work_product, whose blender.render call goes
    # through this server's own registry once it exists.
    try:
        from api_gateway.twin.render_recorder import make_work_product_renderer

        render_bridge = _LateBridge()
        bindings["work_product_renderer"] = make_work_product_renderer(
            twin, project_backend, mcp_bridge=render_bridge
        )
        bridges.append(render_bridge)
    except Exception as exc:  # noqa: BLE001
        logger.warning("mcp_collaborator_init_failed", collaborator="renderer", error=str(exc))

    # twin.delete_work_product: the same delete as DELETE /v1/twin/nodes/{id}.
    try:
        from api_gateway.twin.node_delete import make_work_product_deleter

        if project_backend is not None:
            bindings["work_product_deleter"] = make_work_product_deleter(
                twin, unlink_everywhere=project_backend.unlink_work_product_everywhere
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("mcp_collaborator_init_failed", collaborator="deleter", error=str(exc))

    # FORGE-687: twin.record_design_files, whose kicad.export_svg previews go
    # through this server's own registry once it exists.
    try:
        from api_gateway.twin.design_files_recorder import make_design_files_recorder

        files_bridge = _LateBridge()
        bindings["design_files_recorder"] = make_design_files_recorder(
            twin, project_backend, mcp_bridge=files_bridge
        )
        bridges.append(files_bridge)
    except Exception as exc:  # noqa: BLE001
        logger.warning("mcp_collaborator_init_failed", collaborator="design_files", error=str(exc))

    # FORGE-821: the Imagine studio tools (twin.imagine_*).
    try:
        from api_gateway.imagine.service import ImagineService

        bindings["imagine_studio"] = ImagineService(twin, project_backend)
    except Exception as exc:  # noqa: BLE001
        logger.warning("mcp_collaborator_init_failed", collaborator="imagine", error=str(exc))

    # FORGE-834: the release path, as the gateway wires it. Without these the
    # sidecar registered none of twin.resolve_concept_component,
    # twin.run_item_fea, twin.approve_release, twin.create_baseline or
    # twin.create_release_package, so a plugin agent was told they "aren't on
    # this server" at the last step of a release.
    def _release_path() -> Any:
        from api_gateway.twin.release_path import make_release_path_service

        return make_release_path_service(twin)

    _try("release_path_service", _release_path)

    def _baseline_creator() -> Any:
        from api_gateway.twin.baseline import make_baseline_creator

        return make_baseline_creator(twin)

    _try("baseline_creator", _baseline_creator)

    def _release_package_creator() -> Any:
        from api_gateway.requirement_intelligence.traceability import TraceabilityAgent
        from api_gateway.twin.engineering_entity_recorder import (
            make_engineering_entity_recorder,
        )
        from api_gateway.twin.release_package import make_release_package_creator

        async def _coverage(project_id: Any) -> Any:
            return await TraceabilityAgent(twin).coverage(str(project_id))

        return make_release_package_creator(
            twin,
            engineering_entity_recorder=make_engineering_entity_recorder(twin, project_backend),
            traceability_coverage=_coverage,
        )

    _try("release_package_creator", _release_package_creator)

    # twin.create_firmware_scaffold, as the gateway wires it (FORGE-276).
    # Without it the tool existed only in the gateway's own registry, so an
    # MCP client (claude.ai, the plugin) was told it isn't on this server.
    def _firmware_scaffold_creator() -> Any:
        from api_gateway.twin.document_recorder import make_document_recorder
        from api_gateway.twin.firmware_scaffold import make_firmware_scaffold_creator

        return make_firmware_scaffold_creator(
            twin, document_recorder=make_document_recorder(twin, project_backend)
        )

    _try("firmware_scaffold_creator", _firmware_scaffold_creator)

    try:
        from api_gateway.requirement_intelligence.promotion import attempt_promotion

        async def promotion_attempter(**kwargs: Any) -> dict[str, Any]:
            result: dict[str, Any] = await attempt_promotion(twin, **kwargs)
            return result

        bindings["promotion_attempter"] = promotion_attempter
    except Exception as exc:  # noqa: BLE001
        logger.warning("mcp_collaborator_init_failed", collaborator="promotion", error=str(exc))

    evidence = bindings.get("evidence_recorder")
    if evidence is not None:
        try:
            from api_gateway.twin.calibration import make_calibrated_band_lookup
            from api_gateway.twin.dfm_evidence import make_overhang_evidence_recorder
            from api_gateway.twin.metric_evaluator import make_metric_evaluator
            from api_gateway.twin.sensitivity import make_sensitivity_ranker
            from api_gateway.twin.thermal_evidence import make_thermal_evidence_recorder

            metric_bridge, thermal_bridge, overhang_bridge = (
                _LateBridge(),
                _LateBridge(),
                _LateBridge(),
            )
            bridges.extend([metric_bridge, thermal_bridge, overhang_bridge])
            bindings["metric_evaluator"] = make_metric_evaluator(
                twin,
                evidence_recorder=evidence,
                mcp_bridge=metric_bridge,
                calibrated_band_lookup=make_calibrated_band_lookup(twin),
            )
            bindings["thermal_evaluator"] = make_thermal_evidence_recorder(
                twin, evidence_recorder=evidence, mcp_bridge=thermal_bridge
            )
            bindings["overhang_evaluator"] = make_overhang_evidence_recorder(
                twin, evidence_recorder=evidence, mcp_bridge=overhang_bridge
            )
            bindings["sensitivity_ranker"] = make_sensitivity_ranker(
                twin, evidence_recorder=evidence
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "mcp_collaborator_init_failed", collaborator="evaluators", error=str(exc)
            )
    logger.info("mcp_evidence_bindings", wired=sorted(bindings))
    return bindings, bridges


def _build_flow_bindings() -> dict[str, Any]:
    """Bindings for the ``design_flow`` and ``run`` adapters (FORGE-462).

    Both adapters register only when a binding is supplied, and until this
    the sidecar supplied none: ``flow.list``, ``flow.propose``,
    ``flow.start_run``, ``flow.status``, ``run.start_design_flow`` and
    ``run.get_status`` were absent from every external client's tools/list.

    Chosen the same way as the approval gate, for the same reason. The flow
    versions, the approval ledger and the run store are process-level, so:

    ``METAFORGE_GATEWAY_URL`` set
        Call the gateway's own routes. A flow proposed from a plugin is the
        one the dashboard shows, and a run started from one is in
        ``/v1/runs``.

    unset
        Bind to this process's stores. Correct only inside the gateway; said
        at start-up so a misconfigured sidecar is visible rather than quiet.
    """
    gateway_url = (os.environ.get("METAFORGE_GATEWAY_URL") or "").strip()
    if gateway_url:
        from metaforge.mcp.remote_flows import build_remote_flow_bindings

        remote = build_remote_flow_bindings(gateway_url)
        logger.info("mcp_flow_bindings_remote", gateway=gateway_url)
        return {
            "design_flow_catalogue_reader": remote.catalogue_reader,
            "design_flow_proposer": remote.proposer,
            "design_flow_status_reader": remote.status_reader,
            "design_flow_run_starter": remote.run_starter,
            "design_flow_intent_compiler": remote.intent_compiler,
            "design_flow_capability_reader": remote.capability_reader,
            "design_flow_lifecycle_reader": remote.lifecycle_reader,
            "design_flow_patcher": remote.patcher,
            "design_flow_gate_reader": remote.gate_reader,
            "design_flow_gate_decider": remote.gate_decider,
            "design_flow_client_tasks": remote.client_tasks,
            "design_flow_approvals_lister": remote.approvals_lister,
            "design_flow_review_tasks": remote.review_tasks,
            "design_flow_supervisor": remote.supervisor,
            "run_launcher": remote.run_launcher,
        }

    try:
        from api_gateway.design_flows.mcp_bindings import (
            make_approvals_lister,
            make_capability_reader,
            make_catalogue_reader,
            make_client_task_service,
            make_gate_decider,
            make_gate_reader,
            make_intent_compiler,
            make_lifecycle_reader,
            make_patcher,
            make_proposer,
            make_review_task_service,
            make_run_starter,
            make_run_status_reader,
            make_supervisor_service,
        )
        from api_gateway.runs.launcher import make_run_launcher
    except Exception as exc:  # noqa: BLE001 - reported, never fatal
        logger.error("mcp_flow_bindings_missing", error=str(exc))
        return {}

    logger.warning(
        "mcp_flow_bindings_in_process",
        detail=(
            "flow.* and run.* are bound to this process's own flow, approval and run "
            "stores. Correct only if this MCP server runs inside the gateway; a separate "
            "sidecar should set METAFORGE_GATEWAY_URL, or proposals and runs it creates "
            "will never appear on the dashboard."
        ),
    )
    return {
        "design_flow_catalogue_reader": make_catalogue_reader(),
        "design_flow_proposer": make_proposer(),
        "design_flow_status_reader": make_run_status_reader(),
        "design_flow_run_starter": make_run_starter(),
        "design_flow_intent_compiler": make_intent_compiler(),
        "design_flow_capability_reader": make_capability_reader(),
        "design_flow_lifecycle_reader": make_lifecycle_reader(),
        "design_flow_patcher": make_patcher(),
        "design_flow_gate_reader": make_gate_reader(),
        "design_flow_gate_decider": make_gate_decider(),
        "design_flow_client_tasks": make_client_task_service(),
        "design_flow_approvals_lister": make_approvals_lister(),
        "design_flow_review_tasks": make_review_task_service(),
        "design_flow_supervisor": make_supervisor_service(),
        "run_launcher": make_run_launcher(),
    }


def _build_machine_library() -> Any:
    """The ``library.*`` binding (FORGE-451), chosen like the flow bindings.

    With ``METAFORGE_GATEWAY_URL`` the sidecar reads and writes the gateway's
    library; without it, this process's store (correct only in the gateway).
    """
    gateway_url = (os.environ.get("METAFORGE_GATEWAY_URL") or "").strip()
    if gateway_url:
        from metaforge.mcp.remote_library import RemoteMachineLibrary, remote_material_source
        from twin_core.library.material_resolver import install_material_source

        logger.info("mcp_library_binding_remote", gateway=gateway_url)
        # FORGE-446: material names resolve against the gateway's library too.
        install_material_source(remote_material_source(gateway_url))
        return RemoteMachineLibrary(gateway_url)
    try:
        from api_gateway.library.mcp_bindings import make_machine_library
    except Exception as exc:  # noqa: BLE001 - reported, never fatal
        logger.error("mcp_library_binding_missing", error=str(exc))
        return None
    return make_machine_library()


def _build_vendor_service() -> Any:
    """The ``vendor.*`` binding (FORGE-427): the gateway's connectors over HTTP."""
    gateway_url = (os.environ.get("METAFORGE_GATEWAY_URL") or "").strip()
    if gateway_url:
        from metaforge.mcp.remote_vendors import RemoteVendorService

        logger.info("mcp_vendor_binding_remote", gateway=gateway_url)
        return RemoteVendorService(gateway_url)
    try:
        from api_gateway.vendors.mcp_bindings import make_vendor_service
    except Exception as exc:  # noqa: BLE001 - reported, never fatal
        logger.error("mcp_vendor_binding_missing", error=str(exc))
        return None
    return make_vendor_service()


def _build_files_service(transport: str) -> Any:
    """The ``files.*`` binding, chosen like the vendor binding.

    With ``METAFORGE_GATEWAY_URL`` it is the gateway's over HTTP. Without one
    it is this process's, and on stdio (the local plugin, on the person's own
    machine) it may also read and save files in the project folder:
    ``METAFORGE_LOCAL_FILES_ROOT``, else the folder the client started it in.
    """
    gateway_url = (os.environ.get("METAFORGE_GATEWAY_URL") or "").strip()
    if gateway_url:
        from metaforge.mcp.remote_files import RemoteFilesService

        logger.info("mcp_files_binding_remote", gateway=gateway_url)
        return RemoteFilesService(gateway_url)
    try:
        from api_gateway.files.mcp_bindings import make_files_service
    except Exception as exc:  # noqa: BLE001 - reported, never fatal
        logger.error("mcp_files_binding_missing", error=str(exc))
        return None
    local_root = None
    if transport == "stdio":
        from pathlib import Path

        local_root = Path(os.environ.get("METAFORGE_LOCAL_FILES_ROOT") or os.getcwd())
    return make_files_service(local_root=local_root)


def _client_task_verifier_from_env() -> Any:
    """What confirms a client's claimed task, or ``None`` with the grant off (FORGE-584).

    On only when the owner set ``METAFORGE_CLIENT_TASK_WRITES`` *and*
    ``METAFORGE_GATEWAY_URL`` says where tasks and runs live. The switch
    without a gateway is logged and left off: a grant nobody can confirm
    must not be given.
    """
    from metaforge.mcp.client_task_grant import (
        CLIENT_TASK_WRITES_ENV,
        GatewayClientTaskVerifier,
        client_task_writes_enabled,
    )

    if not client_task_writes_enabled():
        return None
    gateway_url = (os.environ.get("METAFORGE_GATEWAY_URL") or "").strip()
    if not gateway_url:
        logger.error(
            "mcp_client_task_writes_no_gateway",
            detail=f"{CLIENT_TASK_WRITES_ENV} is set but METAFORGE_GATEWAY_URL is not; "
            "client-task writes stay off",
        )
        return None
    return GatewayClientTaskVerifier(gateway_url)


def _password_login_from_env() -> Any:
    """The gateway's auth provider, when it can sign people in (FORGE-859).

    With ``METAFORGE_AUTH_MODE`` naming a provider that implements
    :class:`~api_gateway.auth.login.PasswordLogin`, MCP sign-in uses the
    person's own account and binds each token to them; the shared secret is
    then refused. A provider without it leaves the shared-secret login as it
    was. ``off`` (every local install) loads nothing.
    """
    mode = (os.environ.get("METAFORGE_AUTH_MODE") or "off").strip().lower()
    if mode in ("", "off"):
        return None
    from api_gateway.auth.login import supports_password_login
    from api_gateway.auth.provider import load_provider

    provider = load_provider(mode)
    if not supports_password_login(provider):
        logger.info("mcp_login_shared_secret", auth_mode=mode)
        return None
    logger.info("mcp_login_identity", auth_mode=mode)
    return provider


def _service_auth_from_env() -> tuple[str | None, ServiceRunVerifier | None]:
    """The design-flow service credential and what verifies runs (FORGE-487).

    ``METAFORGE_MCP_SERVICE_KEY`` is shared between this sidecar and the
    ``design-flow-worker`` only. There is no default: unset, the feature is
    off and the worker is an ordinary untrusted caller whose writes are held.
    ``METAFORGE_GATEWAY_URL`` is where runs are verified; without it the key
    alone enables nothing (``attach_service_auth`` says so).
    """
    key = (os.environ.get("METAFORGE_MCP_SERVICE_KEY") or "").strip() or None
    gateway_url = (os.environ.get("METAFORGE_GATEWAY_URL") or "").strip()
    if key is None:
        logger.info("mcp_service_caller_off", reason="METAFORGE_MCP_SERVICE_KEY is not set")
        return None, None
    if not gateway_url:
        return key, None
    from metaforge.mcp.service_runs import GatewayRunVerifier

    return key, GatewayRunVerifier(gateway_url)


def _build_approval_gate() -> Any:
    """Somewhere for a held write to wait (FORGE-406).

    Until this existed, nothing outside the test suite ever built a gate, so
    ``approval_gate`` was ``None`` and every write from a plugin came back
    "no approval gate is configured". FORGE-359's guardrail was present,
    correct and unreachable — which is the failure this codebase keeps
    producing, and the reason the absence is now logged at start-up rather
    than discovered on the first write.

    Two shapes, chosen explicitly:

    ``METAFORGE_GATEWAY_URL`` set
        Park held calls in the gateway's ledger over HTTP. This is the right
        answer for the sidecar: the approval store is process-level, so a
        call held in this process would sit in a queue the dashboard cannot
        see.

    unset, but ``api_gateway`` importable
        Use the in-process gate. Correct only when the MCP server is running
        inside the gateway; the log line says which was chosen so a
        misconfigured sidecar is visible rather than merely quiet.
    """
    gateway_url = (os.environ.get("METAFORGE_GATEWAY_URL") or "").strip()
    if gateway_url:
        from metaforge.mcp.remote_approvals import build_remote_approval_gate

        logger.info("mcp_approval_gate_remote", gateway=gateway_url)
        return build_remote_approval_gate(gateway_url)

    try:
        from api_gateway.mcp_approvals import build_mcp_approval_gate
    except Exception as exc:  # noqa: BLE001 — reported, never fatal
        logger.error(
            "mcp_approval_gate_missing",
            error=str(exc),
            detail=(
                "No approval gate could be built, so every held write will be REFUSED "
                "rather than queued. Set METAFORGE_GATEWAY_URL to the gateway so held "
                "calls reach the dashboard's approvals queue."
            ),
        )
        return None

    logger.warning(
        "mcp_approval_gate_in_process",
        detail=(
            "Holding writes in this process's own queue. Correct only if this MCP "
            "server runs inside the gateway; a separate sidecar should set "
            "METAFORGE_GATEWAY_URL, or held calls will never appear on the dashboard."
        ),
    )
    return build_mcp_approval_gate()


def _build_approval_ledger() -> Any:
    """The ledger inline (elicitation) holds are written to (FORGE-473).

    Mirrors :func:`_build_approval_gate`: a sidecar with ``METAFORGE_GATEWAY_URL``
    writes to the gateway over HTTP; inside the gateway it uses the process's own
    store. Neither available means ``None``, and the log says so, because an
    inline answer then leaves no ledger entry.
    """
    gateway_url = (os.environ.get("METAFORGE_GATEWAY_URL") or "").strip()
    if gateway_url:
        from metaforge.mcp.remote_approvals import RemoteApprovalLedger

        return RemoteApprovalLedger(gateway_url)
    try:
        from api_gateway.mcp_approvals import InProcessApprovalLedger
    except Exception as exc:  # noqa: BLE001 - reported, never fatal
        logger.warning(
            "mcp_approval_ledger_missing",
            error=str(exc),
            detail="Inline approvals will have no approval id and will not reach the ledger.",
        )
        return None
    return InProcessApprovalLedger()


def _configure_logging_for_transport(transport: str) -> None:
    """Pin every log to stderr when stdio is the data channel.

    The default structlog factory writes to stdout — that would corrupt
    the JSON-RPC framing on stdio. ``PrintLoggerFactory(file=sys.stderr)``
    is the single hammer that catches logs emitted during adapter
    bootstrap (before the entrypoint owns the event loop).
    """
    logging.basicConfig(stream=sys.stderr, level=logging.INFO)
    if transport == "stdio":
        structlog.configure(
            processors=[
                structlog.contextvars.merge_contextvars,
                structlog.stdlib.add_log_level,
                structlog.processors.TimeStamper(fmt="iso"),
                structlog.processors.UnicodeDecoder(),
                structlog.dev.ConsoleRenderer(),
            ],
            logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
            cache_logger_on_first_use=True,
        )


def _install_gateway_machine_view(env: Any = None) -> bool:
    """Make this sidecar process's machine library the gateway's (read-only).

    The sidecar's DFM looks the selected machine up in the process library,
    which here is otherwise an empty in-memory store: a printer registered
    through ``library.*`` and selected in the manufacturing context read as
    "no machine is selected". Called once by ``main``, never by ``_bootstrap``:
    tests build the sidecar inside the same process as the gateway code they
    exercise, and a process-wide install there would send that code to the
    gateway URL. ``True`` when installed.
    """
    source = os.environ if env is None else env
    gateway_url = (source.get("METAFORGE_GATEWAY_URL") or "").strip()
    if not gateway_url:
        return False
    try:
        from api_gateway.library.routes import init_machine_library
        from metaforge.mcp.remote_library import GatewayMachineView

        init_machine_library(GatewayMachineView(gateway_url))  # type: ignore[arg-type]
    except Exception as exc:  # noqa: BLE001 - reported, never fatal
        logger.error("mcp_machine_view_unavailable", error=str(exc))
        return False
    logger.info("mcp_machine_view_installed", gateway=gateway_url)
    return True


def _install_gateway_catalog_view(env: Any = None) -> bool:
    """Make this sidecar process's library catalog the gateway's (read-only, FORGE-903).

    Components, materials, processes and organisations were read from an empty
    in-memory catalog here, so the Imagine studio could not size a part from its
    library entry and the component thread found no entry for a part, though the
    gateway had one. Called once by ``main`` (see ``_install_gateway_machine_view``
    for why never by ``_bootstrap``). ``True`` when installed.
    """
    source = os.environ if env is None else env
    gateway_url = (source.get("METAFORGE_GATEWAY_URL") or "").strip()
    if not gateway_url:
        return False
    try:
        from api_gateway.library.catalog_routes import init_catalog
        from metaforge.mcp.remote_library import GatewayCatalogView

        init_catalog(GatewayCatalogView(gateway_url))  # type: ignore[arg-type]
    except Exception as exc:  # noqa: BLE001 - reported, never fatal
        logger.error("mcp_catalog_view_unavailable", error=str(exc))
        return False
    logger.info("mcp_catalog_view_installed", gateway=gateway_url)
    return True


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = _parse_args(raw_argv)
    _configure_logging_for_transport(args.transport)
    if (args.reload or _env_flag("METAFORGE_MCP_RELOAD")) and not _env_flag(
        "METAFORGE_MCP_RELOAD_CHILD"
    ):
        if args.transport == "stdio":
            # A restarted stdio server would lose its client's pipe.
            logger.warning("mcp_reload_ignored", reason="stdio transport")
        else:
            return _run_with_reload(raw_argv)
    _install_gateway_machine_view()
    _install_gateway_catalog_view()

    # Bootstrap and stdio loop must share one asyncio event loop because
    # remote adapters open aiohttp ClientSessions during bootstrap that
    # are bound to that loop's selector — closing the loop between
    # bootstrap and run_stdio leaves the sessions orphaned and any
    # subsequent ``send`` returns an empty/error response (MET-373).
    if args.transport == "stdio":

        async def _stdio() -> None:
            (
                server,
                twin,
                knowledge_service,
                memory_store,
                insight_store,
                cc_store,
            ) = await _bootstrap(args)
            try:
                await run_stdio(server)
            finally:
                # Release remote adapters' aiohttp ClientSessions -- otherwise
                # only reclaimed by GC at interpreter exit, logging an
                # "Unclosed client session" warning on every restart.
                if server.tool_registry is not None:
                    await server.tool_registry.close_all()
                # MET-425: release the Neo4j driver / backing-store
                # resources so subprocess respawns from the UAT harness
                # don't see "address in use" or ResourceWarning leaks.
                await twin.aclose()
                # MET-433: same hygiene for the LightRAG pgvector pool.
                await _close_knowledge_service(knowledge_service)
                # MET-453: same hygiene for the memory pgvector pool.
                await _close_memory_store(memory_store)
                # MET-477 / G1: same hygiene for the insight pgvector pool.
                await _close_insight_store(insight_store)
                # MET-436: same hygiene for the component catalog pgvector pool.
                await _close_component_catalog_store(cc_store)

        asyncio.run(_stdio())
    else:
        # MET-477 / G3: bootstrap + uvicorn share one event loop so
        # asyncpg pools created during ``_bootstrap`` stay bound to
        # the loop that uvicorn serves requests on. The previous
        # ``asyncio.run(_bootstrap) ... run_http() ... asyncio.run(_close_*)``
        # pattern destroyed the bootstrap loop before uvicorn's loop
        # started — every subsequent memory.* / list_insights query
        # failed with "another operation is in progress" because the
        # asyncpg pool was bound to a dead loop.
        async def _http_main() -> None:
            server, twin, kb_svc, mem_store, ins_store, cc_store = await _bootstrap(args)
            try:
                await serve_http_async(
                    server,
                    args.host,
                    args.port,
                    enable_sse=args.transport == "sse",
                )
            finally:
                if server.tool_registry is not None:
                    await server.tool_registry.close_all()
                await twin.aclose()
                await _close_knowledge_service(kb_svc)
                await _close_memory_store(mem_store)
                await _close_insight_store(ins_store)
                await _close_component_catalog_store(cc_store)

        asyncio.run(_http_main())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
