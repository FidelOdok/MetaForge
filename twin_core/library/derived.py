"""Values worked out from a component's printed figures, when they are read (FORGE-936).

Nothing here is stored: each call recomputes from the entry's specs and performance
tables, so a corrected table corrects every value at once and a derived figure can never
pass for a printed one. Every value says how it was worked out (``formula``), from what
(``inputs``: the spec or the table it used) and, for a fit, how well the data follows it
(``r2``, ``points``). Any analysis may read them: sizing, power and thermal budgets,
estimator tuning, or a simulator's motor model, which is only one way to use them.

Layer: stdlib only.
"""

from __future__ import annotations

import math
from typing import Any

__all__ = ["derived_properties"]

G_TO_N = 9.80665e-3
RPM_TO_RAD_S = 2 * math.pi / 60


def _spec(entry: dict[str, Any], key: str) -> float | None:
    item = (entry.get("specs") or {}).get(key)
    if isinstance(item, dict) and isinstance(item.get("value"), int | float):
        return float(item["value"])
    return None


def _col(table: dict[str, Any], name: str) -> list[float | None]:
    cols = table.get("columns") or []
    if name not in cols:
        return [None] * len(table.get("rows") or [])
    i = cols.index(name)
    return [row[i] if i < len(row) else None for row in table.get("rows") or []]


def _fit_origin(xs: list[float], ys: list[float]) -> tuple[float, float]:
    """y = k x through the origin, least squares; returns (k, r2)."""
    k = sum(x * y for x, y in zip(xs, ys, strict=True)) / sum(x * x for x in xs)
    mean = sum(ys) / len(ys)
    ss_res = sum((y - k * x) ** 2 for x, y in zip(xs, ys, strict=True))
    ss_tot = sum((y - mean) ** 2 for y in ys) or 1.0
    return k, 1 - ss_res / ss_tot


def _table_ref(index: int, table: dict[str, Any]) -> dict[str, Any]:
    return {
        "table": index,
        "title": table.get("title", ""),
        "conditions": table.get("conditions", {}),
        "source_kind": table.get("source_kind", ""),
        "source_ref": table.get("source_ref", ""),
        "reading": table.get("reading", ""),
    }


def _motor(entry: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    kv = _spec(entry, "kv_rpm_per_v")
    if kv:
        out.append(
            {
                "name": "torque_constant",
                "value": 60 / (2 * math.pi * kv),
                "unit": "N m/A",
                "formula": "Kt = 60 / (2 pi KV), the ideal BLDC relation",
                "inputs": {"spec": "kv_rpm_per_v", "value": kv},
            }
        )
    for i, table in enumerate(entry.get("performance") or []):
        if table.get("kind") != "motor_bench":
            continue
        thrust, rpm, torque = _col(table, "thrust_g"), _col(table, "rpm"), _col(table, "torque_nm")
        pts = [
            (t * G_TO_N, r * RPM_TO_RAD_S, q)
            for t, r, q in zip(thrust, rpm, torque, strict=True)
            if t is not None and r
        ]
        if len(pts) < 3:
            continue
        ref = _table_ref(i, table)
        kf, r2 = _fit_origin([w * w for _, w, _ in pts], [t for t, _, _ in pts])
        out.append(
            {
                "name": "thrust_coefficient_kf",
                "value": kf,
                "unit": "N/(rad/s)^2",
                "formula": "thrust = kf * omega^2, least squares through the origin",
                "points": len(pts),
                "r2": r2,
                "inputs": ref,
            }
        )
        out.append(
            {
                "name": "max_rotor_speed",
                "value": max(w for _, w, _ in pts),
                "unit": "rad/s",
                "formula": "highest printed rpm in the table, in rad/s",
                "points": len(pts),
                "inputs": ref,
            }
        )
        tq = [(t, q) for t, _, q in pts if q]
        if len(tq) >= 3:
            km, r2m = _fit_origin([t for t, _ in tq], [q for _, q in tq])
            out.append(
                {
                    "name": "moment_coefficient_km",
                    "value": km,
                    "unit": "m",
                    "formula": "torque = km * thrust, least squares through the origin",
                    "points": len(tq),
                    "r2": r2m,
                    "inputs": ref,
                }
            )
    return out


def _prop(entry: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for i, table in enumerate(entry.get("performance") or []):
        if table.get("kind") != "prop_coefficients":
            continue
        j, ct, cp = _col(table, "advance_ratio_j"), _col(table, "ct"), _col(table, "cp")
        static = [(t, p) for jj, t, p in zip(j, ct, cp, strict=True) if not jj and t is not None]
        if not static:
            continue
        ref = _table_ref(i, table)
        cts = [t for t, _ in static]
        out.append(
            {
                "name": "static_thrust_coefficient_ct0",
                "value": sum(cts) / len(cts),
                "unit": "",
                "formula": "mean of the printed Ct at advance ratio 0",
                "points": len(cts),
                "range": [min(cts), max(cts)],
                "inputs": ref,
            }
        )
        cps = [p for _, p in static if p is not None]
        if cps:
            out.append(
                {
                    "name": "static_power_coefficient_cp0",
                    "value": sum(cps) / len(cps),
                    "unit": "",
                    "formula": "mean of the printed Cp at advance ratio 0",
                    "points": len(cps),
                    "range": [min(cps), max(cps)],
                    "inputs": ref,
                }
            )
    return out


def derived_properties(entry: dict[str, Any]) -> dict[str, Any]:
    """The values worked out from a component entry (as ``get_entry`` returns it)."""
    values = _motor(entry) + _prop(entry)
    return {
        "ref": entry.get("name", ""),
        "family": entry.get("family", ""),
        "derived": values,
        "note": (
            "Worked out here from the part's printed specs and performance tables when read; "
            "not stored and not printed by the maker. A fit holds for the prop, voltage and "
            "conditions of the table it came from."
        ),
    }
