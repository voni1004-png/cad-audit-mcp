"""Reproducible benchmark on synthetic messy drawings: naive approaches vs cad-audit-mcp v0.3.

All drawings are generated here with ezdxf; no real project drawings are used.
Ground truth is computed analytically from the construction parameters.

Usage: python docs/benchmark/run_benchmark.py
"""
from __future__ import annotations

import json
import math
import os
import shutil
import sys
import tempfile
from pathlib import Path

import ezdxf

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "src"))
os.environ["CAD_AUDIT_CACHE_DIR"] = tempfile.mkdtemp(prefix="cad_bench_cache_")

from cad_audit_mcp import takeoff as T  # noqa: E402
from cad_audit_mcp.engine import render_preview  # noqa: E402


def drawing_a(path: Path) -> dict:
    """Fence with duplicated lines, a curb drawn as a bulge arc, paving with a hatch hole, scaled+rotated trees."""
    doc = ezdxf.new("R2010", setup=True)
    doc.header["$INSUNITS"] = 6
    for n in ("FENCE", "CURB", "PAVE", "PLANT"):
        doc.layers.add(n)
    m = doc.modelspace()
    for a, b in (((0, 0), (20, 0)), ((20, 0), (20, 12)), ((20, 12), (0, 12))):
        m.add_line(a, b, dxfattribs={"layer": "FENCE"})
    m.add_line((20, 0), (0, 0), dxfattribs={"layer": "FENCE"})
    m.add_line((20, 12), (20, 0), dxfattribs={"layer": "FENCE"})
    m.add_lwpolyline([(0, 16, 0, 0, 1.0), (12, 16)], dxfattribs={"layer": "CURB"})
    m.add_lwpolyline([(0, 26), (8, 26), (8, 31), (0, 31)], close=True, dxfattribs={"layer": "PAVE"})
    h = m.add_hatch(dxfattribs={"layer": "PAVE"})
    h.paths.add_polyline_path([(12, 26), (18, 26), (18, 30), (12, 30)], is_closed=True)
    h.paths.add_polyline_path([(14, 27), (16, 27), (16, 29), (14, 29)], is_closed=True, flags=0)
    t = doc.blocks.new("TREE")
    t.add_circle((0, 0), 0.5)
    for x, s, rot in ((4, 2.0, 30), (8, 1.0, 0), (12, 1.5, 75), (16, 2.0, 10)):
        m.add_blockref("TREE", (x, 6), dxfattribs={"layer": "PLANT", "xscale": s, "yscale": s, "rotation": rot})
    doc.saveas(path)
    return {"fence_length": 52, "curb_length": 6 * math.pi, "pave_area": 40 + (24 - 4), "trees": 4}


def drawing_b(path: Path) -> dict:
    """Unitless drawing ($INSUNITS=0) drawn in millimetres, nested blocks, LINE duplicated as a 2-point polyline."""
    doc = ezdxf.new("R2010", setup=True)
    doc.header["$INSUNITS"] = 0
    for n in ("PIPE", "EQUIP"):
        doc.layers.add(n)
    m = doc.modelspace()
    m.add_line((0, 0), (5000, 0), dxfattribs={"layer": "PIPE"})
    m.add_lwpolyline([(5000, 0), (0, 0)], dxfattribs={"layer": "PIPE"})
    m.add_line((5000, 0), (5000, 3000), dxfattribs={"layer": "PIPE"})
    inner = doc.blocks.new("VALVE")
    inner.add_circle((0, 0), 100)
    outer = doc.blocks.new("STATION")
    outer.add_blockref("VALVE", (0, 0), dxfattribs={"xscale": 2, "yscale": 2})
    outer.add_blockref("VALVE", (600, 0))
    for x in (1000, 2500, 4000):
        m.add_blockref("STATION", (x, 1500), dxfattribs={"layer": "EQUIP"})
    doc.saveas(path)
    return {"pipe_length_mm": 8000, "valves": 6}


def drawing_c(path: Path) -> dict:
    """Partial collinear overlap and a line with non-zero Z."""
    doc = ezdxf.new("R2010", setup=True)
    doc.header["$INSUNITS"] = 6
    doc.layers.add("EDGE")
    m = doc.modelspace()
    m.add_line((0, 0), (10, 0), dxfattribs={"layer": "EDGE"})
    m.add_line((6, 0), (14, 0), dxfattribs={"layer": "EDGE"})
    m.add_line((0, 5, 0), (3, 9, 4), dxfattribs={"layer": "EDGE"})
    doc.saveas(path)
    return {}


def naive_line_sum(path: Path, layer: str) -> float:
    """Naive: sum LINE lengths only (inserts exploded one level), duplicates included, arcs ignored."""
    doc = ezdxf.readfile(path)
    total = 0.0
    for e in doc.modelspace():
        ents = list(e.virtual_entities()) if e.dxftype() == "INSERT" else [e]
        for x in ents:
            if x.dxftype() == "LINE" and x.dxf.layer in (layer, "0"):
                total += (x.dxf.end - x.dxf.start).magnitude
    return total


def naive_polyline_chord(path: Path, layer: str) -> float:
    """Naive: polyline length as straight chords between vertices (bulge arcs ignored)."""
    doc = ezdxf.readfile(path)
    total = 0.0
    for e in doc.modelspace().query("LWPOLYLINE"):
        if e.dxf.layer != layer:
            continue
        pts = [(p[0], p[1]) for p in e.get_points()]
        if e.closed:
            pts.append(pts[0])
        total += sum(math.dist(a, b) for a, b in zip(pts, pts[1:]))
    return total


def reasonable_ezdxf(path: Path, layer: str) -> float:
    """Reasonable ad-hoc ezdxf script: expands blocks and uses flattened curve lengths, but keeps duplicates."""
    from ezdxf import path as ezpath
    doc = ezdxf.readfile(path)
    total = 0.0

    def walk(e):
        nonlocal total
        if e.dxftype() == "INSERT":
            for v in e.virtual_entities():
                walk(v)
            return
        if e.dxf.layer != layer or e.dxftype() not in ("LINE", "ARC", "CIRCLE", "LWPOLYLINE", "POLYLINE", "SPLINE", "ELLIPSE"):
            return
        pts = list(ezpath.make_path(e).flattening(0.001))
        total += sum((b - a).magnitude for a, b in zip(pts, pts[1:]))

    for e in doc.modelspace():
        walk(e)
    return total


def pct(v, truth):
    return None if v is None else round(100.0 * (v - truth) / truth, 2)


MAP_A = {"items": [{"item": "fence", "measure": "length", "layers": ["FENCE"]},
                   {"item": "curb", "measure": "length", "layers": ["CURB"]},
                   {"item": "pave", "measure": "area", "layers": ["PAVE"]},
                   {"item": "trees", "measure": "count", "blocks": ["TREE"]}]}


def main() -> None:
    out = HERE
    work = HERE / "drawings"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir()
    img = out / "images"
    if img.exists():
        shutil.rmtree(img)
    img.mkdir()
    rows = []

    pa = work / "site_a.dxf"
    gt = drawing_a(pa)
    r = T.measure_qto(str(pa), mapping=MAP_A, output_dir=str(img))
    ours = {i["item"]: i["quantity"] for i in r["items"]}
    rows.append({"drawing": "A", "item": "fence length (m)", "truth": gt["fence_length"],
                 "naive": round(naive_line_sum(pa, "FENCE"), 4), "reasonable_ezdxf": round(reasonable_ezdxf(pa, "FENCE"), 4),
                 "ours": ours["fence"], "ours_status": r["status"]})
    rows.append({"drawing": "A", "item": "curb length (m)", "truth": round(gt["curb_length"], 4),
                 "naive": round(naive_polyline_chord(pa, "CURB"), 4), "reasonable_ezdxf": round(reasonable_ezdxf(pa, "CURB"), 4),
                 "ours": ours["curb"], "ours_status": r["status"]})
    doc = ezdxf.readfile(pa)
    naive_area = 0.0
    for e in doc.modelspace():
        if e.dxf.layer == "PAVE" and e.dxftype() == "LWPOLYLINE":
            pts = [(p[0], p[1]) for p in e.get_points()]
            naive_area += abs(sum(x0 * y1 - x1 * y0 for (x0, y0), (x1, y1) in zip(pts, pts[1:] + pts[:1]))) / 2
        if e.dxf.layer == "PAVE" and e.dxftype() == "HATCH":
            for pth in e.paths:  # naive: holes added instead of subtracted
                vs = [(v[0], v[1]) for v in pth.vertices]
                naive_area += abs(sum(x0 * y1 - x1 * y0 for (x0, y0), (x1, y1) in zip(vs, vs[1:] + vs[:1]))) / 2
    rows.append({"drawing": "A", "item": "paving area (m^2)", "truth": gt["pave_area"], "naive": round(naive_area, 4),
                 "reasonable_ezdxf": None, "ours": ours["pave"], "ours_status": r["status"]})
    rows.append({"drawing": "A", "item": "tree count", "truth": gt["trees"],
                 "naive": len(doc.modelspace().query("INSERT")), "reasonable_ezdxf": None,
                 "ours": ours["trees"], "ours_status": r["status"]})
    render_preview(str(pa), str(img / "A_before_raw.png"))
    shutil.copyfile(r["proof_image"], img / "A_after_proof.png")
    rep = T.export_boq_report(r["takeoff_id"], output_dir=str(out / "report"))

    pb = work / "plant_b_unitless.dxf"
    gt = drawing_b(pb)
    mpb = {"items": [{"item": "pipe", "measure": "length", "layers": ["PIPE"]},
                     {"item": "valves", "measure": "count", "blocks": ["VALVE"]}]}
    r0 = T.measure_qto(str(pb), mapping=mpb, output_dir=str(img))
    r1 = T.measure_qto(str(pb), mapping=mpb, assume_source_unit="mm", unit="m", output_dir=str(img))
    ours = {i["item"]: i["quantity"] for i in r1["items"]}
    rows.append({"drawing": "B", "item": "pipe length (m, drawn in mm)", "truth": gt["pipe_length_mm"] / 1000,
                 "naive": round(naive_line_sum(pb, "PIPE") + naive_polyline_chord(pb, "PIPE"), 4),
                 "reasonable_ezdxf": round(reasonable_ezdxf(pb, "PIPE"), 4), "ours": ours["pipe"],
                 "ours_status": f"before unit confirmed: {r0['status']}; after: {r1['status']}"})
    rows.append({"drawing": "B", "item": "valve count (nested blocks)", "truth": gt["valves"],
                 "naive": len(ezdxf.readfile(pb).modelspace().query('INSERT[name=="VALVE"]')),
                 "reasonable_ezdxf": None, "ours": ours["valves"], "ours_status": r1["status"]})
    render_preview(str(pb), str(img / "B_before_raw.png"))
    if r0.get("proof_image"):
        shutil.copyfile(r0["proof_image"], img / "B_unconfirmed_proof.png")
    shutil.copyfile(r1["proof_image"], img / "B_after_proof.png")

    pc = work / "edge_c.dxf"
    drawing_c(pc)
    mpc = {"items": [{"item": "edge", "measure": "length", "layers": ["EDGE"]}]}
    rc = T.measure_qto(str(pc), mapping=mpc, output_dir=str(img))
    prov = (rc.get("provisional_items") or rc.get("items"))[0]["quantity"]
    rows.append({"drawing": "C", "item": "edge summed plan length incl. 4 m overlap (m)", "truth": 23.0,
                 "naive": round(naive_line_sum(pc, "EDGE"), 4), "reasonable_ezdxf": round(reasonable_ezdxf(pc, "EDGE"), 4),
                 "ours": prov,
                 "ours_status": rc["status"] + " (" + ",".join(c["code"] for c in rc.get("confirmation_required", []))
                 + "); warnings: " + ",".join(w["code"] for w in rc["warnings"])})
    if rc.get("proof_image"):
        shutil.copyfile(rc["proof_image"], img / "C_needs_confirmation_proof.png")

    for row in rows:
        row["naive_error_pct"] = pct(row["naive"], row["truth"])
        row["reasonable_error_pct"] = pct(row["reasonable_ezdxf"], row["truth"])
        row["ours_error_pct"] = pct(row["ours"], row["truth"])

    traps = []
    traps.append({"trap": "B: unitless drawing measured without confirmed unit", "status": r0["status"],
                  "stopped": r0["status"] == "needs_confirmation"})
    traps.append({"trap": "C: non-zero Z without z_mode", "status": rc["status"], "stopped": rc["status"] == "needs_confirmation"})
    rd = T.measure_qto(str(pa), mapping={"items": [MAP_A["items"][0]]}, exclude_duplicates=False, proof=False)
    traps.append({"trap": "A: duplicates kept without acceptance", "status": rd["status"],
                  "stopped": rd["status"] == "needs_confirmation"})
    fake = work / "no_converter.dwg"
    fake.write_bytes(b"AC1032" + b"\0" * 128)
    saved = os.environ.get("PATH", "")
    os.environ["PATH"] = str(work / "empty")
    rn = T.inspect_source(str(fake))
    os.environ["PATH"] = saved
    traps.append({"trap": "DWG with no converter installed", "status": rn["status"], "error_code": rn.get("error_code"),
                  "stopped": rn["status"] == "error"})

    summary = {"rows": rows, "traps": traps, "report": {k: rep.get(k) for k in ("xlsx_path", "html_path", "status")},
               "notes": ["Synthetic drawings only.",
                         "Vision-LLM reading was not benchmarked in this run.",
                         "Drawing C: the union length would be 19. The tool does not merge partial overlaps; it warns PARTIAL_OVERLAP and asks about Z instead of returning ok."]}
    (out / "benchmark_results.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    md = ["| drawing | item | truth | naive | naive err % | reasonable ezdxf | err % | ours | ours err % | ours status |",
          "|---|---|---|---|---|---|---|---|---|---|"]
    for x in rows:
        md.append(f"| {x['drawing']} | {x['item']} | {x['truth']} | {x['naive']} | {x['naive_error_pct']} | {x['reasonable_ezdxf']} | {x['reasonable_error_pct']} | {x['ours']} | {x['ours_error_pct']} | {x['ours_status']} |")
    md += ["", "| trap | status | stopped instead of ok |", "|---|---|---|"]
    for t in traps:
        md.append(f"| {t['trap']} | {t['status']} {t.get('error_code') or ''} | {t['stopped']} |")
    (out / "benchmark_results.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print("\n".join(md))


if __name__ == "__main__":
    main()
