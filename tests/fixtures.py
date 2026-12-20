"""Synthetic DXF fixtures (generated with ezdxf; no real drawings)."""

from __future__ import annotations

import math
from pathlib import Path

import ezdxf


def build_clean_plan(path: Path, units: int = 6) -> Path:
    doc = ezdxf.new("R2010", setup=True)
    doc.header["$INSUNITS"] = units
    for name, color in (("WALL", 7), ("LANDSCAPE", 3), ("FURNITURE", 5), ("ANNO", 2)):
        doc.layers.add(name, color=color)
    msp = doc.modelspace()
    # 10 x 5 rectangle on WALL
    msp.add_lwpolyline([(0, 0), (10, 0), (10, 5), (0, 5)], close=True, dxfattribs={"layer": "WALL"})
    # circle r=2 at (15, 2.5)
    msp.add_circle((15, 2.5), 2.0, dxfattribs={"layer": "LANDSCAPE"})
    # semicircular bulge polyline: from (0,8) to (4,8) bulge=1 -> half circle radius 2, plus closing? open? closed shape with bulge
    msp.add_lwpolyline([(0, 8, 0, 0, 1.0), (4, 8, 0, 0, 0.0)], close=True, dxfattribs={"layer": "LANDSCAPE"})
    tree = doc.blocks.new("TREE")
    tree.add_circle((0, 0), 0.5)
    tree.add_line((-0.5, 0), (0.5, 0))
    bench = doc.blocks.new("BENCH")
    bench.add_lwpolyline([(0, 0), (1.5, 0), (1.5, 0.5), (0, 0.5)], close=True)
    bench.add_attdef("ID", (0, 0.6), dxfattribs={"height": 0.2})
    for i, (x, y) in enumerate([(2, 2), (4, 2), (6, 2), (8, 2)]):
        msp.add_blockref("TREE", (x, y), dxfattribs={"layer": "LANDSCAPE"})
    for i, (x, y) in enumerate([(3, 4), (7, 4)]):
        ref = msp.add_blockref("BENCH", (x, y), dxfattribs={"layer": "FURNITURE"})
        ref.add_auto_attribs({"ID": f"B{i + 1}"})
    msp.add_text("PLAN", dxfattribs={"layer": "ANNO", "height": 0.5}).set_placement((0, 11))
    d = msp.add_linear_dim(base=(0, -1), p1=(0, 0), p2=(10, 0), dxfattribs={"layer": "ANNO"})
    d.render()
    doc.saveas(str(path))
    return path


def build_broken_plan(path: Path) -> Path:
    doc = ezdxf.new("R2010", setup=True)
    doc.header["$INSUNITS"] = 6
    for name, color in (("WALL", 7), ("ROOM", 4), ("ANNO", 2)):
        doc.layers.add(name, color=color)
    msp = doc.modelspace()
    # proper rectangle
    msp.add_lwpolyline([(0, 0), (10, 0), (10, 5), (0, 5)], close=True, dxfattribs={"layer": "WALL"})
    # duplicate line (same, reversed direction, tiny offset within tolerance)
    msp.add_line((0, 0), (10, 0), dxfattribs={"layer": "WALL"})
    msp.add_line((10, 0.0002), (0, 0), dxfattribs={"layer": "WALL"})
    # zero-length line
    msp.add_line((5, 2), (5, 2), dxfattribs={"layer": "WALL"})
    # nearly closed polyline: 4x3 rectangle, gap 0.02 between end and start
    msp.add_lwpolyline([(12, 0), (16, 0), (16, 3), (12, 3), (12, 0.02)], close=False, dxfattribs={"layer": "ROOM"})
    # entity left on layer 0
    msp.add_circle((20, 2), 1.0, dxfattribs={"layer": "0"})
    # Z != 0 contamination
    msp.add_line((0, 7, 3.5), (10, 7, 3.5), dxfattribs={"layer": "WALL"})
    # dimension with falsified text override: measured 10, text says 12.5
    d = msp.add_linear_dim(base=(0, -1.5), p1=(0, 0), p2=(10, 0), text="12.5", dxfattribs={"layer": "ANNO"})
    d.render()
    doc.saveas(str(path))
    return path
