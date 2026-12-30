"""multirotor.size: mass, hover point, endurance, thrust margin and the battery sizing loop."""

from __future__ import annotations

import math

import pytest
from pydantic import ValidationError

from tool_registry.tools.multirotor.sizing import SizeRequest, size

SRC = "test figure"

#: EMAX E3 1303 with an HQ 3.5x2.5 three-blade propeller at 8.4 V, as the
#: library holds it (read from the maker's page).
BENCH = {
    "title": "Bench test, HQ 3.5*2.5 (3-blade propeller)",
    "conditions": {"prop": "HQ 3.5*2.5 (3-blade propeller)", "voltage_v": 8.4},
    "columns": [
        "throttle_pct",
        "voltage_v",
        "thrust_g",
        "current_a",
        "power_w",
        "rpm",
        "efficiency_g_per_w",
    ],
    "rows": [
        [40.0, 8.4, 45.0, 1.13, 9.492, 10655.0, 4.741],
        [60.0, 8.4, 87.0, 2.79, 23.436, 14656.0, 3.712],
        [80.0, 8.4, 123.0, 4.82, 40.488, 17332.0, 3.038],
        [None, 8.4, 159.0, 7.65, 64.26, 19607.0, 2.474],
    ],
    "source_ref": "https://www.emaxmodel.com/motor-detail-dark.html?motor=e3-1303",
}


def f(value: float) -> dict[str, object]:
    return {"value": value, "source": SRC}


def base(**over: object) -> SizeRequest:
    body: dict[str, object] = {
        "rotor_count": 4,
        "masses": [
            {"name": "flight computer", "mass_g": f(11)},
            {"name": "motors", "mass_g": f(26.4)},
            {"name": "battery", "mass_g": f(60), "battery": True},
            {"name": "frame and the rest", "mass_g": f(122.6)},
        ],
        "bench": BENCH,
        "prop_diameter_in": f(3.5),
        "pack": {
            "nominal_voltage_v": f(8.4),
            "min_voltage_v": f(7.0),
            "capacity_mah": f(850),
            "usable_fraction": f(0.8),
            "max_continuous_current_a": f(40),
        },
        "avionics_power_w": f(5),
        "air_density_kg_m3": f(1.225),
        "bench_air_density_kg_m3": f(1.225),
    }
    body.update(over)
    return SizeRequest.model_validate(body)


def test_hover_point_interpolates_on_a_power_law() -> None:
    r = size(base())  # 220 g / 4 = 55 g per rotor, between the 45 g and 87 g rows
    assert r.total_mass_g == 220
    assert r.hover_thrust_per_rotor_g == 55
    k = math.log(23.436 / 9.492) / math.log(87 / 45)
    assert r.hover_power_per_rotor_w == pytest.approx(9.492 * (55 / 45) ** k, rel=1e-3)
    assert r.hover_power_total_w == pytest.approx(r.hover_power_per_rotor_w * 4 + 5, rel=1e-3)
    assert r.hover_throttle_pct == pytest.approx(40 + 20 * (55 - 45) / (87 - 45), abs=0.1)


def test_endurance_from_usable_energy() -> None:
    r = size(base())
    energy = 0.850 * 8.4 * 0.8
    assert r.usable_energy_wh == pytest.approx(energy, rel=1e-3)
    assert r.endurance_min == pytest.approx(energy / r.hover_power_total_w * 60, rel=1e-2)


def test_below_the_lowest_row_uses_momentum_theory_and_says_so() -> None:
    r = size(base(masses=[{"name": "everything", "mass_g": f(160)}]))  # 40 g per rotor
    assert r.hover_power_per_rotor_w == pytest.approx(9.492 * (40 / 45) ** 1.5, rel=1e-3)
    assert any("momentum theory" in x for x in r.findings)


def test_above_the_table_cannot_hover() -> None:
    r = size(base(masses=[{"name": "everything", "mass_g": f(700)}]))  # 175 g per rotor
    hover = next(c for c in r.checks if c.name == "can_hover")
    assert hover.verdict == "fail" and r.verdict == "fail"
    assert r.hover_power_per_rotor_w is None


def test_thrust_margin_scales_down_for_a_low_pack_and_never_up() -> None:
    r = size(base(min_thrust_to_weight=f(2)))
    assert r.thrust_to_weight == pytest.approx(159 * 4 / 220, abs=0.01)
    assert r.thrust_to_weight_worst == pytest.approx(159 * (7.0 / 8.4) ** 2 * 4 / 220, abs=0.01)
    high = size(
        base(
            pack={
                "nominal_voltage_v": f(11.4),
                "min_voltage_v": f(10.5),
                "capacity_mah": f(850),
                "usable_fraction": f(0.8),
            }
        )
    )
    assert high.max_thrust_per_rotor_g == 159
    assert any("conservative" in x for x in high.findings)


def test_density_correction() -> None:
    r = size(base(air_density_kg_m3=f(1.0)))
    sigma = 1.0 / 1.225
    plain = size(base())
    assert r.hover_power_per_rotor_w == pytest.approx(
        plain.hover_power_per_rotor_w / math.sqrt(sigma), rel=1e-3
    )
    assert r.max_thrust_per_rotor_g == pytest.approx(159 * sigma, rel=1e-3)


def test_requirements_pass_and_fail() -> None:
    ok = size(base(max_mass_g=f(250), min_endurance_min=f(5), min_thrust_to_weight=f(2)))
    assert ok.verdict == "pass"
    bad = size(base(max_mass_g=f(200)))
    assert bad.verdict == "fail"
    assert next(c for c in bad.checks if c.name == "all_up_mass").limit_source == SRC


def test_no_requirement_is_not_established() -> None:
    r = size(
        base(pack={"nominal_voltage_v": f(8.4), "capacity_mah": f(850), "usable_fraction": f(0.8)})
    )
    assert r.verdict == "not_established"
    assert any("No requirement" in x for x in r.findings)


def test_missing_avionics_power_never_passes_endurance() -> None:
    r = size(base(avionics_power_w=None, min_endurance_min=f(1)))
    assert next(c for c in r.checks if c.name == "hover_endurance").verdict == "not_established"
    assert "avionics_power_w" in r.unknowns


def test_peak_current_checked_only_near_the_bench_voltage() -> None:
    r = size(base())
    assert r.peak_current_a == pytest.approx(7.65 * 4 + 5 / 8.4, rel=1e-3)
    assert next(c for c in r.checks if c.name == "peak_current").verdict == "pass"
    off = size(
        base(
            pack={
                "nominal_voltage_v": f(11.4),
                "capacity_mah": f(850),
                "usable_fraction": f(0.8),
                "max_continuous_current_a": f(40),
            }
        )
    )
    assert next(c for c in off.checks if c.name == "peak_current").verdict == "not_established"


def test_battery_loop_converges_and_meets_the_endurance() -> None:
    r = size(base(min_endurance_min=f(8), battery_specific_energy_wh_per_kg=f(150)))
    assert r.converged is True
    assert 1 <= r.iterations < 20
    assert r.endurance_min is not None and r.endurance_min >= 8
    assert next(c for c in r.checks if c.name == "hover_endurance").verdict == "pass"
    assert r.capacity_mah == pytest.approx(r.battery_mass_g / 1000 * 150 / 8.4 * 1000, rel=1e-2)


def test_battery_loop_reports_an_impossible_target() -> None:
    r = size(base(min_endurance_min=f(120), battery_specific_energy_wh_per_kg=f(150)))
    assert r.converged is False
    assert any("infeasible" in x or "diverged" in x for x in r.findings)
    assert r.verdict == "fail"


def test_growth_margin_adds_mass() -> None:
    r = size(base(growth_margin_fraction=f(0.1)))
    assert (
        r.parts_mass_g == 220
        and r.growth_g == pytest.approx(22)
        and r.total_mass_g == pytest.approx(242)
    )


@pytest.mark.parametrize(
    "over",
    [
        {"rotor_count": 2},
        {"masses": [{"name": "x", "mass_g": f(0)}]},
        {"pack": {"usable_fraction": f(1.5)}},
        {"esc_efficiency": f(0)},
        {"bench": {**BENCH, "columns": ["throttle_pct", "rpm"], "rows": [[40.0, 1.0]]}},
        {
            "masses": [
                {"name": "a", "mass_g": f(1), "battery": True},
                {"name": "b", "mass_g": f(1), "battery": True},
            ]
        },
    ],
)
def test_bad_input_is_rejected(over: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        base(**over)


def test_every_figure_needs_a_source() -> None:
    with pytest.raises(ValidationError):
        base(max_mass_g={"value": 200})


async def test_adapter_serves_the_tool() -> None:
    from tool_registry.tools.multirotor.adapter import MultirotorServer

    server = MultirotorServer()
    assert "multirotor.size" in server.tool_ids
    out = await server.size(base(max_mass_g=f(250)).model_dump(mode="json"))
    assert out["total_mass_g"] == 220
