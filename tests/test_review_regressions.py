"""Regression tests for issues found in the Gemini R2 review (synthetic drawings only)."""

from __future__ import annotations

import math
from pathlib import Path

import ezdxf

from cad_audit_mcp import engine as E


def _save(doc, p: Path) -> str:
    doc.saveas(str(p))
    return str(p)


def _dups(path, tmp_path):
    r = E.audit(path, output_dir=str(tmp_path / "o"), rules=["duplicate_entity"], max_crops=0)
    assert r["ok"], r
    return [i for i in r["issues"] if i["rule"] == "duplicate_entity"]


def test_reversed_closed_bulge_polyline_duplicate(tmp_path):
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0, 0, 0, 0.5), (10, 0, 0, 0, 0), (10, 5, 0, 0, 0), (0, 5, 0, 0, 0)], close=True, format="xyseb")
    # reversed: vertices reversed; bulge of reversed segment i = -bulge of original segment that ends there
    msp.add_lwpolyline([(0, 5, 0, 0, 0), (10, 5, 0, 0, 0), (10, 0, 0, 0, -0.5), (0, 0, 0, 0, 0)], close=True, format="xyseb")
    assert len(_dups(_save(doc, tmp_path / "rev.dxf"), tmp_path)) == 1


def test_complementary_arcs_not_duplicates(tmp_path):
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    msp.add_arc((0, 0), 5, 0, 180)
    msp.add_arc((0, 0), 5, 180, 360)
    assert _dups(_save(doc, tmp_path / "arcs.dxf"), tmp_path) == []
    doc2 = ezdxf.new("R2010")
    doc2.modelspace().add_arc((0, 0), 5, 0, 180)
    doc2.modelspace().add_arc((0, 0), 5, 0, 180)
    assert len(_dups(_save(doc2, tmp_path / "arcs2.dxf"), tmp_path)) == 1


def test_mirrored_extrusion_polyline_location(tmp_path):
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    # extrusion (0,0,-1) mirrors X: OCS x=10..14 appears at WCS x=-14..-10
    msp.add_lwpolyline([(10, 0), (14, 0), (14, 3), (10, 3), (10, 0.02)], dxfattribs={"extrusion": (0, 0, -1), "layer": "ROOM"})
    doc.layers.add("ROOM")
    p = _save(doc, tmp_path / "mirror.dxf")
    r = E.audit(p, output_dir=str(tmp_path / "o"), rules=["unclosed_polyline"], max_crops=0)
    iss = [i for i in r["issues"] if i["rule"] == "unclosed_polyline"]
    assert len(iss) == 1
    assert iss[0]["location"][0] < 0


def test_hatch_hole_same_orientation(tmp_path):
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    h = msp.add_hatch()
    h.paths.add_polyline_path([(0, 0), (10, 0), (10, 10), (0, 10)], is_closed=True)
    h.paths.add_polyline_path([(2, 2), (4, 2), (4, 4), (2, 4)], is_closed=True)  # same CCW orientation
    h2 = msp.add_hatch()
    h2.paths.add_polyline_path([(20, 0), (30, 0), (30, 10), (20, 10)], is_closed=True)
    h2.paths.add_polyline_path([(22, 2), (22, 4), (24, 4), (24, 2)], is_closed=True)  # opposite orientation
    assert abs(E.entity_measure(h)["area"] - 96.0) < 1e-6
    assert abs(E.entity_measure(h2)["area"] - 96.0) < 1e-6


def test_large_coordinates_precision():
    ox, oy = 500000.0, 4000000.0
    pts = [(ox, oy, 0), (ox + 10, oy, 0), (ox + 10, oy + 5, 0), (ox, oy + 5, 0)]
    assert abs(E.polyline_metrics(pts, True)["area"] - 50.0) < 1e-6
    # geometrically closed without flag (last vertex == first)
    pts2 = pts + [(ox, oy, 0)]
    assert abs(E.polyline_metrics(pts2, False)["area"] - 50.0) < 1e-6


def test_default_output_dir_symlink_blocked(tmp_path):
    drawings = tmp_path / "d"
    drawings.mkdir()
    p = drawings / "a.dxf"
    doc = ezdxf.new("R2010")
    doc.modelspace().add_line((1, 1), (1, 1))
    doc.saveas(str(p))
    victim = tmp_path / "victim"
    victim.mkdir()
    (drawings / "cad_audit_output").symlink_to(victim, target_is_directory=True)
    r = E.audit(str(p))
    assert r["ok"] is False and r["error"]["code"] == "SYMLINK_FORBIDDEN"
    assert list(victim.iterdir()) == []


def test_clean_audit_creates_no_output_dir(tmp_path):
    p = tmp_path / "c.dxf"
    doc = ezdxf.new("R2010")
    doc.layers.add("WALL"); doc.modelspace().add_line((0, 0), (5, 0), dxfattribs={"layer": "WALL"})
    doc.saveas(str(p))
    r = E.audit(str(p))
    assert r["ok"] and r["gate_passed"]
    assert not (tmp_path / "cad_audit_output").exists()
    assert r["vision_token_savings"]["anthropic"]["full_drawing_tokens"] > 0


def test_minsert_bomb_blocked(tmp_path):
    doc = ezdxf.new("R2010")
    b = doc.blocks.new("B")
    b.add_line((0, 0), (1, 0))
    m = doc.modelspace().add_blockref("B", (0, 0))
    m.dxf.row_count = 100000
    m.dxf.column_count = 100000
    p = _save(doc, tmp_path / "bomb.dxf")
    r = E.extract_bom(p)
    assert r["ok"] is False and r["error"]["code"] == "EXPANSION_LIMIT"


def test_dimension_stacked_tolerance_and_prefix(tmp_path):
    doc = ezdxf.new("R2010", setup=True)
    msp = doc.modelspace()
    d1 = msp.add_linear_dim(base=(0, 2), p1=(0, 0), p2=(10, 0), text="9999\\S+0.1^-0.1;")
    d1.render()
    d2 = msp.add_linear_dim(base=(0, 4), p1=(0, 0), p2=(10, 0), text="2x <>")
    d2.render()
    d3 = msp.add_linear_dim(base=(0, 6), p1=(0, 0), p2=(10, 0), text="10.00")
    d3.render()
    p = _save(doc, tmp_path / "dims.dxf")
    r = E.audit(p, output_dir=str(tmp_path / "o"), rules=["dim_text_override"], max_crops=0)
    errs = [i for i in r["issues"] if i["severity"] == "error"]
    assert len(errs) == 1 and errs[0]["handle"] == d1.dimension.dxf.handle


def test_nearly_closed_triangle(tmp_path):
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    doc.layers.add("ROOM")
    # triangle, last vertex stops 0.02 short of start
    doc.modelspace().add_lwpolyline([(0, 0), (4, 0), (2, 3), (0.012, 0.016)], dxfattribs={"layer": "ROOM"})
    p = _save(doc, tmp_path / "tri.dxf")
    r = E.audit(p, output_dir=str(tmp_path / "o"), rules=["unclosed_polyline"], max_crops=0)
    assert len([i for i in r["issues"] if i["rule"] == "unclosed_polyline"]) == 1
