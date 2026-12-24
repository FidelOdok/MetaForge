# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What Is MetaForge

MetaForge is a **local-first control plane** that turns human intent into reviewable, manufacturable hardware deliverables. It orchestrates specialist AI agents that interface with real engineering tools (KiCad, FreeCAD, CalculiX, SPICE) to produce schematics, BOMs, PCB layouts, firmware scaffolds, manufacturing files, and test plans.

**Prime Rule**: If it can't be versioned, reviewed, and built — MetaForge doesn't output it.

## Documentation

### Live architecture — this repo's `docs/`

The **`docs/`** directory in *this* repo documents the architecture **as implemented**. This is the source of truth for how the system actually works today. It is published as a Docusaurus site on GitHub Pages at **https://fidelodok.github.io/MetaForge/** (auto-deployed by `.github/workflows/docs.yml` on every push to `main` that touches `docs/` or `docs-site/`). The markdown stays in `docs/`; `docs-site/` is only the renderer. Key references:

- **Overview**: `docs/architecture.md` — system architecture as built
- **Harness**: `docs/architecture/robust-harness-design.md` — the agent harness (ReAct loop, providers, tools, gates)
- **Context engineering**: `docs/architecture/context-engineering.md`
- **MCP protocol**: `docs/mcp_spec.md` — wire protocol + tool communication
- **Capability matrix**: `docs/capability-matrix.md` — tool catalog + Phase-1 limits
- **Skill / Twin specs**: `docs/skill_spec.md`, `docs/twin_schema.md`
- **Session capture**: `docs/session-capture.md`

When documenting or reasoning about **current behavior**, use `docs/` — and keep it accurate, since the docs CI fails on a broken link or cross-reference.

**Update documentation before merge.** Any change that alters user-facing behavior, gateway routes, schemas, CLI commands, or architecture must land its `docs/` update **in the same PR** — never as a follow-up. Specifically:

- **Gateway API**: the reference at `docs/reference/gateway-api.md` and the explorer at `/reference/openapi/` both render `docs/reference/openapi.json`, which is generated from the live app. When you change a route or response schema, run `python scripts/gen_openapi.py` and commit the regenerated spec so the published reference can't drift.
- **CLI / behavior / architecture**: update the relevant `docs/` page (e.g. `cli-reference.md`, `architecture.md`, `capability-matrix.md`) alongside the code.
- Verify locally with `cd docs-site && npm run build && npm test` before opening the PR — this is exactly what CI runs. The build throws on a broken link or a broken markdown cross-reference (the `mkdocs build --strict` equivalent), and the test asserts that every URL the site published before the Docusaurus switch still resolves.

### Planning new work

The `FidelOdok/MetaForge-Planner` repo is **outdated** and is not a source of truth: do not consult it or follow its specifications. Plan new features and architectural changes from this repo's `docs/` (including `docs/roadmap.md`) and the codebase itself, track the work in Jira, and land the implemented design in `docs/` in the same PR.

## Project & Task Management (Jira)

All project tracking lives in **Jira** (migrated from Linear — `MET-*` references in older commit messages/comments predate the move and are historical only, not resolvable in Jira):

- **Site**: `https://metaforge-team.atlassian.net`
- **Project**: `FORGE` ("Team Metaforge") — the only project on this site; use it for all MetaForge work
- **Issue keys**: `FORGE-<n>` (e.g. `FORGE-36`)

### Access

- **CLI** (preferred): [`jira-cli`](https://github.com/ankitpokhrel/jira-cli), already configured at `~/.config/.jira/.config.yml` (site/project/login). It needs an API token the config doesn't store — export `JIRA_API_TOKEN` before use (the repo's `.env` carries it under `JIRA_API`: `export JIRA_API_TOKEN=$(grep '^JIRA_API=' .env | cut -d= -f2-)`). Verify with `jira me`.
- **Cloud MCP** (Atlassian tools): only use this if it resolves to the `metaforge-team.atlassian.net` site specifically — `getAccessibleAtlassianResources` may instead surface an unrelated org's Jira, which has no `FORGE`/MetaForge project at all. Confirm the `cloudId` before creating or citing an issue through it.

### Workflow

1. **Before starting work**: Check Jira for the relevant issue/epic — `jira issue list -pFORGE` / `jira epic list -pFORGE` / `jira issue view FORGE-<n>`
2. **When starting an issue**: `jira issue move FORGE-<n> "In Progress"`
3. **When done**: move to Done and add a comment with what was implemented (`jira issue comment add FORGE-<n> "..."`)
4. **New work discovered**: `jira issue create -pFORGE -tTask -s"..." -b"..."` (add `-PFORGE-<epic>` to attach under an epic) before implementing

### Epic Structure

No fixed epic enumeration — epics are created as real initiatives start (unlike Linear's old fixed `MET-5..MET-10` list, which no longer applies). Check `jira epic list -pFORGE` for the current set before assuming one exists; create a new epic rather than overloading an unrelated one.

## Technology Stack

| Component | Technology |
|-----------|-----------|
| Primary Language | Python 3.11+ (Gateway, Agents, Twin, Skills, MCP, CLI) |
| Dashboard | TypeScript / React (`dashboard/`) |
| CLI Libraries | argparse + httpx (`cli/forge_cli/`) |
| Gateway | FastAPI + Uvicorn |
| Agent Framework | PydanticAI + Temporal (ADR-001) |
| LLM Providers | `openai` + `anthropic` SDKs via unified abstraction |
| Validation | Pydantic v2 |
| Workflow Engine | Temporal (Python SDK) |
| Graph Database | Neo4j |
| Event Bus | Apache Kafka |
| Observability | OpenTelemetry + structlog + Prometheus + Grafana |

## Open Core — What Does Not Live Here

MetaForge is open core. This repository is the whole system **minus the
hosted service**. The commercial half lives in the private
**`FidelOdok/MetaForge-Cloud`** repo: Supabase-backed gateway authentication,
the accounts control plane (`accounts`, `account_members`, `cloud_projects`,
`gateway_connections` + RLS), the dashboard's sign-in surface, and the
marketing site.

Two seams connect them, both defined here and both usable by any provider:

- **Gateway** — `api_gateway/auth/provider.py`. An implementation registers on
  the `metaforge.auth` entry-point group; `METAFORGE_AUTH_MODE` names it.
- **Dashboard** — the `metaforge:auth` Vite alias, resolving to
  `dashboard/src/auth/none.ts` unless `METAFORGE_AUTH_MODULE` overrides it.

**Rules when touching authentication:**

1. Never add a provider-specific name (`supabase`, a vendor SDK, a
   `VITE_SUPABASE_*` variable) to this repository. If something can only work
   by making open core know about one provider, widen the seam instead.
2. `api_gateway/auth/` carries no crypto stack. A JWT library is a provider's
   dependency, and `tests/unit/test_gateway_auth.py` asserts that it stays one.
3. Changing `AuthProvider`, `AuthClient`, `Principal` or the `InvalidToken` /
   `AuthUnavailable` split is a cross-repo change — land the Cloud side too.
4. The load-bearing property is that a gateway asked for authentication it
   cannot deliver **refuses to start**. A provider missing from an image is a
   real deployment mistake, not just a typo; it must never degrade to `off`.

## Dual-Mode Operation

MetaForge supports two operational modes:

- **Assistant Mode** (default): Human edits design files directly; MetaForge validates post-edit and flags issues. Read-only by default — explicit approval required for writes.
- **Autonomous Mode**: AI agents drive the design loop (propose → validate → refine). Human reviews and approves at gate checkpoints.

## Artifacts & Scratch Deliverables

**Never publish artifacts to `https://claude.ai/code/artifact/`.** When you build an artifact-style deliverable (architecture briefings, visual reports, standalone HTML/Markdown pages), do **not** use the hosted Artifact/publish tool. Instead write the file into the repo's gitignored **`.artifacts/`** directory as a temporary local file and share that local path. These are scratch outputs: they are ignored by `.gitignore` and **must never be committed** or land in git history.

### How every artifact page is built

When the user asks for a page (a claude.ai artifact or a local HTML report), follow
`.artifacts/CLAUDE.md`, which holds the full rules, and build from the shared files in
`.artifacts/house/` (`house.css`, `diagram.js`). The core of it:

- **Interactive diagrams first.** Ideas are held in diagrams; selecting a node shows its
  explainer beside the diagram. Prose comes after, as the explainer, and never repeats the figure.
- **Full width.** Content uses the whole window inside fixed gutters; only paragraphs keep a
  reading measure. Tables show every column at desktop width and stack on phones.
- **One navigation pattern.** A plain header (title, a lede that states the conclusion, a
  source line), then one sticky row of section links. No sidebars, no coloured bands.
- **One look.** Light only; Inter Tight and Inter; type 44/28/18/16.5/14/13; spacing
  4–64px; one accent blue, with green, amber and red only for status.
- **Diagrams through the kit,** drawn at the container's real width, on an 8px grid, with
  labelled right-angle arrows and loop-backs that name their exit condition.
- **Check the running page in a browser** before calling it done.

## Build & Development Commands

```bash
# Platform core + CLI (Python)
pip install -e ".[dev]"          # Install in dev mode
pytest                           # Run tests
ruff check . && ruff format --check .   # Lint (CI runs both)
mypy .                           # Type check — repo-wide; see the mypy note
                                 # under Testing Requirements for which
                                 # packages CI actually enforces

# CLI invocation
python -m cli.forge_cli --help   # See available subcommands

# Dashboard (TypeScript / React)
cd dashboard && npm install
npm run dev                      # Vite dev server
npm run build                    # Production build
```

The CLI lives at `cli/forge_cli/` (argparse-based, see `main.py`).
`[project.scripts]` exposes it as `forge`, so an installed package has the
binary on PATH; `python -m cli.forge_cli` does the same from a checkout.
Keep `cli` in `[tool.hatch.build.targets.wheel] packages` — without it the
wheel ships a `forge` script whose first import fails (FORGE-648). See
[`docs/cli-reference.md`](docs/cli-reference.md) for the full command
catalog.

## Git Workflow

**Never commit directly to `main`.** All changes follow this workflow:

1. **Branch** — Create a feature branch from `main` (e.g., `feat/met-15-twin-api`)
2. **Implement** — Commit changes to the feature branch
3. **Test branch** — Run `pytest`, `ruff check .`, `mypy .` on the branch
4. **Update docs** — Land any required `docs/` updates **in the same PR** (see [Update documentation before merge](#documentation-two-sources-of-truth)); verify with `cd docs-site && npm run build && npm test`
5. **Pull request** — Open a PR to `main` with a summary of changes
6. **Merge** — Merge the PR into `main` (squash or merge commit)
7. **Test main** — Verify `main` passes all checks after merge

## Commit Convention

Use **Conventional Commits** format:

```
type(scope): description
```

**Types**: `feat`, `fix`, `docs`, `chore`, `refactor`, `test`, `ci`, `style`, `perf`, `build`

**Scope** (optional): module name — `twin-core`, `skill-system`, `mcp`, `cli`, `gateway`, `orchestrator`

**Examples**:
```
feat(twin-core): implement Twin API facade
fix(skill-system): handle missing definition.json gracefully
docs: update twin_schema.md to v0.2
test(constraint-engine): add cross-domain validation tests
chore: add .gitignore
```

## Platform Source Repository Structure (Modular Monorepo)

Each top-level directory maps to an architectural layer:

```
MetaForge/
├── cli/                        # CLI commands (Python, argparse-based)
│   └── forge_cli/
│       ├── main.py             # Argparse entry — `python -m cli.forge_cli`
│       ├── client.py           # Gateway HTTP client wrapper
│       ├── ingest.py           # `ingest` command handler
│       ├── sources.py          # `sources` subparser handlers
│       └── formatters.py       # Table / JSON output helpers
│
├── api_gateway/                # Gateway Service — HTTP/WebSocket "front door"
│   ├── routes/
│   ├── middleware/
│   └── auth/
│
├── orchestrator/               # Coordination engine — the "brain"
│   ├── event_bus/              # Pub/sub for design change events
│   ├── dependency_engine.py    # Inter-agent dependency resolution
│   ├── workflow_dag.py         # DAG definition and execution
│   ├── iteration_controller.py # Propose-validate-refine loop
│   └── scheduler.py            # Agent execution queuing
│
├── twin_core/                  # Digital Twin — single source of design truth
│   ├── models/                 # WorkProduct, Constraint, Relationship, Version
│   ├── graph_engine.py         # Core graph CRUD + traversal
│   ├── versioning/             # Branch, merge, diff operations
│   ├── constraint_engine/      # Cross-domain constraint validation
│   ├── validation_engine/      # Schema validation for work product types
│   └── api.py                  # Public Twin API
│
├── skill_registry/             # Skill management layer
│   ├── registry.py             # Skill catalog with auto-discovery
│   ├── loader.py               # Dynamic loading from definition files
│   ├── schema_validator.py     # Input/output schema validation (Pydantic)
│   ├── skill_base.py           # Abstract base class for all skills
│   └── mcp_bridge.py           # Skill tool calls → MCP protocol
│
├── domain_agents/              # One agent per engineering discipline
│   ├── mechanical/
│   │   ├── agent.py            # Agent orchestration logic
│   │   ├── adapters/           # Domain-specific adapters
│   │   └── skills/             # Skills follow strict directory convention
│   │       └── validate_stress/
│   │           ├── definition.json   # Skill metadata
│   │           ├── SKILL.md          # Human-readable docs
│   │           ├── schema.py         # Input/output schemas
│   │           ├── handler.py        # Execution logic
│   │           └── tests.py          # Skill-specific tests
│   ├── electronics/
│   ├── firmware/
│   └── simulation/
│
├── mcp_core/                   # MCP protocol client layer
│   ├── client.py               # MCP client for tool communication
│   ├── protocol.py             # Wire protocol implementation
│   └── schemas.py              # MCP message schemas
│
├── tool_registry/              # MCP-based tool access (containerized)
│   ├── registry.py             # Tool catalog with capabilities
│   ├── execution_engine.py     # Invocation, timeout, retry
│   ├── mcp_server/             # MCP server template for adapters
│   └── tools/                  # Individual tool adapters
│       ├── calculix/           # FEA analysis
│       ├── freecad/            # CAD operations
│       ├── kicad/              # PCB/schematic validation
│       └── spice/              # Circuit simulation
│
├── ide_assistants/             # Human-in-the-loop IDE integrations
│   ├── vscode_extension/       # VS Code (firmware development)
│   ├── pcb_extension/          # KiCad plugin
│   └── cad_extension/          # FreeCAD plugin
│
├── tests/                      # Cross-cutting tests
│   ├── unit/
│   ├── integration/
│   └── e2e/
│
├── examples/                   # Reference projects
│   └── drone-fc/               # Drone flight controller (first demo)
│
└── docs/                       # Project-level documentation
```

**Note**: The platform core, agents, and CLI are all Python (`.py`). Only the dashboard (`dashboard/`) uses TypeScript (`.ts`/`.tsx`).

## User Project Structure (What MetaForge Manages)

When a user runs `forge setup`, MetaForge creates this structure for their hardware project:

```
project/
├── PRD.md                      # Human intent (product requirements)
├── constraints.json            # Design rules and constraints
├── decisions.md                # Design decisions log
├── eda/kicad/                  # Schematic + PCB files
├── bom/                        # BOM, alternates, costing
├── firmware/src/               # Firmware source + pinmap.json
├── manufacturing/              # Gerbers, pick & place
├── tests/bringup.md            # Bring-up checklists
└── .forge/
    ├── sessions/               # Agent session records
    └── traces/                 # Execution traces
```

## Architecture Overview

```
Human Intent (PRD, constraints)
         |
    CLI / IDE Assistant
         |
    Gateway Service (HTTP/WebSocket — the "front door")
         |
    Orchestrator (coordination engine — the "brain")
         |
    Domain Agents (specialist per discipline)
         |
    Skill System (atomic, schema-validated units of expertise)
         |
    MCP Protocol Layer (tool access — never direct invocation)
         |
    Tool Adapters (KiCad, FreeCAD, CalculiX, SPICE — containerized)
         |
    Digital Twin (Digital Thread — single source of design truth)
```

Key architectural rules:
- **Agents never call tools directly** — all tool access goes through MCP protocol
- **Digital Twin owns all state** — agents read from and propose changes to the Twin
- **Human-in-the-loop** — read-only by default, explicit approval required for writes
- **Skills are the atomic unit** — deterministic, schema-validated, independently testable
- **Git-native** — everything versioned, diffed, reviewable

## Phase Scope (Do Not Conflate)

- **Phase 1 (v0.1-0.3)**: 6-7 specialist agents, 6-7 core disciplines. Electronics-heavy products (IoT, drones, embedded). KiCad read-only (ERC/DRC/BOM/Gerber export). Timeline: 6 months total (3-4 months core dev + 1-2 months testing/docs).
- **Phase 2 (v0.4-0.6)**: 19 total agents, 19 disciplines. KiCad write capabilities. Industrial Design + Prototyping added.
- **Phase 3 (v0.7-1.0)**: 25 total agents, all 25 disciplines.

## Terminology

- **Gateway Service**: HTTP/WebSocket API server (the "front door")
- **Orchestrator**: Coordination engine within Gateway (the "brain")
- **Skill**: Atomic unit of domain expertise (deterministic, schema-validated)
- **Digital Twin**: WorkProduct graph that owns all design state
- **MCP**: Model Context Protocol — the wire protocol for tool access
- **Domain Agent**: Specialist agent for one engineering discipline (1:1 ratio)

## Testing Requirements

**Every module must have tests.** MetaForge uses a 12-level testing taxonomy — see [`docs/testing-strategy.md`](docs/testing-strategy.md) for the full taxonomy, per-level tooling, and coverage status.

For Phase 1, the minimum bar per module is:

- **Static Analysis (Level 1)**: `ruff check` and `ruff format --check` pass with zero errors, and `mypy` passes for the packages CI checks

    **Be precise about the mypy bar** (MET-733), because this line used to
    claim `mypy --strict` passed with zero errors everywhere and it was 938
    errors from true. What is actually enforced, in `.github/workflows/ci.yml`:

    ```
    mypy --follow-imports=silent \
      digital_twin/ mcp_core/ metaforge/ observability/ \
      orchestrator/ shared/ skill_registry/ tool_registry/
    ```

    Those eight are at zero and must stay there. Not yet clean, and therefore
    not yet enforced: `domain_agents/` (414), `twin_core/` (38),
    `api_gateway/` (27), and `tests/` (433). If you clean one, add it to that
    list in the same PR — the point of the list is that it only grows.

    `mypy .` (repo-wide, non-strict) reports the current total. Nothing is run
    under `--strict` anywhere today.
- **Unit Tests (Level 2)**: all public functions exercised in isolation via `pytest tests/unit/`
- **Component Tests (Level 3)**: key module entry points tested with in-memory doubles (`InMemoryTwinAPI`, `InMemoryMcpBridge`)
- **Integration Tests (Level 5)**: cross-module wiring verified via `pytest tests/integration/`
- **E2E / System Tests (Level 8)**: at least one full vertical test per agent in `pytest tests/e2e/`

Levels 4, 9, 10, 11, and 12 (Contract, Performance, Security, Acceptance, Chaos) are Phase 2+ scope.

## Observability Requirements

**Every module must include observability.** MetaForge uses a 7-level observability taxonomy. When creating or modifying any Python module, instrument the following levels:

1. **Logs (Level 1)** — structured logging via `structlog`: `logger = structlog.get_logger(__name__)` — log key operations with keyword arguments. Implementation: `observability/logging.py` (`configure_logging`, `add_trace_context`).

2. **Metrics (Level 2)** — via `observability.metrics`: register counters, histograms, and gauges in `MetricsRegistry` for throughput, latency, and error rates. Implementation: `observability/metrics.py` (`MetricDefinition`, `MetricsRegistry`).

3. **Traces (Level 3)** — distributed tracing via OpenTelemetry: `tracer = get_tracer("module.name")` from `observability.tracing` — wrap key operations with `tracer.start_as_current_span()`, set relevant attributes. Call `span.record_exception(exc)` in except blocks. Implementation: `observability/tracing.py` (`get_tracer`, `NoOpTracer` fallback).

4. **Profiling (Level 4)** — CPU/memory profiling via Pyroscope. Captured at the process level automatically — module authors do not need to add instrumentation. To inspect: use `mcp__grafana__query_pyroscope` or the Grafana Pyroscope datasource.

5. **Alerting (Level 5)** — when writing new metrics, add corresponding alert rules to `observability/alerting/rules.yaml` for anomalous values (error rate spikes, latency SLO breaches). Do not create ad-hoc Grafana alerts — all alert rules must be version-controlled in `alerting/`.

6. **Synthetic Monitoring (Level 6)** — proactive fake requests to verify the system is alive. Implemented via the `dashboard-tester` agent (`.claude/agents/dashboard-tester.agent.md`) and the `/test-dashboard` command. Not yet integrated as a polling service in CI.

7. **RUM / Real User Monitoring (Level 7)** — experience as seen by actual users. In progress (MET-288). Front-end concern only — no per-module Python instrumentation required.

Follow existing patterns in `observability/tracing.py` (get_tracer, NoOpTracer fallback) and `observability/metrics.py` (MetricDefinition, MetricsRegistry). The system degrades gracefully without the OTel SDK installed.

## Observability Stack (Grafana)

The dev environment includes a full observability stack accessible via Grafana MCP:

| Datasource | UID | Purpose |
|-----------|-----|---------|
| Prometheus | `PBFA97CFB590B2093` | Metrics (HTTP latency, error rates, agent task counters) |
| Loki | `loki` | Structured logs (all gateway/agent logs via OTel) |
| Tempo | `P214B5B846CF3925F` | Distributed traces (spans across gateway → orchestrator → agent → skill) |

### Log Labels

Loki's **indexed labels** — the only things usable in a `{...}` stream selector — are exactly three: `service_name` (currently `metaforge-gateway`), `deployment_environment` (`docker`), and `service_instance_id`. Verified against `/loki/api/v1/labels`.

Everything else (`severity_text`, `detected_level`, `trace_id`, `span_id`, `scope_name`, `code_file_path`, `code_function_name`, `code_line_number`) arrives as structured metadata, **not** as a label. So a query like `{severity_text=~"ERROR|WARN"}` matches no stream and returns zero results with no error — which reads exactly like "there are no errors". Filter on the line instead:

```logql
{service_name="metaforge-gateway"} | json | level="error"
{service_name="metaforge-gateway"} |= "some_event_name"
```

### Custom Agents & Commands

| Agent / Command | File | Purpose |
|----------------|------|---------|
| `dashboard-tester` | `.claude/agents/dashboard-tester.agent.md` | E2E dashboard testing via Playwright + Grafana observability validation |
| `bug-hunter` | `.claude/agents/bug-hunter.agent.md` | Scans Grafana for errors/anomalies, triages, deduplicates against Jira, files bugs |
| `/test-dashboard` | `.claude/commands/test-dashboard.md` | Launch dashboard-tester agent with scenario or natural language |
| `/bug-hunt` | `.claude/commands/bug-hunt.md` | Launch bug-hunter agent — scan last 1h (default), custom window, or focused search |

### Bug Hunt Workflow

`/bug-hunt` runs a 5-phase pipeline:

1. **Pre-flight** — verify Grafana datasources are reachable
2. **Scan** — Loki error logs, error patterns, Prometheus error rates, latency anomalies, firing alerts
3. **Triage** — classify severity, enrich with trace context + source code, generate Grafana deeplinks, deduplicate against Jira
4. **Report** — structured findings with code context and Grafana links
5. **File** — create Jira issues (only after user approval)

Scoped to **gateway** and **dashboard** services only. Never auto-files bugs without user confirmation.

## Agent Session Capture (MET-492)

When an external agent (this CLI, Cursor, …) drives MetaForge over MCP, its work is captured into the digital thread's `/sessions` so reasoning + actions are reviewable. Three layers:

- **Layer A — server-side auto-capture (MET-496)**: the MCP sidecar records every tool call as an `action` event into an agent session. Enforced, zero cooperation; enabled via `--capture-sessions` on the dev `mcp-http`. Works for any client.
- **Layer B — client capture core + hooks (MET-497)**: `tools/session_capture/` (`metaforge-capture`, stdlib+httpx, no MetaForge imports) pushes `thought`/`action`/`decision` events to `/v1/sessions`. The checked-in Claude Code adapter (`.claude/hooks/metaforge_session_push.py` + `.claude/settings.json`) captures the model's *reasoning* from the transcript on `Stop`, actions on `PostToolUse`, and completes on `SessionEnd`. Per-client adapters (Cursor/OpenCode/Codex) + a transcript-tailer fallback are MET-498. Kill-switch: `METAFORGE_SESSION_CAPTURE=off`.
- **Layer C — explicit tools (MET-494/495)**: call `session.start` / `session.log_event` (`type=decision` for design choices) / `session.complete`, and `twin.record_decision` to persist a typed ADR. `session.start` takes over the Layer-A binding so auto-actions attach to your session.

Store is Postgres (`agent_sessions` / `agent_session_events`), shared by the gateway and sidecar via `DATABASE_URL` (MET-493). Capture is always best-effort — it never fails or blocks a tool call.

## Critical Constraints

1. Never claim Phase 1 has KiCad schematic generation (that's Phase 2 write capability)
2. Phase 1 is 6-7 disciplines, not 12 — 1:1 agent-to-discipline ratio
3. Phase 1 timeline is "6 months total" not "3-4 months"
4. MetaForge uses PydanticAI + Temporal for agent orchestration (ADR-001)
5. All tool adapters run in Docker containers
6. The first end-to-end vertical is the Mechanical Agent (MET-8): CAD model -> FEA -> Digital Twin update
