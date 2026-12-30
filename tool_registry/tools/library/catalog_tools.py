"""``library.*`` tools for processes and materials (FORGE-451, FORGE-446).

Registered on the same ``library`` adapter as the machine tools. Reads are
read-only; ``register_*`` and ``update_*`` are additive writes, held for the
person when the project's approval policy holds writes. Estimates are saved as
``proposed`` either way and count only once a person accepts them (R8,
``twin.confirm_estimate``). The service is the same object the machine tools use (in-process in
the gateway, over HTTP from the sidecar).

Where the owner delegates human authority, an agent's register or update for
a person runs without the hold, and the change is recorded as
``agent X on behalf of Y`` (:func:`library_author`): delegated, never as
checked by that person.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Protocol

import structlog

from mcp_core.guardrails import (
    APPROVED_BY_ARG,
    DELEGATED_AGENT_ARG,
    HumanAuthorityRequiredError,
    delegated_authority,
    delegated_label,
    reject_caller_supplied_approver,
    strip_reserved_arguments,
)
from observability.tracing import get_tracer
from tool_registry.mcp_server.handlers import ResourceLimits, ToolManifest

logger = structlog.get_logger(__name__)

tracer = get_tracer("tool_registry.tools.library.catalog_tools")

PROCESS_FAMILIES = [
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
]
COMPONENT_FAMILIES = [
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
]
MATERIAL_FAMILIES = [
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
]

#: FORGE-631: an appearance is filtered by its finish.
APPEARANCE_FINISHES = [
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
]
#: FORGE-635: an ergonomic limit is filtered by the feature kind it bounds.
ERGONOMIC_KINDS = [
    "grip_diameter",
    "grip_width",
    "handle_length",
    "finger_clearance",
    "button_size",
    "actuation_force",
    "operating_height",
    "reach_distance",
    "product_mass",
]

#: FORGE-934: a protocol is filtered by the layer it works at; how open its spec is.
#: Kept equal to twin_core.library.catalog by tests/unit/test_library_protocols.py.
PROTOCOL_LAYERS = [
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
]
PROTOCOL_OPENNESS = [
    "open-spec",
    "open-source-defined",
    "vendor-published",
    "standard-paid",
    "closed",
]

#: FORGE-445: the four reference kinds and their families; kept equal to
#: twin_core.library.reference_kinds by tests/unit/test_library_reference_kinds.py.
REFERENCE_FAMILIES: dict[str, list[str]] = {
    "stock": [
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
    ],
    "standard": [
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
    ],
    "software": [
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
    ],
    "consumable": [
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
    ],
    "tool": [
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
    ],
}
#: Each reference kind's family field, plural and what to give when registering one.
_REFERENCE: dict[str, tuple[str, str, str]] = {
    "stock": (
        "form",
        "stock",
        "Add a raw material form you can buy in a stated size: name (identifier, e.g. "
        "cf_plate_3mm_toray_t700), title, form, material (the library material or its "
        "description), manufacturer, supplier, mpn, product_url and specs, each "
        "{value, unit} in its one unit: thickness_mm, width_mm, length_mm, height_mm, "
        "diameter_mm, outer_diameter_mm, inner_diameter_mm, wall_mm (mm), "
        "linear_mass_g_per_m (g/m), areal_mass_g_per_m2 (g/m2), mass_g (g); at least one "
        "of thickness, diameter, outer diameter, width or height.",
    ),
    "standard": (
        "domain",
        "standards",
        "Add a standard or regulation: name (identifier, e.g. astm_f3411_22a), title, "
        "domain, designation (as published, e.g. ASTM F3411-22a), publisher, edition, "
        "status (current, superseded, withdrawn, draft, proposed), jurisdiction, access "
        "(free, paid, members), url (a public https page for it) and clauses [{id, title, "
        "summary}]. A summary is in your own words: never copy a paid standard's text.",
    ),
    "software": (
        "category",
        "software",
        "Add software or firmware a design runs: name (identifier, e.g. px4_autopilot), "
        "title, category, maintainer, licence (an SPDX identifier read from the "
        "repository, e.g. BSD-3-Clause, GPL-3.0-only; NONE when there is none, NOASSERTION "
        "when it is custom or unclear), licence_note (the licence as read), summary, "
        "repository_url, homepage, status (active, maintained-slow, dormant, archived, "
        "unverified), last_activity and release_date (YYYY, YYYY-MM or YYYY-MM-DD), "
        "latest_release, languages, supported_hardware and protocols (library protocol "
        "names it speaks, e.g. mavlink-2, crsf-receiver-to-fc-rc-link).",
    ),
    "consumable": (
        "family",
        "consumables",
        "Add a consumable an assembly uses up: name (identifier, e.g. kester_sac305_0p8mm), "
        "title, family (solder, flux, adhesive, threadlocker, conformal_coating, potting, "
        "thermal_interface, tape, desiccant, label, sealant, lubricant, cleaner, other), "
        "manufacturer, mpn, chemistry (e.g. SAC305, acrylic, silicone), package (e.g. 50 g "
        "syringe), product_url, datasheet_url and specs, each {value, unit}: temp_min_c, "
        "temp_max_c, melting_point_c (C, may be negative), cure_time_min, working_time_min "
        "(min), viscosity_cps (cP), thermal_conductivity_w_mk (W/m.K), "
        "dielectric_strength_kv_mm (kV/mm), shear_strength_mpa (MPa), breakaway_torque_nm "
        "(N.m), thickness_mm, width_mm, diameter_mm (mm), length_m (m), volume_ml (ml), "
        "mass_g (g).",
    ),
    "tool": (
        "category",
        "tools",
        "Add a tool or fixture a build or test needs: name (identifier, e.g. "
        "engineer_pa09), title, category, manufacturer, mpn, product_url, works_with "
        "(contact families or MPNs, connectors, wire types it suits) and specs, each "
        "{value, unit}: wire_min_awg (the lower AWG number, thickest wire), wire_max_awg "
        "(AWG), wire_min_mm2, wire_max_mm2 "
        "(mm2), max_force_n (N), max_thrust_n (N), max_torque_nm (N.m), max_current_a (A), "
        "max_voltage_v (V), max_power_w (W), accuracy_pct (%), mass_g (g).",
    ),
}

#: FORGE-450: an organisation's roles, statuses and regions; kept equal to
#: twin_core.library.organisations by tests/unit/test_library_organisations.py.
ORG_ROLES = ["manufacturer", "distributor", "fabricator", "test_lab"]
ORG_STATUSES = ["approved", "unreviewed", "blocked"]
ORG_REGIONS = ["UK", "EU", "Europe", "Asia", "Americas", "Oceania", "Africa", "Global"]
#: FORGE-895: what library.search covers; equal to twin_core.library.search.SEARCH_KINDS.
SEARCH_KINDS = [
    "component",
    "organisation",
    "material",
    "process",
    "machine",
    "appearance",
    "ergonomic_limit",
    "protocol",
    "stock",
    "standard",
    "software",
    "tool",
    "consumable",
]
_ERGONOMIC = (
    "limit_kind is the feature it bounds, each in one unit: grip_diameter, grip_width, "
    "handle_length, finger_clearance, button_size, operating_height, reach_distance (mm), "
    "actuation_force (N), product_mass (kg). Give min, max or both, applies_to (what kind "
    "of control or object, e.g. 'finger-operated push button'), population (who the "
    "figure is for, as the source states it) and the source (source_kind, source_ref: the "
    "document and its section or table). "
)
_PROTOCOL = (
    "layer is telemetry_command (MAVLink, MSP), rc_link (CRSF, SBUS, iBus), motor_esc "
    "(DShot, PWM, OneShot), bus_peripheral (DroneCAN, Cyphal, SMBus), gnss (NMEA, UBX, "
    "RTCM), video_osd (SmartAudio, Tramp, MSP DisplayPort), companion_middleware (uXRCE-DDS, "
    "ROS 2), logging, regulatory (ASTM F3411 Remote ID) or other. openness is open-spec, "
    "open-source-defined (the reference code is the spec), vendor-published, standard-paid "
    "or closed. spec_url is the public https link to the specification (no credentials or "
    "query tokens): it is the entry's source. aliases are the lower-case words a "
    "component's interface bus may use for it (crsf: crsf, elrs); used_by names the "
    "firmware and hardware that speak it. "
)
_APPEARANCE = (
    "colour is {system (ral, pantone, ncs, supplier or custom), code (e.g. RAL 9005; not "
    "for custom), name, srgb_hex (#RRGGBB, the on-screen value), source_kind, source_ref}: "
    "a screen sRGB of a RAL or Pantone code is an approximation, so source it like any "
    "value. properties is an object keyed by name: gloss_gu_60 (GU, ISO 2813 at 60 deg), "
    "coating_thickness_um, surface_roughness_ra_um (um), render_roughness and "
    "render_metallic (0..1, how a renderer draws it: usually user or assumption). "
)

_SOURCES = (
    "Every value is {value, unit, source_kind, source_ref}. source_kind is standard, "
    "datasheet, manufacturer_spec, supplier or measurement (each needs source_ref: the "
    "standard and clause, the datasheet URL, the measurement note), user (the person said "
    "so) or assumption (flagged for review). Never fill a value you were not given."
)
_RULES = (
    "rules is a list of {kind, min and/or max (mm or deg), material_family (optional: the "
    "rule applies only to that family), source_kind, source_ref}. kind is wall_thickness, "
    "hole_diameter, inside_corner_radius, bend_radius, feature_size (mm), draft_angle, "
    "overhang_angle (deg), envelope (max_dims_mm [x, y, z]) or tolerance (value, mm). "
)
_SPECS = (
    "specs is an object keyed by name, each {value, unit, source_kind, source_ref}: "
    "nominal_diameter_mm, thread_pitch_mm, length_mm, head_diameter_mm, head_height_mm, "
    "socket_size_mm, socket_depth_mm, width_across_flats_mm, height_mm, inner_diameter_mm, "
    "outer_diameter_mm, thickness_mm, bore_mm, width_mm, travel_mm (mm); dynamic_load_kn, "
    "static_load_kn, fatigue_load_limit_kn (kN); reference_speed_rpm, limiting_speed_rpm "
    "(rpm); mass_kg (kg); force_n (N); torque_nm (N m); voltage_v (V); capacity_mah (mAh). "
    "An electronic part, one value each, a range as its min and max: input_voltage_min_v, "
    "input_voltage_max_v, output_voltage_v (V); output_current_a (the maximum continuous "
    "output), current_limit_a (a switch or peak current limit) (A); supply_current_ma (mA); "
    "switching_frequency_khz (kHz); power_w (W); operating_temp_min_c, "
    "operating_temp_max_c (C). "
    "Performance figures, as printed (FORGE-936): kv_rpm_per_v (rpm/V), "
    "winding_resistance_mohm, internal_resistance_mohm (mOhm), no_load_current_a, "
    "peak_current_a, max_continuous_discharge_a (A), nominal_voltage_v (V), pitch_mm (mm), "
    "blade_count (count), gyro_noise_density_mdps_rthz (mdps/rtHz), gyro_range_dps (deg/s), "
    "accel_noise_density_ug_rthz (ug/rtHz), accel_range_g (g), output_data_rate_max_hz, "
    "update_rate_hz (Hz), gnss_cep_m (m), time_to_first_fix_cold_s, "
    "time_to_first_fix_hot_s (s), latency_ms (ms), throughput_mbps (Mbit/s), "
    "transmit_power_mw (mW), range_km (km), range_accuracy_mm (mm); connectors, contacts "
    "and wire: rated_current_a (A), rated_voltage_v (V), contact_resistance_mohm (mohm), "
    "pin_count (count), mating_cycles (cycles), wire_min_awg and wire_max_awg (AWG; min is "
    "the lower number, the thickest wire), conductor_strands (count). "
    "A module, battery or electronic part is length_mm x width_mm x height_mm: its height "
    "is height_mm, never thickness_mm (that is for plates and washers). "
    "A size worked out rather than read (from a photo, a similar part or a package's "
    "nominal size) is source_kind estimate with method (printed, package_nominal, "
    "similar_part or photo, as scale.resolve gives it), source_ref its basis (the "
    "image_ref, the similar part's entry, the "
    "package code) and confidence (0 to 1). It never replaces a value that has a real "
    "source (that update is refused). The write saves at once, but a part holding "
    "estimates (or photo_estimate geometry) is saved with estimate_review proposed: it "
    "cannot back a fit, interference, DFM or release check until a person accepts it "
    "with twin.confirm_estimate, and changing an estimate proposes it again. "
)
_PART_DATA = (
    "Real part data (FORGE-906), each piece sourced like a value: ratings is a list of "
    "rows copied from the datasheet's tables, {param, kind, min, typ, max (any the "
    "datasheet gives), unit, conditions (its test conditions, e.g. VIN = 5 V, IOUT = 0.5 "
    "A), source_kind, source_ref (the datasheet URL and its table or page)}; kind is "
    "abs_max (Absolute Maximum Ratings), recommended (Recommended Operating Conditions) "
    "or electrical (Electrical Characteristics); param is one of supply_voltage_v, "
    "input_voltage_v, output_voltage_v, pin_voltage_v, dropout_voltage_v, "
    "forward_voltage_v, reverse_voltage_v, voltage_rating_v, esd_hbm_v, esd_cdm_v (V); "
    "output_current_a, input_current_a, forward_current_a, peak_current_a, "
    "current_limit_a, quiescent_current_a, leakage_current_a (A); power_dissipation_w, "
    "power_rating_w (W); junction_temp_c, operating_temp_c, storage_temp_c (degC); "
    "thermal_resistance_ja_c_per_w, thermal_resistance_jc_c_per_w (degC/W); "
    "switching_frequency_hz (Hz); capacitance_f (F), resistance_ohm (ohm), inductance_h "
    "(H), tolerance_pct (%). lifecycle is {status (active, nrnd, eol, obsolete or "
    "unknown), source_kind, source_ref (the maker's notice or the distributor's page), "
    "read_on (YYYY-MM-DD), last_time_buy?}. ecad is {symbol, footprint (KiCad ids, "
    "Library:Name, e.g. Regulator_Linear:AMS1117-3.3 and "
    "Package_TO_SOT_SMD:SOT-223-3_TabPin2), source_kind, source_ref}. A vendor SPICE "
    "model is a models entry of kind spice, engine ngspice. Copy only what the datasheet "
    "states; leave the rest out. The entry's part_data says what is still missing. "
    "performance (FORGE-936) is a list of tables, each {kind, title, conditions, columns, "
    "rows, reading, source_kind, source_ref, notes}: kind motor_bench (columns from "
    "throttle_pct, voltage_v, thrust_g, current_a, power_w, rpm, torque_nm, "
    "efficiency_g_per_w, temp_c; conditions e.g. {prop, voltage_v}), prop_coefficients "
    "(rpm, advance_ratio_j, ct, cp, eta, thrust_n, torque_nm) or battery_discharge "
    "(current_a, c_rate, capacity_mah, capacity_pct, voltage_v, temp_c); rows are lists of "
    "numbers in the columns' order, empty where the source prints nothing; reading is "
    "as_printed, read_from_image, read_off_plot or computed_by_source. Fitted values are "
    "never stored here: library.derived_properties works them out when read. "
)
_PROPERTIES = (
    "properties is an object keyed by name: density_kg_m3 (kg/m3), youngs_modulus_mpa, "
    "youngs_modulus_across_mpa, yield_strength_mpa, yield_strength_across_mpa, "
    "ultimate_strength_mpa, fatigue_strength_mpa, bending_strength_mpa, "
    "bending_strength_across_mpa, tensile_strength_across_mpa (MPa; woods and panels have no "
    "yield point, so give bending strength, never yield), poisson_ratio (-), elongation_pct "
    "(%), thermal_conductivity_w_mk (W/mK), cte_um_mk (um/mK), max_service_temp_c, "
    "melting_point_c (C), cost_per_kg (unit with currency, e.g. GBP/kg). "
)


def catalog_tool_ids() -> set[str]:
    """Every tool id this module registers.

    The ids are assembled per kind, which a literal-id source scan cannot
    see, so coverage checks import this (the same as ``distributor_tool_ids``).
    """
    ids = {
        "library.process_limits",
        "library.derived_properties",
        "library.standard_part",
        "library.resolve_component_model",
        "library.search",
        "library.check_buyability",
        "twin.confirm_estimate",
    }
    for kind, plural in (
        ("process", "processes"),
        ("material", "materials"),
        ("component", "components"),
        ("appearance", "appearances"),
        ("ergonomic_limit", "ergonomic_limits"),
        ("protocol", "protocols"),
        ("organisation", "organisations"),
        ("stock", "stock"),
        ("standard", "standards"),
        ("software", "software"),
        ("tool", "tools"),
        ("consumable", "consumables"),
    ):
        ids |= {
            f"library.list_{plural}",
            f"library.get_{kind}",
            f"library.register_{kind}",
            f"library.update_{kind}",
        }
    return ids


class CatalogService(Protocol):
    async def search(self, arguments: dict[str, Any]) -> dict[str, Any]: ...

    async def list_entries(self, kind: str, family: str | None) -> dict[str, Any]: ...

    async def get_entry(self, kind: str, ref: str) -> dict[str, Any]: ...

    async def register_entry(self, kind: str, data: dict[str, Any], by: str) -> dict[str, Any]: ...

    async def update_entry(
        self, kind: str, ref: str, changes: dict[str, Any], by: str
    ) -> dict[str, Any]: ...

    async def process_limits(self, ref: str, material: str | None) -> dict[str, Any]: ...

    async def decide_estimate(
        self, ref: str, decision: str, decided_by: str, reason: str
    ) -> dict[str, Any]: ...

    async def standard_part(
        self, family: str, size: str, length_mm: float | None
    ) -> dict[str, Any]: ...


Register = Callable[..., None]


def library_author(arguments: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Who a library write is recorded as, and the arguments without the reserved keys.

    ``agent X on behalf of Y`` when the dispatcher delegated the call (it sets
    the agent and the person, and a client can set neither), else ``mcp``.
    """
    agent = arguments.get(DELEGATED_AGENT_ARG)
    person = arguments.get(APPROVED_BY_ARG)
    clean = strip_reserved_arguments(arguments)
    if agent:
        return delegated_label(str(agent), str(person or "unknown")), clean
    return "mcp", clean


def with_authority(result: dict[str, Any], by: str) -> dict[str, Any]:
    """The service's result, saying who made the change and with what authority."""
    return {**result, "recorded_by": by, "authority": delegated_authority(by)}


def _limits() -> ResourceLimits:
    return ResourceLimits(max_memory_mb=128, max_cpu_seconds=10, max_disk_mb=1)


def bus_protocol(protocols: list[dict[str, Any]], bus: Any) -> str | None:
    """The name of the protocol an interface ``bus`` names, or ``None``.

    The same rule as ``twin_core.library.catalog.protocol_for_bus`` (a test pins it):
    the bus, ignoring case and surrounding space, is a protocol's name or an alias.
    """
    word = str(bus or "").strip().lower()
    if not word:
        return None
    for entry in sorted(protocols, key=lambda e: str(e.get("name", ""))):
        if word == entry.get("name") or word in (entry.get("aliases") or []):
            return str(entry["name"])
    return None


async def with_interface_protocols(
    service: CatalogService, result: dict[str, Any]
) -> dict[str, Any]:
    """A component result with ``interface_protocols``: each interface's protocol or null.

    Additive and best-effort: when the protocols cannot be read (an older gateway with
    no protocol routes), the result is returned as it was.
    """
    interfaces = (result.get("entry") or {}).get("interfaces") or []
    try:
        protocols = (await service.list_entries("protocol", None)).get("entries") or []
    except Exception as exc:  # noqa: BLE001 -- an extra field never fails the read
        logger.warning("interface_protocols_unavailable", error=str(exc))
        return result
    return {
        **result,
        "interface_protocols": [
            {
                "id": i.get("id"),
                "bus": i.get("bus"),
                "protocol": bus_protocol(protocols, i.get("bus")),
            }
            for i in interfaces
            if isinstance(i, dict)
        ],
    }


def register_catalog_tools(register: Register, service: CatalogService) -> None:
    """Add the process and material tools through the server's ``register_tool``."""

    def tool(
        tool_id: str,
        name: str,
        description: str,
        schema: dict[str, Any],
        handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> None:
        async def traced(arguments: dict[str, Any]) -> dict[str, Any]:
            with tracer.start_as_current_span(tool_id):
                return await handler(arguments)

        register(
            manifest=ToolManifest(
                tool_id=tool_id,
                adapter_id="library",
                name=name,
                description=description,
                capability="material_process_library",
                input_schema=schema,
                output_schema={"type": "object"},
                phase=1,
                resource_limits=_limits(),
            ),
            handler=traced,
        )

    ref_schema = {
        "type": "object",
        "properties": {"ref": {"type": "string", "description": "Entry id or name."}},
        "required": ["ref"],
    }

    async def check_buyability(args: dict[str, Any]) -> dict[str, Any]:
        """FORGE-972: every BOM line's buyable status from its dated offers, under a policy."""
        from datetime import UTC, datetime

        from tool_registry.tools.library.buyability import BomLine, check

        lines = [BomLine.model_validate(x) for x in args.get("lines") or []]
        if not lines:
            raise ValueError("lines must list at least one {ref, qty}")
        entries: dict[str, dict[str, Any] | None] = {}
        errors: dict[str, str] = {}
        for line in lines:
            try:
                got = await service.get_entry("component", line.ref)
                entries[line.ref] = got.get("entry", got) if isinstance(got, dict) else None
            except Exception as exc:
                # Only a real "not found" means not in the library; anything else (the
                # library unreachable) is reported as a failed lookup, never as absent.
                text = str(exc)
                if "no component" in text.lower() or "not found" in text.lower() or "404" in text:
                    entries[line.ref] = None
                else:
                    errors[line.ref] = text[:200]
        result = check(
            lines,
            entries,
            today=datetime.now(UTC).date(),
            within_days=int(args.get("within_days") or 30),
            policy=args.get("policy") or "hard",
            lookup_errors=errors,
        )
        logger.info(
            "library_buyability_checked",
            policy=result.policy,
            verdict=result.verdict,
            lines=len(result.lines),
            unbuyable=result.unbuyable_bom_lines,
        )
        return result.model_dump(mode="json")

    tool(
        "library.check_buyability",
        "Check a BOM Can Be Bought",
        "Whether each BOM line can be bought now, from the dated supplier offers on its library "
        "component (read them first with market.read_offer or a distributor tool). A line is "
        "buyable with an offer read within within_days (default 30) that is in stock, limited, "
        "pre-order or backorder, or whose stock covers the quantity. policy decides how much it "
        "matters: hard (default) fails on any unbuyable line, warn reports without failing, off "
        "does not check. Returns each line's best offer, the BOM cost per currency, and "
        "unbuyable_bom_lines: the metric a project's bom_buyable requirement binds to (severity "
        "error makes buying the parts a hard gate, warning makes it advisory). Reads only.",
        {
            "type": "object",
            "properties": {
                "lines": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "properties": {
                            "ref": {"type": "string", "description": "Component id or name."},
                            "qty": {"type": "integer", "minimum": 1, "default": 1},
                        },
                        "required": ["ref"],
                    },
                },
                "within_days": {"type": "integer", "minimum": 1, "default": 30},
                "policy": {"type": "string", "enum": ["hard", "warn", "off"], "default": "hard"},
            },
            "required": ["lines"],
        },
        check_buyability,
    )

    for kind, plural, families in (
        ("process", "processes", PROCESS_FAMILIES),
        ("material", "materials", MATERIAL_FAMILIES),
        ("component", "components", COMPONENT_FAMILIES),
        ("appearance", "appearances", APPEARANCE_FINISHES),
        ("ergonomic_limit", "ergonomic_limits", ERGONOMIC_KINDS),
        ("protocol", "protocols", PROTOCOL_LAYERS),
        ("organisation", "organisations", ORG_ROLES),
        *((k, _REFERENCE[k][1], REFERENCE_FAMILIES[k]) for k in _REFERENCE),
    ):

        async def list_(args: dict[str, Any], kind: str = kind) -> dict[str, Any]:
            return await service.list_entries(kind, args.get("family") or None)

        async def get_(args: dict[str, Any], kind: str = kind) -> dict[str, Any]:
            result = await service.get_entry(kind, str(args["ref"]))
            if kind == "component":
                # FORGE-934: each interface's bus read against the protocol library.
                result = await with_interface_protocols(service, result)
            return result

        async def register_(args: dict[str, Any], kind: str = kind) -> dict[str, Any]:
            by, data = library_author(args)
            result = await service.register_entry(kind, data, by)
            logger.info("library_entry_registered_over_mcp", kind=kind, by=by)
            return with_authority(result, by)

        async def update_(args: dict[str, Any], kind: str = kind) -> dict[str, Any]:
            by, data = library_author(args)
            changes = data.get("changes") or {}
            if not isinstance(changes, dict):
                raise ValueError("changes must be an object")
            result = await service.update_entry(kind, str(data["ref"]), changes, by)
            logger.info("library_entry_updated_over_mcp", kind=kind, by=by)
            return with_authority(result, by)

        tool(
            f"library.list_{plural}",
            f"List {plural.title()}",
            (
                f"The {plural} in the library with every "
                f"{'rule' if kind == 'process' else 'property'} and its source; family "
                f"{'(the finish) ' if kind == 'appearance' else ''}"
                f"{'(the feature kind) ' if kind == 'ergonomic_limit' else ''}"
                f"{'(the layer) ' if kind == 'protocol' else ''}"
                f"{'(the role) ' if kind == 'organisation' else ''}"
                f"{f'(the {_REFERENCE[kind][0]}) ' if kind in _REFERENCE else ''}"
                f"narrows the list. Read this before choosing a {kind} so the choice rests "
                "on recorded figures."
            ),
            {"type": "object", "properties": {"family": {"type": "string", "enum": families}}},
            list_,
        )
        tool(
            f"library.get_{kind}",
            f"Get {kind.title()}",
            f"One {kind} by id or name, with its sources and version history."
            + (
                " Any recorded spelling finds it: 'TI' and 'Texas Instruments Inc.' give the "
                "same organisation when either is its title or an alias."
                if kind == "organisation"
                else " interface_protocols gives, for each of its interfaces, the library "
                "protocol its bus names (by name or alias), or null when none does."
                if kind == "component"
                else ""
            ),
            ref_schema,
            get_,
        )
        required = ["name", "family"]
        register_props: dict[str, Any]
        if kind == "ergonomic_limit":
            register_desc = (
                "Add an ergonomic design limit: name (identifier, e.g. "
                "mil1472h_pushbutton_finger_diameter), title, limit_kind, min and/or max, "
                "applies_to, population and its source. "
                + _ERGONOMIC
                + _SOURCES
                + " Held for the person's approval when the project's approval policy holds writes."
            )
            register_props = {
                "name": {"type": "string"},
                "title": {"type": "string"},
                "limit_kind": {"type": "string", "enum": families},
                "min": {"type": "number"},
                "max": {"type": "number"},
                "unit": {"type": "string"},
                "applies_to": {"type": "string"},
                "population": {"type": "string"},
                "source_kind": {"type": "string"},
                "source_ref": {"type": "string"},
                "notes": {"type": "string"},
            }
            required = ["name", "limit_kind", "population", "source_kind"]
        elif kind in _REFERENCE:
            family_key = _REFERENCE[kind][0]
            register_desc = (
                _REFERENCE[kind][2]
                + " Give the entry's source (source_kind, source_ref: the page or document "
                "and the day read); a spec may name its own source, else it records the "
                "entry's. Held for the person's approval when the project's approval policy "
                "holds writes."
            )
            register_props = {
                "name": {"type": "string"},
                "title": {"type": "string"},
                family_key: {"type": "string", "enum": families},
                "source_kind": {"type": "string"},
                "source_ref": {"type": "string"},
                "specs": {"type": "object"},
                "clauses": {"type": "array", "items": {"type": "object"}},
                "notes": {"type": "string"},
            }
            required = ["name", "title", family_key, "source_kind"]
        elif kind == "protocol":
            register_desc = (
                "Add a wire or message protocol: name (lower-case identifier, e.g. mavlink2, "
                "crsf, dshot), title, layer, carries (what it moves, e.g. 'RC channels and "
                "link telemetry'), transport (e.g. 'UART 420 kbaud, half duplex'), "
                "spec_owner (who maintains the specification), spec_url, openness, used_by, "
                "aliases and versions. "
                + _PROTOCOL
                + "Held for the person's approval when the project's approval policy holds "
                "writes."
            )
            register_props = {
                "name": {"type": "string"},
                "title": {"type": "string"},
                "layer": {"type": "string", "enum": families},
                "carries": {"type": "string"},
                "transport": {"type": "string"},
                "spec_owner": {"type": "string"},
                "spec_url": {"type": "string", "format": "uri"},
                "openness": {"type": "string", "enum": list(PROTOCOL_OPENNESS)},
                "used_by": {"type": "array", "items": {"type": "string"}},
                "aliases": {"type": "array", "items": {"type": "string"}},
                "versions": {"type": "string"},
                "notes": {"type": "string"},
            }
            required = [
                "name",
                "title",
                "layer",
                "carries",
                "transport",
                "spec_owner",
                "spec_url",
                "openness",
            ]
        elif kind == "organisation":
            register_desc = (
                "Add an organisation once, however it is written: title (the name it trades "
                "as), roles (manufacturer, distributor, fabricator, test_lab; a company may "
                "have several), aliases (every other spelling, e.g. TI for Texas "
                "Instruments), country (ISO 3166 two-letter), regions it serves (UK, EU, "
                "Europe, Asia, Americas, Oceania, Africa, Global), website, quote_url, "
                "certifications (e.g. ISO 9001, IATF 16949), contacts [{role, url or a "
                "shared email}] (never a person's own details), lifecycle_policy, connector "
                "(the vendor connector id that quotes from it) and status (unreviewed, "
                "approved, or blocked with status_reason). Components whose manufacturer or "
                "offers name it are linked to it. Held for the person's approval when the "
                "project's approval policy holds writes."
            )
            register_props = {
                "name": {"type": "string"},
                "title": {"type": "string"},
                "roles": {"type": "array", "items": {"type": "string", "enum": families}},
                "aliases": {"type": "array", "items": {"type": "string"}},
                "status": {"type": "string", "enum": list(ORG_STATUSES)},
                "status_reason": {"type": "string"},
                "country": {"type": "string"},
                "regions": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(ORG_REGIONS)},
                },
                "website": {"type": "string"},
                "quote_url": {"type": "string"},
                "certifications": {"type": "array", "items": {"type": "string"}},
                "contacts": {"type": "array", "items": {"type": "object"}},
                "lifecycle_policy": {"type": "string"},
                "connector": {"type": "string"},
                "notes": {"type": "string"},
            }
            required = ["title", "roles"]
        elif kind == "appearance":
            register_desc = (
                "Add an appearance (colour, material and finish): name (identifier, e.g. "
                "black_anodised_6061), title, finish, colour, texture (a texture standard "
                "reference, e.g. VDI 3400 Ref 27), properties, materials and processes "
                "(library names it applies to) and suppliers [{supplier, sku, url}]. "
                + _APPEARANCE
                + _SOURCES
                + " Held for the person's approval when the project's approval policy holds writes."
            )
            register_props = {
                "name": {"type": "string"},
                "title": {"type": "string"},
                "finish": {"type": "string", "enum": families},
                "colour": {"type": "object"},
                "texture": {"type": "string"},
                "properties": {"type": "object"},
                "materials": {"type": "array", "items": {"type": "string"}},
                "processes": {"type": "array", "items": {"type": "string"}},
                "suppliers": {"type": "array", "items": {"type": "object"}},
                "notes": {"type": "string"},
            }
            required = ["name", "finish", "colour"]
        elif kind == "component":
            register_desc = (
                "Add a component, mechanical or electronic: name (identifier), title, family "
                "(module for a bought board or module such as a display or GNSS module, "
                "battery, electronic for a single chip, button or connector), origin "
                "(standard: dimensions from a standard's table, standard required; purchased: "
                "a supplier's part), size, specs, geometry ({generator, params} for a "
                "standard part, or {step_url, licence} / {step_work_product_id} for a "
                "purchased one, or {usd_url, sha256, licence, package_id, attribution} "
                "for an OpenUSD package, which simready.import builds; the licence must "
                "be an accepted one; any of them may add fidelity: maker_cad, datasheet_built, "
                "kicad_generic, photo_estimate or outline, best first, and a less faithful "
                "geometry never replaces a better one), material (a library material name, "
                "never a colour: a colour is the part's appearance), and suppliers "
                "[{supplier, sku, url, offer}], where offer is what you read: {read_on "
                "(YYYY-MM-DD), via (the tool or page), currency, breaks [{qty, unit_price}], "
                "stock, lead_time_days, confirmed (false for a search snippet or cached page)}. "
                "For a bought part also give manufacturer, mpn (the "
                "maker's order code), datasheet (an http(s) link) and interfaces [{id, bus, "
                "dir}] (dir in, out or bi), and form_code: the body of a function of g "
                "that draws the part once, in mm, centred on its body, x its length, y its "
                "height, z its width, with the same g primitives as a studio part (for a "
                "board: the PCB, its connectors and largest chips). A studio places it with "
                "g.model(name). Register a real part the first time you choose it, "
                "so later projects find it with library.list_components instead of "
                "researching it again. " + _SPECS + _PART_DATA + _SOURCES + " For a standard part, "
                "build the entry with library.standard_part and register what it returns. "
                "Held for the person's approval when the project's approval policy holds writes."
            )
            register_props = {
                "name": {"type": "string"},
                "title": {"type": "string"},
                "family": {"type": "string", "enum": families},
                "origin": {"type": "string", "enum": ["standard", "purchased"]},
                "standard": {"type": "string"},
                "size": {"type": "string"},
                "specs": {"type": "object"},
                "geometry": {"type": "object"},
                "models": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": (
                        "Versioned model representations with usage, limits, "
                        "pinned artifacts and dependencies."
                    ),
                },
                "material": {"type": "string"},
                "suppliers": {"type": "array", "items": {"type": "object"}},
                "manufacturer": {"type": "string"},
                "mpn": {"type": "string", "description": "The maker's order code."},
                "datasheet": {"type": "string", "description": "An http(s) link."},
                "interfaces": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "bus": {"type": "string"},
                            "dir": {"type": "string", "enum": ["in", "out", "bi"]},
                        },
                        "required": ["id", "bus"],
                    },
                },
                "form_code": {
                    "type": "string",
                    "description": (
                        "Drawing code for g.model(name): the body of a function of g, "
                        "mm, centred, x length, y height, z width. At most 6000 bytes."
                    ),
                },
                "ratings": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "param": {"type": "string"},
                            "kind": {
                                "type": "string",
                                "enum": ["abs_max", "recommended", "electrical"],
                            },
                            "min": {"type": "number"},
                            "typ": {"type": "number"},
                            "max": {"type": "number"},
                            "unit": {"type": "string"},
                            "conditions": {"type": "string"},
                            "source_kind": {"type": "string"},
                            "source_ref": {"type": "string"},
                        },
                        "required": ["param", "kind", "source_kind"],
                    },
                    "description": "Rows from the datasheet's rating tables.",
                },
                "performance": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "kind": {
                                "type": "string",
                                "enum": ["motor_bench", "prop_coefficients", "battery_discharge"],
                            },
                            "title": {"type": "string"},
                            "conditions": {"type": "object"},
                            "columns": {"type": "array", "items": {"type": "string"}},
                            "rows": {"type": "array", "items": {"type": "array"}},
                            "reading": {
                                "type": "string",
                                "enum": [
                                    "as_printed",
                                    "read_from_image",
                                    "read_off_plot",
                                    "computed_by_source",
                                ],
                            },
                            "source_kind": {"type": "string"},
                            "source_ref": {"type": "string"},
                            "notes": {"type": "string"},
                        },
                        "required": ["kind", "columns", "rows", "source_kind"],
                    },
                    "description": "Sourced tables: bench tests, coefficients, discharge.",
                },
                "lifecycle": {
                    "type": "object",
                    "properties": {
                        "status": {
                            "type": "string",
                            "enum": ["active", "nrnd", "eol", "obsolete", "unknown"],
                        },
                        "source_kind": {"type": "string"},
                        "source_ref": {"type": "string"},
                        "read_on": {"type": "string"},
                        "last_time_buy": {"type": "string"},
                    },
                    "required": ["status", "source_kind", "read_on"],
                },
                "ecad": {
                    "type": "object",
                    "properties": {
                        "symbol": {"type": "string"},
                        "footprint": {"type": "string"},
                        "source_kind": {"type": "string"},
                        "source_ref": {"type": "string"},
                    },
                    "required": ["source_kind"],
                },
                "notes": {"type": "string"},
            }
        elif kind == "process":
            register_desc = (
                "Add a manufacturing process: name (identifier, e.g. cnc_milling), title, "
                "family, machine_kinds (the machine library's kinds that run it), "
                "material_families it can make, and rules. "
                + _RULES
                + _SOURCES
                + " Held for the person's approval when the project's approval policy holds writes."
            )
            register_props = {
                "name": {"type": "string"},
                "title": {"type": "string"},
                "family": {"type": "string", "enum": families},
                "machine_kinds": {"type": "array", "items": {"type": "string"}},
                "material_families": {
                    "type": "array",
                    "items": {"type": "string", "enum": MATERIAL_FAMILIES},
                },
                "rules": {"type": "array", "items": {"type": "object"}},
                "notes": {"type": "string"},
            }
        else:
            register_desc = (
                "Add a material: name (identifier, e.g. aluminium_6061_t6), title, family, "
                "designation (the standard grade name), forms, processes it suits, and "
                "properties. "
                + _PROPERTIES
                + _SOURCES
                + " Held for the person's approval when the project's approval policy holds writes."
            )
            register_props = {
                "name": {"type": "string"},
                "title": {"type": "string"},
                "family": {"type": "string", "enum": families},
                "designation": {"type": "string"},
                "forms": {"type": "array", "items": {"type": "string"}},
                "processes": {"type": "array", "items": {"type": "string"}},
                "properties": {"type": "object"},
                "notes": {"type": "string"},
            }
        tool(
            f"library.register_{kind}",
            f"Register {kind.title()}",
            register_desc,
            {"type": "object", "properties": register_props, "required": required},
            register_,
        )
        tool(
            f"library.update_{kind}",
            f"Update {kind.title()}",
            (
                f"Change a {kind}: "
                + {
                    "process": "title, machine_kinds, material_families, rules (replaced) or "
                    "notes.",
                    "material": "title, designation, forms, processes, properties (merged by "
                    "name) or notes.",
                    "component": "title, specs (merged by name), geometry, material, "
                    "suppliers (replaced), manufacturer, manufacturer_org (an organisation "
                    "id or any of its spellings), mpn, datasheet, interfaces "
                    "(replaced), ratings (replaced: the datasheet's rows as one set), "
                    "performance (replaced: the part's tables as one set), "
                    "lifecycle, ecad, models (a published version is never changed: add a "
                    "new version or withdraw it) or notes.",
                    "appearance": "title, finish, colour (replaced), texture, properties "
                    "(merged by name), materials, processes, suppliers (replaced) or notes.",
                    "ergonomic_limit": "title, applies_to, min, max, population, "
                    "source_kind, source_ref or notes.",
                    "protocol": "title, layer, carries, transport, spec_owner, spec_url, "
                    "openness, used_by, aliases (replaced), versions or notes.",
                    "stock": "title, form, material, manufacturer, supplier, mpn, "
                    "product_url, specs (merged by name), source_kind, source_ref or notes.",
                    "standard": "title, domain, designation, publisher, edition, status, "
                    "jurisdiction, access, url, clauses (replaced), source_kind, source_ref "
                    "or notes.",
                    "software": "title, category, maintainer, licence, licence_note, summary, "
                    "repository_url, homepage, status, last_activity, latest_release, "
                    "release_date, languages, supported_hardware, protocols (lists replaced), "
                    "source_kind, source_ref or notes.",
                    "consumable": "title, family, manufacturer, mpn, chemistry, package, "
                    "product_url, datasheet_url, specs (merged by name), source_kind, "
                    "source_ref or notes.",
                    "tool": "title, category, manufacturer, mpn, product_url, works_with "
                    "(replaced), specs (merged by name), source_kind, source_ref or notes.",
                    "organisation": "title, roles, aliases (replaced), status and "
                    "status_reason, country, regions, website, quote_url, certifications, "
                    "contacts, lifecycle_policy, connector or notes.",
                }[kind]
                + " The old version is kept. Held for the person's approval when the "
                "project's approval policy holds writes."
            ),
            {
                "type": "object",
                "properties": {"ref": {"type": "string"}, "changes": {"type": "object"}},
                "required": ["ref", "changes"],
            },
            update_,
        )

    async def confirm_estimate(args: dict[str, Any]) -> dict[str, Any]:
        """R8: a person accepts or rejects a component's proposed estimates."""
        tool_id = "twin.confirm_estimate"
        reject_caller_supplied_approver(tool_id, args)
        person = args.get(APPROVED_BY_ARG)
        if not isinstance(person, str) or not person.strip():
            raise HumanAuthorityRequiredError(
                tool_id, "no approver reached the tool, so nothing was decided"
            )
        agent = args.get(DELEGATED_AGENT_ARG)
        decided_by = delegated_label(str(agent), person) if agent else person
        clean = strip_reserved_arguments(args)
        decision = clean.get("decision")
        if decision not in ("accept", "reject"):
            raise ValueError(f"{tool_id}: decision is 'accept' or 'reject'")
        reason = clean.get("reason")
        result = await service.decide_estimate(
            str(clean["ref"]),
            str(decision),
            decided_by,
            reason if isinstance(reason, str) else "",
        )
        logger.info("library_estimate_decided_over_mcp", decision=decision, delegated=bool(agent))
        return with_authority(result, decided_by)

    tool(
        "twin.confirm_estimate",
        "Confirm A Part's Estimates",
        (
            "Record a PERSON's decision on a library component's proposed estimates "
            "(sizes worked out from a photo, a similar part or a package, and photo_estimate "
            "geometry). Until accepted, a part holding estimates cannot back a fit, "
            "interference, DFM or release check: those report it as a gap. 'accept' "
            "records it as accepted; 'reject' marks the estimates for replacement. The "
            "deciding person is NOT an argument: this call is always held for a person, "
            "and whoever approves it is recorded. Changing an estimate later proposes it "
            "again."
        ),
        {
            "type": "object",
            "properties": {
                "ref": {"type": "string", "description": "Component id or name."},
                "decision": {"type": "string", "enum": ["accept", "reject"]},
                "reason": {"type": "string", "description": "Why, in a sentence."},
            },
            "required": ["ref", "decision"],
        },
        confirm_estimate,
    )

    async def limits(args: dict[str, Any]) -> dict[str, Any]:
        return await service.process_limits(str(args["ref"]), args.get("material") or None)

    async def standard(args: dict[str, Any]) -> dict[str, Any]:
        length = args.get("length_mm")
        designation = args.get("designation")
        if isinstance(designation, str) and designation.strip() and not args.get("family"):
            # No family: the whole designation is read ("ISO 4762 M4x25", "M2.5x6").
            return await service.standard_part("", designation.strip(), None)
        if not args.get("family") or not args.get("size"):
            raise ValueError("library.standard_part: give family and size, or a designation")
        return await service.standard_part(
            str(args["family"]), str(args["size"]), float(length) if length is not None else None
        )

    async def search(args: dict[str, Any]) -> dict[str, Any]:
        return await service.search(args)

    tool(
        "library.search",
        "Search Library",
        (
            "Search the whole library at once, before the web: components (name, MPN, title, "
            "maker and every spelling of it, suppliers, SKUs), organisations (manufacturers, "
            "distributors, fabricators, test labs by title, alias, country, region), "
            "materials, processes, machines and their operators, appearances, ergonomic "
            "limits and protocols (by name or alias, e.g. 'elrs'). Every word of q must "
            "match; results come best first, each naming the fields that matched. kinds "
            "narrows the kinds; role, region and status filter "
            "organisations and the components and machines linked to one (region UK finds "
            "parts with a UK seller and UK fabricators). A component made or sold only by a "
            "blocked organisation carries blocked: do not choose it without saying so."
        ),
        {
            "type": "object",
            "properties": {
                "q": {"type": "string", "description": "Words to find, e.g. 'xiao' or 'sls'."},
                "kinds": {
                    "type": "array",
                    "items": {"type": "string", "enum": SEARCH_KINDS},
                },
                "role": {"type": "string", "enum": ORG_ROLES},
                "region": {"type": "string", "enum": ORG_REGIONS},
                "status": {"type": "string", "enum": ORG_STATUSES},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            "required": ["q"],
        },
        search,
    )

    tool(
        "library.standard_part",
        "Build Standard Part",
        (
            "Build a standard mechanical part from its standard's dimension table, without "
            "storing it: family iso4762 (socket head cap screw; give size like M4 and "
            "length_mm), iso4032 (hex nut), iso7089 (plain washer), iso2338 (parallel pin, "
            "a hinge or dowel pin; size is the diameter, with length_mm) or "
            "deep_groove_bearing (size is the designation, e.g. 608). Or give only a "
            "designation as people write it: 'ISO 4762 M4x25', 'M2.5x6' (a screw), "
            "'ISO 7089 M4', 'ISO 4032 M4', 'ISO 2338 4x30'. Every dimension cites its "
            "source. A size or length the standard does not have is refused. Pass the "
            "result to library.register_component to add it; twin.build_assembly takes "
            "the same designations as fasteners."
        ),
        {
            "type": "object",
            "properties": {
                "family": {
                    "type": "string",
                    "enum": ["iso4762", "iso4032", "iso7089", "iso2338", "deep_groove_bearing"],
                },
                "size": {"type": "string"},
                "length_mm": {"type": "number"},
                "designation": {
                    "type": "string",
                    "description": "The part as written, e.g. 'ISO 4762 M4x25' or 'M2.5x6'.",
                },
            },
        },
        standard,
    )

    tool(
        "library.process_limits",
        "Process Limits",
        (
            "A process's rules as check_manufacturability limits and a "
            "rank_manufacturing_processes candidate, each citing its source. With material "
            "(id or name), only the rules for that material's family apply, and a process "
            "not recorded as making that family is refused. needs_review names rules that "
            "are assumptions. A limit the process has no rule for is absent: DFM reads it as "
            "unknown."
        ),
        {
            "type": "object",
            "properties": {"ref": {"type": "string"}, "material": {"type": "string"}},
            "required": ["ref"],
        },
        limits,
    )

    async def derived(args: dict[str, Any]) -> dict[str, Any]:
        from twin_core.library.derived import derived_properties

        result = await service.get_entry("component", str(args["ref"]))
        return derived_properties(result.get("entry") or result)

    tool(
        "library.derived_properties",
        "Derived Properties",
        (
            "Values worked out from a component's printed specs and performance tables, "
            "recomputed on every read and never stored: a motor's torque constant from its "
            "KV, and from each bench table with rpm its thrust coefficient kf (thrust = kf w^2), "
            "maximum rotor speed and, where torque is printed, moment coefficient km; a "
            "propeller's static Ct and Cp. Each gives its formula, inputs (the table's "
            "conditions and source) and, for a fit, points and R2. A fit holds only for the "
            "prop, voltage and conditions of its table. Any analysis may use them: sizing, "
            "power and thermal budgets, estimator tuning, a simulator's motor model."
        ),
        ref_schema,
        derived,
    )
