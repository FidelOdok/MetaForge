"""The ergonomic limits seed (FORGE-635).

Design limits read from public-domain standards, each cited to its clause or
figure, for the ``ergonomic_limit`` library kind. Nothing here is a default:
an install registers the seed (``POST /v1/library/ergonomic-limits`` or
``library.register_ergonomic_limit``) and every entry is versioned like any
other library entry.

The gateway loads the seed at startup with :func:`seed_ergonomic_limits`,
idempotently by name, so a person's own entry or correction is never replaced.

Today's seed is MIL-STD-1472H (2020). Its criteria are for US military
users, the central 90 percent (95 percent preferred) of males and of
females, which every entry states as its population; ``check_ergonomics``
reports a limit whose population differs from a product's users.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

DATA_DIR = Path(__file__).parent / "data" / "ergonomic_limits"


def seed_documents() -> list[dict[str, Any]]:
    """Each seed file: its ``source`` (document, url, licence) and ``entries``."""
    return [json.loads(p.read_text()) for p in sorted(DATA_DIR.glob("*.json"))]


def seed_entries() -> list[dict[str, Any]]:
    """Every seed entry, ready for ``register("ergonomic_limit", entry)``."""
    return [entry for doc in seed_documents() for entry in doc["entries"]]


def seed_ergonomic_limits(catalog: Any) -> dict[str, list[str]]:
    """Add the seed's limits the catalog lacks. Returns what was added, skipped, failed."""
    from twin_core.library.machine_seed import SEED_ENV

    if (os.environ.get(SEED_ENV) or "").strip().lower() in {"off", "0", "false"}:
        return {"added": [], "skipped": [], "failed": []}
    held = {entry.name for entry in catalog.list("ergonomic_limit", viewer=None)}
    added: list[str] = []
    skipped: list[str] = []
    failed: list[str] = []
    for entry in seed_entries():
        name = str(entry.get("name") or "")
        if name in held:
            skipped.append(name)
            continue
        try:
            catalog.register("ergonomic_limit", entry, by="seed:ergonomic_limits", owner=None)
        except Exception as exc:  # noqa: BLE001 - one bad entry must not stop the rest
            logger.warning("ergonomic_seed_entry_failed", entry=name, error=str(exc))
            failed.append(name)
            continue
        held.add(name)
        added.append(name)
    logger.info("ergonomic_seed_loaded", added=len(added), skipped=len(skipped), failed=len(failed))
    return {"added": added, "skipped": skipped, "failed": failed}
