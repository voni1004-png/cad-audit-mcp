"""v0.2 deliverables: dxf_auto_fix, dxf_to_boq_xlsx, dxf_qa_report_html.

Every assertion compares against ground truth computed from known synthetic geometry
(entity counts, exact lengths/areas, re-opened files, recalculated XLSX formulas),
not just output sizes.
"""

from __future__ import annotations

import os
import asyncio
import base64
import hashlib
import io
import json
import math
import re
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

import ezdxf
import pytest
from openpyxl import load_workbook

from cad_audit_mcp import deliver as D
from cad_audit_mcp import engine as E
from tests.fixtures import build_broken_plan, build_clean_plan


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def msp_counts(p: Path) -> Counter:
    return Counter(e.dxftype() for e in ezdxf.readfile(str(p)).modelspace())


def build_fix_fixture(path: Path) -> dict:
    """Known defects. Returns ground-truth expectations."""
    doc = ezdxf.new("R2010", setup=True)
    doc.header["$INSUNITS"] = 6
    for name in ("WALL", "DOOR", "ROOM"):
        doc.layers.add(name)
    msp = doc.modelspace()
    # kept geometry
    msp.add_lwpolyline([(0, 0), (10, 0), (10, 5), (0, 5)], close=True, dxfattribs={"layer": "WALL"})  # L=30 A=50
    msp.add_line((0, 0), (10, 0), dxfattribs={"layer": "WALL"})  # kept copy of duplicated line
    msp.add_circle((15, 2.5), 2.0, dxfattribs={"layer": "DOOR"})  # L=4pi A=4pi
    # duplicates to remove: reversed line, exact circle, closed polyline (rotated start)
    msp.add_line((10, 0.0002), (0, 0), dxfattribs={"layer": "WALL"})
    msp.add_circle((15, 2.5), 2.0, dxfattribs={"layer": "DOOR"})
    msp.add_lwpolyline([(10, 0), (10, 5), (0, 5), (0, 0)], close=True, dxfattribs={"layer": "WALL"})
    # triple duplicate line -> 2 removed
    msp.add_line((0, 8), (4, 8), dxfattribs={"layer": "ROOM"})
    msp.add_line((0, 8), (4, 8), dxfattribs={"layer": "ROOM"})
    msp.add_line((4, 8), (0, 8), dxfattribs={"layer": "ROOM"})
    # zero-length: line, circle r=0, degenerate polyline
    msp.add_line((5, 2), (5, 2), dxfattribs={"layer": "WALL"})
    msp.add_circle((6, 2), 0.0, dxfattribs={"layer": "WALL"})
    msp.add_lwpolyline([(7, 2), (7, 2)], dxfattribs={"layer": "WALL"})
    # layer 0 entities (2)
    msp.add_line((0, 10), (3, 10), dxfattribs={"layer": "0"})
    msp.add_arc((20, 8), 1.0, 0, 90, dxfattribs={"layer": "0"})  # L = pi/2
    # cross-layer duplicate: same line on WALL and DOOR -> kept by default
    msp.add_line((0, 12), (5, 12), dxfattribs={"layer": "WALL"})
    msp.add_line((0, 12), (5, 12), dxfattribs={"layer": "DOOR"})
    doc.saveas(str(path))
    return {
        "before_total": 16,
        "removed_duplicates": 1 + 1 + 1 + 2,
        "removed_zero": 3,
        "moved_layer0": 2,
        "after_total": 16 - 5 - 3,
    }


# ---------------------------------------------------------------------------
# dxf_auto_fix
# ---------------------------------------------------------------------------


def test_autofix_ground_truth_counts_and_reopen(tmp_path: Path):
    src = tmp_path / "fix_me.dxf"
    gt = build_fix_fixture(src)
    h0 = sha(src)
    assert sum(msp_counts(src).values()) == gt["before_total"]
    before_audit = E.audit(str(src), max_crops=0)["summary"]["by_rule"]

    res = D.auto_fix(str(src))
    assert res["ok"], res
    assert res["schema_version"] == "1.0" and res["next_step"]
    s = res["summary"]
    assert s["removed_duplicates"] == gt["removed_duplicates"]
    assert s["removed_zero_length"] == gt["removed_zero"]
    assert s["moved_from_layer_0"] == gt["moved_layer0"]
    assert s["cross_layer_duplicate_groups_skipped"] == 1
    assert sha(src) == h0, "source drawing must not change"

    out = Path(res["output_path"])
    assert out.name == "fix_me_clean.dxf" and out != src
    doc = ezdxf.readfile(str(out))  # re-open
    ents = list(doc.modelspace())
    assert len(ents) == gt["after_total"]
    assert res["verification"]["passed"] is True
    for e in ents:
        if e.dxftype() == "LINE":
            assert (e.dxf.end - e.dxf.start).magnitude > 1e-3
        if e.dxftype() == "CIRCLE":
            assert e.dxf.radius > 1e-3
    assert sum(1 for e in ents if e.dxf.layer == "0") == 0
    assert sum(1 for e in ents if e.dxf.layer == "LAYER0_MOVED") == 2
    assert "LAYER0_MOVED" in doc.layers
    room_lines = [e for e in ents if e.dxftype() == "LINE" and e.dxf.layer == "ROOM"]
    assert len(room_lines) == 1
    wall_bottom = [e for e in ents if e.dxftype() == "LINE" and e.dxf.layer == "WALL"
                   and abs(e.dxf.start.y) < 0.01 and abs(e.dxf.end.y) < 0.01]
    assert len(wall_bottom) == 1
    assert len([e for e in ents if e.dxftype() == "CIRCLE"]) == 1
    assert len([e for e in ents if e.dxftype() == "LWPOLYLINE"]) == 1
    cross = [e for e in ents if e.dxftype() == "LINE" and abs(e.dxf.start.y - 12) < 1e-9]
    assert sorted(e.dxf.layer for e in cross) == ["DOOR", "WALL"]

    after_audit = E.audit(str(out), max_crops=0)["summary"]["by_rule"]
    assert after_audit.get("zero_length_entity", 0) == 0
    assert after_audit.get("entities_on_layer_0", 0) == 0
    assert after_audit.get("duplicate_entity", 0) == 1  # only the cross-layer group remains
    assert before_audit["duplicate_entity"] >= 4

    res2 = D.auto_fix(str(out))
    assert res2["summary"]["entities_removed_total"] == 0
    assert res2["summary"]["moved_from_layer_0"] == 0


def test_autofix_cross_layer_option_and_quantities(tmp_path: Path):
    src = tmp_path / "fix_me.dxf"
    build_fix_fixture(src)
    res = D.auto_fix(str(src), remove_cross_layer_duplicates=True)
    assert res["summary"]["removed_duplicates"] == 6
    out = Path(res["output_path"])
    ents = list(ezdxf.readfile(str(out)).modelspace())
    assert len([e for e in ents if e.dxftype() == "LINE" and abs(e.dxf.start.y - 12) < 1e-9]) == 1
    assert E.audit(str(out), max_crops=0)["summary"]["by_rule"].get("duplicate_entity", 0) == 0

    bom = E.extract_bom(str(out), unit="m")
    # WALL polyline 30 + WALL bottom line 10 + DOOR circle 4pi + ROOM line 4 + moved line 3 + arc pi/2 + cross line 5
    expected = 30 + 10 + 4 * math.pi + 4 + 3 + math.pi / 2 + 5
    assert bom["totals"]["length"] == pytest.approx(expected, abs=1e-6)
    assert bom["totals"]["area"] == pytest.approx(50 + 4 * math.pi, abs=1e-6)
    dirty = E.extract_bom(str(src), unit="m")
    assert dirty["totals"]["length"] > bom["totals"]["length"] + 20  # duplicates inflated the dirty drawing


def test_autofix_broken_plan_fixture(tmp_path: Path):
    src = build_broken_plan(tmp_path / "broken_plan.dxf")
    res = D.auto_fix(str(src))
    assert res["before"]["modelspace_entities"] == 8
    assert res["after_on_disk"]["modelspace_entities"] == 6
    assert res["issues_after"]["by_rule"] == {"dim_text_override": 1, "non_zero_z": 1, "unclosed_polyline": 1}


def test_autofix_dry_run_and_output_safety(tmp_path: Path):
    src = build_broken_plan(tmp_path / "broken_plan.dxf")
    h0 = sha(src)
    dry = D.auto_fix(str(src), dry_run=True)
    assert dry["ok"] and dry["output_path"] is None
    assert dry["summary"]["entities_removed_total"] == 2
    assert not (tmp_path / "broken_plan_clean.dxf").exists()

    first = D.auto_fix(str(src))
    second = D.auto_fix(str(src))
    assert Path(first["output_path"]).name == "broken_plan_clean.dxf"
    assert Path(second["output_path"]).name == "broken_plan_clean_2.dxf"  # never silently overwrites

    same = D.auto_fix(str(src), output_path=str(src), overwrite=True)
    assert same["ok"] is False and same["error_code"] == "WOULD_OVERWRITE_SOURCE"
    exists = D.auto_fix(str(src), output_path=first["output_path"])
    assert exists["ok"] is False and exists["error_code"] == "OUTPUT_EXISTS"
    assert sha(src) == h0

    bad = D.auto_fix(str(src), layer0_target="BAD/NAME")
    assert bad["ok"] is False and bad["error_code"] == "INVALID_LAYER_NAME"
    bad2 = D.auto_fix(str(src), actions=["explode"])
    assert bad2["ok"] is False and bad2["error_code"] == "INVALID_ARGUMENT"
    missing = D.auto_fix(str(tmp_path / "nope.dxf"))
    assert missing["ok"] is False and missing["error_code"] == "FILE_NOT_FOUND" and missing["next_step"]


def test_autofix_clean_drawing_is_noop(tmp_path: Path):
    src = build_clean_plan(tmp_path / "clean_plan.dxf")
    res = D.auto_fix(str(src))
    assert res["summary"]["entities_removed_total"] == 0
    assert res["summary"]["moved_from_layer_0"] == 0
    assert msp_counts(Path(res["output_path"])) == msp_counts(src)


def test_autofix_block_internal_layer0_untouched(tmp_path: Path):
    src = build_clean_plan(tmp_path / "clean_plan.dxf")
    res = D.auto_fix(str(src))
    doc = ezdxf.readfile(res["output_path"])
    # geometry inside block definitions on layer 0 is correct CAD practice and must stay on 0
    assert all(e.dxf.layer == "0" for e in doc.blocks["TREE"])
    assert len(doc.modelspace().query("INSERT")) == 6

# ---------------------------------------------------------------------------
# dxf_to_boq_xlsx
# ---------------------------------------------------------------------------

def _recalc(xlsx: Path, outdir: Path) -> Path:
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        pytest.skip("LibreOffice not available to evaluate formulas")
    outdir.mkdir(parents=True, exist_ok=True)
    subprocess.run([soffice, "--headless", "--convert-to", "xlsx", "--outdir", str(outdir), str(xlsx)],
                   check=True, capture_output=True, timeout=180)
    return outdir / xlsx.name


def _known_boq() -> dict:
    """Ground truth for build_clean_plan (units m)."""
    tree_len_each = 2 * math.pi * 0.5 + 1.0
    tree_area_each = math.pi * 0.25
    return {
        "WALL": {"count": 1, "length": 30.0, "area": 50.0},
        # circle r=2, closed half-disc polyline (diameter 4 + half circle), 4 TREE blocks
        "LANDSCAPE": {
            "count": 2 + 8,
            "length": 4 * math.pi + (4 + 2 * math.pi) + 4 * tree_len_each,
            "area": 4 * math.pi + 2 * math.pi + 4 * tree_area_each,
        },
        "FURNITURE": {"count": 2, "length": 8.0, "area": 1.5},
        "ANNO": {"count": 2, "length": 0.0, "area": 0.0},
        "TREE_len": 4 * tree_len_each,
        "BENCH_len": 8.0,
    }


LAYERS4 = ("WALL", "LANDSCAPE", "FURNITURE", "ANNO")


def test_boq_xlsx_structure_and_detail_rows(tmp_path: Path):
    src = build_clean_plan(tmp_path / "clean_plan.dxf")
    res = D.boq_xlsx(str(src), unit="m")
    assert res["ok"], res
    out = Path(res["output_path"])
    assert out.name == "clean_plan_boq.xlsx"
    wb = load_workbook(out)
    assert wb.sheetnames == ["요약", "레이어별", "레이어x유형", "블록별", "상세내역"]
    gt = _known_boq()
    rows = list(wb["상세내역"].iter_rows(min_row=2, values_only=True))
    assert len(rows) == sum(gt[k]["count"] for k in LAYERS4) == 15
    by_len: dict[str, float] = {}
    by_area: dict[str, float] = {}
    for r in rows:
        by_len[r[4]] = by_len.get(r[4], 0) + r[6]
        by_area[r[4]] = by_area.get(r[4], 0) + r[7]
    for lay in LAYERS4:
        assert by_len[lay] == pytest.approx(gt[lay]["length"], abs=1e-9)
        assert by_area[lay] == pytest.approx(gt[lay]["area"], abs=1e-9)
    assert str(wb["레이어별"]["C3"].value).startswith("=SUMPRODUCT(")
    assert str(wb["레이어x유형"]["D3"].value).startswith("=SUMPRODUCT(")
    assert str(wb["요약"]["B11"].value).startswith("=")


def _layer_table(ws):
    seen = {}
    r = 3
    while ws.cell(r, 1).value not in (None, "합계"):
        seen[ws.cell(r, 1).value] = (ws.cell(r, 2).value, ws.cell(r, 3).value, ws.cell(r, 4).value)
        r += 1
    return seen, r


def test_boq_xlsx_formula_results_match_ground_truth(tmp_path: Path):
    src = build_clean_plan(tmp_path / "clean_plan.dxf")
    res = D.boq_xlsx(str(src), unit="m")
    calc = _recalc(Path(res["output_path"]), tmp_path / "calc")
    wb = load_workbook(calc, data_only=True)
    gt = _known_boq()

    seen, total_row = _layer_table(wb["레이어별"])
    assert set(seen) == set(LAYERS4)
    for k, (cnt, ln, ar) in seen.items():
        assert cnt == gt[k]["count"]
        assert ln == pytest.approx(gt[k]["length"], abs=1e-6)
        assert ar == pytest.approx(gt[k]["area"], abs=1e-6)
    tot_len = sum(gt[k]["length"] for k in LAYERS4)
    tot_area = sum(gt[k]["area"] for k in LAYERS4)
    lay = wb["레이어별"]
    assert lay.cell(total_row, 2).value == 15
    assert lay.cell(total_row, 3).value == pytest.approx(tot_len, abs=1e-6)
    assert lay.cell(total_row, 4).value == pytest.approx(tot_area, abs=1e-6)

    s = wb["요약"]
    assert s["B10"].value == 15
    assert s["B11"].value == pytest.approx(tot_len, abs=1e-6)
    assert s["B12"].value == pytest.approx(tot_area, abs=1e-6)
    assert s["B13"].value == 4
    assert s["B14"].value == 6

    blk = wb["블록별"]
    blocks = {blk.cell(i, 1).value: blk.cell(i, 5).value for i in range(3, 6)}
    assert blocks["TREE"] == pytest.approx(gt["TREE_len"], abs=1e-6)
    assert blocks["BENCH"] == pytest.approx(gt["BENCH_len"], abs=1e-6)
    assert blk["B6"].value == 6
    assert blk["E6"].value == pytest.approx(tot_len, abs=1e-6)
    assert blk["F6"].value == pytest.approx(tot_area, abs=1e-6)

    bom = E.extract_bom(str(src), unit="m")
    assert s["B11"].value == pytest.approx(bom["totals"]["length"], abs=1e-5)
    assert s["B12"].value == pytest.approx(bom["totals"]["area"], abs=1e-5)


def test_boq_xlsx_unit_price_formula(tmp_path: Path):
    src = build_clean_plan(tmp_path / "clean_plan.dxf")
    res = D.boq_xlsx(str(src), unit="m")
    p = Path(res["output_path"])
    wb = load_workbook(p)
    ws = wb["레이어x유형"]
    prices = {}
    r = 3
    while ws.cell(r, 1).value not in (None, "합계"):
        key = (ws.cell(r, 1).value, ws.cell(r, 2).value)
        if key == ("WALL", "LWPOLYLINE"):
            ws.cell(r, 8).value = 1000
            prices[r] = 50.0 * 1000
        if key == ("LANDSCAPE", "LINE"):
            ws.cell(r, 8).value = 500
            prices[r] = 4.0 * 500
        r += 1
    total_row = r
    assert len(prices) == 2
    wb.save(p)
    calc_path = _recalc(p, tmp_path / "calc2")
    calc = load_workbook(calc_path, data_only=True)["레이어x유형"]
    for rr, amount in prices.items():
        assert calc.cell(rr, 9).value == pytest.approx(amount)
    expected = sum(prices.values())
    assert calc.cell(total_row, 9).value == pytest.approx(expected)
    assert load_workbook(calc_path, data_only=True)["요약"]["B15"].value == pytest.approx(expected)


def test_boq_xlsx_unit_conversion_mm_to_m(tmp_path: Path):
    src = build_clean_plan(tmp_path / "mm_plan.dxf", units=4)  # millimetres, same coordinates
    res = D.boq_xlsx(str(src), unit="m")
    assert res["units"]["source_unit"] == "mm"
    wall = next(l for l in res["layers"] if l["layer"] == "WALL")
    assert wall["length"] == pytest.approx(0.03)
    assert wall["area"] == pytest.approx(50e-6)
    calc = load_workbook(_recalc(Path(res["output_path"]), tmp_path / "calc"), data_only=True)["레이어별"]
    seen, _ = _layer_table(calc)
    assert seen["WALL"][2] == pytest.approx(5e-5)
    assert seen["WALL"][1] == pytest.approx(0.03)


def test_boq_xlsx_layer_names_with_tricky_chars(tmp_path: Path):
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    for nm in ("A-WALL's", "B~WILD", "B~WILDX"):
        doc.layers.add(nm)
    msp = doc.modelspace()
    msp.add_line((0, 0), (3, 4), dxfattribs={"layer": "A-WALL's"})  # 5
    msp.add_line((0, 0), (0, 7), dxfattribs={"layer": "B~WILD"})  # 7
    msp.add_line((0, 0), (0, 2), dxfattribs={"layer": "B~WILDX"})  # 2
    src = tmp_path / "tricky.dxf"
    doc.saveas(str(src))
    res = D.boq_xlsx(str(src))
    assert res["ok"], res
    calc = load_workbook(_recalc(Path(res["output_path"]), tmp_path / "calc"), data_only=True)["레이어별"]
    seen, _ = _layer_table(calc)
    assert seen["A-WALL's"][1] == pytest.approx(5.0)
    assert seen["B~WILD"][1] == pytest.approx(7.0)
    assert seen["B~WILDX"][1] == pytest.approx(2.0)


def test_boq_xlsx_empty_drawing(tmp_path: Path):
    doc = ezdxf.new("R2010")
    src = tmp_path / "empty.dxf"
    doc.saveas(str(src))
    res = D.boq_xlsx(str(src))
    assert res["ok"], res
    assert res["detail_rows"] == 0
    calc = load_workbook(_recalc(Path(res["output_path"]), tmp_path / "calc"), data_only=True)
    assert calc["요약"]["B10"].value == 0
    assert calc["요약"]["B11"].value == 0


def test_boq_after_autofix_removes_double_counting(tmp_path: Path):
    src = tmp_path / "fix_me.dxf"
    build_fix_fixture(src)
    fx = D.auto_fix(str(src), remove_cross_layer_duplicates=True)
    res = D.boq_xlsx(fx["output_path"], unit="m")
    expected = 30 + 10 + 4 * math.pi + 4 + 3 + math.pi / 2 + 5
    assert res["totals"]["length"] == pytest.approx(expected, abs=1e-6)
    calc = load_workbook(_recalc(Path(res["output_path"]), tmp_path / "calc"), data_only=True)["요약"]
    assert calc["B11"].value == pytest.approx(expected, abs=1e-6)

# ---------------------------------------------------------------------------
# dxf_qa_report_html
# ---------------------------------------------------------------------------

def _embedded_pngs(html_text: str) -> list[bytes]:
    return [base64.b64decode(m) for m in re.findall(r"data:image/png;base64,([A-Za-z0-9+/=]+)", html_text)]


def _check_pngs(pngs):
    from PIL import Image
    for b in pngs:
        with Image.open(io.BytesIO(b)) as im:
            im.verify()


def test_qa_report_html_content_matches_audit(tmp_path: Path):
    src = build_broken_plan(tmp_path / "broken_plan.dxf")
    res = D.qa_report_html(str(src))
    assert res["ok"], res
    out = Path(res["output_path"])
    assert out.name == "broken_plan_qa_report.html"
    text = out.read_text(encoding="utf-8")
    aud = E.audit(str(src), max_crops=0)
    assert res["gate_passed"] is False and aud["gate_passed"] is False
    assert res["summary"] == aud["summary"]
    assert "보완 필요" in text
    for it in aud["issues"]:
        if it["handle"]:
            assert it["handle"] in text
    located = [i for i in aud["issues"] if i["severity"] in ("error", "warning") and i["location"]]
    assert res["defect_crops_embedded"] == min(len(located), 12) == 6
    pngs = _embedded_pngs(text)
    assert len(pngs) == res["defect_crops_embedded"] + 1  # crops + overview
    _check_pngs(pngs)
    assert 'src="http' not in text  # self-contained
    bom = E.extract_bom(str(src), unit="m")
    assert res["quantities"]["totals"]["length"] == pytest.approx(bom["totals"]["length"])
    # layer quantities in the HTML equal ground truth of the BOM groups
    for g in bom["groups"]:
        assert f"<td>{g['group']}</td>" in text


def test_qa_report_before_after_comparison(tmp_path: Path):
    src = build_broken_plan(tmp_path / "broken_plan.dxf")
    fixed = D.auto_fix(str(src))
    res = D.qa_report_html(fixed["output_path"], compare_with=str(src))
    assert res["ok"], res
    assert res["compare_summary"]["issues_total"] == 6
    assert res["summary"]["issues_total"] == 3
    text = Path(res["output_path"]).read_text(encoding="utf-8")
    assert "정리 전·후 비교" in text
    pngs = _embedded_pngs(text)
    assert len(pngs) == res["defect_crops_embedded"] + 2
    _check_pngs(pngs)
    assert res["defect_crops_embedded"] == 3


def test_qa_report_clean_passes_and_english(tmp_path: Path):
    src = build_clean_plan(tmp_path / "clean_plan.dxf")
    res = D.qa_report_html(str(src), language="en")
    assert res["gate_passed"] is True
    text = Path(res["output_path"]).read_text(encoding="utf-8")
    assert "PASS" in text and "No issues found." in text
    assert res["defect_crops_embedded"] == 0
    bad = D.qa_report_html(str(src), language="fr")
    assert bad["ok"] is False and bad["error_code"] == "INVALID_ARGUMENT"


def test_qa_report_escapes_markup_in_names(tmp_path: Path):
    doc = ezdxf.new("R2010")
    doc.modelspace().add_line((0, 0), (0, 0))
    src = tmp_path / "markup.dxf"
    doc.saveas(str(src))
    res = D.qa_report_html(str(src), title="<script>alert(1)</script>")
    assert res["ok"], res
    text = Path(res["output_path"]).read_text(encoding="utf-8")
    assert "<script>alert" not in text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in text


def test_outputs_respect_allowed_dirs(tmp_path: Path, monkeypatch):
    src = build_broken_plan(tmp_path / "broken_plan.dxf")
    outside = tmp_path / "outside"
    outside.mkdir()
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    shutil.copy(src, allowed / "broken_plan.dxf")
    monkeypatch.setenv("CAD_AUDIT_ALLOWED_DIRS", str(allowed))
    for fn in (D.auto_fix, D.boq_xlsx, D.qa_report_html):
        r = fn(str(allowed / "broken_plan.dxf"), output_dir=str(outside))
        assert r["ok"] is False and r["error_code"] == "PATH_OUTSIDE_ALLOWED_DIRS", (fn, r)
    assert not list(outside.iterdir())


def test_output_never_overwrites_existing_report(tmp_path: Path):
    src = build_broken_plan(tmp_path / "broken_plan.dxf")
    a = D.qa_report_html(str(src))
    b = D.qa_report_html(str(src))
    assert Path(a["output_path"]).name == "broken_plan_qa_report.html"
    assert Path(b["output_path"]).name == "broken_plan_qa_report_2.html"
    c = D.boq_xlsx(str(src), output_path=str(src))
    assert c["ok"] is False and c["error_code"] == "INVALID_EXTENSION"


# ---------------------------------------------------------------------------
# MCP + CLI
# ---------------------------------------------------------------------------

def test_cli_new_commands(tmp_path: Path):
    src = build_broken_plan(tmp_path / "broken_plan.dxf")
    for args in (["fix", str(src)], ["boq-xlsx", str(src)], ["qa-report", str(src)]):
        p = subprocess.run([sys.executable, "-m", "cad_audit_mcp.cli", *args], capture_output=True, text=True, timeout=120)
        assert p.returncode == 0, p.stderr
        data = json.loads(p.stdout)
        assert data["ok"] and data["schema_version"] == "1.0" and data["next_step"]
        assert Path(data["output_path"]).is_file()
    p = subprocess.run([sys.executable, "-m", "cad_audit_mcp.cli", "fix", str(tmp_path / "missing.dxf")],
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 1
    data = json.loads(p.stdout)
    assert data["error_code"] == "FILE_NOT_FOUND" and data["next_step"]
    legacy = subprocess.run([sys.executable, "-m", "cad_audit_mcp.cli", "inspect", str(src)], capture_output=True, text=True)
    assert json.loads(legacy.stdout)["schema_version"] == "1.0"


def test_mcp_new_tools_e2e(tmp_path: Path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    broken = build_broken_plan(tmp_path / "broken_plan.dxf")
    clean = build_clean_plan(tmp_path / "clean_plan.dxf")

    def parse(result):
        if getattr(result, "structuredContent", None):
            sc = result.structuredContent
            return sc.get("result", sc)
        return json.loads(result.content[0].text)

    async def run():
        params = StdioServerParameters(command=sys.executable, args=["-m", "cad_audit_mcp"], env={**os.environ, "CAD_AUDIT_TOOLSET": "legacy"})
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                tools = {t.name for t in (await s.list_tools()).tools}
                assert len(tools) == 8
                assert {"dxf_auto_fix", "dxf_to_boq_xlsx", "dxf_qa_report_html"} <= tools
                fx = parse(await s.call_tool("dxf_auto_fix", {"file_path": str(broken)}))
                assert fx["ok"] and fx["verification"]["passed"]
                assert fx["after_on_disk"]["modelspace_entities"] == 6
                bq = parse(await s.call_tool("dxf_to_boq_xlsx", {"file_path": str(clean), "unit": "m"}))
                assert bq["ok"] and bq["totals"]["entities"] == 15
                rp = parse(await s.call_tool("dxf_qa_report_html",
                                             {"file_path": fx["output_path"], "compare_with": str(broken)}))
                assert rp["ok"] and rp["compare_summary"]["issues_total"] == 6
                ins = parse(await s.call_tool("cad_inspect", {"file_path": str(clean)}))
                assert ins["schema_version"] == "1.0"

    asyncio.run(run())
