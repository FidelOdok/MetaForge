"""The component model seed (FORGE-932).

Real boards and modules with their makers' own 3D models, so a new install's
component library is not empty: a design can place an actual Adafruit breakout
or Espressif module instead of a drawn box. Each file is one openly licensed
source at one pinned commit, built by ``scripts/build_component_seed.py``.

Every model is a link, never a copy: its commit URL, sha256, size and licence,
so the library fetches exactly that file and refuses it if it changes. Every
size is the model's measured bounding box and cites the file it came from.

Loading is idempotent and never overwrites. An entry is skipped when the
catalog already holds its name, or already holds a part from the same maker
with the same part number (a person's own entry wins over the seed).

Layer: stdlib and structlog (twin_core may import nothing above it).
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import structlog

from twin_core.library.machine_seed import SEED_ENV

logger = structlog.get_logger(__name__)

__all__ = ["DATA_DIR", "SEED_AUTHOR", "seed_component_models", "seed_documents"]

DATA_DIR = Path(__file__).parent / "data" / "component_models"
#: Recorded as the author of every seeded version.
SEED_AUTHOR = "seed:component_models"


def seed_documents() -> list[dict[str, Any]]:
    """Each seed file: ``checked``, ``source``, ``licence`` and its ``entries``."""
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(DATA_DIR.glob("*.json"))]


def _part_key(manufacturer: Any, mpn: Any) -> tuple[str, str] | None:
    maker, number = str(manufacturer or "").strip().lower(), str(mpn or "").strip().lower()
    return (maker, number) if maker and number else None


def seed_component_models(catalog: Any) -> dict[str, list[str]]:
    """Add the seed's components the catalog lacks. Returns what was added, skipped, failed."""
    if (os.environ.get(SEED_ENV) or "").strip().lower() in {"off", "0", "false"}:
        return {"added": [], "skipped": [], "failed": []}
    started = time.monotonic()
    held_names: set[str] = set()
    held_parts: set[tuple[str, str]] = set()
    for comp in catalog.list("component", viewer=None):
        held_names.add(comp.name)
        key = _part_key(getattr(comp, "manufacturer", ""), getattr(comp, "mpn", ""))
        if key:
            held_parts.add(key)

    added: list[str] = []
    skipped: list[str] = []
    failed: list[str] = []
    for doc in seed_documents():
        for entry in doc.get("entries") or []:
            body = entry["body"]
            name = str(body.get("name") or "")
            key = _part_key(body.get("manufacturer"), body.get("mpn"))
            if name in held_names or (key and key in held_parts):
                skipped.append(name)
                continue
            try:
                catalog.register("component", body, by=SEED_AUTHOR, owner=None, relink=False)
            except Exception as exc:  # noqa: BLE001 - one bad entry must not stop the rest
                logger.warning("component_seed_entry_failed", entry=name, error=str(exc))
                failed.append(name)
                continue
            held_names.add(name)
            if key:
                held_parts.add(key)
            added.append(name)
    if added:
        # One pass links the new parts to their makers, instead of one per entry.
        try:
            catalog.relink_organisations(by=SEED_AUTHOR)
        except Exception as exc:  # noqa: BLE001 - links are a convenience, not the seed
            logger.warning("component_seed_relink_failed", error=str(exc))
    logger.info(
        "component_seed_loaded",
        added=len(added),
        skipped=len(skipped),
        failed=len(failed),
        duration_s=round(time.monotonic() - started, 2),
    )
    return {"added": added, "skipped": skipped, "failed": failed}
