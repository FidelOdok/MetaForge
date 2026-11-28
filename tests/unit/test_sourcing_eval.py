"""Unit tests for the sourcing eval's M0 + M1 runner (``evals/sourcing``).

Two jobs, and the second is the one that matters.

1. The arithmetic is right over hand-built entries.
2. **Every number the suite reports can be made to fail.** Over the real
   library M1's ``assumption_share`` reads 0.000, which is indistinguishable
   from a walker that has stopped finding values -- so each planted fault in
   ``fixtures/corpus.json`` gets a test asserting the metric sees it. Delete a
   branch from the runner and one of these goes red.

Network-free: the fixture is a file, and nothing here calls a gateway.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_EVALS = _REPO_ROOT / "evals" / "sourcing"
sys.path.insert(0, str(_EVALS))

from run_sourcing_eval import (  # noqa: E402
    NEEDS_REF,
    SOURCE_KINDS,
    build_report,
    completeness_profile,
    entries_of,
    source_kind_mix,
    sourced_values,
)

FIXTURE = _EVALS / "fixtures" / "corpus.json"
GOLDEN = _EVALS / "fixtures" / "golden_report.json"


@pytest.fixture(scope="module")
def corpus() -> list[dict[str, Any]]:
    return entries_of(json.loads(FIXTURE.read_text(encoding="utf-8")))


@pytest.fixture(scope="module")
def report(corpus: list[dict[str, Any]]) -> dict[str, Any]:
    return build_report(corpus, source=f"fixture:{FIXTURE.name}")


# --------------------------------------------------------------------------
# the constants this runner duplicates
# --------------------------------------------------------------------------


def test_source_kinds_match_the_catalog() -> None:
    """The runner is stdlib-only, so it copies the catalog's kinds. They must
    not drift: a kind added to the catalog and not here lands in
    ``unknown_kind`` and reads as corruption."""
    from twin_core.library import catalog

    assert set(SOURCE_KINDS) == set(catalog.SOURCE_KINDS) | {catalog.ESTIMATE}


def test_needs_ref_matches_the_catalog() -> None:
    from twin_core.library import catalog

    assert set(NEEDS_REF) == set(catalog._NEEDS_REF)


# --------------------------------------------------------------------------
# the walker
# --------------------------------------------------------------------------


def test_walker_finds_values_at_every_depth() -> None:
    entry = {
        "specs": {"length_mm": {"source_kind": "datasheet", "source_ref": "p.1"}},
        "ratings": [
            {"source_kind": "datasheet", "source_ref": "p.2"},
            {"source_kind": "supplier", "source_ref": "https://example.invalid"},
        ],
        "lifecycle": {"source_kind": "user", "source_ref": ""},
        "name": "not a sourced value",
        "models": [{"nested": {"deep": {"source_kind": "standard", "source_ref": "IPC-7351"}}}],
    }
    paths = [p for p, _ in sourced_values(entry)]
    assert paths == [
        "specs.length_mm",
        "ratings[0]",
        "ratings[1]",
        "lifecycle",
        "models[0].nested.deep",
    ]


def test_walker_ignores_entries_with_no_sourced_values() -> None:
    assert sourced_values({"id": "x", "name": "y", "specs": {}}) == []


def test_entries_of_accepts_a_bare_list_and_rejects_nonsense() -> None:
    assert entries_of([{"id": "a"}]) == [{"id": "a"}]
    assert entries_of({"entries": [{"id": "a"}]}) == [{"id": "a"}]
    with pytest.raises(ValueError, match="no 'entries' list"):
        entries_of({"components": []})


# --------------------------------------------------------------------------
# M1: the planted faults
# --------------------------------------------------------------------------


def test_m1_counts_the_fixture_by_hand(corpus: list[dict[str, Any]]) -> None:
    """Seven values across six entries, countable with a pencil."""
    mix = source_kind_mix(corpus)
    assert mix["values"] == 7
    assert mix["kinds"] == {"datasheet": 4, "assumption": 1, "estimate": 1, "vibes": 1}
    assert mix["assumption_share"] == pytest.approx(1 / 7, abs=1e-4)
    assert mix["estimate_share"] == pytest.approx(1 / 7, abs=1e-4)


def test_m1_sees_the_planted_assumption(corpus: list[dict[str, Any]]) -> None:
    """PLANTED FAULT: planted-assumption's height is a guess."""
    mix = source_kind_mix(corpus)
    assert mix["assumption_share"] > 0
    guilty = [p for p in mix["per_part"] if p["assumption_share"] > 0]
    assert [p["id"] for p in guilty] == ["planted-assumption"]


def test_m1_sees_the_planted_missing_ref(corpus: list[dict[str, Any]]) -> None:
    """PLANTED FAULT: a datasheet value with an empty source_ref."""
    integrity = source_kind_mix(corpus)["integrity"]
    assert integrity["missing_ref_count"] == 1
    assert integrity["missing_ref"] == [
        {"id": "planted-missing-ref", "path": "specs.width_mm", "kind": "datasheet"}
    ]


def test_m1_sees_the_planted_unknown_kind(corpus: list[dict[str, Any]]) -> None:
    """PLANTED FAULT: a source_kind the catalog does not define."""
    integrity = source_kind_mix(corpus)["integrity"]
    assert integrity["unknown_kind_count"] == 1
    assert integrity["unknown_kind"][0]["kind"] == "vibes"


def test_m1_sees_the_entry_with_no_values(corpus: list[dict[str, Any]]) -> None:
    """PLANTED FAULT: an entry carrying no sourced values at all.

    This is the one that tells a clean corpus apart from a broken walker."""
    assert source_kind_mix(corpus)["integrity"]["entries_without_values"] == 1


def test_m1_sees_the_planted_estimate(corpus: list[dict[str, Any]]) -> None:
    """PLANTED FAULT: a photo estimate awaiting review."""
    mix = source_kind_mix(corpus)
    assert mix["needs_review"] == 1
    assert mix["estimate_methods"] == {"photo": 1}


def test_m1_splits_by_family(corpus: list[dict[str, Any]]) -> None:
    by_family = source_kind_mix(corpus)["by_family"]
    assert by_family["pin"] == {"estimate": 1}
    assert by_family["electronic"] == {"assumption": 1, "datasheet": 4, "vibes": 1}
    assert "module" not in by_family  # planted-no-values contributes nothing


def test_m1_is_clean_on_a_clean_corpus() -> None:
    """The negative control: no planted fault, no finding."""
    clean = [
        {
            "id": "ok",
            "family": "electronic",
            "specs": {"length_mm": {"source_kind": "datasheet", "source_ref": "p.3"}},
        }
    ]
    mix = source_kind_mix(clean)
    assert mix["assumption_share"] == 0.0
    assert mix["integrity"] == {
        "entries_without_values": 0,
        "missing_ref_count": 0,
        "missing_ref": [],
        "unknown_kind_count": 0,
        "unknown_kind": [],
    }


# --------------------------------------------------------------------------
# M0
# --------------------------------------------------------------------------


def test_m0_reads_the_gateway_s_own_part_data(corpus: list[dict[str, Any]]) -> None:
    m0 = completeness_profile(corpus)
    assert m0["entries"] == 6
    assert m0["families"] == {"electronic": 4, "module": 1, "pin": 1}
    assert m0["part_data_applies"] == 4
    assert m0["part_data_complete"] == 1
    assert m0["complete_share"] == 0.25
    assert m0["without_part_data"] == 1
    assert m0["item_statuses"] == {"missing": 3, "ok": 5}


def test_m0_names_what_is_missing(corpus: list[dict[str, Any]]) -> None:
    """The point of the histogram: a hole shows up as a key, not an argument."""
    missing = completeness_profile(corpus)["missing_by_key"]
    assert missing == {"datasheet": 2, "interfaces": 1}
    assert list(missing) == ["datasheet", "interfaces"]  # most-missing first


def test_m0_survives_a_malformed_part_data() -> None:
    m0 = completeness_profile(
        [
            {"id": "a", "part_data": "not a dict"},
            {"id": "b", "part_data": {"applies": True, "items": ["not a dict", {"status": "ok"}]}},
        ]
    )
    assert m0["without_part_data"] == 1
    assert m0["item_statuses"] == {"ok": 1}


def test_m0_handles_an_item_with_no_status() -> None:
    m0 = completeness_profile([{"id": "a", "part_data": {"applies": True, "items": [{}]}}])
    assert m0["item_statuses"] == {"unknown": 1}
    assert m0["missing_by_key"] == {"unknown": 1}


# --------------------------------------------------------------------------
# the report as a whole
# --------------------------------------------------------------------------


def test_report_matches_the_golden_file(report: dict[str, Any]) -> None:
    """The fixture's report is committed, so a change in any number is a diff
    somebody has to justify rather than a silent drift."""
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    for block in ("summary", "m0_completeness", "m1_source_mix"):
        assert report[block] == golden[block], f"{block} drifted from golden_report.json"


def test_report_summary_carries_the_headlines(report: dict[str, Any]) -> None:
    assert report["suite"] == "sourcing"
    assert report["metrics"] == ["M0", "M1"]
    assert report["summary"] == {
        "entries": 6,
        "values": 7,
        "assumption_share": pytest.approx(1 / 7, abs=1e-4),
        "complete_share": 0.25,
        "missing_ref_count": 1,
        "unknown_kind_count": 1,
    }


def test_report_is_json_serialisable(report: dict[str, Any]) -> None:
    assert json.loads(json.dumps(report))["summary"]["values"] == 7


def test_empty_corpus_does_not_divide_by_zero() -> None:
    report = build_report([], source="fixture:empty")
    assert report["summary"]["entries"] == 0
    assert report["summary"]["assumption_share"] == 0.0
    assert report["summary"]["complete_share"] == 0.0
