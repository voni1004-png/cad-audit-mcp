---
name: cad-audit
description: Deterministically inspect DXF drawings, extract length/area/block quantity takeoffs (BOM), audit drawing defects (duplicates, zero-length, unclosed polylines, layer-0 leaks, Z contamination, falsified dimension text), clean a copy to *_clean.dxf, export an Excel quantity sheet with formulas, and write an HTML QA report with cad-audit-mcp instead of guessing from images.
---

## Install / run

- MCP server (stdio), instant from GitHub: `uvx --from git+https://github.com/voni1004-png/cad-audit-mcp.git cad-audit-mcp`
- CLI: `uvx --from git+https://github.com/voni1004-png/cad-audit-mcp.git cad-audit --help`
- After PyPI release: `uvx cad-audit-mcp`

# CAD-Audit Agent Skill

## v0.3.0: trustworthy measurement with proof images (default MCP tools)

The default MCP toolset is now 7 workflow tools for agents that measure drawings and produce quantity takeoffs:

1. `cad_inspect_source(file_path, converter=null)` - DXF/DWG format (content sniff), DWG version, units and unit suspicions, layers, blocks, entity types, proxy/unsupported ratio, paperspace count, installed DWG converters.
2. `cad_audit_integrity(file_path, output_dir=null, tolerance=0.001, max_crops=6, converter=null)` - defect audit with crop images plus source integrity and conversion notes.
3. `cad_propose_takeoff_map(file_path, converter=null, roi_bbox=null)` - per-layer/per-block statistics and a draft mapping.
4. `cad_measure_qto(file_path, mapping=null, mapping_path=null, unit="auto", assume_source_unit=null, exclude_duplicates=true, accept_duplicates=false, duplicate_scope="within_item", tolerance=0.001, z_mode=null, roi_bbox=null, proof=true, output_dir=null, converter=null)` - length/area/count from a confirmed mapping, exact duplicates excluded by default, proof image by default, returns `takeoff_id`.
5. `cad_render_proof_overlay(takeoff_id, output_dir=null, items=null, roi_bbox=null, dpi=130)` - measured objects colored by item, legend, scale bar, warning banner.
6. `cad_auto_clean(file_path, ...)` - cleaned DXF copy plus change-log JSON; the source is never modified.
7. `cad_export_boq_report(takeoff_id, output_dir=null, title=null, language="ko", overwrite=false, allow_unconfirmed=false)` - Excel (SUMIF totals, embedded proof images) and self-contained HTML report.

Status contract: every v0.3 result has `status` = `ok` | `warning` | `needs_confirmation` | `error`, and `ok` is true only when `status` is `ok`. When confirmation is needed (unitless drawing, duplicates kept without `accept_duplicates`, non-zero Z without `z_mode`), final numbers are returned only as `provisional_items`.

DWG: converted with a converter already installed by the user (ODA File Converter preferred, LibreDWG `dwg2dxf` fallback). LibreDWG results carry `LIBREDWG_LOW_CONFIDENCE`. If no converter is installed the tool returns `DWG_CONVERTER_NOT_FOUND` with a next step. Converters are not bundled. ODA File Converter is licensed by ODA for non-commercial use by non-members.

Compatibility: the v0.2 tools remain available in the CLI and Python API. For MCP, set `CAD_AUDIT_TOOLSET=legacy` (old 8 tools) or `CAD_AUDIT_TOOLSET=all` (15 tools). Default is `v3`.

CLI: `cad-audit inspect-source | audit-integrity | propose-map | measure --mapping map.json | proof <takeoff_id> | clean | boq-report <takeoff_id>`.

Benchmark (synthetic drawings): `docs/benchmark/`.

Use `cad-audit-mcp` whenever you work with a `.dxf` drawing (architecture, civil, mechanical, interior, landscape) and need exact geometry facts or a pre-delivery quality check.

## When to Use

- Reading drawing units, extents, layers, blocks, text and dimensions without rendering.
- Quantity takeoff: total lengths per layer, areas of rooms/slabs/hatches, counts of blocks (trees, doors, fixtures).
- Checking a drawing before delivery: duplicate overlapping lines, zero-length entities, nearly closed polylines, geometry left on layer `0`, unused layers, stray Z coordinates, dimension text overrides.

## Workflow

1. **Inspect first** — `cad_inspect(file_path)`.
   - Read `units.name` (`$INSUNITS`). If it is `unitless`, do not assume mm or m; ask or state the assumption.
2. **Quantities** — `cad_extract_bom(file_path, group_by="layer"|"block"|"type", unit="auto"|"mm"|"cm"|"m"|"km"|"inch"|"ft"|"yd", include_blocks=true, include_text_labels=false, output_format="json"|"csv"|"markdown", assume_source_unit=null)`.
   - If `cad_inspect` reported `units.name == "unitless"`, pass `assume_source_unit` (after confirming with the user) when requesting a conversion, and always check `unit_warnings` and `conversion_applied`.
   - **Avoid double counting**: `totals.area` sums closed polylines AND hatches separately (a room boundary polyline plus its hatch counts twice). Check `area_by_type` / `length_by_type` before reporting net areas or linear runs. `totals.length` includes circle circumferences and closed perimeters.
   - With `include_blocks=true`, `totals.entities` counts primitives after block expansion and can exceed `cad_inspect.modelspace_entity_count`.
   - `unit="auto"` keeps the drawing's own units. Converted values use `length_unit` / `area_unit` from the result.
   - Areas are only counted for closed shapes (closed polylines, circles, full ellipses, hatches, solids).
   - Block geometry is expanded with INSERT scale; `blocks[].count` is the top-level insert count (MINSERT arrays expanded), `nested_total_count` includes nested inserts.
3. **Quality gate** — `cad_audit(file_path, output_dir=..., rules=null, tolerance=0.001, max_crops=6)`.
   - `tolerance` is in **raw drawing units** (`$INSUNITS`): e.g. `0.001` for meter drawings, `0.1`-`1.0` for millimeter drawings.
   - Use `max_crops=0` for a fast image-free check that writes no files; use `rules=[...]` for targeted checks.
   - Summarize defects from `summary` and `issues[]`: `contact_sheet` visualizes at most `max_crops` prioritized locations, not every issue. `issues` is capped at 1000 entries (`issues_truncated`).
   - Do not judge dimensions from `cad_inspect` samples (`dimensions.items` may be truncated); use `cad_audit`.
   - `cad_check_credits` is informational only; do not call it before normal tasks unless asked about pricing or DWG conversion.
   - `gate_passed=false` if any `error` or `warning` exists; `info` issues do not fail the gate.
   - Each issue has `rule`, `severity`, `handle`, `layer`, `location` [x, y], `message`, `fix_hint`, and optionally `crop`.
   - For visual confirmation look only at `contact_sheet` (one image with all defect crops) or individual `defect_crops`; do not re-render the whole drawing for measurement.
4. **Clean a copy (v0.2)** — `dxf_auto_fix(file_path, dry_run=true)` first, show the planned `changes`, then call again with `dry_run=false` to write `<name>_clean.dxf`.
   - Removes zero-length entities and exactly overlapping duplicates of the same type; moves modelspace entities on layer `0` to `layer0_target` (default `LAYER0_MOVED`). Block-definition geometry on layer `0` is left alone.
   - The source is never modified. Check `verification.passed`, `summary`, and `issues_after` (remaining issues such as unclosed polylines, non-zero Z and dimension overrides need a human decision).
   - When identical geometry lies on different layers, duplicates within each layer are removed and one copy per layer is kept (listed in `skipped_cross_layer_duplicates`) unless `remove_cross_layer_duplicates=true`.
5. **Excel quantity sheet (v0.2)** — `dxf_to_boq_xlsx(file_path, unit="auto"|..., assume_source_unit=null, include_blocks=true)`. Prefer the cleaned copy so duplicates are not double-counted. Sheets: 요약, 레이어별, 레이어x유형 (enter unit prices in the yellow 단가 column), 블록별, 상세내역. The JSON result repeats the per-layer values so you can report them without opening the file.
6. **HTML QA report (v0.2)** — `dxf_qa_report_html(file_path, language="ko"|"en", compare_with=null)`. Self-contained (images embedded). On a cleaned drawing pass `compare_with=<original>.dxf` for a before/after table.
7. **Preview (optional)** — `cad_render_preview(file_path, output_path, layers=[...], bbox=[xmin, ymin, xmax, ymax], dpi=150)` for human presentation only. Never measure from a preview image.

## Rules and default severity

| Rule | Severity | Meaning |
|---|---|---|
| `zero_length_entity` | error | Line/polyline of ~zero length, circle/arc of ~zero radius |
| `duplicate_entity` | warning | Overlapping identical geometry (direction independent) within tolerance |
| `unclosed_polyline` | warning | Nearly closed polyline with a small gap, or coincident ends without closed flag |
| `entities_on_layer_0` | warning | Modelspace entity left on layer `0` |
| `empty_layers` | info | Layer not used by any entity |
| `non_zero_z` | warning | 2D entity with Z ≠ 0 |
| `dim_text_override` | error | Dimension text overridden with a value different from the measurement (hard-coded equal value / blank / non-numeric = info) |

All tool results carry `schema_version` and `next_step`; failures carry `ok=false`, `error.code`, `error_code` and `next_step`. Output files never overwrite the source; existing default outputs get a numbered suffix unless `overwrite=true`.

## Reporting

Report `gate_passed`, units, counts by severity and rule, each defect's handle + coordinates + fix hint, and BOM tables with units. Mention `unit_warnings` if present.

## Safety

Only local `.dxf` paths are accepted (max 100 MB, max 500,000 objects). URLs, UNC paths, `..`, symlinks and other extensions are rejected. Set `CAD_AUDIT_ALLOWED_DIRS` to confine access.
