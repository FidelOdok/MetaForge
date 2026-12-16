"""The protocol seed (FORGE-934).

The wire and message protocols drone and embedded parts talk over (MAVLink,
MSP, CRSF, SBUS, DShot, DroneCAN, NMEA, RTCM, SmartAudio, ASTM F3411 Remote ID
and more), so a new install's library can name a component interface's bus
with a protocol that cites its specification. Each entry's ``spec_url`` is the
page its facts were read from; where a protocol has no public vendor
specification, the link is the reference source in an open firmware project
and the entry's openness says so.

Loading is idempotent by name: a protocol the catalog already holds, seeded
or entered by a person, is left exactly as it is.

Layer: stdlib and structlog (twin_core may import nothing above it).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import structlog

from twin_core.library.machine_seed import SEED_ENV

logger = structlog.get_logger(__name__)

__all__ = ["DATA_DIR", "SEED_AUTHOR", "seed_documents", "seed_protocols"]

DATA_DIR = Path(__file__).parent / "data" / "protocols"
#: Recorded as the author of every seeded version.
SEED_AUTHOR = "seed:protocols"


def seed_documents() -> list[dict[str, Any]]:
    """Each seed file: ``checked``, ``source`` and its ``entries`` (kind + body)."""
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(DATA_DIR.glob("*.json"))]


def seed_protocols(catalog: Any) -> dict[str, list[str]]:
    """Add the seed's protocols the catalog lacks. Returns what was added, skipped, failed."""
    if (os.environ.get(SEED_ENV) or "").strip().lower() in {"off", "0", "false"}:
        return {"added": [], "skipped": [], "failed": []}
    held = {entry.name for entry in catalog.list("protocol", viewer=None)}
    added: list[str] = []
    skipped: list[str] = []
    failed: list[str] = []
    for doc in seed_documents():
        for entry in doc.get("entries") or []:
            body = entry["body"]
            name = str(body.get("name") or "")
            if name in held:
                skipped.append(name)
                continue
            try:
                catalog.register("protocol", body, by=SEED_AUTHOR, owner=None)
            except Exception as exc:  # noqa: BLE001 - one bad entry must not stop the rest
                logger.warning("protocol_seed_entry_failed", entry=name, error=str(exc))
                failed.append(name)
                continue
            held.add(name)
            added.append(name)
    logger.info("protocol_seed_loaded", added=len(added), skipped=len(skipped), failed=len(failed))
    return {"added": added, "skipped": skipped, "failed": failed}
