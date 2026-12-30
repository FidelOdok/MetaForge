"""market.read_offer: dated offers from a seller page's structured data, and the buyable rule."""

from __future__ import annotations

import json
from datetime import date

import httpx
import pytest

from tool_registry.tools.market import adapter as market
from tool_registry.tools.market.offers import (
    availability_from,
    library_offer,
    parse_jsonld,
    parse_shopify_js,
    pick_variant,
)
from twin_core.library.catalog import CatalogError, parse_offer
from twin_core.library.scope_coverage import buyable, coverage, load_scope


def ld(obj: object) -> str:
    return (
        f'<html><head><script type="application/ld+json">{json.dumps(obj)}</script></head></html>'
    )


PRODUCT = {
    "@context": "https://schema.org",
    "@type": "Product",
    "name": "EMAX E3 1303 Motor",
    "sku": "E3-1303-5000",
    "offers": {
        "@type": "Offer",
        "price": "12.99",
        "priceCurrency": "USD",
        "availability": "https://schema.org/InStock",
        "url": "https://shop.example.com/products/e3-1303",
    },
}

GROUP = {
    "@context": "https://schema.org",
    "@graph": [
        {
            "@type": "ProductGroup",
            "name": "E3 1303",
            "hasVariant": [
                {
                    "@type": "Product",
                    "name": "E3 1303 5000KV",
                    "sku": "A1",
                    "offers": {
                        "@type": "Offer",
                        "price": 12.99,
                        "priceCurrency": "USD",
                        "availability": "http://schema.org/InStock",
                    },
                },
                {
                    "@type": "Product",
                    "name": "E3 1303 6500KV",
                    "sku": "A2",
                    "offers": {
                        "@type": "Offer",
                        "price": 12.99,
                        "priceCurrency": "USD",
                        "availability": "http://schema.org/OutOfStock",
                    },
                },
            ],
        }
    ],
}


def test_single_product_offer() -> None:
    [v] = parse_jsonld(ld(PRODUCT))
    assert (v.price, v.currency, v.availability, v.sku) == (
        12.99,
        "USD",
        "in_stock",
        "E3-1303-5000",
    )


def test_product_group_variants_and_choice() -> None:
    vs = parse_jsonld(ld(GROUP))
    assert {v.sku: v.availability for v in vs} == {"A1": "in_stock", "A2": "out_of_stock"}
    assert pick_variant(vs, "5000KV").sku == "A1"  # type: ignore[union-attr]
    assert pick_variant(vs, None) is None  # several variants: the caller must choose
    assert pick_variant(vs, "E3 1303") is None  # matches both: still ambiguous


def test_aggregate_offer_and_bad_blocks_are_handled() -> None:
    agg = {
        "@type": "Product",
        "name": "Prop",
        "offers": {
            "@type": "AggregateOffer",
            "lowPrice": "3.5",
            "priceCurrency": "gbp",
            "offerCount": 2,
        },
    }
    html = ld(agg) + '<script type="application/ld+json">{not json</script>'
    [v] = parse_jsonld(html)
    assert v.price == 3.5 and v.currency == "GBP"  # case normalised; the code itself was given


def test_no_structured_data_gives_nothing() -> None:
    assert parse_jsonld("<html><body>Price: $12.99 In stock</body></html>") == []


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("https://schema.org/InStock", "in_stock"),
        ("PreOrder", "preorder"),
        ("SoldOut", "out_of_stock"),
        ("http://schema.org/Discontinued", "discontinued"),
        (None, "unknown"),
        ("weird", "unknown"),
    ],
)
def test_availability_words(raw: object, want: str) -> None:
    assert availability_from(raw) == want


def test_shopify_js_has_no_currency_so_no_price_breaks() -> None:
    doc = json.dumps(
        {
            "title": "Motor",
            "variants": [{"title": "5000KV", "price": 1299, "available": True, "sku": "S1"}],
        }
    )
    [v] = parse_shopify_js(doc)
    assert v.price == 12.99 and v.currency is None and v.availability == "in_stock"
    offer = library_offer(v, read_on="2026-12-30", via="test")
    assert "breaks" not in offer and offer["availability"] == "in_stock"


def test_library_accepts_the_offer_and_rejects_bad_availability() -> None:
    [v] = parse_jsonld(ld(PRODUCT))
    parsed = parse_offer("s", library_offer(v, read_on="2026-12-30", via="market.read_offer x"))
    assert parsed["availability"] == "in_stock" and parsed["breaks"] == [
        {"qty": 1, "unit_price": 12.99}
    ]
    with pytest.raises(CatalogError, match="availability"):
        parse_offer("s", {"read_on": "2026-12-30", "via": "x", "availability": "plenty"})


def entry(read_on: str, availability: str = "in_stock") -> dict[str, object]:
    return {
        "suppliers": [
            {
                "supplier": "shop",
                "sku": "A1",
                "offer": {"read_on": read_on, "via": "x", "availability": availability},
            }
        ]
    }


def test_buyable_rule() -> None:
    today = date(2026, 12, 30)
    assert buyable(entry("2026-12-20"), today=today, within_days=30)
    assert not buyable(entry("2026-10-01"), today=today, within_days=30)  # stale
    assert not buyable(entry("2026-12-20", "out_of_stock"), today=today, within_days=30)
    assert not buyable({"suppliers": []}, today=today, within_days=30)
    assert buyable(
        {
            "suppliers": [
                {
                    "supplier": "s",
                    "sku": "x",
                    "offer": {"read_on": "2026-12-29", "via": "x", "stock": 4},
                }
            ]
        },
        today=today,
        within_days=30,
    )


def test_coverage_counts_buyable() -> None:
    scope = load_scope("small_multirotor")
    part = {
        "id": "m",
        "title": "EMAX E3 1303 5000KV (motor)",
        "family": "motor",
        "datasheet": {"url": "https://example.com"},
        **entry("2026-12-29"),
    }
    rep = coverage(scope, [part], today=date(2026, 12, 30))["families"]["motor"]
    assert rep["buyable"] == 1 and rep["complete_and_buyable"] == 0


@pytest.fixture(autouse=True)
def _no_dns_no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    async def public(_url: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(market, "assert_public_host", public)
    monkeypatch.setattr(market, "HOST_INTERVAL_S", 0.0)


def client(routes: dict[str, httpx.Response]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return routes.get(str(request.url), httpx.Response(404))

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_read_offer_from_json_ld() -> None:
    url = "https://shop.example.com/products/e3-1303"
    c = client({url: httpx.Response(200, html=ld(PRODUCT))})
    r = await market.read_offer(market.ReadOfferRequest(url=url), client=c, today="2026-12-30")
    assert r.status == "offer" and r.method == "json-ld"
    assert r.supplier_row["offer"]["breaks"] == [{"qty": 1, "unit_price": 12.99}]  # type: ignore[index]
    assert r.supplier_row["offer"]["read_on"] == "2026-12-30"  # type: ignore[index]


async def test_read_offer_falls_back_to_shopify_js() -> None:
    url = "https://shop.example.com/products/prop"
    doc = json.dumps(
        {"title": "Prop", "variants": [{"title": "Default", "price": 399, "available": False}]}
    )
    c = client(
        {
            url: httpx.Response(200, html="<html>no data</html>"),
            url + ".js": httpx.Response(200, text=doc),
        }
    )
    r = await market.read_offer(market.ReadOfferRequest(url=url), client=c, today="2026-12-30")
    assert r.status == "offer" and r.method == "shopify-js"
    assert r.chosen.availability == "out_of_stock"  # type: ignore[union-attr]
    assert any("no currency" in n for n in r.notes)


async def test_read_offer_reports_a_refusal_and_never_guesses() -> None:
    url = "https://blocked.example.com/products/x"
    r = await market.read_offer(
        market.ReadOfferRequest(url=url),
        client=client({url: httpx.Response(429)}),
        today="2026-12-30",
    )
    assert r.status == "unreachable" and r.supplier_row is None
    plain = "https://plain.example.com/item"
    r2 = await market.read_offer(
        market.ReadOfferRequest(url=plain),
        client=client({plain: httpx.Response(200, html="<p>$9.99 in stock</p>")}),
        today="2026-12-30",
    )
    assert r2.status == "no_structured_offer" and r2.supplier_row is None


async def test_read_offer_asks_to_choose_a_variant() -> None:
    url = "https://shop.example.com/products/e3"
    c = client({url: httpx.Response(200, html=ld(GROUP))})
    r = await market.read_offer(market.ReadOfferRequest(url=url), client=c, today="2026-12-30")
    assert r.status == "choose_variant" and len(r.variants) == 2
    c2 = client({url: httpx.Response(200, html=ld(GROUP))})
    r2 = await market.read_offer(
        market.ReadOfferRequest(url=url, variant="6500KV"), client=c2, today="2026-12-30"
    )
    assert r2.status == "offer" and r2.supplier_row["sku"] == "A2"  # type: ignore[index]


def test_adapter_serves_the_tool() -> None:
    assert "market.read_offer" in market.MarketServer().tool_ids


# -- library.check_buyability: the BOM-level check and its policy -------------------------------

from tool_registry.tools.library.buyability import BomLine, check  # noqa: E402


def comp(title: str, *offers: dict[str, object]) -> dict[str, object]:
    return {
        "title": title,
        "suppliers": [
            {"supplier": f"s{i}", "sku": f"k{i}", "offer": o} for i, o in enumerate(offers)
        ],
    }


def off(
    read_on: str = "2026-12-29",
    availability: str = "in_stock",
    price: float | None = 2.0,
    stock: int | None = None,
) -> dict[str, object]:
    o: dict[str, object] = {"read_on": read_on, "via": "x", "availability": availability}
    if price is not None:
        o |= {"currency": "GBP", "breaks": [{"qty": 1, "unit_price": price}]}
    if stock is not None:
        o["stock"] = stock
    return o


TODAY = date(2026, 12, 30)


def test_bom_check_hard_fails_and_explains_each_line() -> None:
    entries = {
        "a": comp("A", off(price=3.0), off(price=2.5)),
        "b": comp("B", off("2026-10-01")),
        "c": comp("C", off(availability="out_of_stock")),
        "d": comp("D"),
        "e": None,
    }
    lines = [BomLine(ref=r, qty=2) for r in "abcde"]
    res = check(lines, entries, today=TODAY, policy="hard")
    assert res.verdict == "fail" and res.unbuyable_bom_lines == 4 and res.buyable_lines == 1
    by = {r.ref: r for r in res.lines}
    assert by["a"].best["unit_price"] == 2.5  # type: ignore[index]  # the cheapest orderable offer
    assert "older than 30 days" in by["b"].reason
    assert "not orderable" in by["c"].reason
    assert by["d"].reason == "no supplier offer recorded" and by["e"].reason == "not in the library"
    assert res.cost_by_currency == {"GBP": 5.0}


def test_bom_check_policies() -> None:
    entries = {"a": comp("A", off()), "b": comp("B")}
    lines = [BomLine(ref="a"), BomLine(ref="b")]
    assert check(lines, entries, today=TODAY, policy="warn").verdict == "warn"
    assert check(lines, entries, today=TODAY, policy="off").verdict == "not_checked"
    assert check([BomLine(ref="a")], entries, today=TODAY, policy="hard").verdict == "pass"


def test_stock_count_must_cover_the_quantity() -> None:
    entries = {"a": comp("A", off(availability="unknown", stock=3))}
    assert check([BomLine(ref="a", qty=3)], entries, today=TODAY).verdict == "pass"
    assert check([BomLine(ref="a", qty=4)], entries, today=TODAY).verdict == "fail"


def test_a_failed_lookup_is_not_established_never_absent() -> None:
    entries = {"a": comp("A", off())}
    res = check(
        [BomLine(ref="a"), BomLine(ref="b")],
        entries,
        today=TODAY,
        policy="hard",
        lookup_errors={"b": "gateway could not be reached"},
    )
    assert res.verdict == "not_established" and res.unbuyable_bom_lines == 0
    assert res.lines[1].reason.startswith("lookup failed")
