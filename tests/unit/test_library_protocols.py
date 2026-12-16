"""Protocols in the library (FORGE-934)."""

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
from mcp_core.profiles import PROFILES
from metaforge.mcp.project_scope import TOOL_RULES
from metaforge.mcp.remote_library import RemoteMachineLibrary
from tool_registry.tools.library import catalog_tools
from tool_registry.tools.library.adapter import LibraryServer
from tool_registry.tools.library.catalog_tools import bus_protocol, catalog_tool_ids
from twin_core.library.catalog import (
    PROTOCOL_LAYERS,
    PROTOCOL_OPENNESS,
    CatalogError,
    ProtocolEntry,
    SqliteCatalog,
    protocol_for_bus,
    summarize_protocol,
)
from twin_core.library.machines import SqliteMachineLibrary
from twin_core.library.search import SEARCH_KINDS, search_library
from twin_core.library.transfer import export_library, import_library

CRSF: dict[str, Any] = {
    "name": "crsf",
    "title": "Crossfire serial protocol (CRSF)",
    "layer": "rc_link",
    "carries": "RC channels and link telemetry",
    "transport": "UART 420 kbaud, half duplex",
    "spec_owner": "Team BlackSheep",
    "spec_url": "https://github.com/tbs-fpv/tbs-crsf-spec/blob/main/crsf.md",
    "openness": "vendor-published",
    "used_by": ["ExpressLRS", "TBS Crossfire", "Betaflight"],
    "aliases": ["CRSF", "ELRS", "elrs", " "],
}
MAVLINK: dict[str, Any] = {
    "name": "mavlink2",
    "title": "MAVLink 2",
    "layer": "telemetry_command",
    "carries": "telemetry, commands and missions",
    "transport": "UART, UDP or TCP",
    "spec_owner": "Dronecode Foundation",
    "spec_url": "https://mavlink.io/en/guide/serialization.html#mavlink2",
    "openness": "open-spec",
    "used_by": ["PX4", "ArduPilot"],
    "aliases": ["mavlink"],
    "versions": "2.0",
}
RECEIVER: dict[str, Any] = {
    "name": "rx_module",
    "title": "Receiver module",
    "family": "module",
    "origin": "purchased",
    "interfaces": [
        {"id": "rc", "bus": "ELRS", "dir": "out"},
        {"id": "tlm", "bus": "mavlink", "dir": "bi"},
        {"id": "cfg", "bus": "i2c", "dir": "bi"},
    ],
}


def test_a_protocol_is_registered_listed_and_filtered_by_layer() -> None:
    catalog = SqliteCatalog()
    entry = catalog.register("protocol", CRSF, by="t")
    assert isinstance(entry, ProtocolEntry)
    assert entry.id.startswith("pc_") and entry.kind == "protocol"
    assert entry.family == "rc_link"
    assert entry.aliases == ["crsf", "elrs"]  # lower-cased, unique, blanks dropped
    assert entry.used_by == ["ExpressLRS", "TBS Crossfire", "Betaflight"]
    assert catalog.get("crsf", "protocol").id == entry.id
    catalog.register("protocol", MAVLINK, by="t")
    assert [e.name for e in catalog.list("protocol")] == ["crsf", "mavlink2"]
    assert [e.name for e in catalog.list("protocol", family="telemetry_command")] == ["mavlink2"]
    line = summarize_protocol(entry)
    assert "rc_link: RC channels and link telemetry over UART 420 kbaud" in line
    assert "source: https://github.com/tbs-fpv/" in line


def test_protocol_rules() -> None:
    catalog = SqliteCatalog()

    def refused(match: str, **changes: Any) -> None:
        with pytest.raises(CatalogError, match=match):
            catalog.register("protocol", {**CRSF, **changes})

    refused("layer must be one of", layer="radio")
    refused("openness must be one of", openness="open")
    refused("public https link", spec_url="http://github.com/tbs-fpv/tbs-crsf-spec")
    refused("public https link", spec_url="https://example.com/spec?token=abc")
    refused("public https link", spec_url="https://user:pw@example.com/spec")
    refused("spec_url is required", spec_url="")
    refused("title is required", title=" ")
    refused("carries is required", carries="")
    refused("transport is required", transport=None)
    refused("spec_owner is required", spec_owner="")
    refused("aliases must be a list", aliases="crsf")
    refused("used_by must be a list", used_by=[1])
    refused("at most 80 characters", aliases=["x" * 81])
    refused("name must be a lower-case identifier", name="CRSF Protocol")


def test_an_update_revalidates_and_keeps_the_old_version() -> None:
    catalog = SqliteCatalog()
    entry = catalog.register("protocol", CRSF, by="t")
    updated = catalog.update(entry.id, {"aliases": ["ELRS", "crossfire"], "versions": "v3"})
    assert (updated.version, updated.aliases, updated.versions) == (2, ["elrs", "crossfire"], "v3")
    with pytest.raises(CatalogError, match="public https link"):
        catalog.update(entry.id, {"spec_url": "http://example.com"})
    with pytest.raises(CatalogError, match="layer must be one of"):
        catalog.update(entry.id, {"layer": "nope"})
    with pytest.raises(CatalogError, match="cannot change"):
        catalog.update(entry.id, {"name": "crsf2"})
    assert catalog.get(entry.id).layer == "rc_link"
    assert [h["version"] for h in catalog.history(entry.id)] == [1, 2]


def test_export_then_import_round_trips_protocols() -> None:
    source = SqliteCatalog()
    source.register("protocol", CRSF, by="t")
    source.register("protocol", MAVLINK, by="t")
    document = export_library(source, SqliteMachineLibrary(), history=True)
    assert document["counts"]["protocol"] == 2
    target = SqliteCatalog()
    report = import_library(document, target, SqliteMachineLibrary(), by="import")
    assert report["added"] == {"protocol": 2} and not report["failed"]
    copied = target.get("crsf", "protocol")
    assert (copied.aliases, copied.spec_url) == (["crsf", "elrs"], CRSF["spec_url"])
    again = import_library(document, target, SqliteMachineLibrary(), by="import")
    assert again["skipped"] == {"protocol": 2}


def test_search_finds_a_protocol_by_alias() -> None:
    catalog = SqliteCatalog()
    catalog.register("protocol", CRSF, by="t")
    catalog.register("protocol", MAVLINK, by="t")
    result = search_library(catalog, SqliteMachineLibrary(), "elrs")
    (hit,) = result["results"]
    assert (hit["kind"], hit["name"], hit["matched"]) == ("protocol", "crsf", ["alias"])
    assert hit["layer"] == "rc_link" and hit["openness"] == "vendor-published"
    assert "protocol" in SEARCH_KINDS
    assert search_library(catalog, SqliteMachineLibrary(), "px4")["results"][0]["name"] == (
        "mavlink2"
    )


def test_protocol_for_bus_matches_name_or_alias_ignoring_case() -> None:
    catalog = SqliteCatalog()
    catalog.register("protocol", CRSF, by="t")
    catalog.register("protocol", MAVLINK, by="t")
    found = protocol_for_bus(catalog, " ELRS ")
    assert found is not None and found.name == "crsf"
    assert protocol_for_bus(catalog, "MAVLink2") is not None
    assert protocol_for_bus(catalog, "i2c") is None
    assert protocol_for_bus(catalog, "") is None
    # The tool layer's copy of the rule gives the same answers.
    rows = [e.as_dict() for e in catalog.list("protocol")]
    for bus in (" ELRS ", "crsf", "MAVLink2", "mavlink", "i2c", "", "cr"):
        entry = protocol_for_bus(catalog, bus)
        assert bus_protocol(rows, bus) == (entry.name if entry else None), bus


def test_the_vocabularies_agree_everywhere() -> None:
    assert list(PROTOCOL_LAYERS) == catalog_tools.PROTOCOL_LAYERS
    assert list(PROTOCOL_OPENNESS) == catalog_tools.PROTOCOL_OPENNESS
    assert list(SEARCH_KINDS) == catalog_tools.SEARCH_KINDS


@pytest.fixture
def client() -> Any:
    catalog_routes.init_catalog(SqliteCatalog())
    app = FastAPI()
    app.include_router(catalog_routes.router)
    yield TestClient(app)
    catalog_routes.init_catalog(None)


def test_routes(client: TestClient) -> None:
    assert client.post("/v1/library/protocols", json=CRSF).status_code == 201
    listed = client.get("/v1/library/protocols", params={"family": "rc_link"}).json()
    assert [e["name"] for e in listed["entries"]] == ["crsf"]
    got = client.get("/v1/library/protocols/crsf")
    assert got.status_code == 200 and got.json()["entry"]["aliases"] == ["crsf", "elrs"]
    changed = client.patch("/v1/library/protocols/crsf", json={"changes": {"versions": "v3"}})
    assert changed.status_code == 200 and changed.json()["entry"]["version"] == 2
    bad = client.post("/v1/library/protocols", json={**CRSF, "name": "x2", "layer": "radio"})
    assert bad.status_code == 422
    assert client.get("/v1/library/protocols/nope").status_code == 404
    found = client.get("/v1/library/search", params={"q": "elrs", "kind": "protocol"}).json()
    assert [h["name"] for h in found["results"]] == ["crsf"]


@pytest.mark.asyncio
async def test_local_and_remote_bindings_answer_alike(client: TestClient) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        response = client.request(request.method, str(request.url.raw_path, "ascii"), json=body)
        return httpx.Response(response.status_code, json=response.json())

    local = LibraryServer(LocalMachineLibrary())
    await local._tools["library.register_protocol"].handler(dict(CRSF))
    await local._tools["library.register_protocol"].handler(dict(MAVLINK))
    await local._tools["library.register_component"].handler(dict(RECEIVER))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        remote = LibraryServer(RemoteMachineLibrary("http://gw", client=http))
        for tool, args in (
            ("library.list_protocols", {}),
            ("library.list_protocols", {"family": "rc_link"}),
            ("library.get_protocol", {"ref": "crsf"}),
            ("library.get_component", {"ref": "rx_module"}),
        ):
            assert await local._tools[tool].handler(args) == await remote._tools[tool].handler(
                args
            ), tool
        updated = await remote._tools["library.update_protocol"].handler(
            {"ref": "crsf", "changes": {"versions": "v3"}}
        )
        assert updated["entry"]["version"] == 2


@pytest.mark.asyncio
async def test_get_component_names_each_interfaces_protocol(client: TestClient) -> None:
    server = LibraryServer(LocalMachineLibrary())
    await server._tools["library.register_component"].handler(dict(RECEIVER))
    get = server._tools["library.get_component"].handler
    before = await get({"ref": "rx_module"})
    assert [i["protocol"] for i in before["interface_protocols"]] == [None, None, None]
    await server._tools["library.register_protocol"].handler(dict(CRSF))
    await server._tools["library.register_protocol"].handler(dict(MAVLINK))
    result = await get({"ref": "rx_module"})
    assert result["interface_protocols"] == [
        {"id": "rc", "bus": "elrs", "protocol": "crsf"},
        {"id": "tlm", "bus": "mavlink", "protocol": "mavlink2"},
        {"id": "cfg", "bus": "i2c", "protocol": None},
    ]
    # Additive: the entry itself is unchanged.
    assert "interface_protocols" not in result["entry"]
    assert [i["bus"] for i in result["entry"]["interfaces"]] == ["elrs", "mavlink", "i2c"]


@pytest.mark.asyncio
async def test_interface_protocols_is_best_effort() -> None:
    class NoProtocols:
        async def list_entries(self, kind: str, family: str | None) -> dict[str, Any]:
            raise ValueError("404 from an older gateway")

    result = {"entry": {"interfaces": [{"id": "rc", "bus": "crsf"}]}}
    same = await catalog_tools.with_interface_protocols(NoProtocols(), result)  # type: ignore[arg-type]
    assert same == result


def test_annotations_tool_ids_scope_and_profile() -> None:
    reads = {"library.list_protocols", "library.get_protocol"}
    writes = {"library.register_protocol", "library.update_protocol"}
    assert reads <= READ_ONLY and writes <= ADDITIVE
    assert reads | writes <= catalog_tool_ids()
    assert reads | writes <= set(TOOL_RULES)
    server = LibraryServer(LocalMachineLibrary())
    assert reads | writes <= set(server.tool_ids)
    # In no discipline profile: industrial_design is at its phase budget (FORGE-934).
    assert not reads & PROFILES["industrial_design"]
    schema = server._tools["library.register_protocol"].manifest.input_schema
    assert schema["required"] == [
        "name",
        "title",
        "layer",
        "carries",
        "transport",
        "spec_owner",
        "spec_url",
        "openness",
    ]
    assert schema["properties"]["layer"]["enum"] == list(PROTOCOL_LAYERS)
    assert schema["properties"]["openness"]["enum"] == list(PROTOCOL_OPENNESS)
