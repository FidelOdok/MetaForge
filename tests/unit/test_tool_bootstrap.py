"""Unit tests for tool adapter bootstrap."""

from __future__ import annotations

import os
from unittest.mock import MagicMock, patch

from tool_registry.bootstrap import (
    _ADAPTER_REGISTRY,
    _is_adapter_enabled,
    bootstrap_tool_registry,
)
from tool_registry.registry import ToolRegistry


class TestAdapterEnabled:
    """Tests for _is_adapter_enabled() environment variable logic."""

    def test_default_enabled(self):
        """All adapters are enabled by default."""
        with patch.dict(os.environ, {}, clear=True):
            assert _is_adapter_enabled("cadquery") is True
            assert _is_adapter_enabled("freecad") is True
            assert _is_adapter_enabled("calculix") is True

    def test_per_adapter_disable(self):
        """Per-adapter toggle disables a specific adapter."""
        with patch.dict(os.environ, {"METAFORGE_ADAPTER_CADQUERY_ENABLED": "false"}):
            assert _is_adapter_enabled("cadquery") is False
            assert _is_adapter_enabled("freecad") is True

    def test_per_adapter_enable(self):
        """Per-adapter toggle explicitly enables."""
        with patch.dict(os.environ, {"METAFORGE_ADAPTER_FREECAD_ENABLED": "true"}):
            assert _is_adapter_enabled("freecad") is True

    def test_global_allowlist(self):
        """METAFORGE_ADAPTERS restricts which adapters are enabled."""
        with patch.dict(os.environ, {"METAFORGE_ADAPTERS": "cadquery,calculix"}):
            assert _is_adapter_enabled("cadquery") is True
            assert _is_adapter_enabled("calculix") is True
            assert _is_adapter_enabled("freecad") is False

    def test_per_adapter_overrides_global(self):
        """Per-adapter toggle takes precedence over global list."""
        env = {
            "METAFORGE_ADAPTERS": "cadquery",
            "METAFORGE_ADAPTER_CADQUERY_ENABLED": "false",
        }
        with patch.dict(os.environ, env):
            # Per-adapter disable wins over global enable
            assert _is_adapter_enabled("cadquery") is False


class TestAdapterRegistry:
    """Tests for the known adapter registry."""

    def test_known_adapters(self):
        """All expected adapters are in the registry."""
        assert "cadquery" in _ADAPTER_REGISTRY
        assert "freecad" in _ADAPTER_REGISTRY
        assert "calculix" in _ADAPTER_REGISTRY

    def test_adapter_spec_fields(self):
        """Each adapter spec has required fields."""
        for adapter_id, spec in _ADAPTER_REGISTRY.items():
            assert "module" in spec, f"{adapter_id} missing module"
            assert "class" in spec, f"{adapter_id} missing class"
            assert "config_module" in spec, f"{adapter_id} missing config_module"
            assert "config_class" in spec, f"{adapter_id} missing config_class"


class TestBootstrapToolRegistry:
    """Tests for bootstrap_tool_registry()."""

    async def test_bootstrap_all_adapters(self):
        """Bootstrap registers all available adapters.

        Post-MET-478: KiCad joined cadquery/freecad/calculix in the
        bootstrap registry (cadquery=7, freecad=5, calculix=4,
        kicad=6 = 22 tools across 4 adapters). Post-MET-436: offer_resolver
        (distributors.resolve_offers) joins them with no ``adapter_ids``
        scoping and no required collaborator, so it registers even with
        zero distributor credentials configured -- "no offers found" is
        its normal degraded response, not a missing-tool situation. MET-634
        added the OpenUSD conversion adapter (3 tools, opt-in like
        freecad/kicad -- registers regardless of whether the
        'omniverse-usd' extra is installed) for 6 adapters. MET-633 added
        Gazebo (3 tools, opt-in like freecad/kicad -- registers regardless
        of whether a real `gz` binary is present) for 7 adapters.
        MET-635/636 added the Isaac Sim adapter (2 tools, opt-in like
        freecad/kicad) for 8. FORGE-544 added the in-process power budget
        adapter for 9, FORGE-542 the ngspice adapter for 10, and FORGE-615 the
        in-process cost estimate adapter for 11, and FORGE-628 the Blender
        render adapter for 12, and FORGE-557 the OpenFOAM flow adapter for 13.
        The composable-flows follow-up added the in-process optimize adapter for 14,
        and FORGE-671 the in-process robot drive adapter for 15, and FORGE-672 the
        in-process packaging adapter for 16, and FORGE-670 the in-process aircraft
        adapter for 17, and FORGE-674/677 the firmware build/emulation adapter for 18,
        and FORGE-711 the SimReady asset adapter for 19, and the PrusaSlicer
        adapter for 20, and the browser render adapter for 21.
        """
        registry = await bootstrap_tool_registry()

        assert isinstance(registry, ToolRegistry)
        adapters = registry.list_adapters()
        # +1: web registers without a search key now (web.fetch needs none).
        # +1: FORGE-963 the in-process multirotor sizing adapter.
        assert len(adapters) == 24
        adapter_ids = {a.adapter_id for a in adapters}
        assert adapter_ids == {
            "cadquery",
            "freecad",
            "calculix",
            "kicad",
            "offer_resolver",
            "omniverse_usd",
            "gazebo",
            "isaac_sim",
            "photo",
            "power",
            "spice",
            "cost",
            "blender",
            "openfoam",
            "optimize",
            "robot",
            "packaging",
            "aircraft",
            "multirotor",
            "firmware",
            "simready",
            "slicer",
            "render",
            # web.fetch needs no key, so the web adapter always registers.
            "web",
        }

    async def test_bootstrap_with_existing_registry(self):
        """Bootstrap populates an existing registry instance."""
        registry = ToolRegistry()
        result = await bootstrap_tool_registry(registry=registry)
        assert result is registry
        assert len(registry.list_adapters()) == 24

    async def test_bootstrap_specific_adapters(self):
        """Bootstrap only registers specified adapter IDs."""
        registry = await bootstrap_tool_registry(adapter_ids=["cadquery"])

        adapters = registry.list_adapters()
        assert len(adapters) == 1
        assert adapters[0].adapter_id == "cadquery"

    async def test_bootstrap_disabled_adapter_skipped(self):
        """Disabled adapters are skipped."""
        env = {"METAFORGE_ADAPTER_FREECAD_ENABLED": "false"}
        with patch.dict(os.environ, env):
            registry = await bootstrap_tool_registry()

        adapter_ids = {a.adapter_id for a in registry.list_adapters()}
        assert "freecad" not in adapter_ids
        assert "cadquery" in adapter_ids
        assert "calculix" in adapter_ids
        assert "kicad" in adapter_ids

    async def test_bootstrap_unknown_adapter_id(self):
        """Unknown adapter IDs are reported as failed, not crash."""
        registry = await bootstrap_tool_registry(adapter_ids=["nonexistent"])
        assert len(registry.list_adapters()) == 0

    async def test_runtime_injected_adapter_id_in_adapter_ids_is_not_flagged_unknown(self):
        """A runtime-injected adapter (knowledge/twin/memory/etc.) has no
        static factory in _ADAPTER_REGISTRY -- it's registered by its own
        dedicated block further down bootstrap_tool_registry(). When the
        caller also lists it explicitly in ``adapter_ids`` (the normal case,
        e.g. ``--adapters knowledge,twin,...``), the generic loop must not
        log a false "Unknown adapter ID" warning or double-count it as
        failed: the real fidel-dev bootstrap summary showed 'knowledge',
        'memory', 'twin', 'project', 'constraint', and 'digikey' in BOTH
        the failed list and the registered/skipped list on every restart."""
        with patch("tool_registry.bootstrap.logger") as mock_logger:
            registry = await bootstrap_tool_registry(
                adapter_ids=["knowledge"], knowledge_service=MagicMock()
            )

        mock_logger.warning.assert_not_called()
        assert "knowledge" in {a.adapter_id for a in registry.list_adapters()}

    async def test_runtime_injected_adapter_id_without_its_dependency_is_not_flagged_unknown(
        self,
    ):
        """Same false-warning bug, but for the case where the dependency
        (knowledge_service) isn't supplied -- the dedicated block correctly
        marks it 'skipped', and the generic loop must not also warn/fail it."""
        with patch("tool_registry.bootstrap.logger") as mock_logger:
            await bootstrap_tool_registry(adapter_ids=["knowledge"])

        mock_logger.warning.assert_not_called()

    async def test_remote_url_unreachable_falls_back_to_in_process(self):
        """MET-477 G2: when ``METAFORGE_ADAPTER_<ID>_URL`` points at a
        host that can't be reached, bootstrap MUST register the
        in-process adapter rather than marking it failed.

        The MET-477 smoke caught this on fidel-dev: a forward-compatible
        ``METAFORGE_ADAPTER_CADQUERY_URL=http://cadquery-adapter:8101``
        in the gateway env caused the in-container MCP server to skip
        the cadquery adapter entirely because the remote container
        wasn't deployed. The fix dropped through to the local
        ``_create_adapter`` path on remote-fetch failure.
        """
        env = {
            "METAFORGE_ADAPTER_CADQUERY_URL": (
                "http://nonexistent-host-that-does-not-resolve.invalid:9999"
            ),
        }
        with patch.dict(os.environ, env):
            registry = await bootstrap_tool_registry(adapter_ids=["cadquery"])

        adapter_ids = {a.adapter_id for a in registry.list_adapters()}
        assert "cadquery" in adapter_ids, (
            "remote-adapter fetch failed but the in-process fallback didn't fire — G2 regression"
        )
        # And the cadquery tools should be live, not just the adapter shell.
        tool_ids = {t.tool_id for t in registry.list_tools()}
        assert any(tid.startswith("cadquery.") for tid in tool_ids), (
            "in-process cadquery adapter registered but exposed no tools"
        )

    async def test_bootstrap_tool_count(self):
        """Verify total tool count across all adapters.

        Grows as adapters gain tools; freecad reached 44 with
        describe_step_file (MET-629), bringing the cross-adapter total to
        61. MET-436 adds offer_resolver's one tool (distributors.resolve_
        offers), bringing it to 62. MET-706 adds seven cadquery export tools
        (URDF/SDF/USD tier-1 + tier-2a assembly variants, ROS2 launch),
        bringing it to 69. MET-634 adds the OpenUSD conversion adapter's
        3 tools (convert_glb_to_usd, validate_usd_minimum, describe_stage)
        for 72. MET-633 adds Gazebo's 3 tools (run_simulation,
        validate_world, extract_results) for 75. MET-635/636 adds the
        Isaac Sim adapter's 2 tools (run_physics, render_scene) for 77.
        MET-740 Phase 2 adds cadquery.validate_physics_stability for 78.
        FORGE-231 adds freecad.import_step for 79. FORGE-277 adds
        freecad.list_named_faces for 80. FORGE-280 adds
        calculix.cross_check_cantilever_beam + calculix.check_mesh_
        convergence for 82. FORGE-281 adds
        calculix.cross_check_cantilever_frequency for 83. FORGE-283 adds
        calculix.compute_joint_loads for 84. FORGE-282 adds
        calculix.cross_check_thermal_steady_state for 85. FORGE-544 adds
        power.check_budget for 86. FORGE-542 adds spice.run_simulation
        for 87. FORGE-615 adds cost.estimate_manufacturing for 88. FORGE-628 adds
        blender.render and blender.export_blend for 90.
        FORGE-557 adds openfoam.run_internal_flow for 91. The composable-flows
        follow-up adds optimize.suggest for 92. FORGE-671 adds robot.size_drive and
        robot.diff_drive_kinematics for 94. FORGE-672 adds packaging.box_compression
        and packaging.rsc_dieline for 96. FORGE-670 adds the four aircraft.* estimates
        for 100. FORGE-674/677 add firmware.build and firmware.run_emulated for 102.
        FORGE-675 adds firmware.static_check for 103.
        FORGE-680 adds kicad.export_drill and kicad.export_pos for 105.
        FORGE-681 adds power.runtime for 106. FORGE-683 adds kicad.generate_schematic,
        kicad.generate_pcb and kicad.autoroute_pcb for 109. FORGE-684 adds
        kicad.export_3d, kicad.render_pcb and kicad.update_components for 112.
        FORGE-687 adds kicad.export_svg for 113. FORGE-711 adds the SimReady
        adapter's search, inspect, import and attribution for 117. The PrusaSlicer
        adapter adds slicer.slice and slicer.list_profiles for 119.
        """
        registry = await bootstrap_tool_registry()

        tools = registry.list_tools()
        # + cadquery.validate_shape and cadquery.export_step (CDE slice 6),
        # + cadquery.describe_faces (CDE slice 9),
        # + cadquery.dfm_measure (C3D slice 6),
        # + render.model_views (the browser render adapter).
        # +1: web.fetch, registered without a search key.
        # +1: image.fetch is registered without a key (FORGE-923).
        # +1: geometry.build_from_estimate (FORGE-928).
        # +1: files.fetch_url.
        # +1: multirotor.size (FORGE-963).
        assert len(tools) == 136

    async def test_bootstrap_capability_discovery(self):
        """Bootstrapped tools can be discovered by capability."""
        registry = await bootstrap_tool_registry()

        cad_gen = registry.find_tools_by_capability("cad_generation")
        assert len(cad_gen) == 2  # cadquery + freecad

    async def test_bootstrap_health_check(self):
        """Health check works on bootstrapped adapters."""
        registry = await bootstrap_tool_registry(adapter_ids=["cadquery"])

        health = await registry.check_health("cadquery")
        assert health.status == "healthy"
        assert health.tools_available == 21  # + check_interference, build_from_estimate

    async def test_bootstrap_forwards_every_twin_injection_kwarg_without_raising(self):
        """Regression test for the exact class of bug FORGE-405's own fix
        addressed (and FORGE-298 nearly repeated, and FORGE-295 closes the
        loop on a third occurrence of): api_gateway/server.py's real
        startup passes every one of these as a keyword argument to THIS
        function, not directly to TwinServer.__init__ -- a new
        TwinServer.__init__ parameter with no matching parameter here (and
        no matching forward into the internal TwinServer(...) call below)
        passes every unit test that only exercises TwinServer directly, and
        only raises TypeError at real gateway startup. This test calls
        bootstrap_tool_registry() with a representative, growing sample of
        twin-adapter injection kwargs (including the newest,
        bringup_checklist_creator) and asserts it doesn't raise -- the
        cheapest possible net for "does this kwarg actually reach
        TwinServer."
        """
        from twin_core.api import InMemoryTwinAPI

        twin = InMemoryTwinAPI.create()

        async def _noop_test_plan_generator(*, project_id: str):
            return {"project_id": project_id, "entries": []}

        async def _noop_bringup_checklist_creator(*, work_product_id: str, project_id=None):
            return {"node_id": "noop", "statement": "", "steps": []}

        registry = await bootstrap_tool_registry(
            adapter_ids=["twin"],
            twin=twin,
            test_plan_generator=_noop_test_plan_generator,
            bringup_checklist_creator=_noop_bringup_checklist_creator,
        )

        tool_ids = {t.tool_id for t in registry.list_tools()}
        assert "twin.generate_test_plan" in tool_ids
        assert "twin.create_bringup_checklist" in tool_ids
