"""Processes and materials as library data (FORGE-451, FORGE-446).

The machine library says what a person's machines can do. This says what a
manufacturing *technique* can do (its design rules and achievable tolerance)
and what a *material* is (its properties), so process ranking, the DFM review
and the flow generator read them instead of re-sourcing them every run.

Two entry kinds, one store:

* a **process** ("cnc_milling", "fdm", "laser_cutting") with its family, the
  machine kinds that run it, the material families it can make, and its
  rules: limits in exactly the vocabulary ``check_manufacturability`` reads
  (wall thickness, hole diameter, inside corner and bend radii, draft,
  overhang, feature size, envelope) plus achievable tolerance. A rule may
  apply only to one material family (aluminium walls differ from ABS).
* a **material** ("aluminium_6061_t6") with its family, designation, forms
  and typed properties: density, stiffness, strengths, elongation, thermal
  figures and cost per kg, with the orthotropic pair for woods and sheet
  goods.

The rules of the machine library hold here too: every value has a fixed
unit and a source; ``standard``, ``datasheet``, ``manufacturer_spec``,
``supplier`` and ``measurement`` need a reference; an ``assumption`` is
flagged for review; nothing is defaulted; every change keeps the previous
version. No property or rule ships built in: entries are recorded with
their sources.

FORGE-631 adds a fourth kind, an **appearance**: a colour, material and
finish (CMF) specification an industrial designer picks for a part: the
finish ("anodised", "powder_coated", "moulded_in_colour"), a colour named in
a colour system (a RAL or Pantone code, or a supplier's own name) with the
sRGB value used to show it on screen and its source, a texture standard
reference, measurable surface properties (gloss, coating thickness,
roughness) and the material and process names it applies to.

FORGE-635 adds a fifth, an **ergonomic limit**: a design limit for a
feature people touch, press, reach or lift (the same kinds and units the
``check_ergonomics`` skill reads), with what it applies to, the population
it describes, and its source (a public-domain standard or survey, cited to
the section or table). The industrial design phase passes them to that
skill; none is built in.

FORGE-934 adds a sixth, a **protocol**: a wire or message protocol parts talk
over (MAVLink, CRSF, DShot, SBUS, DroneCAN, NMEA, RTCM...), with its layer
(telemetry and command, RC link, motor/ESC, peripheral bus, GNSS, ...), what
it carries, its transport, who owns the specification, a public https link to
it (the entry's source), how open it is, and the lower-case words a
component's interface ``bus`` may use for it. :func:`protocol_for_bus` reads a
component's interface bus as one of them.

FORGE-445 adds four reference kinds that share one schema-driven shape
(``twin_core.library.reference_kinds``): **stock** (raw material forms in buyable
sizes), **standard** (standards and regulations with clause summaries), **software**
(firmware and software with its SPDX licence) and **tool** (tools and fixtures with
what they work with and their sourced limits).

Layer: stdlib and structlog (twin_core may import nothing above it).
"""

from __future__ import annotations

import builtins
import hashlib
import json
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import structlog

from twin_core.library.licences import ACCEPTED_LICENCES, is_accepted, normalise_licence
from twin_core.library.machines import MACHINE_KINDS
from twin_core.library.organisations import (
    OrganisationEntry,
    OrganisationError,
    org_key,
    parse_organisation,
)
from twin_core.library.viewer import FROM_CONTEXT, resolve

logger = structlog.get_logger(__name__)

__all__ = [
    "MATERIAL_FAMILIES",
    "MATERIAL_FORMS",
    "MATERIAL_PROPERTIES",
    "PROCESS_FAMILIES",
    "RULE_KINDS",
    "SOURCE_KINDS",
    "CatalogError",
    "CatalogNotFoundError",
    "SqliteCatalog",
    "ERGONOMIC_KINDS",
    "ErgonomicLimitEntry",
    "summarize_ergonomic_limit",
    "PROTOCOL_LAYERS",
    "PROTOCOL_OPENNESS",
    "ProtocolEntry",
    "parse_protocol",
    "protocol_for_bus",
    "summarize_protocol",
    "APPEARANCE_FINISHES",
    "APPEARANCE_PROPERTIES",
    "COLOUR_SYSTEMS",
    "AppearanceEntry",
    "summarize_appearance",
    "COMPONENT_FAMILIES",
    "COMPONENT_ORIGINS",
    "COMPONENT_SPECS",
    "ComponentEntry",
    "summarize_component",
    "summarize_material",
    "summarize_process",
]

SOURCE_KINDS: tuple[str, ...] = (
    "measurement",
    "standard",
    "datasheet",
    "manufacturer_spec",
    "supplier",
    "user",
    "assumption",
)
_NEEDS_REF = ("measurement", "standard", "datasheet", "manufacturer_spec", "supplier")

#: FORGE-929 (R7): a component's size or spec worked out rather than read. It names how
#: (``method``), what from (its ``source_ref``: an image ref, a similar part's entry, a
#: package code) and how sure (``confidence``, 0 to 1). Always needs review, and never
#: replaces a value that has a real source.
ESTIMATE = "estimate"
#: ``printed``: a size stated in a listing or the person's text whose quote
#: scale.resolve checked against that text (FORGE-926).
ESTIMATE_METHODS: tuple[str, ...] = ("printed", "package_nominal", "similar_part", "photo")

#: FORGE-929 (R7): how faithful a part's geometry is, best first. A better model always
#: replaces a worse one, never the other way round.
GEOMETRY_FIDELITY: tuple[str, ...] = (
    "maker_cad",
    "datasheet_built",
    "kicad_generic",
    "photo_estimate",
    "outline",
)

#: Colour words: a colour seen in a photo is appearance, never a material (R7).
_COLOUR_WORDS = frozenset(
    {
        "black", "white", "grey", "gray", "silver", "gold", "red", "green", "blue",
        "yellow", "orange", "purple", "brown", "beige", "transparent", "clear",
        "matte black", "glossy black", "dark grey", "light grey",
    }
)  # fmt: skip

PROCESS_FAMILIES: tuple[str, ...] = (
    "additive",
    "subtractive",
    "cutting",
    "forming",
    "joining",
    "moulding",
    "casting",
    "pcb_fabrication",
    "pcb_assembly",
    "finishing",
    "other",
)
MATERIAL_FAMILIES: tuple[str, ...] = (
    "metal",
    "polymer",
    "filament",
    "resin",
    "wood",
    "sheet_good",
    "composite",
    "laminate",
    "ceramic",
    "elastomer",
    "other",
)
MATERIAL_FORMS: tuple[str, ...] = (
    "sheet",
    "plate",
    "bar",
    "rod",
    "tube",
    "extrusion",
    "block",
    "filament",
    "resin",
    "powder",
    "pellet",
    "board",
    "other",
)

#: FORGE-449: mechanical COTS part families; module, battery and electronic (2026-11-11)
#: hold bought electronics, so a part researched once is found again by the next project.
COMPONENT_FAMILIES: tuple[str, ...] = (
    "screw",
    "nut",
    "washer",
    "bearing",
    "bushing",
    "standoff",
    "pin",
    "retaining_ring",
    "shaft_collar",
    "linear_rail",
    "linear_bearing",
    "profile_extrusion",
    "hinge",
    "slide",
    "gear",
    "pulley",
    "belt",
    "spring",
    "actuator",
    "motor",
    "module",
    "battery",
    "electronic",
    "other",
)
#: Families whose part is a body with a length, width and height (a board, a module, a
#: cell). Its height is always ``height_mm``; ``thickness_mm`` is for plates and washers.
BODY_FAMILIES: tuple[str, ...] = ("module", "battery", "electronic")
#: An interface's bus and direction, the same words the Imagine studio's parts use.
INTERFACE_DIRS: tuple[str, ...] = ("in", "out", "bi")
MAX_INTERFACES = 32
#: "standard": dimensions from a standard's table, geometry generated from them;
#: "purchased": a supplier's part with its own CAD.
COMPONENT_ORIGINS: tuple[str, ...] = ("standard", "purchased")

#: Typed component specs; a key outside this table is refused.
COMPONENT_SPECS: dict[str, str] = {
    "nominal_diameter_mm": "mm",
    "thread_pitch_mm": "mm",
    "length_mm": "mm",
    "head_diameter_mm": "mm",
    "head_height_mm": "mm",
    "socket_size_mm": "mm",
    "socket_depth_mm": "mm",
    "width_across_flats_mm": "mm",
    "height_mm": "mm",
    "inner_diameter_mm": "mm",
    "outer_diameter_mm": "mm",
    "thickness_mm": "mm",
    "bore_mm": "mm",
    "width_mm": "mm",
    "dynamic_load_kn": "kN",
    "static_load_kn": "kN",
    "fatigue_load_limit_kn": "kN",
    "reference_speed_rpm": "rpm",
    "limiting_speed_rpm": "rpm",
    "mass_kg": "kg",
    "travel_mm": "mm",
    "force_n": "N",
    "torque_nm": "N m",
    "voltage_v": "V",
    "capacity_mah": "mAh",
    # Electronic parts (a regulator, an LED driver, a sensor): one value per
    # spec, a range as its min and max; read from the datasheet, never defaulted.
    "input_voltage_min_v": "V",
    "input_voltage_max_v": "V",
    "output_voltage_v": "V",
    "output_current_a": "A",
    "current_limit_a": "A",
    "supply_current_ma": "mA",
    "switching_frequency_khz": "kHz",
    "power_w": "W",
    "operating_temp_min_c": "C",
    "operating_temp_max_c": "C",
    # FORGE-936: performance figures any analysis can use (sizing, power and
    # thermal budgets, simulation, estimator tuning), each as printed by its source.
    # Motors.
    "kv_rpm_per_v": "rpm/V",
    "winding_resistance_mohm": "mOhm",
    "no_load_current_a": "A",
    "peak_current_a": "A",
    # Batteries and cells.
    "internal_resistance_mohm": "mOhm",
    "max_continuous_discharge_a": "A",
    "nominal_voltage_v": "V",
    # Propellers.
    "pitch_mm": "mm",
    "blade_count": "count",
    # IMUs (a flight controller's, or the chip's own entry).
    "gyro_noise_density_mdps_rthz": "mdps/rtHz",
    "gyro_range_dps": "deg/s",
    "accel_noise_density_ug_rthz": "ug/rtHz",
    "accel_range_g": "g",
    "output_data_rate_max_hz": "Hz",
    # GNSS receivers.
    "gnss_cep_m": "m",
    "update_rate_hz": "Hz",
    "time_to_first_fix_cold_s": "s",
    "time_to_first_fix_hot_s": "s",
    # Links, rangefinders and lidar.
    "latency_ms": "ms",
    "throughput_mbps": "Mbit/s",
    "transmit_power_mw": "mW",
    "range_km": "km",
    "range_accuracy_mm": "mm",
    # Connectors, contacts and wire (FORGE-938): what a harness is built from.
    "rated_current_a": "A",
    "rated_voltage_v": "V",
    "contact_resistance_mohm": "mohm",
    "pin_count": "count",
    "mating_cycles": "cycles",
    # A wire range as the maker prints it: min is the lower AWG number (thickest wire).
    "wire_min_awg": "AWG",
    "wire_max_awg": "AWG",
    "conductor_strands": "count",
}
#: Specs that may be zero or below (a minimum operating temperature of -40 C).
SIGNED_SPECS: frozenset[str] = frozenset({"operating_temp_min_c", "operating_temp_max_c"})
#: A range given as two specs: the first may not be above the second.
SPEC_RANGES: tuple[tuple[str, str], ...] = (
    ("input_voltage_min_v", "input_voltage_max_v"),
    ("operating_temp_min_c", "operating_temp_max_c"),
    ("wire_min_awg", "wire_max_awg"),
)

#: FORGE-631: how a surface is finished.
APPEARANCE_FINISHES: tuple[str, ...] = (
    "as_made",
    "painted",
    "powder_coated",
    "anodised",
    "plated",
    "moulded_in_colour",
    "printed",
    "textured",
    "polished",
    "brushed",
    "bead_blasted",
    "other",
)
#: Where a colour's name comes from. A screen sRGB of a RAL or Pantone code
#: is an approximation and is sourced like any other value.
COLOUR_SYSTEMS: tuple[str, ...] = ("ral", "pantone", "ncs", "supplier", "custom")

#: Measurable surface properties, plus the two render parameters (which
#: describe how it is drawn, not the part, so they are usually a user's
#: choice or an assumption). Each has one unit; ``-`` values are 0..1.
APPEARANCE_PROPERTIES: dict[str, str] = {
    "gloss_gu_60": "GU",
    "coating_thickness_um": "um",
    "surface_roughness_ra_um": "um",
    "render_roughness": "-",
    "render_metallic": "-",
}

_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")

#: FORGE-635: the feature kinds an ergonomic limit can bound, each with its
#: one unit. Must match ``check_ergonomics``' ``UNITS`` (a test pins it).
ERGONOMIC_KINDS: dict[str, str] = {
    "grip_diameter": "mm",
    "grip_width": "mm",
    "handle_length": "mm",
    "finger_clearance": "mm",
    "button_size": "mm",
    "actuation_force": "N",
    "operating_height": "mm",
    "reach_distance": "mm",
    "product_mass": "kg",
}

#: FORGE-934: the layer a protocol works at; ``family`` filters by it.
PROTOCOL_LAYERS: tuple[str, ...] = (
    "telemetry_command",
    "rc_link",
    "motor_esc",
    "bus_peripheral",
    "gnss",
    "video_osd",
    "companion_middleware",
    "logging",
    "regulatory",
    "other",
)
#: FORGE-934: how open a protocol's specification is.
PROTOCOL_OPENNESS: tuple[str, ...] = (
    "open-spec",
    "open-source-defined",
    "vendor-published",
    "standard-paid",
    "closed",
)
#: Longest used_by / alias word, and how many of each.
_MAX_PROTOCOL_WORD = 80
_MAX_PROTOCOL_LIST = 40

#: Rule kinds, the same vocabulary as check_manufacturability, plus tolerance.
#: Each has one unit; a rule in another unit is refused.
RULE_KINDS: dict[str, str] = {
    "wall_thickness": "mm",
    "hole_diameter": "mm",
    "inside_corner_radius": "mm",
    "bend_radius": "mm",
    "draft_angle": "deg",
    "overhang_angle": "deg",
    "feature_size": "mm",
    "envelope": "mm",
    "tolerance": "mm",
}


@dataclass(frozen=True)
class _Prop:
    unit: str
    description: str


#: Material properties the library knows. ``cost_per_kg`` carries its
#: currency in the unit ("GBP/kg"); everything else has one fixed unit.
MATERIAL_PROPERTIES: dict[str, _Prop] = {
    "density_kg_m3": _Prop("kg/m3", "density"),
    "youngs_modulus_mpa": _Prop("MPa", "elastic modulus (along the grain for wood)"),
    "youngs_modulus_across_mpa": _Prop("MPa", "elastic modulus across the grain"),
    "poisson_ratio": _Prop("-", "Poisson's ratio"),
    "yield_strength_mpa": _Prop("MPa", "yield (0.2% proof) strength"),
    "ultimate_strength_mpa": _Prop("MPa", "ultimate tensile strength"),
    "yield_strength_across_mpa": _Prop("MPa", "yield strength across the grain"),
    "fatigue_strength_mpa": _Prop("MPa", "fatigue strength (state the cycle count in the source)"),
    # Timber and panels have no yield point: their design strengths are
    # bending (f_m) and tension across the grain (f_t,90), not yield.
    "bending_strength_mpa": _Prop("MPa", "bending strength (along the grain or main axis)"),
    "bending_strength_across_mpa": _Prop("MPa", "bending strength across the grain or minor axis"),
    "tensile_strength_across_mpa": _Prop("MPa", "tension strength across the grain"),
    "elongation_pct": _Prop("%", "elongation at break"),
    "thermal_conductivity_w_mk": _Prop("W/mK", "thermal conductivity"),
    "cte_um_mk": _Prop("um/mK", "coefficient of thermal expansion"),
    "max_service_temp_c": _Prop("C", "highest continuous service temperature"),
    "melting_point_c": _Prop("C", "melting or glass transition point (say which in the source)"),
    "cost_per_kg": _Prop("<currency>/kg", "price per kg, e.g. unit GBP/kg"),
}

_COST_UNIT = re.compile(r"^[A-Z]{3}/kg$")
_NAME = re.compile(r"^[a-z0-9][a-z0-9_\-]{1,63}$")


class CatalogError(ValueError):
    """An entry or value that does not pass the library's rules."""


class CatalogPermissionError(CatalogError):
    """The entry is shared library data; an account may read it, not change it."""


class CatalogNotFoundError(KeyError):
    """No entry with that id or name."""


@dataclass(frozen=True)
class Sourced:
    value: float
    unit: str
    source_kind: str
    source_ref: str = ""
    needs_review: bool = False
    #: An estimate's method (ESTIMATE_METHODS) and confidence, 0 to 1 (FORGE-929).
    method: str = ""
    confidence: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _source(where: str, raw: dict[str, Any]) -> tuple[str, str]:
    nested = raw.get("source")
    src: dict[str, Any] = nested if isinstance(nested, dict) else raw
    kind = str(src.get("source_kind") or src.get("kind") or "").strip()
    ref = str(src.get("source_ref") or src.get("ref") or "").strip()
    if kind not in SOURCE_KINDS:
        raise CatalogError(f"{where} needs a source kind, one of {', '.join(SOURCE_KINDS)}")
    if kind in _NEEDS_REF and not ref:
        raise CatalogError(f"{where}: a {kind} source needs its reference")
    return kind, ref


def _number(where: str, value: Any, *, allow_zero: bool = False) -> float:
    ok = isinstance(value, int | float) and not isinstance(value, bool)
    if not ok or value < 0 or (value == 0 and not allow_zero):
        raise CatalogError(f"{where} must be a positive number")
    return float(value)


def parse_properties(raw: Any) -> dict[str, Sourced]:
    if raw in (None, {}):
        return {}
    if not isinstance(raw, dict):
        raise CatalogError("properties must be an object keyed by property name")
    out: dict[str, Sourced] = {}
    for key, item in raw.items():
        spec = MATERIAL_PROPERTIES.get(key)
        if spec is None:
            raise CatalogError(
                f"unknown property '{key}'; known: {', '.join(sorted(MATERIAL_PROPERTIES))}"
            )
        if not isinstance(item, dict):
            raise CatalogError(f"property {key} must be an object with value, unit and source")
        unit = str(item.get("unit") or spec.unit).strip()
        if key == "cost_per_kg":
            if not _COST_UNIT.match(unit):
                raise CatalogError("cost_per_kg needs its currency in the unit, e.g. GBP/kg")
        elif unit != spec.unit:
            raise CatalogError(f"property {key} is in {spec.unit}, not {unit}")
        value = _number(f"property {key}", item.get("value"), allow_zero=key == "poisson_ratio")
        kind, ref = _source(f"property {key}", item)
        out[key] = Sourced(value, unit, kind, ref, kind == "assumption")
    return out


def parse_specs(raw: Any) -> dict[str, Sourced]:
    """Component specs: known names, fixed units, a source on each."""
    if raw in (None, {}):
        return {}
    if not isinstance(raw, dict):
        raise CatalogError("specs must be an object keyed by spec name")
    out: dict[str, Sourced] = {}
    for key, item in raw.items():
        unit = COMPONENT_SPECS.get(key)
        if unit is None:
            raise CatalogError(f"unknown spec '{key}'; known: {', '.join(sorted(COMPONENT_SPECS))}")
        if not isinstance(item, dict):
            raise CatalogError(f"spec {key} must be an object with value, unit and source")
        if str(item.get("unit") or unit).strip() != unit:
            raise CatalogError(f"spec {key} is in {unit}")
        if key in SIGNED_SPECS:
            value = _finite(f"spec {key}", item.get("value"))
        else:
            value = _number(f"spec {key}", item.get("value"))
        nested = item.get("source")
        src_kind = (nested if isinstance(nested, dict) else item).get("source_kind")
        if str(src_kind or "") == ESTIMATE:
            out[key] = _estimate(f"spec {key}", value, unit, item)
            continue
        kind, ref = _source(f"spec {key}", item)
        out[key] = Sourced(value, unit, kind, ref, kind == "assumption")
    for low, high in SPEC_RANGES:
        if low in out and high in out and out[low].value > out[high].value:
            raise CatalogError(
                f"spec {low} ({out[low].value:g}) is above {high} ({out[high].value:g})"
            )
    return out


def _estimate(where: str, value: float, unit: str, item: dict[str, Any]) -> Sourced:
    """A component spec worked out rather than read: method, basis and confidence."""
    nested = item.get("source")
    src: dict[str, Any] = nested if isinstance(nested, dict) else item
    method = str(src.get("method") or "").strip()
    if method not in ESTIMATE_METHODS:
        raise CatalogError(
            f"{where}: an estimate needs a method, one of {', '.join(ESTIMATE_METHODS)}"
        )
    basis = str(src.get("source_ref") or src.get("ref") or src.get("basis") or "").strip()
    if not basis:
        raise CatalogError(
            f"{where}: an estimate needs its basis in source_ref (an image ref, a similar "
            "part's entry or a package code)"
        )
    confidence = src.get("confidence")
    if (
        not isinstance(confidence, int | float)
        or isinstance(confidence, bool)
        or not 0.0 <= float(confidence) <= 1.0
    ):
        raise CatalogError(f"{where}: an estimate needs a confidence between 0 and 1")
    return Sourced(value, unit, ESTIMATE, basis, True, method, round(float(confidence), 3))


def _is_real_source(spec: Sourced) -> bool:
    """A value read from a source (not worked out, not assumed)."""
    return spec.source_kind not in (ESTIMATE, "assumption")


def merge_specs(current: dict[str, Sourced], incoming: dict[str, Sourced]) -> dict[str, Sourced]:
    """``incoming`` over ``current``, refusing an estimate over a sourced value (R7)."""
    refused = [
        f"{key} ({current[key].source_kind}: {current[key].source_ref or 'no reference'})"
        for key, spec in incoming.items()
        if spec.source_kind == ESTIMATE and key in current and _is_real_source(current[key])
    ]
    if refused:
        raise CatalogError(
            "an estimate never replaces a sourced value; these are sourced already: "
            + ", ".join(refused)
        )
    return {**current, **incoming}


def check_material(material: Any) -> str:
    """A material name, refusing a colour (a colour is appearance, R7)."""
    name = str(material or "").strip().lower()
    if name in _COLOUR_WORDS:
        raise CatalogError(
            f"'{name}' is a colour, not a material: record it as the part's appearance "
            "and give the material it is made of, or leave material empty"
        )
    return name


def fidelity_rank(geometry: dict[str, Any]) -> int | None:
    """0 for the best fidelity; ``None`` when the geometry states none."""
    fid = geometry.get("fidelity") if isinstance(geometry, dict) else None
    return GEOMETRY_FIDELITY.index(fid) if fid in GEOMETRY_FIDELITY else None


def check_fidelity_replacement(current: dict[str, Any], incoming: dict[str, Any]) -> None:
    """Refuse geometry that is less faithful than what the entry has (R7)."""
    old, new = fidelity_rank(current), fidelity_rank(incoming)
    if old is not None and new is not None and new > old:
        raise CatalogError(
            f"the entry's geometry is {current['fidelity']}; {incoming['fidelity']} is less "
            "faithful and never replaces it"
        )


#: Geometry fidelities that are an estimate of the part (R8).
ESTIMATED_GEOMETRY = frozenset({"photo_estimate"})
ESTIMATE_DECISIONS = ("accept", "reject")


def estimate_basis(entry: Any) -> dict[str, Any]:
    """What on a component is an estimate, with its value: a change re-opens review."""
    basis: dict[str, Any] = {
        key: spec.value for key, spec in sorted(entry.specs.items()) if spec.source_kind == ESTIMATE
    }
    geometry = entry.geometry or {}
    if geometry.get("fidelity") in ESTIMATED_GEOMETRY:
        digest = hashlib.sha256(
            json.dumps(geometry, sort_keys=True, default=str).encode()
        ).hexdigest()[:16]
        basis["geometry"] = f"{geometry['fidelity']}:{digest}"
    return basis


def review_estimates(entry: Any, now: float) -> None:
    """Propose a component's estimates for review unless this exact set was decided."""
    basis = estimate_basis(entry)
    if not basis:
        entry.estimate_review = {}
    elif (entry.estimate_review or {}).get("basis") != basis:
        # New or changed estimates: whatever was decided was about other values.
        entry.estimate_review = {"status": "proposed", "basis": basis, "since": now}


def estimate_gap(entry: Any) -> str | None:
    """Why a component cannot yet back a fit, interference, DFM or release check (R8)."""
    review = getattr(entry, "estimate_review", None) or {}
    status = review.get("status")
    if not status or status == "accepted":
        return None
    what = ", ".join(sorted(review.get("basis") or {}))
    if status == "rejected":
        return (
            f"{entry.name}: its estimates ({what}) were rejected; replace them with sourced values"
        )
    return (
        f"{entry.name}: its estimates ({what}) are proposed and not yet accepted by a "
        "person (twin.confirm_estimate)"
    )


def _finite(where: str, value: Any) -> float:
    ok = isinstance(value, int | float) and not isinstance(value, bool)
    if not ok or value != value or value in (float("inf"), float("-inf")):
        raise CatalogError(f"{where} must be a number")
    return float(value)


def check_body_specs(family: str, specs: dict[str, Any]) -> None:
    """A module, battery or electronic part gives its body height as height_mm."""
    if family in BODY_FAMILIES and "thickness_mm" in specs:
        raise CatalogError(
            f"a {family} gives its body as length_mm x width_mm x height_mm: "
            "send its height as height_mm, not thickness_mm (thickness_mm is for plates "
            "and washers)"
        )


def parse_form_code(raw: Any) -> str:
    """An entry's drawing code, refused by the same rules a studio part's code is."""
    from twin_core.library.form_code import check_model_code

    try:
        return check_model_code(raw)
    except ValueError as exc:
        raise CatalogError(str(exc)) from exc


def _body_specs(family: str, raw: Any) -> dict[str, Sourced]:
    specs = parse_specs(raw)
    check_body_specs(family, specs)
    return specs


def parse_appearance_properties(raw: Any) -> dict[str, Sourced]:
    """Appearance properties: known names, fixed units, a source on each."""
    if raw in (None, {}):
        return {}
    if not isinstance(raw, dict):
        raise CatalogError("properties must be an object keyed by property name")
    out: dict[str, Sourced] = {}
    for key, item in raw.items():
        unit = APPEARANCE_PROPERTIES.get(key)
        if unit is None:
            raise CatalogError(
                f"unknown property '{key}'; known: {', '.join(sorted(APPEARANCE_PROPERTIES))}"
            )
        if not isinstance(item, dict):
            raise CatalogError(f"property {key} must be an object with value, unit and source")
        if str(item.get("unit") or unit).strip() != unit:
            raise CatalogError(f"property {key} is in {unit}")
        value = _number(f"property {key}", item.get("value"), allow_zero=True)
        if unit == "-" and value > 1:
            raise CatalogError(f"property {key} is between 0 and 1")
        kind, ref = _source(f"property {key}", item)
        out[key] = Sourced(value, unit, kind, ref, kind == "assumption")
    return out


def parse_colour(raw: Any) -> dict[str, Any]:
    """A colour: its system and code, and the sourced sRGB used on screen."""
    if not isinstance(raw, dict):
        raise CatalogError("colour needs system, code (unless custom), srgb_hex and a source")
    system = str(raw.get("system") or "").strip().lower()
    if system not in COLOUR_SYSTEMS:
        raise CatalogError(f"colour.system must be one of {', '.join(COLOUR_SYSTEMS)}")
    code = str(raw.get("code") or "").strip()
    if system != "custom" and not code:
        raise CatalogError(f"a {system} colour needs its code, e.g. RAL 9005")
    hex_value = str(raw.get("srgb_hex") or "").strip()
    if not _HEX.match(hex_value):
        raise CatalogError("colour.srgb_hex must be #RRGGBB")
    kind, ref = _source("colour", raw)
    return {
        "system": system,
        "code": code,
        "name": str(raw.get("name") or "").strip(),
        "srgb_hex": hex_value.upper(),
        "source_kind": kind,
        "source_ref": ref,
        "needs_review": kind == "assumption",
    }


def parse_models(raw: Any) -> list[dict[str, Any]]:
    from twin_core.library.model_contracts import validate_models

    try:
        return validate_models(raw)
    except ValueError as exc:
        raise CatalogError(str(exc)) from exc


def parse_geometry(raw: Any) -> dict[str, Any]:
    """Where the part's CAD comes from: a generator and its parameters, a STEP
    file, or a third-party OpenUSD package."""
    if raw in (None, {}):
        return {}
    if not isinstance(raw, dict):
        raise CatalogError("geometry must be an object")
    fidelity = raw.get("fidelity")
    if fidelity is not None and fidelity not in GEOMETRY_FIDELITY:
        raise CatalogError(f"geometry.fidelity is one of {', '.join(GEOMETRY_FIDELITY)}")
    out = _geometry_source(raw)
    if fidelity is not None:
        out["fidelity"] = fidelity
    return out


def _geometry_source(raw: dict[str, Any]) -> dict[str, Any]:
    if raw.get("generator"):
        params = raw.get("params") or {}
        if not isinstance(params, dict):
            raise CatalogError("geometry.params must be an object")
        return {"generator": str(raw["generator"]), "params": params}
    if raw.get("step_url") or raw.get("step_work_product_id"):
        out = {k: str(raw[k]) for k in ("step_url", "step_work_product_id") if raw.get(k)}
        if raw.get("licence"):
            out["licence"] = str(raw["licence"])
        return out
    if raw.get("usd_url"):
        return _usd_geometry(raw)
    raise CatalogError(
        "geometry needs a generator, a step_url, a step_work_product_id or a usd_url"
    )


def _usd_geometry(raw: dict[str, Any]) -> dict[str, Any]:
    """A third-party OpenUSD package (FORGE-711), e.g. an NVIDIA SimReady asset.

    Unlike a STEP link, the licence is required and must be one MetaForge
    accepts: the package is downloaded and stored, so it is a copy, and a copy
    without a usable licence is one nobody can ship. The digest pins the exact
    package, so a later change upstream is a new entry, not a silent swap.
    """
    licence = normalise_licence(raw.get("licence"))
    if not licence:
        raise CatalogError("a usd_url geometry needs the package's licence")
    if not is_accepted(licence):
        raise CatalogError(
            f"licence {licence} is not one MetaForge accepts for stored geometry "
            f"({', '.join(sorted(ACCEPTED_LICENCES))}); a person has to read its terms"
        )
    sha256 = str(raw.get("sha256") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise CatalogError("a usd_url geometry needs the package's sha256")
    out: dict[str, Any] = {"usd_url": str(raw["usd_url"]), "sha256": sha256, "licence": licence}
    for key in ("package_id", "attribution", "preview_glb", "source"):
        if raw.get(key):
            out[key] = str(raw[key])
    return out


def parse_stock(raw: Any) -> list[dict[str, Any]]:
    """The sizes a material is sold in (FORGE-754), each with its source.

    ``[{form, thickness_mm, width_mm, length_mm, source_kind, source_ref}]``.
    A sheet or board names all three sizes; other forms give what applies.
    Nesting and part splitting read these instead of assuming a sheet size.
    """
    if raw in (None, []):
        return []
    if not isinstance(raw, list):
        raise CatalogError("stock must be a list of {form, thickness_mm, width_mm, length_mm}")
    out: list[dict[str, Any]] = []
    for i, item in enumerate(raw):
        where = f"stock {i + 1}"
        if not isinstance(item, dict):
            raise CatalogError(f"{where} must be an object")
        form = str(item.get("form") or "")
        if form not in MATERIAL_FORMS:
            raise CatalogError(f"{where}: form must be one of {', '.join(MATERIAL_FORMS)}")
        size: dict[str, Any] = {"form": form}
        for key in ("thickness_mm", "width_mm", "length_mm"):
            if item.get(key) is not None:
                size[key] = _number(f"{where} {key}", item.get(key))
        if form in ("sheet", "board", "plate") and not all(
            k in size for k in ("thickness_mm", "width_mm", "length_mm")
        ):
            raise CatalogError(f"{where}: a {form} needs thickness_mm, width_mm and length_mm")
        kind, ref = _source(where, item)
        size.update(source_kind=kind, source_ref=ref, needs_review=kind == "assumption")
        out.append(size)
    return out


def _reference() -> Any:
    """``twin_core.library.reference_kinds``, imported late: it imports this module."""
    from twin_core.library import reference_kinds

    return reference_kinds


def _performance() -> Any:
    """``twin_core.library.performance``, imported late: it imports this module."""
    from twin_core.library import performance

    return performance


def _part_data() -> Any:
    """``twin_core.library.part_data``, imported late: it builds on this module."""
    from twin_core.library import part_data

    return part_data


def parse_interfaces(raw: Any) -> list[dict[str, str]]:
    """A part's interfaces: [{id, bus, dir}], dir one of in, out or bi."""
    if raw in (None, []):
        return []
    if not isinstance(raw, list):
        raise CatalogError("interfaces must be a list of {id, bus, dir}")
    if len(raw) > MAX_INTERFACES:
        raise CatalogError(f"at most {MAX_INTERFACES} interfaces")
    out = []
    for i, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise CatalogError(f"interface {i} must be an object with id, bus and dir")
        ident = str(item.get("id") or "").strip()
        bus = str(item.get("bus") or "").strip().lower()
        if not ident:
            raise CatalogError(f"interface {i} needs an id")
        if not bus:
            raise CatalogError(f"interface {ident} needs a bus, such as i2c, spi, uart or gpio")
        direction = str(item.get("dir") or "bi").strip().lower()
        if direction not in INTERFACE_DIRS:
            raise CatalogError(f"interface {ident}: dir must be one of {', '.join(INTERFACE_DIRS)}")
        out.append({"id": ident, "bus": bus, "dir": direction})
    return out


def parse_link(where: str, raw: Any) -> str:
    """An optional web link, such as a datasheet: http(s) or nothing."""
    text = str(raw or "").strip()
    if text and not re.match(r"^https?://", text, re.IGNORECASE):
        raise CatalogError(f"{where} must be an http(s) link")
    return text


_ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_CURRENCY = re.compile(r"[A-Z]{3}")
#: FORGE-972: what a seller's page says about stock when it gives no quantity (the
#: schema.org ItemAvailability values most shops publish), so "in stock, count not
#: shown" is recorded as that rather than as an unknown or a made-up number.
OFFER_AVAILABILITY: tuple[str, ...] = (
    "in_stock",
    "limited",
    "preorder",
    "backorder",
    "out_of_stock",
    "discontinued",
    "unknown",
)
MAX_PRICE_BREAKS = 20


def _whole(where: str, value: Any, *, low: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < low:
        raise CatalogError(f"{where} must be a whole number of at least {low}")
    return value


#: Units a pack (a roll, reel, sheet, bag) or a part's use of one may be stated in:
#: unit -> (what it measures, size in that measure's base unit). FORGE-882.
PACK_UNITS: dict[str, tuple[str, float]] = {
    "m": ("length", 1.0),
    "cm": ("length", 0.01),
    "mm": ("length", 0.001),
    "m2": ("area", 1.0),
    "mm2": ("area", 1e-6),
    "kg": ("mass", 1.0),
    "g": ("mass", 0.001),
    "l": ("volume", 1.0),
    "ml": ("volume", 0.001),
    "pcs": ("count", 1.0),
}


def parse_pack(where: str, raw: Any) -> dict[str, Any]:
    """How much one priced unit of an offer holds: ``{amount, unit, note?}``."""
    if not isinstance(raw, dict):
        raise CatalogError(
            f"{where} must be {{amount, unit}}, for example {{amount: 16.46, unit: m}}"
        )
    unit = str(raw.get("unit") or "").strip()
    if unit not in PACK_UNITS:
        raise CatalogError(f"{where}.unit must be one of {', '.join(PACK_UNITS)}")
    amount = raw.get("amount")
    if isinstance(amount, bool) or not isinstance(amount, (int, float)) or amount <= 0:
        raise CatalogError(f"{where}.amount must be a number above 0")
    out: dict[str, Any] = {"amount": float(amount), "unit": unit}
    note = str(raw.get("note") or "").strip()
    if note:
        out["note"] = note[:120]
    return out


def parse_offer(where: str, raw: Any) -> dict[str, Any]:
    """A supplier's dated offer (2026-11-12): price breaks, stock, lead time, when and how read.

    Prices go stale, so ``read_on`` (YYYY-MM-DD) and ``via`` (the tool or page it was read
    from) are required. ``confirmed`` is false for a search snapshot or a cached page.
    """
    if not isinstance(raw, dict):
        raise CatalogError(f"{where}.offer must be an object")
    day = str(raw.get("read_on") or "")
    if not _ISO_DAY.fullmatch(day):
        raise CatalogError(f"{where}.offer.read_on must be the day it was read, YYYY-MM-DD")
    via = str(raw.get("via") or "").strip()
    if not via:
        raise CatalogError(f"{where}.offer.via must say where it was read (a tool or a page)")
    out: dict[str, Any] = {"read_on": day, "via": via[:200]}
    breaks = raw.get("breaks")
    if breaks not in (None, []):
        currency = str(raw.get("currency") or "")
        if not _CURRENCY.fullmatch(currency):
            raise CatalogError(f"{where}.offer.currency must be an ISO code such as GBP")
        if not isinstance(breaks, list) or len(breaks) > MAX_PRICE_BREAKS:
            raise CatalogError(f"{where}.offer.breaks must be a list of up to {MAX_PRICE_BREAKS}")
        rows: list[dict[str, Any]] = []
        for i, b in enumerate(breaks):
            label = f"{where}.offer.breaks[{i}]"
            if not isinstance(b, dict):
                raise CatalogError(f"{label} must be {{qty, unit_price}}")
            qty = _whole(f"{label}.qty", b.get("qty"), low=1)
            if rows and qty <= rows[-1]["qty"]:
                raise CatalogError(f"{label}.qty must rise from one break to the next")
            price = _number(f"{label}.unit_price", b.get("unit_price"))
            rows.append({"qty": qty, "unit_price": price})
        out["currency"] = currency
        out["breaks"] = rows
    for key in ("stock", "lead_time_days"):
        if raw.get(key) is not None:
            out[key] = _whole(f"{where}.offer.{key}", raw.get(key), low=0)
    if raw.get("availability") is not None:
        availability = str(raw.get("availability") or "").strip().lower()
        if availability not in OFFER_AVAILABILITY:
            raise CatalogError(
                f"{where}.offer.availability must be one of {', '.join(OFFER_AVAILABILITY)}"
            )
        out["availability"] = availability
    if raw.get("pack") is not None:
        out["pack"] = parse_pack(f"{where}.offer.pack", raw.get("pack"))
    out["confirmed"] = raw.get("confirmed", True) is not False
    return out


def parse_suppliers(raw: Any) -> list[dict[str, Any]]:
    if raw in (None, []):
        return []
    if not isinstance(raw, list):
        raise CatalogError("suppliers must be a list of {supplier, sku, url, offer}")
    out: list[dict[str, Any]] = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict) or not item.get("supplier") or not item.get("sku"):
            raise CatalogError("each supplier needs supplier and sku")
        row: dict[str, Any] = {
            k: str(item[k]) for k in ("supplier", "sku", "url", "org") if item.get(k)
        }
        if item.get("offer") is not None:
            row["offer"] = parse_offer(f"suppliers[{i}]", item["offer"])
        out.append(row)
    return out


def parse_rules(raw: Any) -> list[dict[str, Any]]:
    if raw in (None, []):
        return []
    if not isinstance(raw, list):
        raise CatalogError("rules must be a list")
    rules = []
    for i, item in enumerate(raw):
        where = f"rule {i + 1}"
        if not isinstance(item, dict):
            raise CatalogError(f"{where} must be an object")
        kind = str(item.get("kind") or "")
        unit = RULE_KINDS.get(kind)
        if unit is None:
            raise CatalogError(f"{where}: kind must be one of {', '.join(RULE_KINDS)}")
        if str(item.get("unit") or unit) != unit:
            raise CatalogError(f"{where}: {kind} is in {unit}")
        rule: dict[str, Any] = {"kind": kind, "unit": unit}
        if kind == "envelope":
            dims = item.get("max_dims_mm")
            if not isinstance(dims, list) or len(dims) != 3:
                raise CatalogError(f"{where}: an envelope needs max_dims_mm, three numbers")
            rule["max_dims_mm"] = [_number(where, d) for d in dims]
        elif kind == "tolerance":
            rule["value"] = _number(where, item.get("value"))
        else:
            for bound in ("min", "max"):
                if item.get(bound) is not None:
                    rule[bound] = _number(where, item[bound], allow_zero=True)
            if "min" not in rule and "max" not in rule:
                raise CatalogError(f"{where}: give min, max or both")
        family = item.get("material_family")
        if family is not None:
            if family not in MATERIAL_FAMILIES:
                raise CatalogError(f"{where}: material_family must be one of the families")
            rule["material_family"] = family
        src_kind, ref = _source(where, item)
        rule.update(source_kind=src_kind, source_ref=ref, needs_review=src_kind == "assumption")
        rules.append(rule)
    return rules


def _choices(where: str, values: Any, allowed: tuple[str, ...]) -> list[str]:
    out = [str(v).strip() for v in values or [] if str(v).strip()]
    bad = [v for v in out if v not in allowed]
    if bad:
        raise CatalogError(f"{where}: {', '.join(bad)} not one of {', '.join(allowed)}")
    return out


@dataclass
class ProcessEntry:
    id: str
    name: str
    title: str
    family: str
    machine_kinds: list[str]
    material_families: list[str]
    rules: list[dict[str, Any]]
    notes: str = ""
    version: int = 1
    updated_at: float = 0.0
    kind: str = field(default="process")

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MaterialEntry:
    id: str
    name: str
    title: str
    family: str
    designation: str
    forms: list[str]
    properties: dict[str, Sourced]
    processes: list[str]
    notes: str = ""
    version: int = 1
    updated_at: float = 0.0
    kind: str = field(default="material")
    #: FORGE-754: the stock sizes it is sold in, each sourced (see ``parse_stock``).
    stock: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["properties"] = {k: v.as_dict() for k, v in self.properties.items()}
        return out


@dataclass
class ComponentEntry:
    id: str
    name: str
    title: str
    family: str
    origin: str
    standard: str
    size: str
    specs: dict[str, Sourced]
    geometry: dict[str, Any]
    material: str
    suppliers: list[dict[str, Any]]
    models: list[dict[str, Any]] = field(default_factory=list)
    manufacturer: str = ""
    #: The organisation entry the manufacturer is (FORGE-450), set when the name resolves.
    manufacturer_org: str = ""
    mpn: str = ""
    datasheet: str = ""
    interfaces: list[dict[str, str]] = field(default_factory=list)
    #: FORGE-906: rows from the datasheet's absolute maximum, recommended operating
    #: and electrical tables, each sourced (``part_data.parse_ratings``).
    ratings: list[dict[str, Any]] = field(default_factory=list)
    #: FORGE-936: tables of what the part does (a motor's bench test, a propeller's
    #: coefficients, a battery's discharge), each sourced (``performance.parse_performance``).
    performance: list[dict[str, Any]] = field(default_factory=list)
    #: FORGE-906: active, NRND, EOL or obsolete, with its source and the day read.
    lifecycle: dict[str, Any] = field(default_factory=dict)
    #: FORGE-906: the KiCad symbol and footprint the part is drawn with.
    ecad: dict[str, Any] = field(default_factory=dict)
    #: The body of a function of g that draws the part in mm, centred on it: x its length,
    #: y its height, z its width. A studio places it with g.model(name). "" for none.
    form_code: str = ""
    notes: str = ""
    #: R8: a part holding estimates is ``proposed`` until a person accepts it
    #: (``twin.confirm_estimate``). ``{status, basis, since, decided_by?, decided_at?,
    #: reason?}``; empty when nothing on the part is an estimate. Only
    #: :meth:`SqliteCatalog.decide_estimate` moves it past ``proposed``.
    estimate_review: dict[str, Any] = field(default_factory=dict)
    version: int = 1
    updated_at: float = 0.0
    kind: str = field(default="component")

    def as_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["specs"] = {k: v.as_dict() for k, v in self.specs.items()}
        return out


@dataclass
class ErgonomicLimitEntry:
    id: str
    name: str
    title: str
    limit_kind: str
    applies_to: str
    min: float | None
    max: float | None
    unit: str
    population: str
    source_kind: str
    source_ref: str
    needs_review: bool = False
    notes: str = ""
    version: int = 1
    updated_at: float = 0.0
    kind: str = field(default="ergonomic_limit")

    @property
    def family(self) -> str:
        """The feature kind, so ``list(kind, family=...)`` filters by it."""
        return self.limit_kind

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def as_limit(self) -> dict[str, Any]:
        """The shape ``check_ergonomics`` takes as one of its ``limits``."""
        return {
            "kind": self.limit_kind,
            "min": self.min,
            "max": self.max,
            "population": self.population,
            "source_ref": f"{self.source_ref} [{self.name} v{self.version}]",
        }


def parse_ergonomic_limit(data: dict[str, Any]) -> dict[str, Any]:
    """Validate the measurable part of an ergonomic limit."""
    limit_kind = str(data.get("limit_kind") or "")
    unit = ERGONOMIC_KINDS.get(limit_kind)
    if unit is None:
        raise CatalogError(f"limit_kind must be one of {', '.join(ERGONOMIC_KINDS)}")
    if str(data.get("unit") or unit) != unit:
        raise CatalogError(f"a {limit_kind} limit is in {unit}")
    bounds: dict[str, float | None] = {}
    for bound in ("min", "max"):
        value = data.get(bound)
        bounds[bound] = None if value is None else _number(bound, value, allow_zero=True)
    if bounds["min"] is None and bounds["max"] is None:
        raise CatalogError("give min, max or both")
    if bounds["min"] is not None and bounds["max"] is not None and bounds["min"] > bounds["max"]:
        raise CatalogError("min is larger than max")
    population = str(data.get("population") or "").strip()
    if not population:
        raise CatalogError("population is required: who the limit is for")
    kind, ref = _source("ergonomic limit", data)
    return {
        "limit_kind": limit_kind,
        "unit": unit,
        **bounds,
        "population": population,
        "source_kind": kind,
        "source_ref": ref,
        "needs_review": kind == "assumption",
    }


@dataclass
class ProtocolEntry:
    id: str
    name: str
    title: str
    layer: str
    carries: str
    transport: str
    spec_owner: str
    spec_url: str
    openness: str
    used_by: list[str] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    versions: str = ""
    notes: str = ""
    version: int = 1
    updated_at: float = 0.0
    kind: str = field(default="protocol")

    @property
    def family(self) -> str:
        """The layer, so ``list(kind, family=...)`` filters protocols by it."""
        return self.layer

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _spec_url(raw: Any) -> str:
    """A protocol's source: a public https link, no credentials or query tokens."""
    from urllib.parse import urlsplit

    text = str(raw or "").strip()
    if not text:
        raise CatalogError("spec_url is required: the public https link to the specification")
    parsed = urlsplit(text)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
    ):
        raise CatalogError(
            "spec_url must be a public https link without credentials or query tokens"
        )
    return text


def _short_words(where: str, raw: Any, *, lower: bool) -> list[str]:
    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        raise CatalogError(f"{where} must be a list of short strings")
    if len(raw) > _MAX_PROTOCOL_LIST:
        raise CatalogError(f"at most {_MAX_PROTOCOL_LIST} {where}")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise CatalogError(f"{where} must be a list of short strings")
        word = item.strip().lower() if lower else item.strip()
        if not word:
            continue
        if len(word) > _MAX_PROTOCOL_WORD:
            raise CatalogError(f"each of {where} is at most {_MAX_PROTOCOL_WORD} characters")
        if word not in out:
            out.append(word)
    return out


def parse_protocol(data: dict[str, Any]) -> dict[str, Any]:
    """Validate a protocol's fields (all but id, name and bookkeeping)."""
    layer = str(data.get("layer") or "")
    if layer not in PROTOCOL_LAYERS:
        raise CatalogError(f"layer must be one of {', '.join(PROTOCOL_LAYERS)}")
    openness = str(data.get("openness") or "")
    if openness not in PROTOCOL_OPENNESS:
        raise CatalogError(f"openness must be one of {', '.join(PROTOCOL_OPENNESS)}")
    out: dict[str, Any] = {"layer": layer, "openness": openness}
    for key in ("title", "carries", "transport", "spec_owner"):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            raise CatalogError(f"{key} is required")
        out[key] = value.strip()
    out["spec_url"] = _spec_url(data.get("spec_url"))
    out["used_by"] = _short_words("used_by", data.get("used_by"), lower=False)
    out["aliases"] = _short_words("aliases", data.get("aliases"), lower=True)
    out["versions"] = str(data.get("versions") or "").strip()
    return out


@dataclass
class AppearanceEntry:
    id: str
    name: str
    title: str
    finish: str
    colour: dict[str, Any]
    texture: str
    properties: dict[str, Sourced]
    materials: list[str]
    processes: list[str]
    suppliers: list[dict[str, Any]]
    notes: str = ""
    version: int = 1
    updated_at: float = 0.0
    kind: str = field(default="appearance")

    @property
    def family(self) -> str:
        """The finish, so ``list(kind, family=...)`` filters appearances too."""
        return self.finish

    def as_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["properties"] = {k: v.as_dict() for k, v in self.properties.items()}
        return out


def _names(values: Any) -> list[str]:
    return [str(v).strip().lower() for v in values or [] if str(v).strip()]


def _name(value: Any) -> str:
    name = str(value or "").strip().lower()
    if not _NAME.match(name):
        raise CatalogError(
            "name must be a lower-case identifier (letters, digits, _ or -), e.g. cnc_milling"
        )
    return name


class SqliteCatalog:
    """Process and material entries in SQLite, every change kept as a version."""

    def __init__(self, path: str = ":memory:", *, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS catalog_entries (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL,
                body TEXT NOT NULL, version INTEGER NOT NULL, updated_at REAL NOT NULL,
                owner TEXT NOT NULL DEFAULT '',
                UNIQUE (kind, name, owner)
            );
            CREATE TABLE IF NOT EXISTS catalog_history (
                id TEXT NOT NULL, version INTEGER NOT NULL, body TEXT NOT NULL,
                changed_at REAL NOT NULL, changed_by TEXT NOT NULL,
                PRIMARY KEY (id, version)
            );
            """
        )
        self._conn.commit()
        self._migrate_owner()
        logger.info("catalog_opened", path=path)

    def _migrate_owner(self) -> None:
        """FORGE-876: give a pre-owner file the ``owner`` column.

        Names were unique per kind; now per kind and owner, so two accounts can
        each have a ``my-petg``. SQLite cannot change a constraint in place, so
        the table is rebuilt in one transaction. Existing entries are shared.
        """
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(catalog_entries)")}
        if "owner" in cols:
            return
        with self._lock:
            self._conn.executescript(
                """
                BEGIN;
                CREATE TABLE catalog_entries_owned (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL,
                    body TEXT NOT NULL, version INTEGER NOT NULL, updated_at REAL NOT NULL,
                    owner TEXT NOT NULL DEFAULT '',
                    UNIQUE (kind, name, owner)
                );
                INSERT INTO catalog_entries_owned (id, kind, name, body, version, updated_at)
                    SELECT id, kind, name, body, version, updated_at FROM catalog_entries;
                DROP TABLE catalog_entries;
                ALTER TABLE catalog_entries_owned RENAME TO catalog_entries;
                COMMIT;
                """
            )
        logger.info("catalog_owner_column_added")

    @staticmethod
    def _visible(viewer: str | None) -> tuple[str, tuple[str, ...]]:
        """SQL filter for what ``viewer`` sees: shared entries and their own.

        ``None`` is an unscoped caller (a local gateway, a service): everything.
        """
        if viewer is None:
            return "", ()
        return " AND owner IN ('', ?)", (viewer,)

    def owner_of(self, entry_id: str) -> str | None:
        """The account that owns an entry, ``None`` when it is shared."""
        with self._lock:
            row = self._conn.execute(
                "SELECT owner FROM catalog_entries WHERE id = ?", (entry_id,)
            ).fetchone()
        if row is None:
            raise CatalogNotFoundError(entry_id)
        return row[0] or None

    # ── reads ────────────────────────────────────────────────────────────

    def _load(self, body: dict[str, Any]) -> Any:
        if body.get("kind") == "process":
            return ProcessEntry(**body)
        if body.get("kind") == "component":
            specs = {k: Sourced(**v) for k, v in (body.pop("specs", None) or {}).items()}
            return ComponentEntry(specs=specs, **body)
        if body.get("kind") == "ergonomic_limit":
            return ErgonomicLimitEntry(**body)
        if body.get("kind") == "protocol":
            return ProtocolEntry(**body)
        if body.get("kind") in _reference().REFERENCE_KINDS:
            return _reference().ReferenceEntry(**body)
        if body.get("kind") == "organisation":
            return OrganisationEntry(**body)
        if body.get("kind") == "appearance":
            props = {k: Sourced(**v) for k, v in (body.pop("properties", None) or {}).items()}
            return AppearanceEntry(properties=props, **body)
        props = {k: Sourced(**v) for k, v in (body.pop("properties", None) or {}).items()}
        return MaterialEntry(properties=props, **body)

    def get(self, ref: str, kind: str | None = None, *, viewer: Any = FROM_CONTEXT) -> Any:
        """By id, or by name when ``kind`` is given; only what ``viewer`` may see.

        By name, the viewer's own entry wins over a shared one of the same name.
        """
        viewer = resolve(viewer)
        where, args = self._visible(viewer)
        with self._lock:
            row = self._conn.execute(
                f"SELECT body FROM catalog_entries WHERE id = ?{where}", (ref, *args)
            ).fetchone()
            if row is None and kind:
                # A viewer's own entry wins over a shared one of the same name;
                # an unscoped caller gets the shared one, never some account's.
                order = "DESC" if viewer is not None else "ASC"
                row = self._conn.execute(
                    f"SELECT body FROM catalog_entries WHERE kind = ? AND name = ?{where}"
                    f" ORDER BY owner {order} LIMIT 1",
                    (kind, ref.strip().lower(), *args),
                ).fetchone()
        if row is None and kind == "organisation":
            # Any recorded spelling finds the organisation (FORGE-450).
            found = self._org_index(viewer).get(org_key(ref))
            if found is not None:
                return found
        if row is None:
            raise CatalogNotFoundError(ref)
        entry = self._load(json.loads(row[0]))
        if kind and entry.kind != kind:
            raise CatalogNotFoundError(ref)
        return entry

    def list(
        self, kind: str, *, family: str | None = None, viewer: Any = FROM_CONTEXT
    ) -> list[Any]:
        viewer = resolve(viewer)
        where, args = self._visible(viewer)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT body FROM catalog_entries WHERE kind = ?{where} ORDER BY name",
                (kind, *args),
            ).fetchall()
        entries = [self._load(json.loads(r[0])) for r in rows]
        if family is None:
            return entries
        if kind == "organisation":
            # An organisation has roles, not a family: ``family`` filters by role.
            return [e for e in entries if family in e.roles]
        return [e for e in entries if getattr(e, "family", None) == family]

    def history(self, entry_id: str) -> builtins.list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT version, changed_at, changed_by FROM catalog_history "
                "WHERE id = ? ORDER BY version",
                (entry_id,),
            ).fetchall()
        return [{"version": r[0], "changed_at": r[1], "changed_by": r[2]} for r in rows]

    def process_limits(
        self, ref: str, material: str | None = None, *, viewer: Any = FROM_CONTEXT
    ) -> dict[str, Any]:
        """A process's rules as ``check_manufacturability`` limits and a ranking candidate.

        With a material, only rules for every family or that material's family
        apply. Rules for another family are left out, not merged.
        """
        viewer = resolve(viewer)
        process = self.get(ref, "process", viewer=viewer)
        assert isinstance(process, ProcessEntry)
        family = None
        material_name = None
        if material:
            mat = self.get(material, "material", viewer=viewer)
            assert isinstance(mat, MaterialEntry)
            family, material_name = mat.family, mat.name
            if process.material_families and family not in process.material_families:
                raise CatalogError(
                    f"{process.name} is not recorded as making {family} parts "
                    f"({mat.name}); it makes {', '.join(process.material_families)}"
                )
        applicable = [
            r
            for r in process.rules
            if r.get("material_family") is None or r.get("material_family") == family
        ]
        limits: list[dict[str, Any]] = []
        tolerance: float | None = None
        min_feature: float | None = None
        refs: list[str] = []
        for rule in applicable:
            ref_text = rule["source_ref"] or f"{rule['source_kind']} ({process.name} rule)"
            refs.append(ref_text)
            if rule["kind"] == "tolerance":
                tolerance = rule["value"] if tolerance is None else min(tolerance, rule["value"])
                continue
            limit: dict[str, Any] = {"kind": rule["kind"], "source_ref": ref_text}
            for key in ("min", "max", "max_dims_mm"):
                if key in rule:
                    limit[key] = rule[key]
            limits.append(limit)
            if rule["kind"] == "feature_size" and "min" in rule:
                min_feature = rule["min"]
        return {
            "process_id": process.id,
            "process": process.name,
            "material": material_name,
            "limits": limits,
            "candidate": {
                "process": process.name,
                "min_feature_mm": min_feature,
                "achievable_tolerance_mm": tolerance,
                "materials": list(process.material_families),
                "source_refs": sorted(set(refs)),
            },
            "needs_review": sorted({r["kind"] for r in applicable if r.get("needs_review")}),
        }

    # ── writes ───────────────────────────────────────────────────────────

    def _save(self, entry: Any, by: str, *, new: bool, owner: str | None = None) -> None:
        body = json.dumps(entry.as_dict())
        with self._lock:
            try:
                if new:
                    if owner:
                        # An account's entry may not take a shared entry's name:
                        # it would silently replace the shared one for them.
                        clash = self._conn.execute(
                            "SELECT 1 FROM catalog_entries WHERE kind = ? AND name = ?"
                            " AND owner = ''",
                            (entry.kind, entry.name),
                        ).fetchone()
                        if clash:
                            raise sqlite3.IntegrityError("shared name")
                    self._conn.execute(
                        "INSERT INTO catalog_entries"
                        " (id, kind, name, body, version, updated_at, owner)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            entry.id,
                            entry.kind,
                            entry.name,
                            body,
                            entry.version,
                            entry.updated_at,
                            owner or "",
                        ),
                    )
                else:
                    self._conn.execute(
                        "UPDATE catalog_entries SET body = ?, version = ?, updated_at = ? "
                        "WHERE id = ?",
                        (body, entry.version, entry.updated_at, entry.id),
                    )
            except sqlite3.IntegrityError as exc:
                raise CatalogError(f"a {entry.kind} named {entry.name} already exists") from exc
            self._conn.execute(
                "INSERT INTO catalog_history (id, version, body, changed_at, changed_by) "
                "VALUES (?, ?, ?, ?, ?)",
                (entry.id, entry.version, body, entry.updated_at, by or "unknown"),
            )
            self._conn.commit()
        logger.info(
            "catalog_entry_saved", kind=entry.kind, entry_id=entry.id, version=entry.version, by=by
        )

    def register(
        self,
        kind: str,
        data: dict[str, Any],
        *,
        by: str = "",
        owner: Any = FROM_CONTEXT,
        relink: bool = True,
    ) -> Any:
        """Add an entry; ``owner`` makes it an account's own, else it is shared.

        A new organisation links the components that name it; ``relink=False`` leaves that
        to one :meth:`relink_organisations` call after a batch.
        """
        owner = resolve(owner)
        now = self._clock()
        entry: (
            ProcessEntry
            | MaterialEntry
            | ComponentEntry
            | AppearanceEntry
            | ErgonomicLimitEntry
            | ProtocolEntry
            | OrganisationEntry
        )
        if kind == "process":
            family = str(data.get("family") or "")
            if family not in PROCESS_FAMILIES:
                raise CatalogError(f"family must be one of {', '.join(PROCESS_FAMILIES)}")
            entry = ProcessEntry(
                id=f"pr_{uuid.uuid4().hex[:12]}",
                name=_name(data.get("name")),
                title=str(data.get("title") or data.get("name") or "").strip(),
                family=family,
                machine_kinds=_choices("machine_kinds", data.get("machine_kinds"), MACHINE_KINDS),
                material_families=_choices(
                    "material_families", data.get("material_families"), MATERIAL_FAMILIES
                ),
                rules=parse_rules(data.get("rules")),
                notes=str(data.get("notes") or ""),
                updated_at=now,
            )
        elif kind == "material":
            family = str(data.get("family") or "")
            if family not in MATERIAL_FAMILIES:
                raise CatalogError(f"family must be one of {', '.join(MATERIAL_FAMILIES)}")
            entry = MaterialEntry(
                id=f"ma_{uuid.uuid4().hex[:12]}",
                name=_name(data.get("name")),
                title=str(data.get("title") or data.get("name") or "").strip(),
                family=family,
                designation=str(data.get("designation") or "").strip(),
                forms=_choices("forms", data.get("forms"), MATERIAL_FORMS),
                properties=parse_properties(data.get("properties")),
                processes=[str(p).strip().lower() for p in data.get("processes") or [] if p],
                notes=str(data.get("notes") or ""),
                updated_at=now,
                stock=parse_stock(data.get("stock")),
            )
        elif kind == "component":
            family = str(data.get("family") or "")
            if family not in COMPONENT_FAMILIES:
                raise CatalogError(f"family must be one of {', '.join(COMPONENT_FAMILIES)}")
            origin = str(data.get("origin") or "")
            if origin not in COMPONENT_ORIGINS:
                raise CatalogError("origin must be standard or purchased")
            standard = str(data.get("standard") or "").strip()
            if origin == "standard" and not standard:
                raise CatalogError("a standard part names its standard, e.g. ISO 4762")
            entry = ComponentEntry(
                id=f"co_{uuid.uuid4().hex[:12]}",
                name=_name(data.get("name")),
                title=str(data.get("title") or data.get("name") or "").strip(),
                family=family,
                origin=origin,
                standard=standard,
                size=str(data.get("size") or "").strip(),
                specs=_body_specs(family, data.get("specs")),
                geometry=parse_geometry(data.get("geometry")),
                models=parse_models(data.get("models")),
                manufacturer=str(data.get("manufacturer") or "").strip(),
                mpn=str(data.get("mpn") or "").strip(),
                datasheet=parse_link("datasheet", data.get("datasheet")),
                interfaces=parse_interfaces(data.get("interfaces")),
                ratings=_part_data().parse_ratings(data.get("ratings")),
                performance=_performance().parse_performance(data.get("performance")),
                lifecycle=_part_data().parse_lifecycle(data.get("lifecycle")),
                ecad=_part_data().parse_ecad(data.get("ecad")),
                form_code=parse_form_code(data.get("form_code")),
                material=check_material(data.get("material")),
                suppliers=parse_suppliers(data.get("suppliers")),
                notes=str(data.get("notes") or ""),
                updated_at=now,
            )
            review_estimates(entry, now)
        elif kind == "appearance":
            finish = str(data.get("finish") or "")
            if finish not in APPEARANCE_FINISHES:
                raise CatalogError(f"finish must be one of {', '.join(APPEARANCE_FINISHES)}")
            entry = AppearanceEntry(
                id=f"ap_{uuid.uuid4().hex[:12]}",
                name=_name(data.get("name")),
                title=str(data.get("title") or data.get("name") or "").strip(),
                finish=finish,
                colour=parse_colour(data.get("colour")),
                texture=str(data.get("texture") or "").strip(),
                properties=parse_appearance_properties(data.get("properties")),
                materials=_names(data.get("materials")),
                processes=_names(data.get("processes")),
                suppliers=parse_suppliers(data.get("suppliers")),
                notes=str(data.get("notes") or ""),
                updated_at=now,
            )
        elif kind == "ergonomic_limit":
            entry = ErgonomicLimitEntry(
                id=f"el_{uuid.uuid4().hex[:12]}",
                name=_name(data.get("name")),
                title=str(data.get("title") or data.get("name") or "").strip(),
                applies_to=str(data.get("applies_to") or "").strip(),
                notes=str(data.get("notes") or ""),
                updated_at=now,
                **parse_ergonomic_limit(data),
            )
        elif kind == "protocol":
            entry = ProtocolEntry(
                id=f"pc_{uuid.uuid4().hex[:12]}",
                name=_name(data.get("name")),
                notes=str(data.get("notes") or ""),
                updated_at=now,
                **parse_protocol(data),
            )
        elif kind == "organisation":
            title = str(data.get("title") or data.get("name") or "").strip()
            if not title:
                raise CatalogError("an organisation needs its title, the name it trades as")
            try:
                fields = parse_organisation(data)
            except OrganisationError as exc:
                raise CatalogError(str(exc)) from exc
            name = data.get("name") or re.sub(r"[^a-z0-9]+", "_", org_key(title))[:63].strip("_")
            entry = OrganisationEntry(
                id=f"or_{uuid.uuid4().hex[:12]}",
                name=_name(name),
                title=title[:120],
                notes=str(data.get("notes") or ""),
                updated_at=now,
                **fields,
            )
            self._check_org_keys(entry, owner)
        elif kind in _reference().REFERENCE_KINDS:
            ref = _reference()
            entry = ref.ReferenceEntry(  # type: ignore[assignment]
                id=f"{ref.KIND_SCHEMAS[kind].prefix}_{uuid.uuid4().hex[:12]}",
                name=_name(data.get("name")),
                kind=kind,
                notes=str(data.get("notes") or ""),
                updated_at=now,
                **ref.parse_reference(kind, data),
            )
        else:
            raise CatalogError(
                "kind must be process, material, component, appearance, ergonomic_limit, "
                "protocol, organisation, stock, standard, software or tool"
            )
        if isinstance(entry, ComponentEntry):
            self._link_component(entry, data.get("manufacturer_org"), owner)
        self._save(entry, by, new=True, owner=owner)
        if isinstance(entry, OrganisationEntry) and relink:
            self.relink_organisations(by=by)
        return entry

    def publish(self, entry_id: str, *, by: str = "", editor: Any = FROM_CONTEXT) -> Any:
        """Move an account's entry into the shared library, for every account.

        Only the deployment (an unscoped ``editor``) may publish: an account
        cannot decide what everyone sees. The entry keeps its id, so the
        account's projects that point at it still do; the account no longer
        owns it and cannot change it. Refused when the shared library already
        has an entry of that kind and name.
        """
        if resolve(editor) is not None:
            raise CatalogPermissionError(
                "only the deployment can publish to the shared library; an account cannot"
            )
        owner = self.owner_of(entry_id)
        entry = self.get(entry_id, viewer=None)
        if owner is None:
            raise CatalogError(f"{entry.name} is already in the shared library")
        with self._lock:
            clash = self._conn.execute(
                "SELECT 1 FROM catalog_entries WHERE kind = ? AND name = ? AND owner = ''",
                (entry.kind, entry.name),
            ).fetchone()
            if clash:
                raise CatalogError(
                    f"the shared library already has a {entry.kind} named {entry.name}"
                )
            self._conn.execute(
                "UPDATE catalog_entries SET owner = '' WHERE id = ? AND owner = ?",
                (entry_id, owner),
            )
            self._conn.commit()
        logger.info(
            "catalog_entry_published",
            entry_id=entry_id,
            kind=entry.kind,
            name=entry.name,
            from_account=owner,
            by=by,
        )
        return entry

    def update(
        self, entry_id: str, changes: dict[str, Any], *, by: str = "", editor: Any = FROM_CONTEXT
    ) -> Any:
        """Change an entry; rules are replaced, properties merged by name.

        ``editor`` is the account asking (``None``: unscoped, may change any).
        An account may change only its own entries; shared ones are refused.
        """
        editor = resolve(editor)
        entry = self.get(entry_id, viewer=editor)
        if editor is not None and self.owner_of(entry.id) != editor:
            raise CatalogPermissionError(
                f"{entry.name} is shared library data; register your own {entry.kind} instead"
            )
        if entry.kind in _reference().REFERENCE_KINDS:
            ref = _reference()
            parsed = ref.parse_reference(entry.kind, ref.merge_for_update(entry, changes))
            for key, value in parsed.items():
                setattr(entry, key, value)
            if "notes" in changes:
                entry.notes = str(changes["notes"] or "")
            entry.version += 1
            entry.updated_at = self._clock()
            self._save(entry, by, new=False)
            return entry
        if isinstance(entry, ProcessEntry):
            allowed = {"title", "machine_kinds", "material_families", "rules", "notes"}
        elif isinstance(entry, OrganisationEntry):
            allowed = {
                "title",
                "roles",
                "aliases",
                "status",
                "status_reason",
                "country",
                "regions",
                "website",
                "quote_url",
                "certifications",
                "contacts",
                "lifecycle_policy",
                "connector",
                "notes",
            }
        elif isinstance(entry, ComponentEntry):
            allowed = {
                "title",
                "specs",
                "geometry",
                "material",
                "suppliers",
                "notes",
                "models",
                "manufacturer",
                "manufacturer_org",
                "mpn",
                "datasheet",
                "interfaces",
                "form_code",
                "ratings",
                "performance",
                "lifecycle",
                "ecad",
            }
        elif isinstance(entry, ErgonomicLimitEntry):
            allowed = {
                "title",
                "applies_to",
                "min",
                "max",
                "population",
                "source_kind",
                "source_ref",
                "notes",
            }
        elif isinstance(entry, ProtocolEntry):
            allowed = {
                "title",
                "layer",
                "carries",
                "transport",
                "spec_owner",
                "spec_url",
                "openness",
                "used_by",
                "aliases",
                "versions",
                "notes",
            }
        elif isinstance(entry, AppearanceEntry):
            allowed = {
                "title",
                "finish",
                "colour",
                "texture",
                "properties",
                "materials",
                "processes",
                "suppliers",
                "notes",
            }
        else:
            allowed = {"title", "designation", "forms", "properties", "processes", "notes", "stock"}
        unknown = set(changes) - allowed
        if unknown:
            raise CatalogError(f"cannot change {', '.join(sorted(unknown))}")
        if isinstance(entry, ErgonomicLimitEntry):
            merged = {
                "limit_kind": entry.limit_kind,
                "min": entry.min,
                "max": entry.max,
                "population": entry.population,
                "source_kind": entry.source_kind,
                "source_ref": entry.source_ref,
                **{k: v for k, v in changes.items() if k in {"min", "max", "population"}},
            }
            if "source_kind" in changes or "source_ref" in changes:
                merged["source_kind"] = changes.get("source_kind", entry.source_kind)
                merged["source_ref"] = changes.get("source_ref", entry.source_ref)
            parsed = parse_ergonomic_limit(merged)
            entry.min, entry.max = parsed["min"], parsed["max"]
            entry.population = parsed["population"]
            entry.source_kind, entry.source_ref = parsed["source_kind"], parsed["source_ref"]
            entry.needs_review = parsed["needs_review"]
            if "applies_to" in changes:
                entry.applies_to = str(changes["applies_to"] or "").strip()
        elif isinstance(entry, ProtocolEntry):
            current = entry.as_dict()
            parsed = parse_protocol({**current, **changes})
            for key, value in parsed.items():
                setattr(entry, key, value)
        elif isinstance(entry, OrganisationEntry):
            if "status" in changes and "status_reason" not in changes:
                changes = {**changes, "status_reason": entry.status_reason}
            try:
                fields = parse_organisation(changes, partial=True)
            except OrganisationError as exc:
                raise CatalogError(str(exc)) from exc
            for key, value in fields.items():
                setattr(entry, key, value)
            if "title" in changes:
                entry.title = str(changes["title"] or "").strip()[:120] or entry.title
            self._check_org_keys(entry, self.owner_of(entry.id))
        elif isinstance(entry, AppearanceEntry):
            if "finish" in changes:
                if changes["finish"] not in APPEARANCE_FINISHES:
                    raise CatalogError(f"finish must be one of {', '.join(APPEARANCE_FINISHES)}")
                entry.finish = str(changes["finish"])
            if "colour" in changes:
                entry.colour = parse_colour(changes["colour"])
            if "texture" in changes:
                entry.texture = str(changes["texture"] or "").strip()
            if "properties" in changes:
                entry.properties = {
                    **entry.properties,
                    **parse_appearance_properties(changes["properties"]),
                }
            if "materials" in changes:
                entry.materials = _names(changes["materials"])
            if "processes" in changes:
                entry.processes = _names(changes["processes"])
            if "suppliers" in changes:
                entry.suppliers = parse_suppliers(changes["suppliers"])
        elif isinstance(entry, ComponentEntry):
            if "models" in changes:
                proposed = parse_models(changes["models"])
                previous = {(m["model_id"], m["version"]): m for m in entry.models}

                def content(model: dict[str, Any]) -> dict[str, Any]:
                    return {k: v for k, v in model.items() if k not in {"status", "status_reason"}}

                for model in proposed:
                    old = previous.get((model["model_id"], model["version"]))
                    if old and content(old) != content(model):
                        raise CatalogError(
                            "published model content is immutable; increment its version"
                        )
                if set(previous) - {(m["model_id"], m["version"]) for m in proposed}:
                    raise CatalogError(
                        "retain published model versions; withdraw instead of removing"
                    )
                entry.models = proposed
            if "specs" in changes:
                incoming = _body_specs(entry.family, changes["specs"])
                kept = dict(entry.specs)
                if entry.family in BODY_FAMILIES and "height_mm" in incoming:
                    # An entry saved before the rule named its height thickness_mm.
                    kept.pop("thickness_mm", None)
                entry.specs = merge_specs(kept, incoming)
            for key in ("manufacturer", "mpn"):
                if key in changes:
                    setattr(entry, key, str(changes[key] or "").strip())
            if "datasheet" in changes:
                entry.datasheet = parse_link("datasheet", changes["datasheet"])
            if "interfaces" in changes:
                entry.interfaces = parse_interfaces(changes["interfaces"])
            if "ratings" in changes:
                # Replaced as a whole, like suppliers: the datasheet's tables are one set.
                entry.ratings = _part_data().parse_ratings(changes["ratings"])
            if "performance" in changes:
                # Replaced as a whole, like ratings: the tables are one set.
                entry.performance = _performance().parse_performance(changes["performance"])
            if "lifecycle" in changes:
                entry.lifecycle = _part_data().parse_lifecycle(changes["lifecycle"])
            if "ecad" in changes:
                entry.ecad = _part_data().parse_ecad(changes["ecad"])
            if "form_code" in changes:
                entry.form_code = parse_form_code(changes["form_code"])
            if "geometry" in changes:
                geometry = parse_geometry(changes["geometry"])
                check_fidelity_replacement(entry.geometry, geometry)
                entry.geometry = geometry
            if "material" in changes:
                entry.material = check_material(changes["material"])
            if "suppliers" in changes:
                entry.suppliers = parse_suppliers(changes["suppliers"])
            review_estimates(entry, self._clock())
            if {"manufacturer", "manufacturer_org", "suppliers"} & set(changes):
                if "manufacturer" in changes and "manufacturer_org" not in changes:
                    entry.manufacturer_org = ""
                self._link_component(
                    entry, changes.get("manufacturer_org"), self.owner_of(entry.id)
                )
        elif isinstance(entry, ProcessEntry):
            if "machine_kinds" in changes:
                entry.machine_kinds = _choices(
                    "machine_kinds", changes["machine_kinds"], MACHINE_KINDS
                )
            if "material_families" in changes:
                entry.material_families = _choices(
                    "material_families", changes["material_families"], MATERIAL_FAMILIES
                )
            if "rules" in changes:
                entry.rules = parse_rules(changes["rules"])
        else:
            if "forms" in changes:
                entry.forms = _choices("forms", changes["forms"], MATERIAL_FORMS)
            if "properties" in changes:
                entry.properties = {**entry.properties, **parse_properties(changes["properties"])}
            if "processes" in changes:
                entry.processes = [str(p).strip().lower() for p in changes["processes"] or []]
            if "designation" in changes:
                entry.designation = str(changes["designation"] or "").strip()
            if "stock" in changes:
                entry.stock = parse_stock(changes["stock"])
        if "title" in changes and not isinstance(entry, OrganisationEntry):
            entry.title = str(changes["title"] or "").strip()
        if "notes" in changes:
            entry.notes = str(changes["notes"] or "")
        entry.version += 1
        entry.updated_at = self._clock()
        self._save(entry, by, new=False)
        if isinstance(entry, OrganisationEntry):
            self.relink_organisations(by=by)
        return entry

    def decide_estimate(
        self,
        entry_id: str,
        decision: str,
        *,
        decided_by: str,
        reason: str = "",
        editor: Any = FROM_CONTEXT,
    ) -> Any:
        """A person's decision on a component's proposed estimates (R8).

        The only way past ``proposed``: ``library.update_component`` cannot set
        ``estimate_review``, and ``decided_by`` comes from the approval that
        reached the tool, never from the model.
        """
        if decision not in ESTIMATE_DECISIONS:
            raise CatalogError("decision is accept or reject")
        if not decided_by.strip():
            raise CatalogError("a decision on estimates names the person who made it")
        editor = resolve(editor)
        entry = self.get(entry_id, "component", viewer=editor)
        if editor is not None and self.owner_of(entry.id) != editor:
            raise CatalogPermissionError(f"{entry.name} is shared library data")
        review = entry.estimate_review or {}
        if review.get("status") != "proposed":
            raise CatalogError(
                f"{entry.name} has no proposed estimates to decide"
                + (f" (they are {review['status']})" if review.get("status") else "")
            )
        now = self._clock()
        entry.estimate_review = {
            **review,
            "status": "accepted" if decision == "accept" else "rejected",
            "decided_by": decided_by.strip(),
            "decided_at": now,
            "reason": reason.strip()[:500],
        }
        entry.version += 1
        entry.updated_at = now
        self._save(entry, decided_by, new=False)
        logger.info("library_estimate_decided", entry=entry.name, decision=decision)
        return entry

    # ── organisations (FORGE-450) ────────────────────────────────────────

    def _org_index(self, viewer: str | None) -> dict[str, OrganisationEntry]:
        index: dict[str, OrganisationEntry] = {}
        for org in self.list("organisation", viewer=viewer):
            for key in org.keys():
                index.setdefault(key, org)
        return index

    def _check_org_keys(self, entry: OrganisationEntry, owner: str | None) -> None:
        """Two organisations may not answer to the same name or alias."""
        for key, other in self._org_index(owner).items():
            if other.id != entry.id and key in entry.keys():
                raise CatalogError(
                    f"'{key}' already names {other.title} ({other.id}); "
                    "add it there as an alias, or use a different name"
                )

    def resolve_organisation(
        self, text: Any, *, viewer: Any = FROM_CONTEXT
    ) -> OrganisationEntry | None:
        """The organisation ``text`` names: its id, or any recorded spelling. None if none."""
        viewer = resolve(viewer)
        ref = str(text or "").strip()
        if not ref:
            return None
        if ref.startswith("or_"):
            try:
                found = self.get(ref, "organisation", viewer=viewer)
            except CatalogNotFoundError:
                return None
            return found if isinstance(found, OrganisationEntry) else None
        return self._org_index(viewer).get(org_key(ref))

    def _link_component(self, entry: ComponentEntry, explicit: Any, owner: str | None) -> None:
        """Point the manufacturer and each offer at their organisations where they resolve."""
        if explicit:
            org = self.resolve_organisation(str(explicit), viewer=owner)
            if org is None:
                raise CatalogError(f"manufacturer_org {explicit!r} is not an organisation")
            entry.manufacturer_org = org.id
        elif entry.manufacturer and not entry.manufacturer_org:
            org = self.resolve_organisation(entry.manufacturer, viewer=owner)
            entry.manufacturer_org = org.id if org else ""
        for row in entry.suppliers:
            if not row.get("org"):
                org = self.resolve_organisation(row.get("supplier"), viewer=owner)
                if org is not None:
                    row["org"] = org.id
            elif self.resolve_organisation(row["org"], viewer=owner) is None:
                raise CatalogError(f"supplier org {row['org']!r} is not an organisation")

    def relink_organisations(self, *, by: str = "") -> int:
        """Link components whose manufacturer or offers name an organisation but do not
        point at it yet. Returns how many entries changed (each gets a new version)."""
        index = self._org_index(None)
        changed = 0
        for comp in self.list("component", viewer=None):
            touched = False
            if comp.manufacturer and not comp.manufacturer_org:
                org = index.get(org_key(comp.manufacturer))
                if org is not None and (self.owner_of(org.id) in (None, self.owner_of(comp.id))):
                    comp.manufacturer_org, touched = org.id, True
            for row in comp.suppliers:
                if not row.get("org"):
                    org = index.get(org_key(row.get("supplier")))
                    if org is not None:
                        row["org"], touched = org.id, True
            if touched:
                comp.version += 1
                comp.updated_at = self._clock()
                self._save(comp, by or "organisation-link", new=False)
                changed += 1
        if changed:
            logger.info("catalog_organisations_relinked", components=changed)
        return changed


def _fmt(value: float) -> str:
    return f"{value:g}"


def summarize_process(entry: ProcessEntry) -> str:
    """One line for a flow's context: the process and its rules."""
    parts = []
    for rule in entry.rules:
        scope = f" ({rule['material_family']})" if rule.get("material_family") else ""
        if rule["kind"] == "tolerance":
            parts.append(f"tolerance {_fmt(rule['value'])} mm{scope}")
        elif rule["kind"] == "envelope":
            dims = "x".join(_fmt(v) for v in rule["max_dims_mm"])
            parts.append(f"envelope {dims} mm{scope}")
        else:
            if "min" in rule:
                parts.append(f"{rule['kind']} >= {_fmt(rule['min'])} {rule['unit']}{scope}")
            if "max" in rule:
                parts.append(f"{rule['kind']} <= {_fmt(rule['max'])} {rule['unit']}{scope}")
    review = sorted({r["kind"] for r in entry.rules if r.get("needs_review")})
    if review:
        parts.append(f"assumed, needs review: {', '.join(review)}")
    head = (
        f"{entry.title or entry.name} [{entry.id}] {entry.family}"
        + (f", on {', '.join(entry.machine_kinds)}" if entry.machine_kinds else "")
        + (f", makes {', '.join(entry.material_families)}" if entry.material_families else "")
    )
    return f"{head}: {'; '.join(parts) or 'no rules recorded'}"


_SHORT = {
    "density_kg_m3": "density",
    "youngs_modulus_mpa": "E",
    "yield_strength_mpa": "yield",
    "ultimate_strength_mpa": "UTS",
    "max_service_temp_c": "max service",
    "cost_per_kg": "cost",
}


def summarize_material(entry: MaterialEntry) -> str:
    """One line for a flow's context: the material and its key properties."""
    parts = [
        f"{_SHORT[k]} {_fmt(p.value)} {p.unit}" for k, p in entry.properties.items() if k in _SHORT
    ]
    review = sorted(k for k, p in entry.properties.items() if p.needs_review)
    if review:
        parts.append(f"assumed, needs review: {', '.join(review)}")
    head = (
        f"{entry.title or entry.name} [{entry.id}] {entry.family}"
        + (f" {entry.designation}" if entry.designation else "")
        + (f", forms {', '.join(entry.forms)}" if entry.forms else "")
    )
    return f"{head}: {'; '.join(parts) or 'no properties recorded'}"


def summarize_component(entry: ComponentEntry) -> str:
    """One line: the part, its standard and size, its key specs."""
    parts = [f"{k} {_fmt(v.value)} {v.unit}" for k, v in list(entry.specs.items())[:6]]
    if entry.ratings:
        parts.append(f"{len(entry.ratings)} datasheet ratings")
    if entry.performance:
        parts.append(f"{len(entry.performance)} performance tables")
    status = entry.lifecycle.get("status")
    if status and status != "active":
        parts.append(f"lifecycle {status.upper()}")
    head = f"{entry.title or entry.name} [{entry.id}] {entry.family}" + (
        f" {entry.standard} {entry.size}".rstrip() if entry.standard or entry.size else ""
    )
    return f"{head}: {'; '.join(parts) or 'no specs recorded'}"


def summarize_appearance(entry: AppearanceEntry) -> str:
    """One line: the finish, its colour and how it was sourced."""
    colour = entry.colour
    named = " ".join(
        part for part in (colour.get("code"), colour.get("name")) if part
    ) or colour.get("system", "")
    parts = [f"colour {named} ({colour.get('srgb_hex')} on screen)"]
    if entry.texture:
        parts.append(f"texture {entry.texture}")
    parts += [f"{k} {_fmt(v.value)} {v.unit}" for k, v in entry.properties.items()]
    review = sorted(k for k, v in entry.properties.items() if v.needs_review)
    if colour.get("needs_review"):
        review.insert(0, "colour")
    if review:
        parts.append(f"assumed, needs review: {', '.join(review)}")
    head = f"{entry.title or entry.name} [{entry.id}] {entry.finish}" + (
        f", for {', '.join(entry.materials)}" if entry.materials else ""
    )
    return f"{head}: {'; '.join(parts)}"


def summarize_ergonomic_limit(entry: ErgonomicLimitEntry) -> str:
    """One line: the limit, what it applies to, for whom, and its source."""
    bounds = []
    if entry.min is not None:
        bounds.append(f">= {_fmt(entry.min)} {entry.unit}")
    if entry.max is not None:
        bounds.append(f"<= {_fmt(entry.max)} {entry.unit}")
    review = "; assumed, needs review" if entry.needs_review else ""
    return (
        f"{entry.title or entry.name} [{entry.id}] {entry.limit_kind} {' and '.join(bounds)}"
        f"{f' ({entry.applies_to})' if entry.applies_to else ''}, for {entry.population}; "
        f"source: {entry.source_ref or entry.source_kind}{review}"
    )


def summarize_protocol(entry: ProtocolEntry) -> str:
    """One line: the protocol, its layer, what it carries over what, and its source."""
    aliases = f"; also written {', '.join(entry.aliases)}" if entry.aliases else ""
    return (
        f"{entry.title or entry.name} [{entry.id}] {entry.layer}: {entry.carries} over "
        f"{entry.transport} ({entry.openness}, {entry.spec_owner}){aliases}; "
        f"source: {entry.spec_url}"
    )


def protocol_for_bus(
    catalog: SqliteCatalog, bus: str, *, viewer: Any = FROM_CONTEXT
) -> ProtocolEntry | None:
    """The protocol a component interface's ``bus`` names, or ``None``.

    The bus matches, ignoring case and surrounding space, a protocol's name or one of
    its aliases. Nothing is guessed: a bus no protocol names gives ``None``.
    """
    word = str(bus or "").strip().lower()
    if not word:
        return None
    for entry in catalog.list("protocol", viewer=viewer):
        if isinstance(entry, ProtocolEntry) and (word == entry.name or word in entry.aliases):
            return entry
    return None
