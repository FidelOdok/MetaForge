"""The protocol seed (FORGE-934).

A new install's library had no protocols, so a component interface's bus was
free text nothing could check. The seed adds the protocols drone and embedded
parts talk over, each citing the specification its facts were read from.
"""

from __future__ import annotations

from typing import Any

import pytest

from twin_core.library import protocol_seed
from twin_core.library.catalog import SqliteCatalog, protocol_for_bus


def _entries() -> list[dict[str, Any]]:
    return [e for doc in protocol_seed.seed_documents() for e in doc["entries"]]


def test_each_seed_file_names_its_source_and_date() -> None:
    docs = protocol_seed.seed_documents()
    assert docs
    assert all(d.get("checked") and d.get("source") for d in docs)


def test_every_protocol_passes_the_catalogs_own_checks() -> None:
    catalog = SqliteCatalog()
    out = protocol_seed.seed_protocols(catalog)
    assert out["failed"] == []
    assert len(out["added"]) == len(_entries()) >= 100


def test_every_protocol_cites_a_public_https_specification() -> None:
    for entry in _entries():
        url = entry["body"]["spec_url"]
        assert url.startswith("https://") and "?" not in url, entry["body"]["name"]


def test_names_and_aliases_are_unique() -> None:
    names = [e["body"]["name"] for e in _entries()]
    aliases = [a for e in _entries() for a in e["body"]["aliases"]]
    assert len(names) == len(set(names))
    assert len(aliases) == len(set(aliases))
    # An alias may repeat its own entry's name, never another protocol's.
    for entry in _entries():
        body = entry["body"]
        assert not (set(body["aliases"]) & (set(names) - {body["name"]})), body["name"]


def test_common_interface_buses_resolve_to_a_seeded_protocol() -> None:
    catalog = SqliteCatalog()
    protocol_seed.seed_protocols(catalog)
    for bus, layer in (
        ("MAVLink", "telemetry_command"),
        ("crsf", "rc_link"),
        ("ELRS", "rc_link"),
        ("sbus", "rc_link"),
        ("DShot", "motor_esc"),
        ("DroneCAN", "bus_peripheral"),
        ("i2c", "bus_peripheral"),
        ("nmea", "gnss"),
        ("SmartAudio", "video_osd"),
    ):
        found = protocol_for_bus(catalog, bus, viewer=None)
        assert found is not None, bus
        assert found.layer == layer, bus


def test_loading_again_adds_nothing_and_keeps_a_persons_entry() -> None:
    catalog = SqliteCatalog()
    first = _entries()[0]["body"]
    mine = {**first, "notes": "my own reading"}
    catalog.register("protocol", mine, by="user:fidel")
    out = protocol_seed.seed_protocols(catalog)
    assert first["name"] in out["skipped"]
    assert protocol_seed.seed_protocols(catalog)["added"] == []
    assert catalog.get(first["name"], "protocol").notes == "my own reading"


def test_the_seed_can_be_turned_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("METAFORGE_LIBRARY_SEED", "off")
    assert protocol_seed.seed_protocols(SqliteCatalog())["added"] == []
