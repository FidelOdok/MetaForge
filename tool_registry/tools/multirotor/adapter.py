"""MCP adapter for multirotor sizing arithmetic.

``multirotor.size`` works out a multirotor's all-up mass, hover point,
endurance and thrust margin from a motor bench table and the figures the
caller gives, and can resize the battery until the mass settles. In-process
and deterministic like ``aircraft.*`` and ``power.*``: no container, no
credentials. Each figure carries its source; one not given is unknown and the
check that needs it is ``not_established``. A flight test outranks it.
"""

from __future__ import annotations

from typing import Any

import structlog

from observability.tracing import get_tracer
from tool_registry.mcp_server.handlers import ResourceLimits, ToolManifest
from tool_registry.mcp_server.server import McpToolServer
from tool_registry.tools.multirotor.sizing import SizeRequest, SizeResult, size

logger = structlog.get_logger(__name__)
tracer = get_tracer("tool_registry.tools.multirotor.adapter")

_LIMITS = ResourceLimits(max_memory_mb=128, max_cpu_seconds=5, max_disk_mb=1)


def _inline(schema: dict[str, Any]) -> dict[str, Any]:
    """Inline ``$defs`` so a client that does not resolve ``$ref`` still sees every field."""
    defs = schema.pop("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                return walk(dict(defs[ref.split("/")[-1]]))
            return {k: walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    result: dict[str, Any] = walk(schema)
    return result


class MultirotorServer(McpToolServer):
    """Serves ``multirotor.size``."""

    def __init__(self) -> None:
        super().__init__(adapter_id="multirotor", version="0.1.0")
        self.register_tool(
            manifest=ToolManifest(
                tool_id="multirotor.size",
                adapter_id="multirotor",
                name="Size a Multirotor",
                description=(
                    "All-up mass, hover point, hover endurance and thrust margin of a multirotor "
                    "from a motor bench table (pass the library's motor_bench performance entry as"
                    " it is: columns, rows, conditions.voltage_v, source_ref) and the parts' "
                    "masses. Hover power is interpolated on a power law between bench rows, and "
                    "extrapolated by momentum theory (P ~ T^1.5) below the lowest row; maximum "
                    "thrust is scaled down for a pack below the bench voltage and never up. With "
                    "battery_specific_energy_wh_per_kg and min_endurance_min it resizes the "
                    "battery until the all-up mass changes by less than 1%. Checks mass, "
                    "endurance, thrust-to-weight, hover throttle and peak current against the "
                    "limits given. Every figure is {value, source}; one not given is unknown: "
                    "not_established. A flight test outranks it."
                ),
                capability="sizing_analysis",
                input_schema=_inline(SizeRequest.model_json_schema()),
                output_schema=SizeResult.model_json_schema(),
                phase=1,
                resource_limits=_LIMITS,
            ),
            handler=self.size,
        )

    async def size(self, arguments: dict[str, Any]) -> dict[str, Any]:
        with tracer.start_as_current_span("multirotor.size") as span:
            try:
                result = size(SizeRequest.model_validate(arguments))
            except Exception as exc:
                span.record_exception(exc)
                logger.warning("multirotor_size_rejected", error=str(exc))
                raise
            span.set_attribute("multirotor.verdict", result.verdict)
            span.set_attribute("multirotor.total_mass_g", result.total_mass_g)
            logger.info(
                "multirotor_sized",
                verdict=result.verdict,
                total_mass_g=result.total_mass_g,
                endurance_min=result.endurance_min,
                thrust_to_weight=result.thrust_to_weight,
                iterations=result.iterations,
                unknowns=len(result.unknowns),
            )
            return result.model_dump(mode="json")
