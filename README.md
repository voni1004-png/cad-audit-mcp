<!-- mcp-name: io.github.voni1004-png/cad-audit-mcp -->
# cad-audit-mcp

[![CAD-Audit MCP on Glama](https://glama.ai/mcp/servers/voni1004-png/cad-audit-mcp/badges/score.svg)](https://glama.ai/mcp/servers/voni1004-png/cad-audit-mcp)

**Stop asking Vision models to squint at CAD drawings.**

`cad-audit-mcp` is a free, open-source Python **MCP server, CLI and Agent Skill** that lets AI agents parse DXF files deterministically: exact geometry, layers, blocks, dimensions and length/area/block quantities (BOM), without image hallucination.

It also works as an automated **drawing QA gate** (`cad_audit`) that catches drafting defects that are hard to see: duplicate overlapping lines, zero-length entities, nearly closed polylines, geometry left on layer `0`, unused layers, `Z ≠ 0` contamination and dimension text overrides. Every issue comes with exact coordinates, a `fix_hint`, and a small defect crop PNG.

**New in v0.2.0: from checking to deliverables.** Clean a copy of the drawing (`dxf_auto_fix` → `*_clean.dxf`), export an Excel quantity sheet with formulas (`dxf_to_boq_xlsx` → 산출근거표), and write a self-contained HTML QA report with defect crops (`dxf_qa_report_html`).

## For AI Agents (Instant Run via GitHub)

PyPI publication is pending, so run the server straight from GitHub (requires [`uv`](https://docs.astral.sh/uv/)):

```bash
# MCP server over stdio (works now, no PyPI needed)
uvx --from git+https://github.com/voni1004-png/cad-audit-mcp.git cad-audit-mcp

# CLI
uvx --from git+https://github.com/voni1004-png/cad-audit-mcp.git cad-audit --help
```

MCP client config (Cursor / Claude Desktop / Claude Code):

```json
{
  "mcpServers": {
    "cad-audit": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/voni1004-png/cad-audit-mcp.git", "cad-audit-mcp"]
    }
  }
}
```

After the PyPI release: `uvx cad-audit-mcp`. Machine-readable metadata: [`llms.txt`](llms.txt), [`server.json`](server.json) (registry name `io.github.voni1004-png/cad-audit-mcp`), [`smithery.yaml`](smithery.yaml), [`mcp.json`](mcp.json), Agent Skill [`skills/cad-audit/SKILL.md`](skills/cad-audit/SKILL.md).

## Before / After (synthetic demo)

![Before/after: defects marked on the raw synthetic site plan, cleaned copy after dxf_auto_fix](docs/demo/before_after.png)

Synthetic site plan: 9 issues before (3 zero-length entities, 2 duplicate groups, 2 entities on layer `0`, 1 nearly closed polyline, 1 stray Z) → `dxf_auto_fix` removed 3 zero-length entities and 2 duplicates and moved 2 layer-0 entities, leaving 2 issues that need a human decision. Total measured length dropped from 640.672 m to 591.589 m because duplicates had been counted twice. Demo files: [`docs/demo/`](docs/demo/) (DXF, cleaned DXF, XLSX, HTML reports, `demo_summary.json`).

## Features

- Deterministic DXF parsing (R12 – R2018+, ASCII and binary) with [ezdxf](https://ezdxf.readthedocs.io/).
- Exact polyline bulge arc lengths and areas (shoelace + signed circular segments).
- Block INSERT expansion with scale/rotation, MINSERT arrays, nested blocks and layer-0 inheritance.
- Unit conversion from `$INSUNITS` to mm, cm, m, km, inch, ft, yd.
- Defect crops (≤ 256 px) plus one contact sheet, with estimated Vision token savings vs. viewing the full drawing.
- **Auto-fix (v0.2):** removes zero-length entities and exactly overlapping duplicates, moves modelspace entities off layer `0`, writes `<name>_clean.dxf`, re-opens and re-audits it. The source is never modified.
- **Excel quantity sheet (v0.2):** layer / layer+type / block aggregation with SUMPRODUCT formulas over a detail sheet, plus quantity × unit price = amount columns.
- **HTML QA report (v0.2):** gate result, issue table, embedded defect crops, overview image, quantities and block counts; optional before/after comparison.
- Security guards: local `.dxf` only, path confinement, symlink/UNC/URL blocking, size and entity limits, atomic writes.

## Install

```bash
pip install cad-audit-mcp   # or: uvx cad-audit-mcp
```

MCP client configuration:

```json
{
  "mcpServers": {
    "cad-audit": {
      "command": "uvx",
      "args": ["cad-audit-mcp"],
      "env": { "CAD_AUDIT_ALLOWED_DIRS": "/absolute/path/to/drawings" }
    }
  }
}
```

## MCP tools

| Tool | Purpose |
|---|---|
| `cad_inspect(file_path)` | Version, units, extents, layers, blocks, text/dimension summary |
| `cad_extract_bom(file_path, group_by, unit, include_blocks, include_text_labels, output_format, assume_source_unit)` | Length / area / block quantity takeoff |
| `cad_audit(file_path, output_dir, rules, tolerance, max_crops)` | QA gate with issues, coordinates, fix hints, defect crops |
| `cad_render_preview(file_path, output_path, layers, dpi, bbox)` | PNG/PDF preview |
| `cad_check_credits()` | Local free mode info |
| `dxf_auto_fix(file_path, output_path, output_dir, actions, tolerance, layer0_target, remove_cross_layer_duplicates, dry_run, overwrite)` | v0.2: write a cleaned `*_clean.dxf` copy (zero-length, duplicates, layer-0 misuse) with verification |
| `dxf_to_boq_xlsx(file_path, output_path, output_dir, unit, assume_source_unit, include_blocks, title, overwrite)` | v0.2: Excel 산출근거표 with formulas |
| `dxf_qa_report_html(file_path, output_path, output_dir, tolerance, max_crops, unit, assume_source_unit, language, title, compare_with, overwrite)` | v0.2: self-contained HTML QA report with defect crops |

## CLI

```bash
cad-audit inspect plan.dxf
cad-audit bom plan.dxf --group-by layer --unit m --format markdown
cad-audit audit plan.dxf --output-dir ./audit_out --tolerance 0.001   # exit 0 = gate passed, 1 = failed
cad-audit render plan.dxf preview.png --layers WALL,DOOR --bbox 0,0,100,50
cad-audit credits
cad-audit fix plan.dxf --dry-run                 # preview changes
cad-audit fix plan.dxf                          # writes plan_clean.dxf
cad-audit boq-xlsx plan_clean.dxf --unit m      # writes plan_clean_boq.xlsx
cad-audit qa-report plan_clean.dxf --compare-with plan.dxf   # writes plan_clean_qa_report.html
```

## v0.2 workflow

1. `cad_audit` the drawing to see defects.
2. `dxf_auto_fix` (use `dry_run=true` first) → `<name>_clean.dxf`. Check `verification.passed` and `changes`.
3. `dxf_to_boq_xlsx` on the cleaned copy → quantity sheet. Enter unit prices in the yellow cells of `레이어x유형`.
4. `dxf_qa_report_html` on the cleaned copy with `compare_with=<original>.dxf` → delivery report.

All outputs are new files. If the default output name already exists, a numbered name (`_clean_2.dxf`) is used unless `overwrite=true`. Every result carries `schema_version` and `next_step`; errors carry `error_code`.

Not a programmer? See the Korean guide: [docs/INSTALL.ko.md](docs/INSTALL.ko.md).

## Audit rules

| Rule | Default severity |
|---|---|
| `zero_length_entity` | error |
| `duplicate_entity` | warning |
| `unclosed_polyline` | warning |
| `entities_on_layer_0` | warning |
| `empty_layers` | info |
| `non_zero_z` | warning |
| `dim_text_override` | error (value differs) / info (hard-coded equal, blank, non-numeric) |

`gate_passed` is `false` when any error or warning exists.

## Security

- Only local `.dxf` files are read. URLs, UNC paths, `..` traversal, symlinks/junctions, reserved Windows device names and NTFS alternate data streams are rejected.
- Maximum file size 100 MB; maximum 500,000 DXF objects.
- `CAD_AUDIT_ALLOWED_DIRS` (OS path separator separated) restricts readable/writable folders.
- Output files are written atomically.

## Limitations

- DWG is not supported directly; convert to DXF first.
- Spline/ellipse lengths are flattening approximations.
- Angular dimension text overrides are not checked.
- `dxf_auto_fix` removes only exactly overlapping duplicates of the same entity type; it does not merge partially overlapping collinear lines, does not close polylines, flatten Z or restore dimension text. When identical geometry lies on different layers, one copy per layer is kept (duplicates within each layer are removed) unless `remove_cross_layer_duplicates=true`.
- Modelspace entities on layer `0` are moved to `LAYER0_MOVED` by default (geometry inside block definitions stays on layer `0`, which is correct CAD practice).
- The XLSX uses SUMPRODUCT formulas; Excel, LibreOffice and Google Sheets recalculate them on open.

## License

MIT
