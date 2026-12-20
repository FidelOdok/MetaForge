"""``UnifiedMcpServer`` — aggregates every adapter into one MCP process (MET-337).

Each adapter under ``tool_registry/tools/`` already extends
``McpToolServer`` with its own ``register_tool(...)`` calls and tool
handlers. This module composes them: one process holds the full set,
serves a single ``tool/list`` (across every adapter), and routes
``tool/call`` to the right handler by tool-id prefix
(``knowledge.*`` → ``KnowledgeServer``, ``cadquery.*`` →
``CadqueryServer``, etc.).

The class is transport-agnostic — feed it raw JSON-RPC text and get
back JSON-RPC text. ``__main__.py`` wraps it with a stdio reader/writer
loop or a FastAPI HTTP/SSE app.

Why we don't subclass ``McpToolServer``: that class carries a single
``adapter_id`` and version, and its ``health/check`` reports per-adapter
state. The unified server roll-up needs different shapes for both, so
composition (this class holds a list of adapter servers) is cleaner
than inheritance.
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import inspect
import json
import os
import re
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import structlog

from mcp_core.annotations import annotations_for
from mcp_core.approval_hold import (
    DEFAULT_ELICITATION_WAIT_SECONDS,
    HoldNotifier,
    approval_key,
    hold_notice_text,
    hold_window_seconds,
    progress_interval_seconds,
    progress_notification,
    tool_approval_ttl_seconds,
)
from mcp_core.auth import UNKNOWN_AUTH, AuthPosture
from mcp_core.deeplinks import DeepLinkBuilder, approval_url, links_for
from mcp_core.elicitation import (
    ELICITATION_PROTOCOL_VERSION,
    ElicitationUnavailableError,
    Elicitor,
    ElicitResult,
    ask_on_hold,
    declares_form_elicitation,
    elicitation_gate,
    inline_approver,
    prompt_lifetime,
)
from mcp_core.guardrails import (
    APPROVED_BY_ARG,
    DELEGATED_AGENT_ARG,
    DELEGATED_ONLY_TOOLS,
    REQUIRE_PART_COLOURS_ARG,
    UPLOAD_DECISION_TOOLS,
    ApprovalAsk,
    ApprovalGateFn,
    ApprovalHandedOffError,
    ApprovalLedger,
    ApprovalLedgerUnavailableError,
    ApprovalNotConfiguredError,
    ApprovalOutcome,
    ApprovalRejectedError,
    ApprovalResolution,
    Approver,
    ApproverArgumentRejectedError,
    Caller,
    HumanAuthorityRequiredError,
    NotDelegatedError,
    ReleaseNotDelegatedError,
    approvals_off,
    decide,
    delegable_library_write,
    human_authority_delegated,
    never_auto_approved,
    owner_delegable,
    records_approver,
    reject_caller_supplied_approver,
    release_delegated,
    requires_human_authority,
    requires_release_delegation,
    resolve_approval,
    strip_reserved_arguments,
)
from mcp_core.mrtr import (
    MRTR_METHODS,
    InputRequiredError,
    InvalidRequestStateError,
    MrtrContext,
    StateSigner,
    call_digest,
    current_mrtr,
    input_required_result,
    mrtr_elicitor,
    mrtr_gate,
    with_mrtr,
)
from mcp_core.profiles import (
    FULL_PROFILE,
    PROFILES,
    UnknownProfileError,
    resolve_profile,
    tools_for_profile,
)
from mcp_core.protocol import (
    AUTH_DENIED,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    RESOURCE_NOT_FOUND,
    TOOL_EXECUTION_ERROR,
)
from mcp_core.protocol_versions import (
    CACHE_HINTS,
    LEGACY_PROTOCOL_VERSIONS,
    META_CLIENT_CAPABILITIES,
    META_CLIENT_INFO,
    META_ERROR,
    META_SERVER_INFO,
    META_SESSION_HANDLE,
    META_SUBSCRIPTION_ID,
    MINTING_TOOLS,
    SESSION_ARGUMENT,
    SESSION_ARGUMENT_SCHEMA,
    UNSUPPORTED_PROTOCOL_VERSION,
    ModernRequest,
    current_modern_request,
    is_legacy_error_code,
    is_modern,
    modern_error_code,
    modern_meta_problem,
    request_protocol_version,
    subscription_problem,
    supported_versions,
    unsupported_version_data,
    with_modern_request,
)
from mcp_core.resources import ResourceUriError, parse_resource_uri
from mcp_core.service_auth import (
    ServiceRunVerifier,
    ServiceScopeError,
    verify_service_key,
)
from mcp_core.workflows import WORKFLOWS, prompt_body, prompt_manifest
from metaforge.mcp.capture import SessionCapture
from metaforge.mcp.project_scope import McpProjectScoper, ProjectScopeError
from metaforge.mcp.standing_prompts import MAX_PROMPT_SECONDS, StandingPrompts
from metaforge.version import package_version
from observability.tracing import get_tracer
from skill_registry.geometry_stash import GeometryStash
from tool_registry.bootstrap import bootstrap_tool_registry
from tool_registry.mcp_server.handlers import (
    ResourceNotFoundError,
    ResourceReadError,
    ToolHandlerError,
    ToolNotFoundError,
    make_error,
    make_success,
)
from tool_registry.mcp_server.server import McpToolServer
from tool_registry.registry import ToolRegistry

logger = structlog.get_logger(__name__)

#: Sessions remembered as answering prompts for the person (see ``_unattended_key``).
_MAX_UNATTENDED_SESSIONS = 4096
tracer = get_tracer("metaforge.mcp.server")


# JSON-RPC error codes (mirrors ``tool_registry.mcp_server.server`` so
# clients see consistent codes regardless of which entry point they hit).
# FORGE-388: one error-code table, imported rather than restated. These
# used to be redefined here, and `_AUTH_DENIED = -32002` collided with
# both `mcp_core.protocol.TOOL_TIMEOUT` and the code the MCP spec assigns
# to "Resource not found". A second copy of a table is a copy that can
# disagree, and this one did.
_INVALID_REQUEST = INVALID_REQUEST
#: FORGE-724: how long a pending-approvals answer is reused across calls, and
#: how many sessions' "already told" sets are kept.
_APPROVAL_NOTICE_TTL_SECONDS = 15.0
#: FORGE-745: tools a project's approval policy may approve without a person.
#: The gateway decides whether it does; this only saves asking for the rest.
POLICY_APPROVABLE_TOOLS = frozenset({"phase.claim"})
#: FORGE-741 / FORGE-780: how long a held call still waits on the dashboard
#: before it returns, in case the person is already looking; well inside the
#: shortest client tool timeout seen (Claude Code's 120 s). The hold itself
#: lasts ``METAFORGE_TOOL_APPROVAL_TTL_S`` (1 hour by default, the cap).
HANDOFF_WAIT_SECONDS = 20.0
HANDOFF_POLL_SECONDS = 1.0
#: FORGE-780: how long a held call waits on the client's own prompt before it
#: returns. The prompt stays open after this (see ``StandingPrompts``) and an
#: answer to it still lands on the approval record.
ELICITATION_WAIT_SECONDS = DEFAULT_ELICITATION_WAIT_SECONDS
#: Held calls per session watched for a decision, to tell the agent once.
_WATCHED_HOLDS_PER_SESSION = 8
#: How many approvals the server puts to one session's person by itself at a
#: time (prompts it raised unasked that are still open). The rest wait for a
#: later reply, so a session that arrives to twenty pending items is not
#: handed twenty prompts at once.
AUTO_PROMPTS_OPEN_PER_SESSION = 3
#: How much longer the transport waits on a kept-open prompt than the prompt
#: lives, so it is the server that withdraws it at expiry, with that reason.
_PROMPT_TRANSPORT_GRACE = 30.0
_APPROVAL_NOTICE_SESSIONS = 512
_METHOD_NOT_FOUND = METHOD_NOT_FOUND
_TOOL_EXECUTION_ERROR = TOOL_EXECUTION_ERROR
_RESOURCE_NOT_FOUND = RESOURCE_NOT_FOUND
_AUTH_DENIED = AUTH_DENIED


# MET-503: returned in the ``initialize`` handshake so any MCP client learns
# how to drive MetaForge on connect — the conventions that aren't discoverable
# from tool schemas alone. Kept self-contained (it's the only channel every
# client is guaranteed to receive; a remote/other-repo client cannot open repo
# files), with deeper docs linked by public URL rather than filesystem path.
_SERVER_INSTRUCTIONS = """\
MetaForge is a local-first control plane for hardware design. You drive these \
tools to turn engineer intent into reviewable, manufacturable deliverables \
(schematics, BOMs, CAD/FEA, design decisions) recorded in a versioned Digital Twin.

Operating rules:
- Read-only by default. Reads (twin.get_node, twin.thread_for, knowledge.search, \
*.get_properties) are safe. Writes — mutating the twin, creating work products, \
recording decisions — need explicit user intent; don't perform them unprompted.
- Each tool result is an envelope: check `status` ("ok"/"error") and read the \
`data` field for the payload. Adapter tools (cadquery, calculix, freecad, kicad) \
may return error code -32001 when their containers are down — report it, don't \
retry blindly.
- Scope work to a project: create or fetch one with project.create / project.get \
/ project.list, and pass its `project_id` when ingesting knowledge or recording \
decisions.

Your work is captured for review:
- Every tool call you make is auto-captured server-side as an action.
- BEFORE working on a project, set the active project so your actions attribute \
correctly: run `metaforge-capture use <project_id>` (CLI) or call session.start \
with the project_id. If you don't know which project, ask the user. With no \
active project, capture stays unbound.
- session.start also scopes your later tool calls to that project. It tells \
you whether that took effect: if it returns `project_scope_bound: false`, \
the scope did NOT stick and you must keep passing project_id explicitly on \
every call that takes one. Most clients get a sticky scope automatically \
(stdio, or any HTTP client echoing the Mcp-Session-Id this server issues at \
initialize); a client doing neither gets `false`. A 2026-07-28 client gets a \
session_handle back instead: pass it as `metaforge_session` on every later call, \
or calls with no project_id argument name no project and the project's approval \
policy cannot decide them.
- Record design choices with twin.record_decision (title, rationale, alternatives) \
so they persist as typed, reviewable decisions.
- Capturing your reasoning (not just actions) is an optional client-side add-on \
(Claude Code hooks or a transcript tailer): \
https://github.com/FidelOdok/MetaForge/blob/main/docs/session-capture.md

Full tool catalog and Phase-1 limits: \
https://github.com/FidelOdok/MetaForge/blob/main/docs/capability-matrix.md"""


#: How many in-result questions' first-asked times are remembered.
_MAX_ASKED_AT = 2048


def _notice_label(item: dict[str, Any]) -> str:
    """An approval as the notice names it: title, what it is about, its id.

    "Tool call: project.create" alone named a different pending item than the
    one an agent had just made, and it told the person a leftover belonged to
    their new project. The arguments and the id tell them apart.
    """
    title = str(item.get("title") or item.get("kind") or "approval")
    raw_detail = item.get("detail")
    detail: dict[str, Any] = raw_detail if isinstance(raw_detail, dict) else {}
    raw_args = detail.get("arguments")
    args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
    shown = []
    for key in ("name", "title", "project_id", "obj_id"):
        value = args.get(key)
        if value not in (None, ""):
            text = str(value)
            shown.append(f"{key}={text[:40] + '...' if len(text) > 40 else text}")
        if len(shown) == 2:
            break
    about = f" ({', '.join(shown)})" if shown else ""
    ident = f" [{item.get('id')}]" if item.get("id") else ""
    return f"{title}{about}{ident}"


class PromptNotFoundError(Exception):
    """``prompts/get`` named a workflow that does not exist (FORGE-340)."""


@dataclass(frozen=True)
class ApprovalRecord:
    """That a call was held, and how it ended (FORGE-417).

    A held-then-approved write returned a plain success envelope, identical
    to one that was never held. The agent read that and told the user "writes
    from this external harness are not being held for approval" -- false, and
    contradicted by the gateway ledger entry sitting right there. The
    guardrail worked; the client had no way to know, so the model filled the
    gap with a guess.

    This is what the result needs to carry for that claim to be checkable.
    """

    outcome: str
    route: str
    held_seconds: float
    approval_id: str | None = None
    approver: str | None = None
    approver_verified: bool = False

    def as_meta(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "held": True,
            "outcome": self.outcome,
            "route": self.route,
            "heldSeconds": round(self.held_seconds, 3),
        }
        if self.approval_id:
            out["approvalId"] = self.approval_id
        if self.approver:
            out["approvedBy"] = self.approver
            out["approverVerified"] = self.approver_verified
        return out

    def as_sentence(self) -> str:
        """One line the model will actually read.

        `_meta` is the right home for structured facts, but a model reads the
        text content. Putting it only in `_meta` is how this stayed invisible:
        the information was technically present and never looked at.
        """
        who = f" by {self.approver}" if self.approver else ""
        ident = f" (approval {self.approval_id})" if self.approval_id else ""
        unverified = "" if self.approver_verified or not self.approver else ", identity unverified"
        # Where the person answered, in words: "via elicitation" read to a
        # model like something automatic, and it told the person their
        # approvals were being accepted without them.
        place = {
            "elicitation": "in the person's approval prompt in this client",
            "dashboard": "on the MetaForge dashboard",
            "retry": "earlier (on the dashboard or in a prompt), and used by this identical call",
            "policy": "by the project's approval policy",
        }.get(self.route, f"via {self.route}")
        return (
            f"This write was held for human approval and was {self.outcome}"
            f"{who}{ident} {place}, {self.held_seconds:.0f}s after it was first asked"
            f"{unverified}."
        )


_TOOL_TOKEN = re.compile(r"`?\b([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+)\b`?")


def _absent_tool_notes(
    text: str, registered: set[str], served: set[str] | None, profile: str | None
) -> list[str]:
    """Say so when a refusal names a tool this connection cannot call (R10).

    A refusal that says "use twin.commit_geometry" to a client whose profile
    leaves that tool out sends it looking for a tool it will never find. Only
    tokens under a registered tool's namespace count, so ``image.png`` or
    ``a.b`` in a message is never taken for a tool.
    """
    namespaces = {t.split(".", 1)[0] for t in registered}
    notes: list[str] = []
    seen: set[str] = set()
    for name in _TOOL_TOKEN.findall(text):
        if name in seen or name.split(".", 1)[0] not in namespaces:
            continue
        seen.add(name)
        if name not in registered:
            notes.append(f"{name} is not a tool on this server.")
        elif served is not None and name not in served:
            notes.append(
                f"{name} is not on this connection (profile {profile!r} leaves it out): "
                "connect with a profile that has it, or ask the person to run that step."
            )
    return notes


def _tool_error_text(
    exc: ToolHandlerError,
    registered: set[str] | None = None,
    served: set[str] | None = None,
    profile: str | None = None,
) -> str:
    """What the model should read when a tool refuses (FORGE-419).

    The details are the actionable part and often the whole fix, so they lead.
    The tool id is named because a transcript shows several calls and an
    unattributed error is a guess about which one failed.
    """
    details = (exc.details or "").strip()
    if not details:
        # Better than an empty string, and says what to do about it rather
        # than leaving the agent to infer a cause that was never recorded.
        return (
            f"{exc.tool_id} failed, and the handler gave no reason. "
            "This is a server-side gap, not something to fix by changing the "
            "arguments -- retrying the same call will fail the same way."
        )
    text = f"{exc.tool_id} failed: {details}"
    if registered:
        notes = _absent_tool_notes(details, registered, served, profile)
        if notes:
            text += "\n\n" + " ".join(notes)
    return text


class UnifiedMcpServer:
    """Holds a set of ``McpToolServer`` adapters and dispatches across them.

    Construction is decoupled from boot: build the server with already-
    initialised adapters (see ``build_unified_server``). That keeps unit
    tests fast — they can supply lightweight stub adapters without
    touching the real tool_registry bootstrap path.
    """

    def __init__(
        self,
        adapters: list[McpToolServer],
        version: str | None = None,
        session_capture: SessionCapture | None = None,
        tool_registry: ToolRegistry | None = None,
        profile: str | None = None,
        reloads: bool = False,
        caller: Caller = Caller.UNTRUSTED,
        approval_gate: ApprovalGateFn | None = None,
        approval_ledger: ApprovalLedger | None = None,
        exempt_local_writes: bool = True,
        auth_posture: AuthPosture | None = None,
        elicitor: Elicitor | None = None,
        dashboard_url: str | None = None,
        metrics: Any = None,
    ) -> None:
        self._adapters = list(adapters)
        # FORGE-724: pending-approval notices on tool results (off until attached).
        self._approvals_lister: Any = None
        # Records a person's answer to an approval prompt, like approvals.decide
        # (``service.decide``). None: the server never prompts unasked.
        self._approvals_decider: Any = None
        self._approvals_told: dict[str, set[str]] = {}
        # FORGE-780: this session's held calls not yet decided, approval id ->
        # tool, so the next reply after one is approved can say so.
        self._watched_holds: dict[str, dict[str, str]] = {}
        self._pending_cache: dict[str | None, tuple[float, list[dict[str, Any]]]] = {}
        # FORGE-339: when set, ``tools/list`` serves only this profile's
        # tools. Validated here rather than on first request — a typo in a
        # start-up flag should stop the server, not quietly serve a profile
        # nobody asked for or, worse, serve everything.
        if profile is not None:
            resolve_profile(profile)  # raises UnknownProfileError
        self._profile = profile
        # FORGE-359: who is on the other end, and how a write gets authorised.
        # `caller` is set per transport: stdio is the engineer at the
        # machine, anything remote is not.
        #
        # FORGE-387: the default was LOCAL and **no transport ever set it**,
        # so every HTTP caller was treated as the engineer at the keyboard
        # and `exempt_local_writes` waved their writes straight through. The
        # approval table F1 documents never fired over HTTP at all. A
        # default that is the most permissive value is how that happens
        # quietly, so the default is now the most conservative one and the
        # transports declare what they actually are.
        self._caller = caller
        # FORGE-487: the design-flow worker's credential and the authority
        # that says whether the run it names is real. Both None = the feature
        # is off and every caller keeps the classification the transport
        # gave it.
        self._service_key: str | None = None
        self._service_verifier: ServiceRunVerifier | None = None
        # FORGE-584: confirms a session's claimed phase task. None = the
        # owner has not turned client-task writes on, and a client working a
        # task stays an ordinary caller whose writes are held.
        self._client_task_verifier: Any = None
        self._approval_gate = approval_gate
        # FORGE-473: where an inline (elicitation) hold is written down, so it
        # has an approval id and an approver like a dashboard one. None keeps
        # the old behaviour: inline answers leave no ledger entry.
        self._approval_ledger = approval_ledger
        # FORGE-601: signs the state a returned question carries. A fixed
        # METAFORGE_MCP_STATE_KEY lets a question outlive a restart.
        _state_key = os.environ.get("METAFORGE_MCP_STATE_KEY", "").strip()
        self._mrtr_signer = StateSigner(_state_key.encode() if _state_key else None)
        # FORGE-417: call id -> how its approval ended, read once by the
        # MCP envelope and popped. Bounded by that pop; see _remember_hold.
        self._approval_records: dict[str, ApprovalRecord] = {}
        # When each in-result question was first asked: the answer comes back
        # on a later request, so that request alone measures only itself
        # (it said "after 0.1s", which read as nobody having looked).
        self._asked_at: dict[str, float] = {}
        self._exempt_local_writes = exempt_local_writes
        # The installed release (stamped by the release workflow), unless a
        # caller names one. It used to be a literal "0.1.0".
        self._version = version or package_version()
        # FORGE-332: what the transport in front of us enforces. Only the
        # transport knows, so it tells us; None means nobody said, and the
        # health report says exactly that rather than guessing "open".
        self._auth_posture = auth_posture
        # FORGE-360: the transport's channel back to the client, if it has
        # one. Held rather than used -- whether we may actually ask depends
        # on what the client said at initialize.
        self._elicitor = elicitor
        # The sessions whose client answered a prompt for the person instead
        # of showing it to them. Such a session is from then on treated as one
        # that cannot be asked, so its held writes queue where someone can see
        # them. Per session, not per server: one HTTP sidecar serves many
        # clients from this one object, and a flag on the server let one
        # client's auto-decline stop every other client being asked.
        self._elicitation_unattended: set[str] = set()
        # FORGE-465: the transport's way to send a notification for the call
        # being handled (progress on a held write). None: nothing can be
        # sent, so a held write gets the window that fits a client's own
        # tool timeout.
        self._notifier: HoldNotifier | None = None
        # FORGE-371: where the dashboard is served from, so a result can
        # carry a link to the view that shows it. None means no links at
        # all -- a guessed localhost URL is worse than none, because the
        # agent states it with the same confidence either way.
        self._deeplinks = DeepLinkBuilder(dashboard_url)
        # FORGE-379: MetricsCollector, or None. The MCP surface is where
        # every external harness meets MetaForge and it had no metrics at
        # all -- "which plugin tool is failing, for whom" was a question
        # you answered by reading Loki by hand.
        self._metrics = metrics
        # Approval prompts kept open on a client past the call that raised
        # them, until the approval is decided anywhere or expires.
        self._standing = StandingPrompts(metrics=metrics)
        # FORGE-859: a signed-in account's calls confined to its projects.
        # None (the default, and every deployment without an identity login
        # whose provider can answer for projects) leaves every call as it was.
        self._project_scoper: McpProjectScoper | None = None
        self._ownership_sources: dict[str, Any] = {}
        # Whoever last completed the `initialize` handshake. Reported by
        # health/check so a version-skew question has an answer other than
        # "ask the user what they are running".
        self._client_info: dict[str, Any] | None = None
        self._client_protocol: str | None = None
        self._client_capabilities: dict[str, Any] = {}
        # FORGE-930: the digest of the tool set every call result carries.
        self._tool_set_digest: str | None = None
        self._tool_set_task: asyncio.Task[None] | None = None
        self._negotiated_protocol = self._DEFAULT_PROTOCOL_VERSION
        self._start_time = datetime.now(UTC)
        # Held only so the process shutdown path can call close_all() and
        # release remote adapters' aiohttp ClientSessions -- unused by
        # dispatch, which goes through _tool_index/_adapters below.
        self.tool_registry = tool_registry
        # MET-496: when set, every tool call is recorded into the agent
        # session store as an action/error event. None = capture off.
        self._capture = session_capture
        # Commit-by-reference stash: remembers freecad.export_model STEP output so
        # twin.commit_geometry can be called with just (session_id, obj_id).
        self._geom_stash = GeometryStash()
        # FORGE-409: health was reachable only as a JSON-RPC method, so the
        # doctor command told the agent to call something a harness cannot
        # call. This adapter exposes the same report as a `health.check` tool
        # and a `metaforge://health` resource. Appended here rather than
        # supplied by a caller because the report is about *this server* --
        # which adapters answered, what protocol was negotiated -- and no
        # caller is in a position to assemble it.
        from metaforge.mcp.health_adapter import HealthServer

        # FORGE-411: the gateway runs under uvicorn's reloader and picks the
        # mounted source up; this server calls uvicorn programmatically and
        # does not. That difference is the whole staleness question, so it is
        # recorded rather than guessed.
        self._reloads = reloads

        self._health_adapter = HealthServer(self._health_check)
        self._adapters = [*self._adapters, self._health_adapter]

        # tool_id → adapter (built once at construction; tool sets are
        # static after each adapter's ``__init__``).
        self._tool_index: dict[str, McpToolServer] = {}
        #: Compiled output-schema validators, one per tool, built on first use.
        self._output_validators: dict[str, Any] = {}
        for adapter in self._adapters:
            for tool_id in adapter.tool_ids:
                if tool_id in self._tool_index:
                    raise ValueError(
                        f"Tool id collision: {tool_id!r} registered by "
                        f"both {self._tool_index[tool_id].adapter_id!r} "
                        f"and {adapter.adapter_id!r}"
                    )
                self._tool_index[tool_id] = adapter
        logger.info(
            "unified_mcp_initialised",
            adapter_count=len(self._adapters),
            tool_count=len(self._tool_index),
            adapter_ids=[a.adapter_id for a in self._adapters],
        )

    def _domain_adapters(self) -> list[McpToolServer]:
        """Every adapter except the server's own health reporter."""
        return [a for a in self._adapters if a is not getattr(self, "_health_adapter", None)]

    def attach_elicitor(self, elicitor: Elicitor) -> None:
        """Give this server a way to put a question to the connected client.

        Set by the transport for the same reason the auth posture is: only
        the transport has a channel back. A transport with no
        server-to-client direction never calls this, and ``can_elicit``
        stays False -- which is the honest state, not a degraded one.
        """
        self._elicitor = elicitor

    def attach_notifier(self, notifier: HoldNotifier) -> None:
        """Give this server a way to notify the client of the current call.

        FORGE-465. Set by the transport, like the elicitor, because only the
        transport has a channel back. Used to tell a client its call is held
        and to keep its timeout from expiring while a person decides.
        """
        self._notifier = notifier

    def declare_caller(self, caller: Caller) -> None:
        """Say who is on the other end of this transport (FORGE-387).

        Set alongside the auth posture, and for the same reason: only the
        transport knows. Not calling it leaves the conservative default,
        which holds writes rather than running them.
        """
        self._caller = caller
        logger.info("unified_mcp_caller", caller=caller.value)

    def attach_service_auth(self, key: str | None, verifier: ServiceRunVerifier | None) -> bool:
        """Enable the design-flow service caller (FORGE-487). Returns whether it is on.

        On only when there is both a usable key and something to verify runs
        with. Either missing leaves it off, which is the safe state: the
        worker is then an ordinary untrusted caller and its writes are held.
        """
        from mcp_core.service_auth import service_key_is_usable

        usable = service_key_is_usable(key)
        if key and not usable:
            logger.warning(
                "mcp_service_key_too_short",
                detail="METAFORGE_MCP_SERVICE_KEY is set but too short to use; the "
                "design-flow service caller stays off",
            )
        if usable and verifier is None:
            logger.error(
                "mcp_service_caller_no_verifier",
                detail="a service key is set but there is no gateway to verify runs "
                "against (METAFORGE_GATEWAY_URL); the service caller stays off",
            )
        enabled = usable and verifier is not None
        self._service_key = key if enabled else None
        self._service_verifier = verifier if enabled else None
        logger.info("mcp_service_caller", enabled=enabled)
        return enabled

    async def authenticate_service_caller(
        self, ctx: Any, presented_key: str | None, inbound: Any
    ) -> Any:
        """Decide whether this HTTP call is the design-flow service (FORGE-487).

        Returns the context to run the call under:

        * no key, a wrong key, or the feature off: ``ctx`` unchanged, so the
          call is exactly as untrusted as before and its writes are held;
        * a right key but a run that is not running, or in another project,
          or that the gateway could not be asked about: ``service_refusal``
          set, and every tool call under it is refused. Demoting to a held
          write would park it for a human who is not there;
        * a right key and a verified run: ``service_verified``, which makes
          the call's caller ``Caller.SERVICE``.

        Only ``tools/call`` is examined, so listing tools costs no gateway
        round trip and a stale run cannot block discovery.
        """
        if not presented_key or self._service_key is None:
            return ctx
        method = inbound.get("method") if isinstance(inbound, dict) else None
        if method not in ("tools/call", "tool/call"):
            return ctx
        if not verify_service_key(presented_key, self._service_key):
            # Wrong key: untrusted, not refused. Whoever sent it gets what an
            # anonymous caller gets; refusing would tell them the key is close.
            logger.warning("mcp_service_key_rejected", run_id=ctx.run_id)
            return ctx
        run_id, project_id = ctx.run_id, ctx.project_id
        if not run_id or project_id is None:
            return ctx.model_copy(
                update={
                    "service_refusal": "a service call must name its run and its project "
                    "(X-MetaForge-Run and X-MetaForge-Project)"
                }
            )
        assert self._service_verifier is not None  # enabled implies a verifier
        try:
            grant = await self._service_verifier.verify(run_id, str(project_id))
        except ServiceScopeError as exc:
            logger.warning("mcp_service_call_out_of_scope", run_id=run_id, reason=exc.reason)
            return ctx.model_copy(update={"service_refusal": exc.reason})
        except Exception as exc:  # noqa: BLE001 - fail closed, with the reason
            logger.error("mcp_service_run_unverifiable", run_id=run_id, error=str(exc))
            return ctx.model_copy(
                update={
                    "service_refusal": "the gateway could not confirm the run "
                    f"({type(exc).__name__}); service writes fail closed"
                }
            )
        if grant is None:
            logger.info("mcp_service_call_no_approved_version", run_id=run_id)
            return ctx
        return ctx.model_copy(
            update={
                "service_verified": True,
                "actor_id": f"service:design-flow:{grant.run_id}",
                "actor_verified": False,
            }
        )

    def attach_ownership_sources(self, **sources: Any) -> None:
        """What owner lookups may read: the twin, the agent-session store, the
        project backend (FORGE-859). Supplied by the bootstrap, which built them."""
        self._ownership_sources.update({k: v for k, v in sources.items() if v is not None})

    def attach_project_scope(
        self,
        authorizer: Any,
        *,
        gateway_url: str | None = None,
        library_in_process: bool = True,
    ) -> McpProjectScoper:
        """Confine signed-in accounts to their projects (FORGE-859, part B).

        ``authorizer`` is the deployment's auth provider, which implements
        :class:`~api_gateway.auth.scope.ProjectAuthorizer`. Called by the HTTP
        transport only when the OAuth login binds tokens to a verified
        subject; any other caller is unaffected.
        """
        from metaforge.mcp.project_scope import sidecar_owner_lookups

        sources = self._ownership_sources
        backend = sources.get("project_backend")
        lookups = sidecar_owner_lookups(
            twin=sources.get("twin"),
            agent_session_store=sources.get("agent_session_store"),
            approvals_lister=getattr(self, "_approvals_lister", None),
            gateway_url=gateway_url,
        )
        self._project_scoper = McpProjectScoper(
            authorizer,
            lookups,
            library_in_process=library_in_process,
            project_deleter=getattr(backend, "delete_project", None),
            metrics=self._metrics,
        )
        logger.info(
            "mcp_project_scope_enabled",
            lookups=sorted(lookups),
            library_in_process=library_in_process,
        )
        return self._project_scoper

    @property
    def project_scoper(self) -> McpProjectScoper | None:
        return self._project_scoper

    def _effective_caller(self) -> Caller:
        """Who is calling *this* request: the transport's answer, or the service."""
        try:
            from mcp_core.context import current_context

            ctx = current_context()
            if ctx.service_verified:
                return Caller.SERVICE
            if ctx.client_task_verified:
                return Caller.CLIENT_TASK
        except Exception:  # noqa: BLE001 - no context means the transport's answer
            pass
        return self._caller

    def attach_approval_notices(self, lister: Any, decider: Any = None) -> None:
        """Mention new pending approvals on tool results (FORGE-724).

        ``lister`` is the ``approvals.list`` binding: ``(project_id | None) ->
        [item dict, ...]``. Gates and held writes from a server-run flow only
        reached the dashboard, so a person working in a client never heard of
        them. With this on, the first tool result after an approval appears
        carries one sentence saying so, once per item per session.

        ``decider`` is the ``approvals.decide`` binding (``service.decide``).
        With it, a client that can show a prompt is also asked: each such
        approval is put to the person once per session, and the prompt stays
        open until it is decided anywhere or expires.
        """
        self._approvals_lister = lister
        self._approvals_decider = decider

    async def _approval_notice(self, tool_name: str) -> tuple[str, int] | None:
        """One sentence about approvals this session has not been told of, or None."""
        lister = getattr(self, "_approvals_lister", None)
        if lister is None or tool_name.startswith("approvals.") or tool_name == "flow.await_gate":
            return None
        from mcp_core.context import current_context

        ctx = current_context()
        if ctx is not None and ctx.service_verified:
            return None  # the design-flow worker: nobody to tell
        session = str(ctx.session_id) if ctx is not None else "default"
        project = str(ctx.project_id) if ctx is not None and ctx.project_id else None
        try:
            now = time.monotonic()
            cache = self._pending_cache.get(project)
            if cache is not None and now - cache[0] < _APPROVAL_NOTICE_TTL_SECONDS:
                items = cache[1]
            else:
                items = [
                    i for i in await lister(project) if i.get("status", "pending") == "pending"
                ]
                self._pending_cache[project] = (now, items)
        except Exception as exc:  # noqa: BLE001 - a notice must never fail a tool call
            logger.debug("approval_notice_unavailable", error=str(exc))
            return None
        # FORGE-859: a signed-in account hears only of its own projects' items,
        # and of its own requests that name no project yet.
        if self._project_scoper is not None and ctx is not None:
            visible = await self._project_scoper.visible_projects(ctx)
            if visible is not None:
                from mcp_core.context import is_requester

                items = [
                    i
                    for i in items
                    if str(i.get("project_id") or "") in visible
                    or (
                        not i.get("project_id")
                        and ctx.actor_verified
                        and is_requester(i.get("requester"), ctx.actor_id)
                    )
                ]
        # Put what this session's person has not been asked about to them, in
        # a prompt, where the client can show one. The sentence below still
        # goes out, for the agent and for a client that cannot.
        await self._prompt_unasked(session, ctx, items)
        told = self._approvals_told.setdefault(session, set())
        if len(self._approvals_told) > _APPROVAL_NOTICE_SESSIONS:
            self._approvals_told.pop(next(iter(self._approvals_told)))
        live = {str(i.get("id")) for i in items}
        told &= live
        new = [i for i in items if str(i.get("id")) not in told]
        if not new:
            return None
        told |= live
        titles = "; ".join(_notice_label(i) for i in new[:3])
        more = f" and {len(new) - 3} more" if len(new) > 3 else ""
        total = len(items)
        sentence = (
            f"MetaForge: {total} approval{'s' if total != 1 else ''} waiting for a person "
            f"({len(new)} new: {titles}{more}). Tell the person. They can decide them here with "
            "/metaforge:approvals in Claude Code (approvals.list, then approvals.decide puts one "
            "to them), by typing /metaforge/approve or /metaforge/decline in opencode, or in the "
            "dashboard. You cannot decide them yourself, and never type those commands."
        )
        logger.info("approval_notice_added", session=session, pending=total, new=len(new))
        return sentence, total

    def _prompt_outlives_call(self) -> bool:
        """Whether a prompt to this connection can stay open after the call.

        An elicitor that knows (the HTTP one) answers per session: only an
        open ``GET /mcp`` qualifies. One that does not say (stdio) has a
        single long-lived channel, so it does.
        """
        persistent = getattr(self._elicitor, "persistent", None)
        if callable(persistent):
            return bool(persistent())
        return self._elicitor is not None

    async def _prompt_unasked(self, session: str, ctx: Any, items: list[dict[str, Any]]) -> None:
        """Put pending approvals this session was never asked about to its person.

        The same question ``approvals.decide`` asks, offering only the
        decisions the item allows, with a reason where one is required, and
        the answer recorded the same way. Each item is asked once per session,
        at most :data:`AUTO_PROMPTS_OPEN_PER_SESSION` at a time, and only
        items this call may see (``approvals.list``'s rule). The prompt stays
        open until the item is decided anywhere or expires; the call this
        reply belongs to does not wait for it.
        """
        decider = self._approvals_decider
        elicitor = self._elicitor
        if decider is None or elicitor is None or not items:
            return
        # A returned question (2026-07-28) cannot outlive its request, and a
        # client that cannot be asked gets the notice alone.
        if current_modern_request() is not None or not self.can_elicit:
            return
        # Nowhere for it to wait after this call returns: the notice alone.
        if not self._prompt_outlives_call():
            return
        from tool_registry.tools.design_flow.approvals import (
            approval_question,
            is_promptable,
            record_answer,
        )

        room = AUTO_PROMPTS_OPEN_PER_SESSION - self._standing.open_count(session)
        if room <= 0:
            return
        unattended_key = self._unattended_key()
        prompted: list[str] = []
        with tracer.start_as_current_span("mcp.approval_prompt_unasked") as span:
            for item in items:
                if len(prompted) >= room:
                    break
                approval_id = str(item.get("id") or "")
                if not approval_id or self._standing.asked(session, approval_id):
                    continue
                allows = getattr(ctx, "allows_approval", None)
                if callable(allows) and not allows(item):
                    continue
                if not is_promptable(item):
                    continue
                lifetime = _item_prompt_lifetime(item)
                if lifetime <= 0:
                    continue
                message, schema = approval_question(item, None)
                # Taken now: the answer arrives on another request.
                approver = inline_approver()
                with prompt_lifetime(lifetime + _PROMPT_TRANSPORT_GRACE):
                    question: asyncio.Task[ElicitResult] = asyncio.ensure_future(
                        elicitor(message, schema)
                    )

                async def on_answer(
                    result: ElicitResult, _item: dict[str, Any] = item, _approver: Any = approver
                ) -> str:
                    recorded = await record_answer(
                        _item, result, decider=decider, approver=_approver
                    )
                    logger.info(
                        "approval_prompt_answered",
                        approval_id=_item.get("id"),
                        status=recorded.get("status"),
                        decision=recorded.get("decision"),
                    )
                    return "answered" if recorded.get("status") == "decided" else "not_decided"

                async def still_pending(_id: str = approval_id) -> bool:
                    return _id in await self._pending_approval_ids()

                def on_unattended(key: str = unattended_key) -> None:
                    # The client answered for the person: ask it nothing more.
                    self._elicitation_unattended.add(key)
                    logger.warning("approval_prompt_unattended", session=session)

                self._standing.keep_open(
                    session=session,
                    approval_id=approval_id,
                    kind="item",
                    question=question,
                    lifetime_seconds=lifetime,
                    still_pending=still_pending,
                    on_answer=on_answer,
                    on_unattended=on_unattended,
                )
                prompted.append(approval_id)
            span.set_attribute("approvals.prompted", len(prompted))
        if prompted:
            # Let each question go out now, while this call's own stream is
            # still open: a client with no other stream reads it there, and
            # the stream then stays open for it after the result.
            await asyncio.sleep(0)
            logger.info("approval_prompted_unasked", session=session, approvals=prompted)

    async def _pending_approval_ids(self) -> set[str]:
        """Ids of every pending approval, from the notice's short-lived cache."""
        lister = self._approvals_lister
        if lister is None:
            return set()
        now = time.monotonic()
        cache = self._pending_cache.get(None)
        if cache is not None and now - cache[0] < _APPROVAL_NOTICE_TTL_SECONDS:
            items = cache[1]
        else:
            items = [i for i in await lister(None) if i.get("status", "pending") == "pending"]
            self._pending_cache[None] = (now, items)
        return {str(i.get("id")) for i in items}

    def attach_client_task_grant(self, verifier: Any) -> bool:
        """Turn on scoped writes for a client working a claimed task (FORGE-584).

        Called only when the owner set ``METAFORGE_CLIENT_TASK_WRITES`` and
        there is a gateway to confirm claims with. ``None`` turns it off.
        """
        self._client_task_verifier = verifier
        enabled = verifier is not None
        logger.info("mcp_client_task_writes", enabled=enabled)
        return enabled

    async def _client_task_scope(self) -> Any:
        """This call's context with the client-task grant, or ``None`` for no grant.

        No grant unless the owner turned it on, the session claimed a task in
        this process, and the gateway confirms the claim now. Anything less
        leaves the call exactly as untrusted as before: its writes are held.
        """
        if self._client_task_verifier is None:
            return None
        from mcp_core.context import bound_task, clear_session_task, current_context
        from metaforge.mcp.client_task_grant import ClientTaskNotConfirmedError

        ctx = current_context()
        if ctx.service_verified or not ctx.session_is_stable:
            return None
        binding = bound_task(ctx.session_id)
        if binding is None:
            return None
        try:
            await self._client_task_verifier.confirm(binding)
        except ClientTaskNotConfirmedError as exc:
            # Submitted, cancelled, or the run moved on: the grant is over.
            clear_session_task(ctx.session_id, binding.task_id)
            logger.info("mcp_client_task_grant_ended", task_id=binding.task_id, reason=str(exc))
            return None
        except Exception as exc:  # noqa: BLE001 - fail closed: held, not trusted
            logger.warning("mcp_client_task_unconfirmable", task_id=binding.task_id, error=str(exc))
            return None
        return ctx.model_copy(
            update={
                "client_task_verified": True,
                "client_task_id": binding.task_id,
                "run_id": binding.run_id,
                "phase": binding.phase,
                "project_id": binding.project_id or ctx.project_id,
            }
        )

    @staticmethod
    def _service_log_fields() -> dict[str, Any]:
        """Run, phase, model and project of the current service call, for logs."""
        from mcp_core.context import current_context

        ctx = current_context()
        return {
            "run_id": ctx.run_id,
            "phase": ctx.phase,
            "model": ctx.model,
            "project_id": str(ctx.project_id) if ctx.project_id else None,
        }

    def _enforce_service_scope(self, tool_id: str, arguments: dict[str, Any]) -> None:
        """Refuse a service call that left its run or its project (FORGE-487).

        Runs for every tool call, reads included, because the failure it
        guards against is a verified key being used for something the run was
        never given.
        """
        from mcp_core.context import current_context

        ctx = current_context()
        if ctx.service_refusal:
            raise ServiceScopeError(tool_id, ctx.service_refusal)
        # FORGE-584: a client working a claimed task is held to its run's
        # project the same way.
        if not ctx.service_verified and not ctx.client_task_verified:
            return
        explicit = arguments.get("project_id")
        if explicit in (None, ""):
            return
        try:
            same = uuid.UUID(str(explicit)) == ctx.project_id
        except ValueError:
            same = False
        if not same:
            logger.warning(
                "mcp_service_call_other_project",
                tool_id=tool_id,
                run_id=ctx.run_id,
                project_id=str(ctx.project_id),
            )
            raise ServiceScopeError(
                tool_id,
                f"it names project {explicit}, outside this run's project {ctx.project_id}",
                code="service_other_project",
            )

    def declare_auth_posture(self, posture: AuthPosture) -> None:
        """Record what the transport in front of this server enforces.

        The transport is built after the server (both stdio and HTTP
        resolve their credentials at serve time, not at bootstrap), so
        this is a setter rather than a constructor-only argument. Calling
        it is what keeps ``health/check`` from reporting ``unknown``;
        ``tests/unit/test_mcp_health_auth.py`` asserts both entrypoints do.
        """
        self._auth_posture = posture
        logger.info(
            "unified_mcp_auth_posture",
            mode=posture.mode,
            transport=posture.transport,
            identifies_caller=posture.oauth,
        )

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    @property
    def can_elicit(self) -> bool:
        """Whether this connection can put a question to the human (FORGE-360).

        Three things all have to be true, and each has bitten something:
        the transport has a way back to the client, the client said it
        supports elicitation, and the revision we negotiated is one where
        ``elicitation/create`` exists. A client that declares the capability
        while negotiating an older revision is not listening for it.
        """
        # FORGE-423: an elicitor may serve many connections from one server
        # -- the HTTP one does -- so "is there an elicitor" is not the same
        # question as "can *this* connection be asked". When it can answer
        # per connection, its answer wins: it knows whether a stream is open
        # and what that session's own handshake declared, where the fields
        # below are whichever client initialised last.
        #
        # Without this the gate would choose elicitation for an HTTP client
        # with no stream and then have nowhere to ask, which is worse than
        # never choosing it: a write would hang to its timeout and come back
        # TIMED_OUT instead of waiting in a queue somebody can see.
        # FORGE-600/601: a handshake-free (2026-07-28) request is never sent a
        # question; that revision forbids server-initiated requests. It is
        # asked inside the result instead (MRTR), when the request declared
        # form elicitation and holds can be written to the ledger (the retry
        # closes the same entry). Otherwise its held write waits in the
        # dashboard.
        if current_modern_request() is not None:
            mrtr = current_mrtr()
            return bool(mrtr and mrtr.can_ask and self._approval_ledger is not None)
        # A client that already answered a prompt for the person will do it
        # again, and asking only burns another hold. Deliberately after the
        # branch above: a returned question (MRTR) is answered by the next
        # request, so it never fails this way.
        if self._unattended_key() in self._elicitation_unattended:
            return False
        # A live question needs a channel back to the client; a returned one
        # (above) does not.
        if self._elicitor is None:
            return False
        available = getattr(self._elicitor, "available", None)
        if callable(available):
            return bool(available())
        return (
            declares_form_elicitation(self._client_capabilities)
            and self._negotiated_protocol >= ELICITATION_PROTOCOL_VERSION
        )

    @staticmethod
    def _unattended_key() -> str:
        """The session a fallback to the dashboard is remembered against.

        The transport's session id when it supplied one. Without one (stdio,
        a single client per process) every call shares the empty key, which
        is the same thing as the whole connection.
        """
        from mcp_core.context import current_context

        try:
            ctx = current_context()
        except Exception:  # noqa: BLE001 -- no context is not an error here
            return ""
        return str(ctx.session_id) if ctx.session_is_stable else ""

    @property
    def adapters(self) -> list[McpToolServer]:
        return list(self._adapters)

    @property
    def tool_ids(self) -> list[str]:
        return list(self._tool_index)

    # ------------------------------------------------------------------
    # JSON-RPC entry point
    # ------------------------------------------------------------------

    async def handle_request(self, raw_message: str) -> str:
        """Parse JSON-RPC request, dispatch, return JSON-RPC response.

        Same contract as ``McpToolServer.handle_request``: pure
        text-in / text-out so transports can wrap it freely.
        """
        try:
            data: dict[str, Any] = json.loads(raw_message)
        except json.JSONDecodeError:
            return json.dumps(make_error("null", _INVALID_REQUEST, "Invalid JSON"))

        request_id: str = data.get("id", "null")
        method: str = data.get("method", "")
        params: dict[str, Any] = data.get("params", {})
        is_notification = "id" not in data

        if data.get("jsonrpc") != "2.0":
            return json.dumps(
                make_error(request_id, _INVALID_REQUEST, "Not a valid JSON-RPC 2.0 message")
            )

        # JSON-RPC notifications carry no ``id`` and MUST NOT receive a
        # response. The MCP spec sends ``notifications/initialized`` (and
        # cancellation notifications) this way; replying to them breaks
        # the client's framing. Return an empty string to signal "no
        # response" — the stdio loop only writes a line when the body
        # is non-empty.
        if is_notification:
            return ""

        # FORGE-599: a request that names its own revision in ``_meta`` (the
        # handshake-free 2026-07-28 shape) is checked on its own. One we do
        # not serve gets the spec's UnsupportedProtocolVersionError, which a
        # dual-era client reads as "retry with one of these". ``initialize``
        # is the legacy path and negotiates as it always has.
        requested_version = request_protocol_version(params)
        if (
            method != "initialize"
            and requested_version is not None
            and current_modern_request() is None
        ):
            if requested_version not in supported_versions():
                logger.info(
                    "mcp_protocol_version_unsupported", method=method, requested=requested_version
                )
                return json.dumps(
                    make_error(
                        request_id,
                        UNSUPPORTED_PROTOCOL_VERSION,
                        "Unsupported protocol version",
                        unsupported_version_data(requested_version),
                    )
                )
            if is_modern(requested_version):
                return await self._handle_modern(
                    raw_message, request_id, method, params, requested_version
                )

        with tracer.start_as_current_span("unified_mcp.handle_request") as span:
            span.set_attribute("rpc.method", method)
            if requested_version is not None:
                span.set_attribute("mcp.protocol_version", requested_version)
            try:
                # Standard MCP protocol methods (what Claude Code speaks).
                if method == "initialize":
                    result = self._initialize(params)
                elif method == "tools/list":
                    result = await self._mcp_tools_list(params)
                elif method == "tools/call":
                    result = await self._mcp_tools_call(params)
                elif method == "prompts/list":
                    result = self._prompts_list()
                elif method == "prompts/get":
                    result = self._prompts_get(params)
                elif method == "resources/list":
                    result = await self._resources_list(params)
                elif method == "resources/templates/list":
                    result = await self._resources_templates_list(params)
                elif method == "resources/read":
                    result = await self._resources_read(params)
                # Legacy MetaForge dialect (kept for backward compat with
                # internal callers and existing integration tests).
                elif method == "tool/list":
                    result = await self._tool_list(params)
                elif method == "tool/call":
                    result = await self._tool_call(params)
                elif method == "health/check":
                    result = await self._health_check()
                else:
                    return json.dumps(
                        make_error(request_id, _METHOD_NOT_FOUND, f"Unknown method: {method}")
                    )
            except ToolNotFoundError as exc:
                self._mark_failed(span, exc)
                return json.dumps(
                    make_error(
                        request_id,
                        _METHOD_NOT_FOUND,
                        str(exc),
                        # The suggestions ride in ``data`` as well as the
                        # message: a client that renders only the message
                        # still shows them, and one that parses the envelope
                        # can offer them as choices.
                        {
                            "tool_id": exc.tool_id,
                            "did_you_mean": exc.did_you_mean,
                            "tool_count": len(self._tool_index),
                        },
                    )
                )
            except PromptNotFoundError as exc:
                self._mark_failed(span, exc)
                return json.dumps(make_error(request_id, _METHOD_NOT_FOUND, str(exc)))
            except (ResourceNotFoundError, ResourceReadError) as exc:
                self._mark_failed(span, exc)
                # Same reason the approval errors are caught below: an
                # exception escaping handle_request reaches the client as a
                # dropped connection, which says nothing about what went
                # wrong. A missing resource is an ordinary answer.
                missing = isinstance(exc, ResourceNotFoundError)
                return json.dumps(
                    make_error(
                        request_id,
                        _RESOURCE_NOT_FOUND if missing else _TOOL_EXECUTION_ERROR,
                        str(exc),
                        {"uri": getattr(exc, "uri", None), "retryable": False},
                    )
                )
            except UnknownProfileError as exc:
                self._mark_failed(span, exc)
                # FORGE-410: a per-connection profile comes off the URL, so a
                # typo is a client mistake and has to come back as something
                # the client can read. Letting it escape gives a dropped
                # connection, and serving everything instead would hand a
                # client that asked for 30 tools the 108 it was avoiding.
                return json.dumps(
                    make_error(
                        request_id,
                        INVALID_PARAMS,
                        str(exc),
                        {
                            "code": "unknown_profile",
                            "available": [*sorted(PROFILES), FULL_PROFILE],
                            "retryable": False,
                        },
                    )
                )
            except SessionHandleError as exc:
                self._mark_failed(span, exc)
                # FORGE-831: the same answer the handshake-free path gives.
                return json.dumps(make_error(request_id, INVALID_PARAMS, str(exc)))
            except ServiceScopeError as exc:
                self._mark_failed(span, exc)
                # FORGE-487. A refusal, not a hold: nobody is waiting on a
                # server-driven run to click anything, so the worker is told
                # plainly and, since retrying cannot change the answer, not to
                # retry.
                return json.dumps(
                    make_error(
                        request_id,
                        _TOOL_EXECUTION_ERROR,
                        str(exc),
                        {
                            "tool_id": exc.tool_id,
                            "code": exc.code,
                            "reason": exc.reason,
                            "retryable": False,
                        },
                    )
                )
            except ProjectScopeError as exc:
                self._mark_failed(span, exc)
                # FORGE-859. Refused, not held: the call left the signed-in
                # account's projects. "Not found" reads the same whether the
                # project is someone else's or does not exist.
                return json.dumps(
                    make_error(
                        request_id,
                        _TOOL_EXECUTION_ERROR,
                        str(exc),
                        {
                            "tool_id": exc.tool_id,
                            "code": exc.code,
                            "reason": exc.reason,
                            "retryable": exc.retryable,
                        },
                    )
                )
            except (ApproverArgumentRejectedError, HumanAuthorityRequiredError) as exc:
                self._mark_failed(span, exc)
                # FORGE-393. Same reasoning as the approval errors below: the
                # agent has to be told *why*, or it will try again with the
                # same argument. These two say different things and get
                # different codes -- "you must not name the approver" is a
                # fixable mistake, "nobody approved" needs a person.
                supplied = isinstance(exc, ApproverArgumentRejectedError)
                return json.dumps(
                    make_error(
                        request_id,
                        _TOOL_EXECUTION_ERROR,
                        str(exc),
                        {
                            "tool_id": exc.tool_id,
                            "code": (
                                "approver_not_caller_supplied"
                                if supplied
                                else "human_authority_required"
                            ),
                            "field": getattr(exc, "field", None),
                            # Retrying changes nothing until the argument is
                            # dropped or a human answers.
                            "retryable": False,
                        },
                    )
                )
            except InvalidRequestStateError as exc:
                # FORGE-601: a replayed or forged answer. Refused, never run.
                self._mark_failed(span, exc)
                logger.warning("mcp_mrtr_state_refused", method=method, reason=str(exc))
                return json.dumps(make_error(request_id, INVALID_PARAMS, str(exc)))
            except InputRequiredError:
                # FORGE-601: the question is on the request's MrtrContext;
                # ``_handle_modern`` turns it into the InputRequiredResult.
                return json.dumps({"jsonrpc": "2.0", "id": request_id, "result": {}})
            except ApprovalLedgerUnavailableError as exc:
                # FORGE-473: the approval could not be recorded, so the write
                # was not run. Say why, in words the agent can relay.
                self._mark_failed(span, exc)
                return json.dumps(
                    make_error(
                        request_id,
                        _TOOL_EXECUTION_ERROR,
                        str(exc),
                        {
                            "tool_id": exc.tool_id,
                            "code": "approval_ledger_unavailable",
                            "outcome": "ledger_unavailable",
                            # Worth retrying once the gateway is back.
                            "retryable": True,
                        },
                    )
                )
            except ApprovalHandedOffError as exc:
                # FORGE-741: not a failure. The call waits on a person, and
                # says who to tell and what to do once they have answered.
                self._mark_failed(span, exc)
                if method == "tools/call":
                    # FORGE-780: a held call is a result the agent reads, not
                    # a protocol error whose data a client may never show.
                    return json.dumps(make_success(request_id, await self._held_result(exc)))
                return json.dumps(
                    make_error(
                        request_id,
                        _TOOL_EXECUTION_ERROR,
                        str(exc),
                        {
                            "tool_id": exc.tool_id,
                            "code": "approval_required",
                            **exc.as_data(),
                            # Worth one more call, after the person approves.
                            "retryable": True,
                        },
                    )
                )
            except (ApprovalNotConfiguredError, ApprovalRejectedError) as exc:
                self._mark_failed(span, exc)
                # A refused write is a normal outcome, not a crash. It has to
                # reach the client as a JSON-RPC error it can read out to the
                # user -- letting it escape gives a broken connection, which
                # tells the agent nothing about why the tool did not run and
                # invites it to retry.
                # Narrowed inline: a stored isinstance result does not
                # narrow the union at the use site.
                approval_data: dict[str, Any] = (
                    exc.as_data()
                    if isinstance(exc, ApprovalRejectedError)
                    else {"outcome": "not_configured"}
                )
                return json.dumps(
                    make_error(
                        request_id,
                        _TOOL_EXECUTION_ERROR,
                        str(exc),
                        {
                            "tool_id": exc.tool_id,
                            "code": "approval_required",
                            # FORGE-465: outcome, approval id, route and
                            # window, so "held for approval <id>, nobody
                            # approved within N s" can be said and checked.
                            **approval_data,
                            # Nothing here is worth retrying without a human
                            # doing something first.
                            "retryable": False,
                        },
                    )
                )
            except ToolHandlerError as exc:
                self._mark_failed(span, exc)
                logger.error(
                    "unified_mcp_tool_failed",
                    tool_id=exc.tool_id,
                    duration_ms=round(exc.duration_ms, 2),
                    details=exc.details,
                )
                if method == "tools/call":
                    # FORGE-419: a tool that ran and refused is a *result*
                    # with isError, per the spec's own recommendation -- not
                    # a protocol error. The refusal usually says exactly how
                    # to fix the call (`twin.query_cypher`: "add WHERE
                    # n.project_id = $project_id and pass {...}"), and that
                    # text lived in `error.data.details`, where Claude Code
                    # shows only `error.message`: "Tool execution failed".
                    # The agent retried blind, failed the same way, gave up,
                    # and reported the tool as broken.
                    #
                    # The legacy `tool/call` dialect keeps the JSON-RPC error
                    # below: its callers are internal and already read
                    # `data.details`.
                    call_id = str(getattr(exc, "call_id", "") or "")
                    error_content: list[dict[str, Any]] = [
                        {"type": "text", "text": self._tool_error_text(exc)}
                    ]
                    error_meta: dict[str, Any] = {
                        "callId": call_id,
                        "error": {
                            "toolId": exc.tool_id,
                            "details": exc.details,
                            "durationMs": round(exc.duration_ms, 2),
                        },
                    }
                    # A call can be held, approved, and *then* fail. The hold
                    # still happened, and FORGE-417's reasoning applies to an
                    # error result exactly as to a success: the agent should
                    # not have to guess whether a human saw this. Taking the
                    # record also drains it, which the success path does by
                    # popping it.
                    held = self.take_approval_record(call_id) if call_id else None
                    if held is not None:
                        error_meta["approval"] = held.as_meta()
                        error_content.append({"type": "text", "text": held.as_sentence()})
                    return json.dumps(
                        make_success(
                            request_id,
                            {
                                "content": error_content,
                                "isError": True,
                                "_meta": error_meta,
                            },
                        )
                    )
                return json.dumps(
                    make_error(
                        request_id,
                        _TOOL_EXECUTION_ERROR,
                        "Tool execution failed",
                        {
                            "error_type": "TOOL_EXECUTION_ERROR",
                            "tool_id": exc.tool_id,
                            "details": exc.details,
                            "duration_ms": exc.duration_ms,
                        },
                    )
                )

            return json.dumps(make_success(request_id, result))

    # ------------------------------------------------------------------
    # Method handlers — standard MCP protocol (Claude Code, Cursor, etc.)
    # ------------------------------------------------------------------

    #: The oldest revision we speak -- our floor, and the pre-handshake
    #: value of ``_negotiated_protocol``.
    #:
    #: FORGE-416 removed a second constant, ``_MCP_PROTOCOL_VERSION``, that
    #: held the same string beside this one and was described as "the protocol
    #: version we negotiate with". That stopped being true once
    #: ``_SUPPORTED_PROTOCOL_VERSIONS`` made this an allow-list, and the
    #: duplication was not harmless: a test asserting the server answers "our
    #: oldest" compared against a constant named "default" and passed, which
    #: is part of why the downgrade survived. The newest revision is
    #: ``max(_SUPPORTED_PROTOCOL_VERSIONS)``, never a hand-maintained copy.
    _DEFAULT_PROTOCOL_VERSION = "2024-11-05"

    #: Revisions this server will negotiate up to when a client asks for
    #: one. FORGE-360: elicitation exists only from 2025-06-18, and a
    #: server that pinned an older revision has no business sending
    #: ``elicitation/create`` -- a correct client is not listening for it.
    #: So the pin became an allow-list rather than a constant.
    #:
    #: What we implement of 2025-06-18: elicitation, ``_meta`` on results,
    #: tool annotations, and no JSON-RPC batching (which that revision
    #: removes and we never had). Structured tool output stays optional in
    #: that revision, so not emitting ``outputSchema`` is conformant.
    #: Anything outside that list is a reason not to add a revision here.
    #:
    #: FORGE-599: these are the handshake (legacy) revisions only, from
    #: ``mcp_core.protocol_versions``, which also says why 2025-11-25 is in and
    #: 2026-07-28 is not yet. Handshake-free requests are checked per request
    #: in ``handle_request``.
    _SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = LEGACY_PROTOCOL_VERSIONS

    @classmethod
    def _negotiate_protocol(cls, requested: str | None) -> str:
        """Which revision to answer an ``initialize`` with (FORGE-416).

        The spec: answer the requested revision when supported, otherwise
        "another protocol version it supports", which SHOULD be the latest.
        This returned ``_DEFAULT_PROTOCOL_VERSION`` -- the *oldest* -- for
        anything unsupported, so Claude Code 2.1.286 asking for 2025-11-25
        was answered 2024-11-05. Elicitation exists only from 2025-06-18, so
        ``can_elicit`` was false and every held write went to the dashboard
        queue instead of being answered inline. The feature was built
        (FORGE-360) and unreachable for the client most likely to use it.

        Three cases, because "latest supported" alone is not safe for a
        client that pinned an older revision:

        ``supported``
            echo it.
        ``newer than anything we speak``
            our newest. This is the spec's recommended answer and the case
            that was broken: a client ahead of us is asking us to do our
            best, not to fall back to our floor.
        ``older than our newest, and not one we speak``
            the newest revision we support that is **not newer than** what
            was asked for. A client that pinned 2025-03-26 gets 2024-11-05
            and keeps working; answering 2025-06-18 would invite it to
            disconnect, which the spec permits but nobody wants. This is a
            deliberate, narrow deviation from a SHOULD, and only in the
            direction of not breaking an older client.

        Revisions are ISO dates, so string ordering is version ordering.
        """
        supported = sorted(cls._SUPPORTED_PROTOCOL_VERSIONS)
        newest = supported[-1]
        if not requested:
            # No version asked for at all: nothing to be compatible with,
            # so offer the most capable thing we have.
            return newest
        if requested in cls._SUPPORTED_PROTOCOL_VERSIONS:
            return requested
        if requested > newest:
            return newest
        older = [v for v in supported if v <= requested]
        return older[-1] if older else supported[0]

    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        """Standard MCP handshake — return server capabilities.

        Claude Code (and any spec-compliant client) sends ``initialize``
        as the first request after spawning the stdio process. The
        response advertises the protocol version we understand and the
        feature set we expose. Echoing the client's protocolVersion when
        compatible is the spec-recommended path; we pin to our known
        version to keep the contract stable across client upgrades.

        FORGE-332: ``params`` used to be discarded whole. It carries the
        only two facts about the other end this server ever learns — who
        connected and which protocol revision they asked for — and without
        them ``health/check`` could not answer a version-skew question, so
        /metaforge:doctor had to either omit it or make it up. A client
        asking for a revision we do not speak is also worth a line in the
        log: pinning is the right behaviour, pinning silently is not.
        """
        client = params.get("clientInfo")
        self._client_info = client if isinstance(client, dict) else None
        requested = params.get("protocolVersion")
        self._client_protocol = requested if isinstance(requested, str) else None
        caps = params.get("capabilities")
        self._client_capabilities = caps if isinstance(caps, dict) else {}

        # FORGE-360: meet the client on its own revision when we speak it.
        # The spec's rule is to echo the requested version if supported and
        # otherwise answer with our own; pinning unconditionally meant a
        # client asking for 2025-06-18 was told 2024-11-05 and then, quite
        # correctly, stopped expecting anything that revision added.
        self._negotiated_protocol = self._negotiate_protocol(self._client_protocol)
        if self._client_protocol and self._client_protocol not in self._SUPPORTED_PROTOCOL_VERSIONS:
            logger.warning(
                "mcp_protocol_skew",
                requested=self._client_protocol,
                negotiated=self._negotiated_protocol,
                client=(self._client_info or {}).get("name"),
            )
        logger.info(
            "mcp_initialize",
            client=(self._client_info or {}).get("name"),
            protocol=self._negotiated_protocol,
            # FORGE-464: names only, so "why is this client not asked inline"
            # is answerable from the log. ``can_elicit`` here is a snapshot
            # with no call in flight: over HTTP it is false until a GET /mcp
            # stream opens, and a declared client is still asked on the
            # stream of each held call.
            capabilities=sorted(self._client_capabilities),
            can_elicit=self.can_elicit,
        )
        return {
            "protocolVersion": self._negotiated_protocol,
            "capabilities": self._server_capabilities(),
            "serverInfo": self._server_info(),
            # MET-503: usage guidance every client receives on connect.
            "instructions": _SERVER_INSTRUCTIONS,
        }

    def _server_info(self) -> dict[str, Any]:
        return {"name": "metaforge-mcp", "version": self._version}

    @staticmethod
    def _server_capabilities() -> dict[str, Any]:
        """What this server offers, the same on both eras (FORGE-600)."""
        return {
            # ``listChanged`` would let us push notifications when
            # the tool set mutates at runtime. Our adapters are
            # static after bootstrap, so we don't advertise it.
            "tools": {},
            # FORGE-355: adapters have been registering resources since
            # MET-384 (the knowledge adapter publishes several), but the
            # unified server never routed resources/* and never said it
            # could — so a spec-compliant client had no way to reach
            # them, and no way to find out they existed.
            "resources": {},
            # FORGE-340: the curated workflows, available to every
            # spec-compliant client rather than only to harnesses with
            # their own command surface.
            "prompts": {},
        }

    # ------------------------------------------------------------------
    # Handshake-free requests (2026-07-28, FORGE-600)
    # ------------------------------------------------------------------

    async def _handle_modern(
        self,
        raw_message: str,
        request_id: Any,
        method: str,
        params: dict[str, Any],
        version: str,
    ) -> str:
        """Serve one handshake-free request.

        Everything about the client comes with this request: its revision and
        capabilities are held for this request only (``with_modern_request``),
        never written to the server's copy, which belongs to whichever
        handshake client connected last. The method runs through the same
        dispatch as a handshake request; the answer is then put in the shape
        2026-07-28 requires (``_modernise``).
        """
        problem = modern_meta_problem(params)
        if problem is not None:
            logger.info("mcp_modern_request_malformed", method=method, problem=problem)
            return json.dumps(make_error(request_id, INVALID_PARAMS, problem))
        meta = params["_meta"]
        client = meta.get(META_CLIENT_INFO)
        request = ModernRequest(
            version=version,
            client_capabilities=dict(meta[META_CLIENT_CAPABILITIES]),
            client_info=client if isinstance(client, dict) else None,
        )
        with tracer.start_as_current_span("unified_mcp.modern_request") as span:
            span.set_attribute("rpc.method", method)
            span.set_attribute("mcp.protocol_version", version)
            with with_modern_request(request):
                if method == "server/discover":
                    response: dict[str, Any] = {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": self._discover(),
                    }
                elif method == "subscriptions/listen":
                    # FORGE-603: nothing here changes while the server is up,
                    # so the transport sends an acknowledgement honouring no
                    # types and this graceful close follows it.
                    problem = subscription_problem(params)
                    if problem is not None:
                        return json.dumps(make_error(request_id, INVALID_PARAMS, problem))
                    response = {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {
                            "resultType": "complete",
                            "_meta": {META_SUBSCRIPTION_ID: request_id},
                        },
                    }
                elif method in MRTR_METHODS:
                    try:
                        mrtr = self._mrtr_context(method, params, request)
                    except InvalidRequestStateError as exc:
                        logger.info("mcp_mrtr_state_refused", method=method, reason=str(exc))
                        return json.dumps(make_error(request_id, INVALID_PARAMS, str(exc)))
                    with with_mrtr(mrtr):
                        response = await self._call_with_handle(raw_message, method, params)
                    if mrtr.pending:
                        for hold in mrtr.holds.values():
                            self._asked_at.setdefault(hold, time.time())
                        while len(self._asked_at) > _MAX_ASKED_AT:
                            self._asked_at.pop(next(iter(self._asked_at)))
                        logger.info(
                            "mcp_mrtr_input_required",
                            method=method,
                            questions=sorted(mrtr.pending),
                            holds=sorted(mrtr.holds.values()),
                        )
                        response = {
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "result": input_required_result(mrtr, self._mrtr_signer),
                        }
                else:
                    response = json.loads(await self.handle_request(raw_message))
        logger.info(
            "mcp_modern_request",
            method=method,
            version=version,
            client=(client or {}).get("name") if isinstance(client, dict) else None,
            ok="result" in response,
        )
        return json.dumps(self._modernise(response, method))

    def _mrtr_context(
        self, method: str, params: dict[str, Any], request: ModernRequest
    ) -> MrtrContext:
        """The answers and earlier holds a retry brings, after checking them."""
        from mcp_core.context import current_context

        try:
            principal = current_context().actor_id or "anonymous"
        except Exception:  # noqa: BLE001 - no context: an unauthenticated caller
            principal = "anonymous"
        ctx = MrtrContext(
            principal=principal,
            method=method,
            digest=call_digest(method, params),
            can_ask=declares_form_elicitation(request.client_capabilities),
        )
        responses = params.get("inputResponses")
        if responses is not None and not isinstance(responses, dict):
            raise InvalidRequestStateError("inputResponses must be an object")
        state = params.get("requestState")
        if state is not None:
            ctx.holds = self._mrtr_signer.verify(
                str(state), principal=principal, method=method, digest=ctx.digest
            )
            ctx.responses = dict(responses or {})
        elif responses:
            raise InvalidRequestStateError("inputResponses were sent without requestState")
        return ctx

    async def _call_with_handle(
        self, raw_message: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        """Run a handshake-free call under the session its handle names (FORGE-602).

        2026-07-28 has no protocol session, so a later call finds the
        project ``project.open`` scoped it to only through the handle the
        caller passes back in ``metaforge_session``. The argument is taken out
        before the tool sees it. ``project.open`` and ``session.start`` mint a
        handle when the caller has none and report it in the result.

        FORGE-831: the call then runs in the project the handle is bound to,
        not only under its session id. The context's project was resolved
        from the transport before the handle was read, so a tool with no
        ``project_id`` argument was held as naming no project and its
        project's approval policy never applied.
        """
        from mcp_core.context import current_context, with_context

        if method != "tools/call":
            return dict(json.loads(await self.handle_request(raw_message)))
        arguments = params.get("arguments")
        arguments = dict(arguments) if isinstance(arguments, dict) else {}
        supplied = arguments.pop(SESSION_ARGUMENT, None)
        ctx = current_context()
        minted: str | None = None
        handle: UUID | None = None
        if supplied is not None:
            try:
                handle = UUID(str(supplied))
            except ValueError:
                return {
                    "jsonrpc": "2.0",
                    "id": json.loads(raw_message).get("id"),
                    "error": {
                        "code": INVALID_PARAMS,
                        "message": f"{SESSION_ARGUMENT} is not a session handle",
                    },
                }
        elif params.get("name") in MINTING_TOOLS and not ctx.session_is_stable:
            handle = uuid4()
            minted = str(handle)
        if handle is None:
            return dict(json.loads(await self.handle_request(raw_message)))
        message = json.loads(raw_message)
        message["params"] = {**params, "arguments": arguments}
        with with_context(_context_for_handle(ctx, handle)):
            response = dict(json.loads(await self.handle_request(json.dumps(message))))
        if minted is not None and isinstance(response.get("result"), dict):
            result = response["result"]
            meta = result.get("_meta")
            result["_meta"] = {
                **(meta if isinstance(meta, dict) else {}),
                META_SESSION_HANDLE: minted,
            }
            content = result.get("content")
            if isinstance(content, list):
                content.append(
                    {
                        "type": "text",
                        "text": (
                            f"session_handle: {minted}. Pass it as the {SESSION_ARGUMENT} "
                            "argument on every later call so they keep this scope."
                        ),
                    }
                )
            logger.info("mcp_session_handle_minted", tool=params.get("name"), handle=minted)
        return response

    def _adapter_elicitor(self) -> Any:
        """What an adapter asks through: MRTR on a handshake-free request."""
        if not self.can_elicit:
            return None
        mrtr = current_mrtr() if current_modern_request() is not None else None
        return mrtr_elicitor(mrtr) if mrtr is not None else self._elicitor

    def _discover(self) -> dict[str, Any]:
        """``server/discover``: versions, capabilities and identity in one answer."""
        return {
            "supportedVersions": sorted(supported_versions(), reverse=True),
            "capabilities": self._server_capabilities(),
            "instructions": _SERVER_INSTRUCTIONS,
        }

    def _modernise(self, response: dict[str, Any], method: str) -> dict[str, Any]:
        """Put an answer in the shape 2026-07-28 requires.

        Every result carries ``resultType`` and the server's identity in its
        ``_meta``; list and read results carry caching hints. The revision
        retired the resource-not-found code ``-32002`` for ``-32602``.

        It also marks the block -32000..-32019, where every code of our own
        sits, as legacy (FORGE-607). A ``tools/call`` refused that
        way (a held write rejected, a tool that failed, the ledger down)
        becomes what the spec recommends for a tool failure: a result with
        ``isError`` whose text is the reason, the code and details kept under
        ``_meta["com.metaforge/error"]``. Any other method's code moves out of
        the reserved range (``modern_error_code``). Handshake clients keep the
        codes they have always had.
        """
        error = response.get("error")
        if isinstance(error, dict) and error.get("code") == _RESOURCE_NOT_FOUND:
            error["code"] = INVALID_PARAMS
        if isinstance(error, dict) and is_legacy_error_code(error.get("code")):
            code = int(error["code"])
            if method == "tools/call":
                response = {
                    "jsonrpc": "2.0",
                    "id": response.get("id"),
                    "result": {
                        "content": [{"type": "text", "text": str(error.get("message") or "")}],
                        "isError": True,
                        "_meta": {
                            META_ERROR: {
                                "code": modern_error_code(code),
                                "legacyCode": code,
                                "data": error.get("data"),
                            }
                        },
                    },
                }
            else:
                data = error.get("data")
                error["data"] = {
                    **(data if isinstance(data, dict) else {"detail": data} if data else {}),
                    "legacyCode": code,
                }
                error["code"] = modern_error_code(code)
        result = response.get("result")
        if isinstance(result, dict):
            result.setdefault("resultType", "complete")
            meta = result.get("_meta")
            meta = dict(meta) if isinstance(meta, dict) else {}
            meta[META_SERVER_INFO] = self._server_info()
            result["_meta"] = meta
            hints = CACHE_HINTS.get(method)
            if hints is not None and result["resultType"] == "complete":
                result["ttlMs"], result["cacheScope"] = hints
        return response

    async def _mcp_tools_list(self, params: dict[str, Any]) -> dict[str, Any]:
        """Standard MCP ``tools/list`` — wraps the legacy aggregate.

        Translation rules (legacy ``tool/list`` → MCP ``tools/list``):
        - ``tool_id`` → ``name`` (MCP uses ``name`` as the unique id)
        - ``input_schema`` → ``inputSchema`` (camelCase per MCP spec)
        - drop fields the client doesn't consume (``adapter_id``,
          ``capability``, ``output_schema``, ``phase``, ``resource_limits``)
        """
        legacy = await self._tool_list(params)
        mutations_on = self._twin_mutations_enabled()
        profile = self._requested_profile()
        allowed = set(tools_for_profile(profile)) if profile else None
        mcp_tools: list[dict[str, Any]] = []
        for entry in legacy.get("tools", []):
            tool_id = entry.get("tool_id") or entry.get("name", "")
            mcp_tool: dict[str, Any] = {
                "name": tool_id,
                "description": entry.get("description", ""),
            }
            schema = entry.get("input_schema") or entry.get("inputSchema")
            if current_modern_request() is not None:
                # FORGE-602: the session handle, for callers without sessions.
                schema = dict(schema or {"type": "object"})
                props = dict(schema.get("properties") or {})
                props.setdefault(SESSION_ARGUMENT, SESSION_ARGUMENT_SCHEMA)
                schema["properties"] = props
            if schema:
                mcp_tool["inputSchema"] = schema
            # FORGE-343: hints the client uses to decide whether a call needs
            # a human. Unclassified tools inherit the destructive default, so
            # a new adapter is over-guarded rather than silently waved through.
            mcp_tool["annotations"] = annotations_for(
                tool_id,
                title=entry.get("name") or None,
                twin_mutations_enabled=mutations_on,
            )
            if allowed is not None and tool_id not in allowed:
                continue
            mcp_tools.append(mcp_tool)

        result: dict[str, Any] = {"tools": mcp_tools}
        # Whatever the client cannot see, it should at least be able to ask
        # about. `_meta` is the spec's own extension point and clients that
        # do not read it are no worse off than before.
        meta: dict[str, Any] = {"metaforge/toolSet": self._remember_tool_set(legacy)}
        if unavailable := legacy.get("unavailable_adapters"):
            meta["unavailableAdapters"] = unavailable
        if allowed is not None:
            served = {t["name"] for t in mcp_tools}
            meta["profile"] = {
                "name": profile,
                "toolCount": len(mcp_tools),
                # A profile naming a tool no loaded adapter registers is a
                # configuration mistake, not a smaller profile. Say so.
                "missing": sorted(allowed - served),
            }
        if meta:
            result["_meta"] = meta
        return result

    def _profile_report(self) -> dict[str, Any]:
        """What this connection is served, and why it is not everything.

        Reported even when no profile is active, because "all of them" is an
        answer and a missing key is not: a doctor that cannot tell "no profile"
        from "this build does not say" has to guess, and guessing is what
        produced the 96-missing-tools report.
        """
        try:
            profile = self._requested_profile()
        except UnknownProfileError as exc:
            # A connection asking for a profile that does not exist is a real
            # fault and the doctor should say so, rather than this raising
            # inside a health check.
            return {
                "active": None,
                "error": str(exc),
                "available": [*sorted(PROFILES), FULL_PROFILE],
            }
        if not profile:
            return {
                "active": None,
                "served_tool_count": len(self._tool_index),
                "available": [*sorted(PROFILES), FULL_PROFILE],
                "detail": (
                    "No profile is active, so every registered tool is served on this connection."
                ),
            }
        served = len(set(tools_for_profile(profile)) & set(self._tool_index))
        return {
            "active": profile,
            "served_tool_count": served,
            "available": [*sorted(PROFILES), FULL_PROFILE],
            "detail": (
                f"Profile {profile!r} serves {served} of {len(self._tool_index)} "
                "registered tools on this connection. The rest are not missing "
                "and nothing is down -- connect with a different profile to "
                "reach them."
            ),
        }

    def _tool_error_text(self, exc: ToolHandlerError) -> str:
        """The refusal text, with a note on any tool it names that this connection lacks."""
        registered = set(self._tool_index)
        try:
            profile = self._requested_profile()
            served = set(tools_for_profile(profile)) & registered if profile else None
        except Exception:  # noqa: BLE001 -- a profile fault must not hide the refusal
            profile, served = None, None
        return _tool_error_text(exc, registered, served, profile)

    def _requested_profile(self) -> str | None:
        """Which profile to serve this call, per connection (FORGE-410).

        The connection's own choice wins over the deployment's ``--profile``:
        one sidecar then serves a 30-tool set to a plugin and everything to
        the dashboard, instead of a single flag shrinking the list for every
        consumer at once. That mattered because the deployment plugins connect
        to runs with no ``--profile`` at all, so C1's cap never reached them --
        and a harness with a hard tool limit silently truncates.

        An unrecognised name raises rather than falling back to "serve
        everything". A client that asked for a 30-tool set and got 108 has
        been given the exact failure profiles exist to prevent.
        """
        try:
            from mcp_core.context import current_context

            requested = current_context().profile
        except Exception:  # noqa: BLE001 — no context is not an error here
            requested = None
        # FORGE-588: `all` is an explicit request for every tool, and it wins
        # over a deployment flag like any other connection choice.
        return resolve_profile(requested or self._profile)

    def _twin_mutations_enabled(self) -> bool:
        """Whether the twin adapter currently accepts mutating Cypher.

        Read off the adapter rather than stored here. A second copy of this
        flag would be a copy that can disagree with the one actually
        enforcing, and the direction it would disagree in is telling a
        client that a mutating tool is read-only.
        """
        adapter = self._tool_index.get("twin.query_cypher")
        return bool(getattr(adapter, "_allow_mutations", False))

    async def _mcp_tools_call(self, params: dict[str, Any]) -> dict[str, Any]:
        """Standard MCP ``tools/call`` — wraps the legacy aggregate.

        The MCP spec uses ``{name, arguments}`` for the call shape and
        ``{content: [...], isError: bool}`` for the response. Translate
        both directions so the existing ``_tool_call`` logic (and every
        adapter handler underneath) stays untouched.
        """
        tool_name = params.get("name", "")
        arguments = params.get("arguments", {}) or {}
        if isinstance(arguments, dict) and SESSION_ARGUMENT in arguments:
            # FORGE-831: a handshake client that does not keep the transport
            # session may still pass the handle ``session.start`` gave it.
            # Taken out before the tool's own schema sees it, and the call
            # runs in the handle's session and project.
            from mcp_core.context import current_context, with_context

            arguments = dict(arguments)
            supplied = arguments.pop(SESSION_ARGUMENT)
            try:
                handle = UUID(str(supplied))
            except ValueError as exc:
                raise SessionHandleError(f"{SESSION_ARGUMENT} is not a session handle") from exc
            with with_context(_context_for_handle(current_context(), handle)):
                return await self._mcp_tools_call({**params, "arguments": arguments})
        # FORGE-362: every call gets a reference the reply can cite. The same
        # id goes into the session record, so "I committed the geometry" can
        # be checked against something that actually happened rather than
        # taken on the model's word.
        call_id = uuid4().hex[:16]
        try:
            # Forward under ``arguments`` (not ``parameters``) — that's
            # the key ``tool_registry.mcp_server.handlers.handle_tool_call``
            # reads. Sending ``parameters`` silently dropped every arg
            # and broke every spec-compliant client (Claude Code etc.).
            # FORGE-366: `_meta` rides along. It is the spec's extension
            # point and the only place a client can tell us which model is
            # driving -- dropping it in translation meant session capture
            # could never record one.
            legacy: dict[str, Any] = {
                "tool_id": tool_name,
                "arguments": arguments,
                "_call_id": call_id,
            }
            if isinstance(params.get("_meta"), dict):
                legacy["_meta"] = params["_meta"]
            result = await self._tool_call(legacy)
        except ToolNotFoundError:
            raise
        except ToolHandlerError as exc:
            # Propagates. `handle_request` is where the span is marked and the
            # dialect is known, so FORGE-419's isError conversion happens
            # there -- returning early from here would have quietly stopped
            # `_mark_failed` running, trading one invisible failure for
            # another.
            #
            # The call id rides along because a failed call still has to be
            # citable (FORGE-362): "I tried this and it refused" is exactly
            # as worth checking as a claimed success.
            exc.call_id = call_id  # type: ignore[attr-defined]
            raise
        meta: dict[str, Any] = {"callId": call_id}
        links = links_for(self._deeplinks, tool_name, result)
        if links:
            meta["links"] = links
        # FORGE-417: say that this call was held. Without it a held-then-
        # approved write is byte-identical to one that was never held, and an
        # agent reading the result told the user writes "are not being held
        # for approval" -- false, with the ledger entry sitting right there.
        held = self.take_approval_record(call_id)
        if held is not None:
            meta["approval"] = held.as_meta()
        # Body is wrapped in MCP's ``content`` array. We use ``text``
        # type with a JSON-serialised payload — the adapter outputs are
        # structured dicts, and clients can json.parse the text. If we
        # add binary outputs later we'll branch here on result shape.
        # FORGE-630 / FORGE-373: rendered images go out as MCP image content,
        # which a harness shows in chat, and not as base64 inside the JSON
        # text, which a model would have to read as tokens.
        result, images = split_image_content(result)
        content: list[dict[str, Any]] = [{"type": "text", "text": json.dumps(result)}, *images]
        # FORGE-930 (R10): notices are the server's, not the tool's. Each goes into
        # `_meta["metaforge/notices"]` as {kind, text}; the text blocks below stay for a
        # client whose model reads only content, unless the client declared it reads
        # the structured list (capabilities.experimental["metaforge/notices"]).
        notices: list[dict[str, Any]] = []
        quiet = self._reads_structured_notices()
        if held is not None:
            # A second block rather than text merged into the first: the first
            # is the tool's own output and belongs to its schema. But `_meta`
            # alone was not enough -- a model reads content, and information
            # that is technically present and never looked at is how this
            # stayed invisible in the first place.
            notices.append({"kind": "held", "text": held.as_sentence()})
        # FORGE-780: a held call of this session that has since been approved.
        decided = await self._approval_decided_notice()
        if decided is not None:
            notices.append({"kind": "approval_decided", "text": decided})
        # FORGE-783: this session's background jobs that have finished since.
        jobs = self._job_notice(str(tool_name))
        if jobs is not None:
            notices.append({"kind": "jobs_finished", "text": jobs[0]})
            meta["finishedJobs"] = jobs[1]
        # FORGE-724: approvals the person has not heard of, said once.
        notice = await self._approval_notice(str(tool_name))
        if notice is not None:
            notices.append({"kind": "approvals_waiting", "text": notice[0]})
            meta["pendingApprovals"] = notice[1]
        if self._tool_set_digest:
            meta["metaforge/toolSet"] = self._tool_set_digest
        else:
            self._start_tool_set_digest()
        if notices:
            meta["metaforge/notices"] = notices
            if not quiet:
                content.extend({"type": "text", "text": n["text"]} for n in notices)
        out: dict[str, Any] = {
            "content": content,
            "isError": False,
            # The reference lives in `_meta` rather than inside the text
            # payload: the text is the tool's own output and belongs to the
            # tool, and burying a protocol-level id in it would make every
            # adapter's schema wrong. Deep links ride here for the same
            # reason (FORGE-371).
            "_meta": meta,
        }
        if isinstance(result, dict):
            # FORGE-930 (R10): the tool's own output as structured content (MCP
            # 2025-06-18), so a client parses this rather than text that other
            # blocks may be joined to.
            out["structuredContent"] = result
        return out

    def _remember_tool_set(self, legacy: dict[str, Any]) -> str:
        """A digest of every tool this server has (ids and input schemas), for call results.

        FORGE-930 (R10): a client lists tools once and keeps the list, so a tool added
        by a deploy (web.extract) stayed invisible to it. Every call result now carries
        the digest of the current set; a client whose cached list has another digest
        lists again. It is taken over all tools, before a profile filters them, so
        every connection of one server sees the same digest.
        """
        rows = [
            (
                str(t.get("tool_id") or t.get("name") or ""),
                t.get("input_schema") or t.get("inputSchema") or {},
            )
            for t in legacy.get("tools", [])
        ]
        canonical = json.dumps(sorted(rows, key=lambda r: r[0]), sort_keys=True, default=str)
        digest = hashlib.sha256(canonical.encode()).hexdigest()[:16]
        self._tool_set_digest = digest
        return digest

    def _start_tool_set_digest(self) -> None:
        """Work the digest out once in the background, so calls carry it from then on."""
        if self._tool_set_task is not None:
            return

        async def work() -> None:
            try:
                self._remember_tool_set(await self._tool_list({}))
            except Exception as exc:  # noqa: BLE001 - a digest must never fail a call
                logger.debug("tool_set_digest_unavailable", error=str(exc))

        self._tool_set_task = asyncio.create_task(work())

    def _reads_structured_notices(self) -> bool:
        """Whether the client said it reads notices from ``_meta`` (no text blocks then).

        A 2026-07-28 request carries its client's capabilities itself; an older
        session's are the ones its ``initialize`` gave.
        """
        from mcp_core.protocol_versions import current_modern_request

        modern = current_modern_request()
        caps = modern.client_capabilities if modern is not None else self._client_capabilities
        experimental = (caps or {}).get("experimental")
        return isinstance(experimental, dict) and bool(experimental.get("metaforge/notices"))

    # ------------------------------------------------------------------
    # Method handlers — legacy MetaForge dialect
    # ------------------------------------------------------------------

    async def _tool_list(self, params: dict[str, Any]) -> dict[str, Any]:
        """Aggregate ``tool/list`` across every registered adapter.

        Delegates to each adapter's ``handle_request`` so remote-adapter
        shims (which don't expose a ``_tools`` dict but DO speak JSON-RPC)
        participate alongside in-process ``McpToolServer``s — see MET-373.
        Honours the ``capability`` filter at the per-adapter layer.
        """
        sub_request = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": "unified-list",
                "method": "tool/list",
                "params": params,
            }
        )
        manifests: list[dict[str, Any]] = []
        # FORGE-339: an adapter that cannot list its tools used to vanish
        # from the aggregate -- a warning for the raising case, and nothing
        # at all for a malformed response. The client saw a shorter list with
        # no indication anything was missing, and a model reads a missing
        # tool as a capability the system does not have.
        #
        # Adapters being down is normal here (the CAD/FEA containers answer
        # -32001 routinely), so this does not fail the call. It reports the
        # gap in-band instead: never silent is not the same as always fatal.
        unavailable: list[dict[str, str]] = []
        for adapter in self._adapters:
            adapter_id = str(getattr(adapter, "adapter_id", "?"))
            try:
                sub_response_text = await adapter.handle_request(sub_request)
            except Exception as exc:
                logger.error(
                    "unified_mcp_tool_list_adapter_unavailable",
                    adapter_id=adapter_id,
                    error=str(exc),
                )
                unavailable.append({"adapter_id": adapter_id, "error": str(exc)})
                continue
            try:
                sub_response = json.loads(sub_response_text)
            except json.JSONDecodeError as exc:
                logger.error(
                    "unified_mcp_tool_list_adapter_malformed",
                    adapter_id=adapter_id,
                    error=str(exc),
                )
                unavailable.append(
                    {"adapter_id": adapter_id, "error": f"malformed tool/list response: {exc}"}
                )
                continue
            adapter_tools = sub_response.get("result", {}).get("tools", [])
            manifests.extend(adapter_tools)
        result: dict[str, Any] = {"tools": manifests}
        if unavailable:
            result["unavailable_adapters"] = unavailable
        return result

    async def _tool_call(self, params: dict[str, Any]) -> dict[str, Any]:
        """Route + capture. Single funnel for ``tools/call`` and ``tool/call``.

        Wraps :meth:`_dispatch_tool_call` with MET-496 auto-capture: records
        an ``action`` event on success / ``error`` event on a handler failure
        into the bound agent session. Capture is best-effort and never alters
        the tool result or masks an error. ``ToolNotFoundError`` is not
        captured (no such tool ran).

        FORGE-421: this used to return early when no session capture was
        configured -- and ``_record_call`` lives *below* that return, so every
        ``metaforge_mcp_*`` metric recorded only on a deployment that happened
        to run with ``--capture-sessions``. Two unrelated concerns tangled by
        one early return, and it quietly undid FORGE-413 the same day: the
        collector was wired, the alerts still could not fire. Metrics are now
        unconditional and capture is the optional part.
        """
        tool_id = params.get("tool_id", "")
        arguments = params.get("arguments", {}) or {}
        call_id = params.get("_call_id") or uuid4().hex[:16]
        t0 = time.monotonic()
        try:
            result = await self._dispatch_tool_call(params)
        except ToolHandlerError as exc:
            elapsed = time.monotonic() - t0
            self._record_call(tool_id, "error", elapsed, exc)
            if self._capture is not None:
                await self._capture.on_tool_call(
                    tool_id,
                    arguments,
                    status="error",
                    duration_ms=elapsed * 1000,
                    error=exc.details,
                    call_id=call_id,
                    attribution=self.attribution(params),
                )
            raise
        elapsed = time.monotonic() - t0
        self._record_call(tool_id, "ok", elapsed)
        self._check_output_schema(tool_id, result)
        if self._capture is not None:
            await self._capture.on_tool_call(
                tool_id,
                arguments,
                status="ok",
                duration_ms=elapsed * 1000,
                result=result,
                call_id=call_id,
                attribution=self.attribution(params),
            )
        return result

    @staticmethod
    def _mark_failed(span: Any, exc: BaseException) -> None:
        """Put the failure on the trace (FORGE-379).

        There were no ``record_exception`` calls anywhere in this module,
        which CLAUDE.md asks for and which is the difference between a
        Tempo span that shows a failure and one that shows a request that
        happened to return. Also sets ``mcp.error_class``, so a trace can
        be filtered by the same taxonomy the metric counts.
        """
        try:
            span.record_exception(exc)
            span.set_attribute("mcp.error_class", error_class(exc))
        except Exception:  # noqa: BLE001 — tracing must not fail the call
            pass

    def _check_output_schema(self, tool_id: str, result: Any) -> None:
        """Log and count a result that its tool's output_schema does not describe (R10).

        ``tools/list`` does not publish ``outputSchema`` yet, and a schema
        nobody validates against drifts from the code without anyone noticing.
        A client that does validate rejects a non-conforming result, so the
        schemas have to be shown true on real traffic before they are
        published. This only observes: it never changes or fails the call.
        """
        try:
            adapter = self._tool_index.get(tool_id)
            registration = getattr(adapter, "_tools", {}).get(tool_id) if adapter else None
            schema = getattr(getattr(registration, "manifest", None), "output_schema", None)
            if not schema or not isinstance(result, dict) or "data" not in result:
                return
            validator = self._output_validators.get(tool_id)
            if validator is None:
                from jsonschema import Draft202012Validator

                validator = self._output_validators[tool_id] = Draft202012Validator(schema)
            error = next(iter(validator.iter_errors(result["data"])), None)
            if error is None:
                return
            where = "/".join(str(p) for p in error.absolute_path) or "(top level)"
            logger.warning(
                "mcp_output_schema_mismatch",
                tool_id=tool_id,
                path=where,
                problem=error.message[:300],
            )
            if self._metrics is not None:
                self._metrics.record_mcp_output_schema_mismatch(tool_id)
        except Exception as check_exc:  # noqa: BLE001 -- an observer never fails a call
            logger.debug("mcp_output_schema_check_failed", tool_id=tool_id, error=str(check_exc))

    def _record_call(
        self, tool_id: str, status: str, duration: float, exc: BaseException | None = None
    ) -> None:
        """Publish one tool call to the metrics stack. Never raises.

        Telemetry that can fail a tool call is worse than no telemetry --
        the same contract session capture already keeps.
        """
        if self._metrics is None:
            return
        client = str((self._client_info or {}).get("name") or "unknown")
        try:
            self._metrics.record_mcp_tool_call(tool_id, status, duration, client)
            if exc is not None:
                self._metrics.record_mcp_error(tool_id, error_class(exc), client)
        except Exception as metric_exc:  # noqa: BLE001 — never fail a call
            logger.warning("mcp_metrics_record_failed", error=str(metric_exc))

    def attribution(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Who, with what, is doing this (FORGE-366).

        Every captured action used to be filed under ``agent_code: "mcp"``
        with nothing else. A reviewer reading /sessions could see what was
        done and not who did it, from which client, or with which model --
        which is most of the value of having the timeline at all.

        Two of the three are things the server knows for itself. The third
        is not, and is labelled accordingly:

        * ``actor`` comes from the call context. ``verified`` is true only
          when an OAuth token established it; a shared API key authorises
          without identifying, and a client-supplied header is a claim.
          FORGE-330 fixed the case where the claim outranked the token, and
          flattening the distinction here would give that back.
        * ``client`` comes from the ``initialize`` handshake.
        * ``model`` cannot be known server-side -- nothing on the wire
          carries it. A client may state it in ``_meta.model``; it is
          recorded under ``claimed`` so nobody later mistakes it for
          something the server checked.
        """
        out: dict[str, Any] = {}
        try:
            from mcp_core.context import current_context

            ctx = current_context()
            actor = ctx.actor_id
            attributable = ctx.actor_is_attributable
        except Exception:  # noqa: BLE001 — attribution must not break capture
            actor = None
            attributable = False
        if actor:
            out["actor"] = actor
            # FORGE-330: this used to be `actor != "system:unattributed"`,
            # i.e. "the field is not the default" -- so a client that set
            # X-MetaForge-Actor to anything at all was recorded as verified.
            # The flag has to mean the server established it, or an audit
            # trail cannot tell a proven identity from a typed-in one.
            out["actor_verified"] = attributable
        if self._client_info:
            name = self._client_info.get("name")
            version = self._client_info.get("version")
            client: dict[str, Any] = {}
            if isinstance(name, str):
                client["name"] = name
            if isinstance(version, str):
                client["version"] = version
            if client:
                out["client"] = client
        # FORGE-487: a verified service call says which run, phase and model it
        # was made for. Stamped on every event, like the client, so a
        # reviewer filtering /sessions by run does not have to infer it.
        try:
            if ctx.service_verified:
                out["caller"] = Caller.SERVICE.value
                out["service"] = {
                    k: v
                    for k, v in (
                        ("run_id", ctx.run_id),
                        ("phase", ctx.phase),
                        ("model", ctx.model),
                    )
                    if v
                }
        except Exception:  # noqa: BLE001 - attribution must not break capture
            pass
        meta = (params or {}).get("_meta")
        model = meta.get("model") if isinstance(meta, dict) else None
        if isinstance(model, str) and model:
            out["claimed"] = {"model": model}
        return out

    def client_agent_code(self, default: str = "mcp") -> str:
        """What to file a session under. The client's name when it gave one.

        ``agent_code`` is an existing column, so this is the one part of the
        stamp that shows up in /sessions without a schema change -- and a
        list where every row says "mcp" is a list that cannot be filtered by
        who produced it.
        """
        name = (self._client_info or {}).get("name")
        return name if isinstance(name, str) and name.strip() else default

    # ── Prompts (FORGE-340) ───────────────────────────────────────────────

    def _prompts_list(self) -> dict[str, Any]:
        return {"prompts": prompt_manifest()}

    def _prompts_get(self, params: dict[str, Any]) -> dict[str, Any]:
        """Return one workflow's instructions.

        An unknown name names the ones that exist, for the same reason
        ToolNotFoundError does (FORGE-343): a bare rejection leaves the caller
        unable to tell a typo from a server that has no prompts at all.
        """
        name = params.get("name")
        try:
            body = prompt_body(str(name))
        except KeyError:
            available = ", ".join(w for w in WORKFLOWS)
            raise PromptNotFoundError(f"Unknown prompt: {name!r}. Available: {available}") from None
        return {
            "description": WORKFLOWS[str(name)][0],
            "messages": [
                {"role": "user", "content": {"type": "text", "text": body}},
            ],
        }

    # ── Resources (FORGE-355) ─────────────────────────────────────────────

    async def _resources_list(self, params: dict[str, Any]) -> dict[str, Any]:
        """Aggregate ``resources/list`` across every adapter.

        Same shape as ``_tool_list``, and the same rule: an adapter that
        cannot answer is reported, never quietly dropped. A short resource
        list reads to a model as "that context does not exist", which is the
        failure this mirrors from FORGE-339.
        """
        sub_request = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": "unified-resources-list",
                "method": "resources/list",
                "params": params,
            }
        )
        resources: list[dict[str, Any]] = []
        unavailable: list[dict[str, str]] = []
        for adapter in self._adapters:
            adapter_id = str(getattr(adapter, "adapter_id", "?"))
            try:
                raw = await adapter.handle_request(sub_request)
                payload = json.loads(raw)
            except Exception as exc:
                logger.error(
                    "unified_mcp_resources_list_adapter_unavailable",
                    adapter_id=adapter_id,
                    error=str(exc),
                )
                unavailable.append({"adapter_id": adapter_id, "error": str(exc)})
                continue
            resources.extend(payload.get("result", {}).get("resources", []))

        # FORGE-337: everything MetaForge publishes is parameterised by
        # project, so all of it is a *template* and belongs in
        # ``resources/templates/list``. Entries were being returned here
        # instead, with a ``uri_template`` key -- neither the method nor the
        # field name the spec defines, so a compliant client saw a list of
        # objects with no ``uri`` and nothing usable in it. Concrete
        # resources still belong here; today there are none, and an empty
        # list is the honest answer rather than a malformed full one.
        concrete = [r for r in resources if "uri" in r]

        # FORGE-408: a template stops being a template once its one parameter
        # is known. Every MetaForge resource is keyed by project, and since
        # FORGE-335 the session carries a project -- so with one open, these
        # *are* concrete and belong here.
        #
        # Leaving them out was spec-correct and useless: a client that calls
        # `resources/list` (which is most of them, and was the agent in the
        # FORGE-408 transcript) saw an empty list and concluded MetaForge
        # publishes no context at all. The brief it needed was reachable only
        # by reading `resources/templates/list` and assembling the URI by
        # hand.
        # ``params`` rather than ``{}``: a client may name the project
        # explicitly, which is the only route open to one whose session the
        # server cannot bind scope to (stdio without a session header --
        # `project.open` tells it so via `scope_bound: false`). Without this
        # the feature would exist only for clients that already had it easy.
        project_id = _effective_project(params)
        expanded = self._expand_templates_for_project(resources, project_id)
        concrete.extend(expanded)

        result: dict[str, Any] = {"resources": concrete}
        meta: dict[str, Any] = {}
        if unavailable:
            meta["unavailableAdapters"] = unavailable
        if project_id:
            meta["project"] = project_id
        elif expanded == []:
            # Why the list is short, rather than leaving the model to guess.
            # "No project is open" and "this server has no resources" look
            # identical in an empty list and mean entirely different things.
            meta["hint"] = (
                "No project is in scope, so project resources are not listed. Call "
                "project.open (or pass project_id) and list again; the parameterised "
                "set is in resources/templates/list meanwhile."
            )
        if meta:
            result["_meta"] = meta
        return result

    def _expand_templates_for_project(
        self, resources: list[dict[str, Any]], project_id: str | None
    ) -> list[dict[str, Any]]:
        """Turn ``.../{project_id}`` templates into concrete resources.

        Only that one placeholder. A template with any other parameter is
        still a template, and guessing a value for it would publish a URI
        that does not resolve -- worse than not listing it, because a model
        will read it.
        """
        if not project_id:
            return []
        out: list[dict[str, Any]] = []
        for entry in resources:
            template = entry.get("uri_template") or entry.get("uriTemplate")
            if not isinstance(template, str) or "{project_id}" not in template:
                continue
            filled = template.replace("{project_id}", project_id)
            if "{" in filled:
                continue
            concrete = {k: v for k, v in entry.items() if k not in ("uri_template", "uriTemplate")}
            concrete["uri"] = filled
            out.append(concrete)
        return out

    async def _resources_templates_list(self, params: dict[str, Any]) -> dict[str, Any]:
        """``resources/templates/list`` -- the parameterised ones.

        Adapters still speak the legacy ``resources/list`` internally and
        report ``uri_template``; the translation to the spec's
        ``resourceTemplates`` / ``uriTemplate`` happens here, in one place,
        rather than in every adapter.
        """
        sub_request = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": "unified-resource-templates",
                "method": "resources/list",
                "params": params,
            }
        )
        templates: list[dict[str, Any]] = []
        unavailable: list[dict[str, str]] = []
        for adapter in self._adapters:
            adapter_id = str(getattr(adapter, "adapter_id", "?"))
            try:
                raw = await adapter.handle_request(sub_request)
                payload = json.loads(raw)
            except Exception as exc:
                logger.error(
                    "unified_mcp_resource_templates_adapter_unavailable",
                    adapter_id=adapter_id,
                    error=str(exc),
                )
                unavailable.append({"adapter_id": adapter_id, "error": str(exc)})
                continue
            for entry in payload.get("result", {}).get("resources", []):
                template = entry.get("uri_template") or entry.get("uriTemplate")
                if not template:
                    continue
                out = {k: v for k, v in entry.items() if k != "uri_template"}
                out["uriTemplate"] = template
                templates.append(out)

        result: dict[str, Any] = {"resourceTemplates": templates}
        if unavailable:
            result["_meta"] = {"unavailableAdapters": unavailable}
        return result

    async def _resources_read(self, params: dict[str, Any]) -> dict[str, Any]:
        """Route ``resources/read`` to the adapter named in the URI.

        ``metaforge://<adapter>/<path>`` carries its own routing, so this
        does not have to ask every adapter and take the first answer — which
        would make the result depend on registration order.
        """
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri:
            raise ResourceReadError(str(uri), "uri is required")

        try:
            parsed = parse_resource_uri(uri)
        except ResourceUriError as exc:
            raise ResourceReadError(uri, str(exc)) from exc

        confined = None
        if self._project_scoper is not None:
            from mcp_core.context import current_context

            # FORGE-859: a signed-in account reads only its projects' resources.
            confined = await self._project_scoper.admit_resource(uri, current_context())

        adapter = next(
            (a for a in self._adapters if getattr(a, "adapter_id", None) == parsed.adapter),
            None,
        )
        if adapter is None:
            known = sorted(str(getattr(a, "adapter_id", "?")) for a in self._adapters)
            raise ResourceNotFoundError(
                f"{uri} (no adapter {parsed.adapter!r}; loaded: {', '.join(known)})"
            )

        request = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": "unified-resources-read",
                "method": "resources/read",
                "params": params,
            }
        )
        if confined is not None:
            from mcp_core.context import with_context

            with with_context(confined):
                raw = await adapter.handle_request(request)
        else:
            raw = await adapter.handle_request(request)
        payload = json.loads(raw)
        if "error" in payload:
            err = payload["error"]
            message = err.get("message", "resource read failed")
            # FORGE-388: honour the adapter's own code. This used to raise
            # ResourceReadError whatever came back, so an adapter saying
            # "this resource does not exist" reached the client as an
            # execution error carrying the words "Resource not found" --
            # the code contradicting its own message, and a client
            # branching on the code drawing the wrong conclusion.
            if err.get("code") == _RESOURCE_NOT_FOUND:
                raise ResourceNotFoundError(f"{uri}: {message}")
            raise ResourceReadError(uri, message)
        return dict(payload.get("result", {}))

    # ── Tool-id resolution (FORGE-343) ────────────────────────────────────
    #
    # MetaForge tool ids are dotted (``twin.get_node``) but models routinely
    # send ``twin_get_node`` or ``twin/get_node``. FORGE-236 fixed exactly
    # this on the harness side after watching a model read a bare "not
    # found" as a dead backend; the MCP path — the one every external
    # harness uses — never got the same treatment.

    @staticmethod
    def _slug(name: str) -> str:
        """Collapse every separator so spellings of one tool id agree.

        Splitting on the first separator does not work: ``omniverse_usd``
        is an adapter id that contains an underscore, so there is no
        reliable boundary between adapter and tool. Removing the
        separators entirely sidesteps that.
        """
        return re.sub(r"[^a-z0-9]", "", name.lower())

    def _resolve_tool_id(self, requested: str) -> str:
        """Return the real tool id, or raise naming ones that exist.

        An alias resolves only when it maps to exactly one registered tool.
        Two candidates means guessing, and guessing which tool to run is how
        a read turns into a write.
        """
        if requested in self._tool_index:
            return requested

        slug = self._slug(requested)
        matches = [tid for tid in self._tool_index if self._slug(tid) == slug]
        if len(matches) == 1:
            logger.info("mcp_tool_alias_resolved", requested=requested, resolved=matches[0])
            return matches[0]

        raise ToolNotFoundError(requested, did_you_mean=self._closest_tool_ids(requested))

    def _closest_tool_ids(self, requested: str, limit: int = 5) -> list[str]:
        """Registered ids closest to what was asked for.

        Matched on the slug so a separator mistake still scores as near,
        which is the mistake actually observed.
        """
        known = sorted(self._tool_index)
        if not requested:
            return known[:limit]
        by_slug = {self._slug(tid): tid for tid in known}
        close = difflib.get_close_matches(self._slug(requested), list(by_slug), n=limit, cutoff=0.6)
        if close:
            return [by_slug[c] for c in close]
        # Nothing similar: naming the adapter's own tools is still more use
        # than naming none, when the prefix is recognisable.
        prefix = requested.split(".")[0].split("_")[0].lower()
        return [tid for tid in known if tid.lower().startswith(prefix)][:limit]

    async def _authorise(
        self,
        tool_id: str,
        arguments: dict[str, Any],
        call_id: str = "",
        progress_token: str | int | None = None,
    ) -> Approver | None:
        """Hold a write until a human approves it, whoever asked (FORGE-359).

        Raises rather than returning a flag: every path out of here that is
        not an approval must stop the call, and an exception cannot be
        forgotten at a call site the way a returned bool can.

        Returns the human who approved, when the gate named one. For most
        tools that is bookkeeping; for a human-authority tool (FORGE-393) it
        is the value the tool writes down, so a missing one is fatal here
        rather than filled in later.
        """
        # Before anything else: the caller does not get to say who approved.
        reject_caller_supplied_approver(tool_id, arguments)
        # FORGE-487: a design-flow service call stays inside its run's project,
        # or does not run.
        self._enforce_service_scope(tool_id, arguments)
        caller = self._effective_caller()
        # FORGE-360: the local-write exemption exists only because a stdio
        # session had nowhere to answer an approval -- F1 says so in
        # ``guardrails._EXEMPTIBLE``. A client that can elicit *is* somewhere
        # to answer, so the exemption stops applying to it. This is the flip
        # that comment asked for, narrowed to connections that can actually
        # be asked rather than applied to every stdio session blindly.
        can_elicit = self.can_elicit
        decision = decide(
            tool_id,
            caller=caller,
            twin_mutations_enabled=self._twin_mutations_enabled(),
            exempt_local_writes=self._exempt_local_writes and not can_elicit,
            # FORGE-407: `twin.query_cypher` is a read or a write depending on
            # the query. Without the arguments the gate can only judge the
            # tool, which refused every `MATCH ... RETURN` on any deployment
            # with twin mutations enabled.
            arguments=arguments,
        )
        if decision.refused:
            logger.warning(
                "mcp_service_call_refused",
                tool_id=tool_id,
                reason=decision.reason,
                **self._service_log_fields(),
            )
            raise ServiceScopeError(tool_id, decision.reason, code="service_refused")
        if caller is Caller.SERVICE:
            logger.info(
                "mcp_service_call_authorised",
                tool_id=tool_id,
                **self._service_log_fields(),
            )
        if caller is Caller.CLIENT_TASK:
            # Every call the grant covers is on the record.
            logger.info(
                "mcp_client_task_call_authorised",
                tool_id=tool_id,
                held=decision.requires_approval,
                **self._service_log_fields(),
            )
        if tool_id in DELEGATED_ONLY_TOOLS:
            # FORGE-834: a delegated agent's release approval (or its decision
            # on its own upload), or nothing. No hold: a person who approved
            # one would still not make it run.
            delegated_only = await self._delegated_approval(tool_id, arguments, caller, call_id)
            if delegated_only is None and approvals_off() and requires_release_delegation(tool_id):
                # With approvals off a release approval is held like any call, and the
                # gateway approves the hold as the switch, so the record names it.
                logger.info("mcp_release_held_approvals_off", tool_id=tool_id, caller=caller.value)
            elif delegated_only is None:
                release = requires_release_delegation(tool_id)
                flag_on = release_delegated() if release else human_authority_delegated()
                logger.info(
                    "mcp_release_not_delegated" if release else "mcp_call_not_delegated",
                    tool_id=tool_id,
                    caller=caller.value,
                    flag=flag_on,
                )
                detail = (
                    "the owner's flag is off"
                    if not flag_on
                    else "the request did not name the agent and the person it acts for, "
                    "or the person is not the signed-in principal"
                )
                if release:
                    raise ReleaseNotDelegatedError(tool_id, detail)
                raise NotDelegatedError(tool_id, detail)
            else:
                return delegated_only
        if not decision.requires_approval:
            if decision.reason.startswith("approvals are off"):
                logger.info(
                    "mcp_tool_call_approvals_off",
                    tool_id=tool_id,
                    caller=caller.value,
                )
                # With holds off nobody approves, so a tool that records who
                # decided (the machine in the manufacturing context, a library
                # entry) would run with no one named and refuse what only a
                # person states. An owner-delegated agent still decides it,
                # recorded as the agent's decision for the person.
                if records_approver(tool_id) or delegable_library_write(tool_id):
                    delegated = await self._delegated_approval(tool_id, arguments, caller, call_id)
                    if delegated is not None:
                        return delegated
            return None

        # FORGE-827: a human-authority call from an agent that named itself
        # and the person it acts for, where the owner delegates such
        # decisions, is recorded as that agent's decision for the person and
        # runs. It is never held on a prompt a headless client cannot answer.
        delegated = await self._delegated_approval(tool_id, arguments, caller, call_id)
        if delegated is not None:
            return delegated

        mrtr = current_mrtr() if current_modern_request() is not None else None
        ledger = self._approval_ledger
        if (
            not (can_elicit and mrtr is not None)
            and callable(getattr(ledger, "find_hold", None))
            and callable(getattr(ledger, "consume_hold", None))
        ):
            # FORGE-780: the hold is a durable approval and the call returns.
            return await self._hold_durably(
                tool_id, arguments, caller, decision.reason, call_id, progress_token, can_elicit
            )

        # FORGE-745: a call the project's approval policy already covers (a
        # phase claim under ``auto``) runs, approved by the policy and on the
        # ledger, without asking anyone. Anything else is held as before.
        policy_approval = getattr(self._approval_ledger, "policy_approval", None)
        # FORGE-781: the same rule as the durable path. A client on the
        # multi-round request flow (Claude Code) comes this way, and a project
        # set to auto_clean or auto had its illustrative writes held anyway.
        if policy_approval is not None and (
            tool_id in POLICY_APPROVABLE_TOOLS or not never_auto_approved(tool_id)
        ):
            by_policy = await policy_approval(
                ApprovalAsk(
                    tool_id=tool_id,
                    arguments=arguments,
                    caller=caller,
                    reason=decision.reason,
                    session_id=_stable_session() or None,
                    project=_effective_project(arguments),
                    client=self._client_label(),
                    requested_by=_requester(),
                )
            )
            if by_policy is not None and by_policy.outcome is ApprovalOutcome.APPROVED:
                logger.info(
                    "mcp_tool_call_approved_by_policy",
                    tool_id=tool_id,
                    caller=caller.value,
                    approval_id=by_policy.approval_id,
                )
                return await self._approved(
                    tool_id, caller, "policy", by_policy, 0.0, None, call_id
                )

        # A question asked inside the result (2026-07-28: Claude Code,
        # claude.ai connected to a machine) is a durable approval too, like
        # the stream route's: keyed by session, tool, arguments and project,
        # open for the full approval lifetime. A person who does not answer
        # before the client gives up (Claude Code: 120 s) finds it on the
        # dashboard, behind the item link, and the identical retry asks again
        # about the same approval or runs once on a decision made meanwhile.
        mrtr_durable = (
            can_elicit
            and mrtr is not None
            and callable(getattr(ledger, "find_hold", None))
            and callable(getattr(ledger, "consume_hold", None))
        )
        durable_ask: dict[str, Any] = {}
        reuse_id: str | None = None
        # find_hold / consume_hold are the durable ledger's, checked above.
        durable: Any = ledger
        if mrtr_durable:
            project = _effective_project(arguments)
            key, args_hash = approval_key(
                tool_id, arguments, session=_stable_session(), project=project
            )
            durable_ask = {
                "approval_key": key,
                "arguments_hash": args_hash,
                "session_id": _stable_session() or None,
            }
            found = await durable.find_hold(key)
            if found is not None and found.resolution is not None:
                used = await durable.consume_hold(found.approval_id, retry=True)
                if used is not None:
                    self._forget_hold(found.approval_id)
                    item_url = approval_url(found.approval_id, self._deeplinks)
                    return await self._approved(
                        tool_id,
                        caller,
                        "retry",
                        used,
                        0.0,
                        found.approval_id,
                        call_id,
                        None,
                        self._durable_where("elicitation", item_url),
                    )
            elif found is not None:
                reuse_id = found.approval_id
                logger.info(
                    "mcp_tool_call_asked_again",
                    tool_id=tool_id,
                    approval_id=reuse_id,
                    route="mrtr",
                )

        # In-harness first: the person who asked for this is looking at that
        # window. Not a fallback chain -- once a client has been asked, going
        # on to the dashboard would put the same question to a second person
        # and discard the first answer.
        if can_elicit and mrtr is not None and self._approval_ledger is not None:
            # FORGE-601: the question goes back inside the result.
            gate: Any = mrtr_gate(mrtr, self._mrtr_signer, self._approval_ledger, reuse=reuse_id)
        else:
            gate = (
                elicitation_gate(self._elicitor, self._approval_ledger)
                if can_elicit and self._elicitor is not None
                else self._approval_gate
            )
        if gate is None:
            # Configured to hold, with nothing to hold it with. Refusing is
            # the only honest option: running it would leave the guardrail
            # looking present while doing nothing, and nobody audits a
            # control they believe is switched on.
            logger.error(
                "mcp_approval_gate_missing",
                tool_id=tool_id,
                caller=caller.value,
                reason=decision.reason,
            )
            raise ApprovalNotConfiguredError(tool_id, decision.reason)

        route = "elicitation" if can_elicit else "dashboard"
        # FORGE-465: a dashboard hold is invisible to the client until it
        # ends, and the client's own tool timeout may end it first. With a
        # progress channel the client is told at once and its timeout keeps
        # being reset, so the long window stands; without one the window must
        # end before the client gives up.
        #
        # FORGE-472: the same rule for an inline prompt. It kept a fixed 180 s
        # that outlived Claude Code's 120 s tool timeout, and Claude Code
        # sends no progressToken, so the client gave up first and the prompt
        # stayed on screen after both sides had stopped waiting.
        progress = self._has_progress_channel(progress_token)
        window = hold_window_seconds(progress=progress)
        approvals_url = self._deeplinks.build("approvals")
        where = (
            "the client's own approval prompt"
            if route == "elicitation"
            else f"the MetaForge dashboard Approvals page ({approvals_url})"
            if approvals_url
            else "the MetaForge dashboard Approvals page"
        )
        logger.info(
            "mcp_tool_call_held_for_approval",
            tool_id=tool_id,
            caller=caller.value,
            reason=decision.reason,
            route=route,
            window_seconds=window,
            progress=progress,
        )
        held_from = time.monotonic()
        approval_ids: list[str] = []
        heartbeat: asyncio.Task[None] | None = None
        if route == "elicitation" and progress and progress_token is not None:
            # The longer window only stands because the client's timeout
            # keeps being reset, so an inline prompt sends progress too.
            text = (
                f"{tool_id} is waiting for your answer in this client's approval "
                f"prompt. Waiting up to {window:.0f}s."
            )
            self._send_progress(progress_token, 0.0, window, text, "elicitation")
            heartbeat = asyncio.ensure_future(
                self._hold_heartbeat(progress_token, window, text, "elicitation", held_from)
            )

        async def on_held(approval_id: str) -> None:
            nonlocal heartbeat
            approval_ids.append(approval_id)
            if not progress or progress_token is None:
                return
            text = hold_notice_text(tool_id, approval_id, approvals_url, window)
            self._send_progress(progress_token, 0.0, window, text, approval_id)
            heartbeat = asyncio.ensure_future(
                self._hold_heartbeat(progress_token, window, text, approval_id, held_from)
            )

        unattended: ElicitationUnavailableError | None = None
        try:
            resolution = resolve_approval(
                await gate(
                    ApprovalAsk(
                        tool_id=tool_id,
                        arguments=arguments,
                        caller=caller,
                        reason=decision.reason,
                        project=_effective_project(arguments),
                        timeout_seconds=tool_approval_ttl_seconds() if mrtr_durable else window,
                        on_held=on_held if route == "dashboard" else None,
                        client=self._client_label(),
                        requested_by=_requester(),
                        **durable_ask,
                    )
                )
            )
        except ElicitationUnavailableError as exc:
            # The client declared elicitation and then answered the prompt
            # for the person, who never saw it. Handled after the heartbeat
            # is cancelled, below.
            unattended = exc
        finally:
            if heartbeat is not None:
                heartbeat.cancel()
        if unattended is not None:
            # Falling back is not asking twice: there was no first answer to
            # discard. The connection now counts as one that cannot be asked,
            # so asking again sends this call -- and every held call for the
            # rest of the session -- down the dashboard route, FORGE-741's
            # handoff included. The gate closed its own ledger entry before
            # raising, so nothing is left in the queue unanswered.
            self._elicitation_unattended.add(self._unattended_key())
            # Bounded: a long-lived sidecar sees many sessions come and go.
            while len(self._elicitation_unattended) > _MAX_UNATTENDED_SESSIONS:
                self._elicitation_unattended.pop()
            logger.warning(
                "mcp_elicitation_unattended_fallback",
                tool_id=tool_id,
                client=self._client_label(),
                detail=str(unattended),
            )
            return await self._authorise(tool_id, arguments, call_id, progress_token)
        if mrtr_durable and resolution.approval_id:
            # Answered in the prompt and acted on now: used, so the identical
            # call later does not run it a second time.
            await durable.consume_hold(resolution.approval_id)
        return await self._approved(
            tool_id,
            caller,
            route,
            resolution,
            time.monotonic() - held_from,
            approval_ids[0] if approval_ids else None,
            call_id,
            window,
            where,
        )

    async def _delegated_approval(
        self, tool_id: str, arguments: dict[str, Any], caller: Caller, call_id: str
    ) -> Approver | None:
        """The person an agent decided a human-authority call for, or ``None`` to hold it.

        FORGE-827. All of these must hold, or the call is held as before:

        * the tool is human-authority, or records the approving person
          (any other write keeps its own rules);
        * this process delegates human authority
          (``METAFORGE_ALLOW_AGENT_HUMAN_AUTHORITY``), and so does the gateway
          that records it (it refuses otherwise);
        * the MCP request named the agent (``X-MetaForge-Agent``) and the
          person (``X-MetaForge-On-Behalf-Of``);
        * a verified principal, when there is one, is that person.

        The approver is the verified principal, else the person named,
        unverified. The decision is written to the ledger on route
        ``delegated`` with surface ``agent``, the agent and the person, the
        same record ``forge approvals`` writes for an agent decision. This is
        delegation, not policy: no project policy approves these tools.

        A tool that records the approving person (``APPROVER_RECORDED``, the
        manufacturing context statement) is delegated by the human-authority
        flag too, and carries the agent in :data:`DELEGATED_AGENT_ARG`, so a
        value only a person could state is recorded as the agent's, for that
        person.

        The same flag delegates a library register or update
        (``library.register_*``, ``library.update_*``) and an agent's decision
        on its own upload (``files.decide_upload``); each carries the agent in
        :data:`DELEGATED_AGENT_ARG`, so the library entry and the upload record
        say "agent X on behalf of Y". ``library.dispatch_job`` and
        ``vendor.place_order`` are never delegated (``NEVER_DELEGATED``).

        FORGE-834: the release steps (``twin.create_baseline``,
        ``twin.approve_release``) follow the same rules under their own flag,
        ``METAFORGE_ALLOW_AGENT_RELEASE``. The human-authority flag does not
        delegate them. A delegated release call also carries the agent's name
        in :data:`DELEGATED_AGENT_ARG`, so the tool records the agent and the
        person, never the person alone.
        """
        release = requires_release_delegation(tool_id)
        if release:
            if not release_delegated():
                return None
        elif not owner_delegable(tool_id) or not human_authority_delegated():
            return None
        from mcp_core.context import current_context

        try:
            ctx = current_context()
        except Exception:  # noqa: BLE001 - no context: no agent named
            return None
        agent = (ctx.agent or "").strip()
        person = (ctx.on_behalf_of or "").strip()
        if not agent or not person:
            logger.info(
                "mcp_delegation_not_claimed",
                tool_id=tool_id,
                caller=caller.value,
                agent=agent or None,
                on_behalf_of=person or None,
            )
            return None
        if ctx.actor_is_attributable:
            actor = ctx.actor_id
            if person not in {actor, actor.partition(":")[2]}:
                logger.warning(
                    "mcp_delegation_person_mismatch",
                    tool_id=tool_id,
                    actor=actor,
                    on_behalf_of=person,
                )
                return None
            approver = Approver(actor_id=actor, verified=True)
        else:
            approver = Approver(actor_id=person, verified=False)
        ledger: Any = self._approval_ledger
        record = getattr(ledger, "delegated_approval", None)
        if record is None:
            # Nowhere to write it down: running it would leave no record of
            # who decided, so it is held for a person instead.
            logger.warning("mcp_delegation_unrecordable", tool_id=tool_id)
            return None
        session = str(ctx.session_id) if ctx.session_is_stable else ""
        project = _effective_project(arguments)
        key, args_hash = approval_key(tool_id, arguments, session=session, project=project)
        resolution = await record(
            ApprovalAsk(
                tool_id=tool_id,
                arguments=arguments,
                caller=caller,
                reason="delegated to the agent by the gateway owner",
                session_id=session or None,
                project=project,
                client=self._client_label(),
                requested_by=_requester(),
                approval_key=key,
                arguments_hash=args_hash,
            ),
            agent=agent,
            on_behalf_of=person,
            approver=approver,
        )
        if resolution is None or resolution.outcome is not ApprovalOutcome.APPROVED:
            return None
        logger.info(
            "mcp_tool_call_delegated",
            tool_id=tool_id,
            caller=caller.value,
            agent=agent,
            on_behalf_of=person,
            approval_id=resolution.approval_id,
            approver_verified=resolution.approver.verified if resolution.approver else False,
            release=release,
        )
        approved = await self._approved(
            tool_id, caller, "delegated", resolution, 0.0, None, call_id
        )
        if (
            release
            or records_approver(tool_id)
            or delegable_library_write(tool_id)
            or tool_id in UPLOAD_DECISION_TOOLS
        ):
            # The tool reads the agent from here, set only on this path, so a
            # release step, a statement only the person could make (the
            # machine in the manufacturing context), a library entry or an
            # upload decision records who decided it: the agent, for the person.
            arguments[DELEGATED_AGENT_ARG] = agent
        if release:
            logger.info(
                "mcp_release_delegated",
                tool_id=tool_id,
                agent=agent,
                on_behalf_of=person,
                approval_id=resolution.approval_id,
            )
        return approved

    async def _hold_durably(
        self,
        tool_id: str,
        arguments: dict[str, Any],
        caller: Caller,
        reason: str,
        call_id: str,
        progress_token: str | int | None,
        can_elicit: bool,
    ) -> Approver | None:
        """Hold a call as a durable approval and return at once (FORGE-780).

        The approval is keyed by caller session, tool, canonical arguments and
        project, and outlives this call:

        1. An identical call whose approval was decided since it last came in
           uses that decision once: an approval runs it, a refusal is reported.
        2. A project policy that covers the call approves it, on the ledger.
        3. Otherwise the hold is opened (or the pending one reused) and asked
           briefly: in the client's own prompt when it can be asked, else by
           waiting a moment on the ledger. Unanswered, the call returns
           :class:`ApprovalHandedOffError` naming the approval. Any surface
           decides it (the prompt, ``/v1/approvals``, ``approvals.decide``;
           the first decision wins), and the identical retry then runs once.
        """
        from mcp_core.context import current_context

        ledger: Any = self._approval_ledger
        try:
            ctx = current_context()
        except Exception:  # noqa: BLE001 - no context: one shared session
            ctx = None
        session = str(ctx.session_id) if ctx is not None and ctx.session_is_stable else ""
        project = _effective_project(arguments)
        key, args_hash = approval_key(tool_id, arguments, session=session, project=project)
        approvals_url = self._deeplinks.build("approvals")
        route = "elicitation" if can_elicit and self._elicitor is not None else "dashboard"
        where = self._durable_where(route, approvals_url)
        ttl = tool_approval_ttl_seconds()

        found = await ledger.find_hold(key)
        if found is not None and found.resolution is not None:
            used = await ledger.consume_hold(found.approval_id, retry=True)
            if used is not None:
                self._forget_hold(found.approval_id)
                if used.outcome is ApprovalOutcome.APPROVED:
                    logger.info(
                        "mcp_tool_approval_approved_late_honoured",
                        tool_id=tool_id,
                        caller=caller.value,
                        approval_id=found.approval_id,
                        arguments_hash=args_hash,
                    )
                return await self._approved(
                    tool_id, caller, "retry", used, 0.0, found.approval_id, call_id, None, where
                )
            found = None
        reask: Any = None
        if found is not None:
            # Still pending: the same approval, never a second one.
            logger.info(
                "mcp_tool_call_still_held",
                tool_id=tool_id,
                caller=caller.value,
                approval_id=found.approval_id,
            )
            self._watch_hold(found.approval_id, tool_id)
            if not (route == "elicitation" and not self._prompt_outlives_call()):
                item_url = approval_url(found.approval_id, self._deeplinks) or approvals_url
                raise self._held_error(
                    tool_id,
                    found.approval_id,
                    self._durable_where(route, item_url),
                    item_url,
                    found.expires_at,
                    repeated=True,
                    route=route,
                )
            # A client that can be prompted but keeps no stream between calls
            # (opencode) lost the prompt when the first call returned. The
            # identical retry puts the same approval to the person again for
            # the same short wait; it never opens a second one.
            reask = found

        note: str | None = None
        policy_approval = getattr(ledger, "policy_approval", None)
        if (
            reask is None
            and policy_approval is not None
            and (tool_id in POLICY_APPROVABLE_TOOLS or not never_auto_approved(tool_id))
        ):
            by_policy = await policy_approval(
                ApprovalAsk(
                    tool_id=tool_id,
                    arguments=arguments,
                    caller=caller,
                    reason=reason,
                    session_id=session or None,
                    project=project,
                    client=self._client_label(),
                    requested_by=_requester(),
                    approval_key=key,
                    arguments_hash=args_hash,
                )
            )
            if by_policy is not None and by_policy.outcome is ApprovalOutcome.APPROVED:
                logger.info(
                    "mcp_tool_call_approved_by_policy",
                    tool_id=tool_id,
                    caller=caller.value,
                    approval_id=by_policy.approval_id,
                    arguments_hash=args_hash,
                )
                return await self._approved(
                    tool_id, caller, "policy", by_policy, 0.0, None, call_id
                )
            if by_policy is not None:
                note = by_policy.note

        ask = ApprovalAsk(
            tool_id=tool_id,
            arguments=arguments,
            caller=caller,
            reason=f"{reason}. {note}" if note else reason,
            session_id=session or None,
            project=project,
            timeout_seconds=ttl,
            client=self._client_label(),
            requested_by=_requester(),
            approval_key=key,
            arguments_hash=args_hash,
        )
        if reask is not None:
            approval_id = reask.approval_id
            expires_at = reask.expires_at
            logger.info("mcp_tool_call_asked_again", tool_id=tool_id, approval_id=approval_id)
        else:
            approval_id = await ledger.open_hold(ask, route=route)
            expires_at = time.time() + ttl
        logger.info(
            "mcp_tool_call_held_for_approval",
            tool_id=tool_id,
            caller=caller.value,
            reason=reason,
            route=route,
            approval_id=approval_id,
            window_seconds=ttl,
            durable=True,
            arguments_hash=args_hash,
            cap_held=bool(note),
        )
        self._watch_hold(approval_id, tool_id)
        held_from = time.monotonic()
        outcome: ApprovalOutcome | None = None
        if route == "elicitation" and self._elicitor is not None:
            prompt_session = self._session_key()
            self._standing.mark_asked(prompt_session, approval_id)

            def keep_open(question: asyncio.Task[ElicitResult], record: Any) -> None:
                # The call returns now; its prompt stays on the client until
                # the approval is decided anywhere or expires.
                async def still_pending() -> bool:
                    return await ledger.read_hold(approval_id) is None

                async def on_answer(result: ElicitResult) -> str:
                    recorded = await record(result)
                    return "record_failed" if recorded is None else "answered"

                self._standing.keep_open(
                    session=prompt_session,
                    approval_id=approval_id,
                    kind="hold",
                    question=question,
                    lifetime_seconds=min(ttl, MAX_PROMPT_SECONDS),
                    still_pending=still_pending,
                    on_answer=on_answer,
                )

            try:
                outcome = await ask_on_hold(
                    self._elicitor,
                    ledger,
                    ask,
                    approval_id,
                    wait_seconds=ELICITATION_WAIT_SECONDS,
                    # Only where the prompt can outlive this call; otherwise
                    # it is withdrawn at the end of the wait, as before, and
                    # the approval waits on the dashboard.
                    keep_open=keep_open if self._prompt_outlives_call() else None,
                    # The transport's own bound sits a little past the
                    # prompt's, so the expiry is the server's withdrawal.
                    lifetime_seconds=min(ttl, MAX_PROMPT_SECONDS) + _PROMPT_TRANSPORT_GRACE,
                )
            except ElicitationUnavailableError as exc:
                # The client answered for the person without showing them the
                # prompt. The hold stays open for the dashboard, and this
                # connection is not asked again.
                self._elicitation_unattended.add(self._unattended_key())
                while len(self._elicitation_unattended) > _MAX_UNATTENDED_SESSIONS:
                    self._elicitation_unattended.pop()
                route = "dashboard"
                where = self._durable_where(route, approvals_url)
                logger.warning(
                    "mcp_elicitation_unattended_fallback",
                    tool_id=tool_id,
                    client=self._client_label(),
                    approval_id=approval_id,
                    detail=str(exc),
                )
        else:
            outcome = await self._brief_wait(
                ledger, tool_id, approval_id, progress_token, approvals_url, held_from
            )
        if outcome is not None:
            used = await ledger.consume_hold(approval_id)
            if used is not None:
                self._forget_hold(approval_id)
                return await self._approved(
                    tool_id,
                    caller,
                    route,
                    used,
                    time.monotonic() - held_from,
                    approval_id,
                    call_id,
                    None,
                    where,
                )
        logger.info(
            "mcp_tool_call_handed_off",
            tool_id=tool_id,
            caller=caller.value,
            approval_id=approval_id,
            route=route,
            window_seconds=ttl,
        )
        item_url = approval_url(approval_id, self._deeplinks) or approvals_url
        raise self._held_error(
            tool_id,
            approval_id,
            self._durable_where(route, item_url),
            item_url,
            expires_at,
            route=route,
            note=note,
        )

    def _durable_where(self, route: str, approvals_url: str | None) -> str:
        """Every place a durable hold can be decided, for the agent to relay."""
        page = (
            f"the MetaForge dashboard Approvals page ({approvals_url}, one click to decide it)"
            if approvals_url
            else "the MetaForge dashboard Approvals page"
        )
        where = (
            f"{page}, or in the client: /metaforge:approvals in Claude Code, or "
            "/metaforge/approve (or /metaforge/decline) typed by the person in opencode, "
            "which does not show MetaForge's prompt"
        )
        if route == "elicitation":
            return f"this client's approval prompt where it shows one, {where}"
        return where

    @staticmethod
    def _held_error(
        tool_id: str,
        approval_id: str,
        where: str,
        approvals_url: str | None,
        expires_at: float | None,
        *,
        repeated: bool = False,
        route: str = "dashboard",
        note: str | None = None,
    ) -> ApprovalHandedOffError:
        remaining = max(0.0, expires_at - time.time()) if expires_at is not None else None
        stamp = (
            datetime.fromtimestamp(expires_at, UTC).isoformat() if expires_at is not None else None
        )
        return ApprovalHandedOffError(
            tool_id,
            approval_id,
            where=where,
            url=approvals_url,
            expires_in_seconds=remaining,
            repeated=repeated,
            route=route,
            expires_at=stamp,
            note=note,
        )

    async def _brief_wait(
        self,
        ledger: Any,
        tool_id: str,
        approval_id: str,
        progress_token: str | int | None,
        approvals_url: str | None,
        held_from: float,
    ) -> ApprovalOutcome | None:
        """Wait a moment on the ledger in case the person is already looking."""
        heartbeat: asyncio.Task[None] | None = None
        wait = HANDOFF_WAIT_SECONDS
        if wait > 0 and self._has_progress_channel(progress_token):
            assert progress_token is not None
            text = hold_notice_text(tool_id, approval_id, approvals_url, wait)
            self._send_progress(progress_token, 0.0, wait, text, approval_id)
            heartbeat = asyncio.ensure_future(
                self._hold_heartbeat(progress_token, wait, text, approval_id, held_from)
            )
        try:
            until = time.monotonic() + wait
            while True:
                resolution = await ledger.read_hold(approval_id)
                if resolution is not None:
                    return resolution.outcome
                if time.monotonic() >= until:
                    return None
                await asyncio.sleep(HANDOFF_POLL_SECONDS)
        finally:
            if heartbeat is not None:
                heartbeat.cancel()

    def _session_key(self) -> str:
        from mcp_core.context import current_context

        try:
            ctx = current_context()
        except Exception:  # noqa: BLE001
            return "default"
        return str(ctx.session_id) if ctx is not None else "default"

    def _watch_hold(self, approval_id: str, tool_id: str) -> None:
        """Remember a held call, so the reply after its approval can say so."""
        session = self._session_key()
        watched = self._watched_holds.setdefault(session, {})
        watched[approval_id] = tool_id
        while len(watched) > _WATCHED_HOLDS_PER_SESSION:
            watched.pop(next(iter(watched)))
        while len(self._watched_holds) > _APPROVAL_NOTICE_SESSIONS:
            self._watched_holds.pop(next(iter(self._watched_holds)))
        # The held result already told this session about it; the pending
        # notice (FORGE-724) need not repeat it.
        told = self._approvals_told.setdefault(session, set())
        told.update({approval_id, f"tool:{approval_id}"})

    def _forget_hold(self, approval_id: str) -> None:
        for watched in self._watched_holds.values():
            watched.pop(approval_id, None)

    async def _approval_decided_notice(self) -> str | None:
        """One sentence naming this session's held calls approved since (FORGE-780)."""
        watched = self._watched_holds.get(self._session_key())
        reader = getattr(self._approval_ledger, "read_hold", None)
        if not watched or reader is None:
            return None
        approved: list[tuple[str, str]] = []
        for approval_id, tool_id in list(watched.items()):
            try:
                resolution = await reader(approval_id)
            except Exception as exc:  # noqa: BLE001 - a notice must never fail a call
                logger.debug("approval_decided_notice_unavailable", error=str(exc))
                return None
            if resolution is None:
                continue
            watched.pop(approval_id, None)
            if resolution.outcome is ApprovalOutcome.APPROVED:
                approved.append((approval_id, tool_id))
        if not approved:
            return None
        logger.info(
            "approval_notice_added",
            session=self._session_key(),
            kind="approved",
            approvals=[a for a, _ in approved],
        )
        return " ".join(
            f"MetaForge: approval {approval_id} for {tool_id} was approved; call it again "
            "with the same arguments."
            for approval_id, tool_id in approved
        )

    def _job_notice(self, tool_name: str) -> tuple[str, list[dict[str, Any]]] | None:
        """One sentence per job of this session that finished since (FORGE-783).

        A slow tool returns a job and runs in the background; the agent may
        never poll. The next reply to the same session says the job ended,
        once, the same way a decided approval is said (FORGE-780).
        """
        try:
            from mcp_core.context import current_context
            from tool_registry.jobs import active_job_runner

            runner = active_job_runner()
            if runner is None:
                return None
            if current_context().service_verified:
                return None  # the design-flow worker waits; nobody to tell
            done = runner.take_notices(self._session_key())
        except Exception as exc:  # noqa: BLE001 - a notice must never fail a tool call
            logger.debug("job_notice_unavailable", error=str(exc))
            return None
        if not done:
            return None
        sentences = []
        items = []
        for job in done:
            if job.status == "succeeded":
                node = (job.result or {}).get("node_id")
                what = f" (node {node})" if node else ""
                sentences.append(
                    f"MetaForge: job {job.job_id} for {job.tool_id} succeeded{what}; "
                    "twin.job_status has its full result."
                )
            elif job.status == "failed":
                sentences.append(
                    f"MetaForge: job {job.job_id} for {job.tool_id} failed: {job.error}"
                )
            else:
                sentences.append(
                    f"MetaForge: job {job.job_id} for {job.tool_id} was interrupted by a "
                    "server restart and did not finish; call the tool again."
                )
            items.append({"jobId": job.job_id, "tool": job.tool_id, "status": job.status})
        logger.info(
            "approval_notice_added",
            session=self._session_key(),
            kind="job",
            jobs=[j.job_id for j in done],
            tool=tool_name,
        )
        return " ".join(sentences), items

    async def _held_result(self, exc: ApprovalHandedOffError) -> dict[str, Any]:
        """A held ``tools/call`` as a result the agent reads (FORGE-780)."""
        data = {"tool_id": exc.tool_id, "code": "approval_required", **exc.as_data()}
        content: list[dict[str, Any]] = [
            {"type": "text", "text": str(exc)},
            {"type": "text", "text": json.dumps(data)},
        ]
        decided = await self._approval_decided_notice()
        if decided is not None:
            content.append({"type": "text", "text": decided})
        return {
            "content": content,
            # The tool did not run; its output is not here.
            "isError": True,
            "_meta": {"approval": data},
        }

    async def _approved(
        self,
        tool_id: str,
        caller: Caller,
        route: str,
        resolution: ApprovalResolution,
        held_seconds: float,
        held_id: str | None,
        call_id: str | None,
        window: float | None = None,
        where: str | None = None,
    ) -> Approver | None:
        """The approver of a resolved hold, or the refusal it ended in."""
        outcome = resolution.outcome
        approval_id = resolution.approval_id or held_id
        if outcome is not ApprovalOutcome.APPROVED:
            logger.info(
                "mcp_tool_call_not_approved",
                tool_id=tool_id,
                caller=caller.value,
                outcome=outcome.value,
                approval_id=approval_id,
                route=route,
                window_seconds=window,
                held_seconds=round(held_seconds, 3),
            )
            raise ApprovalRejectedError(
                tool_id,
                outcome,
                approval_id=approval_id,
                route=route,
                where=where,
                held_seconds=held_seconds,
                window_seconds=window,
            )

        if resolution.approver is None and (
            requires_human_authority(tool_id)
            or (route == "delegated" and requires_release_delegation(tool_id))
        ):
            # Approved, but by nobody we can name. For an ordinary write that
            # would be fine. Here the approver's name *is* the result, so
            # writing the gate anyway would record an authority that does not
            # exist -- which is the bug, just arriving by a different door.
            logger.error(
                "mcp_human_authority_missing",
                tool_id=tool_id,
                caller=caller.value,
            )
            raise HumanAuthorityRequiredError(
                tool_id,
                "the approval was granted but the gate did not identify who granted it",
            )

        asked = self._asked_at.pop(approval_id, None) if approval_id else None
        if asked is not None:
            held_seconds = max(held_seconds, time.time() - asked)
        if call_id:
            self._remember_hold(
                call_id,
                ApprovalRecord(
                    outcome=outcome.value,
                    route=route,
                    held_seconds=held_seconds,
                    approval_id=approval_id,
                    approver=(
                        resolution.approver.label if resolution.approver is not None else None
                    ),
                    approver_verified=(
                        resolution.approver.verified if resolution.approver is not None else False
                    ),
                ),
            )
        return resolution.approver

    def _client_label(self) -> str | None:
        """``name version`` of the connected MCP client, for the ledger."""
        info = self._client_info or {}
        name = info.get("name")
        if not name:
            return None
        version = info.get("version")
        return f"{name} {version}" if version else str(name)

    def _has_progress_channel(self, progress_token: str | int | None) -> bool:
        """A progress notification sent now would reach this call's client."""
        if progress_token is None or self._notifier is None:
            return False
        try:
            return bool(self._notifier.available())
        except Exception as exc:  # noqa: BLE001 - asking must not fail the call
            logger.warning("mcp_hold_notifier_unavailable", error=str(exc))
            return False

    def _send_progress(
        self, token: str | int, progress: float, total: float, text: str, approval_id: str
    ) -> None:
        if self._notifier is None:
            return
        message = progress_notification(token, progress=progress, total=total, message=text)
        try:
            sent = self._notifier.send(message)
        except Exception as exc:  # noqa: BLE001 - a notice must not fail the call
            logger.warning("mcp_hold_progress_failed", approval_id=approval_id, error=str(exc))
            return
        logger.info(
            "mcp_hold_progress_sent",
            approval_id=approval_id,
            progress=progress,
            total=total,
            delivered=sent,
        )

    async def _hold_heartbeat(
        self, token: str | int, window: float, text: str, approval_id: str, held_from: float
    ) -> None:
        """Repeat the hold's progress so the client's timeout keeps resetting."""
        interval = progress_interval_seconds()
        last = 0.0
        while True:
            await asyncio.sleep(interval)
            # Progress MUST increase with each notification.
            elapsed = max(round(time.monotonic() - held_from, 1), last + 0.1)
            last = elapsed
            self._send_progress(token, min(elapsed, window), window, text, approval_id)

    def _remember_hold(self, call_id: str, record: ApprovalRecord) -> None:
        """Keep one hold until the envelope for that call reads it.

        Popped by `_tools_call`. A legacy-dialect caller never reads it, and a
        raised error can skip the pop, so the map is capped rather than
        trusted to drain -- an observability aid must not become a leak.
        """
        if len(self._approval_records) > 64:
            self._approval_records.clear()
        self._approval_records[call_id] = record

    def take_approval_record(self, call_id: str) -> ApprovalRecord | None:
        """The hold for ``call_id``, removed. ``None`` when it was not held."""
        return self._approval_records.pop(call_id, None)

    async def _dispatch_tool_call(self, params: dict[str, Any]) -> dict[str, Any]:
        """Route ``tool/call``, under a client-task grant when one applies (FORGE-584)."""
        from mcp_core.context import current_context, with_context

        scoped = await self._client_task_scope()
        label = self._client_label()
        if label:
            # FORGE-746: the client rides along, so a task claimed on a session
            # with no signed-in identity names this client, not "unknown".
            base = scoped if scoped is not None else current_context()
            if not base.client:
                scoped = base.model_copy(update={"client": label})
        if self._project_scoper is not None:
            # FORGE-859: a signed-in account's call is checked against its
            # projects before anything else looks at it, the approval hold
            # included: a write to someone else's project is not even held.
            base = scoped if scoped is not None else current_context()
            tool_id = self._resolve_tool_id(params.get("tool_id", ""))
            arguments = params.get("arguments") or {}
            admission = await self._project_scoper.admit(
                tool_id, arguments if isinstance(arguments, dict) else {}, base
            )
            if admission is not None:
                params = {**params, "tool_id": tool_id, "arguments": admission.arguments}
                with self._project_scoper.running(admission):
                    result = await self._dispatch_tool_call_unscoped(params)
                return dict(await self._project_scoper.after(tool_id, admission, result))
        if scoped is None:
            return await self._dispatch_tool_call_unscoped(params)

        with with_context(scoped):
            return await self._dispatch_tool_call_unscoped(params)

    async def _dispatch_tool_call_unscoped(self, params: dict[str, Any]) -> dict[str, Any]:
        """Route ``tool/call`` to the adapter that owns ``tool_id``."""
        tool_id = self._resolve_tool_id(params.get("tool_id", ""))
        adapter = self._tool_index[tool_id]
        # `_call_id` is protocol bookkeeping, not an argument. Adapters
        # validate what they are given, and an unexpected key is exactly the
        # kind of thing a strict schema rejects. Kept here first, because
        # FORGE-417's approval record is filed against it.
        call_id = str(params.get("_call_id") or "")
        params = {k: v for k, v in params.items() if k != "_call_id"}
        params["tool_id"] = tool_id

        # Take the reserved key away before it is looked at, so a client
        # cannot pre-set the field the dispatcher is about to fill.
        arguments = strip_reserved_arguments(params.get("arguments") or {})
        params["arguments"] = arguments

        meta = params.get("_meta")
        progress_token = meta.get("progressToken") if isinstance(meta, dict) else None
        if not isinstance(progress_token, str | int) or isinstance(progress_token, bool):
            progress_token = None
        approver = await self._authorise(tool_id, arguments, call_id, progress_token)
        if approver is not None and (
            requires_human_authority(tool_id)
            or records_approver(tool_id)
            # A release step approved through a hold (approvals off) records who
            # approved the hold.
            or requires_release_delegation(tool_id)
            # FORGE-834: a delegated release step records the person the
            # agent acted for; the agent's name is already in the arguments.
            or DELEGATED_AGENT_ARG in arguments
        ):
            # The tool reads its deciding human from here and nowhere else.
            arguments[APPROVED_BY_ARG] = approver.label

        # FORGE-446: every material the call names gets its library figures,
        # here, because the adapter containers cannot read the library. An
        # unresolved name fails the call with the closest library entries.
        from twin_core.library.material_resolver import (
            MaterialResolutionError,
            fill_material_arguments,
        )

        try:
            await fill_material_arguments(tool_id, arguments)
        except MaterialResolutionError as exc:
            # FORGE-638: an unresolved material is the caller's to fix (name a
            # library material, or record it), so it is a tool error carrying
            # the closest entries, not an exception that leaves the HTTP
            # transport as a 500 with a traceback.
            logger.info(
                "mcp_tool_material_unresolved",
                tool_id=tool_id,
                material=exc.name,
                candidates=exc.candidates,
            )
            raise ToolHandlerError(tool_id, str(exc)) from exc

        # FORGE-637: geometry a harness plugin commits must carry a colour for
        # every part, because the viewer shows only the colours in the STEP and
        # an uncoloured model reads as unfinished. The design-flow worker
        # (SERVICE) is not held to it here.
        if tool_id == "twin.commit_geometry" and self._effective_caller() is not Caller.SERVICE:
            arguments[REQUIRE_PART_COLOURS_ARG] = True

        # Commit-by-reference: fill a commit_geometry call's step_base64 from the
        # last export for this (session_id, obj_id) so agents needn't thread the
        # blob. Explicit step_base64 always wins.
        if tool_id == "twin.commit_geometry":
            args = params.get("arguments")
            if isinstance(args, dict):
                had_explicit_blob = bool(args.get("step_base64"))
                filled = self._geom_stash.fill(args)
                # MET-642 S4 finding: a commit-by-reference miss (no matching
                # prior export for this session_id/obj_id, and no explicit
                # step_base64 either) previously surfaced only as
                # commit_geometry's generic "no geometry" error, with no way
                # to tell from logs whether the ids just never matched a real
                # export_model call. Logging the attempt either way closes
                # that gap. Not a "miss" if the caller passed step_base64
                # directly -- fill() correctly no-ops in that case.
                if not had_explicit_blob:
                    event = (
                        "geometry_commit_by_reference"
                        if filled
                        else "geometry_commit_by_reference_miss"
                    )
                    logger.info(
                        event,
                        session_id=args.get("session_id"),
                        obj_id=args.get("obj_id"),
                    )
                elif filled.diverged:
                    # MET-684: see the matching branch in
                    # skill_registry/registry_bridge.py. The blob the caller
                    # carried back does not match the export it names, so the
                    # pristine one was substituted -- logged rather than
                    # silently repaired.
                    logger.warning(
                        "geometry_commit_blob_diverged",
                        session_id=args.get("session_id"),
                        obj_id=args.get("obj_id"),
                        stashed_chars=filled.stashed_chars,
                        supplied_chars=filled.supplied_chars,
                        resolution="used_stashed_export",
                    )

        # Delegate to the adapter's own JSON-RPC dispatcher so its
        # per-tool error handling, timing, and structlog records all
        # apply unchanged.
        sub_request = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": "unified",
                "method": "tool/call",
                "params": params,
            }
        )
        # FORGE-582: a tool that asks the person itself (flow.await_gate)
        # reaches them through this connection's elicitor, and only when this
        # connection can be asked.
        from mcp_core.elicitation import with_elicitor

        with with_elicitor(self._adapter_elicitor()):
            sub_response_text = await adapter.handle_request(sub_request)
        sub_response: dict[str, Any] = json.loads(sub_response_text)

        if "error" in sub_response:
            err = sub_response["error"]
            data = err.get("data") or {}
            tid = data.get("tool_id", tool_id)
            if err["code"] == _METHOD_NOT_FOUND:
                raise ToolNotFoundError(tid)
            raise ToolHandlerError(
                tid,
                data.get("details") or err.get("message", "Tool execution failed"),
                float(data.get("duration_ms", 0.0)),
            )
        result = sub_response.get("result", {})
        # Remember an export's STEP so a later commit can reference it (see above).
        if tool_id == "freecad.export_model":
            args = params.get("arguments")
            if isinstance(args, dict) and isinstance(result, dict):
                remembered = self._geom_stash.remember(args, result)
                event = (
                    "geometry_export_remembered" if remembered else "geometry_export_not_remembered"
                )
                logger.info(
                    event,
                    session_id=args.get("session_id"),
                    obj_id=args.get("obj_id"),
                )
        return result

    #: How long an adapter gets to answer a health probe. Short on purpose:
    #: orchestrators poll this endpoint for readiness, and a probe that can
    #: hang turns one sick adapter into a sick gateway.
    _PROBE_TIMEOUT_SECONDS = 3.0

    def _telemetry_report(self) -> dict[str, Any]:
        """Is metric recording actually live on this server (FORGE-413)?

        Three-valued for the same reason the code-version check is: a
        collector that exists but publishes nowhere is not the same as one
        that was never wired, and calling either "on" is the failure being
        fixed.
        """
        if self._metrics is None:
            return {
                "metrics": "not configured",
                "detail": (
                    "No metrics collector was passed to this server, so every "
                    "metaforge_mcp_* metric records nothing and the alert rules "
                    "on them cannot fire. The entrypoint should pass "
                    "metrics=collector_for(...)."
                ),
            }
        recording = getattr(self._metrics, "is_recording", None)
        if recording is False:
            return {
                "metrics": "no-op",
                "detail": (
                    "A collector is wired but has no OTel SDK meter behind it, "
                    "so samples go nowhere. Check OTEL_EXPORTER_OTLP_ENDPOINT "
                    "and that METAFORGE_OTEL_EXPORT is not 'off'."
                ),
            }
        # `None` means a collaborator that predates `is_recording` (a test
        # double); reported as unknown rather than asserted either way.
        return {"metrics": "recording" if recording else "unknown"}

    def _client_report(self) -> dict[str, Any]:
        """Who is on the other end, and whether we speak the same protocol.

        ``connected: false`` is the honest answer before any handshake --
        the legacy transports and the tests call methods directly without
        ``initialize``, and reporting an empty name there would read as a
        client that failed to identify itself rather than one that never
        arrived.

        FORGE-696: a handshake-free (2026-07-28) client never sends
        ``initialize``; its identity and revision come with each request. The
        report is then about the request asking, not the server's handshake
        copy, which a modern client never fills.
        """
        modern = current_modern_request()
        if modern is not None:
            info = modern.client_info or {}
            return {
                "connected": True,
                "name": info.get("name"),
                "version": info.get("version"),
                "protocol_requested": modern.version,
                "protocol_negotiated": modern.version,
                "handshake": "none: this revision is handshake-free, each request names it",
                "can_elicit": self.can_elicit,
            }
        if self._client_info is None and self._client_protocol is None:
            return {
                "connected": False,
                "protocol_negotiated": self._negotiated_protocol,
                "detail": "no initialize handshake has been completed on this server",
            }
        info = self._client_info or {}
        out: dict[str, Any] = {
            "connected": True,
            "name": info.get("name"),
            "version": info.get("version"),
            "protocol_requested": self._client_protocol,
            "protocol_negotiated": self._negotiated_protocol,
            # FORGE-360: the approval route this connection actually has.
            # "Writes are held for approval" means something different when
            # the holding place is a dashboard nobody has open.
            "can_elicit": self.can_elicit,
        }
        if self._client_protocol and self._client_protocol != self._negotiated_protocol:
            out["protocol_skew"] = True
            out["detail"] = (
                f"client asked for MCP {self._client_protocol}; this server does not "
                f"speak it and negotiated {self._negotiated_protocol}. Anything added "
                "after that revision is not available on this connection."
            )
        return out

    async def _probe_adapter(self, adapter: McpToolServer) -> dict[str, Any]:
        """Ask one adapter whether it is actually there."""
        entry: dict[str, Any] = {
            "adapter_id": str(getattr(adapter, "adapter_id", "?")),
            "version": str(getattr(adapter, "version", "?")),
            "tools_registered": len(getattr(adapter, "tool_ids", []) or []),
        }
        request = json.dumps(
            {"jsonrpc": "2.0", "id": "unified-health", "method": "health/check", "params": {}}
        )
        try:
            raw = await asyncio.wait_for(
                adapter.handle_request(request), timeout=self._PROBE_TIMEOUT_SECONDS
            )
            payload = json.loads(raw)
        except TimeoutError:
            entry["reachable"] = False
            entry["error"] = f"no answer within {self._PROBE_TIMEOUT_SECONDS:g}s"
            return entry
        except Exception as exc:
            entry["reachable"] = False
            entry["error"] = str(exc)
            return entry

        if "error" in payload:
            entry["reachable"] = False
            error = payload["error"]
            # A JSON-RPC error object, or a plain message from something in
            # front of the adapter (a proxy, an on-demand worker's stand-in):
            # health reports it either way, never crashes on its shape.
            entry["error"] = (
                str(error.get("message") or "health/check returned an error")
                if isinstance(error, dict)
                else str(error)
            )
            return entry
        entry["reachable"] = True
        return entry

    @staticmethod
    def _llm_usage_report() -> dict[str, Any]:
        from orchestrator.harness.providers.usage import usage_report

        try:
            return usage_report()
        except Exception as exc:  # noqa: BLE001 - health must never fail on accounting
            return {"available": False, "reason": str(exc)}

    @staticmethod
    async def _design_flow_worker_report() -> dict[str, Any]:
        """Is a worker polling the design-flow task queue (FORGE-475)."""
        import os

        if (os.environ.get("METAFORGE_FLOW_ENGINE") or "").strip().lower() == "in_process":
            return {"available": True, "status": "not_required", "engine": "in_process"}
        try:
            from orchestrator.design_flow.launcher import connect_temporal
            from orchestrator.design_flow.temporal_flow import TASK_QUEUE
            from orchestrator.design_flow.worker_presence import describe_pollers
            from orchestrator.temporal_worker import temporal_host, temporal_namespace

            client = await asyncio.wait_for(
                connect_temporal(temporal_host(), temporal_namespace()), timeout=5.0
            )
            pollers = await asyncio.wait_for(describe_pollers(client, TASK_QUEUE), timeout=5.0)
        except Exception as exc:  # noqa: BLE001 - health must never fail on the probe
            return {"available": False, "status": "unknown", "reason": str(exc)}
        if not pollers:
            return {
                "available": True,
                "status": "absent",
                "task_queue": TASK_QUEUE,
                "reason": f"no worker is polling {TASK_QUEUE!r}; design-flow runs are refused",
            }
        return {
            "available": True,
            "status": "ok",
            "task_queue": TASK_QUEUE,
            "pollers": len(pollers),
        }

    @staticmethod
    async def _vendor_connectors_report() -> dict[str, Any]:
        """Vendor connectors and their auth state (FORGE-427). Never raises."""
        import os

        gateway_url = (os.environ.get("METAFORGE_GATEWAY_URL") or "").strip()
        try:
            if gateway_url:
                import httpx

                from metaforge.mcp.gateway_auth import gateway_auth_headers

                async with httpx.AsyncClient(timeout=10.0, headers=gateway_auth_headers()) as http:
                    response = await http.get(f"{gateway_url.rstrip('/')}/v1/vendors/connectors")
                response.raise_for_status()
                connectors = response.json().get("connectors", [])
            else:
                from api_gateway.vendors.service import connector_report

                connectors = await connector_report()
        except Exception as exc:  # noqa: BLE001 - health must never fail on the probe
            return {"available": False, "status": "unknown", "reason": str(exc)}
        problems = [c["connector"] for c in connectors if c.get("auth") != "ok"]
        return {
            "available": True,
            "status": "none_configured" if not connectors else "degraded" if problems else "ok",
            "connectors": connectors,
            **({"problems": problems} if problems else {}),
        }

    @staticmethod
    def _model_routing_report() -> dict[str, Any]:
        from orchestrator.harness.providers.routing import effective_routing

        try:
            view = effective_routing()
            # Routes whose provider has no credentials are named here, not
            # dropped: a role the operator routed would otherwise look healthy.
            return {"available": True, "status": "degraded" if view["problems"] else "ok", **view}
        except Exception as exc:  # noqa: BLE001 - health must never fail on routing
            return {"available": False, "reason": str(exc)}

    async def _health_check(self) -> dict[str, Any]:
        """Aggregate health across every adapter into one report.

        FORGE-332: this used to return ``status: "healthy"`` unconditionally
        and list each adapter's tool count *from registration* -- so a gateway
        with every CAD container down answered "healthy" with a full adapter
        list. Nothing here had asked an adapter anything.

        That is worse than the tools/list problem it resembles (FORGE-339),
        where the tool count at least shrank. A health report that cannot say
        unhealthy is the one thing a doctor reads, and /metaforge:doctor is
        built on this.

        The service stays ``healthy`` only when every adapter answers;
        otherwise ``degraded``, naming the ones that did not. The HTTP status
        stays 200 either way -- the MCP server *is* up, and an orchestrator
        restarting the gateway because an optional CAD container is down
        would be the wrong cure.
        """
        now = datetime.now(UTC)
        uptime = (now - self._start_time).total_seconds()

        # The reporter does not probe itself: an entry that is reachable by
        # construction is noise in a diagnostic, and it would disagree with
        # `adapter_count` (FORGE-409).
        adapter_health = list(
            await asyncio.gather(*(self._probe_adapter(a) for a in self._domain_adapters()))
        )
        unreachable = [a["adapter_id"] for a in adapter_health if not a["reachable"]]
        # FORGE-379: publish each probe so an alert can fire on a down
        # adapter, rather than it waiting for somebody to run the doctor.
        if self._metrics is not None:
            for entry in adapter_health:
                try:
                    self._metrics.record_mcp_adapter_probe(
                        str(entry["adapter_id"]), bool(entry["reachable"])
                    )
                except Exception as exc:  # noqa: BLE001 — never fail health
                    logger.warning("mcp_adapter_probe_metric_failed", error=str(exc))

        # FORGE-411: which code this process is actually running. The sidecar
        # on fidel-dev served two-day-old code beside a current checkout and
        # nothing said so -- the symptoms looked like a smaller deployment, so
        # four bug reports were filed against that run and two of their
        # findings were not real. The expensive part was not the stale image;
        # it was that staleness took inference to establish.
        from metaforge.mcp.build_info import code_version

        version_info = code_version(reloads=self._reloads)
        code = version_info.report()
        if self._metrics is not None:
            try:
                self._metrics.record_mcp_code_version(version_info.result, reloads=self._reloads)
            except Exception as exc:  # noqa: BLE001 — never fail health
                logger.warning("mcp_code_version_metric_failed", error=str(exc))
        if version_info.stale:
            # Logged as well as reported, because the alert is what makes this
            # useful to somebody who is not already looking at the health
            # call -- which is the entire failure being fixed.
            logger.warning(
                "mcp_running_stale_code",
                build_sha=code["build_sha"],
                source_sha=code["source_sha"],
            )

        report: dict[str, Any] = {
            "service": "metaforge-mcp",
            "version": self._version,
            # FORGE-951: the version is always the installed image's. A process
            # that hot-reloads a mounted checkout runs that instead, and
            # code.running_sha says which commit, or unknown.
            "version_of": "image",
            "runs": "mounted checkout (code.running_sha)" if self._reloads else "image",
            "code": code,
            # A stale process is not "healthy": it answers every request
            # correctly for code nobody is looking at.
            "status": "stale" if code.get("stale") else "degraded" if unreachable else "healthy",
            "uptime_seconds": round(uptime, 1),
            # Excludes the health adapter itself: it is the reporter, not a
            # reportee, and counting it would tell an operator they have one
            # more tool adapter than they wired (FORGE-409).
            "adapter_count": len(self._domain_adapters()),
            "tool_count": len(self._tool_index),
            # FORGE-420: with the `core` profile the client sees 21 tools and
            # this said 117, so /metaforge:doctor reported "96 tools are not
            # reaching the client" and named cadquery, freecad, calculix and
            # kicad as missing. That was the profile working as designed,
            # diagnosed as a fault. `tool_count` stays the registered
            # catalogue -- it is a real fact and other callers read it -- and
            # this says what *this connection* is actually served.
            "profile": self._profile_report(),
            # FORGE-332: A5 asks the doctor about four things -- gateway,
            # adapters, auth and version skew. The adapters are probed
            # above; these two are the rest, and neither was answerable
            # from this call before. The doctor workflow already told the
            # agent to "report the auth mode", which it could only do by
            # inventing one.
            "auth": (
                self._auth_posture.report()
                if self._auth_posture is not None
                else dict(UNKNOWN_AUTH)
            ),
            "client": self._client_report(),
            # FORGE-413: whether anything this server records reaches
            # Prometheus. It did not, for every MCP metric, and the only way
            # to find out was to query Prometheus and get zero series back --
            # which reads like a quiet system. Asking the doctor is cheaper.
            "telemetry": self._telemetry_report(),
            # FORGE-371: a doctor that cannot say "links are off" leaves the
            # reader to conclude the tools simply never produce them.
            "dashboard_links": (
                "enabled"
                if self._deeplinks.configured
                else "disabled (no METAFORGE_DASHBOARD_URL configured)"
            ),
            "adapters": adapter_health,
            # FORGE-476: what the model calls cost in the last 24 h. Read from
            # the shared usage store; "available": false says it could not be
            # read, which is not the same as nothing having been spent.
            "llm_usage_24h": self._llm_usage_report(),
            # FORGE-477: which model each role is routed to.
            "model_routing": self._model_routing_report(),
            # FORGE-475: whether anything polls the design-flow queue. Runs
            # are refused without one, and this is where an operator sees why.
            "design_flow_worker": await self._design_flow_worker_report(),
            # FORGE-427: each vendor connector's mode and whether its
            # credential works now, so a refused key is seen before an order.
            "vendors": await self._vendor_connectors_report(),
        }
        if unreachable:
            # Named at the top level as well as per-adapter: a caller that
            # reads only `status` still gets told what to look at.
            report["unreachable_adapters"] = unreachable
            report["detail"] = (
                f"{len(unreachable)} of {len(self._adapters)} adapters did not answer: "
                f"{', '.join(unreachable)}. Their tools are registered but calls to them "
                "will fail."
            )
            logger.warning(
                "unified_mcp_health_degraded",
                unreachable=unreachable,
                adapter_count=len(self._adapters),
            )
        return report


#: Exception type -> the ``error_class`` label (FORGE-379).
#:
#: Reuses the exception taxonomy the server already raises rather than
#: inventing a parallel one. A second list is a list that can disagree with
#: the errors clients actually receive, and the disagreement nobody notices
#: is the one where a dashboard says "tool failures" for a queue of writes
#: waiting on a human.
_ERROR_CLASSES: tuple[tuple[str, str], ...] = (
    ("ToolNotFoundError", "tool_not_found"),
    ("PromptNotFoundError", "prompt_not_found"),
    ("ResourceNotFoundError", "resource_not_found"),
    ("ResourceReadError", "resource_read_failed"),
    ("ApprovalNotConfiguredError", "approval_not_configured"),
    ("ApprovalRejectedError", "approval_refused"),
    # FORGE-741: waiting on a person the client was told about, not refused.
    ("ApprovalHandedOffError", "approval_handed_off"),
    ("ApprovalLedgerUnavailableError", "approval_ledger_unavailable"),
    # FORGE-487: a design-flow service call outside its run, its project, or
    # the tools a service may use. Its own label: a rise means a phase is
    # reaching for something it was never given, not that approvals are slow.
    ("ServiceScopeError", "service_scope_refused"),
    # FORGE-859: a signed-in account's call outside its projects.
    ("ProjectScopeError", "project_scope_refused"),
    # FORGE-393. Separate labels on purpose: a rise in the first means a
    # client is still passing the old argument, a rise in the second means
    # approvals are landing without an identified human -- different faults
    # with different fixes, and folding them together hides both.
    ("ApproverArgumentRejectedError", "approver_caller_supplied"),
    ("HumanAuthorityRequiredError", "human_authority_missing"),
    ("ToolHandlerError", "tool_execution_error"),
)


def error_class(exc: BaseException) -> str:
    """The metric label for one failure.

    Matched on the exception's own type name so a subclass added later is
    still classified, and anything unrecognised is ``unexpected`` rather
    than being folded into a known bucket -- an error nobody has classified
    should stand out, not hide inside ``tool_execution_error``.
    """
    names = {cls.__name__ for cls in type(exc).__mro__}
    for name, label in _ERROR_CLASSES:
        if name in names:
            return label
    return "unexpected"


class SessionHandleError(ValueError):
    """A ``metaforge_session`` argument that is not a session handle (FORGE-831)."""


def _context_for_handle(ctx: Any, handle: UUID) -> Any:
    """``ctx`` moved onto the session ``handle`` names, in that session's project.

    FORGE-831. The transport built ``ctx`` before the handle was read, so its
    project is the transport session's sticky scope, or none. The handle's
    own binding is more specific (the caller named it on this call), so it
    replaces that; a handle with no binding yet keeps the transport's scope.
    Without this, a tool with no ``project_id`` argument ran unscoped and was
    held as naming no project, whatever the project's approval policy said.
    """
    from mcp_core.context import bound_project

    update: dict[str, Any] = {"session_id": handle}
    bound = bound_project(handle)
    if bound is not None:
        update["project_id"] = bound
    return ctx.model_copy(update=update)


def _stable_session() -> str:
    """The call's session id when the caller presented one, else ``""``."""
    try:
        from mcp_core.context import current_context

        ctx = current_context()
    except Exception:  # noqa: BLE001 - no context: no session
        return ""
    return str(ctx.session_id) if ctx.session_is_stable else ""


def _item_prompt_lifetime(item: dict[str, Any]) -> float:
    """How long a prompt about one approval item may stay open, in seconds.

    Until the item's own ``deadline`` when it has one, and never longer than
    :data:`MAX_PROMPT_SECONDS`. A deadline already past gives 0: not asked.
    """
    deadline = item.get("deadline") or item.get("expires_at")
    if not deadline:
        return MAX_PROMPT_SECONDS
    try:
        when = datetime.fromisoformat(str(deadline).replace("Z", "+00:00"))
    except ValueError:
        return MAX_PROMPT_SECONDS
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    left = (when - datetime.now(UTC)).total_seconds()
    return max(0.0, min(left, MAX_PROMPT_SECONDS))


def _effective_project(arguments: dict[str, Any]) -> str | None:
    """Which project this call lands in, for the reviewer and the policy.

    In order (FORGE-831): an explicit ``project_id`` argument, exactly as at
    the data layer; then the project of the ``metaforge_session`` handle,
    which ``_context_for_handle`` has already put on the context; then the
    transport session's sticky scope (FORGE-335). Every hold, policy,
    delegation and approval-key decision reads it from here.
    """
    explicit = arguments.get("project_id")
    if isinstance(explicit, str) and explicit:
        return explicit
    try:
        from mcp_core.context import bound_project, current_context

        ctx = current_context()
        scoped = ctx.project_id
        if scoped is None and ctx.session_is_stable:
            # A binding made after this context was built still counts.
            scoped = bound_project(ctx.session_id)
    except Exception:  # noqa: BLE001 — a missing project must not block approval
        return None
    return str(scoped) if scoped else None


def _requester() -> str | None:
    """Who asked for this call, recorded on its approval.

    Only an identity this server established (a signed-in person,
    ``sub:<subject>``); a typed-in actor header records nothing. With it, the
    person can see and decide their own held call before it has a project.
    """
    try:
        from mcp_core.context import current_context

        return current_context().requester
    except Exception:  # noqa: BLE001 — a missing requester must not block approval
        return None


# ---------------------------------------------------------------------------
# Bootstrap helper
# ---------------------------------------------------------------------------


#: Collaborator names ``bootstrap_tool_registry`` accepts, resolved once from
#: the real function at import (FORGE-415).
#:
#: Read here rather than per call because the module global is rebindable: a
#: test that patches ``bootstrap_tool_registry`` would otherwise have the
#: validation check the *patch's* signature and reject every real
#: collaborator -- which is how this was first written, and a test caught it.
_BOOTSTRAP_COLLABORATORS: frozenset[str] = frozenset(
    inspect.signature(bootstrap_tool_registry).parameters
)


def split_image_content(result: Any) -> tuple[Any, list[dict[str, Any]]]:
    """Lift ``images[].png_base64`` out of a tool result as MCP image blocks.

    Returns the result without the base64 (each image keeps its other fields
    plus ``content_index``, its block's position in ``content``) and the
    image blocks. Anything else comes back unchanged with no blocks. Only the
    standard ``tools/call`` reply does this: the legacy ``tool/call`` dialect
    the gateway's own bridge uses still gets the base64 in the result.
    """
    if not isinstance(result, dict):
        return result, []
    # The sidecar's tool result wraps the adapter's output as
    # {tool_id, status, data}; the images are in data.
    wrapped = result.get("data")
    if isinstance(wrapped, dict) and isinstance(wrapped.get("images"), list):
        lean, lifted = split_image_content(wrapped)
        return ({**result, "data": lean}, lifted) if lifted else (result, [])
    if not isinstance(result.get("images"), list):
        return result, []
    blocks: list[dict[str, Any]] = []
    images: list[Any] = []
    for image in result["images"]:
        data = image.get("png_base64") if isinstance(image, dict) else None
        if not isinstance(data, str) or not data:
            images.append(image)
            continue
        blocks.append({"type": "image", "data": data, "mimeType": "image/png"})
        rest = {k: v for k, v in image.items() if k != "png_base64"}
        # Position 0 is the JSON text block.
        images.append({**rest, "content_index": len(blocks)})
    if not blocks:
        return result, []
    return {**result, "images": images}, blocks


async def build_unified_server(
    adapter_ids: list[str] | None = None,
    knowledge_service: Any = None,
    twin: Any = None,
    constraint_engine: Any = None,
    project_backend: Any = None,
    memory_client: Any = None,
    memory_insight_store: Any = None,
    twin_allow_mutations: bool = False,
    profile: str | None = None,
    agent_session_store: Any = None,
    capture_sessions: bool = False,
    decision_recorder: Any = None,
    geometry_recorder: Any = None,
    blob_stager: Any = None,
    component_catalog_store: Any = None,
    component_intent_llm: Any = None,
    component_recorder: Any = None,
    brief_provider: Any = None,
    dashboard_url: str | None = None,
    metrics: Any = None,
    caller: Caller = Caller.UNTRUSTED,
    approval_gate: Any = None,
    approval_ledger: Any = None,
    reloads: bool = False,
    **collaborators: Any,
) -> UnifiedMcpServer:
    """Discover and instantiate every enabled adapter, then wrap.

    Reuses ``tool_registry.bootstrap.bootstrap_tool_registry`` so the
    unified server picks up the same env-driven adapter allow-list
    (``METAFORGE_ADAPTERS``, ``METAFORGE_ADAPTER_<ID>_ENABLED``) as the
    main gateway. Knowledge adapter is included only when a
    ``KnowledgeService`` instance is supplied (matches the gateway
    contract from MET-335). Twin and constraint adapters are included
    only when ``twin`` and ``constraint_engine`` are supplied (MET-421).
    Memory adapter is included only when a ``MemoryClient`` is
    supplied (MET-453); the optional ``memory_insight_store`` is
    forwarded so ``memory.list_insights`` works (MET-477).

    ``twin_allow_mutations`` (MET-488) forwards to the twin adapter:
    when True, ``twin.query_cypher`` accepts mutating Cypher
    (CREATE / MERGE / SET / DELETE) so work-products can be created and
    the digital thread built over MCP. Off by default; every call is
    audit-logged by the adapter regardless.

    ``capture_sessions`` (MET-496) turns on server-side auto-capture: when
    True *and* ``agent_session_store`` is supplied, every tool call is
    recorded as an action/error event in an agent session, so MCP/CLI work
    shows up in ``/sessions`` with no client cooperation.

    ``component_catalog_store`` + ``component_intent_llm`` (MET-436):
    the ``component`` adapter (component.search_parametric +
    component.search_intent) registers only when both are supplied,
    together with ``knowledge_service`` (reused for the intent-search
    fuzzy fallback) — same runtime-injected pattern as ``knowledge``.

    ``component_recorder`` (MET-436 follow-up): when supplied, registers
    ``twin.record_component_selection``, which persists one chosen
    ``component.search_*`` result as a BOMItem work product + project
    link. ``None`` skips registration (same pattern as
    ``decision_recorder``).
    """
    # FORGE-415: this used to name each collaborator again, a second list
    # beside `bootstrap_tool_registry`'s own -- and it was 38 short. Each
    # missing one gates a tool registration, so those tools registered in the
    # gateway and never in the sidecar: `twin.record_engineering_entity`, the
    # whole Engineering Intent & Requirements Harness, `record_document`,
    # `record_constraint_set`, `propose_change` and more were invisible to
    # every external MCP client.
    #
    # Nothing could see it. Every unit test constructs the adapter directly
    # and supplies the collaborator itself, so the factory being narrower
    # than the thing it builds is exactly the gap tests do not cover -- the
    # same shape as FORGE-406 (an approval gate with no production caller)
    # and FORGE-413 (a metrics collector never passed).
    #
    # So the second list is gone. Named parameters this function has its own
    # use for stay named; everything else is forwarded, and an unknown key is
    # rejected rather than silently dropped -- a typo'd collaborator name
    # would otherwise reproduce this bug one tool at a time.
    forwarded: dict[str, Any] = {
        "adapter_ids": adapter_ids,
        "knowledge_service": knowledge_service,
        "twin": twin,
        "constraint_engine": constraint_engine,
        "project_backend": project_backend,
        "memory_client": memory_client,
        "memory_insight_store": memory_insight_store,
        "twin_allow_mutations": twin_allow_mutations,
        "agent_session_store": agent_session_store,
        "decision_recorder": decision_recorder,
        "geometry_recorder": geometry_recorder,
        "blob_stager": blob_stager,
        "component_catalog_store": component_catalog_store,
        "component_intent_llm": component_intent_llm,
        "component_recorder": component_recorder,
        "brief_provider": brief_provider,
    }
    if collaborators:
        unknown = sorted(set(collaborators) - _BOOTSTRAP_COLLABORATORS)
        if unknown:
            raise TypeError(
                "build_unified_server: bootstrap_tool_registry accepts no "
                f"collaborator named {unknown}. A silently ignored name is how "
                "a tool goes missing from one deployment and not another."
            )
        forwarded.update(collaborators)
    registry: ToolRegistry = await bootstrap_tool_registry(**forwarded)
    capture = (
        SessionCapture(agent_session_store)
        if capture_sessions and agent_session_store is not None
        else None
    )
    return UnifiedMcpServer(
        adapters=registry.list_adapter_servers(),
        reloads=reloads,
        session_capture=capture,
        tool_registry=registry,
        profile=profile,
        dashboard_url=dashboard_url,
        metrics=metrics,
        # FORGE-387: conservative by default, like the constructor. The
        # sidecar's transport overrides it with declare_caller(); an
        # in-process caller (a test, an embedding host) says so here.
        caller=caller,
        # Where a held write goes. The gateway builds one from its own
        # approval store; an embedding host supplies its own.
        approval_gate=approval_gate,
        approval_ledger=approval_ledger,
    )
