"""The component model seed (FORGE-932).

A new install's component library held only what someone registered by hand,
so a design could not place a real breakout or module with its maker's model.
The seed adds openly licensed makers' boards, each model linked by commit URL
and pinned by sha256, each size measured from the model and citing it.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from typing import Any

import pytest

from twin_core.library import component_seed
from twin_core.library.catalog import SqliteCatalog
from twin_core.library.licences import ACCEPTED_LICENCES

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "build_component_seed.py"


def _builder() -> Any:
    spec = importlib.util.spec_from_file_location("build_component_seed", _SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # its dataclasses look their module up here
    spec.loader.exec_module(module)
    return module


def _entries() -> list[dict[str, Any]]:
    return [e for doc in component_seed.seed_documents() for e in doc["entries"]]


def test_each_seed_file_names_its_source_licence_and_date() -> None:
    docs = component_seed.seed_documents()
    assert docs
    for doc in docs:
        assert doc["checked"] and doc["source"].startswith("https://")
        assert doc["licence"] in ACCEPTED_LICENCES
        assert re.search(r"/tree/[0-9a-f]{40}$", doc["source"]), "pinned to a commit"


def test_every_model_is_a_pinned_link_never_a_copy() -> None:
    for entry in _entries():
        body = entry["body"]
        assert body["models"], body["name"]
        for model in body["models"]:
            for art in model["artifacts"]:
                assert art["url"].startswith("https://")
                assert re.fullmatch(r"[0-9a-f]{40}", art["source_revision"])
                assert art["source_revision"] in art["url"], "the URL names the pinned commit"
                assert re.fullmatch(r"[0-9a-f]{64}", art["sha256"])
                assert art["size"] > 0
                assert art["licence"] in ACCEPTED_LICENCES


def test_every_size_is_measured_and_cites_the_file() -> None:
    for entry in _entries():
        specs = entry["body"]["specs"]
        for key in ("length_mm", "width_mm", "height_mm"):
            value = specs[key]
            assert value["source_kind"] == "measurement"
            assert value["value"] > 0
            assert "bounding box" in value["source_ref"]
            assert re.search(r"@[0-9a-f]{8} ", value["source_ref"]), "names the commit"


def test_every_entry_passes_the_catalogs_own_checks() -> None:
    catalog = SqliteCatalog()
    out = component_seed.seed_component_models(catalog)
    assert out["failed"] == []
    assert len(out["added"]) == len(_entries())
    first = _entries()[0]["body"]
    stored = catalog.get(first["name"], "component")
    assert stored.mpn == first["mpn"] and stored.models


def test_loading_again_adds_nothing() -> None:
    catalog = SqliteCatalog()
    component_seed.seed_component_models(catalog)
    assert component_seed.seed_component_models(catalog)["added"] == []


def test_a_persons_entry_for_the_same_part_wins() -> None:
    catalog = SqliteCatalog()
    seeded = _entries()[0]["body"]
    catalog.register(
        "component",
        {
            "name": "my-own-name-for-it",
            "family": seeded["family"],
            "origin": "purchased",
            "manufacturer": seeded["manufacturer"],
            "mpn": seeded["mpn"],
        },
        by="user:fidel",
    )
    out = component_seed.seed_component_models(catalog)
    assert seeded["name"] in out["skipped"]


def test_the_seed_can_be_turned_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("METAFORGE_LIBRARY_SEED", "off")
    assert component_seed.seed_component_models(SqliteCatalog())["added"] == []


# -- the builder's own logic (no OCCT, no network) ------------------------------------------


def test_a_flat_board_takes_its_thinnest_axis_as_height() -> None:
    specs, up = _builder().sized([22.86, 3.1, 27.94], "ref", flat=True)
    assert up == "y"
    sizes = [specs[k]["value"] for k in ("length_mm", "width_mm", "height_mm")]
    assert sizes == [27.94, 22.86, 3.1]


def test_anything_else_keeps_the_files_own_axes() -> None:
    specs, up = _builder().sized([31.3, 12.0, 30.68], "ref", flat=False)
    assert up is None
    assert specs["height_mm"]["value"] == 30.68
    assert "z taken as height" in specs["height_mm"]["source_ref"]


def test_adafruit_folders_become_one_entry_each_with_unique_model_ids() -> None:
    b = _builder()
    commit = "9f2a89f3d5c3491886d58cb7fe83385417563cf4"
    m = {"sha256": "a" * 64, "size": 10, "solids": 3, "extent_mm": [25.4, 17.78, 4.5]}
    url = f"https://x/{commit}/"
    measured = [
        (b.SourceFile("1085 ADS1115 ADC/ADS1115.step", url + "a"), m),
        (b.SourceFile("1085 ADS1115 ADC/ads1115.STEP", url + "b"), m),
        (b.SourceFile("471 Arcade Button 30mm/471 Arcade Button.step", url + "c"), m),
        (b.SourceFile("no id here/thing.step", url + "d"), m),
        (b.SourceFile("99 Broken/broken.step", url + "e"), {"error": "unreadable"}),
    ]
    entries = {e["body"]["name"]: e["body"] for e in b.adafruit_entries(commit, measured)}
    assert set(entries) == {"adafruit-1085-ads1115-adc", "adafruit-471-arcade-button-30mm"}
    adc = entries["adafruit-1085-ads1115-adc"]
    assert adc["mpn"] == "1085" and adc["family"] == "module"
    assert adc["datasheet"] == "https://www.adafruit.com/product/1085"
    ids = [mdl["model_id"] for mdl in adc["models"]]
    assert len(ids) == 2 and len(set(ids)) == 2
    button = entries["adafruit-471-arcade-button-30mm"]
    assert button["family"] == "electronic"
    assert "up_axis" not in button["models"][0]


def test_a_product_modelled_in_two_folders_is_one_entry_with_both_models() -> None:
    b = _builder()
    commit = "9f2a89f3d5c3491886d58cb7fe83385417563cf4"
    m = {"sha256": "a" * 64, "size": 10, "solids": 3, "extent_mm": [33.0, 18.0, 4.0]}
    url = f"https://x/{commit}/"
    measured = [
        (b.SourceFile("2590 Metro Mini/2590 Metro Mini.step", url + "a"), m),
        (b.SourceFile("2590 Metro Mini V2/2590 Metro Mini V2.step", url + "b"), m),
        (b.SourceFile("3010 Adafruit Feather M0 WiFi/f.step", url + "c"), m),
    ]
    entries = [e["body"] for e in b.adafruit_entries(commit, measured)]
    assert [e["mpn"] for e in entries] == ["2590", "3010"]
    assert entries[0]["title"] == "Adafruit Metro Mini V2 (#2590)"
    assert len(entries[0]["models"]) == 2
    assert entries[1]["title"] == "Adafruit Feather M0 WiFi (#3010)"


def test_no_two_seeded_entries_share_a_part_number() -> None:
    keys = [(e["body"]["manufacturer"], e["body"]["mpn"]) for e in _entries()]
    assert len(keys) == len(set(keys))
