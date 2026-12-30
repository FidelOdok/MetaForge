#!/usr/bin/env python3
"""Report how well a library covers a design scope.

    python scripts/library_scope_coverage.py small_multirotor                 # local gateway
    python scripts/library_scope_coverage.py small_multirotor --gateway URL
    python scripts/library_scope_coverage.py small_multirotor --file components.json --json out.json

Reads component entries (from a gateway's ``/v1/library/components`` or a saved
JSON file), compares them with ``twin_core/library/data/scopes/<scope>.json``
and prints a markdown table. It never writes to the library.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from twin_core.library.scope_coverage import coverage, load_scope, render_markdown  # noqa: E402


def _entries(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, dict):
        raw = raw.get("entries") or raw.get("components") or []
    return [e for e in raw if isinstance(e, dict)]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("scope", help="Scope file name, e.g. small_multirotor")
    parser.add_argument("--gateway", default="http://localhost:8000", help="Gateway base URL")
    parser.add_argument("--file", type=Path, help="Read components from this JSON file instead")
    parser.add_argument("--json", type=Path, help="Also write the full report as JSON here")
    args = parser.parse_args()
    if args.file:
        entries = _entries(json.loads(args.file.read_text("utf-8")))
    else:
        import httpx

        resp = httpx.get(f"{args.gateway.rstrip('/')}/v1/library/components", timeout=60)
        resp.raise_for_status()
        entries = _entries(resp.json())
    report = coverage(load_scope(args.scope), entries)
    if args.json:
        args.json.write_text(json.dumps(report, indent=1), "utf-8")
    sys.stdout.write(render_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
