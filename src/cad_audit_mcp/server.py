"""FastMCP stdio server for cad-audit-mcp."""

from __future__ import annotations

import os

# Headless, deterministic rendering
os.environ.setdefault("MPLBACKEND", "Agg")

from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from .engine import audit, check_credits, extract_bom, inspect, render_preview

mcp = FastMCP("cad-audit-mcp")

_RO = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
_WR = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)

GroupBy = Literal["layer", "block", "type"]
UnitArg = Literal["auto", "mm", "cm", "m", "km", "in", "inch", "ft", "yd"]
SourceUnit = Literal["mm", "cm", "m", "km", "in", "inch", "ft", "yd"]
OutputFmt = Literal["json", "csv", "markdown"]
AuditRule = Literal[
    "zero_length_entity", "duplicate_entity", "unclosed_polyline",
    "entities_on_layer_0", "empty_layers", "non_zero_z", "dim_text_override",
]
FilePath = Annotated[str, Field(description="Local path to a .dxf file (DWG and URLs are not supported).")]


@mcp.tool(annotations=_RO)
def cad_inspect(file_path: FilePath) -> dict[str, Any]:
    """Inspect a DXF drawing deterministically: version, $INSUNITS units, extents, layers (entity counts, color, linetype, on/frozen/locked), block definitions and INSERT counts, text/MTEXT and DIMENSION summaries.

    Call this first to learn the drawing units and layer structure before cad_extract_bom or cad_audit.
    text.samples and dimensions.items are truncated samples (see their "truncated" flags); use cad_audit to check dimensions.
    """
    return inspect(file_path)


@mcp.tool(annotations=_RO)
def cad_extract_bom(
    file_path: FilePath,
    group_by: Annotated[GroupBy, Field(description="Grouping dimension for quantity totals.")] = "layer",
    unit: Annotated[UnitArg, Field(description="Output unit. 'auto' keeps the drawing's $INSUNITS without conversion.")] = "auto",
    include_blocks: Annotated[bool, Field(description="Expand block INSERT/MINSERT geometry with scale and rotation.")] = True,
    include_text_labels: Annotated[bool, Field(description="Include TEXT/MTEXT strings grouped by layer.")] = False,
    output_format: Annotated[OutputFmt, Field(description="Output format; csv/markdown are returned in the 'formatted' field.")] = "json",
    assume_source_unit: Annotated[SourceUnit | None, Field(description="Only used when $INSUNITS=0 (unitless) and a conversion is requested.")] = None,
) -> dict[str, Any]:
    """Extract an exact quantity takeoff (BOM) from a DXF: lengths of lines/arcs/circles/polylines/splines, areas of closed polylines (exact bulge arcs), circles and hatches, and block INSERT counts with ATTRIB summaries.

    Areas of overlapping closed polylines and hatches are summed separately; check area_by_type before reporting net floor areas.
    If $INSUNITS is 0 (unitless), conversion needs assume_source_unit; check unit_warnings and conversion_applied.
    """
    return extract_bom(file_path, group_by=group_by, unit=unit, include_blocks=include_blocks,
                       include_text_labels=include_text_labels, output_format=output_format,
                       assume_source_unit=assume_source_unit)


@mcp.tool(annotations=_WR)
def cad_audit(
    file_path: FilePath,
    output_dir: Annotated[str | None, Field(description="Directory for defect crop PNGs. Default: <drawing dir>/cad_audit_output (created only when crops are rendered).")] = None,
    rules: Annotated[list[AuditRule] | None, Field(description="Subset of rules to run; null runs all 7 rules.")] = None,
    tolerance: Annotated[float, Field(gt=0, lt=1e6, description="Geometric tolerance in raw drawing units ($INSUNITS), e.g. 0.001 for meters, 0.1-1.0 for millimeters.")] = 1e-3,
    max_crops: Annotated[int, Field(ge=0, le=24, description="Maximum defect crop PNGs (0 disables image rendering and output directory creation).")] = 6,
) -> dict[str, Any]:
    """Quality gate for a DXF before delivery/construction. Returns gate_passed plus issues with rule, severity, handle, layer, coordinates and fix_hint.

    Rules: zero_length_entity, duplicate_entity, unclosed_polyline, entities_on_layer_0, empty_layers, non_zero_z, dim_text_override.
    Writes low-resolution defect crop PNGs (and one contact sheet showing up to max_crops defects) and reports Vision token savings versus viewing the full drawing.
    """
    return audit(file_path, output_dir=output_dir, rules=rules, tolerance=tolerance, max_crops=max_crops)


@mcp.tool(annotations=_WR)
def cad_render_preview(
    file_path: FilePath,
    output_path: Annotated[str, Field(description="Output path ending in .png or .pdf.")],
    layers: Annotated[list[str] | None, Field(description="Only render these layer names; null renders all.")] = None,
    dpi: Annotated[int, Field(ge=30, le=600, description="Raster resolution (30-600).")] = 150,
    bbox: Annotated[list[float] | None, Field(description="Optional window [xmin, ymin, xmax, ymax] in WCS drawing units.")] = None,
) -> dict[str, Any]:
    """Render a DXF (optionally only selected layers and/or a bbox) to a PNG or PDF preview. For presentation only; never measure from the image."""
    return render_preview(file_path, output_path, layers=layers, dpi=dpi, bbox=bbox)


@mcp.tool(annotations=_RO)
def cad_check_credits() -> dict[str, Any]:
    """Informational: local DXF processing is free and unlimited; lists planned hosted DWG conversion / batch add-ons.

    Do NOT call before normal inspect/BOM/audit tasks unless the user asks about pricing, credits, or DWG conversion.
    """
    return check_credits()


def main() -> None:
    """Entry point for the cad-audit-mcp stdio MCP server."""
    mcp.run()


if __name__ == "__main__":
    main()
