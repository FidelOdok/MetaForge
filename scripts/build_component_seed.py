"""Build a component model seed file from an openly licensed maker library (FORGE-932).

The seed (``twin_core/library/data/component_models/*.json``) gives a new install a
library of real boards and modules, each with its maker's own 3D model. This script
writes one seed file per source. It is run by hand when a source is added or moved to
a newer commit, and its output is reviewed in a pull request like any other data.

For every STEP file in the source, at one pinned commit, it records:

* the file's commit URL, sha256 and size, so the library fetches exactly this file and
  refuses it if it ever changes (the model is linked, never copied into the repo);
* the source's licence;
* the model's bounding box, measured with OCCT, as the part's length, width and
  height, each citing the file and the commit it was measured from.

Nothing is invented: a maker, part number and product page come from the source's own
naming, and anything the source does not say is left out.

It needs OCCT's Python bindings (``pip install cadquery-ocp``), which the platform's
own environment does not carry, so it runs outside CI:

    python scripts/build_component_seed.py adafruit --commit <sha> --cache /tmp/ada
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import urllib.parse
import urllib.request
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

_REPO = Path(__file__).resolve().parents[1]
OUT_DIR = _REPO / "twin_core" / "library" / "data" / "component_models"
MEASURED_BY = "scripts/build_component_seed.py (OCCT bounding box)"


@dataclass(frozen=True)
class SourceFile:
    """One STEP file of a source, at the pinned commit."""

    path: str  # path inside the repository
    url: str  # the commit URL the library will fetch


@dataclass(frozen=True)
class Source:
    key: str
    repo: str  # owner/name on GitHub
    licence: str
    attribution: str
    list_files: Callable[[str], list[SourceFile]]
    entries: Callable[[str, list[tuple[SourceFile, dict[str, Any]]]], list[dict[str, Any]]]


# -- fetching ------------------------------------------------------------------------------


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "metaforge-component-seed"})
    with urllib.request.urlopen(req, timeout=300) as resp:  # noqa: S310 - fixed https hosts
        return bytes(resp.read())


def github_tree(repo: str, commit: str) -> list[dict[str, Any]]:
    data = json.loads(_get(f"https://api.github.com/repos/{repo}/git/trees/{commit}?recursive=1"))
    if data.get("truncated"):
        raise SystemExit(f"{repo}: the tree listing is truncated; list it another way")
    return list(data["tree"])


def raw_url(repo: str, commit: str, path: str) -> str:
    return f"https://raw.githubusercontent.com/{repo}/{commit}/{urllib.parse.quote(path)}"


def fetch(file: SourceFile, cache: Path) -> Path:
    """The file, downloaded once into ``cache``."""
    target = cache / file.path
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".part")
        tmp.write_bytes(_get(file.url))
        tmp.replace(target)
    return target


# -- measuring -----------------------------------------------------------------------------


def measure(path: str) -> dict[str, Any]:
    """sha256, size, solid count and the tight bounding box (mm) of one STEP file."""
    from OCP.Bnd import Bnd_Box
    from OCP.BRepBndLib import BRepBndLib
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_Reader
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    data = Path(path).read_bytes()
    out: dict[str, Any] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    reader = STEPControl_Reader()
    if reader.ReadFile(path) != IFSelect_RetDone:
        out["error"] = "OCCT could not read the file"
        return out
    reader.TransferRoots()
    shape = reader.OneShape()
    solids = 0
    explorer = TopExp_Explorer(shape, TopAbs_SOLID)
    while explorer.More():
        solids += 1
        explorer.Next()
    box = Bnd_Box()
    BRepBndLib.AddOptimal_s(shape, box, False, False)
    if box.IsVoid():
        out["error"] = "the file holds no geometry"
        return out
    # CornerMin/CornerMax, not Get(): newer OCP builds cannot return Get()'s struct.
    lo, hi = box.CornerMin(), box.CornerMax()
    out["solids"] = solids
    out["extent_mm"] = [
        round(hi.X() - lo.X(), 2),
        round(hi.Y() - lo.Y(), 2),
        round(hi.Z() - lo.Z(), 2),
    ]
    return out


# -- turning a measurement into a library entry --------------------------------------------


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def sized(extent: list[float], ref: str, *, flat: bool) -> tuple[dict[str, Any], str | None]:
    """length, width and height from the box, and the up axis when it can be inferred.

    A board (``flat``) lies flat in its maker's file, so its thinnest direction is its
    height, and the entry says the up axis was inferred. Anything else keeps the file's
    own axes, Z up, because a servo or a tall button has no reliable thinnest-is-up rule.
    """
    axes = ["x", "y", "z"]
    if flat:
        up = min(range(3), key=lambda i: extent[i])
        rule = f"its thinnest axis ({axes[up]}) taken as height"
    else:
        up = 2
        rule = "in the file's own axes, z taken as height"
    across = sorted((i for i in range(3) if i != up), key=lambda i: -extent[i])
    note = f"{ref}; bounding box measured by {MEASURED_BY}, {rule}"

    def value(mm: float) -> dict[str, Any]:
        return {"value": mm, "unit": "mm", "source_kind": "measurement", "source_ref": note}

    specs = {
        "length_mm": value(extent[across[0]]),
        "width_mm": value(extent[across[1]]),
        "height_mm": value(extent[up]),
    }
    return specs, (axes[up] if flat else None)


# -- Adafruit_CAD_Parts -------------------------------------------------------------------

_ADAFRUIT = "adafruit/Adafruit_CAD_Parts"
_UP_INFERRED = (
    "Up axis inferred as the model's thinnest direction; correct it if the part stands upright"
)
_UP_AS_FILED = "Up axis not inferred: the file's own axes are used, z up"
_SIMPLIFIED = "Small parts may be simplified; check fit-critical features against the physical part"
_FAMILY_WORDS: list[tuple[str, str]] = [
    (r"\b(motor|stepper)\b", "motor"),
    (r"\bservo\b", "actuator"),
    (r"\b(battery|lipo|li-?ion)\b", "battery"),
    (r"\b(case|enclosure|mount|bracket|stand)\b", "other"),
    (
        r"\b(button|switch|speaker|buzzer|potentiometer|encoder|connector|jack|laser|diode|fan)\b",
        "electronic",
    ),
]


def adafruit_files(commit: str) -> list[SourceFile]:
    tree = github_tree(_ADAFRUIT, commit)
    return [
        SourceFile(path=e["path"], url=raw_url(_ADAFRUIT, commit, e["path"]))
        for e in tree
        if e["type"] == "blob" and re.search(r"\.(step|stp)$", e["path"], re.I)
    ]


def _family(title: str) -> str:
    for pattern, family in _FAMILY_WORDS:
        if re.search(pattern, title, re.I):
            return family
    return "module"


def adafruit_entries(
    commit: str, measured: list[tuple[SourceFile, dict[str, Any]]]
) -> list[dict[str, Any]]:
    """One entry per Adafruit product number, one model per file.

    A folder is ``<product id> <name>``. A few products are modelled in two folders
    (a revision, or the same board filed twice); they become one entry holding both
    models, named after the more descriptive folder.
    """
    by_product: dict[str, list[tuple[SourceFile, dict[str, Any]]]] = {}
    names: dict[str, list[str]] = {}
    for file, m in measured:
        folder = file.path.split("/", 1)[0]
        match = re.match(r"^(\d+)\s+(.+)$", folder)
        if not match:
            continue
        by_product.setdefault(match.group(1), []).append((file, m))
        # "Adafruit Feather M0 WiFi" is titled "Adafruit ..." once, not twice.
        label = re.sub(r"^adafruit\s+", "", match.group(2).strip(), flags=re.I)
        if label not in names.setdefault(match.group(1), []):
            names[match.group(1)].append(label)
    entries: list[dict[str, Any]] = []
    for product_id, files in sorted(by_product.items(), key=lambda kv: int(kv[0])):
        name = max(sorted(names[product_id]), key=lambda n: len(n.split()))
        family = _family(name)
        flat = family == "module"
        good = [(f, m) for f, m in sorted(files, key=lambda fm: fm[0].path) if "error" not in m]
        if not good:
            continue
        models = []
        for f, m in good:
            filename = f.path.rsplit("/", 1)[-1]
            model: dict[str, Any] = {
                "model_id": slug(filename.rsplit(".", 1)[0]) or "maker_step",
                "version": commit[:8],
                "kind": "cad",
                "engine": "step",
                "entrypoint": filename,
                "usage": (
                    f"Adafruit's own model of product {product_id} ({m['solids']} solids). "
                    "For appearance, placement and fit."
                ),
                "limitations": [
                    _UP_INFERRED if flat else _UP_AS_FILED,
                    _SIMPLIFIED,
                ],
                "artifacts": [
                    {
                        "path": filename,
                        "url": f.url,
                        "sha256": m["sha256"],
                        "size": m["size"],
                        "licence": "MIT",
                        "source_revision": commit,
                    }
                ],
            }
            up_axis = sized(m["extent_mm"], "", flat=flat)[1]
            if up_axis:
                model["up_axis"] = up_axis
            models.append(model)
        # Model ids must be unique within an entry.
        seen: dict[str, int] = {}
        for model in models:
            n = seen.get(model["model_id"], 0)
            seen[model["model_id"]] = n + 1
            if n:
                model["model_id"] = f"{model['model_id']}-{n + 1}"
        first_file, first = good[0]
        ref = f"{_ADAFRUIT}@{commit[:8]} {first_file.path}"
        specs, _ = sized(first["extent_mm"], ref, flat=flat)
        body: dict[str, Any] = {
            "name": f"adafruit-{product_id}-{slug(name)}"[:120],
            "title": f"Adafruit {name} (#{product_id})",
            "family": family,
            "origin": "purchased",
            "manufacturer": "Adafruit Industries",
            "mpn": product_id,
            "datasheet": f"https://www.adafruit.com/product/{product_id}",
            "specs": specs,
            "geometry": {"step_url": first_file.url, "licence": "MIT", "fidelity": "maker_cad"},
            "models": models,
            "notes": (
                "Seeded from adafruit/Adafruit_CAD_Parts (MIT, Copyright (c) Adafruit Industries); "
                "keep the notice with copies. Sizes are the model's bounding box."
            ),
        }
        entries.append({"kind": "component", "body": body})
    return entries


SOURCES: dict[str, Source] = {
    "adafruit": Source(
        key="adafruit",
        repo=_ADAFRUIT,
        licence="MIT",
        attribution="Copyright (c) Adafruit Industries",
        list_files=adafruit_files,
        entries=adafruit_entries,
    ),
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source", choices=sorted(SOURCES))
    parser.add_argument("--commit", required=True, help="the full commit sha to pin")
    parser.add_argument("--cache", required=True, type=Path, help="where downloads are kept")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--limit", type=int, default=0, help="only the first N files (a trial)")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[0-9a-f]{40}", args.commit):
        parser.error("--commit must be a full 40-character sha")

    source = SOURCES[args.source]
    files = source.list_files(args.commit)
    if args.limit:
        files = files[: args.limit]
    print(f"{source.repo}@{args.commit[:8]}: {len(files)} STEP files", file=sys.stderr)
    paths = {}
    for i, f in enumerate(files, 1):
        paths[f] = fetch(f, args.cache)
        if i % 50 == 0:
            print(f"  fetched {i}/{len(files)}", file=sys.stderr)

    # Measurements are kept beside the downloads, by path and size, so a re-run after a
    # change to how entries are written does not measure every file again.
    cache_file = args.cache / "measurements.json"
    known: dict[str, dict[str, Any]] = (
        json.loads(cache_file.read_text()) if cache_file.exists() else {}
    )

    def cache_key(f: SourceFile) -> str:
        return f"{f.path}|{paths[f].stat().st_size}"

    measured: list[tuple[SourceFile, dict[str, Any]]] = [
        (f, known[cache_key(f)]) for f in files if cache_key(f) in known
    ]
    todo = [f for f in files if cache_key(f) not in known]
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(measure, str(paths[f])): f for f in todo}
        for i, fut in enumerate(as_completed(futures), 1):
            f = futures[fut]
            try:
                m = fut.result()
            except Exception as exc:  # noqa: BLE001 - one unreadable file must not stop the rest
                m = {"error": str(exc)}
            if "error" in m:
                print(f"  skipped {f.path}: {m['error']}", file=sys.stderr)
            measured.append((f, m))
            if "error" not in m:
                known[cache_key(f)] = m
            if i % 50 == 0:
                print(f"  measured {i}/{len(todo)}", file=sys.stderr)
    cache_file.write_text(json.dumps(known))

    entries = source.entries(args.commit, measured)
    doc = {
        "checked": date.today().isoformat(),
        "source": f"https://github.com/{source.repo}/tree/{args.commit}",
        "licence": source.licence,
        "attribution": source.attribution,
        "skipped": sorted(f.path for f, m in measured if "error" in m),
        "entries": entries,
    }
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"{source.key}.json"
    out.write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {len(entries)} entries to {out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
