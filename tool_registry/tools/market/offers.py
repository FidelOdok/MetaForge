"""Turn a seller's product page into dated offers, from the data the page publishes for machines.

Shops publish a product's price and stock for search engines as a schema.org ``Product`` with
``Offer`` entries in a ``<script type="application/ld+json">`` block. Shopify stores also serve
the product as JSON at ``<product url>.js``. This module reads those two forms only. It never
reads prices out of the visible text and never fills a gap: a price with no currency is kept
without price breaks, and a page with no structured offer gives no offer.

Everything here is pure (strings in, models out), so it is tested without a network.
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import BaseModel

__all__ = [
    "Variant",
    "availability_from",
    "library_offer",
    "parse_jsonld",
    "parse_shopify_js",
    "pick_variant",
]

Availability = Literal[
    "in_stock", "limited", "preorder", "backorder", "out_of_stock", "discontinued", "unknown"
]

_LD_BLOCK = re.compile(
    r"<script[^>]+type\s*=\s*[\"']application/ld\+json[\"'][^>]*>(.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)
#: schema.org ItemAvailability (the part after the last slash) to the library's words.
_AVAILABILITY = {
    "instock": "in_stock",
    "instoreonly": "in_stock",
    "onlineonly": "in_stock",
    "limitedavailability": "limited",
    "preorder": "preorder",
    "presale": "preorder",
    "backorder": "backorder",
    "madetoorder": "backorder",
    "outofstock": "out_of_stock",
    "soldout": "out_of_stock",
    "discontinued": "discontinued",
}
_CURRENCY = re.compile(r"^[A-Z]{3}$")


class Variant(BaseModel):
    """One purchasable variant as the page publishes it."""

    name: str = ""
    sku: str = ""
    mpn: str = ""
    price: float | None = None
    currency: str | None = None
    availability: Availability = "unknown"
    url: str = ""
    source: Literal["json-ld", "shopify-js"]


def availability_from(raw: Any) -> Availability:
    """schema.org availability (URL or bare word) to the library's words; ``unknown`` if absent."""
    text = (
        str(raw or "").strip().rstrip("/").split("/")[-1].replace("_", "").replace(" ", "").lower()
    )
    value = _AVAILABILITY.get(text, "unknown")
    return value  # type: ignore[return-value]


def _price(raw: Any) -> float | None:
    if isinstance(raw, int | float) and not isinstance(raw, bool):
        return float(raw) if raw >= 0 else None
    text = str(raw or "").strip().replace(",", "")
    try:
        value = float(text)
    except ValueError:
        return None
    return value if value >= 0 else None


def _nodes(data: Any) -> list[dict[str, Any]]:
    """Every object in a JSON-LD document, through @graph and nested lists."""
    out: list[dict[str, Any]] = []
    stack = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            out.append(item)
            for key in ("@graph", "hasVariant", "offers", "itemListElement", "item"):
                if key in item:
                    stack.append(item[key])
    return out


def _types(node: dict[str, Any]) -> set[str]:
    raw = node.get("@type")
    values = raw if isinstance(raw, list) else [raw]
    return {str(v) for v in values if v}


def parse_jsonld(html: str) -> list[Variant]:
    """Offers from the page's schema.org Product data, one variant per Offer."""
    variants: list[Variant] = []
    for block in _LD_BLOCK.findall(html):
        try:
            data = json.loads(block.strip())
        except (json.JSONDecodeError, ValueError):
            continue
        for node in _nodes(data):
            if not _types(node) & {"Product", "ProductModel"}:
                continue
            offers = node.get("offers")
            offer_list = offers if isinstance(offers, list) else [offers] if offers else []
            for offer in offer_list:
                if not isinstance(offer, dict):
                    continue
                inner = offer.get("offers") if "AggregateOffer" in _types(offer) else None
                for o in inner if isinstance(inner, list) else [offer]:
                    if not isinstance(o, dict):
                        continue
                    currency = str(
                        o.get("priceCurrency") or offer.get("priceCurrency") or ""
                    ).upper()
                    price = _price(o.get("price", o.get("lowPrice")))
                    spec = o.get("priceSpecification")
                    if price is None and isinstance(spec, dict):
                        price = _price(spec.get("price"))
                        currency = currency or str(spec.get("priceCurrency") or "").upper()
                    variants.append(
                        Variant(
                            name=str(o.get("name") or node.get("name") or ""),
                            sku=str(o.get("sku") or node.get("sku") or ""),
                            mpn=str(o.get("mpn") or node.get("mpn") or ""),
                            price=price,
                            currency=currency if _CURRENCY.match(currency) else None,
                            availability=availability_from(o.get("availability")),
                            url=str(o.get("url") or node.get("url") or ""),
                            source="json-ld",
                        )
                    )
    return variants


def parse_shopify_js(text: str) -> list[Variant]:
    """Variants from a Shopify ``<product url>.js`` document. Prices are in minor units and the
    document gives no currency, so the price is kept only as a number with ``currency=None``."""
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return []
    if not isinstance(data, dict) or not isinstance(data.get("variants"), list):
        return []
    out = []
    for v in data["variants"]:
        if not isinstance(v, dict):
            continue
        cents = v.get("price")
        price = (
            float(cents) / 100
            if isinstance(cents, int | float) and not isinstance(cents, bool)
            else None
        )
        available = v.get("available")
        out.append(
            Variant(
                name=f"{data.get('title', '')} - {v.get('title', '')}".strip(" -"),
                sku=str(v.get("sku") or ""),
                price=price,
                currency=None,
                availability="in_stock"
                if available is True
                else "out_of_stock"
                if available is False
                else "unknown",
                source="shopify-js",
            )
        )
    return out


def pick_variant(variants: list[Variant], match: str | None) -> Variant | None:
    """The variant whose name or SKU contains ``match`` (case and spaces ignored); with no match
    asked, the only variant, else ``None`` so the caller has to choose."""
    if not variants:
        return None
    if match:
        key = re.sub(r"\s+", "", match).lower()
        hits = [v for v in variants if key in re.sub(r"\s+", "", f"{v.name} {v.sku}").lower()]
        return hits[0] if len(hits) == 1 else None
    names = {(v.name, v.sku, v.price, v.availability) for v in variants}
    return variants[0] if len(names) == 1 else None


def library_offer(variant: Variant, *, read_on: str, via: str) -> dict[str, Any]:
    """The library's offer shape (catalog.parse_offer): breaks only when a currency is known."""
    offer: dict[str, Any] = {
        "read_on": read_on,
        "via": via[:200],
        "availability": variant.availability,
        "confirmed": True,
    }
    if variant.price is not None and variant.currency:
        offer["currency"] = variant.currency
        offer["breaks"] = [{"qty": 1, "unit_price": round(variant.price, 4)}]
    return offer
