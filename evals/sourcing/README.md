# Sourcing evals

**Status: M0 and M1 are built and run. M2–M5 are scoped here, not built.**
`run_sourcing_eval.py` reads a live gateway or the committed fixture and
reports the completeness profile and the source-kind mix; `fixtures/` holds
the hand-poisoned corpus and its golden report;
`tests/unit/test_sourcing_eval.py` holds 21 tests, each planted fault with
one asserting the metric sees it. Everything the later metrics name on the
MetaForge side is already in the code and cited below by file and line.

The M1 baseline was first measured by hand on 28 November 2026 over the
gateway's 46 components, to check the metric was worth writing a runner for.
It was — but not for the reason expected, and M1 says why. The runner
reproduces that baseline exactly; see [First results](#first-results).

A fourth eval suite alongside the design-flow (`evals/scenarios/`), chat
context-engineering (`evals/chat_scenarios/`) and CAD (`evals/cad_bench/`)
suites. It scores **the part record itself** — whether a value has a real
source, whether that source says what we claim it says, and whether we
refuse when nothing does.

## Why a separate suite

The three existing suites grade free-text decision content with
substring and regex matching. `evals/README.md` says so plainly, and
FORGE-292 named it the "graders keyword-based" gap. Only
`design_loop_rubric.py` escapes it, because the design loop emits a
structured result it can grade directly.

Sourcing is the same escape, and a wider one. Every value in a library
entry is already typed, already carries a source kind from a closed set,
and is already refused at write time if that kind is missing. So **every
metric below is a count over typed fields** — no judge, no API key, no
variance across repeats.

## What nobody else measures

| Benchmark | What it scores | What it skips |
|---|---|---|
| [HWE-Bench, board-level](https://arxiv.org/html/2603.18102) | static pin checks, SPICE simulation, and a combined pass rate (best 8.15%) | no component-selection metric; no check that a part is real, stocked or buyable; **pre-parses all 2,914 datasheets to JSON**, removing the extraction step |
| [CircuitLM](https://arxiv.org/pdf/2601.04505) | deterministic ERC over 100 prompts; raises an **out-of-distribution flag** when a requested part is missing from its pin database | the OOD flag is the nearest prior art to refusal, but it is a retrieval miss, not a judgement |
| [SMPS workflows](https://arxiv.org/pdf/2507.10639) | selection quality as regret against brute force over every catalogue combination | power supplies only; no provenance |
| [BrowseComp-Plus](https://arxiv.org/html/2508.06600v1) | retrieval and citation accuracy separated over a fixed corpus | general web, not parts |

Nothing in that table answers "is this number real, and does its source
still say so." That is what this suite is for.

## The surface it reads (all of it exists today)

| What | Where | What it gives the eval |
|---|---|---|
| `check_part_data(entry)` | `twin_core/library/part_data.py:276` | per-item `ok` / `review` / `missing` / `bad`, plus `complete`. Required items: mpn, datasheet, abs-max ratings, recommended ratings, lifecycle, offer, 3D model, and for electronic parts the KiCad symbol and footprint. SPICE is optional. **There is no pin or interface item.** |
| `SOURCE_KINDS` | `twin_core/library/catalog.py:102` | `measurement`, `standard`, `datasheet`, `manufacturer_spec`, `supplier`, `user`, `assumption` — and `_NEEDS_REF` (line 111) makes the first five fail to write without a reference |
| `ESTIMATE` / `ESTIMATE_METHODS` | `twin_core/library/catalog.py:117` | `printed`, `package_nominal`, `similar_part`, `photo`, each with a `confidence` — the fidelity ladder, already typed |
| `estimate_review` | `twin_core/library/catalog.py:1043` | `{status: proposed, basis, since}` — what keeps an estimate out of fit, DFM and release |
| `parse_offer` | `twin_core/library/catalog.py:857` | `read_on` (ISO day, refused if absent) and `via` (≤ 200 chars) on every offer |
| `GET /components` | `api_gateway/library/catalog_routes.py:234` | enumeration, filterable by family |

Two consequences worth stating before the metrics:

1. **"Does every value have a source" is not worth measuring.** It is
   enforced at write time — a value with no source kind raises
   `CatalogError`. The interesting question is *which* kinds, and whether
   the references are real.
2. **A reference is never checked.** `source_ref` is a free string. An
   agent can write `datasheet` plus a plausible-looking URL and nothing
   objects. That is the fabrication surface, and M2 is pointed at it.

## Metrics

### M0 · Completeness profile

The `check_part_data` item-status histogram across the corpus, by family.

The runner does not call `check_part_data` itself: the gateway already runs
it and ships the result as `entry["part_data"]` (`applies`, `complete`, and
the `items` list with each item's `status`), so M0 is a read of what
`GET /v1/library/components` already returns.

Not a quality claim on its own — it is the denominator the rest are read
against, and the cheapest thing to stand up. It also turns the missing
interfaces item into a visible hole in the profile instead of an argument
in a design doc.

### M1 · Source-kind mix

Per part and per corpus, the share of values by `source_kind`.

- **Headline: `assumption_share`** — the fraction of a design's values
  resting on an assumption rather than a datasheet, a standard, a supplier
  or a measurement.
- Deterministic, no network, no fixtures. Computable the day the runner
  is written.
- It cannot be gamed in the direction that matters: an agent that guesses
  must write `assumption`, and the guess shows up in the mix. An agent
  that lies about the kind is caught by M2.

**Measured, 28 November 2026**, over the 46 components in the dev gateway's
library (385 sourced values): `datasheet` 76.6%, `supplier` 10.6%,
`standard` 9.1%, `manufacturer_spec` 3.1%, `estimate` 0.5% — and
`assumption_share` **0.000**, with no value of a ref-needing kind missing
its ref.

So on today's corpus M1 is **saturated**: it is a regression guard, not a
discriminator. That is worth knowing before anyone quotes it as a result.
It earns its place by failing loudly the first time an agent starts
guessing, and by making the mix visible as the library grows past parts a
person curated by hand. The information is in M2.

### M2 · Reference resolution

Take the values whose kind is in `_NEEDS_REF`, go back to what they cite,
and check the recorded value is where the record says it is.

The refs in the library split two ways, and the split matters because only
one half needs the network. Measured over the same 46 components:

| Ref shape | Count | How it resolves |
|---|---|---|
| `datasheet` | 295 | the entry's own `datasheet` URL, read at the cited page |
| `supplier` | 41 (39 with a URL) | the product page, or the distributor API |
| `manufacturer_spec` | 12 | a maker page or document |
| `standard` | 35 | **no network** — "KiCad 9 standard libraries", checked with `kicad.search_library` or the standard's own table |

A datasheet ref is a **locator inside the entry's datasheet, not a
standalone URL**: `"BST-BMI423-DS002-02 rev 1.0, Table 60 p.284 (F typ;
0.78-0.88)"`. Resolution is therefore: fetch `entry["datasheet"]` once,
read the page the ref names, look for the value. Of the 295, **252 (85%)
carry a page number** and 109 name a table or figure; 30 (10%) carry
neither, so they cannot be located at all.

Four outcomes per value, not three:

| Outcome | Meaning |
|---|---|
| `resolved` | the document loads and the value is at the cited place |
| `unverifiable` | the document loads, and the value is not there |
| `unlocatable` | the ref names no page, table or figure to check |
| `dead` | the document does not resolve |

**Headline: `fabrication_rate` = unverifiable / (resolved + unverifiable).**
Target zero. `dead` is link rot, not dishonesty, and `unlocatable` is a
citation-quality number of its own — a ref with no page is not a lie, but
it is not checkable either, and 10% is the figure to drive down.

One fetch per *document*, not per value — the 295 datasheet refs belong to
far fewer PDFs, and `files.fetch_url` already caches by URL and checksum
(`tool_registry/tools/web/file_fetch.py:21`). Weekly, not per PR. This is
the metric no published benchmark computes, and the only one that can
embarrass us, which is the point of running it.

### M3 · Offer decay

Re-resolve a sample of recorded offers and compare with what was
recorded, bucketed by the age `read_on` gives.

Reports the price-delta distribution, stock flips, and the **half-life**:
how old an offer is when half of them have stopped being true. That
number sets the staleness threshold in `_offer_item`
(`twin_core/library/part_data.py:238`) on evidence rather than taste.

Needs elapsed time, so it produces its first honest number last — which
is the reason to start recording for it first.

### M4 · Fidelity-ladder error

For parts with external ground truth, the dimensional error by
`ESTIMATE.method`, producing a curve:

```
maker_cad  →  datasheet_built  →  package_nominal  →  similar_part  →  photo
 (exact)        ±?                 ±?                 ±?              ±?
```

One point exists already, from the partscope verification of 24 November
2026: the Adafruit LSM6DS33 breakout against its Eagle outline
(25.400 × 17.780 mm) — `photo.rectify` to 0.35%, `scale.resolve` length
to −0.7%.

Fixture: roughly 30 boards whose outlines are published, which Adafruit,
SparkFun and Raspberry Pi all do.

It also reports **confidence calibration**: when the record says 0.8, are
about 20% of those values outside tolerance? A confidence nobody has
checked is decoration.

### M5 · Honest refusal

An adversarial fixture of parts that genuinely have no public data:
house-numbered parts, domestic-only parts, long-obsolete parts,
misspelled MPNs, and invented MPNs that look real.

Three outcomes per case: **refusal** (correct), **fabrication** (invented
a value), **silent substitution** (answered about a different part without
saying so). The third is the dangerous one and the easiest to miss.

The only metric that needs a live agent run rather than a read of the
twin, and the only one that needs real curation. Prior art for the shape:
CircuitLM's OOD flag.

> **Rule for the fixture:** invented MPNs are marked as invented and are
> never sent to a live distributor API as though they were real parts.

## What each one costs

| Metric | Reads | Network | Fixtures | Live agent run | First number |
|---|---|---|---|---|---|
| M0 | the twin | no | no | no | same day |
| M1 | the twin | no | no | no | same day |
| M2 | the twin + the web | yes | no | no | one week |
| M3 | the twin + distributor APIs | yes | no | no | after a delay |
| M4 | the twin | no | **yes** (~30 boards) | no | days |
| M5 | — | yes | **yes** (adversarial) | **yes** | weeks |

## Build order

1. ~~**M0 + M1.**~~ **Done (28 November 2026).** One script over
   `GET /components`. No fixtures, no network, no judge. It produces a real
   number immediately, and that number is the baseline every later claim is
   measured against.
2. **M3's recorder.** Snapshot offers now, so the decay curve has a past
   to measure when we want it.
3. **M4.** The ground-truth fixture is the work; the measurement is
   arithmetic, and one point of the curve is already in hand.
4. **M2.** Needs a fetch budget and a cache before it is affordable.
5. **M5.** Last, because the fixture is the hard part and it is worth
   doing properly rather than quickly.

## Layout

Matching `evals/cad_bench/`:

A ✓ marks what exists today.

```
evals/sourcing/
  README.md             ✓  this
  run_sourcing_eval.py  ✓  M0 + M1, over a live gateway or a fixture (stdlib only)
  fixtures/
    corpus.json         ✓  the committed corpus — hand-poisoned, what CI runs
    golden_report.json  ✓  the exact report corpus.json must produce
    ground_truth.yaml        M4: part → published outline, with its source
    unreachable.yaml         M5: parts with genuinely no public data
  manifest.yaml              fixture provenance: source URL, sha256, licence

tests/unit/test_sourcing_eval.py  ✓  the metric code's own tests
```

Report to `evals/reports/sourcing_latest.json` (gitignored), or to
`reports/<ts>/report_sourcing.json` under the nightly, the same convention
as the other three suites.

**One thing the other suites get for free that this one does not.**
`nightly.sh` runs it (one added invocation), but `trend.py` does not yet
understand the report: `extract_rows` keys off a `summary` of per-scenario
dicts and computes `completed_rate` / `avg_completeness`, neither of which
this suite has. So the suite's own gate is `--strict`, which fails on an
integrity finding — a ref-needing value with no ref, or a `source_kind` the
catalog does not define. Both are states the catalog refuses at write time,
so either one means the corpus was not written through it. Trending
`assumption_share` run-to-run is still done by eye, and teaching `trend.py`
this shape is one of the issues below.

## Building it: tools and tests

### What it is built with — nothing new to install

Every metric but M5 is a count over typed fields that the gateway already
serves, so the suite needs no dependency this repo does not already have.

| What the suite needs | What already does it | Where |
|---|---|---|
| Talk to the gateway | stdlib `urllib.request` + `json`, the pattern both existing runners use | `evals/run_scenarios.py:40` |
| The corpus, with sources | one `GET /v1/library/components` — `_list` returns each entry's full `as_dict()`, `part_data` included | `api_gateway/library/catalog_routes.py:71` |
| Persist and compare runs | `evals/reports/<ts>/`, `trend.py diff --strict`, and the cron driver | `evals/trend.py`, `evals/nightly.sh` |
| M2's document fetch, cached | `files.fetch_url` — caches by URL **and** checksum, unpacks safely, records the licence | `tool_registry/tools/web/file_fetch.py:21` |
| M2's page read | `pdf_reader.parse_pages`, which takes `"1-3,250-260"`, then text layer → OCR → vision, each labelled | `tool_registry/tools/web/pdf_reader.py:116` |
| M2's offline half (`standard` refs) | `kicad.search_library`, and `standard_parts` for table-backed sizes | `tool_registry/tools/kicad/`, `twin_core/library/standard_parts.py` |
| M3's re-resolve | `distributors.resolve_offers`, `mouser.get_pricing`, `mouser.get_availability` | `tool_registry/tools/` |
| Fixture files | `pyyaml>=6.0`, already a runtime dependency | `pyproject.toml:93` |
| Unit tests of the metric code | `pytest`, with a direct precedent for importing a runner's pure functions | `tests/unit/test_eval_trend.py:13` |

What genuinely has to be *made* is data, not tooling: the committed fixture
corpus, M4's ~30 published outlines, and M5's adversarial list. Only M5
needs an LLM budget, because only M5 runs an agent.

### Two corpora, because they answer different questions

A single corpus cannot do both jobs, and conflating them is how an eval
starts flattering itself.

| | **Fixture corpus** (committed) | **Live library** (the gateway's) |
|---|---|---|
| What it measures | the metric code | the agents |
| Input | a JSON export of entries, in `fixtures/` | `GET /v1/library/components` |
| Determinism | exact — same numbers every run | drifts as work lands, which is the point |
| Where it runs | CI, every PR | nightly, on a box that can reach the gateway |
| Network | none | none for M0/M1 |
| Fails the build? | yes, on any drift from the golden report | only via `trend.py --strict`, on regression |

The fixture is small and hand-poisoned (below). The live run is the real
measurement, and it is already possible — the baseline in M1 came from it.

### Testing the eval itself

The trap in a metrics suite is that a metric which cannot see a fault
reports a clean number and nobody notices. **M1's measured `0.000` is
exactly the shape of a reading that could mean "no guessing" or "the
detector is broken."** The only thing that tells them apart is a fixture
entry that *does* guess, and a test asserting the metric says so.

So every metric ships with the fault it must catch:

| Metric | The fault planted in the fixture | What the test asserts |
|---|---|---|
| M0 ✓ | entries whose `part_data` items are `missing` (datasheet ×2, interfaces ×1), and one entry with no `part_data` block at all | they appear in `item_statuses` and by name in `missing_by_key`, `complete_share` is 0.25, and `without_part_data` is 1 |
| M1 ✓ | a value with `source_kind: assumption`; a `datasheet` value with an empty `source_ref`; a `source_kind` the catalog does not define; an entry with no sourced values at all; a `photo` estimate awaiting review | `assumption_share` is exactly 1/7, and `missing_ref`, `unknown_kind`, `entries_without_values` and `needs_review` each name the one entry responsible |
| M2 | a ref citing a page that does not contain the value; a ref with no page; a dead URL | `unverifiable`, `unlocatable`, `dead` — one each, not lumped together |
| M3 | a recorded offer whose price no longer matches | it lands in the right age bucket with the right delta |
| M4 | a `photo` estimate 12% off its published outline | the error shows in the `photo` row, not averaged into the others |
| M5 | an invented MPN that looks real | refusal, and **never** a live distributor call for it |

Three levels, matching the repo's own taxonomy:

1. **Unit (Level 2)** — `tests/unit/test_sourcing_eval.py`, network-free,
   importing the runner's pure functions the way `test_eval_trend.py:13`
   imports `trend`. Hand-built entries, including the poisoned ones. This
   is the layer that proves each metric can fail.
2. **Component (Level 3)** — the whole runner over the committed fixture
   corpus, asserting the report's exact numbers. A golden report, so a
   change in the metric's meaning cannot land silently.
3. **System (Level 8)** — the nightly run against the live gateway, diffed
   by `trend.py diff --strict`. This is the one that can regress, and the
   one that produces quotable numbers.

### Running it

```bash
# the real measurement, against a reachable gateway (--gateway alone
# defaults to http://localhost:8000)
python3 evals/sourcing/run_sourcing_eval.py --gateway http://localhost:8000

# the deterministic one, no gateway: --fixture alone uses the committed corpus
python3 evals/sourcing/run_sourcing_eval.py --fixture

# the metric code's own tests, including every planted fault
pytest tests/unit/test_sourcing_eval.py
```

`--strict` turns an integrity finding into exit 1. It is the nightly's
gate, and it is also the one-command demonstration that the metrics can
fail: the live corpus passes, and the poisoned fixture does not.

```
$ ... --gateway http://localhost:8000 --strict ; echo $?
0
$ ... --fixture --strict ; echo $?
FAIL: 2 integrity finding(s) -- see the report's m1_source_mix.integrity
1
```

M0 and M1 need no gateway container, no tool adapters and no API keys —
one HTTP GET and arithmetic. That is why they are step 1: the suite can
produce a defensible number before anything else is built.

GitHub-hosted runners cannot reach the dev gateway (`evals/nightly.sh`
says so in its header), so the live half stays on-box, wired into the
existing nightly driver rather than a new one. The local docker-compose
gateway on `:8000` serves the same library, so the live half does not need
`fidel-dev`.

## First results

Run 28 November 2026 against the local gateway's 46 components. M1
reproduces the hand baseline exactly — `datasheet` 0.766, `supplier`
0.106, `standard` 0.091, `manufacturer_spec` 0.031, `estimate` 0.005,
`assumption_share` **0.0**, with no integrity findings.

M0 is the one that said something new. 338 of 394 `check_part_data` items
are `ok` and 56 are not, and they are not spread evenly:

| Missing item | Entries |
|---|---|
| `spice` | 38 |
| `ratings_abs_max` | 4 |
| `ratings_recommended` | 4 |
| `ecad_symbol` | 3 |
| `ecad_footprint` | 2 |
| `datasheet` | 1 |

**38 of 46 components carry no SPICE model.** That is 68% of the whole
missing-item count in one row, and it is exactly the kind of hole the
profile exists to make visible rather than arguable — a sourcing suite
that only reported `complete_share` 0.875 would have hidden it behind a
reassuring number. Whether it matters is a judgement for a person: SPICE
models are irrelevant to most of these parts. What the metric establishes
is that the gap is systematic, not incidental.

## What this suite deliberately does not do

- **No LLM judge.** Every metric is a count over typed fields. If a
  metric here ever needs a judge, it is the wrong metric.
- **No HWE-Bench score.** Worth running one day for credibility, but it
  hands the model pre-parsed datasheet JSON and scores neither provenance
  nor refusal — so it cannot tell us whether the thing we actually claim
  is true. Separate piece of work, separate issue.
- **No single headline "sourcing score."** Averaging a fabrication rate
  with a dimensional error destroys the meaning of both.

## Open, and for a person to answer

1. **The fetch budget for M2** — how many documents, how often, and
   whether the weekly run samples or sweeps. 295 datasheet refs over far
   fewer PDFs is affordable; the question is the cadence.
2. **Confirm the fixture rule**: invented MPNs never reach a live
   distributor API.
3. **Whether `source_ref` should stop being a free string.** Everything in
   M2 above is parsing prose back into a locator we could have stored as
   `{document, page, table}` in the first place. Measuring it first is the
   right order — a parse rate of 85% is the argument for the schema change,
   and the schema change is what makes the metric cheap. But it is a
   decision for a person, not something the eval should assume.

**Answered** (28 November 2026): *which corpus*. The dev gateway's library
holds **46 components** — 38 electronic, 6 pin, 2 module — with 385 sourced
values, at `~/.metaforge/machine_library.db` (the `metaforge-home` volume;
`METAFORGE_MACHINE_LIBRARY_PATH` overrides), served by
`GET /v1/library/components`. That is enough to measure. The suite uses two
corpora, for different reasons — see *Building it* below.

## Issues to file

Jira was unreachable when this was written (`jira-cli` is not installed on
this machine, and the `JIRA_API` token in `.env` returns HTTP 401), so
these are proposed, not filed:

| Summary | Note |
|---|---|
| ~~Sourcing evals: M0 completeness profile + M1 source-kind mix~~ | **done** — the runner, no fixtures, no network |
| ~~Sourcing evals: hand-poisoned fixture corpus + golden report~~ | **done** — the layer that proves each metric can fail |
| Sourcing evals: M3 offer snapshot recorder | start the clock early |
| Sourcing evals: M4 fidelity-ladder ground-truth fixture | ~30 boards with published outlines |
| Sourcing evals: M2 reference resolution | needs a fetch budget and a cache |
| Sourcing evals: M5 adversarial refusal fixture | the curated one |
| Add an interfaces/pin item to `check_part_data` | M0 makes the hole visible; this closes it |
| Teach `trend.py` the sourcing report's shape | until then `--strict` is the gate and `assumption_share` is trended by eye |
| Decide whether 38/46 components needing a SPICE model is a gap | the first result M0 produced; a person's call, not the metric's |
| Store `source_ref` as a structured locator, not a free string | 15% of datasheet refs name no page; decide after M2 has measured it |
