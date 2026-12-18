"""Component performance specs, tables and derived values (FORGE-936)."""

from __future__ import annotations

import json
import math
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api_gateway.library import catalog_routes
from api_gateway.library.mcp_bindings import LocalMachineLibrary
from mcp_core.annotations import READ_ONLY
from metaforge.mcp.project_scope import TOOL_RULES
from metaforge.mcp.remote_library import RemoteMachineLibrary
from tool_registry.tools.library.adapter import LibraryServer
from tool_registry.tools.library.catalog_tools import catalog_tool_ids
from twin_core.library.catalog import COMPONENT_SPECS, CatalogError, SqliteCatalog
from twin_core.library.derived import derived_properties
from twin_core.library.machines import SqliteMachineLibrary
from twin_core.library.performance import MAX_ROWS, PERFORMANCE_KINDS, parse_performance
from twin_core.library.transfer import export_library, import_library

URL = "https://example.com/motor-2207"
KF = 2.0e-6  # N/(rad/s)^2: the synthetic motor follows thrust = KF * w^2 exactly
KM = 0.015  # m: torque = KM * thrust


def _bench_rows() -> list[list[float | None]]:
    rows: list[list[float | None]] = []
    for throttle, rpm in ((25, 12000), (50, 20000), (75, 26000), (100, 30000)):
        w = rpm * 2 * math.pi / 60
        thrust_n = KF * w * w
        rows.append([throttle, 16.8, thrust_n / 9.80665e-3, 10.0, 160.0, rpm, KM * thrust_n, None])
    return rows


BENCH = {
    "kind": "motor_bench",
    "title": "Bench test, 5x4.3x3 prop at 16.8 V",
    "conditions": {"prop": "HQ 5x4.3x3", "voltage_v": 16.8},
    "columns": [
        "throttle_pct",
        "voltage_v",
        "thrust_g",
        "current_a",
        "power_w",
        "rpm",
        "torque_nm",
        "temp_c",
    ],
    "rows": _bench_rows(),
    "reading": "read_from_image",
    "source_kind": "manufacturer_spec",
    "source_ref": URL,
}
MOTOR: dict[str, Any] = {
    "name": "motor-2207-1950kv",
    "title": "2207 1950KV motor",
    "family": "motor",
    "origin": "purchased",
    "specs": {
        "kv_rpm_per_v": {"value": 1950, "source_kind": "manufacturer_spec", "source_ref": URL},
        "winding_resistance_mohm": {
            "value": 52,
            "source_kind": "manufacturer_spec",
            "source_ref": URL,
        },
        "no_load_current_a": {"value": 1.4, "source_kind": "manufacturer_spec", "source_ref": URL},
    },
    "performance": [BENCH],
}
PROP_TABLE = {
    "kind": "prop_coefficients",
    "columns": ["rpm", "advance_ratio_j", "ct", "cp"],
    "rows": [[4000, None, 0.10, 0.04], [6000, 0, 0.12, 0.05], [8000, 0.3, 0.08, 0.04]],
    "reading": "as_printed",
    "source_kind": "measurement",
    "source_ref": "https://m-selig.ae.illinois.edu/props/volume-1/propDB-volume-1.html",
}


def test_new_specs_are_in_the_one_vocabulary() -> None:
    for key, unit in {
        "kv_rpm_per_v": "rpm/V",
        "internal_resistance_mohm": "mOhm",
        "gyro_noise_density_mdps_rthz": "mdps/rtHz",
        "gnss_cep_m": "m",
        "latency_ms": "ms",
    }.items():
        assert COMPONENT_SPECS[key] == unit


def test_tables_parse_and_keep_their_source_and_reading() -> None:
    [table] = parse_performance([BENCH])
    assert table["columns"][0] == "throttle_pct"
    assert table["reading"] == "read_from_image"
    assert table["source_kind"] == "manufacturer_spec" and table["source_ref"] == URL
    assert table["rows"][0][-1] is None  # a figure the source does not print stays empty
    assert table["conditions"] == {"prop": "HQ 5x4.3x3", "voltage_v": 16.8}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"kind": "thermal"}, "kind must be one of"),
        ({"columns": ["thrust_g", "ct"]}, "columns are some of"),
        ({"columns": ["thrust_g", "thrust_g"], "rows": [[1, 2]]}, "each once"),
        ({"rows": [[1, 2]]}, "one value per column"),
        ({"rows": [["a"] * 8]}, "must be a number"),
        ({"rows": [[None] * 8]}, "is empty"),
        ({"reading": "guessed"}, "reading must be one of"),
        ({"source_kind": ""}, "source"),
        ({"rows": [[1.0] * 8] * (MAX_ROWS + 1)}, "at most"),
    ],
)
def test_a_bad_table_is_refused(change: dict[str, Any], message: str) -> None:
    with pytest.raises(CatalogError, match=message):
        parse_performance([{**BENCH, **change}])


def test_a_windmilling_prop_may_print_negative_coefficients() -> None:
    table = {**PROP_TABLE, "rows": [[6000, 0.9, -0.02, -0.01]]}
    assert parse_performance([table])[0]["rows"][0][2] == -0.02
    with pytest.raises(CatalogError, match="must not be negative"):
        parse_performance([{**PROP_TABLE, "rows": [[-6000, 0.9, 0.1, 0.1]]}])


def test_kinds_name_their_columns() -> None:
    assert set(PERFORMANCE_KINDS) == {"motor_bench", "prop_coefficients", "battery_discharge"}


def test_a_component_stores_updates_and_round_trips_its_tables() -> None:
    catalog = SqliteCatalog()
    entry = catalog.register("component", dict(MOTOR), by="test")
    assert entry.performance[0]["kind"] == "motor_bench"
    assert entry.specs["kv_rpm_per_v"].value == 1950
    updated = catalog.update(entry.id, {"performance": [BENCH, PROP_TABLE]}, by="test")
    assert [t["kind"] for t in updated.performance] == ["motor_bench", "prop_coefficients"]
    again = SqliteCatalog()
    import_library(
        export_library(catalog, SqliteMachineLibrary()), again, SqliteMachineLibrary(), by="test"
    )
    assert again.get(entry.name, "component").performance == updated.performance


def test_derived_values_are_fitted_and_say_how() -> None:
    entry = SqliteCatalog().register("component", dict(MOTOR), by="test")
    result = derived_properties(json.loads(json.dumps(entry.as_dict())))
    by = {d["name"]: d for d in result["derived"]}
    assert by["torque_constant"]["value"] == pytest.approx(60 / (2 * math.pi * 1950))
    assert by["thrust_coefficient_kf"]["value"] == pytest.approx(KF, rel=1e-3)
    assert by["thrust_coefficient_kf"]["r2"] == pytest.approx(1.0, abs=1e-6)
    assert by["moment_coefficient_km"]["value"] == pytest.approx(KM, rel=1e-3)
    assert by["max_rotor_speed"]["value"] == pytest.approx(30000 * 2 * math.pi / 60)
    assert by["thrust_coefficient_kf"]["inputs"]["conditions"]["prop"] == "HQ 5x4.3x3"
    assert all(d["formula"] for d in result["derived"])
    # Nothing worked out is written back to the entry.
    assert "derived" not in entry.as_dict()


def test_static_prop_coefficients_average_the_zero_advance_rows() -> None:
    entry = {"name": "p", "family": "other", "performance": parse_performance([PROP_TABLE])}
    by = {d["name"]: d for d in derived_properties(entry)["derived"]}
    assert by["static_thrust_coefficient_ct0"]["value"] == pytest.approx(0.11)
    assert by["static_thrust_coefficient_ct0"]["range"] == [0.10, 0.12]
    assert by["static_power_coefficient_cp0"]["value"] == pytest.approx(0.045)


def test_a_bench_table_without_rpm_gives_no_fit() -> None:
    table = {
        **BENCH,
        "columns": ["throttle_pct", "thrust_g"],
        "rows": [[50, 400], [100, 900], [75, 700]],
    }
    entry = {"name": "m", "performance": parse_performance([table]), "specs": {}}
    assert derived_properties(entry)["derived"] == []


@pytest.fixture
def client() -> Any:
    catalog_routes.init_catalog(SqliteCatalog())
    app = FastAPI()
    app.include_router(catalog_routes.router)
    yield TestClient(app)
    catalog_routes.init_catalog(None)


def test_the_derived_route(client: TestClient) -> None:
    assert client.post("/v1/library/components", json=MOTOR).status_code == 201
    got = client.get(f"/v1/library/components/{MOTOR['name']}/derived")
    assert got.status_code == 200
    names = {d["name"] for d in got.json()["derived"]}
    assert {"torque_constant", "thrust_coefficient_kf", "moment_coefficient_km"} <= names
    assert client.get("/v1/library/components/nope/derived").status_code == 404


@pytest.mark.asyncio
async def test_the_tool_is_a_read_and_gives_the_same_answer_remote(client: TestClient) -> None:
    tool = "library.derived_properties"
    assert tool in READ_ONLY and tool in catalog_tool_ids() and tool in TOOL_RULES

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        response = client.request(request.method, str(request.url.raw_path, "ascii"), json=body)
        return httpx.Response(response.status_code, json=response.json())

    local = LibraryServer(LocalMachineLibrary())
    await local._tools["library.register_component"].handler(dict(MOTOR))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        remote = LibraryServer(RemoteMachineLibrary("http://gw", client=http))
        here = await local._tools[tool].handler({"ref": MOTOR["name"]})
        there = await remote._tools[tool].handler({"ref": MOTOR["name"]})
    assert here == there
    assert any(d["name"] == "thrust_coefficient_kf" for d in here["derived"])
