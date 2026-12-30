"""Can every line of a BOM be bought now? (FORGE-972)

Pure: takes BOM lines and the library entries they point at, returns a verdict per line from
the entries' dated supplier offers. A line is buyable when an offer was read within
``within_days`` and can be ordered now (in stock, limited, pre-order or backorder, or a stock
count at least the quantity). The project decides how much that matters: ``policy`` ``hard``
fails on any unbuyable line, ``warn`` reports it without failing, ``off`` does not check.
Mirrors ``twin_core.library.scope_coverage.buyable`` (this layer may not import twin_core).
"""

from __future__ import annotations

from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, Field

__all__ = ["BomLine", "BuyabilityResult", "check"]

Policy = Literal["hard", "warn", "off"]
_ORDERABLE = {"in_stock", "limited", "preorder", "backorder"}


class BomLine(BaseModel):
    ref: str = Field(..., min_length=1, description="Library component id or name")
    qty: int = Field(default=1, ge=1)


class LineResult(BaseModel):
    ref: str
    title: str = ""
    qty: int
    buyable: bool
    reason: str
    best: dict[str, Any] | None = Field(default=None, description="The cheapest orderable offer")


class BuyabilityResult(BaseModel):
    policy: Policy
    verdict: Literal["pass", "fail", "warn", "not_checked", "not_established"]
    lines: list[LineResult]
    unbuyable_bom_lines: int = Field(description="The metric a bom_buyable requirement binds to")
    buyable_lines: int
    cost_by_currency: dict[str, float] = Field(
        default_factory=dict,
        description="Sum of qty x unit price of each line's best offer, per currency",
    )
    within_days: int
    read_on_or_after: str


def _orderable(offer: dict[str, Any], qty: int) -> bool:
    stock = offer.get("stock")
    if isinstance(stock, int) and not isinstance(stock, bool):
        return stock >= qty
    return offer.get("availability") in _ORDERABLE


def _price(offer: dict[str, Any], qty: int) -> float | None:
    breaks = [
        b for b in offer.get("breaks") or [] if isinstance(b, dict) and b.get("qty", 0) <= qty
    ]
    return float(breaks[-1]["unit_price"]) if breaks else None


def check(
    lines: list[BomLine],
    entries: dict[str, dict[str, Any] | None],
    *,
    today: date,
    within_days: int = 30,
    policy: Policy = "hard",
    lookup_errors: dict[str, str] | None = None,
) -> BuyabilityResult:
    """``entries`` maps each line's ref to its library entry (``None`` when not found).

    ``lookup_errors`` names refs whose lookup failed for another reason (the library could not
    be reached): those lines are neither buyable nor unbuyable, and the verdict is
    ``not_established`` rather than a pass or fail that the check did not earn.
    """
    errors = lookup_errors or {}
    cutoff = date.fromordinal(today.toordinal() - within_days)
    results: list[LineResult] = []
    cost: dict[str, float] = {}
    failed = 0
    for line in lines:
        if line.ref in errors:
            failed += 1
            results.append(
                LineResult(
                    ref=line.ref,
                    qty=line.qty,
                    buyable=False,
                    reason=f"lookup failed: {errors[line.ref]}",
                )
            )
            continue
        entry = entries.get(line.ref)
        if entry is None:
            results.append(
                LineResult(ref=line.ref, qty=line.qty, buyable=False, reason="not in the library")
            )
            continue
        title = str(entry.get("title", ""))
        rows = [
            r
            for r in entry.get("suppliers") or []
            if isinstance(r, dict) and isinstance(r.get("offer"), dict)
        ]
        if not rows:
            results.append(
                LineResult(
                    ref=line.ref,
                    title=title,
                    qty=line.qty,
                    buyable=False,
                    reason="no supplier offer recorded",
                )
            )
            continue
        fresh, stale, closed = [], 0, 0
        for row in rows:
            offer = row["offer"]
            try:
                read = date.fromisoformat(str(offer.get("read_on", "")))
            except ValueError:
                stale += 1
                continue
            if read < cutoff or read > today:
                stale += 1
            elif not _orderable(offer, line.qty):
                closed += 1
            else:
                fresh.append((row, offer))
        if not fresh:
            why = (f"{closed} offer(s) not orderable now" if closed else "") + (
                f"{', ' if closed and stale else ''}{stale} offer(s) older than {within_days} days"
                if stale
                else ""
            )
            results.append(
                LineResult(ref=line.ref, title=title, qty=line.qty, buyable=False, reason=why)
            )
            continue
        priced = [(r, o, _price(o, line.qty)) for r, o in fresh]
        priced.sort(key=lambda t: (t[2] is None, t[2] or 0.0))
        row, offer, unit = priced[0]
        best = {
            "supplier": row.get("supplier"),
            "sku": row.get("sku"),
            "url": row.get("url"),
            "availability": offer.get("availability"),
            "stock": offer.get("stock"),
            "read_on": offer.get("read_on"),
            "currency": offer.get("currency"),
            "unit_price": unit,
        }
        if unit is not None and offer.get("currency"):
            cost[offer["currency"]] = round(cost.get(offer["currency"], 0.0) + unit * line.qty, 4)
        results.append(
            LineResult(
                ref=line.ref,
                title=title,
                qty=line.qty,
                buyable=True,
                reason=f"orderable offer read {offer.get('read_on')}",
                best=best,
            )
        )
    unbuyable = sum(not r.buyable for r in results) - failed
    if policy == "off":
        verdict: Literal["pass", "fail", "warn", "not_checked", "not_established"] = "not_checked"
    elif failed:
        verdict = "not_established"
    elif unbuyable == 0:
        verdict = "pass"
    else:
        verdict = "fail" if policy == "hard" else "warn"
    return BuyabilityResult(
        policy=policy,
        verdict=verdict,
        lines=results,
        unbuyable_bom_lines=unbuyable,
        buyable_lines=len(results) - unbuyable,
        cost_by_currency=cost,
        within_days=within_days,
        read_on_or_after=cutoff.isoformat(),
    )
