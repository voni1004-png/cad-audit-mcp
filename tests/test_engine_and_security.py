"""Engine, BOM accuracy, audit detection and security tests for cad-audit-mcp."""

from __future__ import annotations

import math
import os
from pathlib import Path

import ezdxf
import pytest

from cad_audit_mcp import engine as E
from cad_audit_mcp.security import SecurityError, validate_path
from tests.fixtures import build_broken_plan, build_clean_plan


@pytest.fixture()
def clean(tmp_path: Path) -> Path:
    return build_clean_plan(tmp_path / "clean_plan.dxf")


@pytest.fixture()
def broken(tmp_path: Path) -> Path:
    return build_broken_plan(tmp_path / "broken_plan.dxf")


def _group(bom, name):
    return next(g for g in bom["groups"] if g["group"] == name)


def test_inspect_clean(clean):
    r = E.inspect(str(clean))
    assert r["ok"] and r["units"]["name"] == "m" and r["dxf_version"] == "AC1024"
    assert {b["name"]: b["insert_count"] for b in r["blocks"]}["TREE"] == 4
    assert {b["name"]: b["insert_count"] for b in r["blocks"]}["BENCH"] == 2
    assert r["dimensions"]["count"] == 1
    assert any(l["name"] == "WALL" for l in r["layers"])


def test_bom_accuracy_clean(clean):
    bom = E.extract_bom(str(clean))
    wall = _group(bom, "WALL")
    assert abs(wall["area"] - 50.0) / 50.0 < 1e-4
    assert abs(wall["length"] - 30.0) / 30.0 < 1e-4
    land = _group(bom, "LANDSCAPE")
    # circle r=2 area + semicircle-with-diameter bulge shape area pi*2^2/2 + 4 tree circles r=0.5
    expected_area = math.pi * 4 + math.pi * 2 + 4 * math.pi * 0.25
    assert abs(land["area"] - expected_area) / expected_area < 1e-4
    assert abs(land["area_by_type"]["CIRCLE"] - (math.pi * 4 + 4 * math.pi * 0.25)) / (math.pi * 5) < 1e-4
    blocks = {b["block"]: b["count"] for b in bom["blocks"]}
    assert blocks == {"TREE": 4, "BENCH": 2}
    bench = next(b for b in bom["blocks"] if b["block"] == "BENCH")
    assert bench["attributes"]["ID"] == {"B1": 1, "B2": 1}
    # unit conversion m -> mm
    mm = E.extract_bom(str(clean), unit="mm")
    assert abs(_group(mm, "WALL")["area"] - 50e6) / 50e6 < 1e-9
    assert abs(_group(mm, "WALL")["length"] - 30000) < 1e-6
    cm = E.extract_bom(str(clean), unit="cm")
    assert abs(_group(cm, "WALL")["length"] - 3000) < 1e-6


def test_bom_formats_and_grouping(clean):
    for fmt in ("csv", "markdown"):
        r = E.extract_bom(str(clean), output_format=fmt)
        assert r["ok"] and "WALL" in r["formatted"]
    by_block = E.extract_bom(str(clean), group_by="block")
    names = {g["group"] for g in by_block["groups"]}
    assert {"TREE", "BENCH", "(modelspace)"} <= names
    by_type = E.extract_bom(str(clean), group_by="type")
    assert "CIRCLE" in {g["group"] for g in by_type["groups"]}
    assert E.extract_bom(str(clean), group_by="bogus")["ok"] is False


def test_bulge_major_arc_and_closed_flag():
    # closed polyline: square 10x10 with one side replaced by outward semicircle bulge -> 100 + pi*25/2
    pts = [(0, 0, 0), (10, 0, 1.0), (10, 10, 0), (0, 10, 0)]
    m = E.polyline_metrics(pts, True)
    assert abs(m["area"] - (100 + math.pi * 12.5)) < 1e-9
    assert abs(m["length"] - (30 + math.pi * 5)) < 1e-9
    # inward bulge
    m2 = E.polyline_metrics([(0, 0, 0), (10, 0, -1.0), (10, 10, 0), (0, 10, 0)], True)
    assert abs(m2["area"] - (100 - math.pi * 12.5)) < 1e-9
    # clockwise orientation gives same absolute area
    m3 = E.polyline_metrics([(0, 10, 0), (10, 10, 0), (10, 0, -1.0), (0, 0, 0)], True)
    assert abs(m3["area"] - (100 + math.pi * 12.5)) < 1e-9
    # major arc: bulge = tan(270/4) ... bulge  = tan(theta/4); theta=270deg -> bulge=tan(67.5)
    bg = math.tan(math.radians(270 / 4))
    m4 = E.polyline_metrics([(0, 0, bg), (10, 0, 0)], True)
    theta = 1.5 * math.pi
    r = 5 / math.sin(theta / 2) * 1.0
    r = 10 * (1 + bg * bg) / (4 * bg)
    seg = 0.5 * r * r * (theta - math.sin(theta))
    assert abs(m4["area"] - abs(seg)) < 1e-9
    assert abs(m4["length"] - (r * theta + 10)) < 1e-9


def test_block_scale_and_nested(tmp_path):
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    inner = doc.blocks.new("INNER")
    inner.add_lwpolyline([(0, 0), (2, 0), (2, 1), (0, 1)], close=True)  # perimeter 6, area 2
    outer = doc.blocks.new("OUTER")
    outer.add_blockref("INNER", (0, 0))
    outer.add_blockref("INNER", (5, 0))
    msp = doc.modelspace()
    msp.add_blockref("OUTER", (0, 0), dxfattribs={"xscale": 2, "yscale": 2})
    msp.add_blockref("INNER", (20, 0), dxfattribs={"xscale": -3, "yscale": 3})  # mirrored uniform
    p = tmp_path / "blocks.dxf"
    doc.saveas(str(p))
    bom = E.extract_bom(str(p), group_by="block")
    g = {x["group"]: x for x in bom["groups"]}
    assert abs(g["OUTER"]["length"] - 2 * 6 * 2) < 1e-9
    assert abs(g["OUTER"]["area"] - 2 * 2 * 4) < 1e-9
    assert abs(g["INNER"]["length"] - 18) < 1e-9
    assert abs(g["INNER"]["area"] - 18) < 1e-9
    blocks = {b["block"]: b for b in bom["blocks"]}
    assert blocks["OUTER"]["count"] == 1
    assert blocks["INNER"]["count"] == 1 and blocks["INNER"]["nested_total_count"] == 3


def test_audit_clean_passes(clean, tmp_path):
    r = E.audit(str(clean), output_dir=str(tmp_path / "out"))
    assert r["ok"] and r["gate_passed"] is True and r["issues"] == []
    assert r["defect_crops"] == []


def test_audit_broken_detects_all(broken, tmp_path):
    r = E.audit(str(broken), output_dir=str(tmp_path / "out"))
    assert r["ok"] and r["gate_passed"] is False
    rules = {i["rule"] for i in r["issues"] if i["severity"] in ("error", "warning")}
    assert {"duplicate_entity", "zero_length_entity", "unclosed_polyline", "entities_on_layer_0",
            "non_zero_z", "dim_text_override"} <= rules
    assert len(r["defect_crops"]) >= 5
    for c in r["defect_crops"]:
        assert Path(c["path"]).is_file() and max(c["width"], c["height"]) <= 256
    assert Path(r["contact_sheet"]["path"]).is_file()
    assert r["vision_token_savings"]["anthropic"]["savings_pct"] > 0


def test_audit_rules_subset(broken, tmp_path):
    r = E.audit(str(broken), output_dir=str(tmp_path / "o"), rules=["empty_layers"])
    assert r["ok"] and all(i["rule"] == "empty_layers" for i in r["issues"])
    assert E.audit(str(broken), rules=["nope"])["ok"] is False


def test_duplicate_boundary_and_polyline(tmp_path):
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    # anchors straddling hash-cell boundaries
    msp.add_line((0.0009, 0), (4.0009, 0), dxfattribs={"layer": "A"})
    msp.add_line((4.0011, 0), (0.0011, 0), dxfattribs={"layer": "A"})
    msp.add_lwpolyline([(0, 5), (3, 5), (3, 8)], dxfattribs={"layer": "A"})
    msp.add_lwpolyline([(3, 8), (3, 5), (0, 5)], dxfattribs={"layer": "A"})  # reversed duplicate
    msp.add_circle((10, 10), 1, dxfattribs={"layer": "A"})
    msp.add_circle((10.0005, 10), 1, dxfattribs={"layer": "A"})
    msp.add_line((20, 0), (25, 0), dxfattribs={"layer": "A"})  # unique
    doc.layers.add("A")
    p = tmp_path / "dup.dxf"
    doc.saveas(str(p))
    r = E.audit(str(p), output_dir=str(tmp_path / "o"), rules=["duplicate_entity"], max_crops=0)
    dups = [i for i in r["issues"] if i["rule"] == "duplicate_entity"]
    assert sorted(i["type"] for i in dups) == ["CIRCLE", "LINE", "LWPOLYLINE"]


def test_intentionally_open_polyline_not_flagged(tmp_path):
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    doc.layers.add("WALL")
    # open zig-zag (road-like) with small end gap but little turning
    msp.add_lwpolyline([(0, 0), (10, 0.5), (20, 0), (30, 0.5), (0.5, 0.2)], dxfattribs={"layer": "WALL"})
    # U shape open on purpose: gap large relative
    msp.add_lwpolyline([(0, 10), (0, 14), (4, 14), (4, 10)], dxfattribs={"layer": "WALL"})
    p = tmp_path / "open.dxf"
    doc.saveas(str(p))
    r = E.audit(str(p), output_dir=str(tmp_path / "o"), rules=["unclosed_polyline"], max_crops=0)
    assert [i for i in r["issues"] if i["rule"] == "unclosed_polyline"] == []


def test_render_preview(clean, tmp_path):
    out = tmp_path / "preview.png"
    r = E.render_preview(str(clean), str(out), layers=["WALL"], dpi=100)
    assert r["ok"] and out.is_file() and r["width"] > 0
    pdf = tmp_path / "preview.pdf"
    assert E.render_preview(str(clean), str(pdf), bbox=[0, 0, 10, 5])["ok"] and pdf.is_file()
    assert E.render_preview(str(clean), str(tmp_path / "x.jpg"))["ok"] is False


def test_credits():
    r = E.check_credits()
    assert r["ok"] and r["credits_required"] == 0


# ---------------- security ----------------

def test_security_attacks(clean, tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    target = build_clean_plan(outside / "secret.dxf")
    link = allowed / "link.dxf"
    link.symlink_to(target)
    txt = allowed / "notes.txt"
    txt.write_text("hello")
    monkeypatch.setenv("CAD_AUDIT_ALLOWED_DIRS", str(allowed))

    attacks = {
        "traversal": str(allowed / ".." / "outside" / "secret.dxf"),
        "symlink": str(link),
        "url": "https://example.com/plan.dxf",
        "file_url": "file:///etc/passwd.dxf",
        "wrong_ext": str(txt),
        "outside_allowed": str(target),
        "unc": "\\\\server\\share\\plan.dxf",
        "reserved": str(allowed / "NUL.dxf"),
    }
    for name, p in attacks.items():
        r = E.inspect(p)
        assert r["ok"] is False, name
        assert E.audit(p)["ok"] is False, name
        assert E.extract_bom(p)["ok"] is False, name
    # allowed file inside allowed dir works
    ok = build_clean_plan(allowed / "ok.dxf")
    assert E.inspect(str(ok))["ok"] is True


def test_security_dir_symlink_ancestor(tmp_path, monkeypatch):
    real = tmp_path / "real"
    real.mkdir()
    build_clean_plan(real / "a.dxf")
    linkdir = tmp_path / "linkdir"
    linkdir.symlink_to(real, target_is_directory=True)
    monkeypatch.delenv("CAD_AUDIT_ALLOWED_DIRS", raising=False)
    assert E.inspect(str(linkdir / "a.dxf"))["ok"] is False


def test_invalid_dxf(tmp_path):
    p = tmp_path / "bad.dxf"
    p.write_text("this is not a dxf")
    r = E.inspect(str(p))
    assert r["ok"] is False
