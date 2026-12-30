"""Multirotor sizing: mass budget, hover point, endurance and thrust margin (jobs 6 to 11).

Pure arithmetic over figures the caller supplies, like the aircraft and power
adapters: nothing is looked up and nothing is assumed. Every figure is a
:class:`Figure` with its source; one not given is *unknown*, and a check that
depends on it is ``not_established``.

The propulsion data is a motor **bench table** exactly as the library stores
it (``performance`` entries of kind ``motor_bench``: ``columns`` + ``rows`` at
a stated voltage, with the maker's page as source). From it:

**Hover point.** Thrust per rotor is the all-up weight over the rotor count.
Electrical power at that thrust is interpolated between the table's rows on a
power law (log-log), because rotor power grows close to thrust^1.5. Below the
lowest row the power is extrapolated by momentum theory,
``P = P1 (T / T1)^1.5``, and the result says so. Above the highest row the
drone cannot hover on this motor and propeller.

**Air density.** At a given thrust, rotor power scales as ``1 / sqrt(sigma)``
and maximum thrust as ``sigma``, where ``sigma`` is the operating density over
the bench density (momentum theory). Without both densities no correction is
made and the result says so.

**Voltage.** At a given thrust the propeller needs the same power whatever the
pack voltage, so hover power is read from the table as it stands (motor and
ESC efficiency differences between voltages are not modelled). Maximum thrust
scales close to ``(V / V_bench)^2``; it is scaled **down** for a pack voltage
below the bench voltage and never scaled up, so the margin is conservative.
Peak current is only checked when the pack voltage is within 5% of the bench
voltage.

**Endurance.** Usable energy ``capacity x nominal voltage x usable fraction``
over the hover power of all rotors plus avionics and payload. This is hover
endurance, the baseline the mission profile then reduces.

**Sizing loop.** With a pack specific energy and a required endurance, the
battery is resized until the all-up mass changes by less than 1%: mass sets
hover power, power sets the energy needed, energy sets the battery mass. A
loop whose mass runs away, or whose hover thrust passes the table's top, is
reported as infeasible rather than stopped quietly.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field, model_validator

__all__ = [
    "BenchTable",
    "Check",
    "Figure",
    "MassItem",
    "Pack",
    "SizeRequest",
    "SizeResult",
    "size",
]

#: Standard gravity (CODATA), m/s^2 -- a defined constant, not a design value.
STANDARD_GRAVITY_M_S2 = 9.80665
#: The loop has settled when the all-up mass changes by less than this fraction
#: between passes (the guide's 1%); it keeps going to TIGHT so the final
#: battery meets the endurance it was sized for, not one pass short of it.
CONVERGENCE = 0.01
TIGHT = 1e-6
#: The battery is sized for the required endurance plus this fraction, so
#: rounding never leaves it a hair under the requirement.
HEADROOM = 0.001
MAX_ITERATIONS = 200
#: Peak current is checked only this close to the bench voltage.
VOLTAGE_MATCH = 0.05
INCH_M = 0.0254

Verdict = Literal["pass", "fail", "not_established"]


class Figure(BaseModel):
    """One engineering figure and where it came from."""

    value: float
    source: str = Field(..., min_length=1, description="Datasheet, requirement, measurement")

    @model_validator(mode="after")
    def _finite(self) -> Figure:
        if not math.isfinite(self.value):
            raise ValueError("a figure must be finite")
        return self


class MassItem(BaseModel):
    name: str = Field(..., min_length=1)
    mass_g: Figure
    battery: bool = Field(
        default=False, description="True for the battery pack (resized by the loop)"
    )


class BenchTable(BaseModel):
    """A motor bench table as the library's ``motor_bench`` performance entry holds it."""

    title: str = ""
    conditions: dict[str, object] = Field(default_factory=dict, description="Needs voltage_v")
    columns: list[str]
    rows: list[list[float | None]]
    source_ref: str = Field(..., min_length=1, description="Where the table was read")

    @model_validator(mode="after")
    def _shape(self) -> BenchTable:
        if "thrust_g" not in self.columns:
            raise ValueError("bench table needs a thrust_g column")
        if "power_w" not in self.columns and not {"current_a", "voltage_v"} <= set(self.columns):
            raise ValueError("bench table needs power_w, or current_a and voltage_v")
        for row in self.rows:
            if len(row) != len(self.columns):
                raise ValueError("every bench row must have one value per column")
        return self

    def voltage(self) -> float | None:
        v = self.conditions.get("voltage_v")
        return float(v) if isinstance(v, int | float) and v > 0 else None

    def points(self) -> list[dict[str, float]]:
        """Rows with a thrust and a power, sorted by thrust."""
        out = []
        for row in self.rows:
            rec = {c: v for c, v in zip(self.columns, row, strict=True) if v is not None}
            if "power_w" not in rec and "current_a" in rec and "voltage_v" in rec:
                rec["power_w"] = rec["current_a"] * rec["voltage_v"]
            if rec.get("thrust_g", 0) > 0 and rec.get("power_w", 0) > 0:
                out.append({k: float(v) for k, v in rec.items()})
        return sorted(out, key=lambda r: r["thrust_g"])


class Pack(BaseModel):
    nominal_voltage_v: Figure | None = None
    min_voltage_v: Figure | None = Field(
        default=None, description="Voltage at the end of usable charge"
    )
    capacity_mah: Figure | None = None
    usable_fraction: Figure | None = Field(
        default=None, description="Fraction of capacity used, (0, 1]"
    )
    max_continuous_current_a: Figure | None = None


class SizeRequest(BaseModel):
    rotor_count: int = Field(..., ge=3, le=16)
    masses: list[MassItem] = Field(..., min_length=1, description="Every part, with its source")
    growth_margin_fraction: Figure | None = Field(
        default=None, description="Mass growth allowance added to the parts, e.g. 0.1"
    )
    bench: BenchTable
    prop_diameter_in: Figure | None = Field(
        default=None, description="For disk loading and the momentum check"
    )
    pack: Pack = Field(default_factory=Pack)
    avionics_power_w: Figure | None = None
    payload_power_w: Figure | None = None
    esc_efficiency: Figure | None = Field(
        default=None, description="Only if the bench measured power after the ESC"
    )
    air_density_kg_m3: Figure | None = Field(default=None, description="Operating density")
    bench_air_density_kg_m3: Figure | None = Field(
        default=None, description="Density during the bench test"
    )
    reserve_fraction: Figure | None = Field(
        default=None, description="Energy kept in reserve, e.g. 0.2"
    )
    max_mass_g: Figure | None = Field(default=None, description="Requirement")
    min_endurance_min: Figure | None = Field(default=None, description="Requirement, hover minutes")
    min_thrust_to_weight: Figure | None = Field(
        default=None, description="Requirement or design rule"
    )
    max_hover_throttle_pct: Figure | None = Field(default=None, description="Design rule")
    battery_specific_energy_wh_per_kg: Figure | None = Field(
        default=None,
        description="Pack-level specific energy; with min_endurance_min, resizes the battery",
    )

    @model_validator(mode="after")
    def _ranges(self) -> SizeRequest:
        for item in self.masses:
            if item.mass_g.value <= 0:
                raise ValueError(f"mass of {item.name} must be positive")
        if sum(1 for m in self.masses if m.battery) > 1:
            raise ValueError("mark at most one mass item as the battery")
        for name in (
            "prop_diameter_in",
            "air_density_kg_m3",
            "bench_air_density_kg_m3",
            "battery_specific_energy_wh_per_kg",
        ):
            fig = getattr(self, name)
            if fig is not None and fig.value <= 0:
                raise ValueError(f"{name} must be positive")
        for name in ("avionics_power_w", "payload_power_w"):
            fig = getattr(self, name)
            if fig is not None and fig.value < 0:
                raise ValueError(f"{name} cannot be negative")
        for name in (
            "nominal_voltage_v",
            "min_voltage_v",
            "capacity_mah",
            "max_continuous_current_a",
        ):
            fig = getattr(self.pack, name)
            if fig is not None and fig.value <= 0:
                raise ValueError(f"pack.{name} must be positive")
        if self.pack.usable_fraction is not None and not 0 < self.pack.usable_fraction.value <= 1:
            raise ValueError("pack.usable_fraction must be in (0, 1]")
        for name in ("growth_margin_fraction", "reserve_fraction"):
            fig = getattr(self, name)
            if fig is not None and not 0 <= fig.value < 1:
                raise ValueError(f"{name} must be in [0, 1)")
        if self.esc_efficiency is not None and not 0 < self.esc_efficiency.value <= 1:
            raise ValueError("esc_efficiency must be in (0, 1]")
        return self


class Check(BaseModel):
    name: str
    value: float | None
    limit: float | None
    unit: str
    verdict: Verdict
    limit_source: str | None = None
    note: str = ""


class SizeResult(BaseModel):
    verdict: Verdict
    total_mass_g: float
    parts_mass_g: float
    growth_g: float
    battery_mass_g: float | None = None
    hover_thrust_per_rotor_g: float
    hover_power_per_rotor_w: float | None = None
    hover_power_total_w: float | None = Field(
        default=None, description="Rotors plus avionics and payload"
    )
    hover_throttle_pct: float | None = None
    ideal_power_per_rotor_w: float | None = Field(
        default=None, description="Momentum theory, for comparison"
    )
    overall_efficiency: float | None = Field(
        default=None, description="Ideal over electrical hover power"
    )
    disk_loading_n_m2: float | None = None
    max_thrust_per_rotor_g: float | None = None
    thrust_to_weight: float | None = None
    thrust_to_weight_worst: float | None = Field(
        default=None, description="At minimum pack voltage"
    )
    usable_energy_wh: float | None = None
    endurance_min: float | None = None
    endurance_to_reserve_min: float | None = None
    peak_current_a: float | None = None
    capacity_mah: float | None = None
    iterations: int = 0
    converged: bool | None = None
    checks: list[Check] = Field(default_factory=list)
    unknowns: list[str] = Field(default_factory=list)
    findings: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)


def _power_at(points: list[dict[str, float]], thrust: float) -> tuple[float | None, str]:
    """Electrical power at ``thrust`` from the table; ('', 'below' or 'above') says how."""
    lo, hi = points[0], points[-1]
    if thrust > hi["thrust_g"]:
        return None, "above"
    if thrust < lo["thrust_g"]:
        return lo["power_w"] * (thrust / lo["thrust_g"]) ** 1.5, "below"
    for a, b in zip(points, points[1:], strict=False):
        if a["thrust_g"] <= thrust <= b["thrust_g"]:
            if b["thrust_g"] == a["thrust_g"]:
                return a["power_w"], ""
            k = math.log(b["power_w"] / a["power_w"]) / math.log(b["thrust_g"] / a["thrust_g"])
            return a["power_w"] * (thrust / a["thrust_g"]) ** k, ""
    return lo["power_w"], ""


def _throttle_at(points: list[dict[str, float]], thrust: float) -> float | None:
    rows = [p for p in points if "throttle_pct" in p]
    if not rows:
        return None
    if thrust <= rows[0]["thrust_g"]:
        return rows[0]["throttle_pct"] * math.sqrt(thrust / rows[0]["thrust_g"])
    for a, b in zip(rows, rows[1:], strict=False):
        if a["thrust_g"] <= thrust <= b["thrust_g"]:
            f = (thrust - a["thrust_g"]) / (b["thrust_g"] - a["thrust_g"])
            return a["throttle_pct"] + f * (b["throttle_pct"] - a["throttle_pct"])
    return None


def _check(
    name: str, value: float | None, limit: Figure | None, unit: str, *, at_most: bool
) -> Check:
    if limit is None:
        return Check(
            name=name,
            value=value,
            limit=None,
            unit=unit,
            verdict="not_established",
            note="no limit given",
        )
    if value is None:
        return Check(
            name=name,
            value=None,
            limit=limit.value,
            unit=unit,
            verdict="not_established",
            limit_source=limit.source,
            note="value could not be worked out",
        )
    ok = value <= limit.value if at_most else value >= limit.value
    return Check(
        name=name,
        value=round(value, 3),
        limit=limit.value,
        unit=unit,
        verdict="pass" if ok else "fail",
        limit_source=limit.source,
    )


@dataclass(frozen=True)
class _Eval:
    parts: float
    growth: float
    total: float
    t_hover: float
    p_rotor: float | None
    how: str


def _evaluate(
    req: SizeRequest, battery_g: float | None, points: list[dict[str, float]], sigma: float | None
) -> _Eval:
    """Mass and hover point for one battery mass (``None`` keeps the listed battery)."""
    parts = sum(m.mass_g.value for m in req.masses if not (m.battery and battery_g is not None))
    if battery_g is not None:
        parts += battery_g
    growth = parts * (req.growth_margin_fraction.value if req.growth_margin_fraction else 0.0)
    total = parts + growth
    t_hover = total / req.rotor_count
    if sigma is not None and t_hover > points[-1]["thrust_g"] * sigma:
        return _Eval(parts, growth, total, t_hover, None, "above")
    p, how = _power_at(points, t_hover)
    if p is not None:
        if sigma is not None:
            p = p / math.sqrt(sigma)
        if req.esc_efficiency is not None:
            p = p / req.esc_efficiency.value
    return _Eval(parts, growth, total, t_hover, p, how)


def size(req: SizeRequest) -> SizeResult:
    points = req.bench.points()
    if not points:
        raise ValueError("bench table has no row with both thrust and power")
    findings: list[str] = []
    assumptions: list[str] = [
        f"Propulsion from the bench table '{req.bench.title or 'untitled'}' "
        f"({req.bench.source_ref}).",
        "Hover power at a given thrust is taken from the table whatever the pack voltage; motor "
        "and ESC efficiency differences between voltages are not modelled.",
    ]
    if req.esc_efficiency is None:
        assumptions.append("Bench power is taken as measured at the battery side of the ESC.")
    unknowns: list[str] = []
    sigma: float | None = None
    if req.air_density_kg_m3 and req.bench_air_density_kg_m3:
        sigma = req.air_density_kg_m3.value / req.bench_air_density_kg_m3.value
    else:
        findings.append(
            "No density correction: give both air_density_kg_m3 and bench_air_density_kg_m3."
        )

    # -- the sizing loop (only when the battery is to be resized) --------------
    battery_item = next((m for m in req.masses if m.battery), None)
    battery_g: float | None = None
    iterations, converged = 0, None
    pack, energy_wh = req.pack, None
    capacity = pack.capacity_mah.value if pack.capacity_mah else None
    solve = req.battery_specific_energy_wh_per_kg and req.min_endurance_min
    if solve:
        if pack.nominal_voltage_v is None or pack.usable_fraction is None or battery_item is None:
            findings.append(
                "Battery not resized: needs pack.nominal_voltage_v, pack.usable_fraction and "
                "a mass item marked battery."
            )
            solve = None
    if solve:
        assert req.battery_specific_energy_wh_per_kg and req.min_endurance_min and battery_item
        assert pack.nominal_voltage_v and pack.usable_fraction
        battery_g = battery_item.mass_g.value
        converged = False
        prev_total = None
        settled_at = None
        for iterations in range(1, MAX_ITERATIONS + 1):
            ev = _evaluate(req, battery_g, points, sigma)
            p_rotor = ev.p_rotor
            if p_rotor is None:
                findings.append(
                    f"Sizing loop infeasible at pass {iterations}: hover thrust passed the "
                    "top of the bench table as the battery grew."
                )
                break
            loop_power = p_rotor * req.rotor_count + _aux(req)
            reserve = req.reserve_fraction.value if req.reserve_fraction else 0.0
            target_min = req.min_endurance_min.value * (1 + HEADROOM)
            needed_wh = loop_power * target_min / 60 / (pack.usable_fraction.value * (1 - reserve))
            battery_g = needed_wh / req.battery_specific_energy_wh_per_kg.value * 1000
            total = ev.total
            if prev_total is not None:
                change = abs(total - prev_total) / prev_total
                if settled_at is None and change < CONVERGENCE:
                    settled_at = iterations
                if change < TIGHT:
                    converged = True
                    break
            if total > 20 * sum(m.mass_g.value for m in req.masses):
                findings.append(
                    "Sizing loop diverged: the battery mass runs away; the endurance target "
                    "cannot be met with this propulsion."
                )
                break
            prev_total = total
        if converged and settled_at is not None:
            iterations = settled_at
        # battery energy in Wh = mass in kg x Wh/kg; capacity in mAh = Wh / V x 1000
        capacity = (
            battery_g
            / 1000
            * req.battery_specific_energy_wh_per_kg.value
            / pack.nominal_voltage_v.value
            * 1000
        )
        assumptions.append(
            f"Battery resized from {req.battery_specific_energy_wh_per_kg.value} Wh/kg "
            f"({req.battery_specific_energy_wh_per_kg.source})."
        )

    ev = _evaluate(req, battery_g, points, sigma)
    total, t_hover, p_rotor = ev.total, ev.t_hover, ev.p_rotor
    if ev.how == "below":
        findings.append(
            f"Hover thrust {t_hover:.1f} g is below the table's lowest row "
            f"({points[0]['thrust_g']:.0f} g); power extrapolated by momentum theory "
            "(P proportional to T^1.5)."
        )
    elif ev.how == "above":
        findings.append(
            f"Hover thrust {t_hover:.1f} g is above the table's highest row "
            f"({points[-1]['thrust_g']:.0f} g): this motor and propeller cannot hover the drone."
        )

    p_rotor_f = float(p_rotor) if p_rotor is not None else None
    p_total = p_rotor_f * req.rotor_count + _aux(req) if p_rotor_f is not None else None
    if req.avionics_power_w is None:
        unknowns.append("avionics_power_w")
        findings.append(
            "Avionics power not given: endurance counts rotor power only and is optimistic."
        )

    # -- momentum theory cross-check -------------------------------------------
    ideal = disk = eff = None
    if req.prop_diameter_in:
        area = math.pi * (req.prop_diameter_in.value * INCH_M / 2) ** 2
        thrust_n = t_hover / 1000 * STANDARD_GRAVITY_M_S2
        disk = thrust_n / area
        rho = req.air_density_kg_m3.value if req.air_density_kg_m3 else None
        if rho:
            ideal = thrust_n**1.5 / math.sqrt(2 * rho * area)
            if p_rotor_f:
                eff = ideal / p_rotor_f
                if not 0.2 <= eff <= 0.8:
                    findings.append(
                        f"Overall hover efficiency {eff:.2f} is outside the usual 0.2 to 0.8: "
                        "check the bench table and propeller diameter."
                    )
        else:
            unknowns.append("air_density_kg_m3")
    else:
        unknowns.append("prop_diameter_in")

    # -- thrust margin -----------------------------------------------------------
    v_bench = req.bench.voltage()
    t_max = points[-1]["thrust_g"] * (sigma if sigma else 1.0)
    t_max_nom = t_max
    if pack.nominal_voltage_v and v_bench and pack.nominal_voltage_v.value < v_bench:
        t_max_nom = t_max * (pack.nominal_voltage_v.value / v_bench) ** 2
    elif pack.nominal_voltage_v and v_bench and pack.nominal_voltage_v.value > v_bench:
        findings.append(
            f"Pack nominal {pack.nominal_voltage_v.value} V is above the bench {v_bench} V: "
            "maximum thrust is taken at bench voltage (conservative)."
        )
    tw = t_max_nom * req.rotor_count / total
    tw_worst = None
    if pack.min_voltage_v and v_bench:
        scale = min(1.0, (pack.min_voltage_v.value / v_bench) ** 2)
        tw_worst = t_max * scale * req.rotor_count / total
    else:
        unknowns.append("pack.min_voltage_v" if not pack.min_voltage_v else "bench voltage_v")
    if v_bench is None:
        findings.append("Bench table states no voltage_v: thrust margin is not voltage-corrected.")
    assumptions.append(
        "Maximum thrust scales as (V / V_bench)^2 and is never scaled above the bench value."
    )

    # -- endurance ------------------------------------------------------------------
    endurance = to_reserve = None
    if capacity and pack.nominal_voltage_v and pack.usable_fraction:
        energy_wh = capacity / 1000 * pack.nominal_voltage_v.value * pack.usable_fraction.value
        p_for_endurance = (
            p_total
            if p_total is not None
            else (p_rotor_f * req.rotor_count if p_rotor_f is not None else None)
        )
        if p_for_endurance:
            endurance = energy_wh / p_for_endurance * 60
            if req.reserve_fraction:
                to_reserve = endurance * (1 - req.reserve_fraction.value)
    else:
        for name in ("capacity_mah", "nominal_voltage_v", "usable_fraction"):
            if getattr(pack, name) is None and not (name == "capacity_mah" and capacity):
                unknowns.append(f"pack.{name}")

    # -- peak current -----------------------------------------------------------------
    peak = None
    i_max = points[-1].get("current_a")
    if i_max is not None and pack.nominal_voltage_v and v_bench:
        if abs(pack.nominal_voltage_v.value - v_bench) / v_bench <= VOLTAGE_MATCH:
            peak = i_max * req.rotor_count + (_aux(req) / pack.nominal_voltage_v.value)
        else:
            est = i_max * (pack.nominal_voltage_v.value / v_bench) ** 2 * req.rotor_count
            findings.append(
                f"Peak current not checked: pack voltage differs from the bench by more than "
                f"5%. Scaling the bench current as V^2 suggests about {est:.0f} A, an estimate "
                "only."
            )

    # -- checks -------------------------------------------------------------------------
    checks = [
        Check(
            name="can_hover",
            value=round(t_hover, 2),
            limit=round(points[-1]["thrust_g"], 2),
            unit="g per rotor",
            verdict="fail" if p_rotor is None else "pass",
            limit_source=req.bench.source_ref,
            note="hover thrust against the bench table's maximum",
        ),
        _check("all_up_mass", total, req.max_mass_g, "g", at_most=True),
        _check(
            "hover_endurance",
            to_reserve if to_reserve is not None else endurance,
            req.min_endurance_min,
            "min",
            at_most=False,
        ),
        _check(
            "thrust_to_weight",
            tw_worst if tw_worst is not None else tw,
            req.min_thrust_to_weight,
            "",
            at_most=False,
        ),
    ]
    throttle = _throttle_at(points, t_hover)
    if req.max_hover_throttle_pct is not None:
        checks.append(
            _check("hover_throttle", throttle, req.max_hover_throttle_pct, "%", at_most=True)
        )
    if pack.max_continuous_current_a is not None:
        checks.append(
            _check("peak_current", peak, pack.max_continuous_current_a, "A", at_most=True)
        )
    if req.avionics_power_w is None:
        for c in checks:
            if c.name == "hover_endurance" and c.verdict == "pass":
                c.verdict = "not_established"
                c.note = "avionics power not given; rotor power only"
    requirement_checks = [c for c in checks if c.name != "can_hover" and c.note != "no limit given"]
    if any(c.verdict == "fail" for c in checks):
        verdict: Verdict = "fail"
    elif not requirement_checks:
        verdict = "not_established"
        findings.append(
            "No requirement given to check against (max_mass_g, min_endurance_min, "
            "min_thrust_to_weight)."
        )
    elif any(c.verdict == "not_established" for c in requirement_checks):
        verdict = "not_established"
    else:
        verdict = "pass"

    return SizeResult(
        verdict=verdict,
        total_mass_g=round(total, 2),
        parts_mass_g=round(ev.parts, 2),
        growth_g=round(ev.growth, 2),
        battery_mass_g=round(battery_g, 2)
        if battery_g is not None
        else (battery_item.mass_g.value if battery_item else None),
        hover_thrust_per_rotor_g=round(t_hover, 2),
        hover_power_per_rotor_w=_r(p_rotor_f),
        hover_power_total_w=_r(p_total),
        hover_throttle_pct=_r(throttle, 1),
        ideal_power_per_rotor_w=_r(ideal),
        overall_efficiency=_r(eff, 3),
        disk_loading_n_m2=_r(disk, 1),
        max_thrust_per_rotor_g=_r(t_max_nom, 1),
        thrust_to_weight=_r(tw, 2),
        thrust_to_weight_worst=_r(tw_worst, 2),
        usable_energy_wh=_r(energy_wh),
        endurance_min=_r(endurance, 1),
        endurance_to_reserve_min=_r(to_reserve, 1),
        peak_current_a=_r(peak, 1),
        capacity_mah=_r(capacity, 0),
        iterations=iterations,
        converged=converged,
        checks=checks,
        unknowns=sorted(set(unknowns)),
        findings=findings,
        assumptions=assumptions,
    )


def _aux(req: SizeRequest) -> float:
    return (req.avionics_power_w.value if req.avionics_power_w else 0.0) + (
        req.payload_power_w.value if req.payload_power_w else 0.0
    )


def _r(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(value, digits)
