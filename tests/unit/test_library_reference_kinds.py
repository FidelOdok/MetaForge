"""Stock, standards, software and tools in the library (FORGE-445), and the seeds (FORGE-946)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api_gateway.library import catalog_routes
from api_gateway.library.mcp_bindings import LocalMachineLibrary
from mcp_core.annotations import ADDITIVE, READ_ONLY
from metaforge.mcp.project_scope import TOOL_RULES
from metaforge.mcp.remote_library import RemoteMachineLibrary
from tool_registry.tools.library import catalog_tools
from tool_registry.tools.library.adapter import LibraryServer
from tool_registry.tools.library.catalog_tools import catalog_tool_ids
from twin_core.library.catalog import CatalogError, SqliteCatalog
from twin_core.library.ergonomic_limits import seed_entries, seed_ergonomic_limits
from twin_core.library.machines import SqliteMachineLibrary
from twin_core.library.protocol_seed import seed_documents as protocol_documents
from twin_core.library.reference_kinds import (
    KIND_SCHEMAS,
    REFERENCE_KINDS,
    ReferenceEntry,
    summarize_reference,
)
from twin_core.library.reference_seed import seed_documents, seed_reference
from twin_core.library.search import SEARCH_KINDS, search_library
from twin_core.library.transfer import KINDS, export_library, import_library

SOURCE = {"source_kind": "manufacturer_spec", "source_ref": "maker page, read 2026-12-19"}
TUBE: dict[str, Any] = {
    "name": "cf_tube_10x8",
    "title": "Carbon fibre tube 10 x 8 mm",
    "form": "tube",
    "material": "carbon fibre (roll wrapped)",
    "mpn": "CFT-10-8",
    "specs": {
        "outer_diameter_mm": {"value": 10, "unit": "mm"},
        "inner_diameter_mm": 8,
        "length_mm": {"value": 1000, "source_kind": "supplier", "source_ref": "shop listing"},
    },
    **SOURCE,
}
F3411: dict[str, Any] = {
    "name": "astm_f3411_22a",
    "title": "Standard Specification for Remote ID and Tracking",
    "domain": "regulation",
    "designation": "ASTM F3411-22a",
    "publisher": "ASTM International",
    "status": "current",
    "access": "paid",
    "url": "https://www.astm.org/f3411-22a.html",
    "clauses": [
        {"id": "5", "title": "Broadcast", "summary": "The aircraft broadcasts its identity."}
    ],
    "source_kind": "standard",
    "source_ref": "ASTM catalogue page, read 2026-12-19",
}
PX4: dict[str, Any] = {
    "name": "px4",
    "title": "PX4 Autopilot",
    "category": "flight_stack",
    "maintainer": "Dronecode Foundation",
    "licence": "BSD-3-Clause",
    "repository_url": "https://github.com/PX4/PX4-Autopilot",
    "protocols": ["MAVLink-2", "ulog-px4"],
    "release_date": "2026-11-24",
    **SOURCE,
}
CRIMPER: dict[str, Any] = {
    "name": "engineer_pa09",
    "title": "Engineer PA-09 crimping pliers",
    "category": "crimp_tool",
    "manufacturer": "Engineer Inc.",
    "mpn": "PA-09",
    "works_with": ["JST-SH", "JST-GH"],
    "specs": {"wire_min_awg": 32, "wire_max_awg": 22},
    **SOURCE,
}
LOCTITE: dict[str, Any] = {
    "name": "loctite_243",
    "title": "Loctite 243 medium-strength thread locker",
    "family": "threadlocker",
    "manufacturer": "Henkel",
    "mpn": "243",
    "chemistry": "anaerobic methacrylate",
    "specs": {"temp_min_c": -55, "temp_max_c": 180, "breakaway_torque_nm": 26},
    **SOURCE,
}
ALL = {
    "stock": TUBE,
    "standard": F3411,
    "software": PX4,
    "tool": CRIMPER,
    "consumable": LOCTITE,
}


def test_each_kind_registers_lists_and_filters_by_family() -> None:
    catalog = SqliteCatalog()
    for kind, body in ALL.items():
        entry = catalog.register(kind, body, by="t")
        assert isinstance(entry, ReferenceEntry) and entry.kind == kind
        assert entry.id.startswith(KIND_SCHEMAS[kind].prefix + "_")
        family = body[KIND_SCHEMAS[kind].family_key]
        assert [e.name for e in catalog.list(kind, family=family)] == [body["name"]]
        assert catalog.list(kind, family="other") == []
        assert catalog.get(body["name"], kind).id == entry.id
    tube = catalog.get("cf_tube_10x8", "stock")
    # A spec with no source of its own records the entry's; one with its own keeps it.
    assert tube.specs["inner_diameter_mm"]["source_kind"] == "manufacturer_spec"
    assert tube.specs["length_mm"]["source_kind"] == "supplier"
    assert catalog.get("px4", "software").fields["protocols"] == ["mavlink-2", "ulog-px4"]
    assert catalog.get("astm_f3411_22a", "standard").clauses[0]["id"] == "5"
    assert "licence BSD-3-Clause" in summarize_reference(catalog.get("px4", "software"))


@pytest.mark.parametrize(
    ("kind", "change", "message"),
    [
        ("stock", {"form": "pipe"}, "form must be one of"),
        ("stock", {"source_kind": ""}, "needs a source_kind"),
        ("stock", {"source_ref": ""}, "needs its source_ref"),
        ("stock", {"specs": {"length_mm": 5}}, "needs at least one of"),
        ("stock", {"specs": {"colour": 1}}, "unknown spec"),
        ("stock", {"specs": {"thickness_mm": {"value": 3, "unit": "in"}}}, "is in mm"),
        ("stock", {"specs": {"thickness_mm": 0}}, "positive number"),
        ("stock", {"material": ""}, "material is required"),
        ("standard", {"status": "old"}, "status must be one of"),
        ("standard", {"url": "http://www.astm.org/f3411"}, "public https"),
        ("standard", {"url": "https://x.org/a?token=1"}, "public https"),
        ("standard", {"clauses": [{"id": "1", "title": "a", "summary": "b"}] * 2}, "twice"),
        ("standard", {"clauses": [{"id": "1", "title": "a"}]}, "summary is required"),
        ("software", {"licence": "GPL; rm -rf"}, "SPDX"),
        ("software", {"licence": ""}, "licence is required"),
        ("software", {"release_date": "24/11/2026"}, "YYYY"),
        ("software", {"protocols": "mavlink"}, "list of short strings"),
        ("tool", {"manufacturer": ""}, "manufacturer is required"),
        ("tool", {"category": "hammer"}, "category must be one of"),
    ],
)
def test_rules(kind: str, change: dict[str, Any], message: str) -> None:
    with pytest.raises(CatalogError, match=message):
        SqliteCatalog().register(kind, {**ALL[kind], **change}, by="t")


def test_a_consumable_temperature_may_be_negative_but_other_specs_may_not() -> None:
    catalog = SqliteCatalog()
    entry = catalog.register("consumable", LOCTITE, by="t")
    assert entry.specs["temp_min_c"]["value"] == -55
    with pytest.raises(CatalogError, match="positive number"):
        catalog.register(
            "consumable", {**LOCTITE, "name": "bad_volume", "specs": {"volume_ml": -1}}, by="t"
        )
    with pytest.raises(CatalogError, match="must be a number"):
        catalog.register(
            "consumable", {**LOCTITE, "name": "bad_temp", "specs": {"temp_max_c": "hot"}}, by="t"
        )


def test_zero_awg_is_a_real_size_but_zero_mm_is_not() -> None:
    catalog = SqliteCatalog()
    entry = catalog.register(
        "tool", {**CRIMPER, "specs": {"wire_min_awg": 0, "wire_max_awg": 4}}, by="t"
    )
    assert entry.specs["wire_min_awg"]["value"] == 0


def test_an_update_revalidates_merges_specs_and_keeps_the_old_version() -> None:
    catalog = SqliteCatalog()
    entry = catalog.register("stock", TUBE, by="t")
    changed = catalog.update(
        entry.id, {"specs": {"mass_g": 70}, "supplier": "shop", "notes": "n"}, by="t"
    )
    assert set(changed.specs) == {"outer_diameter_mm", "inner_diameter_mm", "length_mm", "mass_g"}
    assert (changed.fields["supplier"], changed.notes, changed.version) == ("shop", "n", 2)
    with pytest.raises(CatalogError, match="cannot change"):
        catalog.update(entry.id, {"licence": "MIT"}, by="t")
    with pytest.raises(CatalogError, match="form must be one of"):
        catalog.update(entry.id, {"form": "pipe"}, by="t")
    assert catalog.get(entry.id).version == 2
    assert [h["version"] for h in catalog.history(entry.id)] == [1, 2]


def test_export_then_import_round_trips_every_reference_kind() -> None:
    source = SqliteCatalog()
    for kind, body in ALL.items():
        source.register(kind, body, by="t")
    document = export_library(source, SqliteMachineLibrary(), history=True)
    assert set(REFERENCE_KINDS) <= set(KINDS)
    target = SqliteCatalog()
    report = import_library(document, target, SqliteMachineLibrary(), by="import")
    assert report["added"] == dict.fromkeys(REFERENCE_KINDS, 1) and not report["failed"]
    copied = target.get("cf_tube_10x8", "stock")
    assert copied.specs == source.get("cf_tube_10x8", "stock").specs
    assert target.get("astm_f3411_22a", "standard").clauses == F3411["clauses"]


def test_search_finds_each_kind_by_its_identifiers() -> None:
    catalog = SqliteCatalog()
    for kind, body in ALL.items():
        catalog.register(kind, body, by="t")
    machines = SqliteMachineLibrary()
    for q, kind, name in (
        ("F3411-22a", "standard", "astm_f3411_22a"),
        ("PA-09", "tool", "engineer_pa09"),
        ("BSD-3-Clause", "software", "px4"),
        ("carbon tube", "stock", "cf_tube_10x8"),
        ("JST-GH", "tool", "engineer_pa09"),
    ):
        hit = search_library(catalog, machines, q)["results"][0]
        assert (hit["kind"], hit["name"]) == (kind, name), q
    assert set(REFERENCE_KINDS) <= set(SEARCH_KINDS)


def test_the_vocabularies_agree_everywhere() -> None:
    assert list(SEARCH_KINDS) == catalog_tools.SEARCH_KINDS
    for kind in REFERENCE_KINDS:
        assert list(KIND_SCHEMAS[kind].families) == catalog_tools.REFERENCE_FAMILIES[kind]


@pytest.fixture
def client() -> Any:
    catalog_routes.init_catalog(SqliteCatalog())
    app = FastAPI()
    app.include_router(catalog_routes.router)
    yield TestClient(app)
    catalog_routes.init_catalog(None)


PATHS = {
    "stock": "stock",
    "standard": "standards",
    "software": "software",
    "tool": "tools",
    "consumable": "consumables",
}


def test_routes(client: TestClient) -> None:
    for kind, body in ALL.items():
        path = f"/v1/library/{PATHS[kind]}"
        assert client.post(path, json=body).status_code == 201, kind
        family = body[KIND_SCHEMAS[kind].family_key]
        listed = client.get(path, params={"family": family}).json()
        assert [e["name"] for e in listed["entries"]] == [body["name"]]
        got = client.get(f"{path}/{body['name']}")
        assert got.status_code == 200 and got.json()["entry"]["kind"] == kind
        changed = client.patch(f"{path}/{body['name']}", json={"changes": {"notes": "x"}})
        assert changed.status_code == 200 and changed.json()["entry"]["version"] == 2
        assert client.post(path, json={**body, "name": "other", "title": ""}).status_code == 422
        assert client.get(f"{path}/nope").status_code == 404


@pytest.mark.asyncio
async def test_local_and_remote_bindings_answer_alike(client: TestClient) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        response = client.request(request.method, str(request.url.raw_path, "ascii"), json=body)
        return httpx.Response(response.status_code, json=response.json())

    local = LibraryServer(LocalMachineLibrary())
    for kind, body in ALL.items():
        await local._tools[f"library.register_{kind}"].handler(dict(body))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        remote = LibraryServer(RemoteMachineLibrary("http://gw", client=http))
        for kind, body in ALL.items():
            plural = KIND_SCHEMAS[kind].plural
            for tool, args in (
                (f"library.list_{plural}", {}),
                (f"library.get_{kind}", {"ref": body["name"]}),
            ):
                assert await local._tools[tool].handler(args) == await remote._tools[tool].handler(
                    args
                ), tool
        updated = await remote._tools["library.update_tool"].handler(
            {"ref": "engineer_pa09", "changes": {"specs": {"mass_g": 150}}}
        )
        assert updated["entry"]["version"] == 2


def test_annotations_tool_ids_and_scope() -> None:
    reads = {f"library.list_{s.plural}" for s in KIND_SCHEMAS.values()} | {
        f"library.get_{k}" for k in REFERENCE_KINDS
    }
    writes = {f"library.{verb}_{k}" for k in REFERENCE_KINDS for verb in ("register", "update")}
    assert reads <= READ_ONLY and writes <= ADDITIVE
    assert reads | writes <= catalog_tool_ids()
    assert reads | writes <= set(TOOL_RULES)
    server = LibraryServer(LocalMachineLibrary())
    assert reads | writes <= set(server.tool_ids)
    schema = server._tools["library.register_standard"].manifest.input_schema
    assert schema["required"] == ["name", "title", "domain", "source_kind"]
    assert schema["properties"]["domain"]["enum"] == list(KIND_SCHEMAS["standard"].families)


def test_the_reference_seed_loads_cleanly_once_and_names_real_protocols() -> None:
    catalog = SqliteCatalog()
    first = seed_reference(catalog)
    assert first["added"] and not first["failed"]
    again = seed_reference(catalog)
    assert not again["added"] and sorted(again["skipped"]) == sorted(first["added"])
    known = {e["body"]["name"] for d in protocol_documents() for e in d["entries"]}
    for doc in seed_documents():
        for item in doc["entries"]:
            body = item["body"]
            for word in body.get("protocols", []):
                assert word in known, (body["name"], word)
            assert body.get("source_ref"), body["name"]


def test_a_person_s_own_entry_is_never_replaced_by_the_seed() -> None:
    catalog = SqliteCatalog()
    mine = catalog.register("software", {**PX4, "name": "betaflight", "notes": "mine"}, by="me")
    seed_reference(catalog)
    assert catalog.get("betaflight", "software").id == mine.id
    assert catalog.get("betaflight", "software").notes == "mine"


def test_the_ergonomic_limits_seed_is_loaded_and_idempotent(monkeypatch: Any) -> None:
    catalog = SqliteCatalog()
    first = seed_ergonomic_limits(catalog)
    assert len(first["added"]) == len(seed_entries()) and not first["failed"]
    assert not seed_ergonomic_limits(catalog)["added"]
    monkeypatch.setenv("METAFORGE_LIBRARY_SEED", "off")
    assert seed_ergonomic_limits(SqliteCatalog()) == {"added": [], "skipped": [], "failed": []}
    assert seed_reference(SqliteCatalog()) == {"added": [], "skipped": [], "failed": []}
