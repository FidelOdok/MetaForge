# Design-flow scenario evals

The eval flywheel for the gated design-flow harness: run reference
hardware/robotics projects through the **real** harness, capture what actually
happened, and let the gaps prioritise development.

```
   scenarios ──► experimentation ──► data ──► insights ──► development
      ▲                                                          │
      └──────────────────────────────────────────────────────────┘
```

This directory is **step 1–2** (scenarios + experimentation → structured data)
plus the first slice of step 3: `judge.py` scores work-product *quality*
against each scenario's `definition_of_done` (see below).

## Scenarios (`scenarios/*.json`)

A graded ladder from trivial to full robotics. Each fixture is a goal + the flow
to run + a `definition_of_done` (per-phase rubric, for the future scorer) +
`expected_deliverables` (types the run should record in the twin).

| Fixture | Level | Flow | Exercises |
|---|---|---|---|
| `l0_bracket` | 0 | `design_v1` | Mechanical only (CAD + FEA) |
| `l1_breakout` | 1 | `hardware_v1` | Electronics + firmware + the full lifecycle |

Add a level by dropping another JSON file in `scenarios/`.

## Runner (`run_scenarios.py`)

Drives each scenario through `POST /v1/runs` unattended — **auto-approving every
gate** — and writes a structured eval record per run.

```bash
# All scenarios, against a live gateway
python3 evals/run_scenarios.py --gateway http://fidel-dev:8000

# One scenario, repeated (LLM variance)
python3 evals/run_scenarios.py --scenario l0_bracket --repeat 5

# Custom timeout + report path
python3 evals/run_scenarios.py --cap-seconds 900 --out evals/report.json
```

Requires a running gateway with a real LLM + tools (the design flow actually
authors CAD, runs FEA, records decisions). Stdlib only.

## What it captures (per run)

- `terminal_status` — completed / failed / rejected / timeout
- `gates_reached` — how far through the lifecycle it got
- `gates[]` — each gate's reason + the deliverable snapshot at that point
- `deliverables_final` — work products actually recorded in the twin, by type
- `deliverable_completeness` — fraction of `expected_deliverables` met
- `duration_s`

Plus a per-scenario `summary` (completed-rate, avg completeness, avg duration).

## Reading the results (→ insights → development)

- **Low `deliverable_completeness`** on a phase → that phase's deliverable isn't
  landing (missing creation tool, or the brain isn't recording it).
- **`timeout` / stuck gate** → a phase the brain can't complete (tool errors,
  or an impossible required deliverable).
- **Present-but-thin deliverables** → the gap step-3 rubric scoring will catch;
  presence alone (this harness) can't.

The top recurring gaps become the next development: deliverable creation tools
for the missing types, constraint-as-gate-criteria, skill depth, adapter
reliability.

## Design-loop outcome eval (FORGE-292, gap G-G6)

Every rubric above (`mechanical_rubric.py` etc.) grades free-text decision
content with substring/regex matches -- real, but exactly the "graders
keyword-based" gap FORGE-292 named. The closed design loop
(FORGE-287/288/289/291) has something those domains don't: a fully
structured, deterministic result (`status`/`winner.<parameter>_mm`), so
`design_loop_rubric.py` grades the OUTCOME directly instead -- it runs the
real orchestration, independently recomputes the expected winner via a
direct call to the pure bisection math
(`twin_core.prediction.optimizer.optimize_wall_thickness`), and compares the
two numerically. A parameter dropped or mis-threaded anywhere in the
orchestration layer shows up as a real mismatch, not just "did something get
persisted."

`design_loop_scenarios.py` exercises this end to end against a real CAD work
product:

```bash
# Against a real Neo4j-backed twin (set NEO4J_URI etc.), e.g. the real arm's
# "Upper Arm Link" work product on fidel-dev
python3 evals/design_loop_scenarios.py --work-product-id <id> \
    --out evals/reports/manual/report_design_loop.json
```

Deliberately NOT a new `scenarios/*.json` entry driven through the full
agentic `POST /v1/runs` harness like the fixtures above: the design loop's
own bisection is deterministic math with nothing for an LLM to decide, so
routing it through an agentic run would add cost and flakiness without
adding signal. It talks to the twin directly
(`twin_core.api.InMemoryTwinAPI.create_from_env()`), the same pattern this
project's own live-validation scripts already use, and writes a report in
the exact same `summary` shape `run_scenarios.py` does, so `evals/trend.py
history` and the dashboard's `GET /v1/evals` (below) read either suite's
reports interchangeably.

## Eval dashboard: `GET /v1/evals`

The dashboard's Evals page (`/evals`) reads whatever `evals/reports/*/
report*.json` files exist on disk via a small gateway route
(`api_gateway/evals/routes.py`) -- no new persistence, since the reports
already carry everything needed. One real correction against the ticket's
own wording: this pipeline has no concept of a CI "release" to key history
by (`nightly.sh` runs on a timestamp, not a release tag), so the page shows
pass rate per scenario over recorded **nightly runs** instead of "releases."

`evals/reports/` is gitignored and host-local (`nightly.sh` writes it by
running ON the box, not inside the gateway container), so the deployed
gateway sees it via a read-only bind mount (`docker-compose.yml`) rather
than anything baked into the image.

## Chat context-engineering suite (MET-570)

A second, independent suite: multi-turn conversation evals for the
harness-backed chat surface (`/v1/chat`), scoring the context engineering the
runs suite never touches — needle recall across turns, project-brief
adherence, window/trim telemetry, and tool-call trajectory quality.

```bash
# All chat scenarios, against a live gateway (METAFORGE_CHAT_HARNESS=1)
python3 evals/run_chat_scenarios.py --gateway http://fidel-dev:8000

# One scenario / one variant, threshold-gated
python3 evals/run_chat_scenarios.py --scenario chat_mem_needle --variant native --strict
```

### Scenarios (`chat_scenarios/*.json`)

Pure data: ordered `turns` (with `repeat` blocks for long-conversation
filler), declarative per-turn `checks` (`reply_contains`, `tool_called`,
`tool_arg_equals`, `no_duplicate_tool_calls`, ...), a provider `variants`
matrix (native tool-calling vs the text ReAct path), and `expected_today` —
checks **known** to fail on the current harness. Those score `xfail`
(confirmed baseline) instead of failing the run, and flip to `xpass` when the
fix ships, so re-running the identical command after MET-566/MET-568 measures
the improvement directly.

| Fixture | Scope | Exercises |
|---|---|---|
| `chat_mem_needle` | assistant | Fact recall a few turns later, both paths (MET-565 amnesia class) |
| `chat_mem_long_window` | assistant | Recall past the 20-turn history slice (xfail until MET-568) |
| `chat_brief_project` | project | Brief adherence: project known, twin writes carry `project_id` |
| `chat_brief_long_session` | project | Brief survives a long session (re-prepended every turn) |
| `chat_tool_bigobs` | assistant | Huge tool observations: 8KB native cap vs uncapped ReAct trace |
| `chat_tool_dedupe` | assistant | Multi-tool turn without duplicate identical calls |
| `chat_design_launch` | project | End-to-end chat-triggered flow (MET-587): launch `hardware_v1`, runner approves gate 1 (`gateway_action`), agent reports post-approval state |
| `chat_req_discovery` | project | Requirements discovery (MET-584): in a bare project, elicit before designing (no premature commit), record requirements when given |

Turns may also be **`gateway_action`** steps the runner performs itself
between agent turns (no message posted) — currently `approve_run`, which
finds the run the agent launched, waits for it to pause at its gate, approves
it, and records `action_ok` for the `action_succeeded` check. This is how a
scenario covers the joined human-in-the-loop path without leaving approval to
the model.

### Rubrics

`chat_memory`, `chat_brief`, `chat_window`, `chat_tooluse` — each a pure
`evaluate_*` (unit-tested in CI, no gateway) plus a `score_*` the runner
dispatches. `agent.step` and `context.stats` are SSE-only, so the runner holds
a background subscription to each thread's `/stream` and slices events per
turn; replies come from refetching the thread (the agent turn completes inside
the message POST).

The wiring guard (`tests/unit/test_chat_eval_wiring.py`) fails CI when a
scenario's rubric isn't dispatched, a check id is unknown to `expected_today`,
or a check type isn't supported — the chat-suite sibling of
`test_eval_wiring.py`.

## Work-product quality judge (`judge.py`, MET-571)

The deterministic rubrics catch structural hollowness but can't grade
substance — a `design_decision` with a thin rationale passes them. `judge.py`
is an optional post-processing pass over **either suite's report**: for each
run that created a project, it fetches the work products that landed in the
twin and has a judge model (default `claude-opus-5`, override with
`METAFORGE_JUDGE_MODEL` or `--model`) score them against the scenario's
`definition_of_done`, attaching an advisory `judge` block per run plus a
report-level summary. Deterministic checks stay authoritative for pass/fail;
judge scores are quality signal for trend diffs.

```bash
# Judge a runs-suite report (SDK backend: uses ANTHROPIC_API_KEY / ant auth profile)
python3 evals/judge.py --report evals/report.json --gateway http://fidel-dev:8000

# Judge chat-suite work products (chat_brief_* scenarios carry a definition_of_done)
python3 evals/judge.py --report evals/chat_report.json --only chat_brief_project

# Judge via the Claude Code CLI as a headless subagent (`claude -p`) — runs on
# the CLI's own login/subscription, no API key needed
python3 evals/judge.py --report evals/chat_report.json --backend claude-cli
```

Verdicts are structured-output JSON (per-phase `score`/`verdict`/`missing` +
`overall_score`), the judge model, backend, and `prompt_version` are pinned in
the report for comparability, and the SDK backend opts into server-side
refusal fallbacks so a safety decline re-runs on Anthropic's recommended
fallback model instead of losing the verdict. Runs without a
`definition_of_done` or a `project_id` are skipped, never failed.

### Transcript quality (`--mode transcript`)

The rubrics check facts (a string recalled, a tool called) but not
conversational quality — a reply can pass every check while being incoherent,
ignoring an instruction, or claiming an action its tool trace never performed.
`--mode transcript` judges each chat run's full conversation (replies **plus**
the per-turn tool trace, with errored calls marked) on three 0–1 dimensions:

- `coherence` — replies consistent with the conversation so far
- `adherence` — each reply does what that turn's user message asked
- `grounding` — action/data claims match the tool trace (an "I recorded it"
  with no successful tool call scores low; hedging after failures scores high)

```bash
python3 evals/judge.py --report evals/chat_report.json --mode transcript --backend claude-cli
```

Attaches an advisory `judge_transcript` block per run (same verdict shape,
same `--votes` median aggregation) and a report-level `judge_transcript`
summary. Runs without `turns` are skipped.

## Online evals over production traces (`score_sessions.py`, MET-572)

Session capture records every MCP tool call into `/v1/sessions`, but the
corpus was write-only. `score_sessions.py` replays the `chat_tooluse`
trajectory rubric over those captured sessions — duplicate identical calls,
identical retries of failing calls, error-rate bounds — so production
behavior gets the same discipline checks as scripted scenarios:

```bash
python3 evals/score_sessions.py --gateway http://fidel-dev:8000
python3 evals/score_sessions.py --project <id> --since 2026-08-01 --strict
```

### Dataset promotion (`promote_sessions.py`)

Findings from production traces were ephemeral — a flagged trajectory
vanished when the session store was cleaned. `promote_sessions.py` freezes
interesting sessions (failing a trajectory check, containing errored actions,
or ≥15 actions long) as self-contained fixtures under `fixtures/sessions/`,
each carrying the rubric turn record plus the verdict at promotion time:

```bash
python3 evals/promote_sessions.py --dry-run   # select and report only
python3 evals/promote_sessions.py             # write fixtures (idempotent by session id)
```

The checked-in fixtures are a **rubric regression corpus**:
`tests/unit/test_session_fixtures` (in `test_session_promotion.py`) replays
every fixture through the current `chat_tooluse` evaluator in CI and fails
when an evaluator change silently flips a real production trajectory's
verdict.

### Per-model trend lines (`trend.py history --by-variant`)

Chat-suite rows are keyed `scenario::variant`, and variants map 1:1 to a
provider/model lane. `--by-variant` adds per-lane sub-rows to each history
line so regressions can be attributed to a lane (e.g. the ReAct path
regressing while native holds) instead of hiding in the suite aggregate.

Each session's `action` events become one scored trajectory; sessions without
actions are skipped. Output is per-session checks + an aggregate
(`avg_score`, `sessions_with_failing_checks`); `--strict` exits 1 when any
session fails a check. Dataset promotion (captured failures → eval fixtures)
and per-model trends remain on MET-572.

## Trends, regressions, and scheduled runs (`trend.py` + `nightly.sh`, MET-574)

Reports were write-only — nothing compared two runs. `trend.py` closes that:

```bash
# Diff two reports of the same suite; --strict exits 1 on any regression
python3 evals/trend.py diff --before evals/reports/A/report_chat.json \
                            --after  evals/reports/B/report_chat.json --strict

# One headline row per persisted report, oldest first
python3 evals/trend.py history --dir evals/reports
```

Regression rules are deterministic and small: for the chat suite, a
`failed_unexpected` increase or an xpass→xfail reversion; for the runs suite,
a `completed_rate` or `avg_completeness` drop; for judge scores, a fall of
more than 0.05 (advisory scores get an epsilon). xfail→xpass flips and
completeness gains print as improvements — the "fix landed" signal.

`nightly.sh` is the on-box scheduler half (GitHub-hosted runners can't reach
fidel-dev): it runs both suites into a timestamped `evals/reports/<ts>/`
directory (gitignored), judges work products best-effort (`JUDGE_BACKEND=claude-cli`
to use the Claude Code CLI login), then trend-diffs against the previous
nightly with `--strict`. Non-zero exit on suite failure or regression is the
alerting hook — wire it to cron on a box that can reach the gateway:

```
0 2 * * *  cd /home/claude/MetaForge && evals/nightly.sh >> ~/eval-nightly.log 2>&1
```

### Alert routing (Loki)

With `LOKI_PUSH_URL` set in the cron environment (e.g.
`http://<loki-host>:3100/loki/api/v1/push`), `nightly.sh` pushes one
structured outcome line per run under `service_name="metaforge-evals"` —
`level="error"` when a suite failed or `trend.py --strict` found a
regression, `level="info"` otherwise. The version-controlled
`observability/alerting/loki-rules.yaml` carries the matching
`NightlyEvalRegression` rule (fires on any error line in the trailing 25h).
The push is best-effort and env-gated: without `LOKI_PUSH_URL` (or with the
observability stack down) the nightly behaves exactly as before, and the
cron log stays the fallback signal.

## Sourcing suite (M0 + M1 built) — `evals/sourcing/`

A fourth suite, scoring **the part record** rather than a run: whether a
value has a real source kind, whether the reference it cites still says
what we claim, how far each rung of the fidelity ladder is off, and
whether the agent refuses when nothing reaches the part.

It is the second suite after `design_loop_rubric.py` to escape the
keyword-grading gap of FORGE-292, and for the same reason: the catalogue
already refuses a value with no source kind
(`twin_core/library/catalog.py:102`), so every metric is a count over
typed fields — no judge, no API key, no variance across repeats.

**Built and running: M0 (completeness profile) and M1 (source-kind mix).**
`run_sourcing_eval.py` reads a gateway or the committed fixture, writes
`reports/sourcing_latest.json`, and runs in `nightly.sh` with `--strict`.
M2–M5 are scoped, not built.

```bash
python3 evals/sourcing/run_sourcing_eval.py --gateway http://localhost:8000
python3 evals/sourcing/run_sourcing_eval.py --fixture   # deterministic, no network
pytest tests/unit/test_sourcing_eval.py
```

Two results worth carrying here. Over the gateway's 46 components, all 385
sourced values carry no assumptions at all, so the source-kind mix is a
regression guard rather than a discriminator — the information is in
whether those 295 datasheet references still say what the records claim,
which is M2. And **38 of 46 components carry no SPICE model**, which is
68% of every missing `check_part_data` item in one row; that is the kind of
hole the completeness profile exists to make visible rather than arguable.

Because a clean reading and a broken detector look identical, the fixture
corpus is hand-poisoned and every metric ships with the fault it must
catch: `--strict` passes on the live library and fails on the fixture.

See [`sourcing/README.md`](sourcing/README.md) for the six metrics, what
each costs, the build order, how it is tested, and the open questions.
