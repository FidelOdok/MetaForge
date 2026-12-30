"""How well the library covers a design scope (``data/scopes/*.json``).

A scope bounds a part catalogue by the products being designed: an envelope,
per-family ranges derived from it, inclusion rules and the fields the design
tools need. :func:`coverage` reads library component entries against one and
says, per family, how many parts match, how many are in range, how many are
complete enough for the tools, and what is missing. It reads; it never edits
the library and never guesses a value.

A spec a part does not state never puts it out of range: the part counts as
in scope but incomplete, so a gap shows as a gap instead of disappearing.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import structlog

from observability.tracing import get_tracer

__all__ = ["SCOPES_DIR", "buyable", "classify", "coverage", "load_scope", "render_markdown"]

logger = structlog.get_logger(__name__)
tracer = get_tracer("twin_core.library.scope_coverage")

SCOPES_DIR = Path(__file__).parent / "data" / "scopes"
_TITLE_CLASS = re.compile(r"\(([a-z0-9 _/-]+)\)\s*$")


def load_scope(name: str, root: Path = SCOPES_DIR) -> dict[str, Any]:
    """Read a scope file by name (``small_multirotor``) and check its shape."""
    path = root / f"{name}.json"
    scope: dict[str, Any] = json.loads(path.read_text("utf-8"))
    for key in ("scope", "version", "envelope", "inclusion", "families"):
        if key not in scope:
            raise ValueError(f"{path.name}: missing {key!r}")
    for fam, spec in scope["families"].items():
        if "match" not in spec or "required" not in spec:
            raise ValueError(f"{path.name}: family {fam!r} needs match and required")
        for field, bounds in spec.get("ranges", {}).items():
            if not (isinstance(bounds, list) and len(bounds) == 2 and bounds[0] <= bounds[1]):
                raise ValueError(f"{path.name}: {fam}.{field} must be [min, max]")
    return scope


def _title_class(entry: dict[str, Any]) -> str | None:
    match = _TITLE_CLASS.search(str(entry.get("title", "")).lower())
    return match.group(1) if match else None


def classify(scope: dict[str, Any], entry: dict[str, Any]) -> str | None:
    """The scope family an entry belongs to, or ``None``."""
    cls = _title_class(entry)
    for fam, spec in scope["families"].items():
        match = spec["match"]
        if entry.get("family") == match.get("family") and cls in match.get("title_class", []):
            return fam
    return None


def _spec_value(entry: dict[str, Any], key: str) -> float | None:
    raw = (entry.get("specs") or {}).get(key)
    value = raw.get("value") if isinstance(raw, dict) else raw
    return float(value) if isinstance(value, int | float) else None


def _range_state(spec: dict[str, Any], entry: dict[str, Any]) -> tuple[str, list[str]]:
    """``in``, ``out`` or ``unknown``, with the fields that put it out of range."""
    out: list[str] = []
    unknown = False
    for field, (lo, hi) in spec.get("ranges", {}).items():
        value = _spec_value(entry, field)
        if value is None:
            unknown = True
        elif not lo <= value <= hi:
            out.append(field)
    title = str(entry.get("title", ""))
    stator = spec.get("stator_from_title")
    if stator:
        m = re.search(stator["pattern"], title, re.IGNORECASE)
        if m is None:
            unknown = True
        else:
            width, height = int(m.group(1)), int(m.group(2))
            if not stator["width_mm"][0] <= width <= stator["width_mm"][1]:
                out.append("stator_width")
            if not stator["height_mm"][0] <= height <= stator["height_mm"][1]:
                out.append("stator_height")
    prop = spec.get("prop_from_title")
    if prop:
        m = re.search(prop["pattern"], title, re.IGNORECASE)
        if m is None:
            unknown = True
        elif not prop["inches"][0] <= float(m.group(1)) <= prop["inches"][1]:
            out.append("prop_inches")
    if out:
        return "out", out
    return ("unknown" if unknown else "in"), out


def _suspect(spec: dict[str, Any], entry: dict[str, Any]) -> str | None:
    """Why a stated value cannot be right, or ``None``.

    Only physical impossibilities, never preferences: a suspect part's values
    are probably a reading error and need checking at the source.
    """
    band = spec.get("plausibility", {}).get("mass_kg_per_outer_diameter_mm_cubed")
    mass, dia = _spec_value(entry, "mass_kg"), _spec_value(entry, "outer_diameter_mm")
    if band and mass and dia:
        ratio = mass / dia**3
        if not band[0] <= ratio <= band[1]:
            return (
                f"mass {mass} kg is implausible for a {dia} mm diameter (ratio {ratio:.1e} kg/mm^3)"
            )
    return None


def _missing(spec: dict[str, Any], entry: dict[str, Any]) -> list[str]:
    required = spec["required"]
    missing = [f for f in required.get("specs", []) if _spec_value(entry, f) is None]
    kinds = {p.get("kind") for p in entry.get("performance") or [] if isinstance(p, dict)}
    missing += [f"performance:{k}" for k in required.get("performance", []) if k not in kinds]
    return missing


def _has_product_page(entry: dict[str, Any]) -> bool:
    raw = entry.get("datasheet")
    url = raw.get("url") if isinstance(raw, dict) else raw
    return bool(str(url or "").strip())


def _lifecycle(entry: dict[str, Any]) -> str:
    raw = entry.get("lifecycle")
    status = raw.get("status") if isinstance(raw, dict) else raw
    return str(status) if status else "unknown"


#: Offer states that mean the part can be ordered now.
_ORDERABLE = {"in_stock", "limited", "preorder", "backorder"}


def buyable(entry: dict[str, Any], *, today: date, within_days: int) -> bool:
    """A supplier offer read within ``within_days`` that can be ordered now."""
    for row in entry.get("suppliers") or []:
        offer = row.get("offer") if isinstance(row, dict) else None
        if not isinstance(offer, dict):
            continue
        try:
            read = date.fromisoformat(str(offer.get("read_on", "")))
        except ValueError:
            continue
        if (today - read).days > within_days or read > today:
            continue
        stock = offer.get("stock")
        if offer.get("availability") in _ORDERABLE or (isinstance(stock, int) and stock > 0):
            return True
    return False


def _maker(entry: dict[str, Any]) -> str:
    return str(entry.get("manufacturer") or "").strip()


def coverage(
    scope: dict[str, Any], entries: list[dict[str, Any]], *, today: date | None = None
) -> dict[str, Any]:
    """Per-family coverage of ``entries`` against ``scope``."""
    day = today or datetime.now(UTC).date()
    within = int(scope.get("buyable_within_days", 30))
    with tracer.start_as_current_span("library.scope_coverage") as span:
        span.set_attribute("library.scope", scope["scope"])
        families: dict[str, dict[str, Any]] = {
            fam: {
                "matched": 0,
                "reference_only": 0,
                "buyable": 0,
                "complete_and_buyable": 0,
                "in_range": 0,
                "range_unknown": 0,
                "out_of_range": 0,
                "complete": 0,
                "missing": Counter(),
                "out_fields": Counter(),
                "lifecycle": Counter(),
                "makers": Counter(),
                "complete_ids": [],
                "suspect": [],
            }
            for fam in scope["families"]
        }
        for entry in entries:
            fam = classify(scope, entry)
            if fam is None:
                continue
            spec, row = scope["families"][fam], families[fam]
            row["matched"] += 1
            if "product_page" in scope["inclusion"] and not _has_product_page(entry):
                row["reference_only"] += 1
                continue
            state, out = _range_state(spec, entry)
            if state == "out":
                row["out_of_range"] += 1
                row["out_fields"].update(out)
                continue
            row["in_range" if state == "in" else "range_unknown"] += 1
            missing = _missing(spec, entry)
            suspect = _suspect(spec, entry)
            if suspect:
                row["suspect"].append(
                    {"id": entry.get("id"), "title": entry.get("title"), "why": suspect}
                )
                missing = [*missing, "suspect_value"]
            row["missing"].update(missing)
            row["lifecycle"][_lifecycle(entry)] += 1
            if _maker(entry):
                row["makers"][_maker(entry)] += 1
            can_buy = buyable(entry, today=day, within_days=within)
            row["buyable"] += can_buy
            if not missing:
                row["complete"] += 1
                row["complete_ids"].append(entry.get("id"))
                row["complete_and_buyable"] += can_buy
        report: dict[str, Any] = {
            "scope": scope["scope"],
            "version": scope["version"],
            "families": {},
        }
        for fam, row in families.items():
            in_scope = row["in_range"] + row["range_unknown"]
            expected = scope["families"][fam].get("makers", [])
            have = {m.lower() for m in row["makers"]}
            report["families"][fam] = {
                "matched": row["matched"],
                "reference_only": row["reference_only"],
                "in_scope": in_scope,
                "in_range": row["in_range"],
                "range_unknown": row["range_unknown"],
                "out_of_range": row["out_of_range"],
                "complete": row["complete"],
                "buyable": row["buyable"],
                "complete_and_buyable": row["complete_and_buyable"],
                "complete_share": round(row["complete"] / in_scope, 3) if in_scope else 0.0,
                "missing": dict(row["missing"].most_common()),
                "out_fields": dict(row["out_fields"].most_common()),
                "lifecycle": dict(row["lifecycle"].most_common()),
                "makers_missing": [
                    m for m in expected if not any(m.lower().split(" ")[0] in h for h in have)
                ],
                "complete_ids": row["complete_ids"],
                "suspect": row["suspect"],
            }
        logger.info(
            "library_scope_coverage",
            scope=scope["scope"],
            **{f"{fam}_complete": r["complete"] for fam, r in report["families"].items()},
        )
        return report


def render_markdown(report: dict[str, Any]) -> str:
    """A readable table of a coverage report."""
    lines = [
        f"# Library coverage: {report['scope']} (scope v{report['version']})",
        "",
        "| Family | Matched | Reference only | In scope | Out of range | Complete | Share "
        "| Buyable | Complete and buyable | Top missing fields | Suspect | Lifecycle unknown |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for fam, r in report["families"].items():
        top = ", ".join(f"{k} ({v})" for k, v in list(r["missing"].items())[:4]) or "none"
        lines.append(
            f"| {fam} | {r['matched']} | {r['reference_only']} | {r['in_scope']} "
            f"| {r['out_of_range']} | {r['complete']} | "
            f"{r['complete_share']:.0%} | {r['buyable']} | {r['complete_and_buyable']} "
            f"| {top} | {len(r['suspect'])} "
            f"| {r['lifecycle'].get('unknown', 0)} |"
        )
    lines.append("")
    for fam, r in report["families"].items():
        for item in r["suspect"]:
            lines.append(f"- suspect {fam}: {item['title']} ({item['id']}): {item['why']}")
        if r["makers_missing"]:
            lines.append(f"- **{fam}**: no parts yet from {', '.join(r['makers_missing'])}")
    return "\n".join(lines) + "\n"
