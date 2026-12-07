"""Which tool calls a human has to authorise, and why (FORGE-359).

MetaForge already holds writes for approval — but only on the chat path.
``HarnessRuntime.call_tool`` pauses on ``ToolSpec.requires_approval``
(``orchestrator/harness/runtime.py``), and nothing on the MCP path consults
anything at all. So the same ``twin.commit_geometry`` is gated when a person
asks for it in the dashboard and ungated when Claude Code, Codex or ChatGPT
asks for it over MCP.

F1 is the rule that it should not matter who asked. This module is the
decision half of that: given a tool id and who is calling, say whether the
call is held. Actually holding it needs a store and a person to click a
button, which lives in the gateway layer — ``mcp_core`` stays free of
``api_gateway`` imports, the same way the twin adapter takes injected
recorders rather than importing upward.

The classification is not a second list. It reads
:mod:`mcp_core.annotations`, which already decided — deliberately, per tool,
with a safe default — whether each of the 97 tools modifies anything. A
second list would be a list that can disagree with the one the client is
shown, and the disagreement nobody notices is the one where the tool says
``readOnlyHint: true`` and the gate waves it through.

Layer-1 module: stdlib only.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

import structlog

from mcp_core.annotations import ADDITIVE, DESTRUCTIVE, annotations_for
from mcp_core.cypher import is_read_only_cypher

logger = structlog.get_logger(__name__)


class Caller(StrEnum):
    """Where a tool call came from.

    The distinction that matters is not which product is calling but how much
    the server knows about who is behind it. A stdio connector on the
    engineer's own machine is that engineer; a token arriving over a tunnel
    is whoever holds the token.
    """

    #: stdio on the user's own machine — the engineer is present by construction.
    LOCAL = "local"
    #: An authenticated remote client (OAuth identity resolved).
    REMOTE = "remote"
    #: Reached us over a tunnel or relay, or we could not establish identity.
    UNTRUSTED = "untrusted"
    #: The design-flow worker, authenticated by a dedicated service key and
    #: bound to a running, approved run and its project (FORGE-487). Assigned
    #: per request by the HTTP transport, never as a server-wide default.
    SERVICE = "service"
    #: An MCP session working a phase task it claimed, on a running
    #: client-mode run (FORGE-584). Assigned per request only when the owner
    #: turned the grant on (``METAFORGE_CLIENT_TASK_WRITES``) and the gateway
    #: confirms the claim; never a transport default.
    CLIENT_TASK = "client_task"


@dataclass(frozen=True)
class Decision:
    """Whether a call proceeds, and the sentence a human will read."""

    tool_id: str
    requires_approval: bool
    reason: str
    #: The call may not run at all, held or not (FORGE-487). Only the service
    #: caller gets this: a hold has no person waiting in a server-driven run.
    refused: bool = False


#: Callers a deployment may exempt from holding.
#:
#: This went back and forth, so the reasoning is worth keeping. The chat path
#: already holds local writes (``HarnessRuntime`` pauses on
#: ``requires_approval`` whoever is chatting), which argues for holding local
#: MCP writes too — a stdio agent runs tool calls on its own, and being on
#: the same laptop is not the same as watching.
#:
#: But holding needs somewhere to answer. A stdio session has no approval
#: surface: no dashboard is necessarily open, and the MCP client cannot
#: render one until elicitation lands (F2, FORGE-360). Holding there with
#: nothing to hold against is not a guardrail, it is an outage — every write
#: refused, no way to allow it.
#:
#: So local is exempt *by default* and remote never is, which is also what
#: the spec asks for: requests arriving through a tunnel get read-only plus
#: approval-held writes. Once F2 gives stdio somewhere to answer, the default
#: should flip and this comment should be the thing that gets deleted.
_EXEMPTIBLE: frozenset[Caller] = frozenset({Caller.LOCAL})


#: Tools whose entire output is a record of a *human's* decision (FORGE-393).
#:
#: These are different in kind from an ordinary write. ``twin.commit_geometry``
#: writes geometry the model produced, and holding it for approval is about
#: consent. ``twin.attempt_promotion`` writes down *who authorised* a maturity
#: promotion — the human is not consenting to the write, the human **is** the
#: content. So the identity has to come from whoever answered the approval, and
#: never from an argument the model filled in.
#:
#: Two consequences, both enforced below and in the dispatcher:
#:
#: * the local-write exemption does not apply. A stdio session with no approval
#:   surface cannot promote, because there is no human in it to record. That is
#:   a refusal, not an outage: the alternative is a gate signed by nobody.
#: * an approval that arrives without an identified approver is not enough.
HUMAN_AUTHORITY_TOOLS: frozenset[str] = frozenset(
    {
        "twin.attempt_promotion",
        # FORGE-400 found these two while checking that no tool lets an agent
        # approve its own call. They had the identical FORGE-393 bug:
        # `twin.approve_design_loop` took `approved_by` as an argument and
        # `twin.approve_engineering_change` took `approver`, so the model
        # named the human whose approval was being recorded.
        #
        # FORGE-393 fixed promotion and guarded `ect.approve` against a
        # *blank* approver -- which is not the same as guarding it against a
        # supplied one, and the difference is the whole bug.
        "twin.approve_design_loop",
        "twin.approve_engineering_change",
        # FORGE-762: confirming a vision model's reading of a sketch is what
        # turns it into concept input. The person confirming is the content,
        # so the model can neither name them nor confirm its own reading.
        "twin.confirm_sketch_reading",
        # R8: accepting a part's estimates is what lets them back a fit,
        # interference, DFM or release check. The person accepting is the
        # content, so the model can neither name them nor accept its own.
        "twin.confirm_estimate",
        # FORGE-824: handing Imagine over to Develop, and reopening it, are a
        # person's decisions. An agent reaches them only when the gateway
        # owner delegates human authority (METAFORGE_ALLOW_AGENT_HUMAN_AUTHORITY),
        # and the record names the agent and the person it acted for.
        "twin.imagine_handover",
        "twin.imagine_rework",
        # FORGE-827: accepting an assumption, or confirming a scenario, is the
        # person's statement about their product. An agent makes it only
        # under the same delegation, and the record names the agent.
        "twin.imagine_accept",
        # Accepting a failing ERC/DRC or an assembly finding for the release:
        # the person is the content. A delegated agent decides it only under
        # the release flag (RELEASE_DELEGATED_TOOLS), recorded for the person.
        "twin.accept_release_finding",
    }
)

#: The owner's switch that lets an agent decide human-authority steps for a
#: person (FORGE-510, FORGE-824). Read in the process that decides the call.
ALLOW_AGENT_HUMAN_AUTHORITY_ENV = "METAFORGE_ALLOW_AGENT_HUMAN_AUTHORITY"


def human_authority_delegated() -> bool:
    """Whether the owner delegates human-authority decisions to agents, here.

    Off by default. On, a human-authority call from an agent that names
    itself and the person it acts for is recorded as a delegated approval
    instead of being held on a prompt nobody can answer (FORGE-827). It is
    never a policy approval: :func:`never_auto_approved` is unaffected.
    """
    raw = os.environ.get(ALLOW_AGENT_HUMAN_AUTHORITY_ENV, "")
    return raw.strip().lower() in ("1", "true", "yes", "on")


#: The owner's switch that lets an agent fix the release baseline and decide
#: the manufacturing release approval for a person (FORGE-834). Separate from
#: :data:`ALLOW_AGENT_HUMAN_AUTHORITY_ENV`: delegating human-authority steps
#: does not delegate a release, and the reverse. Read where the call lands.
ALLOW_AGENT_RELEASE_ENV = "METAFORGE_ALLOW_AGENT_RELEASE"

#: The release steps an owner may delegate to an agent (FORGE-834).
#:
#: ``twin.create_baseline`` fixes the configuration and advances every member
#: to ``baselined``; ``twin.approve_release`` approves the project's
#: manufacturing release approval. Neither is ever approved by a policy (see
#: :func:`never_auto_approved`). With the release flag on, a call from an
#: agent that names itself and the person it acts for is recorded as that
#: agent's decision for the person and runs.
#:
#: ``twin.accept_release_finding`` accepts a failing ERC/DRC or an assembly
#: finding for the release. It is also a human-authority tool: without the
#: release flag it is held for a person, and the person who approves the hold
#: is the one recorded.
RELEASE_DELEGATED_TOOLS: frozenset[str] = frozenset(
    {"twin.create_baseline", "twin.approve_release", "twin.accept_release_finding"}
)

#: An agent deciding its own staged upload, under the human-authority flag.
#: A person decides an upload in the dashboard, ``forge approvals`` or
#: ``approvals.decide``; this tool exists only for a delegated agent.
UPLOAD_DECISION_TOOLS: frozenset[str] = frozenset({"files.decide_upload"})

#: Tools that exist only for a delegated agent, refused outright otherwise. A
#: person approves a release with ``twin.approve_engineering_entity`` or in the
#: dashboard, and decides an upload there too, so holding one of these for a
#: person would ask for an approval that still would not let it run.
DELEGATED_ONLY_TOOLS: frozenset[str] = frozenset({"twin.approve_release", *UPLOAD_DECISION_TOOLS})

#: Library writes an owner may delegate under the human-authority flag:
#: registering or updating a library entry (a standard fastener, a material,
#: a machine). The entry records the agent and the person it acted for, so
#: nobody reads it as checked by that person.
LIBRARY_DELEGATED_PREFIXES: tuple[str, ...] = ("library.register_", "library.update_")

#: Never delegated, under any flag: they act in the physical world or spend
#: money. A person decides each one.
NEVER_DELEGATED: frozenset[str] = frozenset(
    {"library.dispatch_job", "library.record_job_result", "vendor.place_order"}
)


def release_delegated() -> bool:
    """Whether the owner delegates the release baseline and approval to agents, here.

    Off by default. It is never a policy approval: :func:`never_auto_approved`
    is unaffected, and :func:`human_authority_delegated` does not imply it.
    """
    raw = os.environ.get(ALLOW_AGENT_RELEASE_ENV, "")
    return raw.strip().lower() in ("1", "true", "yes", "on")


#: The owner's switch that turns approval holds off on this MetaForge.
APPROVALS_ENV = "METAFORGE_APPROVALS"

#: Tools that spend money outside MetaForge: a hold is kept even with
#: approvals off, because an order cannot be taken back.
SPENDING_TOOLS: frozenset[str] = frozenset({"vendor.place_order"})


def approvals_off() -> bool:
    """Whether the people who run this MetaForge turned approval holds off.

    ``METAFORGE_APPROVALS=off`` in the deployment's environment, in any
    environment: local, staging or production. Off by default. With it off,
    a write that would wait for a person runs at once (the server logs each
    one), except :func:`held_even_with_approvals_off`.
    """
    raw = os.environ.get(APPROVALS_ENV, "").strip().lower()
    return raw in ("off", "0", "false", "no")


def held_even_with_approvals_off(tool_id: str) -> bool:
    """Calls that wait for a person even when approvals are off.

    A human-authority or release step records a person's decision, so
    running it with nobody deciding would write down an authority that does
    not exist; an order spends money. Those keep their own routes (a person,
    or the owner's delegation switches).
    """
    return (
        requires_human_authority(tool_id)
        or requires_release_delegation(tool_id)
        or tool_id in SPENDING_TOOLS
    )


def requires_release_delegation(tool_id: str) -> bool:
    """Is this a release step only a person, or an agent the owner delegates, decides?"""
    return tool_id in RELEASE_DELEGATED_TOOLS


#: Tools that write, but write *bookkeeping about the agent's own work* —
#: not design state (FORGE-407).
#:
#: Holding these was a real outage rather than a guardrail. `session.start`
#: is how an external harness attributes its work at all (FORGE-366/G1), so
#: refusing it meant every remote plugin ran unattributed — the opposite of
#: what session capture is for. And there is nothing to protect: an agent
#: cannot damage a design by recording that it did something.
#:
#: They remain `readOnlyHint: false` in the annotations, because they do
#: write and telling a client otherwise would be a lie. The gate knows the
#: difference between "writes" and "writes something worth holding".
BOOKKEEPING: frozenset[str] = frozenset(
    {
        "session.start",
        "session.log_event",
        "session.complete",
        # FORGE-730: a client reviewer's own output: advice on a gate, not
        # design state. Holding it would ask a person to approve the advice.
        "review.claim",
        "review.submit",
        # FORGE-647: shows a committed part in the live assembly view and
        # records nothing in the twin. Holding each placement for approval
        # would make the view a series of prompts instead of a build.
        "twin.place_part",
        # FORGE-924 (R2): a component photo kept as evidence. It adds a record
        # beside the part, changes no design state and can never support a
        # claim; holding every photo made a photo-built model a run of prompts.
        "twin.record_component_photo",
    }
)


#: Tools that write, but whose write is itself held for a human, or is only
#: allowed by an approval a human already gave (FORGE-471).
#:
#: Holding the *call* on these asked the same person the same question twice,
#: and before anything useful could happen:
#:
#: * ``flow.propose`` writes a flow version in ``proposed`` and parks an
#:   approval for it. That approval is the review: nothing runs until a person
#:   answers it. Holding the call first meant a full proposal needed two
#:   approvals, and an intent-only call, whose answer is ``needs_input``
#:   questions and writes nothing at all (FORGE-463), timed out waiting for a
#:   person before the user could even be asked.
#: * ``flow.start_run`` starts a run on a flow version. ``POST /v1/runs``
#:   refuses any version that is not approved with 409, on every engine, so
#:   the version approval is the authorisation. A call-level hold added
#:   nothing: approving the call cannot make an unapproved version start, and
#:   for an approved one it only asked again.
#:
#: ``run.start_design_flow`` is deliberately not here. It starts a built-in
#: template, which has no per-run version approval behind it, so the call hold
#: is the only consent that run gets.
#:
#: Like ``BOOKKEEPING`` these keep ``readOnlyHint: false``: they do write.
DOWNSTREAM_APPROVED: frozenset[str] = frozenset(
    {
        "flow.propose",
        "flow.start_run",
        # FORGE-539: propose holds the patch for a person; apply is refused
        # until that person approved it. A call hold would ask twice.
        "flow.patch",
        # FORGE-582: the tool's whole job is to ask the person to decide a
        # gate, in the client's own prompt, and record their answer. Holding
        # the call first would ask that person twice for one decision. The
        # agent cannot answer the prompt, and a client that cannot show one
        # gets no decision at all.
        "flow.await_gate",
        # FORGE-722: same shape as flow.await_gate, for any pending item.
        "approvals.decide",
        # Files in from outside are staged, and the staged upload is an
        # approval of its own (kind upload): nothing reaches the twin until a
        # person approves it. Holding the call too would ask them twice.
        "files.import",
        "files.request_upload",
        "files.import_local",
    }
)


#: Tools whose approval depends on the *call*, not the tool.
#:
#: `twin.query_cypher` is one tool that is either a read or a write depending
#: on its query. Classifying per tool meant that on a deployment with
#: `--allow-twin-mutations` — which is every deployment that can build a
#: digital thread — a plain `MATCH ... RETURN` was refused as "may overwrite
#: or remove data" (FORGE-407). The annotation still has to be per tool (the
#: MCP spec has no per-call hint), so the two deliberately disagree: the hint
#: is the cautious answer, the gate is the accurate one.
ARGUMENT_CLASSIFIED: frozenset[str] = frozenset({"twin.query_cypher"})


#: Tool families the design-flow service caller may never write through.
#: ``project.*`` creates, renames or deletes projects, ``flow.*`` and ``run.*``
#: propose flows and start runs. A phase works inside the project and run it
#: was given; reshaping either is an administrator's call (FORGE-487).
#: FORGE-584: ``phase.*`` too. The worker's phase brain has no business
#: taking client tasks.
# FORGE-722/730: approvals and gate reviews are a person's, or a client reviewer's.
SERVICE_REFUSED_PREFIXES: tuple[str, ...] = (
    "project.",
    "flow.",
    "run.",
    "phase.",
    "approvals.",
    "review.",
)

#: What a client working a claimed phase task may call that the service
#: worker may not (FORGE-584): handing tasks back, and asking the person to
#: decide the gate that follows.
CLIENT_TASK_ALLOWED: frozenset[str] = frozenset(
    {"phase.list_tasks", "phase.claim", "phase.submit", "flow.await_gate"}
)


def _service_refusal(
    tool_id: str, *, destructive: bool, allowed: frozenset[str] = frozenset()
) -> str | None:
    """Why the service (or client-task) caller may not make this write, or ``None``."""
    if tool_id.startswith(SERVICE_REFUSED_PREFIXES) and tool_id not in allowed:
        return "administers projects, flows or runs"
    if requires_human_authority(tool_id):
        return "records a human decision, which a service cannot supply"
    if destructive:
        return "may overwrite or remove data"
    return None


def _call_is_read_only(tool_id: str, arguments: dict[str, Any] | None) -> bool:
    """Is *this call* a read, for a tool that can be either?"""
    if tool_id != "twin.query_cypher":
        return False
    if arguments is None:
        # No arguments to inspect means no evidence it is a read. Erring the
        # other way would let an unapproved write through on a call this
        # function simply could not see.
        return False
    return is_read_only_cypher(arguments.get("cypher") or arguments.get("query"))


#: Reserved argument key. The dispatcher uses it to hand a human-authority
#: tool the approver it must record.
#:
#: It is stripped from client-supplied arguments before anything else happens,
#: so a model cannot set it itself. Reserving a name only works if the name is
#: taken away first — otherwise it is a convention, and a convention is exactly
#: what the model is free to imitate.
APPROVED_BY_ARG = "__approved_by__"

#: Argument names through which a caller has historically named the deciding
#: human. Supplying one is now an error on a human-authority tool.
CALLER_SUPPLIED_APPROVER_ARGS: frozenset[str] = frozenset({"decided_by", "approver", "approved_by"})


#: Reserved argument key (FORGE-637): the dispatcher sets it on
#: ``twin.commit_geometry`` for a call from an external MCP client (a harness
#: plugin), and the tool then refuses geometry with an uncoloured part. Taken
#: from client-supplied arguments like ``APPROVED_BY_ARG``, so a client can
#: neither set nor clear it.
REQUIRE_PART_COLOURS_ARG = "__require_part_colours__"

#: Reserved argument key (FORGE-834): the dispatcher sets it to the agent's
#: name on a release step it delegated, beside :data:`APPROVED_BY_ARG` (the
#: person the agent acted for). Its presence is what tells a release tool the
#: call was delegated, so a client can neither set nor clear it.
DELEGATED_AGENT_ARG = "__delegated_agent__"

_RESERVED_ARGS = frozenset({APPROVED_BY_ARG, REQUIRE_PART_COLOURS_ARG, DELEGATED_AGENT_ARG})


def strip_reserved_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """Remove dispatcher-reserved keys from whatever the client sent."""
    return {k: v for k, v in arguments.items() if k not in _RESERVED_ARGS}


def reject_caller_supplied_approver(tool_id: str, arguments: dict[str, Any]) -> None:
    """Refuse a call that tries to name its own approving human."""
    if not requires_human_authority(tool_id):
        return
    for field in sorted(CALLER_SUPPLIED_APPROVER_ARGS):
        if arguments.get(field) is not None:
            raise ApproverArgumentRejectedError(tool_id, field)


def requires_human_authority(tool_id: str) -> bool:
    """Does this tool record a named human's decision as its result?"""
    return tool_id in HUMAN_AUTHORITY_TOOLS


#: Writes that work without a person but record one when a person approved
#: the call. Unlike :data:`HUMAN_AUTHORITY_TOOLS` they are not refused to a
#: service or a stdio session: without a named approver they only propose.
#:
#: ``twin.state_manufacturing_context`` takes an agent's values as
#: assumptions. A value becomes ``user_stated`` only when the call was held
#: and a person approved it, and the person recorded is the approver the
#: dispatcher hands over in :data:`APPROVED_BY_ARG`, never a name the model
#: wrote. A project policy's automatic approval names no person.
APPROVER_RECORDED: frozenset[str] = frozenset({"twin.state_manufacturing_context"})


def records_approver(tool_id: str) -> bool:
    """Does this tool record the approving person when one approved the call?"""
    return tool_id in APPROVER_RECORDED


def delegable_library_write(tool_id: str) -> bool:
    """A library register or update an agent may make for a person under the flag."""
    return tool_id.startswith(LIBRARY_DELEGATED_PREFIXES) and tool_id not in NEVER_DELEGATED


def owner_delegable(tool_id: str) -> bool:
    """May an agent run this call for a person under the human-authority flag?

    The human-authority tools and those that record the approving person
    (:func:`delegable_human_authority`), the library registers and updates
    (:func:`delegable_library_write`), and an agent's decision on its own
    upload (:data:`UPLOAD_DECISION_TOOLS`). Never :data:`NEVER_DELEGATED`, and
    never the release steps, which have their own flag. Delegation is not
    policy: :func:`never_auto_approved` is unaffected by any of this.
    """
    if tool_id in NEVER_DELEGATED:
        return False
    return (
        delegable_human_authority(tool_id)
        or delegable_library_write(tool_id)
        or tool_id in UPLOAD_DECISION_TOOLS
    )


#: How a delegated library change names who made it, in the entry's history.
_DELEGATED_PREFIX = "agent "
_DELEGATED_JOIN = " on behalf of "


def delegated_label(agent: str, person: str) -> str:
    """``agent X on behalf of Y``: the author of a change an agent made for a person.

    At most 100 characters, the length a library history keeps.
    """
    a = " ".join(agent.split())[:40] or "unknown"
    p = " ".join(person.split())[:40] or "unknown"
    return f"{_DELEGATED_PREFIX}{a}{_DELEGATED_JOIN}{p}"


def delegated_authority(by: str) -> dict[str, Any]:
    """The authority a recorded author carries.

    ``delegated`` for :func:`delegated_label`'s form, naming the agent and the
    person; ``recorded`` for anything else (a name, ``mcp``, ``unknown``).
    Neither is ever ``verified_by_person``: a library change records who
    asked for it, and nobody checked it on the person's behalf.
    """
    text = str(by or "")
    if text.startswith(_DELEGATED_PREFIX) and _DELEGATED_JOIN in text:
        agent, _, person = text[len(_DELEGATED_PREFIX) :].partition(_DELEGATED_JOIN)
        return {
            "kind": "delegated",
            "agent": agent,
            "on_behalf_of": person,
            "verified_by_person": False,
        }
    return {"kind": "recorded", "by": text or "unknown", "verified_by_person": False}


def delegable_human_authority(tool_id: str) -> bool:
    """May an agent decide this call for a person under the human-authority flag?

    The human-authority tools, and the tools that record the approving person
    (:data:`APPROVER_RECORDED`): with :data:`ALLOW_AGENT_HUMAN_AUTHORITY_ENV`
    on, an agent that names itself and the person it acts for states what
    only that person could state, such as the machine in the manufacturing
    context. The tool records the agent and the person, never the person
    alone. The release steps are not here; they have their own flag.
    """
    return requires_human_authority(tool_id) or records_approver(tool_id)


# -- What a project's approval policy may decide (FORGE-780) -----------------

#: Writes that only illustrate: a concept sketch, image or mesh, a check of
#: one, a rendered view. Each adds a new node beside the work it shows and
#: changes nothing that exists. Listed so ``auto_clean`` can name what it
#: approves; every one is also ``ADDITIVE``.
ILLUSTRATIVE: frozenset[str] = frozenset(
    {
        "twin.render_concept_sketch",
        "twin.render_concept_image",
        "twin.critique_concept_image",
        "twin.generate_concept_mesh",
        # Concept parts: a proposed revision of the 3D concept, never the accepted one.
        "twin.segment_concept_mesh",
        "twin.regenerate_concept_part",
        "twin.complete_concept_part",
        "twin.render_work_product",
        # FORGE-794: a concept sketch proposal; never replaces the accepted one.
        "twin.generate_sketch",
    }
)

#: Tool families that administer projects, flows, runs, approvals, sessions,
#: the shared library and vendors. A policy never approves these: they change
#: what a project is, who decides, or spend outside it.
POLICY_ADMIN_PREFIXES: tuple[str, ...] = (
    "project.",
    "flow.",
    "run.",
    "approvals.",
    "review.",
    "phase.",
    "session.",
    "library.",
    "vendor.",
)


def never_auto_approved(tool_id: str) -> bool:
    """Whether no approval policy may approve this tool, in any mode.

    Human-authority tools (a person is the content), destructive tools, and
    project, flow or run administration always wait for a person. The one
    exception, ``phase.claim`` under ``auto`` (FORGE-745), is decided by its
    own narrower rule before this list is consulted.
    """
    return (
        requires_human_authority(tool_id)
        or requires_release_delegation(tool_id)
        or tool_id in DESTRUCTIVE
        or tool_id.startswith(POLICY_ADMIN_PREFIXES)
    )


def policy_may_approve(tool_id: str, mode: str) -> bool:
    """Whether ``mode`` lets a project's policy approve a held ``tool_id``.

    ``off`` and ``advise`` approve nothing. ``auto_clean`` approves additive
    and illustrative writes. ``auto`` approves any write the guardrails hold
    that is not on the never list. Scope, expiry, the operator cap and the
    spend cap are the gateway's to check; this is only the per-tool rule.
    """
    if never_auto_approved(tool_id):
        return False
    if mode == "auto":
        return True
    if mode == "auto_clean":
        return tool_id in ADDITIVE or tool_id in ILLUSTRATIVE
    return False


def decide(
    tool_id: str,
    *,
    caller: Caller,
    twin_mutations_enabled: bool = False,
    exempt_local_writes: bool = True,
    arguments: dict[str, Any] | None = None,
) -> Decision:
    """Say whether this call needs a human before it runs.

    ``exempt_local_writes`` skips the hold for stdio sessions on the
    engineer's own machine. On by default only because stdio has nowhere to
    answer an approval yet (see ``_EXEMPTIBLE``); set it False in any
    deployment that has a reviewer watching the dashboard. Remote callers
    are never exempt.
    """
    annotations = annotations_for(tool_id, twin_mutations_enabled=twin_mutations_enabled)

    if annotations["readOnlyHint"]:
        return Decision(tool_id, False, "reads only; nothing to authorise")

    if tool_id in ARGUMENT_CLASSIFIED and _call_is_read_only(tool_id, arguments):
        return Decision(
            tool_id,
            False,
            "this call reads only; the tool can write, this query does not",
        )

    if tool_id in BOOKKEEPING:
        return Decision(
            tool_id,
            False,
            "records the agent's own activity, not design state",
        )

    if caller is Caller.SERVICE:
        # FORGE-487. The authorisation is the approved flow version and the
        # gates, bound to a verified run before this is reached (see
        # ``UnifiedMcpServer._service_scope``), so an in-scope write is not
        # held call by call. What stays closed is the set a phase has no
        # business calling. Checked before the human-authority branch so the
        # refusal says "a service cannot", not "held for a human".
        refusal = _service_refusal(tool_id, destructive=bool(annotations["destructiveHint"]))
        if refusal is not None:
            return Decision(
                tool_id, False, f"refused for the service caller: {refusal}", refused=True
            )
        return Decision(
            tool_id,
            False,
            "design-flow service caller inside a running, approved run and its project",
        )

    if caller is Caller.CLIENT_TASK:
        # FORGE-584. The same bounds as the service worker, for a session the
        # server confirmed is working a claimed task on a running client-mode
        # run, and only when the owner turned the grant on. Refused rather
        # than held for the same reason as the service caller: a write the
        # task may never make should not wait for a person.
        refusal = _service_refusal(
            tool_id,
            destructive=bool(annotations["destructiveHint"]),
            allowed=CLIENT_TASK_ALLOWED,
        )
        if refusal is not None:
            return Decision(
                tool_id, False, f"refused while working a phase task: {refusal}", refused=True
            )
        return Decision(
            tool_id,
            False,
            "client working a claimed phase task inside a running, approved run and its project",
        )

    if tool_id in DOWNSTREAM_APPROVED:
        return Decision(
            tool_id,
            False,
            "its write is approved on the flow version it proposes or starts, not on the call",
        )

    if approvals_off() and not held_even_with_approvals_off(tool_id):
        return Decision(
            tool_id,
            False,
            f"approvals are off on this MetaForge ({APPROVALS_ENV}=off)",
        )

    if requires_human_authority(tool_id):
        # Never exempt. The result of this call is a human's name; running it
        # with nobody watching would record an authority that does not exist.
        return Decision(
            tool_id,
            True,
            "records a human decision; the approver's identity comes from the "
            f"approval, not from the request ({caller.value} caller)",
        )

    if exempt_local_writes and caller in _EXEMPTIBLE:
        return Decision(
            tool_id,
            False,
            "local stdio session, and this deployment exempts local writes",
        )

    destructive = annotations["destructiveHint"]
    kind = "may overwrite or remove data" if destructive else "writes"
    return Decision(tool_id, True, f"{kind}; held for approval ({caller.value} caller)")


# ── The seam the gateway fills ────────────────────────────────────────────
#
# Parking a call until a human clicks approve needs a store, a REST surface
# and the dashboard — all gateway-layer things. `mcp_core` does not import
# upward, so the MCP server takes an injected gate, the same shape the twin
# adapter uses for its recorders.


class ApprovalOutcome(StrEnum):
    APPROVED = "approved"
    REJECTED = "rejected"
    #: Nobody answered inside the window. Distinct from REJECTED on purpose:
    #: "no one was looking" and "a person said no" call for different words
    #: to the agent, and conflating them teaches it to retry a refusal.
    TIMED_OUT = "timed_out"
    #: The hold was closed before anyone answered, by something other than
    #: its own window: the ledger entry was cancelled (FORGE-465). Not a
    #: refusal either; the agent should say the hold ended, not that a
    #: person said no.
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class Approver:
    """The human an approval is attributable to (FORGE-393).

    Constructed only by the code that *observed* the decision — the gateway
    route that took the click, or an elicitation response. Never from a tool
    argument, because the model fills those.
    """

    #: ``<kind>:<name>`` actor string, e.g. ``user:<uuid>`` for a verified
    #: principal or ``local:dashboard`` for a click on an unauthenticated
    #: local gateway.
    actor_id: str

    #: True only when a signature was checked. A local gateway runs with
    #: ``METAFORGE_AUTH_MODE=off`` and has no identities to verify, so a real
    #: human click there is ``verified=False``. That is an honest record of
    #: what is known — unlike a model-supplied name, which records something
    #: that was never known at all.
    verified: bool = False

    #: Human-readable, for the audit line. Display only.
    display_name: str | None = None

    def __post_init__(self) -> None:
        if not self.actor_id or not self.actor_id.strip():
            raise ValueError("Approver.actor_id must be a non-empty identity")

    @property
    def label(self) -> str:
        """What gets written down as the deciding authority."""
        return self.display_name or self.actor_id


@dataclass(frozen=True)
class ApprovalResolution:
    """How an approval ended, and who ended it."""

    outcome: ApprovalOutcome

    #: Who decided. ``None`` means the gate answered without saying — which is
    #: fine for an ordinary write and disqualifying for a human-authority tool.
    approver: Approver | None = None

    #: The ledger entry this approval lives in, e.g. ``run_b42aa3ea023f46c0``
    #: (FORGE-417). Carried back to the caller so a claim about the approval
    #: can be checked against the gateway rather than taken on trust: an
    #: agent that says "this was held and approved" should be citing an id
    #: somebody can look up. ``None`` for a gate with no durable record,
    #: such as an inline elicitation answered in the client.
    approval_id: str | None = None

    #: Why, in words a reviewer can read, when the answer is not an approval
    #: (FORGE-780): a project policy that held a call over its spend cap says
    #: so here, and the hold carries the sentence.
    note: str | None = None


def resolve_approval(raw: ApprovalOutcome | ApprovalResolution) -> ApprovalResolution:
    """Normalise what a gate returned.

    Gates predating FORGE-393 return a bare :class:`ApprovalOutcome`. Those
    still work for ordinary writes; they simply carry no approver, and a
    human-authority tool then refuses rather than inventing one. Accepting the
    older shape is not a silent fallback: the missing identity is visible at
    the point it matters, and it fails there.
    """
    if isinstance(raw, ApprovalResolution):
        return raw
    return ApprovalResolution(outcome=raw)


class HumanAuthorityRequiredError(RuntimeError):
    """A tool that records a human's decision had no identified human.

    Raised instead of running the call. The stored gate would otherwise name
    whoever the model decided to name, which is the bug this class exists to
    make impossible (FORGE-393).
    """

    def __init__(self, tool_id: str, detail: str) -> None:
        self.tool_id = tool_id
        super().__init__(
            f"{tool_id} records a human decision and none was established: {detail}. "
            "The approver's identity comes from whoever answers the approval, never "
            "from a tool argument."
        )


class ReleaseNotDelegatedError(HumanAuthorityRequiredError):
    """A delegated-only release step was called without a delegation (FORGE-834).

    ``twin.approve_release`` exists for an agent the owner delegates release
    to. Anyone else is refused at once, rather than held for a person whose
    approval of the hold still would not let the tool run.
    """

    def __init__(self, tool_id: str, detail: str) -> None:
        self.tool_id = tool_id
        RuntimeError.__init__(
            self,
            f"{tool_id} is decided only by an agent the owner delegates release to "
            f"({ALLOW_AGENT_RELEASE_ENV}=true, with X-MetaForge-Agent and "
            f"X-MetaForge-On-Behalf-Of on the request): {detail}. A person approves "
            "the release with twin.approve_engineering_entity or in the dashboard.",
        )


class NotDelegatedError(HumanAuthorityRequiredError):
    """A delegated-only tool that is not a release step, called without a delegation.

    ``files.decide_upload`` exists for an agent the owner delegates human
    authority to. Anyone else is refused at once: a person decides the upload
    itself in the dashboard, ``forge approvals`` or ``approvals.decide``.
    """

    def __init__(self, tool_id: str, detail: str) -> None:
        self.tool_id = tool_id
        RuntimeError.__init__(
            self,
            f"{tool_id} runs only for an agent the owner delegates human authority to "
            f"({ALLOW_AGENT_HUMAN_AUTHORITY_ENV}=true, with X-MetaForge-Agent and "
            f"X-MetaForge-On-Behalf-Of on the request): {detail}. A person decides an "
            "upload in the dashboard, with forge approvals or with approvals.decide.",
        )


class ApproverArgumentRejectedError(ValueError):
    """The caller tried to supply the approver's identity itself.

    Ignoring it quietly would be defensible; refusing is better. A model that
    passes ``decided_by`` believes it is setting the authority, and a silent
    drop leaves it believing that.
    """

    def __init__(self, tool_id: str, field: str) -> None:
        self.tool_id = tool_id
        self.field = field
        super().__init__(
            f"{tool_id}: '{field}' cannot be supplied by the caller. The deciding "
            "human is taken from the approval record. Remove the argument and ask "
            "a person to approve the call."
        )


@dataclass(frozen=True)
class ApprovalAsk:
    """What a reviewer needs to see to answer."""

    tool_id: str
    arguments: dict[str, Any]
    caller: Caller
    reason: str
    session_id: str | None = None
    #: The project this call will actually land in, when it comes from the
    #: session scope rather than the arguments. FORGE-335 made that the
    #: normal case -- ``project.open`` sets it once and later calls carry no
    #: project at all -- so without this a reviewer approving
    #: ``twin.commit_geometry`` is told everything except which project it
    #: writes to.
    project: str | None = None
    #: How long the server wants this hold to wait (FORGE-465). The server
    #: picks it from whether the client is being sent progress, because
    #: without progress the client's own tool timeout is the real limit.
    #: ``None`` leaves the gate's own default. The gate records it on the
    #: hold, so the ledger's deadline matches what the caller was told.
    timeout_seconds: float | None = None
    #: Called once with the ledger id as soon as the hold exists, so the
    #: server can tell the client which approval it is waiting on rather
    #: than staying silent until the window closes (FORGE-465). Best-effort:
    #: a gate must not fail a hold because this raised.
    on_held: Callable[[str], Awaitable[None]] | None = None
    #: The MCP client that made the call, e.g. ``claude-code 2.1.287``
    #: (FORGE-473). Recorded on the ledger entry so a reviewer and an auditor
    #: can tell which harness asked. The model behind that client is not
    #: visible over MCP, so it is not recorded.
    client: str | None = None
    #: The durable approval this hold is (FORGE-780): one key per caller
    #: session, tool, canonical arguments and project, so the identical retry
    #: finds the decision and a changed argument does not. See
    #: :func:`mcp_core.approval_hold.approval_key`.
    approval_key: str | None = None
    #: The canonical hash of the arguments alone, for the audit trail.
    arguments_hash: str | None = None
    #: Who asked for the call, when the server established it: a signed-in
    #: person's ``sub:<subject>``. Recorded on the ledger entry so that person
    #: can see and decide their own request even before it has a project (a
    #: held ``project.create`` names none). ``None`` when nobody was verified.
    requested_by: str | None = None


def effective_hold_window(gate_timeout: float | None, ask: ApprovalAsk, default: float) -> float:
    """The window a gate waits for (FORGE-465).

    A gate built with an explicit timeout caps it (tests, and any deployment
    that pins one). Otherwise the server's choice on the ask wins, and the
    gate's default applies only when neither said.
    """
    asked = ask.timeout_seconds
    if gate_timeout is None:
        return asked if asked is not None else default
    return min(gate_timeout, asked) if asked is not None else gate_timeout


async def notify_held(ask: ApprovalAsk, approval_id: str) -> None:
    """Run ``ask.on_held`` without letting it break the hold."""
    if ask.on_held is None:
        return
    try:
        await ask.on_held(approval_id)
    except Exception as exc:  # noqa: BLE001 - a notice must not fail the hold
        logger.warning(
            "approval_hold_notice_failed",
            tool_id=ask.tool_id,
            approval_id=approval_id,
            error=str(exc) or type(exc).__name__,
        )


class ApprovalGate(Protocol):
    """Holds a call until a human decides. Injected by the gateway.

    May answer with a bare :class:`ApprovalOutcome` or, to name the deciding
    human, an :class:`ApprovalResolution`. Run the answer through
    :func:`resolve_approval` rather than branching on the type at each site.
    """

    def __call__(self, ask: ApprovalAsk) -> Awaitable[ApprovalOutcome | ApprovalResolution]: ...


class ApprovalNotConfiguredError(RuntimeError):
    """A write needed approval and there was no way to ask for one.

    The call is refused rather than run. A server told to hold writes but
    given nothing to hold them with is misconfigured, and running the write
    anyway would make the guardrail look present while doing nothing — which
    is worse than not having it, because nobody goes looking for a control
    they believe is on.
    """

    def __init__(self, tool_id: str, reason: str) -> None:
        self.tool_id = tool_id
        super().__init__(
            f"{tool_id} needs approval ({reason}) but no approval gate is configured. "
            "Refusing rather than running it. Configure an approval gate, or set "
            "exempt_local_writes if this is a local stdio deployment."
        )


class ApprovalRejectedError(RuntimeError):
    """A held call ended without approval.

    The message names the outcome, the approval id and where the call was
    waiting (FORGE-465). A bare "was not run" let the agent tell the user
    MetaForge never asked; this lets it say "held for approval <id>, nobody
    approved within N s" instead.
    """

    def __init__(
        self,
        tool_id: str,
        outcome: ApprovalOutcome,
        *,
        approval_id: str | None = None,
        route: str | None = None,
        where: str | None = None,
        held_seconds: float | None = None,
        window_seconds: float | None = None,
    ) -> None:
        self.tool_id = tool_id
        self.outcome = outcome
        self.approval_id = approval_id
        self.route = route
        self.where = where
        self.held_seconds = held_seconds
        self.window_seconds = window_seconds
        if outcome is ApprovalOutcome.TIMED_OUT:
            within = f" ({window_seconds:.0f}s)" if window_seconds else ""
            detail = f"no one answered before the approval window closed{within}"
        elif outcome is ApprovalOutcome.CANCELLED:
            detail = "the hold was cancelled before anyone answered"
        else:
            detail = "a reviewer rejected it"
        ident = f" approval {approval_id}" if approval_id else ""
        place = f" on {where}" if where else (f" via {route}" if route else "")
        held = f"held for{ident}{place}, and " if (ident or place) else ""
        super().__init__(f"{tool_id} was not run ({outcome.value}): {held}{detail}.")

    def as_data(self) -> dict[str, Any]:
        """The same facts, structured, for the JSON-RPC error's ``data``."""
        out: dict[str, Any] = {"outcome": self.outcome.value}
        if self.approval_id:
            out["approval_id"] = self.approval_id
        if self.route:
            out["route"] = self.route
        if self.where:
            out["where"] = self.where
        if self.held_seconds is not None:
            out["held_seconds"] = round(self.held_seconds, 3)
        if self.window_seconds is not None:
            out["window_seconds"] = self.window_seconds
        return out


class ApprovalHandedOffError(RuntimeError):
    """A held call was handed to a person instead of waited on (FORGE-741).

    For a client that can neither show an approval prompt nor be sent
    progress. Holding the call open there was a silent wait: the person saw a
    tool call that would not finish, never an approval, and the hold expired
    unanswered. Now the hold stays open in the ledger and the call returns at
    once with the approval id and where to decide it. The same call, made
    again after the person approves, runs once.
    """

    def __init__(
        self,
        tool_id: str,
        approval_id: str,
        *,
        where: str,
        url: str | None = None,
        expires_in_seconds: float | None = None,
        repeated: bool = False,
        route: str = "dashboard",
        expires_at: str | None = None,
        note: str | None = None,
    ) -> None:
        self.tool_id = tool_id
        self.approval_id = approval_id
        self.where = where
        self.url = url
        self.expires_in_seconds = expires_in_seconds
        self.repeated = repeated
        self.route = route
        self.expires_at = expires_at
        self.note = note
        minutes = (
            f" It stays open for about {max(1, round(expires_in_seconds / 60))} minutes."
            if expires_in_seconds
            else ""
        )
        status = "is still waiting" if repeated else "is waiting"
        why = f" {note}" if note else ""
        super().__init__(
            f"{tool_id} has not run: it {status} for a person to approve it "
            f"(approval {approval_id}).{why} Tell the person now that it needs their approval "
            f"on {where}.{minutes} After they say they approved it, call {tool_id} again "
            "with exactly the same arguments; it then runs once. Do not approve it "
            "yourself, and do not call it again in a loop."
        )

    def as_data(self) -> dict[str, Any]:
        """The same facts, structured, for the JSON-RPC error's ``data``."""
        out: dict[str, Any] = {
            # FORGE-780: the call returned at once and the approval outlives
            # it. ``held`` and ``next_step`` are the structured form of the
            # sentence above.
            "held": True,
            "outcome": "awaiting_person",
            "approval_id": self.approval_id,
            "route": self.route,
            "where": self.where,
            "next": "call_again_with_same_arguments_after_approval",
            "next_step": "retry this exact call once it is approved",
            "repeated": self.repeated,
        }
        if self.url:
            out["approval_url"] = self.url
        if self.expires_in_seconds is not None:
            out["expires_in_seconds"] = round(self.expires_in_seconds)
        if self.expires_at:
            out["expires_at"] = self.expires_at
        if self.note:
            out["note"] = self.note
        return out


class ApprovalLedgerUnavailableError(RuntimeError):
    """A held call could not be written to the approval ledger (FORGE-473).

    Raised, not turned into an outcome, so the write is refused with the real
    reason. An inline answer with no ledger entry is the bug this exists to
    prevent: the call would run with no approval id, no recorded approver and
    nothing for an auditor to find.
    """

    def __init__(self, tool_id: str, detail: str) -> None:
        self.tool_id = tool_id
        super().__init__(
            f"{tool_id} was not run: the approval could not be recorded in the "
            f"MetaForge approval ledger ({detail}). Writes are refused while the "
            "ledger is unreachable. Check the gateway and ask for the call again."
        )


class ApprovalLedger(Protocol):
    """Where an inline (elicitation) hold is written down (FORGE-473).

    One ledger, two ways to answer: a call answered in the client's own
    prompt gets the same entry, id and approver record as one answered on the
    dashboard.
    """

    async def open_hold(self, ask: ApprovalAsk, *, route: str) -> str:
        """Create the entry before the question is asked. Returns its id.

        Raises :class:`ApprovalLedgerUnavailableError` when it cannot.
        """
        ...

    async def close_hold(
        self,
        approval_id: str,
        outcome: ApprovalOutcome,
        *,
        route: str,
        approver: Approver | None,
        reason: str | None = None,
    ) -> ApprovalOutcome:
        """Resolve the entry with how the question ended.

        Returns the outcome the ledger holds, which differs from ``outcome``
        only when the entry was already decided elsewhere (a dashboard click
        that landed first), so the caller acts on what is on record.
        """
        ...


ApprovalGateFn = Callable[[ApprovalAsk], Awaitable[ApprovalOutcome | ApprovalResolution]]


@dataclass(frozen=True)
class HeldApproval:
    """A durable approval found by its key (FORGE-780).

    ``resolution`` is ``None`` while the hold is pending. A decided hold is
    used once: an identical retry runs on an approval, or reports a refusal,
    and after that it is never honoured again.
    """

    approval_id: str
    resolution: ApprovalResolution | None
    tool_id: str = ""
    expires_at: float | None = None


class DurableApprovalLedger(ApprovalLedger, Protocol):
    """A ledger whose holds outlive the call that opened them (FORGE-780).

    The server holds a call, returns at once, and runs the identical retry
    once the hold is approved. Both ledgers the server is built with in
    production implement this; a ledger without it keeps the older blocking
    wait.
    """

    async def find_hold(self, approval_key: str) -> HeldApproval | None:
        """The newest live hold for ``approval_key``: pending, or decided and unused."""
        ...

    async def consume_hold(
        self, approval_id: str, *, retry: bool = False
    ) -> ApprovalResolution | None:
        """Use a decided hold once. ``None`` when it was used, expired or is pending.

        ``retry`` says the call using it came back after the original call
        returned, so the approval is being honoured late.
        """
        ...

    async def read_hold(self, approval_id: str) -> ApprovalResolution | None:
        """The decision on a hold, or ``None`` while it awaits one."""
        ...
