"""CLI interface for cad-audit-mcp."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from . import deliver as D
from . import takeoff as T
from .engine import audit, check_credits, extract_bom, inspect, render_preview
from . import takeoff as T


_TOOL_OF_CMD = {"inspect": "cad_inspect", "bom": "cad_extract_bom", "audit": "cad_audit",
                "render": "cad_render_preview", "credits": "cad_check_credits"}


def _print_json(data: dict[str, Any], tool: str = "legacy") -> None:
    if "schema_version" not in data:
        data = D.finish(data, tool, server_next(tool))
    print(json.dumps(data, ensure_ascii=False, indent=2))


LEGACY_NEXT = {
    "cad_inspect": "If units are unitless, confirm the unit with the user before converting. Then run cad_extract_bom, cad_audit or dxf_auto_fix.",
    "cad_extract_bom": "Check unit_warnings and area_by_type (closed polylines and hatches are summed separately). For an Excel sheet use dxf_to_boq_xlsx.",
    "cad_audit": "If gate_passed is false, review issues; dxf_auto_fix can remove duplicates, zero-length entities and layer-0 misuse, dxf_qa_report_html writes a delivery report.",
    "cad_render_preview": "Use the preview for presentation only; never measure from the image.",
    "cad_check_credits": "Informational only.",
}


def server_next(tool: str) -> str | None:
    return LEGACY_NEXT.get(tool)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="cad-audit",
        description="Deterministic DXF inspection, BOM quantity takeoff, drawing QA audit and preview rendering.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("inspect", help="Inspect units, extents, layers, blocks, text and dimensions")
    p.add_argument("file_path")

    p = sub.add_parser("bom", help="Extract length/area/block quantity takeoff")
    p.add_argument("file_path")
    p.add_argument("--group-by", choices=["layer", "block", "type"], default="layer")
    p.add_argument("--unit", default="auto")
    p.add_argument("--assume-source-unit", default=None)
    p.add_argument("--no-blocks", action="store_true", help="Do not expand block INSERT geometry")
    p.add_argument("--text-labels", action="store_true")
    p.add_argument("--format", choices=["json", "csv", "markdown"], default="json")

    p = sub.add_parser("audit", help="Run the drawing QA gate (exit 0 = passed, 1 = failed/error)")
    p.add_argument("file_path")
    p.add_argument("--output-dir", default=None)
    p.add_argument("--rules", default=None, help="Comma-separated rule names")
    p.add_argument("--tolerance", type=float, default=1e-3)
    p.add_argument("--max-crops", type=int, default=6)

    p = sub.add_parser("render", help="Render a PNG/PDF preview")
    p.add_argument("file_path")
    p.add_argument("output_path")
    p.add_argument("--layers", default=None, help="Comma-separated layer names")
    p.add_argument("--dpi", type=int, default=150)
    p.add_argument("--bbox", default=None, help="xmin,ymin,xmax,ymax")

    sub.add_parser("credits", help="Show local free mode / planned add-ons")

    p = sub.add_parser("inspect-source", help="v0.3: inspect DXF/DWG source, units, integrity, DWG converters")
    p.add_argument("file_path")
    p.add_argument("--converter", default=None, choices=["auto", "oda", "libredwg"])

    p = sub.add_parser("audit-integrity", help="v0.3: defect audit with crops and source integrity")
    p.add_argument("file_path")
    p.add_argument("--output-dir", default=None)
    p.add_argument("--tolerance", type=float, default=1e-3)
    p.add_argument("--max-crops", type=int, default=6)
    p.add_argument("--converter", default=None, choices=["auto", "oda", "libredwg"])

    p = sub.add_parser("propose-map", help="v0.3: layer/block stats and a draft takeoff mapping")
    p.add_argument("file_path")
    p.add_argument("--converter", default=None, choices=["auto", "oda", "libredwg"])

    p = sub.add_parser("measure", help="v0.3: measure quantities from a confirmed mapping JSON")
    p.add_argument("file_path")
    p.add_argument("--mapping", required=True, help="Mapping JSON file")
    p.add_argument("--unit", default="auto")
    p.add_argument("--assume-source-unit", default=None)
    p.add_argument("--keep-duplicates", action="store_true")
    p.add_argument("--accept-duplicates", action="store_true")
    p.add_argument("--duplicate-scope", default="within_item", choices=["within_item", "global"])
    p.add_argument("--tolerance", type=float, default=1e-3)
    p.add_argument("--z-mode", default=None, choices=["project_2d", "true_3d"])
    p.add_argument("--no-proof", action="store_true")
    p.add_argument("--output-dir", default=None)
    p.add_argument("--converter", default=None, choices=["auto", "oda", "libredwg"])

    p = sub.add_parser("proof", help="v0.3: render proof overlay for a takeoff_id")
    p.add_argument("takeoff_id")
    p.add_argument("--output-dir", default=None)
    p.add_argument("--items", default=None, help="Comma-separated item names")

    p = sub.add_parser("clean", help="v0.3: cleaned DXF copy + change log (source never modified)")
    p.add_argument("file_path")
    p.add_argument("--output", default=None)
    p.add_argument("--output-dir", default=None)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--overwrite", action="store_true")
    p.add_argument("--converter", default=None, choices=["auto", "oda", "libredwg"])

    p = sub.add_parser("boq-report", help="v0.3: Excel + HTML takeoff report for a takeoff_id")
    p.add_argument("takeoff_id")
    p.add_argument("--output-dir", default=None)
    p.add_argument("--language", choices=["ko", "en"], default="ko")
    p.add_argument("--overwrite", action="store_true")
    p.add_argument("--allow-unconfirmed", action="store_true")

    p = sub.add_parser("fix", help="Clean a copy: remove zero-length and duplicate entities, move layer-0 entities; writes *_clean.dxf")
    p.add_argument("file_path")
    p.add_argument("--output", default=None)
    p.add_argument("--output-dir", default=None)
    p.add_argument("--actions", default=None, help="Comma-separated: zero_length,duplicates,layer0")
    p.add_argument("--tolerance", type=float, default=1e-3)
    p.add_argument("--layer0-target", default="LAYER0_MOVED")
    p.add_argument("--cross-layer-duplicates", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--overwrite", action="store_true")

    p = sub.add_parser("boq-xlsx", help="Write an Excel quantity sheet (산출근거표) with formulas")
    p.add_argument("file_path")
    p.add_argument("--output", default=None)
    p.add_argument("--output-dir", default=None)
    p.add_argument("--unit", default="auto")
    p.add_argument("--assume-source-unit", default=None)
    p.add_argument("--no-blocks", action="store_true")
    p.add_argument("--title", default=None)
    p.add_argument("--overwrite", action="store_true")

    p = sub.add_parser("qa-report", help="Write a self-contained HTML QA report with defect crops")
    p.add_argument("file_path")
    p.add_argument("--output", default=None)
    p.add_argument("--output-dir", default=None)
    p.add_argument("--tolerance", type=float, default=1e-3)
    p.add_argument("--max-crops", type=int, default=12)
    p.add_argument("--unit", default="auto")
    p.add_argument("--assume-source-unit", default=None)
    p.add_argument("--language", choices=["ko", "en"], default="ko")
    p.add_argument("--title", default=None)
    p.add_argument("--compare-with", default=None)
    p.add_argument("--overwrite", action="store_true")

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Korean Windows consoles (cp949)
    except Exception:
        pass
    args = parser.parse_args(argv)
    tool = _TOOL_OF_CMD.get(args.command, "legacy")
    try:
        if args.command == "inspect":
            res = inspect(args.file_path)
            _print_json(res, tool)
            return 0 if res.get("ok") else 1
        if args.command == "bom":
            res = extract_bom(args.file_path, group_by=args.group_by, unit=args.unit,
                              include_blocks=not args.no_blocks, include_text_labels=args.text_labels,
                              output_format=args.format, assume_source_unit=args.assume_source_unit)
            if res.get("ok") and args.format != "json":
                print(res["formatted"], end="")
            else:
                _print_json(res, tool)
            return 0 if res.get("ok") else 1
        if args.command == "audit":
            rules = [r.strip() for r in args.rules.split(",") if r.strip()] if args.rules else None
            res = audit(args.file_path, output_dir=args.output_dir, rules=rules, tolerance=args.tolerance,
                        max_crops=args.max_crops)
            _print_json(res, tool)
            return 0 if (res.get("ok") and res.get("gate_passed")) else 1
        if args.command == "render":
            layers = [s.strip() for s in args.layers.split(",") if s.strip()] if args.layers else None
            bbox = [float(v) for v in args.bbox.split(",")] if args.bbox else None
            res = render_preview(args.file_path, args.output_path, layers=layers, dpi=args.dpi, bbox=bbox)
            _print_json(res, tool)
            return 0 if res.get("ok") else 1
        if args.command == "fix":
            acts = [a.strip() for a in args.actions.split(",") if a.strip()] if args.actions is not None else None
            res = D.auto_fix(args.file_path, output_path=args.output, output_dir=args.output_dir, actions=acts,
                             tolerance=args.tolerance, layer0_target=args.layer0_target,
                             remove_cross_layer_duplicates=args.cross_layer_duplicates, dry_run=args.dry_run,
                             overwrite=args.overwrite)
            _print_json(res, tool)
            verified = res.get("dry_run") or (res.get("verification") or {}).get("passed", True)
            return 0 if (res.get("ok") and verified) else 1
        if args.command == "boq-xlsx":
            res = D.boq_xlsx(args.file_path, output_path=args.output, output_dir=args.output_dir, unit=args.unit,
                             assume_source_unit=args.assume_source_unit, include_blocks=not args.no_blocks,
                             title=args.title, overwrite=args.overwrite)
            _print_json(res, tool)
            return 0 if res.get("ok") else 1
        if args.command == "qa-report":
            res = D.qa_report_html(args.file_path, output_path=args.output, output_dir=args.output_dir,
                                   tolerance=args.tolerance, max_crops=args.max_crops, unit=args.unit,
                                   assume_source_unit=args.assume_source_unit, language=args.language,
                                   title=args.title, compare_with=args.compare_with, overwrite=args.overwrite)
            _print_json(res, tool)
            return 0 if res.get("ok") else 1
        if args.command == "inspect-source":
            res = T.inspect_source(args.file_path, converter=args.converter)
        elif args.command == "audit-integrity":
            res = T.audit_integrity(args.file_path, output_dir=args.output_dir, tolerance=args.tolerance,
                                    max_crops=args.max_crops, converter=args.converter)
        elif args.command == "propose-map":
            res = T.propose_takeoff_map(args.file_path, converter=args.converter)
        elif args.command == "measure":
            res = T.measure_qto(args.file_path, mapping_path=args.mapping, unit=args.unit,
                                assume_source_unit=args.assume_source_unit, exclude_duplicates=not args.keep_duplicates,
                                accept_duplicates=args.accept_duplicates, duplicate_scope=args.duplicate_scope,
                                tolerance=args.tolerance, z_mode=args.z_mode, proof=not args.no_proof,
                                output_dir=args.output_dir, converter=args.converter)
        elif args.command == "proof":
            items = [x.strip() for x in args.items.split(",") if x.strip()] if args.items else None
            res = T.render_proof_overlay(args.takeoff_id, output_dir=args.output_dir, items=items)
        elif args.command == "clean":
            res = T.auto_clean(args.file_path, output_path=args.output, output_dir=args.output_dir,
                               dry_run=args.dry_run, overwrite=args.overwrite, converter=args.converter)
        elif args.command == "boq-report":
            res = T.export_boq_report(args.takeoff_id, output_dir=args.output_dir, language=args.language,
                                      overwrite=args.overwrite, allow_unconfirmed=args.allow_unconfirmed)
        elif args.command == "credits":
            _print_json(check_credits(), tool)
            return 0
        if args.command in ("inspect-source", "audit-integrity", "propose-map", "measure", "proof", "clean", "boq-report"):
            _print_json(res, tool)
            return 0 if res.get("status") in ("ok", "warning") else 1
    except Exception as exc:
        _print_json({"ok": False, "error": {"code": "CLI_ERROR", "message": str(exc)}}, tool)
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
