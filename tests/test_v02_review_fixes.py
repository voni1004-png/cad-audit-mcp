"""Regression tests for issues found in the Gemini review round 1 of v0.2.0."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import ezdxf
import pytest
from openpyxl import load_workbook

from cad_audit_mcp import deliver as D
from cad_audit_mcp import engine as E
from tests.fixtures import build_broken_plan, build_clean_plan
from tests.test_v02_deliverables import _recalc, build_fix_fixture


def _msp(p):
    return list(ezdxf.readfile(str(p)).modelspace())


# ---- BLOCKER 1: allowed dirs + report scratch dir -------------------------------------------

def test_all_new_tools_succeed_inside_allowed_dirs(tmp_path: Path, monkeypatch):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    src = build_broken_plan(allowed / "broken_plan.dxf")
    monkeypatch.setenv("CAD_AUDIT_ALLOWED_DIRS", str(allowed))
    fx = D.auto_fix(str(src))
    assert fx["ok"], fx
    bq = D.boq_xlsx(fx["output_path"])
    assert bq["ok"], bq
    rp = D.qa_report_html(fx["output_path"], compare_with=str(src))
    assert rp["ok"], rp
    assert rp["defect_crops_embedded"] == 3
    assert not list(allowed.glob(".cadqa_*")), "scratch dir must be removed"


# ---- BLOCKER 2: tolerance is honoured by internal audits ------------------------------------

def test_autofix_internal_audits_use_given_tolerance(tmp_path: Path):
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4  # mm
    msp = doc.modelspace()
    msp.add_line((0, 0), (1000, 0))
    msp.add_line((0, 0.3), (1000, 0.3))  # parallel copy 0.3 mm away: duplicate only if tol >= 0.3
    msp.add_line((0, 500), (0.2, 500))  # length 0.2: zero-length only if tol >= 0.2
    src = tmp_path / "tol.dxf"
    doc.saveas(str(src))

    loose = D.auto_fix(str(src), tolerance=0.5, dry_run=True)
    assert loose["issues_before"]["by_rule"].get("duplicate_entity") == 1
    assert loose["issues_before"]["by_rule"].get("zero_length_entity") == 1
    strict = D.auto_fix(str(src), tolerance=0.00001, dry_run=True)
    assert strict["issues_before"]["by_rule"].get("duplicate_entity", 0) == 0
    assert strict["issues_before"]["by_rule"].get("zero_length_entity", 0) == 0

    fixed = D.auto_fix(str(src), tolerance=0.5)
    assert fixed["summary"]["removed_duplicates"] == 1
    assert fixed["summary"]["removed_zero_length"] == 1
    assert fixed["verification"]["passed"] is True, fixed["verification"]
    assert fixed["issues_after"]["by_rule"].get("duplicate_entity", 0) == 0

    rep = D.qa_report_html(str(src), tolerance=0.5)
    direct = E.audit(str(src), tolerance=0.5, max_crops=0)
    assert rep["summary"] == direct["summary"]
    cmp_rep = D.qa_report_html(fixed["output_path"], tolerance=0.5, compare_with=str(src))
    assert cmp_rep["compare_summary"] == direct["summary"]
    bad = D.qa_report_html(str(src), tolerance=-1)
    assert bad["ok"] is False and bad["error_code"] == "INVALID_ARGUMENT"
    bad2 = D.qa_report_html(str(src), max_crops=99)
    assert bad2["ok"] is False and bad2["error_code"] == "INVALID_ARGUMENT"


# ---- MAJOR 1: mixed-layer clusters and layer-0 / target collisions --------------------------

def test_mixed_layer_cluster_removes_same_layer_duplicates(tmp_path: Path):
    doc = ezdxf.new("R2010")
    doc.layers.add("WALL")
    doc.layers.add("DOOR")
    msp = doc.modelspace()
    for lay in ("WALL", "WALL", "DOOR"):
        msp.add_line((0, 0), (10, 0), dxfattribs={"layer": lay})
    src = tmp_path / "mixed.dxf"
    doc.saveas(str(src))
    res = D.auto_fix(str(src))
    assert res["summary"]["removed_duplicates"] == 1
    left = sorted(e.dxf.layer for e in _msp(res["output_path"]) if e.dxftype() == "LINE")
    assert left == ["DOOR", "WALL"]
    assert res["summary"]["cross_layer_duplicate_groups_skipped"] == 1
    assert res["verification"]["passed"] is True


def test_layer0_moved_onto_existing_target_copy_is_deduplicated(tmp_path: Path):
    doc = ezdxf.new("R2010")
    doc.layers.add("LAYER0_MOVED")
    msp = doc.modelspace()
    msp.add_line((0, 0), (10, 0), dxfattribs={"layer": "0"})
    msp.add_line((0, 0), (10, 0), dxfattribs={"layer": "LAYER0_MOVED"})
    src = tmp_path / "l0.dxf"
    doc.saveas(str(src))
    res = D.auto_fix(str(src))
    ents = _msp(res["output_path"])
    assert len(ents) == 1 and ents[0].dxf.layer == "LAYER0_MOVED"
    assert res["summary"]["moved_from_layer_0"] == 1
    assert res["summary"]["removed_duplicates"] == 1
    assert res["verification"]["passed"] is True
    assert E.audit(res["output_path"], max_crops=0)["summary"]["by_rule"].get("duplicate_entity", 0) == 0
    again = D.auto_fix(res["output_path"])  # idempotent
    assert again["summary"]["entities_removed_total"] == 0


def test_dry_run_reports_layer0_after_move(tmp_path: Path):
    src = build_broken_plan(tmp_path / "broken_plan.dxf")
    dry = D.auto_fix(str(src), dry_run=True)
    assert dry["after"]["on_layer_0"] == 0
    assert dry["summary"]["moved_from_layer_0"] == 1
    assert not (tmp_path / "broken_plan_clean.dxf").exists()


def test_empty_actions_rejected_and_single_action(tmp_path: Path):
    src = build_broken_plan(tmp_path / "broken_plan.dxf")
    r = D.auto_fix(str(src), actions=[])
    assert r["ok"] is False and r["error_code"] == "INVALID_ARGUMENT"
    only = D.auto_fix(str(src), actions=["zero_length"])
    assert only["summary"]["removed_zero_length"] == 1
    assert only["summary"]["removed_duplicates"] == 0
    assert only["summary"]["moved_from_layer_0"] == 0
    assert only["after_on_disk"]["modelspace_entities"] == 7
    for bad in ("A\nB", "X" * 256, "A\tB"):
        rr = D.auto_fix(str(src), layer0_target=bad)
        assert rr["ok"] is False and rr["error_code"] == "INVALID_LAYER_NAME", bad


def test_polyface_mesh_not_deleted_as_zero_length(tmp_path: Path):
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    pf = msp.add_polyface()
    pf.append_face([(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)])
    msp.add_line((5, 5), (5, 5))
    src = tmp_path / "mesh.dxf"
    doc.saveas(str(src))
    res = D.auto_fix(str(src))
    assert res["summary"]["removed_zero_length"] == 1
    types = sorted(e.dxftype() for e in _msp(res["output_path"]))
    assert types == ["POLYLINE"]


# ---- output path safety ---------------------------------------------------------------------

def test_output_path_and_dir_conflict_and_symlink(tmp_path: Path):
    src = build_broken_plan(tmp_path / "broken_plan.dxf")
    r = D.auto_fix(str(src), output_path=str(tmp_path / "a.dxf"), output_dir=str(tmp_path))
    assert r["ok"] is False and r["error_code"] == "INVALID_ARGUMENT"
    link = tmp_path / "broken_plan_clean.dxf"
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    try:
        link.symlink_to(victim)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not supported")
    r2 = D.auto_fix(str(src), overwrite=True)  # default name is the symlink
    assert r2["ok"] is False and r2["error_code"] == "SYMLINK_FORBIDDEN"
    assert victim.read_text() == "keep me"
    hard = tmp_path / "hard.dxf"
    os.link(src, hard)
    r3 = D.auto_fix(str(src), output_path=str(hard), overwrite=True)
    assert r3["ok"] is False and r3["error_code"] == "WOULD_OVERWRITE_SOURCE"


# ---- BOQ fixes ------------------------------------------------------------------------------

def test_boq_mixed_open_closed_polylines_split_by_basis(tmp_path: Path):
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (10, 0), (10, 5), (0, 5)], close=True, dxfattribs={"layer": "L"})  # area 50
    msp.add_lwpolyline([(0, 10), (7, 10)], dxfattribs={"layer": "L"})  # length 7
    msp.add_lwpolyline([(0, 12), (3, 12)], dxfattribs={"layer": "L"})  # length 3
    src = tmp_path / "mixed.dxf"
    doc.saveas(str(src))
    res = D.boq_xlsx(str(src))
    p = Path(res["output_path"])
    wb = load_workbook(p)
    ws = wb["레이어x유형"]
    rows = {}
    r = 3
    while ws.cell(r, 1).value not in (None, "합계"):
        ws.cell(r, 8).value = 10  # unit price
        rows[(ws.cell(r, 2).value, ws.cell(r, 6).value)] = r
        r += 1
    total_row = r
    assert set(rows) == {("LWPOLYLINE", "면적"), ("LWPOLYLINE", "길이")}
    wb.save(p)
    calc = load_workbook(_recalc(p, tmp_path / "calc"), data_only=True)["레이어x유형"]
    area_row = rows[("LWPOLYLINE", "면적")]
    len_row = rows[("LWPOLYLINE", "길이")]
    assert calc.cell(area_row, 7).value == pytest.approx(50)
    assert calc.cell(len_row, 7).value == pytest.approx(10)
    assert calc.cell(len_row, 3).value == 2
    assert calc.cell(total_row, 7).value == "-"  # mixed units are not summed
    assert calc.cell(total_row, 9).value == pytest.approx(600)


def test_boq_include_blocks_false_block_sheet(tmp_path: Path):
    src = build_clean_plan(tmp_path / "clean_plan.dxf")
    res = D.boq_xlsx(str(src), include_blocks=False)
    calc = load_workbook(_recalc(Path(res["output_path"]), tmp_path / "calc"), data_only=True)["블록별"]
    assert "블록 전개 제외" in calc["A1"].value
    assert calc["B3"].value == 2 and calc["E3"].value == "-"
    assert calc["A5"].value == "(modelspace)"
    assert calc["E5"].value == pytest.approx(52.8495559215388, abs=1e-6)


def test_boq_formula_injection_is_stored_as_text(tmp_path: Path):
    src = build_clean_plan(tmp_path / "clean_plan.dxf")
    res = D.boq_xlsx(str(src), title="=HYPERLINK(\"http://x\")")
    wb = load_workbook(res["output_path"])
    c = wb["요약"]["A1"]
    assert c.data_type == "s" and c.value.startswith("=HYPERLINK")


def test_boq_case_insensitive_layer_names_not_double_counted(tmp_path: Path):
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    doc.layers.add("Wall")
    msp = doc.modelspace()
    msp.add_line((0, 0), (5, 0), dxfattribs={"layer": "Wall"})
    src = tmp_path / "case.dxf"
    doc.saveas(str(src))
    # simulate a non-standard file containing both casings by editing the saved DXF text
    text = src.read_text(encoding="utf-8", errors="surrogateescape")
    doc2 = ezdxf.readfile(str(src))
    doc2.modelspace().add_line((0, 2), (3, 2), dxfattribs={"layer": "Wall"})
    doc2.saveas(str(src))
    res = D.boq_xlsx(str(src))
    wb = load_workbook(res["output_path"])
    det = wb["상세내역"]
    det["E3"] = "WALL"  # second line now says WALL
    wb.save(res["output_path"])
    calc = load_workbook(_recalc(Path(res["output_path"]), tmp_path / "calc"), data_only=True)["레이어별"]
    names = []
    r = 3
    while calc.cell(r, 1).value not in (None, "합계"):
        names.append((calc.cell(r, 1).value, calc.cell(r, 3).value))
        r += 1
    assert len(names) == 1, names
    assert names[0][1] == pytest.approx(8.0)
    assert calc.cell(r, 3).value == pytest.approx(8.0)


def test_boq_empty_drawing_has_no_formula_errors(tmp_path: Path):
    doc = ezdxf.new("R2010")
    src = tmp_path / "empty.dxf"
    doc.saveas(str(src))
    res = D.boq_xlsx(str(src))
    wb = load_workbook(_recalc(Path(res["output_path"]), tmp_path / "calc"), data_only=True)
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for c in row:
                assert not (isinstance(c.value, str) and c.value.startswith("#")), (ws.title, c.coordinate, c.value)


# ---- report / CLI ---------------------------------------------------------------------------

def test_report_severity_cells_have_class_and_escape_dimension_text(tmp_path: Path):
    doc = ezdxf.new("R2010", setup=True)
    doc.header["$INSUNITS"] = 6
    msp = doc.modelspace()
    d = msp.add_linear_dim(base=(0, -1), p1=(0, 0), p2=(10, 0), text="<i>99</i>")
    d.render()
    src = tmp_path / "dim.dxf"
    doc.saveas(str(src))
    res = D.qa_report_html(str(src))
    text = Path(res["output_path"]).read_text(encoding="utf-8")
    assert "<i>99</i>" not in text
    if res["issues_listed"]:
        assert "class=sev>" in text

    broken = build_broken_plan(tmp_path / "broken_plan.dxf")
    res2 = D.qa_report_html(str(broken))
    assert "class=sev>" in Path(res2["output_path"]).read_text(encoding="utf-8")


def test_cli_flags(tmp_path: Path):
    src = build_broken_plan(tmp_path / "broken_plan.dxf")
    clean = build_clean_plan(tmp_path / "clean_plan.dxf")

    def run(*args):
        p = subprocess.run([sys.executable, "-m", "cad_audit_mcp.cli", *args], capture_output=True, text=True,
                           encoding="utf-8", timeout=120)
        return p.returncode, json.loads(p.stdout)

    rc, d = run("fix", str(src), "--dry-run")
    assert rc == 0 and d["dry_run"] is True and d["output_path"] is None
    rc, d = run("fix", str(src), "--actions", "zero_length")
    assert rc == 0 and d["actions"] == ["zero_length"] and d["verification"]["passed"]
    rc, d = run("fix", str(src), "--actions", "")
    assert rc == 1 and d["error_code"] == "INVALID_ARGUMENT"
    rc, d = run("boq-xlsx", str(clean), "--no-blocks", "--unit", "m")
    assert rc == 0 and d["include_blocks"] is False and d["totals"]["entities"] == 5
    rc, d = run("qa-report", str(src), "--language", "en", "--tolerance", "0.001")
    assert rc == 0 and d["language"] == "en"
    rc, d = run("qa-report", d_clean := str(clean), "--compare-with", str(src))
    assert rc == 0 and d["compare_summary"]["issues_total"] == 6
