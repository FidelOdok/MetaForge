"""The stock, standard, software and tool seed (FORGE-445).

Each file in ``data/reference`` is one survey with the day it was checked and the
sources it read; every entry names its own source. Loading is idempotent by kind and
name: an entry the catalog already holds, seeded or entered by a person, is left as it
is, so a person's correction is never overwritten.

Layer: stdlib and structlog (twin_core may import nothing above it).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import structlog

from twin_core.library.machine_seed import SEED_ENV
from twin_core.library.reference_kinds import REFERENCE_KINDS

logger = structlog.get_logger(__name__)

__all__ = ["DATA_DIR", "SEED_AUTHOR", "seed_documents", "seed_reference"]

DATA_DIR = Path(__file__).parent / "data" / "reference"
#: Recorded as the author of every seeded version.
SEED_AUTHOR = "seed:reference"


def seed_documents() -> list[dict[str, Any]]:
    """Each seed file: ``checked``, ``source`` and its ``entries`` (kind + body)."""
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(DATA_DIR.glob("*.json"))]


def seed_reference(catalog: Any) -> dict[str, list[str]]:
    """Add the seed's entries the catalog lacks. Returns what was added, skipped, failed."""
    if (os.environ.get(SEED_ENV) or "").strip().lower() in {"off", "0", "false"}:
        return {"added": [], "skipped": [], "failed": []}
    held = {(k, e.name) for k in REFERENCE_KINDS for e in catalog.list(k, viewer=None)}
    added: list[str] = []
    skipped: list[str] = []
    failed: list[str] = []
    for doc in seed_documents():
        for item in doc.get("entries") or []:
            kind, body = item["kind"], item["body"]
            name = str(body.get("name") or "")
            if (kind, name) in held:
                skipped.append(name)
                continue
            try:
                catalog.register(kind, body, by=SEED_AUTHOR, owner=None)
            except Exception as exc:  # noqa: BLE001 - one bad entry must not stop the rest
                logger.warning("reference_seed_entry_failed", kind=kind, entry=name, error=str(exc))
                failed.append(name)
                continue
            held.add((kind, name))
            added.append(name)
    logger.info("reference_seed_loaded", added=len(added), skipped=len(skipped), failed=len(failed))
    return {"added": added, "skipped": skipped, "failed": failed}
