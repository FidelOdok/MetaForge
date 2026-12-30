"""Unit tests for RegistryMcpBridge."""

from __future__ import annotations

import pytest

from skill_registry.mcp_bridge import McpToolError
from skill_registry.registry_bridge import RegistryMcpBridge
from tool_registry.bootstrap import bootstrap_tool_registry


class TestRegistryMcpBridge:
    """Tests for RegistryMcpBridge backed by a real bootstrapped ToolRegistry."""

    async def _make_bridge(self) -> RegistryMcpBridge:
        registry = await bootstrap_tool_registry()
        return RegistryMcpBridge(registry)

    async def test_is_available_registered_tool(self):
        """Registered tools are available."""
        bridge = await self._make_bridge()
        assert await bridge.is_available("cadquery.create_parametric") is True
        assert await bridge.is_available("freecad.export_geometry") is True
        assert await bridge.is_available("calculix.run_fea") is True

    async def test_is_available_unknown_tool(self):
        """Unknown tools are not available."""
        bridge = await self._make_bridge()
        assert await bridge.is_available("nonexistent.tool") is False

    async def test_list_tools_all(self):
        """List all tools returns expected count.

        Grows as adapters gain tools; freecad reached 44 with
        describe_step_file (MET-629), bringing the cross-adapter total to
        61. MET-436 adds offer_resolver's one tool (distributors.resolve_
        offers, registers unconditionally — no required collaborator),
        bringing it to 62. MET-706 adds seven cadquery export tools
        (URDF/SDF/USD tier-1 + tier-2a assembly variants, ROS2 launch),
        bringing it to 69. MET-634 adds the OpenUSD conversion adapter's
        3 tools, bringing it to 72. MET-633 adds Gazebo's 3 tools
        (run_simulation, validate_world, extract_results) for 75.
        MET-635/636 adds the Isaac Sim adapter's 2 tools for 77. MET-740
        Phase 2 adds cadquery.validate_physics_stability for 78. FORGE-231
        adds freecad.import_step for 79. FORGE-277 adds
        freecad.list_named_faces for 80. FORGE-280 adds calculix.cross_check_
        cantilever_beam + calculix.check_mesh_convergence for 82.
        FORGE-281 adds calculix.cross_check_cantilever_frequency for 83.
        FORGE-283 adds calculix.compute_joint_loads for 84. FORGE-282 adds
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
        FORGE-687 adds kicad.export_svg for 113. FORGE-711 adds the four simready.*
        tools for 117. The PrusaSlicer adapter adds slicer.slice and
        slicer.list_profiles for 119. cadquery.validate_shape and
        cadquery.export_step make 121. cadquery.describe_faces makes 122.
        cadquery.dfm_measure makes 123. The browser render adapter adds
        render.model_views for 124. cadquery.check_interference makes 125.
        """
        bridge = await self._make_bridge()
        tools = await bridge.list_tools()
        # +1: web.fetch is registered without a search key (it needs none).
        # +1: image.fetch is registered without a key too (FORGE-923).
        # +1: geometry.build_from_estimate (FORGE-928).
        # +1: files.fetch_url.
        # +1: market.read_offer (FORGE-972).
        assert len(tools) == 136

    async def test_list_tools_filter_capability(self):
        """List tools filtered by capability."""
        bridge = await self._make_bridge()
        cad_gen = await bridge.list_tools(capability="cad_generation")
        assert len(cad_gen) == 2
        tool_ids = {t["tool_id"] for t in cad_gen}
        assert tool_ids == {"cadquery.create_parametric", "freecad.create_parametric"}

    async def test_invoke_unknown_tool_raises(self):
        """Invoking an unknown tool raises McpToolError."""
        bridge = await self._make_bridge()
        with pytest.raises(McpToolError, match="No adapter found"):
            await bridge.invoke("nonexistent.tool", {})

    async def test_invoke_routes_to_correct_adapter(self):
        """Invoking a tool routes to the correct adapter and executes."""
        bridge = await self._make_bridge()

        # cadquery.create_parametric should route to the cadquery adapter
        # and validate arguments (will raise ValueError for missing args)
        with pytest.raises(McpToolError):
            # This will fail at the handler level (missing shape_type)
            # but proves routing works — it reached the handler
            await bridge.invoke("cadquery.create_parametric", {})

    async def test_invoke_cadquery_tool_validation(self):
        """Tool argument validation works through the bridge."""
        bridge = await self._make_bridge()

        # Should raise because shape_type is empty
        with pytest.raises(McpToolError):
            await bridge.invoke(
                "cadquery.create_parametric",
                {"shape_type": "", "parameters": {}, "output_path": "/out.step"},
            )


class _BlankError(Exception):
    """Raised with no args -- ``str(exc)`` is ``""``, like aiohttp's
    ``ServerDisconnectedError()`` under real connection contention."""


class _FakeClientRaisingBlank:
    async def call_tool(self, request):  # noqa: ANN001, ANN201 — test double
        raise _BlankError()


class _FakeRegistryWithBlankFailure:
    def get_adapter_for_tool(self, tool_id: str) -> str | None:
        return "fake-adapter"

    def get_client(self, adapter_id: str) -> _FakeClientRaisingBlank:
        return _FakeClientRaisingBlank()


class TestRegistryMcpBridgeErrorMessages:
    """FORGE-249: a message-less transport failure must not render blank."""

    async def test_a_blank_exception_still_produces_a_non_empty_detail(self):
        bridge = RegistryMcpBridge(_FakeRegistryWithBlankFailure())  # type: ignore[arg-type]
        with pytest.raises(McpToolError) as exc_info:
            await bridge.invoke("freecad.open_session", {"name": "x"})
        assert exc_info.value.details != ""
        assert exc_info.value.details == "_BlankError"
        # The rendered message must not end in a bare trailing "failed: "
        # with nothing after it -- the exact reported symptom.
        assert not str(exc_info.value).rstrip().endswith("failed:")
