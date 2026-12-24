"""FastMCP stdio server for cad-audit-mcp."""

from __future__ import annotations

import os

# Headless, deterministic rendering
os.environ.setdefault("MPLBACKEND", "Agg")

from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from . import deliver as D
from .engine import _err, audit, check_credits, extract_bom, inspect, render_preview
from .security import SecurityError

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


def _wrap(tool: str, fn, /, *a, **kw):
    try:
        res = fn(*a, **kw)
    except (SecurityError, ValueError, TypeError) as exc:
        res = _err(exc)
    return D.finish(res, tool, _LEGACY_NEXT.get(tool))


from .cli import LEGACY_NEXT as _LEGACY_NEXT  # shared with the CLI


@mcp.tool(annotations=_RO)
def cad_inspect(file_path: FilePath) -> dict[str, Any]:
    """Inspect a DXF drawing deterministically: version, $INSUNITS units, extents, layers (entity counts, color, linetype, on/frozen/locked), block definitions and INSERT counts, text/MTEXT and DIMENSION summaries.

    Call this first to learn the drawing units and layer structure before cad_extract_bom or cad_audit.
    text.samples and dimensions.items are truncated samples (see their "truncated" flags); use cad_audit to check dimensions.
    """
    return _wrap("cad_inspect", inspect, file_path)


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
    return _wrap("cad_extract_bom", extract_bom, file_path, group_by=group_by, unit=unit, include_blocks=include_blocks,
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
    return _wrap("cad_audit", audit, file_path, output_dir=output_dir, rules=rules, tolerance=tolerance, max_crops=max_crops)


@mcp.tool(annotations=_WR)
def cad_render_preview(
    file_path: FilePath,
    output_path: Annotated[str, Field(description="Output path ending in .png or .pdf.")],
    layers: Annotated[list[str] | None, Field(description="Only render these layer names; null renders all.")] = None,
    dpi: Annotated[int, Field(ge=30, le=600, description="Raster resolution (30-600).")] = 150,
    bbox: Annotated[list[float] | None, Field(description="Optional window [xmin, ymin, xmax, ymax] in WCS drawing units.")] = None,
) -> dict[str, Any]:
    """Render a DXF (optionally only selected layers and/or a bbox) to a PNG or PDF preview. For presentation only; never measure from the image."""
    return _wrap("cad_render_preview", render_preview, file_path, output_path, layers=layers, dpi=dpi, bbox=bbox)


@mcp.tool(annotations=_RO)
def cad_check_credits() -> dict[str, Any]:
    """Informational: local DXF processing is free and unlimited; lists planned hosted DWG conversion / batch add-ons.

    Do NOT call before normal inspect/BOM/audit tasks unless the user asks about pricing, credits, or DWG conversion.
    """
    return _wrap("cad_check_credits", check_credits)


@mcp.tool(annotations=_WR)
def dxf_auto_fix(
    file_path: FilePath,
    output_path: Annotated[str | None, Field(description="Output .dxf path. Default: <name>_clean.dxf next to the drawing (or in output_dir); a numbered name is used if it exists.")] = None,
    output_dir: Annotated[str | None, Field(description="Directory for the default <name>_clean.dxf output.")] = None,
    actions: Annotated[list[Literal["zero_length", "duplicates", "layer0"]] | None, Field(description="Fixes to apply; null applies all three.")] = None,
    tolerance: Annotated[float, Field(gt=0, lt=1e6, description="Geometric tolerance in raw drawing units (same meaning as cad_audit tolerance).")] = 1e-3,
    layer0_target: Annotated[str, Field(description="Layer that receives modelspace entities moved off layer '0'. Created if missing.")] = "LAYER0_MOVED",
    remove_cross_layer_duplicates: Annotated[bool, Field(description="Also remove duplicates that lie on different layers (default keeps them and lists them).")] = False,
    dry_run: Annotated[bool, Field(description="Only report planned changes; write nothing.")] = False,
    overwrite: Annotated[bool, Field(description="Replace an existing output file. The source drawing is never overwritten.")] = False,
) -> dict[str, Any]:
    """Clean a DXF copy: remove zero-length entities and exactly overlapping duplicates, move modelspace entities from layer '0' to layer0_target, and save <name>_clean.dxf.

    The source drawing is never modified or overwritten. The written file is re-opened and re-audited; see verification.passed.
    Not changed automatically: nearly closed polylines, non-zero Z, dimension text overrides, partially overlapping collinear lines.
    """
    return D.auto_fix(file_path, output_path=output_path, output_dir=output_dir, actions=actions, tolerance=tolerance,
                      layer0_target=layer0_target, remove_cross_layer_duplicates=remove_cross_layer_duplicates,
                      dry_run=dry_run, overwrite=overwrite)


@mcp.tool(annotations=_WR)
def dxf_to_boq_xlsx(
    file_path: FilePath,
    output_path: Annotated[str | None, Field(description="Output .xlsx path. Default: <name>_boq.xlsx next to the drawing.")] = None,
    output_dir: Annotated[str | None, Field(description="Directory for the default <name>_boq.xlsx output.")] = None,
    unit: Annotated[UnitArg, Field(description="Output unit. 'auto' keeps the drawing's $INSUNITS.")] = "auto",
    assume_source_unit: Annotated[SourceUnit | None, Field(description="Only used when $INSUNITS=0 (unitless) and a conversion is requested.")] = None,
    include_blocks: Annotated[bool, Field(description="Expand block INSERT geometry (with scale) into the quantities.")] = True,
    title: Annotated[str | None, Field(description="Optional title for the summary sheet.")] = None,
    overwrite: Annotated[bool, Field(description="Replace an existing output file.")] = False,
) -> dict[str, Any]:
    """Write an Excel quantity sheet (산출근거표) from a DXF: sheets 요약, 레이어별, 레이어x유형 (quantity x unit price = amount), 블록별 and 상세내역.

    Totals per layer, layer+type+quantity basis and block are Excel SUMPRODUCT formulas over the detail rows, so edits recalculate.
    """
    return D.boq_xlsx(file_path, output_path=output_path, output_dir=output_dir, unit=unit,
                      assume_source_unit=assume_source_unit, include_blocks=include_blocks, title=title, overwrite=overwrite)


@mcp.tool(annotations=_WR)
def dxf_qa_report_html(
    file_path: FilePath,
    output_path: Annotated[str | None, Field(description="Output .html path. Default: <name>_qa_report.html next to the drawing.")] = None,
    output_dir: Annotated[str | None, Field(description="Directory for the default <name>_qa_report.html output.")] = None,
    tolerance: Annotated[float, Field(gt=0, lt=1e6, description="Audit tolerance in raw drawing units.")] = 1e-3,
    max_crops: Annotated[int, Field(ge=0, le=24, description="Maximum defect crop images embedded in the report.")] = 12,
    unit: Annotated[UnitArg, Field(description="Unit for the quantity table.")] = "auto",
    assume_source_unit: Annotated[SourceUnit | None, Field(description="Only used when $INSUNITS=0 and a conversion is requested.")] = None,
    language: Annotated[Literal["ko", "en"], Field(description="Report language.")] = "ko",
    title: Annotated[str | None, Field(description="Optional report title.")] = None,
    compare_with: Annotated[str | None, Field(description="Optional other DXF (e.g. the original before dxf_auto_fix) to show a before/after comparison.")] = None,
    overwrite: Annotated[bool, Field(description="Replace an existing output file.")] = False,
) -> dict[str, Any]:
    """Write a self-contained HTML drawing QA report for delivery: gate result, issue table with coordinates and fix hints, embedded defect crops, overview image, layer quantities and block counts.

    Pass compare_with=<original>.dxf on a cleaned drawing to include a before/after issue comparison.
    """
    return D.qa_report_html(file_path, output_path=output_path, output_dir=output_dir, tolerance=tolerance,
                            max_crops=max_crops, unit=unit, assume_source_unit=assume_source_unit, language=language,
                            title=title, compare_with=compare_with, overwrite=overwrite)


def main() -> None:
    """Entry point for the cad-audit-mcp stdio MCP server."""
    mcp.run()


if __name__ == "__main__":
    main()
