"""Reference kinds described by one schema table: stock, standards, software, tools, consumables.

The older catalog kinds each have their own dataclass and parser. These share one
shape, so one :class:`ReferenceEntry` and one :func:`parse_reference` serve them all, driven
by :data:`KIND_SCHEMAS`:

- **stock**: a raw material form you can buy in a stated size: a 3 mm carbon fibre plate,
  a 10 x 8 mm carbon tube, a 6061 bar. A material gives properties; stock gives sizes.
- **standard**: a standard or regulation, with its designation, publisher, status, how it
  can be read (free, paid, members) and clause-level entries in our own words, usable as
  requirement templates. Paid text is never copied: a clause carries a summary.
- **software**: software or firmware a design runs or is built with: a flight stack, radio
  or ESC firmware, a configurator, a ground station, a simulator. Its licence (an SPDX
  identifier) is required, because a GPL flight stack and a BSD one are different design
  decisions; ``NONE`` (no licence found: all rights reserved) and ``NOASSERTION`` (custom,
  proprietary or unclear) are SPDX's own words for the rest, with the wording read in
  ``licence_note``.
- **tool**: a tool or fixture a build or test needs: a crimp tool, a thrust stand, a
  continuity tester, a jig, with what it works with and its sourced limits. A wire range
  is two AWG numbers as the maker prints them: ``wire_min_awg`` is the lower number (the
  thickest wire), ``wire_max_awg`` the higher (the thinnest).
- **consumable**: what an assembly uses up: solder, flux, adhesives, thread lockers,
  conformal coatings, potting, thermal pads and pastes, tapes, desiccant, labels,
  sealants, lubricants and cleaners, with chemistry, package and sourced figures
  (temperature range, cure and working time, viscosity, thermal conductivity, dielectric
  strength, strength, size). Temperatures may be negative.

Every entry names its source (``source_kind``, ``source_ref``), the same vocabulary as the
rest of the catalog. A number is a spec in a closed, per-kind table with one unit; each spec
may name its own source and otherwise records the entry's own, so no figure is unsourced.

Layer: stdlib and structlog (twin_core may import nothing above it).
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.parse import urlsplit

import structlog

from twin_core.library.catalog import (
    _NEEDS_REF,
    SOURCE_KINDS,
    CatalogError,
)

logger = structlog.get_logger(__name__)

__all__ = [
    "KIND_SCHEMAS",
    "REFERENCE_KINDS",
    "ReferenceEntry",
    "family_values",
    "parse_reference",
    "reference_search_fields",
    "summarize_reference",
]


@dataclass(frozen=True)
class KindSchema:
    """What one reference kind holds."""

    prefix: str
    plural: str
    #: The field that is this kind's ``family``, and its allowed values.
    family_key: str
    families: tuple[str, ...]
    #: Text fields: name -> required.
    text: dict[str, bool]
    #: Public https links: name -> required.
    urls: dict[str, bool] = field(default_factory=dict)
    #: Lists of short words: name -> lower-case them.
    lists: dict[str, bool] = field(default_factory=dict)
    #: Closed choices: name -> (values, required).
    choices: dict[str, tuple[tuple[str, ...], bool]] = field(default_factory=dict)
    #: Dates (YYYY, YYYY-MM or YYYY-MM-DD): name -> required.
    dates: dict[str, bool] = field(default_factory=dict)
    #: Sourced numbers: key -> unit.
    specs: dict[str, str] = field(default_factory=dict)
    #: Specs that may be zero (a 0 AWG wire).
    zero_ok: frozenset[str] = frozenset()
    #: Specs that may be negative or zero (a temperature).
    signed: frozenset[str] = frozenset()
    #: At least one of these specs is required.
    need_one_spec: tuple[str, ...] = ()
    #: Fields searched as identifiers (a designation, an MPN).
    ids: tuple[str, ...] = ()
    #: Standards only: clause-level entries.
    clauses: bool = False


#: What a piece of software is; the drone software survey's categories.
SOFTWARE_CATEGORIES: tuple[str, ...] = (
    "flight_stack",
    "esc_firmware",
    "rc_firmware",
    "video_firmware",
    "gnss_firmware",
    "rtos",
    "bootloader",
    "configurator",
    "ground_station",
    "companion",
    "protocol_library",
    "driver",
    "simulator",
    "design_tool",
    "payload",
    "mapping",
    "airspace",
    "fleet_cloud",
    "swarm",
    "log_analysis",
    "test_bench",
    "security",
    "education",
    "dataset",
    "open_hardware",
    "other",
)
#: How alive a project is, read from its repository's activity.
SOFTWARE_STATUSES: tuple[str, ...] = (
    "active",
    "maintained-slow",
    "dormant",
    "archived",
    "unverified",
)

KIND_SCHEMAS: dict[str, KindSchema] = {
    "stock": KindSchema(
        prefix="sk",
        plural="stock",
        family_key="form",
        families=(
            "sheet",
            "plate",
            "tube",
            "rod",
            "bar",
            "extrusion",
            "angle",
            "channel",
            "filament",
            "wire",
            "foam",
            "film",
            "other",
        ),
        text={"material": True, "manufacturer": False, "supplier": False, "mpn": False},
        urls={"product_url": False},
        specs={
            "thickness_mm": "mm",
            "width_mm": "mm",
            "length_mm": "mm",
            "height_mm": "mm",
            "diameter_mm": "mm",
            "outer_diameter_mm": "mm",
            "inner_diameter_mm": "mm",
            "wall_mm": "mm",
            "linear_mass_g_per_m": "g/m",
            "areal_mass_g_per_m2": "g/m2",
            "mass_g": "g",
        },
        need_one_spec=(
            "thickness_mm",
            "diameter_mm",
            "outer_diameter_mm",
            "inner_diameter_mm",
            "width_mm",
            "height_mm",
        ),
        ids=("mpn",),
    ),
    "standard": KindSchema(
        prefix="sd",
        plural="standards",
        family_key="domain",
        families=(
            "regulation",
            "aviation",
            "radio",
            "safety",
            "electrical",
            "mechanical",
            "environmental",
            "quality",
            "manufacturing",
            "drawing",
            "software",
            "other",
        ),
        text={"designation": True, "publisher": True, "edition": False, "jurisdiction": False},
        urls={"url": True},
        choices={
            "status": (("current", "superseded", "withdrawn", "draft", "proposed"), True),
            "access": (("free", "paid", "members"), True),
        },
        ids=("designation",),
        clauses=True,
    ),
    "software": KindSchema(
        prefix="sw",
        plural="software",
        family_key="category",
        families=SOFTWARE_CATEGORIES,
        text={
            "maintainer": True,
            "licence": True,
            "licence_note": False,
            "summary": False,
            "latest_release": False,
        },
        urls={"repository_url": True, "homepage": False},
        lists={"languages": False, "supported_hardware": False, "protocols": True},
        choices={"status": (SOFTWARE_STATUSES, False)},
        dates={"release_date": False, "last_activity": False},
    ),
    "consumable": KindSchema(
        prefix="cs",
        plural="consumables",
        family_key="family",
        families=(
            "solder",
            "flux",
            "adhesive",
            "threadlocker",
            "conformal_coating",
            "potting",
            "thermal_interface",
            "tape",
            "desiccant",
            "label",
            "sealant",
            "lubricant",
            "cleaner",
            "other",
        ),
        text={"manufacturer": True, "mpn": False, "chemistry": False, "package": False},
        urls={"product_url": False, "datasheet_url": False},
        specs={
            "temp_min_c": "C",
            "temp_max_c": "C",
            "melting_point_c": "C",
            "cure_time_min": "min",
            "working_time_min": "min",
            "viscosity_cps": "cP",
            "thermal_conductivity_w_mk": "W/m.K",
            "dielectric_strength_kv_mm": "kV/mm",
            "shear_strength_mpa": "MPa",
            "breakaway_torque_nm": "N.m",
            "thickness_mm": "mm",
            "width_mm": "mm",
            "length_m": "m",
            "diameter_mm": "mm",
            "volume_ml": "ml",
            "mass_g": "g",
        },
        signed=frozenset({"temp_min_c", "temp_max_c", "melting_point_c"}),
        ids=("mpn",),
    ),
    "tool": KindSchema(
        prefix="tl",
        plural="tools",
        family_key="category",
        families=(
            "crimp_tool",
            "wire_stripper",
            "soldering",
            "heat_gun",
            "test_equipment",
            "measurement",
            "thrust_stand",
            "programmer_debugger",
            "jig_fixture",
            "power_supply",
            "other",
        ),
        text={"manufacturer": True, "mpn": False},
        urls={"product_url": False},
        lists={"works_with": False},
        specs={
            "wire_min_awg": "AWG",
            "wire_max_awg": "AWG",
            "wire_min_mm2": "mm2",
            "wire_max_mm2": "mm2",
            "max_force_n": "N",
            "max_thrust_n": "N",
            "max_torque_nm": "N.m",
            "max_current_a": "A",
            "max_voltage_v": "V",
            "max_power_w": "W",
            "accuracy_pct": "%",
            "mass_g": "g",
        },
        zero_ok=frozenset({"wire_min_awg", "wire_max_awg"}),
        ids=("mpn",),
    ),
}
REFERENCE_KINDS: tuple[str, ...] = tuple(KIND_SCHEMAS)

_MAX_TEXT = 400
_MAX_WORD = 80
_MAX_LIST = 60
_MAX_CLAUSES = 300
_MAX_CLAUSE_TEXT = 1200
_DATE = re.compile(r"^\d{4}(-\d{2}(-\d{2})?)?$")
#: An SPDX identifier or expression: words, dots, dashes, plus, parentheses, AND/OR/WITH.
_SPDX = re.compile(r"^[A-Za-z0-9.+\-() ]{2,120}$")


@dataclass
class ReferenceEntry:
    id: str
    name: str
    title: str
    kind: str
    family: str
    fields: dict[str, Any] = field(default_factory=dict)
    specs: dict[str, dict[str, Any]] = field(default_factory=dict)
    clauses: list[dict[str, str]] = field(default_factory=list)
    source_kind: str = ""
    source_ref: str = ""
    notes: str = ""
    version: int = 1
    updated_at: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def family_values(kind: str) -> tuple[str, ...]:
    return KIND_SCHEMAS[kind].families


def _text(where: str, raw: Any, required: bool, limit: int = _MAX_TEXT) -> str:
    if raw is None:
        raw = ""
    if not isinstance(raw, str):
        raise CatalogError(f"{where} must be text")
    value = raw.strip()
    if required and not value:
        raise CatalogError(f"{where} is required")
    if len(value) > limit:
        raise CatalogError(f"{where} is at most {limit} characters")
    return value


def _url(where: str, raw: Any, required: bool) -> str:
    text = _text(where, raw, required)
    if not text:
        return ""
    parsed = urlsplit(text)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
    ):
        raise CatalogError(f"{where} must be a public https link without credentials or queries")
    return text


def _words(where: str, raw: Any, lower: bool) -> list[str]:
    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        raise CatalogError(f"{where} must be a list of short strings")
    if len(raw) > _MAX_LIST:
        raise CatalogError(f"at most {_MAX_LIST} {where}")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise CatalogError(f"{where} must be a list of short strings")
        word = item.strip().lower() if lower else item.strip()
        if len(word) > _MAX_WORD:
            raise CatalogError(f"each of {where} is at most {_MAX_WORD} characters")
        if word and word not in out:
            out.append(word)
    return out


def _source_of(where: str, raw: dict[str, Any]) -> tuple[str, str]:
    kind = str(raw.get("source_kind") or "").strip()
    ref = str(raw.get("source_ref") or "").strip()
    if kind not in SOURCE_KINDS:
        raise CatalogError(f"{where} needs a source_kind, one of {', '.join(SOURCE_KINDS)}")
    if kind in _NEEDS_REF and not ref:
        raise CatalogError(f"{where}: a {kind} source needs its source_ref")
    return kind, ref


def _specs(
    schema: KindSchema, raw: Any, entry_source: tuple[str, str]
) -> dict[str, dict[str, Any]]:
    if raw in (None, {}):
        return {}
    if not isinstance(raw, dict):
        raise CatalogError("specs must be an object keyed by spec name")
    out: dict[str, dict[str, Any]] = {}
    for key, item in raw.items():
        unit = schema.specs.get(key)
        if unit is None:
            known = ", ".join(sorted(schema.specs)) or "none"
            raise CatalogError(f"unknown spec '{key}'; known: {known}")
        if not isinstance(item, dict):
            item = {"value": item}
        value = item.get("value")
        if not isinstance(value, int | float) or isinstance(value, bool):
            raise CatalogError(f"spec {key} must be a number")
        if key not in schema.signed and (value < 0 or (value == 0 and key not in schema.zero_ok)):
            raise CatalogError(f"spec {key} must be a positive number")
        given = str(item.get("unit") or unit).strip()
        if given != unit:
            raise CatalogError(f"spec {key} is in {unit}, not {given}")
        if item.get("source_kind"):
            kind, ref = _source_of(f"spec {key}", item)
        else:
            kind, ref = entry_source
        out[key] = {
            "value": float(value),
            "unit": unit,
            "source_kind": kind,
            "source_ref": ref,
            "needs_review": kind == "assumption",
        }
    return out


def _clauses(raw: Any) -> list[dict[str, str]]:
    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        raise CatalogError("clauses must be a list of {id, title, summary}")
    if len(raw) > _MAX_CLAUSES:
        raise CatalogError(f"at most {_MAX_CLAUSES} clauses")
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise CatalogError("each clause must be an object with id, title and summary")
        cid = _text("clause id", item.get("id"), True, 40)
        if cid in seen:
            raise CatalogError(f"clause {cid} is listed twice")
        seen.add(cid)
        out.append(
            {
                "id": cid,
                "title": _text(f"clause {cid} title", item.get("title"), True, 200),
                # Our words: a paid standard's text is never copied into the library.
                "summary": _text(
                    f"clause {cid} summary", item.get("summary"), True, _MAX_CLAUSE_TEXT
                ),
            }
        )
    return out


def parse_reference(kind: str, data: dict[str, Any]) -> dict[str, Any]:
    """Validate one reference entry's fields (all but id, name and bookkeeping)."""
    schema = KIND_SCHEMAS.get(kind)
    if schema is None:
        raise CatalogError(f"kind must be one of {', '.join(REFERENCE_KINDS)}")
    family = str(data.get(schema.family_key) or data.get("family") or "")
    if family not in schema.families:
        raise CatalogError(f"{schema.family_key} must be one of {', '.join(schema.families)}")
    source = _source_of(kind, data)
    raw_fields = data.get("fields")
    given: dict[str, Any] = raw_fields if isinstance(raw_fields, dict) else {}
    pick = {**given, **{k: v for k, v in data.items() if k != "fields"}}
    fields: dict[str, Any] = {}
    for key, required in schema.text.items():
        value = _text(key, pick.get(key), required)
        if key == "licence" and value and not _SPDX.match(value):
            raise CatalogError("licence must be an SPDX identifier, e.g. GPL-3.0-only")
        fields[key] = value
    for key, required in schema.urls.items():
        fields[key] = _url(key, pick.get(key), required)
    for key, lower in schema.lists.items():
        fields[key] = _words(key, pick.get(key), lower)
    for key, (values, required) in schema.choices.items():
        value = str(pick.get(key) or "")
        if (value or required) and value not in values:
            raise CatalogError(f"{key} must be one of {', '.join(values)}")
        fields[key] = value
    for key, required in schema.dates.items():
        value = _text(key, pick.get(key), required, 10)
        if value and not _DATE.match(value):
            raise CatalogError(f"{key} must be YYYY, YYYY-MM or YYYY-MM-DD")
        fields[key] = value
    specs = _specs(schema, data.get("specs"), source)
    if schema.need_one_spec and not any(k in specs for k in schema.need_one_spec):
        raise CatalogError(
            f"a {kind} needs at least one of {', '.join(schema.need_one_spec)} in specs"
        )
    title = _text("title", data.get("title"), True, 300)
    return {
        "title": title,
        "family": family,
        "fields": fields,
        "specs": specs,
        "clauses": _clauses(data.get("clauses")) if schema.clauses else [],
        "source_kind": source[0],
        "source_ref": source[1],
    }


def merge_for_update(entry: ReferenceEntry, changes: dict[str, Any]) -> dict[str, Any]:
    """The entry as a register body with ``changes`` applied; specs merge by key."""
    schema = KIND_SCHEMAS[entry.kind]
    allowed = {
        "title",
        "notes",
        "source_kind",
        "source_ref",
        "specs",
        "clauses",
        schema.family_key,
        *schema.text,
        *schema.urls,
        *schema.lists,
        *schema.choices,
        *schema.dates,
    }
    unknown = set(changes) - allowed
    if unknown:
        raise CatalogError(f"cannot change {', '.join(sorted(unknown))}")
    body: dict[str, Any] = {
        "title": entry.title,
        schema.family_key: entry.family,
        "source_kind": entry.source_kind,
        "source_ref": entry.source_ref,
        **entry.fields,
        "specs": dict(entry.specs),
        "clauses": entry.clauses,
    }
    for key, value in changes.items():
        if key == "specs":
            if not isinstance(value, dict):
                raise CatalogError("specs must be an object keyed by spec name")
            body["specs"] = {**body["specs"], **value}
        elif key != "notes":
            body[key] = value
    return body


def reference_search_fields(entry: ReferenceEntry) -> list[tuple[str, bool, str]]:
    """(label, is_identifier, text) for every searchable field of an entry."""
    schema = KIND_SCHEMAS[entry.kind]
    out: list[tuple[str, bool, str]] = []
    for key, value in entry.fields.items():
        text = " ".join(value) if isinstance(value, list) else str(value or "")
        if text and not key.endswith("url") and key != "homepage":
            out.append((key.replace("_", " "), key in schema.ids, text))
    out.extend(("clause", False, f"{c['id']} {c['title']}") for c in entry.clauses)
    return out


def summarize_reference(entry: ReferenceEntry) -> str:
    """One line: what the entry is, its family, its key fields and its source."""
    schema = KIND_SCHEMAS[entry.kind]
    bits = [
        f"{k.replace('_', ' ')} {v}"
        for k, v in entry.fields.items()
        if isinstance(v, str) and v and not k.endswith("url") and k != "homepage"
    ]
    specs = [f"{k} {s['value']:g} {s['unit']}" for k, s in sorted(entry.specs.items())]
    extra = f"; {len(entry.clauses)} clauses" if entry.clauses else ""
    return (
        f"{entry.title} [{entry.id}] {entry.kind}, {schema.family_key} {entry.family}"
        f"{': ' + ', '.join(bits + specs) if bits or specs else ''}{extra}; "
        f"source: {entry.source_ref or entry.source_kind}"
    )
