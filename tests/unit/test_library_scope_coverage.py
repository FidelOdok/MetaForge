"""Library scope files and the coverage report."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from twin_core.library.scope_coverage import (
    SCOPES_DIR,
    classify,
    coverage,
    load_scope,
    render_markdown,
)


def s(value: float) -> dict[str, object]:
    return {"value": value, "source_kind": "manufacturer_spec", "source_ref": "test"}


def motor(title: str, **specs: float) -> dict[str, object]:
    return {
        "id": title,
        "title": f"{title} (motor)",
        "family": "motor",
        "manufacturer": "EMAX",
        "datasheet": {"url": "https://example.com/motor"},
        "specs": {k: s(v) for k, v in specs.items()},
        "performance": [],
    }


BENCH = {"kind": "motor_bench", "columns": ["thrust_g", "power_w"], "rows": [[45, 9.5]]}


@pytest.mark.parametrize("path", sorted(SCOPES_DIR.glob("*.json")), ids=lambda p: p.stem)
def test_every_scope_file_loads(path: Path) -> None:
    scope = load_scope(path.stem)
    assert scope["families"], f"{path.name} has no families"
    for fam, spec in scope["families"].items():
        assert spec["required"].get("specs") or spec["required"].get("performance"), fam


def test_small_multirotor_covers_the_first_project() -> None:
    env = load_scope("small_multirotor")["envelope"]
    assert env["all_up_mass_g"][0] < 180 < env["all_up_mass_g"][1]
    assert env["prop_diameter_in"][0] < 3.5 < env["prop_diameter_in"][1]
    assert env["cells_series"][0] < 3 < env["cells_series"][1]


def test_scope_with_a_reversed_range_is_refused(tmp_path: Path) -> None:
    scope = json.loads((SCOPES_DIR / "small_multirotor.json").read_text())
    scope["families"]["motor"]["ranges"]["kv_rpm_per_v"] = [12000, 1300]
    (tmp_path / "bad.json").write_text(json.dumps(scope))
    with pytest.raises(ValueError, match="min, max"):
        load_scope("bad", root=tmp_path)


def test_classify_by_family_and_title_class() -> None:
    scope = load_scope("small_multirotor")
    assert classify(scope, motor("EMAX E3 1303 5000KV")) == "motor"
    assert classify(scope, {"title": "Gemfan 3520 (propeller)", "family": "other"}) == "propeller"
    assert classify(scope, {"title": "M3 screw (screw)", "family": "screw"}) is None


def test_complete_incomplete_out_of_range_and_unknown() -> None:
    scope = load_scope("small_multirotor")
    complete = motor(
        "EMAX E3 1303 5000KV", mass_kg=0.0066, kv_rpm_per_v=5000, outer_diameter_mm=17.3
    )
    complete["performance"] = [BENCH]
    no_bench = motor("EMAX ECO 1404 3700KV", mass_kg=0.009, kv_rpm_per_v=3700, outer_diameter_mm=18)
    too_big = motor("T-Motor MN3508 580KV", mass_kg=0.103, kv_rpm_per_v=580, outer_diameter_mm=41.8)
    unstated = motor("BETAFPV 1204 5000KV")
    rep = coverage(scope, [complete, no_bench, too_big, unstated])["families"]["motor"]
    assert rep["matched"] == 4
    assert rep["out_of_range"] == 1
    assert rep["in_range"] == 2 and rep["range_unknown"] == 1
    assert rep["complete"] == 1 and rep["complete_ids"] == ["EMAX E3 1303 5000KV"]
    assert rep["missing"]["performance:motor_bench"] == 2  # out-of-range parts are not counted


def test_an_unstated_spec_never_excludes_a_part() -> None:
    scope = load_scope("small_multirotor")
    rep = coverage(scope, [motor("Some 1303 motor")])["families"]["motor"]
    assert rep["out_of_range"] == 0 and rep["in_scope"] == 1 and rep["complete"] == 0


def test_implausible_values_are_flagged_not_counted_complete() -> None:
    scope = load_scope("small_multirotor")
    bad = {
        "id": "p1",
        "title": "Gemfan 3525 (propeller)",
        "datasheet": {"url": "https://example.com/part"},
        "family": "other",
        "specs": {
            "outer_diameter_mm": s(89.5),
            "blade_count": s(3),
            "pitch_mm": s(63.5),
            "mass_kg": s(250.38),
        },
    }
    good = {
        "id": "p2",
        "title": "Ethix S3 5x3.1x3 (propeller)",
        "datasheet": {"url": "https://example.com/part"},
        "family": "other",
        "specs": {
            "outer_diameter_mm": s(127),
            "blade_count": s(3),
            "pitch_mm": s(78.7),
            "mass_kg": s(0.0036),
        },
    }
    rep = coverage(scope, [bad, good])["families"]["propeller"]
    assert [x["id"] for x in rep["suspect"]] == ["p1"]
    assert rep["complete_ids"] == ["p2"]


def test_title_ranges_for_stator_and_frame_size() -> None:
    scope = load_scope("small_multirotor")
    big_stator = motor(
        "BrotherHobby Avenger 2806 1300KV", mass_kg=0.035, kv_rpm_per_v=1300, outer_diameter_mm=32
    )
    frame7 = {
        "id": "f",
        "title": "Some 7in long range frame (frame)",
        "datasheet": {"url": "https://example.com/part"},
        "family": "other",
        "specs": {"mass_kg": s(0.14)},
    }
    rep = coverage(scope, [big_stator, frame7])["families"]
    assert rep["motor"]["out_of_range"] == 1
    assert rep["frame"]["out_of_range"] == 1


def test_missing_makers_and_markdown() -> None:
    scope = load_scope("small_multirotor")
    report = coverage(scope, [motor("EMAX E3 1303 5000KV")])
    assert "EMAX" not in report["families"]["motor"]["makers_missing"]
    assert "T-Motor" in report["families"]["motor"]["makers_missing"]
    text = render_markdown(report)
    assert "| motor | 1 | 0 | 1 |" in text and "no parts yet from" in text


def test_entries_without_a_product_page_are_reference_only() -> None:
    scope = load_scope("small_multirotor")
    target = {
        "id": "t",
        "title": "OMNIBUSF4NANOV7 (flight controller)",
        "family": "module",
        "specs": {},
    }
    rep = coverage(scope, [target])["families"]["flight_controller"]
    assert rep["reference_only"] == 1 and rep["in_scope"] == 0 and not rep["missing"]
