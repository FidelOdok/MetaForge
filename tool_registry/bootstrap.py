"""Bootstrap tool adapters at application startup.

Discovers, instantiates, and registers all available tool adapters into
a ToolRegistry. Called by the API Gateway during lifespan initialization.

Adapter registration is config-driven via environment variables:
- METAFORGE_ADAPTERS: comma-separated list of adapter IDs to enable
  (default: all known adapters)
- METAFORGE_ADAPTER_{ID}_ENABLED: per-adapter toggle
  (e.g., METAFORGE_ADAPTER_CADQUERY_ENABLED=false)
- METAFORGE_ADAPTER_{ID}_URL: when set, connects to a remote adapter
  container via HTTP instead of creating a local server
  (e.g., METAFORGE_ADAPTER_CADQUERY_URL=http://cadquery-adapter:8100)
"""

from __future__ import annotations

import os
from typing import Any

import structlog

from mcp_core.client import McpClient
from mcp_core.transports import HttpTransport
from observability.tracing import get_tracer
from tool_registry.registry import ToolRegistry

logger = structlog.get_logger(__name__)
tracer = get_tracer("tool_registry.bootstrap")

# Known adapters and their factory functions (import path, class, config class)
_ADAPTER_REGISTRY: dict[str, dict[str, str]] = {
    "cadquery": {
        "module": "tool_registry.tools.cadquery.adapter",
        "class": "CadqueryServer",
        "config_module": "tool_registry.tools.cadquery.config",
        "config_class": "CadqueryConfig",
    },
    "freecad": {
        "module": "tool_registry.tools.freecad.adapter",
        "class": "FreecadServer",
        "config_module": "tool_registry.tools.freecad.config",
        "config_class": "FreecadConfig",
    },
    "calculix": {
        "module": "tool_registry.tools.calculix.adapter",
        "class": "CalculixServer",
        "config_module": "tool_registry.tools.calculix.config",
        "config_class": "CalculixConfig",
    },
    # MET-478 / MET-477 EE-vertical blocker: KiCad has lived under
    # tool_registry/tools/kicad/ since MET-336 but shipped as a
    # separate stdio entrypoint (kicad/entrypoint.py). The unified
    # MCP bootstrap never registered it, so kicad.* tools were absent
    # from tools/list and the EE vertical scenario in
    # tests/integration/test_mcp_e2e/test_vertical_electronics.py
    # was forced to skip steps 3-6 (run_erc / run_drc / export_bom /
    # export_gerber). Wiring KiCad here surfaces all 6 kicad.* tools
    # in the unified server as an in-process fallback for local/dev use
    # (no kicad-cli needed there).
    #
    # MET-478 follow-up: this in-process path has no kicad-cli binary in
    # PATH, so every real deployment that relied on it alone had kicad.*
    # register successfully (tools/list looked healthy) but fail every
    # actual call with -32001. Production/dev-compose deployments should
    # set METAFORGE_ADAPTER_KICAD_URL to the kicad-adapter container
    # (which bundles kicad-cli and serves HTTP like cadquery/freecad,
    # MET-532) so _create_remote_adapter is used instead of this
    # in-process entry; the in-process path remains the fallback when
    # that URL is unset or unreachable (see
    # test_remote_url_unreachable_falls_back_to_in_process).
    "kicad": {
        "module": "tool_registry.tools.kicad.adapter",
        "class": "KicadServer",
        "config_module": "tool_registry.tools.kicad.config",
        "config_class": "KicadConfig",
    },
    # FORGE-542: ngspice. Registers so tools/list is stable; a call needs the
    # spice-adapter container (METAFORGE_ADAPTER_SPICE_URL), since the
    # gateway and sidecar images have no ngspice and raise
    # SpiceNotAvailableError in-process.
    "spice": {
        "module": "tool_registry.tools.spice.adapter",
        "class": "SpiceServer",
        "config_module": "tool_registry.tools.spice.config",
        "config_class": "SpiceConfig",
    },
    # FORGE-557: OpenFOAM 11 flow solver. Registers so tools/list is stable; a
    # call needs the openfoam-adapter container
    # (METAFORGE_ADAPTER_OPENFOAM_URL), since the gateway and sidecar images
    # have no OpenFOAM and raise OpenFoamNotAvailableError in-process.
    "openfoam": {
        "module": "tool_registry.tools.openfoam.adapter",
        "class": "OpenFoamServer",
        "config_module": "tool_registry.tools.openfoam.config",
        "config_class": "OpenFoamConfig",
    },
    # FORGE-674/677: PlatformIO builds and Renode / Espressif QEMU emulation.
    # Registers so tools/list is stable; a call needs the firmware-adapter
    # container (METAFORGE_ADAPTER_FIRMWARE_URL, `firmware` compose profile),
    # since the gateway and sidecar images have no toolchain and raise
    # FirmwareToolNotAvailableError in-process.
    "firmware": {
        "module": "tool_registry.tools.firmware.adapter",
        "class": "FirmwareServer",
        "config_module": "tool_registry.tools.firmware.config",
        "config_class": "FirmwareConfig",
    },
    # PrusaSlicer G-code and print estimates. Registers so tools/list is
    # stable; a call needs the slicer-adapter container
    # (METAFORGE_ADAPTER_SLICER_URL), since the gateway and sidecar images
    # have no PrusaSlicer and raise SlicerNotAvailableError in-process.
    "slicer": {
        "module": "tool_registry.tools.slicer.adapter",
        "class": "SlicerServer",
        "config_module": "tool_registry.tools.slicer.config",
        "config_class": "SlicerConfig",
    },
    # Model views of a GLB in headless Chromium (three.js), for the CAD design
    # loop's critic. Registers so tools/list is stable; a call needs the
    # render-adapter container (METAFORGE_ADAPTER_RENDER_URL), since the
    # gateway and sidecar images have no browser and raise
    # BrowserNotAvailableError in-process.
    "render": {
        "module": "tool_registry.tools.render.adapter",
        "class": "RenderServer",
        "config_module": "tool_registry.tools.render.config",
        "config_class": "RenderConfig",
    },
    # MET-633: opt-in like freecad/kicad above -- needs a real `gz` binary
    # (Gazebo Sim) in the container/host PATH to execute; the adapter
    # registers regardless so tools/list is stable, but handlers raise
    # SolverError if `gz` isn't found. Not in the documented default
    # METAFORGE_ADAPTERS list.
    "gazebo": {
        "module": "tool_registry.tools.gazebo.adapter",
        "class": "GazeboServer",
        "config_module": "tool_registry.tools.gazebo.config",
        "config_class": "GazeboConfig",
    },
    # FORGE-628: Blender 5.2 LTS renders. Registers regardless so tools/list
    # is stable; without METAFORGE_ADAPTER_BLENDER_URL (the blender-adapter
    # container) the handlers say Blender is not installed here. Blender is
    # GPL: this process never imports bpy (see tools/blender/BLENDER_NOTICE.md).
    "blender": {
        "module": "tool_registry.tools.blender.adapter",
        "class": "BlenderServer",
        "config_module": "tool_registry.tools.blender.config",
        "config_class": "BlenderConfig",
    },
    # MET-634: opt-in like freecad/kicad above -- needs the 'omniverse-usd'
    # extra (usd-core, trimesh, scipy; plain PyPI wheels, no GPU/conda).
    # Adapter registers regardless so tools/list is stable; handlers raise
    # UsdConversionError with a clear install hint if the extra is missing.
    "omniverse_usd": {
        "module": "tool_registry.tools.omniverse_usd.adapter",
        "class": "OmniverseUsdServer",
        "config_module": "tool_registry.tools.omniverse_usd.config",
        "config_class": "OmniverseUsdConfig",
    },
    # FORGE-711: NVIDIA SimReady packages. Search and attribution need only
    # the network; inspect and import also need the 'omniverse-usd' extra and
    # raise UsdConversionError with the install hint without it.
    "simready": {
        "module": "tool_registry.tools.simready.adapter",
        "class": "SimReadyServer",
        "config_module": "tool_registry.tools.simready.config",
        "config_class": "SimReadyConfig",
    },
    # MET-635/636: opt-in like freecad/kicad above -- this adapter is a
    # thin coordinator (no GPU needed itself); it dispatches to a separate
    # nvcr.io/nvidia/isaac-sim container via compute_providers.resolve_runtime().
    # Handlers raise IsaacSimDispatchError if accept_eula isn't explicitly
    # set true, and RemoteVolumesUnsupportedError if a usd_path is given
    # while dispatching to a remote GPU provider (pending MET-489).
    "isaac_sim": {
        "module": "tool_registry.tools.isaac_sim.adapter",
        "class": "IsaacSimServer",
        "config_module": "tool_registry.tools.isaac_sim.config",
        "config_class": "IsaacSimConfig",
    },
}

# Adapters with no static factory above -- each is registered by its own
# dedicated, self-contained block further down in bootstrap_tool_registry()
# (depends on a runtime-injected object like a KnowledgeService, or on
# distributor API credentials read from the environment). Every one of
# these blocks already appends to exactly one of registered/skipped/failed
# on its own. When one of these ids is *also* explicitly passed in
# ``adapter_ids`` (the common case -- e.g. ``--adapters knowledge,twin,...``),
# the generic loop below must not treat it as unknown: doing so logged a
# false "Unknown adapter ID" warning and appended it to ``failed``, so the
# final summary showed the adapter in both ``failed`` and ``registered``/
# ``skipped`` simultaneously, even though it registered successfully.
_RUNTIME_INJECTED_ADAPTER_IDS = frozenset(
    {"knowledge", "constraint", "twin", "project", "run", "session", "memory"}
    # FORGE-462: named in the sidecar's --adapters list now, so it must not
    # read as unknown there.
    | {"design_flow"}
    | {"digikey", "mouser", "nexar"}
    # FORGE-613: two more distributors, same skip-when-unset contract.
    | {"farnell", "arrow"}
    | {"component", "offer_resolver"}
    | {"web"}
    # Cloud adapters: an API key in place of a local tool container.
    | {"meshy", "zoo", "tripo", "slant3d"}
    # FORGE-544: in-process, no container, no credentials.
    | {"photo", "power"}
    # FORGE-451: the machine library, injected by the gateway or the sidecar.
    | {"library"}
    # FORGE-427: vendor connectors, injected by the gateway or the sidecar.
    | {"vendor"}
    # Files in and out, injected by the gateway, the sidecar or the local plugin.
    | {"files"}
    # FORGE-615: in-process arithmetic, no container, no credentials.
    | {"cost"}
    # Composable flows: in-process search arithmetic, like power and cost.
    | {"optimize"}
    # FORGE-671: mobile-robot drive arithmetic, in-process.
    | {"robot"}
    # FORGE-672: corrugated carton arithmetic, in-process.
    | {"packaging"}
    # FORGE-670: fixed-wing aircraft arithmetic, in-process.
    | {"aircraft"}
    # FORGE-963: multirotor sizing arithmetic, in-process.
    | {"multirotor"}
    # FORGE-899: component.find / component.adopt, borrowing the library and distributors.
    | {"component_finder"}
)


def _is_adapter_enabled(adapter_id: str) -> bool:
    """Check if an adapter is enabled via environment variables."""
    # Per-adapter toggle: METAFORGE_ADAPTER_CADQUERY_ENABLED=false
    env_key = f"METAFORGE_ADAPTER_{adapter_id.upper()}_ENABLED"
    env_val = os.environ.get(env_key, "").lower()
    if env_val == "false":
        return False
    if env_val == "true":
        return True

    # Global allowlist: METAFORGE_ADAPTERS=cadquery,calculix
    adapters_env = os.environ.get("METAFORGE_ADAPTERS", "")
    if adapters_env:
        allowed = {a.strip().lower() for a in adapters_env.split(",")}
        return adapter_id.lower() in allowed

    # Default: enabled
    return True


def _import_class(module_path: str, class_name: str) -> type | None:
    """Dynamically import a class from a module path."""
    try:
        import importlib

        module = importlib.import_module(module_path)
        return getattr(module, class_name)
    except (ImportError, AttributeError) as exc:
        logger.debug(
            "Could not import adapter class",
            module=module_path,
            class_name=class_name,
            error=str(exc),
        )
        return None


def _get_remote_url(adapter_id: str) -> str | None:
    """Return the remote adapter URL from env, or None if not set."""
    env_key = f"METAFORGE_ADAPTER_{adapter_id.upper()}_URL"
    return os.environ.get(env_key) or None


async def _create_remote_adapter(adapter_id: str, url: str) -> McpClient:
    """Connect to a remote adapter container via HttpTransport.

    Returns a connected McpClient whose manifests have been populated by a
    ``tool/list`` JSON-RPC call through the transport.
    """
    transport = HttpTransport(url)
    client = McpClient()
    await client.connect(adapter_id, transport)

    # Issue a tool/list call so the client discovers available tools.
    # The McpClient.list_tools() method returns manifests that were
    # registered via the server's response; we trigger the RPC here.
    import json

    request = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tool/list",
            "params": {},
        }
    )
    response_text = await transport.send(request)
    response = json.loads(response_text)

    # Register each manifest on the client so call routing works
    from mcp_core.schemas import ToolManifest as ClientToolManifest

    for tool_data in response.get("result", {}).get("tools", []):
        manifest = ClientToolManifest(
            tool_id=tool_data["tool_id"],
            adapter_id=tool_data.get("adapter_id", adapter_id),
            name=tool_data["name"],
            description=tool_data.get("description", ""),
            capability=tool_data.get("capability", ""),
            input_schema=tool_data.get("input_schema", {}),
            output_schema=tool_data.get("output_schema", {}),
            phase=tool_data.get("phase", 1),
        )
        client.register_manifest(manifest)

    # The slowest tool the adapter declares sets how long a call may take, with a
    # minute's margin for the adapter's own start-up and result writing.
    longest = max(
        (
            float((t.get("resource_limits") or {}).get("max_cpu_seconds") or 0)
            for t in response.get("result", {}).get("tools", [])
        ),
        default=0.0,
    )
    if longest:
        transport.extend_timeout(longest + REMOTE_TIMEOUT_MARGIN_S)
        logger.info(
            "remote_adapter_timeout",
            adapter_id=adapter_id,
            timeout_s=transport.timeout,
        )
    return client


#: Added to an adapter's slowest declared tool time for its HTTP call timeout.
REMOTE_TIMEOUT_MARGIN_S = 60.0


def _create_adapter(adapter_id: str, spec: dict[str, str]) -> Any | None:
    """Instantiate an adapter server with its default config.

    Returns the McpToolServer instance, or None if import fails.
    """
    server_cls = _import_class(spec["module"], spec["class"])
    if server_cls is None:
        return None

    config_cls = _import_class(spec["config_module"], spec["config_class"])
    if config_cls is not None:
        config = config_cls()
        return server_cls(config=config)

    return server_cls()


async def bootstrap_tool_registry(
    registry: ToolRegistry | None = None,
    adapter_ids: list[str] | None = None,
    knowledge_service: Any = None,
    constraint_engine: Any = None,
    twin: Any = None,
    twin_allow_mutations: bool = False,
    project_backend: Any = None,
    memory_client: Any = None,
    memory_insight_store: Any = None,
    agent_session_store: Any = None,
    decision_recorder: Any = None,
    geometry_recorder: Any = None,
    measure_tool: Any = None,
    assembly_info_tool: Any = None,
    proposal_recorder: Any = None,
    constraint_recorder: Any = None,
    engineering_entity_recorder: Any = None,
    engineering_entity_approver: Any = None,
    run_launcher: Any = None,
    document_recorder: Any = None,
    blob_stager: Any = None,
    component_catalog_store: Any = None,
    component_intent_llm: Any = None,
    design_sketch_recorder: Any = None,
    sketch_interpreter: Any = None,
    sketch_reading_decider: Any = None,
    hazard_analysis_recorder: Any = None,
    system_architecture_recorder: Any = None,
    technical_drawing_recorder: Any = None,
    compliance_checklist_recorder: Any = None,
    procurement_record_recorder: Any = None,
    component_recorder: Any = None,
    evidence_recorder: Any = None,
    claim_recorder: Any = None,
    ect_bridge: Any = None,
    hierarchy_node_recorder: Any = None,
    hierarchy_rollup_fn: Any = None,
    hierarchy_geometry_linker: Any = None,
    metric_evaluator: Any = None,
    thermal_evaluator: Any = None,
    overhang_evaluator: Any = None,
    work_product_renderer: Any = None,
    work_product_deleter: Any = None,
    design_files_recorder: Any = None,
    imagine_studio: Any = None,
    release_path_service: Any = None,
    revalidation_executor: Any = None,
    sensitivity_ranker: Any = None,
    promotion_attempter: Any = None,
    design_flow_catalogue_reader: Any = None,
    design_flow_proposer: Any = None,
    design_flow_status_reader: Any = None,
    design_flow_run_starter: Any = None,
    # FORGE-539: the lifecycle readers (intent, capabilities, run lifecycle).
    design_flow_intent_compiler: Any = None,
    design_flow_capability_reader: Any = None,
    design_flow_lifecycle_reader: Any = None,
    design_flow_patcher: Any = None,
    # FORGE-582: a gate put to the person in the client's chat.
    design_flow_gate_reader: Any = None,
    design_flow_gate_decider: Any = None,
    # FORGE-581: phase tasks for client-mode runs.
    design_flow_client_tasks: Any = None,
    # FORGE-722: pending approvals for approvals.list / approvals.decide.
    design_flow_approvals_lister: Any = None,
    # FORGE-730: gate reviews for a client reviewer subagent.
    design_flow_review_tasks: Any = None,
    # FORGE-739: the run supervisor.
    design_flow_supervisor: Any = None,
    brief_provider: Any = None,
    parameter_optimizer: Any = None,
    device_instance_registrar: Any = None,
    measurement_recorder: Any = None,
    design_loop_starter: Any = None,
    design_loop_reader: Any = None,
    design_loop_approver: Any = None,
    tube_height_design_loop_starter: Any = None,
    concept_selector: Any = None,
    component_selector: Any = None,
    release_package_creator: Any = None,
    baseline_creator: Any = None,
    test_plan_generator: Any = None,
    bringup_checklist_creator: Any = None,
    firmware_scaffold_creator: Any = None,
    harness_estimate_getter: Any = None,
    item_history_reader: Any = None,
    concept_image_renderer: Any = None,
    component_photo_recorder: Any = None,
    concept_image_critic: Any = None,
    concept_mesh_generator: Any = None,
    concept_parts_service: Any = None,
    # The CAD design loop (twin.design_cad_loop).
    cad_design_loop_service: Any = None,
    structured_mesh_renderer: Any = None,
    # C3D slice 4: heuristic DFM findings (twin.evaluate_dfm, twin.get_dfm_findings).
    dfm_service: Any = None,
    sketch_generator: Any = None,
    # CDE slice 6: exact CAD builds, validity and revision-linked STEP.
    exact_cad_service: Any = None,
    # FORGE-451: the machine library (models, instances, limits).
    machine_library: Any = None,
    # FORGE-427: vendor connectors (quotes, held orders, order status).
    vendor_service: Any = None,
    # Files in and out: staged uploads, inline reads, signed links.
    files_service: Any = None,
) -> ToolRegistry:
    """Bootstrap all enabled tool adapters into a ToolRegistry.

    Args:
        registry: Existing registry to populate. Creates a new one if None.
        adapter_ids: Explicit list of adapter IDs to register. If None,
            registers all known adapters that are enabled.
        knowledge_service: Optional ``KnowledgeService`` instance. When
            supplied, the ``knowledge`` MCP adapter (knowledge.search +
            knowledge.ingest) is registered. When ``None``, the adapter
            is skipped — it has no useful default backend (MET-335).
        constraint_engine: Optional ``ConstraintEngine`` instance.
            When supplied, the ``constraint`` MCP adapter (MET-383) is
            registered. When ``None``, skipped — same pattern as
            knowledge_service since both are runtime-injected.
        twin: Optional ``TwinAPI`` instance. When supplied, the ``twin``
            MCP adapter (MET-382) registers five tools (get_node /
            thread_for / find_by_property / constraint_violations /
            query_cypher). When ``None``, skipped.
        twin_allow_mutations: When True, ``twin.query_cypher`` accepts
            mutating Cypher (CREATE / DELETE / SET / MERGE / ...). Off
            by default; every call is audit-logged regardless.
        blob_stager: Optional async ``stage(node_id) -> dict`` (MET-618).
            When supplied, registers ``twin.stage_work_product_file``,
            which resolves a committed work product's blob onto the
            shared adapter workspace so any CAD/FEA tool can load it by
            path even after its authoring session is gone. ``None``
            skips registration (same pattern as ``document_recorder``).
        measure_tool: Optional async ``measure(session_id, obj_id) -> dict``
            (FORGE-233). When supplied, ``twin.commit_geometry`` calls it to
            derive volume_mm3/surface_area_mm2/bbox_mm server-side (via
            freecad.measure on the still-live session object) whenever a
            commit-by-reference call doesn't include ``properties`` --
            instead of trusting the calling model to forward a prior
            measurement (FORGE-100). ``None`` falls back to flagging the gap
            (``measured_properties_missing``) instead of deriving it.
        assembly_info_tool: Optional async ``assembly_info(session_id) -> dict``
            (FORGE-245). Same lazy-bridge pattern as ``measure_tool``: when
            supplied, ``twin.commit_geometry`` calls it (via
            freecad.describe_session + freecad.list_joints on the still-live
            session) to attach ``metadata.assembly = {parts, joints}`` to a
            commit-by-reference call, so the parts/joints defined in the
            FreeCAD session aren't lost once it expires. ``None`` skips the
            derivation (an explicit ``assembly`` in ``extra_metadata`` still
            wins either way).
        component_catalog_store: Optional ``ComponentCatalogStore`` instance
            (MET-436). When supplied together with ``knowledge_service``
            and ``component_intent_llm``, the ``component`` MCP adapter
            (component.search_parametric + component.search_intent) is
            registered. When any of the three is ``None``, skipped — same
            runtime-injected pattern as ``knowledge``/``constraint``.
        component_intent_llm: Optional ``IntentLLM`` instance (MET-436),
            used only by ``component.search_intent`` to translate a
            free-text goal into structured category/spec candidates.
        design_sketch_recorder: Optional async ``commit(...)`` (follow-up to
            MET-740/747). When supplied, registers
            ``twin.commit_design_sketch``, which persists a self-contained
            HTML reference sketch as a DESIGN_SKETCH work product -- the
            human-approval gate before committing to real CAD/build work.
            ``None`` skips registration (same pattern as ``document_recorder``).
        sketch_interpreter, sketch_reading_decider: Optional async callables
            (FORGE-762, ``api_gateway.twin.sketch_reading``). When supplied,
            register ``twin.interpret_sketch`` (a vision model's proposed
            reading of an uploaded sketch) and ``twin.confirm_sketch_reading``
            (a person's confirm or reject, a human-authority tool).
        hazard_analysis_recorder, system_architecture_recorder,
            technical_drawing_recorder, compliance_checklist_recorder,
            procurement_record_recorder: Optional async ``commit(...)``
            callables (MET-747 lifecycle-mapping follow-up), each built over
            ``api_gateway.twin.structured_document_recorder``'s shared
            persistence helper. When supplied, registers the matching
            ``twin.commit_<type>`` tool. ``None`` skips registration (same
            pattern as ``document_recorder``).
        component_recorder: Optional async ``record(...)`` (make_component_
            recorder, MET-436 follow-up). When supplied, registers
            ``twin.record_component_selection``, which persists one chosen
            ``component.search_*`` result as a BOMItem work product + project
            link. ``None`` skips registration (same pattern as
            ``document_recorder``).
        evidence_recorder: Optional async ``record(...)`` (make_evidence_
            recorder, FORGE-64, epic FORGE-35). When supplied, registers
            ``twin.record_evidence``, which persists a tool-generated
            Evidence EngineeringEntity -- real producer/inputs/result
            (hashed), supports/contradicts edges, and revision-pinned
            valid_against dependencies via FORGE-59's StalenessEngine.
            ``None`` skips registration (same pattern as ``document_recorder``).
        claim_recorder: Optional async ``record(...)`` (make_claim_recorder,
            FORGE-65, epic FORGE-35). When supplied, registers
            ``twin.record_claim``, which persists a real graph edge asserting
            an artefact satisfies a requirement, citing evidence ids; its
            supported/unsupported status is always computed live, never
            stored. ``None`` skips registration (same pattern as
            ``document_recorder``).
        ect_bridge: Optional ``ECTBridge`` (make_ect_bridge, FORGE-70, epic
            FORGE-35). When supplied, registers all six
            ``twin.{propose,analyze,approve,reject,commit,
            mark_rolled_back}_engineering_change`` tools together -- one
            inseparable state machine, so it's all-or-none, unlike the
            independent single-tool recorders above. ``None`` skips
            registration (same pattern as ``document_recorder``).
        metric_evaluator: Optional async ``evaluate_tip_deflection(...)``
            (make_metric_evaluator, FORGE-315). When supplied, registers
            ``twin.evaluate_metric`` -- a tier-0 closed-form hand-calc
            against a CAD work product's recorded geometry, escalating to
            a real ``calculix.run_fea`` call when the estimate falls
            within its error band of a supplied limit. ``None`` skips
            registration (same pattern as ``document_recorder``).
        thermal_evaluator: Optional async ``evaluate_thermal(...)``
            (make_thermal_evidence_recorder, FORGE-297). When supplied,
            registers ``twin.evaluate_thermal_metric`` -- runs a real
            ``calculix.run_thermal`` call and records its output as
            Evidence, single-tier (no hand-calc-gated escalation like
            metric_evaluator). ``None`` skips registration (same pattern
            as ``document_recorder``).
        work_product_renderer: Optional async ``render(...)``
            (make_work_product_renderer, FORGE-630). When supplied,
            registers ``twin.render_work_product``: a STEP or mesh work
            product rendered by ``blender.render`` and stored as a
            ``render`` work product. ``None`` skips registration.
        work_product_deleter: Optional async ``delete(*, work_product_id,
            cascade)`` (make_work_product_deleter). When supplied, registers
            ``twin.delete_work_product``, always held for a person.
        design_files_recorder: Optional async ``record(...)``
            (make_design_files_recorder, FORGE-687). When supplied,
            registers ``twin.record_design_files``: KiCad and firmware
            files kept as schematic / pcb_layout / gerber /
            pick_and_place / pinmap / firmware_source work products.
            ``None`` skips registration.
        imagine_studio: Optional Imagine service (api_gateway.imagine,
            FORGE-821). When supplied, registers ``twin.imagine_get_studio``,
            ``twin.imagine_put_studio`` and ``twin.imagine_handover_status``.
            ``None`` skips registration.
        release_path_service: Optional release path service
            (api_gateway.twin.release_path). When supplied, registers
            ``twin.resolve_concept_component`` and ``twin.run_item_fea``.
            ``None`` skips registration.
        overhang_evaluator: Optional async ``evaluate_overhang(...)``
            (make_overhang_evidence_recorder, FORGE-273). When supplied,
            registers ``twin.evaluate_overhang_metric`` -- runs a real
            ``freecad.list_named_faces`` mesh lookup, flags faces tilted
            past a threshold from vertical as 3D-print overhang risks, and
            records the result as Evidence. Advisory only (not wired into
            ``twin.attempt_promotion``). ``None`` skips registration (same
            pattern as ``document_recorder``).
        revalidation_executor: Optional async ``execute(ect_id) -> dict``
            (make_revalidation_executor, FORGE-316). When supplied,
            registers ``twin.execute_revalidation_plan`` -- re-runs
            exactly the Evidence a committed ECT's real revalidation_plan
            marked stale, for entities carrying a replayable provenance
            recipe. ``None`` skips registration (same pattern as
            ``document_recorder``).
        sensitivity_ranker: Optional async ``rank(...)``
            (make_sensitivity_ranker, FORGE-317). When supplied, registers
            ``twin.rank_sensitivity`` -- one-at-a-time finite-difference
            sensitivity of a metric's margin against named parameters,
            against a CAD work product's real geometry. ``None`` skips
            registration (same pattern as ``document_recorder``).
        promotion_attempter: Optional async ``attempt_promotion(...)``
            (api_gateway.requirement_intelligence.promotion, FORGE-319).
            When supplied, registers ``twin.attempt_promotion`` -- the
            first gate in this codebase that actually refuses when its
            required claims aren't satisfied (or approved-waived), rather
            than only reporting. ``None`` skips registration (same
            pattern as ``document_recorder``).
        parameter_optimizer: Optional async ``optimize(...)``
            (make_wall_thickness_optimizer, FORGE-320). When supplied,
            registers ``twin.optimize_parameter`` -- bisection search for
            the minimum-mass wall_thickness_mm meeting deflection/safety-
            factor constraints, against a CAD work product's real geometry.
            ``None`` skips registration (same pattern as
            ``document_recorder``).
        device_instance_registrar: Optional async ``register(...)``
            (make_device_instance_registrar, FORGE-321). When supplied,
            registers ``twin.register_device_instance``. ``None`` skips
            registration (same pattern as ``document_recorder``).
        measurement_recorder: Optional async ``record(...)``
            (make_measurement_recorder, FORGE-321). When supplied,
            registers ``twin.record_measurement``. ``None`` skips
            registration (same pattern as ``document_recorder``).
        design_loop_starter: Optional async ``start(...)``
            (make_design_loop_starter, FORGE-287). When supplied, registers
            ``twin.start_design_loop`` -- closed loop: propose -> build ->
            simulate -> evaluate -> revise -> repeat, persisting every
            candidate as a real DesignLoopIteration. ``None`` skips
            registration (same pattern as ``document_recorder``).
        design_loop_reader: Optional async ``get(...)``
            (make_design_loop_reader, FORGE-287). When supplied, registers
            ``twin.get_design_loop``. ``None`` skips registration.
        design_loop_approver: Optional async ``approve(...)``
            (make_design_loop_approver, FORGE-287). When supplied, registers
            ``twin.approve_design_loop``. ``None`` skips registration.
        tube_height_design_loop_starter: Optional async ``start(...)``
            (make_design_loop_starter wired with make_tube_height_optimizer,
            FORGE-288). When supplied, registers
            ``twin.start_tube_height_design_loop`` -- a second real
            parameter (height_mm) plugged into the SAME design-loop
            machinery ``design_loop_starter`` uses. ``None`` skips
            registration.
        concept_selector: Optional async ``select(...)``
            (make_trade_study_selector, FORGE-262). When supplied, registers
            ``twin.select_concept``. ``None`` skips registration.
        component_selector: Optional async ``select(...)``
            (make_component_selector, FORGE-265). When supplied, registers
            ``twin.select_component``. ``None`` skips registration.
        release_package_creator: Optional async ``create(*, project_id, notes=None)``
            (make_release_package_creator, FORGE-299). When supplied, registers
            ``twin.create_release_package``. ``None`` skips registration.
        baseline_creator: Optional async ``create(*, project_id, approved_by,
            reason, name=None)`` (make_baseline_creator, FORGE-405). When
            supplied, registers ``twin.create_baseline``. ``None`` skips
            registration.
        hierarchy_geometry_linker: Optional async ``realize(...)``
            (make_hierarchy_geometry_linker, FORGE-266). When supplied,
            registers ``twin.realize_hierarchy_node``. ``None`` skips
            registration.
        item_history_reader: Optional async ``read(*, item_key=None,
            node_id=None, project_id=None)`` (make_item_history_reader,
            FORGE-523). When supplied, registers ``twin.item_history``.
            ``None`` skips registration.
        concept_image_renderer: Optional async ``render(...)``
            (make_concept_image_recorder, FORGE-761). When supplied, registers
            ``twin.render_concept_image``: an image model draws a concept from
            its block layout and a visual brief, committed as an illustrative
            render. ``None`` skips registration.
        concept_image_critic: Optional async ``critique(node_id, ...)``
            (make_concept_image_critic, FORGE-772). When supplied, registers
            ``twin.critique_concept_image``: a vision model checks a stored
            concept image against the selected assembly, advisory only.
            ``None`` skips registration.
        concept_mesh_generator: Optional async ``generate(...)``
            (make_concept_mesh_recorder, FORGE-778). When supplied, registers
            ``twin.generate_concept_mesh``: an image-to-3D model turns a
            concept image into an illustrative GLB render. ``None`` skips
            registration.
        concept_parts_service: Optional concept parts service
            (make_concept_parts_service). When supplied, registers
            ``twin.segment_concept_mesh``, ``twin.regenerate_concept_part`` and
            ``twin.complete_concept_part``: split the 3D concept into parts and
            redo or seal one part. ``None`` skips registration.
        cad_design_loop_service: Optional CAD design loop service
            (make_cad_design_loop_service). When supplied, registers
            ``twin.design_cad_loop``: write CadQuery, build, render, critique
            and revise into a proposed revision. ``None`` skips registration.
        structured_mesh_renderer: Optional async ``render(...)``
            (make_structured_mesh_recorder, C3D slice 2). When supplied,
            registers ``twin.render_structured_mesh``: the concept's block
            layout as simple 3D parts (L1), one node per component.
            ``None`` skips registration.
        dfm_service: Optional DFM service (make_dfm_service, C3D slice 4).
            When supplied, registers ``twin.evaluate_dfm`` and
            ``twin.get_dfm_findings``: heuristic DFM findings per component.
            ``None`` skips registration.
        sketch_generator: Optional async ``generate(...)``
            (make_sketch_generator, FORGE-794). When supplied, registers
            ``twin.generate_sketch``: an illustrative concept sketch proposal
            from text, references or a saved sketch. ``None`` skips
            registration.
        exact_cad_service: Optional ``ExactCadService`` (CDE slice 6). When
            supplied, registers ``twin.build_exact_cad`` and
            ``twin.export_cad_step``. ``None`` skips registration.

    Returns:
        The populated ToolRegistry.
    """
    with tracer.start_as_current_span("bootstrap_tool_registry") as span:
        if registry is None:
            registry = ToolRegistry()

        ids_to_register = adapter_ids or list(_ADAPTER_REGISTRY.keys())
        registered: list[str] = []
        skipped: list[str] = []
        failed: list[str] = []

        for adapter_id in ids_to_register:
            spec = _ADAPTER_REGISTRY.get(adapter_id)
            if spec is None:
                if adapter_id in _RUNTIME_INJECTED_ADAPTER_IDS:
                    # Handled by its own dedicated block below, which owns
                    # this id's registered/skipped/failed outcome.
                    continue
                logger.warning("Unknown adapter ID", adapter_id=adapter_id)
                failed.append(adapter_id)
                continue

            if not _is_adapter_enabled(adapter_id):
                logger.info("Adapter disabled via config", adapter_id=adapter_id)
                skipped.append(adapter_id)
                continue

            # Check for remote adapter URL first (Docker / container mode).
            # MET-477 G2: when the remote fetch fails (typical when the
            # containerized adapter isn't deployed yet but the URL env
            # var is set as forward-compatible config), fall through to
            # the in-process adapter rather than marking the whole
            # adapter as ``failed``. Production deployments that DO
            # have the remote container still get the remote path
            # first; only the dev / single-container deploys benefit
            # from the fallback.
            remote_url = _get_remote_url(adapter_id)
            if remote_url is not None:
                try:
                    client = await _create_remote_adapter(adapter_id, remote_url)
                    version = spec.get("version", "0.1.0")
                    await registry.register_remote_adapter(adapter_id, version, client)
                    registered.append(adapter_id)
                    logger.info(
                        "Registered remote adapter",
                        adapter_id=adapter_id,
                        url=remote_url,
                    )
                    continue
                except Exception as exc:
                    logger.warning(
                        "Remote adapter unreachable — falling back to in-process",
                        adapter_id=adapter_id,
                        url=remote_url,
                        error=str(exc),
                    )
                    span.record_exception(exc)
                    # Drop through to the in-process path below.

            # Fall back to local adapter creation (in-process mode)
            server = _create_adapter(adapter_id, spec)
            if server is None:
                logger.warning(
                    "Adapter import failed (module not available)",
                    adapter_id=adapter_id,
                )
                skipped.append(adapter_id)
                continue

            try:
                await registry.register_adapter(server)
                registered.append(adapter_id)
            except Exception as exc:
                logger.error(
                    "Adapter registration failed",
                    adapter_id=adapter_id,
                    error=str(exc),
                )
                span.record_exception(exc)
                failed.append(adapter_id)

        # ----- Knowledge MCP adapter (MET-335) -----
        # Registered separately because it depends on a runtime-injected
        # KnowledgeService instance (no static factory in _ADAPTER_REGISTRY).
        if knowledge_service is not None and _is_adapter_enabled("knowledge"):
            try:
                from tool_registry.tools.knowledge.adapter import KnowledgeServer

                server = KnowledgeServer(service=knowledge_service)
                await registry.register_adapter(server)
                registered.append("knowledge")
                logger.info(
                    "knowledge_mcp_adapter_registered",
                    service=type(knowledge_service).__name__,
                )
            except Exception as exc:
                logger.error("knowledge_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append("knowledge")
        else:
            skipped.append("knowledge")
            logger.info(
                "knowledge_mcp_adapter_skipped",
                reason=(
                    "no knowledge_service supplied"
                    if knowledge_service is None
                    else "disabled via config"
                ),
            )

        # ----- Constraint MCP adapter (MET-383) -----
        # Same pattern as knowledge: depends on a runtime-injected
        # ConstraintEngine instance, so registered out-of-band.
        if constraint_engine is not None and _is_adapter_enabled("constraint"):
            try:
                from tool_registry.tools.constraint.adapter import ConstraintServer

                server = ConstraintServer(engine=constraint_engine)
                await registry.register_adapter(server)
                registered.append("constraint")
                logger.info(
                    "constraint_mcp_adapter_registered",
                    engine=type(constraint_engine).__name__,
                )
            except Exception as exc:
                logger.error("constraint_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append("constraint")
        else:
            skipped.append("constraint")
            logger.info(
                "constraint_mcp_adapter_skipped",
                reason=(
                    "no constraint_engine supplied"
                    if constraint_engine is None
                    else "disabled via config"
                ),
            )

        # ----- Design-flow MCP adapter (FORGE-400) -----
        # Flows were dashboard-only: an agent in Claude Code or Codex could
        # not see that any of it existed. Registered whenever the gateway
        # supplies its bindings; each tool registers only if its own
        # callable is present, so a partial wiring exposes what works rather
        # than a surface that half-fails.
        _flow_bindings = (
            design_flow_catalogue_reader,
            design_flow_proposer,
            design_flow_status_reader,
            design_flow_run_starter,
        )
        if any(b is not None for b in _flow_bindings) and _is_adapter_enabled("design_flow"):
            try:
                from tool_registry.tools.design_flow.adapter import DesignFlowServer

                flow_server = DesignFlowServer(
                    catalogue_reader=design_flow_catalogue_reader,
                    proposer=design_flow_proposer,
                    run_status_reader=design_flow_status_reader,
                    run_starter=design_flow_run_starter,
                    intent_compiler=design_flow_intent_compiler,
                    capability_reader=design_flow_capability_reader,
                    lifecycle_reader=design_flow_lifecycle_reader,
                    patcher=design_flow_patcher,
                    gate_reader=design_flow_gate_reader,
                    gate_decider=design_flow_gate_decider,
                    client_tasks=design_flow_client_tasks,
                    approvals_lister=design_flow_approvals_lister,
                    review_tasks=design_flow_review_tasks,
                    supervisor=design_flow_supervisor,
                )
                await registry.register_adapter(flow_server)
                registered.append("design_flow")
                logger.info(
                    "design_flow_mcp_adapter_registered",
                    tools=sorted(flow_server.tool_ids),
                )
            except Exception as exc:
                logger.error("design_flow_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append("design_flow")
        else:
            skipped.append("design_flow")

        # ----- Twin MCP adapter (MET-382) -----
        # Same runtime-injection pattern as knowledge / constraint:
        # depends on a TwinAPI instance the gateway holds, not a
        # static factory.
        if twin is not None and _is_adapter_enabled("twin"):
            try:
                from tool_registry.tools.twin.adapter import TwinServer

                server = TwinServer(
                    twin=twin,
                    allow_mutations=twin_allow_mutations,
                    decision_recorder=decision_recorder,
                    geometry_recorder=geometry_recorder,
                    measure_tool=measure_tool,
                    assembly_info_tool=assembly_info_tool,
                    proposal_recorder=proposal_recorder,
                    constraint_recorder=constraint_recorder,
                    engineering_entity_recorder=engineering_entity_recorder,
                    engineering_entity_approver=engineering_entity_approver,
                    document_recorder=document_recorder,
                    blob_stager=blob_stager,
                    design_sketch_recorder=design_sketch_recorder,
                    sketch_interpreter=sketch_interpreter,
                    sketch_reading_decider=sketch_reading_decider,
                    hazard_analysis_recorder=hazard_analysis_recorder,
                    system_architecture_recorder=system_architecture_recorder,
                    technical_drawing_recorder=technical_drawing_recorder,
                    compliance_checklist_recorder=compliance_checklist_recorder,
                    procurement_record_recorder=procurement_record_recorder,
                    component_recorder=component_recorder,
                    evidence_recorder=evidence_recorder,
                    claim_recorder=claim_recorder,
                    ect_bridge=ect_bridge,
                    hierarchy_node_recorder=hierarchy_node_recorder,
                    hierarchy_rollup_fn=hierarchy_rollup_fn,
                    hierarchy_geometry_linker=hierarchy_geometry_linker,
                    metric_evaluator=metric_evaluator,
                    thermal_evaluator=thermal_evaluator,
                    overhang_evaluator=overhang_evaluator,
                    work_product_renderer=work_product_renderer,
                    work_product_deleter=work_product_deleter,
                    design_files_recorder=design_files_recorder,
                    imagine_studio=imagine_studio,
                    release_path_service=release_path_service,
                    revalidation_executor=revalidation_executor,
                    sensitivity_ranker=sensitivity_ranker,
                    promotion_attempter=promotion_attempter,
                    brief_provider=brief_provider,
                    parameter_optimizer=parameter_optimizer,
                    device_instance_registrar=device_instance_registrar,
                    measurement_recorder=measurement_recorder,
                    design_loop_starter=design_loop_starter,
                    design_loop_reader=design_loop_reader,
                    design_loop_approver=design_loop_approver,
                    tube_height_design_loop_starter=tube_height_design_loop_starter,
                    concept_selector=concept_selector,
                    component_selector=component_selector,
                    release_package_creator=release_package_creator,
                    baseline_creator=baseline_creator,
                    test_plan_generator=test_plan_generator,
                    bringup_checklist_creator=bringup_checklist_creator,
                    firmware_scaffold_creator=firmware_scaffold_creator,
                    harness_estimate_getter=harness_estimate_getter,
                    item_history_reader=item_history_reader,
                    concept_image_renderer=concept_image_renderer,
                    component_photo_recorder=component_photo_recorder,
                    concept_image_critic=concept_image_critic,
                    concept_mesh_generator=concept_mesh_generator,
                    concept_parts_service=concept_parts_service,
                    cad_design_loop_service=cad_design_loop_service,
                    structured_mesh_renderer=structured_mesh_renderer,
                    dfm_service=dfm_service,
                    sketch_generator=sketch_generator,
                    exact_cad_service=exact_cad_service,
                )
                await registry.register_adapter(server)
                registered.append("twin")
                logger.info(
                    "twin_mcp_adapter_registered",
                    twin=type(twin).__name__,
                    allow_mutations=twin_allow_mutations,
                )
            except Exception as exc:
                logger.error("twin_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append("twin")
        else:
            skipped.append("twin")
            logger.info(
                "twin_mcp_adapter_skipped",
                reason=("no twin supplied" if twin is None else "disabled via config"),
            )

        # ----- Project MCP adapter (MET-427) -----
        # Same runtime-injection pattern as knowledge / twin: depends
        # on a ProjectBackend the gateway holds, not a static factory.
        if project_backend is not None and _is_adapter_enabled("project"):
            try:
                from tool_registry.tools.project.adapter import ProjectServer

                server = ProjectServer(backend=project_backend, brief_provider=brief_provider)
                await registry.register_adapter(server)
                registered.append("project")
                logger.info(
                    "project_mcp_adapter_registered",
                    backend=type(project_backend).__name__,
                )
            except Exception as exc:
                logger.error("project_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append("project")
        else:
            skipped.append("project")
            logger.info(
                "project_mcp_adapter_skipped",
                reason=(
                    "no project_backend supplied"
                    if project_backend is None
                    else "disabled via config"
                ),
            )

        # ----- Runs MCP adapter (MET-587) -----
        # Runtime-injected launcher (built in api_gateway over the run store +
        # flow executor) so the chat agent can start gated design flows. The
        # flow's own phase gates are the HITL approval mechanism.
        if run_launcher is not None and _is_adapter_enabled("run"):
            try:
                from tool_registry.tools.runs.adapter import RunsServer

                server = RunsServer(launcher=run_launcher)
                await registry.register_adapter(server)
                registered.append("run")
                logger.info("runs_mcp_adapter_registered")
            except Exception as exc:
                logger.error("runs_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append("run")
        else:
            skipped.append("run")
            logger.info(
                "runs_mcp_adapter_skipped",
                reason=("no run_launcher supplied" if run_launcher is None else "disabled"),
            )

        # ----- Session MCP adapter (MET-494) -----
        # Runtime-injected like project: depends on the agent-session store
        # the gateway/sidecar share. Lets external agents record their own
        # narrative; pairs with the MET-496 auto-capture takeover.
        if agent_session_store is not None and _is_adapter_enabled("session"):
            try:
                from tool_registry.tools.session.adapter import SessionServer

                server = SessionServer(store=agent_session_store)
                await registry.register_adapter(server)
                registered.append("session")
                logger.info(
                    "session_mcp_adapter_registered",
                    store=type(agent_session_store).__name__,
                )
            except Exception as exc:
                logger.error("session_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append("session")
        else:
            skipped.append("session")
            logger.info(
                "session_mcp_adapter_skipped",
                reason=(
                    "no agent_session_store supplied"
                    if agent_session_store is None
                    else "disabled via config"
                ),
            )

        # NOTE: the rich FreeCAD authoring surface (PartDesign bodies, sketches,
        # pads/pockets, assemblies with joints, parametric expressions) is built
        # *into the `freecad` adapter above* — headless FreeCAD run in-process /
        # in its container, not an external server. The earlier MET-526
        # external-transport `freecad_ai` adapter was retired (MET-528). Authored
        # geometry is persisted via the twin adapter's `commit_geometry` tool
        # (injected geometry_recorder), mirroring `record_decision`.

        # ----- Memory MCP adapter (MET-453) -----
        # Runtime-injected like knowledge / twin: the gateway holds the
        # MemoryClient on app.state.memory_client.
        if memory_client is not None and _is_adapter_enabled("memory"):
            try:
                from tool_registry.tools.memory.adapter import MemoryServer

                server = MemoryServer(
                    client=memory_client,
                    insight_store=memory_insight_store,
                )
                await registry.register_adapter(server)
                registered.append("memory")
                logger.info(
                    "memory_mcp_adapter_registered",
                    client=type(memory_client).__name__,
                    insight_store=(
                        type(memory_insight_store).__name__
                        if memory_insight_store is not None
                        else None
                    ),
                )
            except Exception as exc:
                logger.error("memory_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append("memory")
        else:
            skipped.append("memory")
            logger.info(
                "memory_mcp_adapter_skipped",
                reason=(
                    "no memory_client supplied" if memory_client is None else "disabled via config"
                ),
            )

        # ----- Component MCP adapter (MET-436) -----
        # Runtime-injected, same pattern as knowledge/constraint/memory:
        # Structured search requires only the query store (Postgres or SQLite).
        # Intent translation is registered separately when knowledge and LLM
        # collaborators are available; missing an LLM must not hide the catalog.
        if (
            component_catalog_store is not None
            and _is_adapter_enabled("component")
            and (not adapter_ids or "component" in adapter_ids)
        ):
            try:
                from tool_registry.tools.components.adapter import ComponentServer

                server = ComponentServer(
                    search_store=component_catalog_store,
                    knowledge_service=knowledge_service,
                    llm=component_intent_llm,
                    # FORGE-899: intent search reads the library first.
                    library=machine_library,
                )
                await registry.register_adapter(server)
                registered.append("component")
                logger.info(
                    "component_mcp_adapter_registered",
                    store=type(component_catalog_store).__name__,
                )
            except Exception as exc:
                logger.error("component_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append("component")
        else:
            skipped.append("component")
            logger.info(
                "component_mcp_adapter_skipped",
                reason=(
                    "no component_catalog_store supplied"
                    if component_catalog_store is None
                    else "no knowledge_service supplied"
                    if knowledge_service is None
                    else "no component_intent_llm supplied"
                    if component_intent_llm is None
                    else "not in adapter_ids"
                    if adapter_ids and "component" not in adapter_ids
                    else "disabled via config"
                ),
            )

        # ----- Distributor MCP adapters (MET-434) -----
        # Self-constructing clients keyed on env vars. The HTTP code
        # lives in tool_registry/tools/{digikey,mouser,nexar}/adapter.py;
        # this block wraps each one in a DistributorMcpServer if the
        # creds are present, otherwise skips. Adding Arrow / Avnet is a
        # one-line addition to ``_DISTRIBUTOR_FACTORIES``.
        from tool_registry.tools.distributors.base import DistributorAdapter
        from tool_registry.tools.distributors.mcp_adapter import DistributorMcpServer

        def _make_digikey() -> DistributorAdapter | None:
            if not (
                os.environ.get("DIGIKEY_CLIENT_ID") and os.environ.get("DIGIKEY_CLIENT_SECRET")
            ):
                return None
            from tool_registry.tools.digikey.adapter import DigiKeyAdapter

            return DigiKeyAdapter()

        def _make_mouser() -> DistributorAdapter | None:
            if not os.environ.get("MOUSER_API_KEY"):
                return None
            from tool_registry.tools.mouser.adapter import MouserAdapter

            return MouserAdapter()

        def _make_nexar() -> DistributorAdapter | None:
            if not (os.environ.get("NEXAR_CLIENT_ID") and os.environ.get("NEXAR_CLIENT_SECRET")):
                return None
            from tool_registry.tools.nexar.adapter import NexarAdapter

            return NexarAdapter()

        def _make_farnell() -> DistributorAdapter | None:
            if not os.environ.get("FARNELL_API_KEY"):
                return None
            from tool_registry.tools.farnell.adapter import FarnellAdapter

            return FarnellAdapter()

        def _make_arrow() -> DistributorAdapter | None:
            if not (os.environ.get("ARROW_LOGIN") and os.environ.get("ARROW_API_KEY")):
                return None
            from tool_registry.tools.arrow.adapter import ArrowAdapter

            return ArrowAdapter()

        _DISTRIBUTOR_FACTORIES = (
            ("digikey", _make_digikey, "DIGIKEY_CLIENT_ID + DIGIKEY_CLIENT_SECRET"),
            ("mouser", _make_mouser, "MOUSER_API_KEY"),
            ("nexar", _make_nexar, "NEXAR_CLIENT_ID + NEXAR_CLIENT_SECRET"),
            # FORGE-613
            ("farnell", _make_farnell, "FARNELL_API_KEY"),
            ("arrow", _make_arrow, "ARROW_LOGIN + ARROW_API_KEY"),
        )

        # Populated as each distributor adapter constructs successfully,
        # so the offer-resolver block below can fan out across whichever
        # 0-3 distributors ended up available — it borrows these instances
        # (does not own their HTTP/token lifecycle; see OfferResolverServer).
        _available_distributor_adapters: list[DistributorAdapter] = []
        #: The web search provider, when a key is configured (set by the web block below).
        _web_search_provider: Any = None

        for distributor_id, factory, creds_hint in _DISTRIBUTOR_FACTORIES:
            if not _is_adapter_enabled(distributor_id):
                skipped.append(distributor_id)
                logger.info(
                    f"{distributor_id}_mcp_adapter_skipped",
                    reason="disabled via config",
                )
                continue
            try:
                adapter = factory()
            except Exception as exc:
                logger.error(f"{distributor_id}_mcp_adapter_construction_failed", error=str(exc))
                span.record_exception(exc)
                failed.append(distributor_id)
                continue
            if adapter is None:
                skipped.append(distributor_id)
                logger.info(
                    f"{distributor_id}_mcp_adapter_skipped",
                    reason=f"missing env vars: {creds_hint}",
                )
                continue
            try:
                server = DistributorMcpServer(adapter=adapter)
                await registry.register_adapter(server)
                registered.append(distributor_id)
                _available_distributor_adapters.append(adapter)
                logger.info(
                    f"{distributor_id}_mcp_adapter_registered",
                    distributor=adapter.name,
                )
            except Exception as exc:
                logger.error(f"{distributor_id}_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append(distributor_id)

        # ----- Offer Resolver MCP adapter (MET-436) -----
        # Registered whenever selected (even with zero available distributor
        # adapters) — "no offers found" is this tool's normal degraded
        # response, not a missing-tool situation, so it shouldn't disappear
        # just because no distributor credentials are configured. It has no
        # required collaborator object (unlike knowledge/component/etc), so
        # unlike those it's explicitly re-checked against ``adapter_ids``
        # here — otherwise an explicit narrow ``adapter_ids=[...]`` request
        # would always pull it in regardless of what was asked for.
        if _is_adapter_enabled("offer_resolver") and (
            not adapter_ids or "offer_resolver" in adapter_ids
        ):
            try:
                from tool_registry.tools.distributors.offer_resolver import (
                    OfferResolverServer,
                )

                server = OfferResolverServer(adapters=_available_distributor_adapters)
                await registry.register_adapter(server)
                registered.append("offer_resolver")
                logger.info(
                    "offer_resolver_mcp_adapter_registered",
                    available_distributors=len(_available_distributor_adapters),
                )
            except Exception as exc:
                logger.error("offer_resolver_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append("offer_resolver")
        else:
            skipped.append("offer_resolver")
            logger.info(
                "offer_resolver_mcp_adapter_skipped",
                reason=(
                    "not in adapter_ids"
                    if adapter_ids and "offer_resolver" not in adapter_ids
                    else "disabled via config"
                ),
            )

        # ----- Web search MCP adapter (MET-7) -----
        # Same env-keyed shape as the distributors above: registers only when
        # a search key is present, otherwise skips with a reason. Skipping is
        # the right default — an agent that sees web.search in tools/list but
        # gets an empty list from every call has no way to tell "nothing
        # matched" from "nobody configured a key" (the silent-fallback rot
        # this codebase keeps re-learning), so the tool simply isn't offered.
        if _is_adapter_enabled("web") and (not adapter_ids or "web" in adapter_ids):
            # web.fetch needs no key, so the adapter always registers; only
            # web.search waits for a search key (TAVILY_API_KEY or BRAVE_API_KEY,
            # WEB_SEARCH_PROVIDER picks between them; see WebMcpServer).
            try:
                from tool_registry.tools.web.mcp_adapter import WebMcpServer
                from tool_registry.tools.web.tavily import (
                    select_extractor,
                    select_search_provider,
                )

                provider = select_search_provider()
                # FORGE-899: component.find borrows the same provider.
                _web_search_provider = provider
                server = WebMcpServer(
                    provider=provider,
                    extractor=select_extractor(),
                    distributors=_available_distributor_adapters,
                )
                await registry.register_adapter(server)
                registered.append("web")
                logger.info(
                    "web_mcp_adapter_registered",
                    provider=provider.name if provider is not None else None,
                    search=provider is not None,
                )
            except Exception as exc:
                logger.error("web_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append("web")
        else:
            skipped.append("web")
            logger.info(
                "web_mcp_adapter_skipped",
                reason=(
                    "not in adapter_ids"
                    if adapter_ids and "web" not in adapter_ids
                    else "disabled via config"
                ),
            )

        # ----- Meshy cloud mesh adapter -----
        # The first cloud adapter: text or image to mesh on Meshy's servers,
        # so a hosted gateway without the CAD containers can still produce a
        # printable mesh. Same skip-when-unset contract as web search: a tool
        # that can only fail with "no key" is not offered at all.
        if _is_adapter_enabled("meshy") and (not adapter_ids or "meshy" in adapter_ids):
            if os.environ.get("MESHY_API_KEY"):
                try:
                    from tool_registry.tools.meshy.client import MeshyClient
                    from tool_registry.tools.meshy.mcp_adapter import MeshyMcpServer

                    server = MeshyMcpServer(client=MeshyClient())
                    await registry.register_adapter(server)
                    registered.append("meshy")
                    logger.info("meshy_mcp_adapter_registered")
                except Exception as exc:
                    logger.error("meshy_mcp_adapter_failed", error=str(exc))
                    span.record_exception(exc)
                    failed.append("meshy")
            else:
                skipped.append("meshy")
                logger.info("meshy_mcp_adapter_skipped", reason="missing env vars: MESHY_API_KEY")
        else:
            skipped.append("meshy")
            logger.info(
                "meshy_mcp_adapter_skipped",
                reason=(
                    "not in adapter_ids"
                    if adapter_ids and "meshy" not in adapter_ids
                    else "disabled via config"
                ),
            )

        # ----- Zoo cloud CAD conversion adapter -----
        # Converts native CAD (SolidWorks, CATIA, NX, Creo, Inventor, Parasolid)
        # and meshes to STEP/STL/GLB and measures mass properties on Zoo's
        # servers. Skipped without a token, like meshy above.
        if _is_adapter_enabled("zoo") and (not adapter_ids or "zoo" in adapter_ids):
            if os.environ.get("ZOO_API_TOKEN"):
                try:
                    from tool_registry.tools.zoo.client import ZooClient
                    from tool_registry.tools.zoo.mcp_adapter import ZooMcpServer

                    server = ZooMcpServer(client=ZooClient())
                    await registry.register_adapter(server)
                    registered.append("zoo")
                    logger.info("zoo_mcp_adapter_registered")
                except Exception as exc:
                    logger.error("zoo_mcp_adapter_failed", error=str(exc))
                    span.record_exception(exc)
                    failed.append("zoo")
            else:
                skipped.append("zoo")
                logger.info("zoo_mcp_adapter_skipped", reason="missing env vars: ZOO_API_TOKEN")
        else:
            skipped.append("zoo")
            logger.info(
                "zoo_mcp_adapter_skipped",
                reason=(
                    "not in adapter_ids"
                    if adapter_ids and "zoo" not in adapter_ids
                    else "disabled via config"
                ),
            )

        # ----- Tripo cloud mesh adapter -----
        # Text or image to mesh, and mesh conversion to STL/3MF, on Tripo's
        # servers. Skipped without a key, like meshy above.
        if _is_adapter_enabled("tripo") and (not adapter_ids or "tripo" in adapter_ids):
            if os.environ.get("TRIPO_API_KEY"):
                try:
                    from tool_registry.tools.tripo.client import TripoClient
                    from tool_registry.tools.tripo.mcp_adapter import TripoMcpServer

                    server = TripoMcpServer(client=TripoClient())
                    await registry.register_adapter(server)
                    registered.append("tripo")
                    logger.info("tripo_mcp_adapter_registered")
                except Exception as exc:
                    logger.error("tripo_mcp_adapter_failed", error=str(exc))
                    span.record_exception(exc)
                    failed.append("tripo")
            else:
                skipped.append("tripo")
                logger.info("tripo_mcp_adapter_skipped", reason="missing env vars: TRIPO_API_KEY")
        else:
            skipped.append("tripo")
            logger.info(
                "tripo_mcp_adapter_skipped",
                reason=(
                    "not in adapter_ids"
                    if adapter_ids and "tripo" not in adapter_ids
                    else "disabled via config"
                ),
            )

        # ----- Slant 3D print quoting adapter -----
        # Uploads an STL to the Slant 3D farm for its slicing estimate and a
        # price. Skipped without a key, like meshy above.
        if _is_adapter_enabled("slant3d") and (not adapter_ids or "slant3d" in adapter_ids):
            if os.environ.get("SLANT3D_API_KEY"):
                try:
                    from tool_registry.tools.slant3d.client import Slant3DClient
                    from tool_registry.tools.slant3d.mcp_adapter import Slant3DMcpServer

                    server = Slant3DMcpServer(client=Slant3DClient())
                    await registry.register_adapter(server)
                    registered.append("slant3d")
                    logger.info("slant3d_mcp_adapter_registered")
                except Exception as exc:
                    logger.error("slant3d_mcp_adapter_failed", error=str(exc))
                    span.record_exception(exc)
                    failed.append("slant3d")
            else:
                skipped.append("slant3d")
                logger.info(
                    "slant3d_mcp_adapter_skipped", reason="missing env vars: SLANT3D_API_KEY"
                )
        else:
            skipped.append("slant3d")
            logger.info(
                "slant3d_mcp_adapter_skipped",
                reason=(
                    "not in adapter_ids"
                    if adapter_ids and "slant3d" not in adapter_ids
                    else "disabled via config"
                ),
            )

        # ----- Photo adapter (FORGE-926) -----
        # Plain code over a client's photo reading (scale.resolve): nothing to
        # inject and nothing that can be missing, like the power adapter.
        if _is_adapter_enabled("photo") and (not adapter_ids or "photo" in adapter_ids):
            try:
                from tool_registry.tools.photo.adapter import PhotoServer

                await registry.register_adapter(PhotoServer())
                registered.append("photo")
                logger.info("photo_mcp_adapter_registered")
            except Exception as exc:
                logger.error("photo_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append("photo")
        else:
            skipped.append("photo")

        # ----- Power budget MCP adapter (FORGE-544) -----
        # Pure arithmetic over figures the caller supplies, so nothing to
        # inject and nothing that can be missing: it registers wherever it
        # is asked for, which is every server that does not narrow the list.
        if _is_adapter_enabled("power") and (not adapter_ids or "power" in adapter_ids):
            try:
                from tool_registry.tools.power.adapter import PowerServer

                await registry.register_adapter(PowerServer())
                registered.append("power")
                logger.info("power_mcp_adapter_registered")
            except Exception as exc:
                logger.error("power_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append("power")
        else:
            skipped.append("power")
            logger.info(
                "power_mcp_adapter_skipped",
                reason=(
                    "not in adapter_ids"
                    if adapter_ids and "power" not in adapter_ids
                    else "disabled via config"
                ),
            )

        # ----- Machine library MCP adapter (FORGE-451) -----
        # The library is the gateway's store; the sidecar reaches it over
        # HTTP. Registered whenever a binding is supplied.
        if machine_library is not None and _is_adapter_enabled("library"):
            try:
                from tool_registry.tools.library.adapter import LibraryServer

                library_server = LibraryServer(machine_library)
                await registry.register_adapter(library_server)
                registered.append("library")
                logger.info("library_mcp_adapter_registered", tools=sorted(library_server.tool_ids))
            except Exception as exc:
                logger.error("library_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append("library")
        else:
            skipped.append("library")

        # ----- Component finder MCP adapter (FORGE-899) -----
        # component.find / component.adopt: the library first, then the distributors
        # configured above (borrowed, like distributors.resolve_offers borrows them).
        if (
            machine_library is not None
            and _is_adapter_enabled("component_finder")
            and (not adapter_ids or "component_finder" in adapter_ids)
        ):
            try:
                from tool_registry.tools.components.finder import ComponentFinderServer

                await registry.register_adapter(
                    ComponentFinderServer(
                        machine_library,
                        _available_distributor_adapters,
                        web=_web_search_provider,
                    )
                )
                registered.append("component_finder")
                logger.info(
                    "component_finder_mcp_adapter_registered",
                    distributors=len(_available_distributor_adapters),
                    web=_web_search_provider is not None,
                )
            except Exception as exc:
                logger.error("component_finder_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append("component_finder")
        else:
            skipped.append("component_finder")

        # ----- Manufacturing cost estimate MCP adapter (FORGE-615) -----
        # Pure arithmetic like power: registers wherever it is asked for.
        if _is_adapter_enabled("cost") and (not adapter_ids or "cost" in adapter_ids):
            try:
                from tool_registry.tools.cost.adapter import CostServer

                await registry.register_adapter(CostServer())
                registered.append("cost")
                logger.info("cost_mcp_adapter_registered")
            except Exception as exc:
                logger.error("cost_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append("cost")
        else:
            skipped.append("cost")

        # ----- Design-variable search MCP adapter (composable flows) -----
        # Ask-and-tell search arithmetic like power and cost: registers
        # wherever it is asked for. It never evaluates an objective itself.
        if _is_adapter_enabled("optimize") and (not adapter_ids or "optimize" in adapter_ids):
            try:
                from tool_registry.tools.optimize.adapter import OptimizeServer

                await registry.register_adapter(OptimizeServer())
                registered.append("optimize")
                logger.info("optimize_mcp_adapter_registered")
            except Exception as exc:
                logger.error("optimize_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append("optimize")
        else:
            skipped.append("optimize")

        # ----- Mobile-robot drive MCP adapter (FORGE-671) -----
        # Drive sizing and kinematics arithmetic, like power: registers
        # wherever it is asked for.
        if _is_adapter_enabled("robot") and (not adapter_ids or "robot" in adapter_ids):
            try:
                from tool_registry.tools.robot.adapter import RobotServer

                await registry.register_adapter(RobotServer())
                registered.append("robot")
                logger.info("robot_mcp_adapter_registered")
            except Exception as exc:
                logger.error("robot_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append("robot")
        else:
            skipped.append("robot")

        # ----- Packaging MCP adapter (FORGE-672) -----
        # Carton compression and dieline arithmetic, like power: registers
        # wherever it is asked for.
        if _is_adapter_enabled("packaging") and (not adapter_ids or "packaging" in adapter_ids):
            try:
                from tool_registry.tools.packaging.adapter import PackagingServer

                await registry.register_adapter(PackagingServer())
                registered.append("packaging")
                logger.info("packaging_mcp_adapter_registered")
            except Exception as exc:
                logger.error("packaging_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append("packaging")
        else:
            skipped.append("packaging")

        # ----- Aircraft MCP adapter (FORGE-670) -----
        # Wing sizing, cruise, trim and endurance arithmetic, like power:
        # registers wherever it is asked for.
        if _is_adapter_enabled("aircraft") and (not adapter_ids or "aircraft" in adapter_ids):
            try:
                from tool_registry.tools.aircraft.adapter import AircraftServer

                await registry.register_adapter(AircraftServer())
                registered.append("aircraft")
                logger.info("aircraft_mcp_adapter_registered")
            except Exception as exc:
                logger.error("aircraft_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append("aircraft")
        else:
            skipped.append("aircraft")

        # ----- Multirotor MCP adapter (FORGE-963) -----
        # Mass, hover, endurance and thrust margin from bench data, like
        # aircraft: registers wherever it is asked for.
        if _is_adapter_enabled("multirotor") and (not adapter_ids or "multirotor" in adapter_ids):
            try:
                from tool_registry.tools.multirotor.adapter import MultirotorServer

                await registry.register_adapter(MultirotorServer())
                registered.append("multirotor")
                logger.info("multirotor_mcp_adapter_registered")
            except Exception as exc:
                logger.error("multirotor_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append("multirotor")
        else:
            skipped.append("multirotor")

        # ----- Vendor connector MCP adapter (FORGE-427) -----
        if vendor_service is not None and _is_adapter_enabled("vendor"):
            try:
                from tool_registry.tools.vendor.adapter import VendorServer

                vendor_server = VendorServer(vendor_service)
                await registry.register_adapter(vendor_server)
                registered.append("vendor")
                logger.info("vendor_mcp_adapter_registered", tools=sorted(vendor_server.tool_ids))
            except Exception as exc:
                logger.error("vendor_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append("vendor")
        else:
            skipped.append("vendor")

        # ----- Files in and out -----
        if files_service is not None and _is_adapter_enabled("files"):
            try:
                from tool_registry.tools.files.adapter import FilesServer

                files_server = FilesServer(files_service)
                await registry.register_adapter(files_server)
                registered.append("files")
                logger.info("files_mcp_adapter_registered", tools=sorted(files_server.tool_ids))
            except Exception as exc:
                logger.error("files_mcp_adapter_failed", error=str(exc))
                span.record_exception(exc)
                failed.append("files")
        else:
            skipped.append("files")

        span.set_attribute("adapters.registered", len(registered))
        span.set_attribute("adapters.skipped", len(skipped))
        span.set_attribute("adapters.failed", len(failed))

        logger.info(
            "Tool registry bootstrap complete",
            registered=registered,
            skipped=skipped,
            failed=failed,
            total_tools=len(registry.list_tools()),
        )

        return registry
