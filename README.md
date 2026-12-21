<!-- mcp-name: io.github.voni1004-png/cad-audit-mcp -->
# cad-audit-mcp

[![Indexed on TensorBlock MCP Index](https://mcp-index.tensorblock.co/v1/servers/github-voni1004-png-cad-audit-mcp-b09bb98e/badge.svg)](https://www.tensorblock.co/mcp/servers/github-voni1004-png-cad-audit-mcp-b09bb98e)

[![CAD-Audit MCP on Glama](https://glama.ai/mcp/servers/voni1004-png/cad-audit-mcp/badges/score.svg)](https://glama.ai/mcp/servers/voni1004-png/cad-audit-mcp)

**Stop asking Vision models to squint at CAD drawings.**

`cad-audit-mcp` is a free, open-source Python **MCP server, CLI and Agent Skill** that lets AI agents parse DXF files deterministically: exact geometry, layers, blocks, dimensions and length/area/block quantities (BOM), without image hallucination.

It also works as an automated **drawing QA gate** (`cad_audit`) that catches drafting defects that are hard to see: duplicate overlapping lines, zero-length entities, nearly closed polylines, geometry left on layer `0`, unused layers, `Z ≠ 0` contamination and dimension text overrides. Every issue comes with exact coordinates, a `fix_hint`, and a small defect crop PNG.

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

## Features

- Deterministic DXF parsing (R12 – R2018+, ASCII and binary) with [ezdxf](https://ezdxf.readthedocs.io/).
- Exact polyline bulge arc lengths and areas (shoelace + signed circular segments).
- Block INSERT expansion with scale/rotation, MINSERT arrays, nested blocks and layer-0 inheritance.
- Unit conversion from `$INSUNITS` to mm, cm, m, km, inch, ft, yd.
- Defect crops (≤ 256 px) plus one contact sheet, with estimated Vision token savings vs. viewing the full drawing.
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

## CLI

```bash
cad-audit inspect plan.dxf
cad-audit bom plan.dxf --group-by layer --unit m --format markdown
cad-audit audit plan.dxf --output-dir ./audit_out --tolerance 0.001   # exit 0 = gate passed, 1 = failed
cad-audit render plan.dxf preview.png --layers WALL,DOOR --bbox 0,0,100,50
cad-audit credits
```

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
- Angular dimension text overrides are not checked in v0.1.

## License

MIT
