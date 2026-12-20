"""CLI interface for cad-audit-mcp."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .engine import audit, check_credits, extract_bom, inspect, render_preview


def _print_json(data: dict[str, Any]) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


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

    args = parser.parse_args(argv)
    try:
        if args.command == "inspect":
            res = inspect(args.file_path)
            _print_json(res)
            return 0 if res.get("ok") else 1
        if args.command == "bom":
            res = extract_bom(args.file_path, group_by=args.group_by, unit=args.unit,
                              include_blocks=not args.no_blocks, include_text_labels=args.text_labels,
                              output_format=args.format, assume_source_unit=args.assume_source_unit)
            if res.get("ok") and args.format != "json":
                print(res["formatted"], end="")
            else:
                _print_json(res)
            return 0 if res.get("ok") else 1
        if args.command == "audit":
            rules = [r.strip() for r in args.rules.split(",") if r.strip()] if args.rules else None
            res = audit(args.file_path, output_dir=args.output_dir, rules=rules, tolerance=args.tolerance,
                        max_crops=args.max_crops)
            _print_json(res)
            return 0 if (res.get("ok") and res.get("gate_passed")) else 1
        if args.command == "render":
            layers = [s.strip() for s in args.layers.split(",") if s.strip()] if args.layers else None
            bbox = [float(v) for v in args.bbox.split(",")] if args.bbox else None
            res = render_preview(args.file_path, args.output_path, layers=layers, dpi=args.dpi, bbox=bbox)
            _print_json(res)
            return 0 if res.get("ok") else 1
        if args.command == "credits":
            _print_json(check_credits())
            return 0
    except Exception as exc:
        _print_json({"ok": False, "error": {"code": "CLI_ERROR", "message": str(exc)}})
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
