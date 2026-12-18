"""A component's performance tables, each as its source printed it (FORGE-936, 2026-12-18).

A spec is one figure. Some of what a part does is a table: a motor's bench test (thrust,
current and power against throttle, for one prop at one voltage), a propeller's thrust and
power coefficients against rpm and advance ratio, a battery's voltage against the charge
drawn at a given current. Sizing, power budgets, thermal checks and simulation all read
these, so they are kept as data rather than as text in the notes.

Each table carries its source like every value in the library, and says how its figures
were read: as printed, read from a table image, read off a plotted curve, or computed by
the source (a maker's calculated performance file is not a measurement). Nothing worked
out from a table is stored here: ``derived`` computes fitted values when they are read.

Layer: stdlib only, plus the catalog's own errors and source rules.
"""

from __future__ import annotations

from typing import Any

from twin_core.library.catalog import CatalogError, _source

__all__ = [
    "PERFORMANCE_KINDS",
    "PERFORMANCE_READINGS",
    "MAX_TABLES",
    "MAX_ROWS",
    "MAX_POINTS",
    "parse_performance",
]

#: The tables a part may carry, and the columns each may use, in their order.
PERFORMANCE_KINDS: dict[str, tuple[str, ...]] = {
    "motor_bench": (
        "throttle_pct",
        "voltage_v",
        "thrust_g",
        "current_a",
        "power_w",
        "rpm",
        "torque_nm",
        "efficiency_g_per_w",
        "temp_c",
    ),
    "prop_coefficients": (
        "rpm",
        "advance_ratio_j",
        "ct",
        "cp",
        "eta",
        "thrust_n",
        "torque_nm",
    ),
    "battery_discharge": (
        "current_a",
        "c_rate",
        "capacity_mah",
        "capacity_pct",
        "voltage_v",
        "temp_c",
    ),
}
#: How a table's figures were read from its source.
PERFORMANCE_READINGS: tuple[str, ...] = (
    "as_printed",
    "read_from_image",
    "read_off_plot",
    "computed_by_source",
)
#: Columns whose values may be below zero: a temperature; and what a propeller does past
#: its working range, where a windmilling prop prints negative Ct, Cp, efficiency, thrust
#: and torque, and some makers print torque with its sign.
_SIGNED = frozenset({"temp_c", "ct", "cp", "eta", "thrust_n", "torque_nm"})
_ZERO_OK = frozenset(
    {
        "throttle_pct",
        "advance_ratio_j",
        "thrust_g",
        "thrust_n",
        "rpm",
        "torque_nm",
        "efficiency_g_per_w",
        "eta",
        "ct",
        "cp",
        "capacity_mah",
        "capacity_pct",
        "power_w",
        "current_a",
        "c_rate",
    }
)
MAX_TABLES = 64
MAX_ROWS = 600
MAX_POINTS = 6000
_MAX_CONDITIONS = 12


def _cell(where: str, column: str, value: Any) -> float | None:
    if value is None or value == "":
        return None
    ok = isinstance(value, int | float) and not isinstance(value, bool)
    if not ok or value != value or value in (float("inf"), float("-inf")):
        raise CatalogError(f"{where}: {column} must be a number or empty")
    if column not in _SIGNED and (value < 0 or (value == 0 and column not in _ZERO_OK)):
        raise CatalogError(f"{where}: {column} must not be negative")
    return float(value)


def _conditions(where: str, raw: Any) -> dict[str, Any]:
    if raw in (None, {}):
        return {}
    if not isinstance(raw, dict) or len(raw) > _MAX_CONDITIONS:
        raise CatalogError(
            f"{where}: conditions must be an object of at most {_MAX_CONDITIONS} entries"
        )
    out: dict[str, Any] = {}
    for key, value in raw.items():
        name = str(key).strip()
        if not name or len(name) > 40:
            raise CatalogError(f"{where}: a condition needs a short name")
        if isinstance(value, bool) or not isinstance(value, str | int | float):
            raise CatalogError(f"{where}: condition {name} must be text or a number")
        out[name] = value.strip()[:120] if isinstance(value, str) else float(value)
    return out


def parse_performance(raw: Any) -> list[dict[str, Any]]:
    """Performance tables: ``[{kind, title, conditions, columns, rows, reading, source_kind,
    source_ref, notes}]``. Refused whole if any table breaks a rule."""
    if raw in (None, []):
        return []
    if not isinstance(raw, list):
        raise CatalogError("performance must be a list of tables")
    if len(raw) > MAX_TABLES:
        raise CatalogError(f"at most {MAX_TABLES} performance tables")
    out: list[dict[str, Any]] = []
    points = 0
    for i, item in enumerate(raw, start=1):
        where = f"performance table {i}"
        if not isinstance(item, dict):
            raise CatalogError(f"{where} must be an object")
        kind = str(item.get("kind") or "").strip()
        allowed = PERFORMANCE_KINDS.get(kind)
        if allowed is None:
            raise CatalogError(f"{where}: kind must be one of {', '.join(PERFORMANCE_KINDS)}")
        columns = item.get("columns")
        if not isinstance(columns, list) or not columns:
            raise CatalogError(f"{where}: columns must name the table's columns")
        columns = [str(c).strip() for c in columns]
        unknown = [c for c in columns if c not in allowed]
        if unknown or len(set(columns)) != len(columns):
            raise CatalogError(
                f"{where}: a {kind} table's columns are some of {', '.join(allowed)}, each once"
            )
        rows = item.get("rows")
        if not isinstance(rows, list) or not rows:
            raise CatalogError(f"{where}: rows must be a list of rows")
        if len(rows) > MAX_ROWS:
            raise CatalogError(f"{where}: at most {MAX_ROWS} rows")
        parsed_rows = []
        for j, row in enumerate(rows, start=1):
            if not isinstance(row, list) or len(row) != len(columns):
                raise CatalogError(f"{where} row {j}: give one value per column ({len(columns)})")
            cells = [_cell(f"{where} row {j}", c, v) for c, v in zip(columns, row, strict=True)]
            if all(v is None for v in cells):
                raise CatalogError(f"{where} row {j} is empty")
            parsed_rows.append(cells)
        points += len(parsed_rows)
        if points > MAX_POINTS:
            raise CatalogError(f"at most {MAX_POINTS} rows across a part's performance tables")
        reading = str(item.get("reading") or "as_printed").strip()
        if reading not in PERFORMANCE_READINGS:
            raise CatalogError(f"{where}: reading must be one of {', '.join(PERFORMANCE_READINGS)}")
        # Only the source fields: a table's own "kind" is not its source's kind.
        source_kind, source_ref = _source(
            where,
            {k: item.get(k) for k in ("source", "source_kind", "source_ref", "ref") if k in item},
        )
        out.append(
            {
                "kind": kind,
                "title": str(item.get("title") or "").strip()[:160],
                "conditions": _conditions(where, item.get("conditions")),
                "columns": columns,
                "rows": parsed_rows,
                "reading": reading,
                "source_kind": source_kind,
                "source_ref": source_ref,
                "needs_review": source_kind == "assumption",
                "notes": str(item.get("notes") or "").strip()[:600],
            }
        )
    return out
