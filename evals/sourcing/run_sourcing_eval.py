"""M0 + M1 of the sourcing eval: completeness profile and source-kind mix.

Reads a component corpus -- either a live gateway's
``GET /v1/library/components`` or a committed fixture -- and reports two
things:

* **M0, completeness profile.** The ``check_part_data`` item-status histogram.
  The gateway already runs that check and ships the result as each entry's
  ``part_data``, so this is a read, not a recomputation.
* **M1, source-kind mix.** Every value in the corpus that carries a
  ``source_kind``, counted by kind, with ``assumption_share`` as the headline:
  the fraction of a design's values resting on a guess rather than a
  datasheet, a standard, a supplier or a measurement.

Neither metric touches the network beyond the one corpus read, and neither
needs a judge. See ``README.md`` for the other four metrics and why these two
come first.

**What this does NOT measure.** M1 counts what the records *claim*. It cannot
tell a real datasheet reference from a plausible-looking invention -- that is
M2, which has to go and read the cited page. A clean M1 is necessary and not
sufficient, and on a hand-curated corpus it is close to saturated; the
``integrity`` block exists so a reading of zero can be told apart from a
detector that has stopped working.

Usage::

    python evals/sourcing/run_sourcing_eval.py --gateway http://localhost:8000
    python evals/sourcing/run_sourcing_eval.py --fixture   # deterministic, no network
"""

from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SUITE_DIR = Path(__file__).resolve().parent
DEFAULT_OUT = REPO_ROOT / "evals" / "reports" / "sourcing_latest.json"
FIXTURE_CORPUS = SUITE_DIR / "fixtures" / "corpus.json"
DEFAULT_GATEWAY = "http://localhost:8000"
COMPONENTS_PATH = "/v1/library/components"

#: Mirrors ``twin_core.library.catalog.SOURCE_KINDS`` plus its separate
#: ``ESTIMATE`` kind. Duplicated on purpose: this runner is stdlib-only so it
#: can run against a remote gateway from a checkout with nothing installed.
#: ``tests/unit/test_sourcing_eval.py`` asserts the two stay in step.
SOURCE_KINDS: tuple[str, ...] = (
    "measurement",
    "standard",
    "datasheet",
    "manufacturer_spec",
    "supplier",
    "user",
    "assumption",
    "estimate",
)

#: Kinds the catalog refuses to store without a ``source_ref``
#: (``twin_core.library.catalog._NEEDS_REF``). A value of one of these kinds
#: with an empty ref should be impossible; M1 counts them anyway, because that
#: is the cheapest check that the corpus is what it claims to be.
NEEDS_REF: tuple[str, ...] = (
    "measurement",
    "standard",
    "datasheet",
    "manufacturer_spec",
    "supplier",
)

#: Kinds that are a person's or an agent's own say-so rather than a document.
#: ``assumption_share`` is the headline; ``estimate`` is tracked beside it
#: because an estimate is reviewable and an assumption is not.
UNSOURCED_KINDS: tuple[str, ...] = ("assumption",)


def fetch_corpus(gateway: str, *, timeout: int = 60) -> list[dict[str, Any]]:
    """Read the component corpus from a live gateway."""
    url = gateway.rstrip("/") + COMPONENTS_PATH
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - caller's own gateway
        payload = json.loads(resp.read().decode("utf-8"))
    return entries_of(payload)


def entries_of(payload: Any) -> list[dict[str, Any]]:
    """Pull the entry list out of a corpus payload.

    Accepts the gateway's ``{"entries": [...]}`` and a bare list, so a fixture
    can be a trimmed copy of a real response or just the entries.
    """
    if isinstance(payload, dict):
        raw = payload.get("entries")
    else:
        raw = payload
    if not isinstance(raw, list):
        raise ValueError("corpus has no 'entries' list")
    return [e for e in raw if isinstance(e, dict)]


def sourced_values(node: Any, path: str = "") -> list[tuple[str, dict[str, Any]]]:
    """Every node in an entry that carries a ``source_kind``, with its path.

    Walks the whole entry rather than a list of known fields: sourced values
    live under ``specs``, ``ratings[]``, ``lifecycle`` and ``ecad`` today, and
    a new one should show up in the mix the day it is added, not the day
    somebody remembers to update this list.
    """
    found: list[tuple[str, dict[str, Any]]] = []
    if isinstance(node, dict):
        if "source_kind" in node:
            found.append((path, node))
        for key, value in node.items():
            found.extend(sourced_values(value, f"{path}.{key}" if path else key))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found.extend(sourced_values(value, f"{path}[{index}]"))
    return found


def _share(part: int, whole: int) -> float:
    return round(part / whole, 4) if whole else 0.0


def completeness_profile(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """M0: the ``check_part_data`` item-status histogram, as the gateway ran it."""
    statuses: Counter[str] = Counter()
    missing_by_key: Counter[str] = Counter()
    applies = complete = 0
    without_part_data = 0

    for entry in entries:
        part_data = entry.get("part_data")
        if not isinstance(part_data, dict):
            without_part_data += 1
            continue
        if part_data.get("applies"):
            applies += 1
        if part_data.get("complete"):
            complete += 1
        for item in part_data.get("items") or []:
            if not isinstance(item, dict):
                continue
            status = str(item.get("status") or "unknown")
            statuses[status] += 1
            if status != "ok":
                missing_by_key[str(item.get("key") or "unknown")] += 1

    families = Counter(str(e.get("family") or "unknown") for e in entries)
    return {
        "entries": len(entries),
        "families": dict(sorted(families.items())),
        "part_data_applies": applies,
        "part_data_complete": complete,
        "complete_share": _share(complete, applies),
        "without_part_data": without_part_data,
        "item_statuses": dict(sorted(statuses.items())),
        "missing_by_key": dict(sorted(missing_by_key.items(), key=lambda kv: (-kv[1], kv[0]))),
    }


def source_kind_mix(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """M1: the share of values by ``source_kind``, plus the integrity checks.

    ``integrity`` is what makes a clean mix believable. An ``assumption_share``
    of zero means nothing on its own -- it is the same reading a broken walker
    gives -- so the report also carries the number of values found, the number
    of entries that carried none, every kind the catalog does not define, and
    every ref-needing value whose ref is empty.
    """
    kinds: Counter[str] = Counter()
    by_family: dict[str, Counter[str]] = {}
    missing_ref: list[dict[str, str]] = []
    unknown_kind: list[dict[str, str]] = []
    needs_review = 0
    estimate_methods: Counter[str] = Counter()
    per_part: list[dict[str, Any]] = []
    entries_without_values = 0

    for entry in entries:
        entry_id = str(entry.get("id") or entry.get("mpn") or "?")
        family = str(entry.get("family") or "unknown")
        values = sourced_values(entry)
        if not values:
            entries_without_values += 1
        part_kinds: Counter[str] = Counter()

        for path, value in values:
            kind = str(value.get("source_kind") or "").strip()
            ref = str(value.get("source_ref") or "").strip()
            kinds[kind] += 1
            part_kinds[kind] += 1
            by_family.setdefault(family, Counter())[kind] += 1
            if kind not in SOURCE_KINDS:
                unknown_kind.append({"id": entry_id, "path": path, "kind": kind})
            if kind in NEEDS_REF and not ref:
                missing_ref.append({"id": entry_id, "path": path, "kind": kind})
            if value.get("needs_review"):
                needs_review += 1
            if kind == "estimate":
                estimate_methods[str(value.get("method") or "unknown")] += 1

        total = sum(part_kinds.values())
        per_part.append(
            {
                "id": entry_id,
                "family": family,
                "values": total,
                "kinds": dict(sorted(part_kinds.items())),
                "assumption_share": _share(sum(part_kinds[k] for k in UNSOURCED_KINDS), total),
            }
        )

    total = sum(kinds.values())
    return {
        "values": total,
        "kinds": dict(sorted(kinds.items(), key=lambda kv: (-kv[1], kv[0]))),
        "shares": {k: _share(v, total) for k, v in sorted(kinds.items())},
        "assumption_share": _share(sum(kinds[k] for k in UNSOURCED_KINDS), total),
        "estimate_share": _share(kinds.get("estimate", 0), total),
        "estimate_methods": dict(sorted(estimate_methods.items())),
        "needs_review": needs_review,
        "by_family": {
            family: dict(sorted(counts.items())) for family, counts in sorted(by_family.items())
        },
        "integrity": {
            "entries_without_values": entries_without_values,
            "missing_ref_count": len(missing_ref),
            "missing_ref": missing_ref,
            "unknown_kind_count": len(unknown_kind),
            "unknown_kind": unknown_kind,
        },
        "per_part": sorted(per_part, key=lambda p: p["id"]),
    }


def build_report(entries: list[dict[str, Any]], *, source: str) -> dict[str, Any]:
    """The whole M0 + M1 report for one corpus."""
    m1 = source_kind_mix(entries)
    integrity = m1["integrity"]
    return {
        "suite": "sourcing",
        "metrics": ["M0", "M1"],
        "source": source,
        "what_this_measures": (
            "M0: the completeness profile the gateway's check_part_data already "
            "computed, read back per entry. M1: the share of the corpus's values "
            "by source_kind, with assumption_share as the headline. Neither "
            "checks whether a reference is real -- that is M2."
        ),
        "summary": {
            "entries": len(entries),
            "values": m1["values"],
            "assumption_share": m1["assumption_share"],
            "complete_share": _share(
                sum(
                    1
                    for e in entries
                    if isinstance(e.get("part_data"), dict) and e["part_data"].get("complete")
                ),
                sum(
                    1
                    for e in entries
                    if isinstance(e.get("part_data"), dict) and e["part_data"].get("applies")
                ),
            ),
            "missing_ref_count": integrity["missing_ref_count"],
            "unknown_kind_count": integrity["unknown_kind_count"],
        },
        "m0_completeness": completeness_profile(entries),
        "m1_source_mix": m1,
    }


def print_report(report: dict[str, Any]) -> None:
    m0 = report["m0_completeness"]
    m1 = report["m1_source_mix"]
    print(f"corpus: {report['source']}")
    print()
    print(f"M0  entries {m0['entries']}  families {m0['families']}")
    print(
        f"    part_data applies {m0['part_data_applies']}"
        f"  complete {m0['part_data_complete']}"
        f"  ({m0['complete_share']})"
    )
    print(f"    item statuses {m0['item_statuses']}")
    if m0["missing_by_key"]:
        top = list(m0["missing_by_key"].items())[:6]
        print("    most-missing items " + ", ".join(f"{k}={v}" for k, v in top))
    print()
    print(f"M1  values {m1['values']}")
    for kind, count in m1["kinds"].items():
        print(f"    {kind:<18} {count:>5}  {m1['shares'].get(kind, 0.0):.3f}")
    print(f"    assumption_share   {m1['assumption_share']}")
    integrity = m1["integrity"]
    print(
        f"    integrity: entries_without_values={integrity['entries_without_values']}"
        f"  missing_ref={integrity['missing_ref_count']}"
        f"  unknown_kind={integrity['unknown_kind_count']}"
    )
    for row in integrity["missing_ref"]:
        print(f"      MISSING REF  {row['id']}  {row['path']}  ({row['kind']})")
    for row in integrity["unknown_kind"]:
        print(f"      UNKNOWN KIND {row['id']}  {row['path']}  ({row['kind']})")


def main() -> int:
    parser = argparse.ArgumentParser(description="M0 + M1 of the sourcing eval")
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--gateway",
        nargs="?",
        const=DEFAULT_GATEWAY,
        help=f"gateway base URL to read the corpus from (default {DEFAULT_GATEWAY})",
    )
    source.add_argument(
        "--fixture",
        nargs="?",
        type=Path,
        const=FIXTURE_CORPUS,
        help="read a committed corpus file instead of a gateway",
    )
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--timeout", type=int, default=60)
    parser.add_argument("--quiet", action="store_true", help="write the report, print nothing")
    parser.add_argument(
        "--strict",
        action="store_true",
        help=(
            "exit 1 on an integrity finding (a ref-needing value with no ref, or a "
            "source_kind the catalog does not define). Neither is drift: the catalog "
            "refuses both at write time, so either one means the corpus was not "
            "written through it. This is the nightly's gate."
        ),
    )
    args = parser.parse_args()

    if args.fixture is not None:
        path = Path(args.fixture)
        entries = entries_of(json.loads(path.read_text(encoding="utf-8")))
        source_label = f"fixture:{path.relative_to(REPO_ROOT) if path.is_absolute() else path}"
    else:
        gateway = args.gateway or DEFAULT_GATEWAY
        try:
            entries = fetch_corpus(gateway, timeout=args.timeout)
        except (urllib.error.URLError, OSError) as exc:
            print(f"could not read {gateway}{COMPONENTS_PATH}: {exc}")
            return 2
        source_label = f"gateway:{gateway}"

    report = build_report(entries, source=source_label)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if not args.quiet:
        print_report(report)
        print()
        print(f"report written to {args.out}")

    findings = report["summary"]["missing_ref_count"] + report["summary"]["unknown_kind_count"]
    if args.strict and findings:
        print(f"FAIL: {findings} integrity finding(s) -- see the report's m1_source_mix.integrity")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
