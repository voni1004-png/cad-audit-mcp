"""v0.3 workflow tests with ground-truth quantities (synthetic drawings only)."""

from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import subprocess
import sys
from pathlib import Path

import ezdxf
import pytest

from cad_audit_mcp import takeoff as T
from cad_audit_mcp import source as S


@pytest.fixture(autouse=True)
def _cache(tmp_path, monkeypatch):
    monkeypatch.setenv("CAD_AUDIT_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.delenv("CAD_AUDIT_ODA_CONVERTER", raising=False)
    monkeypatch.delenv("CAD_AUDIT_DWG2DXF", raising=False)


def messy(path: Path, units: int = 6) -> Path:
    """Known quantities:
    FENCE: lines of 10 + 5, plus an exact duplicate of the 10 line -> 15
    CURB: open polyline with bulge=1 from (0,20) to (10,20): half circle r=5 -> length 5*pi
    PAVE: closed 4x3 rectangle -> area 12; hatch 2x2 with 1x1 hole -> area 3
    TREE block scaled 2 and rotated 30 deg, 3 inserts; block has circle r=0.5 and line length 1
    """
    doc = ezdxf.new("R2010", setup=True)
    doc.header["$INSUNITS"] = units
    for n in ("FENCE", "CURB", "PAVE", "PLANT"):
        doc.layers.add(n)
    msp = doc.modelspace()
    msp.add_line((0, 0), (10, 0), dxfattribs={"layer": "FENCE"})
    msp.add_line((10, 0), (0, 0), dxfattribs={"layer": "FENCE"})  # duplicate reversed
    msp.add_line((10, 0), (10, 5), dxfattribs={"layer": "FENCE"})
    msp.add_lwpolyline([(0, 20, 0, 0, 1.0), (10, 20, 0, 0, 0)], dxfattribs={"layer": "CURB"})
    msp.add_lwpolyline([(0, 30), (4, 30), (4, 33), (0, 33)], close=True, dxfattribs={"layer": "PAVE"})
    h = msp.add_hatch(dxfattribs={"layer": "PAVE"})
    h.paths.add_polyline_path([(10, 30), (12, 30), (12, 32), (10, 32)], is_closed=True)
    h.paths.add_polyline_path([(10.5, 30.5), (11.5, 30.5), (11.5, 31.5), (10.5, 31.5)], is_closed=True, flags=0)
    tree = doc.blocks.new("TREE")
    tree.add_circle((0, 0), 0.5)
    tree.add_line((-0.5, 0), (0.5, 0))
    for x in (2, 5, 8):
        msp.add_blockref("TREE", (x, 2), dxfattribs={"layer": "PLANT", "xscale": 2, "yscale": 2, "rotation": 30})
    doc.saveas(str(path))
    return path


MAP = {"items": [
    {"item": "fence", "measure": "length", "layers": ["FENCE"]},
    {"item": "curb", "measure": "length", "layers": ["CURB"]},
    {"item": "pave", "measure": "area", "layers": ["PAVE"]},
    {"item": "trees", "measure": "count", "blocks": ["TREE"]},
]}


def q(res, name):
    items = res.get("items") or res.get("provisional_items")
    return next(i["quantity"] for i in items if i["item"] == name)


def test_ground_truth_quantities(tmp_path):
    p = messy(tmp_path / "m.dxf")
    r = T.measure_qto(str(p), mapping=MAP, output_dir=str(tmp_path / "o"))
    # pave mixes a closed polyline and a separate hatch: flagged, not silently ok
    assert r["status"] == "warning", r
    assert [w["code"] for w in r["warnings"]] == ["AREA_HATCH_AND_BOUNDARY"]
    assert r["ok"] is False
    assert q(r, "fence") == pytest.approx(15.0)
    assert q(r, "curb") == pytest.approx(5 * math.pi, abs=1e-4)
    assert q(r, "pave") == pytest.approx(15.0, abs=1e-3)
    assert q(r, "trees") == 3
    assert r["duplicates"]["excluded_entities"] == 1
    assert r["duplicates"]["excluded_length"] == pytest.approx(10.0)
    assert Path(r["proof_image"]).is_file()
    assert r["schema_version"] == "2.0"


def test_duplicates_kept_requires_confirmation_and_hides_final_numbers(tmp_path):
    p = messy(tmp_path / "m.dxf")
    r = T.measure_qto(str(p), mapping=MAP, exclude_duplicates=False, proof=False)
    assert r["status"] == "needs_confirmation" and r["ok"] is False
    assert "items" not in r and "totals" not in r
    assert q(r, "fence") == pytest.approx(25.0)
    assert any(c["code"] == "DUPLICATES_INCLUDED" for c in r["confirmation_required"])
    r2 = T.measure_qto(str(p), mapping=MAP, exclude_duplicates=False, accept_duplicates=True, proof=False)
    assert r2["status"] == "warning"
    assert q(r2, "fence") == pytest.approx(25.0)


def test_unitless_needs_confirmation_then_converts(tmp_path):
    p = messy(tmp_path / "u.dxf", units=0)
    r = T.measure_qto(str(p), mapping=MAP, proof=False)
    assert r["status"] == "needs_confirmation"
    assert any(c["code"] == "UNIT_UNSET" for c in r["confirmation_required"])
    ins = T.inspect_source(str(p))
    assert ins["status"] == "warning"  # exploration is not blocked
    r2 = T.measure_qto(str(p), mapping=MAP, unit="m", assume_source_unit="mm", proof=False)
    assert r2["status"] == "warning"
    assert q(r2, "fence") == pytest.approx(0.015)
    assert q(r2, "pave") == pytest.approx(15e-6, rel=1e-3)


def test_block_scale_rotation_ground_truth(tmp_path):
    p = messy(tmp_path / "m.dxf")
    mp = {"items": [{"item": "tree_lines", "measure": "length", "layers": ["PLANT"]}]}
    r = T.measure_qto(str(p), mapping=mp, proof=False)
    # each tree: circle circumference 2*pi*0.5*scale2 = 2*pi, line 1*scale2 = 2
    assert q(r, "tree_lines") == pytest.approx(3 * (2 * math.pi + 2), abs=1e-4)


def test_cross_type_duplicate_line_vs_polyline(tmp_path):
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    msp = doc.modelspace()
    msp.add_line((0, 0), (7, 0), dxfattribs={"layer": "L"})
    msp.add_lwpolyline([(7, 0), (0, 0)], dxfattribs={"layer": "L"})
    p = tmp_path / "x.dxf"
    doc.saveas(str(p))
    r = T.measure_qto(str(p), mapping={"items": [{"item": "l", "measure": "length", "layers": ["L"]}]}, proof=False)
    assert q(r, "l") == pytest.approx(7.0)
    assert r["duplicates"]["excluded_entities"] == 1


def test_partial_overlap_warns(tmp_path):
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    msp = doc.modelspace()
    msp.add_line((0, 0), (10, 0), dxfattribs={"layer": "L"})
    msp.add_line((5, 0), (15, 0), dxfattribs={"layer": "L"})
    p = tmp_path / "p.dxf"
    doc.saveas(str(p))
    r = T.measure_qto(str(p), mapping={"items": [{"item": "l", "measure": "length", "layers": ["L"]}]}, proof=False)
    assert r["status"] == "warning" and r["ok"] is False
    assert any(w["code"] == "PARTIAL_OVERLAP" for w in r["warnings"])


def test_nonzero_z_requires_mode(tmp_path):
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    doc.modelspace().add_line((0, 0, 0), (3, 4, 12), dxfattribs={"layer": "L"})
    p = tmp_path / "z.dxf"
    doc.saveas(str(p))
    mp = {"items": [{"item": "l", "measure": "length", "layers": ["L"]}]}
    r = T.measure_qto(str(p), mapping=mp, proof=False)
    assert r["status"] == "needs_confirmation"
    assert any(c["code"] == "NON_ZERO_Z" for c in r["confirmation_required"])
    r2 = T.measure_qto(str(p), mapping=mp, proof=False, z_mode="project_2d")
    assert q(r2, "l") == pytest.approx(5.0)
    r3 = T.measure_qto(str(p), mapping=mp, proof=False, z_mode="true_3d")
    assert q(r3, "l") == pytest.approx(13.0)


def test_unmapped_and_overlap_and_open_area(tmp_path):
    p = messy(tmp_path / "m.dxf")
    mp = {"items": [{"item": "fence", "measure": "length", "layers": ["FENCE"]},
                    {"item": "fence2", "measure": "length", "layers": ["fen*"]},
                    {"item": "curb_area", "measure": "area", "layers": ["CURB"]}]}
    r = T.measure_qto(str(p), mapping=mp, proof=False)
    codes = {w["code"] for w in r["warnings"]}
    assert "ITEM_OVERLAP" in codes and "UNMAPPED_ENTITIES" in codes and "OPEN_POLYLINE_NO_AREA" in codes
    assert q(r, "fence2") == 0
    assert q(r, "curb_area") == 0


def test_invalid_mapping_errors(tmp_path):
    p = messy(tmp_path / "m.dxf")
    r = T.measure_qto(str(p), mapping=None, proof=False)
    assert r["status"] == "error" and r["error_code"] == "MAPPING_REQUIRED"
    r = T.measure_qto(str(p), mapping={"items": [{"item": "a", "measure": "area", "types": ["LINE"]}]}, proof=False)
    assert r["error_code"] == "INVALID_MAPPING"


def test_proposal_lists_layers_and_blocks(tmp_path):
    p = messy(tmp_path / "m.dxf")
    r = T.propose_takeoff_map(str(p))
    assert {l["layer"] for l in r["layers"]} >= {"FENCE", "CURB", "PAVE", "PLANT"}
    assert next(b for b in r["blocks"] if b["block"] == "TREE")["count"] == 3
    assert any(i["measure"] == "count" for i in r["draft_mapping"]["items"])


def test_report_formulas_and_images(tmp_path):
    p = messy(tmp_path / "m.dxf")
    m = T.measure_qto(str(p), mapping=MAP, output_dir=str(tmp_path / "o"))
    rep = T.export_boq_report(m["takeoff_id"], output_dir=str(tmp_path / "rep"))
    assert rep["status"] == "warning"
    assert rep["embedded_images"] >= 1
    from openpyxl import load_workbook
    wb = load_workbook(rep["xlsx_path"])
    ws = wb["물량표"]
    formulas = [c.value for row in ws.iter_rows() for c in row if isinstance(c.value, str) and c.value.startswith("=SUMIF")]
    assert len(formulas) == 3
    html = Path(rep["html_path"]).read_text(encoding="utf-8")
    assert "data:image/png;base64" in html
    soffice = shutil.which("soffice")
    if soffice:
        out = tmp_path / "recalc"
        subprocess.run([soffice, "--headless", "--convert-to", "xlsx", "--outdir", str(out), rep["xlsx_path"]],
                       check=True, capture_output=True, timeout=180)
        wb2 = load_workbook(next(out.glob("*.xlsx")), data_only=True)
        vals = [c.value for row in wb2["물량표"].iter_rows() for c in row if isinstance(c.value, (int, float))]
        assert any(abs(v - (15.0 + 5 * math.pi)) < 1e-3 for v in vals), vals
        assert any(abs(v - 15.0) < 1e-3 for v in vals)
        assert 3 in vals


def test_unconfirmed_report_blocked(tmp_path):
    p = messy(tmp_path / "u.dxf", units=0)
    m = T.measure_qto(str(p), mapping=MAP, proof=False)
    rep = T.export_boq_report(m["takeoff_id"], output_dir=str(tmp_path / "rep"))
    assert rep["status"] == "needs_confirmation" and "xlsx_path" not in rep
    rep2 = T.export_boq_report(m["takeoff_id"], output_dir=str(tmp_path / "rep"), allow_unconfirmed=True)
    assert rep2["unconfirmed"] is True and Path(rep2["xlsx_path"]).is_file()


def test_stale_takeoff(tmp_path):
    p = messy(tmp_path / "m.dxf")
    m = T.measure_qto(str(p), mapping=MAP, proof=False)
    doc = ezdxf.readfile(str(p))
    doc.modelspace().add_line((0, 50), (1, 50))
    doc.saveas(str(p))
    r = T.render_proof_overlay(m["takeoff_id"])
    assert r["error_code"] == "TAKEOFF_STALE"


def test_auto_clean_never_overwrites_source(tmp_path):
    p = messy(tmp_path / "m.dxf")
    before = S.sha256_file(p)
    r = T.auto_clean(str(p))
    assert r["source_unchanged"] is True and S.sha256_file(p) == before
    assert Path(r["output_path"]).is_file() and Path(r["change_log_path"]).is_file()
    assert r["verification"]["passed"]
    bad = T.auto_clean(str(p), output_path=str(p))
    assert bad["error_code"] == "WOULD_OVERWRITE_SOURCE"


def test_dwg_without_converter_is_clear_error(tmp_path, monkeypatch):
    dwg = tmp_path / "a.dwg"
    dwg.write_bytes(b"AC1032" + b"\0" * 100)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    r = T.inspect_source(str(dwg))
    assert r["status"] == "error" and r["error_code"] == "DWG_CONVERTER_NOT_FOUND"
    assert "ODA" in r["next_step"] and "DXF" in r["next_step"]


def _dwg2dxf():
    return os.environ.get("TEST_DWG2DXF") or shutil.which("dwg2dxf")


@pytest.mark.skipif(not (shutil.which("dxf2dwg")), reason="LibreDWG dxf2dwg not installed")
def test_dwg_roundtrip_with_libredwg(tmp_path, monkeypatch):
    p = messy(tmp_path / "m.dxf")
    dwg = tmp_path / "m.dwg"
    subprocess.run([shutil.which("dxf2dwg"), "-y", "-o", str(dwg), str(p)], check=True, capture_output=True)
    assert dwg.read_bytes()[:2] == b"AC"
    r = T.inspect_source(str(dwg))
    assert r["source"]["format"] == "dwg"
    assert r["source"]["conversion"]["converter"] == "libredwg"
    assert r["status"] == "warning"
    assert any(w["code"] == "LIBREDWG_LOW_CONFIDENCE" for w in r["warnings"])
    m = T.measure_qto(str(dwg), mapping=MAP, proof=False)
    assert q(m, "fence") == pytest.approx(15.0)
    assert q(m, "curb") == pytest.approx(5 * math.pi, abs=1e-3)
    assert q(m, "pave") == pytest.approx(15.0, abs=1e-2)
    assert q(m, "trees") == 3
    again = T.inspect_source(str(dwg))
    assert again["source"]["conversion"]["from_cache"] is True
    # cache is not written next to the source
    assert not (tmp_path / "cad_audit_output").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="stub converter is a POSIX shell script")
def test_fake_oda_staging_single_file(tmp_path, monkeypatch):
    """A stub ODA executable checks that only the one staged file is offered for conversion."""
    p = messy(tmp_path / "m.dxf")
    stub = tmp_path / "ODAFileConverter"
    stub.write_text(
        "#!/bin/sh\n"
        f"n=$(/bin/ls \"$1\" | /usr/bin/wc -l)\n"
        "echo $n > " + str(tmp_path / "count.txt") + "\n"
        f"/bin/cp '{p}' \"$2/source.dxf\"\n",
        encoding="utf-8")
    stub.chmod(0o755)
    dwg = tmp_path / "m.dwg"
    dwg.write_bytes(b"AC1032" + b"\0" * 64)
    (tmp_path / "other.dwg").write_bytes(b"AC1032")
    monkeypatch.setenv("CAD_AUDIT_ODA_CONVERTER", str(stub))
    monkeypatch.setenv("PATH", str(tmp_path / "none"))
    r = T.inspect_source(str(dwg))
    assert r["source"]["conversion"]["converter"] == "oda", r
    assert r["status"] == "ok"
    assert (tmp_path / "count.txt").read_text().strip() == "1"


def test_dxf_named_dwg_detected(tmp_path):
    p = messy(tmp_path / "m.dxf")
    fake = tmp_path / "renamed.dwg"
    fake.write_bytes(p.read_bytes())
    r = T.inspect_source(str(fake))
    assert r["source"]["format"] == "dxf"
    assert any(w["code"] == "EXTENSION_MISMATCH" for w in r["warnings"])


def test_mcp_default_toolset_and_legacy_switch():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def names(env):
        params = StdioServerParameters(command=sys.executable, args=["-m", "cad_audit_mcp"], env=env)
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                return {t.name for t in (await s.list_tools()).tools}

    base = dict(os.environ)
    base.pop("CAD_AUDIT_TOOLSET", None)
    v3 = asyncio.run(names(base))
    assert v3 == {"cad_inspect_source", "cad_audit_integrity", "cad_propose_takeoff_map", "cad_measure_qto",
                  "cad_render_proof_overlay", "cad_auto_clean", "cad_export_boq_report"}
    all_ = asyncio.run(names({**base, "CAD_AUDIT_TOOLSET": "all"}))
    assert len(all_) == 15 and "cad_inspect" in all_


def test_zero_match_item_does_not_crash_and_units_are_right(tmp_path):
    p = messy(tmp_path / "m.dxf")
    mp = {"items": [{"item": "none", "measure": "area", "layers": ["NOPE"]},
                    {"item": "fence", "measure": "length", "layers": ["FENCE"]},
                    {"item": "none2", "measure": "area", "layers": ["NOPE2"]}]}
    r = T.measure_qto(str(p), mapping=mp, proof=False)
    assert r["status"] != "error", r
    items = {i["item"]: i for i in r["items"]}
    assert items["none"]["unit"] == "m^2" and items["none2"]["unit"] == "m^2"
    assert items["fence"]["unit"] == "m"


def test_korean_item_crops_do_not_overwrite(tmp_path):
    p = messy(tmp_path / "m.dxf")
    mp = {"items": [{"item": "울타리", "measure": "length", "layers": ["FENCE"]},
                    {"item": "경계석", "measure": "length", "layers": ["CURB"]},
                    {"item": "포장", "measure": "area", "layers": ["PAVE"], "types": ["HATCH"]}]}
    r = T.measure_qto(str(p), mapping=mp, output_dir=str(tmp_path / "o"))
    crops = [c["path"] for c in r["proof_item_crops"]]
    assert len(crops) == 3 and len(set(crops)) == 3


def test_assume_source_unit_overrides_wrong_declared_unit(tmp_path):
    p = messy(tmp_path / "m.dxf")  # declared metres, pretend it was drawn in mm
    r = T.measure_qto(str(p), mapping={"items": [{"item": "f", "measure": "length", "layers": ["FENCE"]}]},
                      unit="m", assume_source_unit="mm", proof=False)
    assert q(r, "f") == pytest.approx(0.015)
    assert r["units"]["source_unit"] == "mm"


def test_hatch_only_area_is_ok(tmp_path):
    p = messy(tmp_path / "m.dxf")
    r = T.measure_qto(str(p), mapping={"items": [{"item": "h", "measure": "area", "layers": ["PAVE"], "types": ["HATCH"]}]},
                      proof=False)
    assert [w["code"] for w in r["warnings"]] == ["UNMAPPED_ENTITIES"]
    assert q(r, "h") == pytest.approx(3.0, abs=1e-3)


def test_mirrored_blocks_are_not_duplicates(tmp_path):
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    b = doc.blocks.new("DOOR")
    b.add_line((0, 0), (1, 0))
    msp = doc.modelspace()
    msp.add_blockref("DOOR", (5, 5), dxfattribs={"xscale": 1, "yscale": 1})
    msp.add_blockref("DOOR", (5, 5), dxfattribs={"xscale": -1, "yscale": 1})
    p = tmp_path / "mirror.dxf"
    doc.saveas(str(p))
    r = T.measure_qto(str(p), mapping={"items": [{"item": "doors", "measure": "count", "blocks": ["DOOR"]}]}, proof=False)
    assert q(r, "doors") == 2
    assert r["duplicates"]["excluded_block_inserts"] == 0


def test_dwg_auto_clean_output_named_after_source(tmp_path):
    if not shutil.which("dxf2dwg"):
        pytest.skip("LibreDWG dxf2dwg not installed")
    p = messy(tmp_path / "m.dxf")
    dwg = tmp_path / "site.dwg"
    subprocess.run([shutil.which("dxf2dwg"), "-y", "-o", str(dwg), str(p)], check=True, capture_output=True)
    before = S.sha256_file(dwg)
    r = T.auto_clean(str(dwg))
    assert r.get("status") != "error", r
    assert Path(r["output_path"]).name.startswith("site_clean")
    assert Path(r["change_log_path"]).is_file()
    assert S.sha256_file(dwg) == before
