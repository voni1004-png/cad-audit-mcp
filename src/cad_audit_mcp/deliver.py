"""cad-audit-mcp v0.2 deliverables: dxf_auto_fix, dxf_to_boq_xlsx, dxf_qa_report_html.

All inputs are synthetic or user-local DXF files. Outputs are always new files; the
source drawing is never modified.
"""

from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import html
import io
import math
import os
import re
import shutil
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import ezdxf
from ezdxf.math import Vec3

from . import __version__
from . import engine as E
from .security import (
    SecurityError,
    atomic_write_bytes,
    atomic_write_text,
    validate_output_dir,
    validate_path,
)

SCHEMA_VERSION = "1.0"

_NEXT_OK = {
    "auto_fix": "Open the *_clean.dxf copy in CAD and review it; run cad_audit on it to confirm which issues remain.",
    "boq": "Open the XLSX: per-row 단가/금액 and totals are formulas, so editing a unit price recalculates the sheet.",
    "report": "Open the HTML report in a browser (images are embedded) and review the remaining issues before delivery.",
}
_NEXT_ERR = {
    "FILE_NOT_FOUND": "Check that the .dxf path exists and is spelled correctly, then retry.",
    "INVALID_EXTENSION": "Pass a local .dxf file (convert DWG to DXF first) or fix the output extension.",
    "INVALID_DXF": "The file could not be parsed as DXF; re-export it as ASCII DXF and retry.",
    "OUTPUT_EXISTS": "Choose another output_path/output_dir, or pass overwrite=true to replace the previous output (the source drawing is never overwritten).",
    "WOULD_OVERWRITE_SOURCE": "Choose an output path different from the source drawing.",
    "INVALID_ARGUMENT": "Fix the argument named in the message and retry.",
    "INVALID_LAYER_NAME": "Use a layer name without forbidden characters (angle brackets, slashes, quotes, colon, semicolon, etc.).",
    "PATH_OUTSIDE_ALLOWED_DIRS": "Use a path inside CAD_AUDIT_ALLOWED_DIRS or extend that allow-list.",
}


def finish(res: dict[str, Any], tool: str, ok_step: str | None = None) -> dict[str, Any]:
    """Add schema_version and next_step (machine-friendly output)."""
    out: dict[str, Any] = {"schema_version": SCHEMA_VERSION}
    out.update(res)
    if res.get("ok"):
        out.setdefault("next_step", ok_step or _NEXT_OK.get(tool, "Done."))
    else:
        err = res.get("error") or {}
        code = err.get("code") if isinstance(err, dict) else None
        out.setdefault("error_code", code or "ERROR")
        out.setdefault("next_step", _NEXT_ERR.get(code or "", "Check the error code and message, fix the input, then retry."))
    return out


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _exists_any(p: Path) -> bool:
    return p.exists() or p.is_symlink()


def _free_path(base: Path, suffix_tag: str, ext: str) -> Path:
    cand = base.with_name(f"{base.stem}{suffix_tag}{ext}")
    n = 2
    while _exists_any(cand):
        cand = base.with_name(f"{base.stem}{suffix_tag}_{n}{ext}")
        n += 1
    return cand


def _same_file(a: Path, b: Path) -> bool:
    try:
        return a.exists() and b.exists() and os.path.samefile(a, b)
    except OSError:
        return False


def _pick_output(src: Path, output_path: str | None, output_dir: str | None, tag: str, ext: str,
                 overwrite: bool) -> Path:
    """Choose a new output path. Never the source; never an existing file unless overwrite=true.

    The final candidate is always passed through validate_path (symlink, allowed dirs, extension checks).
    """
    if output_path and output_dir:
        raise E.CadAuditError("INVALID_ARGUMENT", "Pass either output_path or output_dir, not both.")
    if output_path:
        cand = Path(str(output_path))
    else:
        if output_dir:
            d = validate_output_dir(output_dir, src.parent)
            base = d / src.name
        else:
            base = src
        cand = base.with_name(f"{base.stem}{tag}{ext}")
        if not overwrite:
            cand = _free_path(base, tag, ext)
    out = validate_path(str(cand), must_exist=False, allowed_extensions=frozenset({ext}))
    if out.resolve() == src.resolve() or _same_file(out, src):
        raise E.CadAuditError("WOULD_OVERWRITE_SOURCE", "Output path is the source drawing; the source is never overwritten.")
    if out.is_symlink():
        raise SecurityError("SYMLINK_FORBIDDEN", "Refusing to write through a symlink.")
    if out.exists() and out.is_dir():
        raise E.CadAuditError("OUTPUT_EXISTS", f"Output path is a directory: {out.name}")
    if _exists_any(out) and not overwrite:
        raise E.CadAuditError("OUTPUT_EXISTS", f"Output already exists: {out.name}")
    return out


def _save_doc_atomic(doc, target: Path) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{target.stem}.", suffix=".dxf", dir=str(target.parent))
    os.close(fd)
    try:
        doc.saveas(tmp)
        # verify the temp file re-opens before publishing it
        ezdxf.readfile(tmp)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# dxf_auto_fix
# ---------------------------------------------------------------------------

FIX_ACTIONS = ("zero_length", "duplicates", "layer0")
_LAYER0_SKIP = {"VIEWPORT"}
_INVALID_LAYER_CHARS = re.compile(r'[<>/\\":;?*|=,`\x00-\x1f\x7f]')


def _zero_length_reason(e, tol: float) -> str | None:
    t = e.dxftype()
    try:
        if t == "LINE":
            ln = (Vec3(e.dxf.end) - Vec3(e.dxf.start)).magnitude
            return f"LINE length {ln:.3g}" if ln <= tol else None
        if t in ("CIRCLE", "ARC"):
            r = float(e.dxf.radius)
            if r <= tol:
                return f"{t} radius {r:.3g}"
            if t == "ARC" and r * E._arc_sweep(e) <= tol:
                return "ARC zero sweep"
            return None
        if t == "POLYLINE" and (e.is_poly_face_mesh or e.is_polygon_mesh):
            return None  # meshes have no meaningful "length"; never delete them as zero-length
        if t in ("LWPOLYLINE", "POLYLINE"):
            m = E.entity_measure(e)
            npts = len(list(e.vertices)) if t == "POLYLINE" else len(e)
            if npts >= 2 and m["length"] <= tol:
                return f"{t} zero total length"
            if npts < 2:
                return f"{t} has fewer than 2 vertices"
    except Exception:
        return None
    return None


def _entity_counts(doc) -> dict[str, Any]:
    ents = list(doc.modelspace())
    return {
        "modelspace_entities": len(ents),
        "by_type": dict(sorted(Counter(e.dxftype() for e in ents).items())),
        "on_layer_0": sum(1 for e in ents if e.dxf.layer == "0" and e.dxftype() not in _LAYER0_SKIP),
    }


def _same_layer_duplicate_groups(doc, tol: float) -> int:
    """Number of duplicate clusters that still contain 2+ identical entities on the same layer."""
    cands = []
    for e in doc.modelspace():
        if e.dxftype() == "LINE" and (Vec3(e.dxf.end) - Vec3(e.dxf.start)).magnitude <= tol:
            continue
        if e.dxftype() == "POLYLINE" and (e.is_poly_face_mesh or e.is_polygon_mesh):
            continue
        cands.append(e)
    n = 0
    for cluster in E._find_duplicates(cands, tol):
        counts = Counter(c.dxf.layer for c in cluster)
        if any(v >= 2 for v in counts.values()):
            n += 1
    return n


def auto_fix(
    file_path: str,
    output_path: str | None = None,
    output_dir: str | None = None,
    actions: list[str] | None = None,
    tolerance: float = 1e-3,
    layer0_target: str = "LAYER0_MOVED",
    remove_cross_layer_duplicates: bool = False,
    dry_run: bool = False,
    overwrite: bool = False,
) -> dict[str, Any]:
    try:
        path, doc = E.load_dxf(file_path)
        tol = float(tolerance)
        if not (0 < tol < 1e6):
            raise E.CadAuditError("INVALID_ARGUMENT", "tolerance must be a positive number")
        if actions is None:
            acts = list(FIX_ACTIONS)
        else:
            acts = list(dict.fromkeys(actions))
            if not acts:
                raise E.CadAuditError("INVALID_ARGUMENT", f"actions is empty; omit it for all actions or pass some of {list(FIX_ACTIONS)}.")
        unknown = [a for a in acts if a not in FIX_ACTIONS]
        if unknown:
            raise E.CadAuditError("INVALID_ARGUMENT", f"Unknown actions: {unknown}. Valid: {list(FIX_ACTIONS)}")
        target_layer = (layer0_target or "").strip()
        if "layer0" in acts and (not target_layer or target_layer == "0" or len(target_layer) > 255
                                 or _INVALID_LAYER_CHARS.search(target_layer)):
            raise E.CadAuditError("INVALID_LAYER_NAME", f"Invalid layer0_target: {layer0_target!r}")
        out = None if dry_run else _pick_output(path, output_path, output_dir, "_clean", ".dxf", overwrite)
    except (SecurityError, E.CadAuditError, ValueError, TypeError) as exc:
        return finish(E._err(exc), "auto_fix")

    src_hash = _sha256(path)
    before = _entity_counts(doc)
    audit_before = E.audit(str(path), rules=None, tolerance=tol, max_crops=0)
    msp = doc.modelspace()
    changes: list[dict[str, Any]] = []
    removed_zero = 0
    removed_dups = 0
    skipped_cross: list[dict[str, Any]] = []
    moved_layer0 = 0

    def rec(action: str, e, **extra):
        item = {"action": action, "handle": e.dxf.handle, "type": e.dxftype(), "layer": e.dxf.layer}
        a = E._entity_anchor(e)
        item["location"] = [E._r(a[0]), E._r(a[1])] if a else None
        item.update(extra)
        changes.append(item)

    # 1) zero-length
    if "zero_length" in acts:
        for e in list(msp):
            why = _zero_length_reason(e, tol)
            if why:
                rec("remove_zero_length", e, reason=why)
                removed_zero += 1
                msp.delete_entity(e)

    # 2) layer 0 (before duplicate removal so that a layer-0 copy moved onto layer0_target
    #    is seen as a same-layer duplicate of an existing copy there)
    if "layer0" in acts:
        on0 = [e for e in msp if e.dxf.layer == "0" and e.dxftype() not in _LAYER0_SKIP]
        if on0:
            if target_layer not in doc.layers and not dry_run:
                doc.layers.add(target_layer, color=7)
            for e in on0:
                rec("move_from_layer_0", e, new_layer=target_layer)
                moved_layer0 += 1
                e.dxf.layer = target_layer  # in-memory only when dry_run (nothing is saved)

    # 3) duplicates (same geometry as cad_audit duplicate_entity)
    if "duplicates" in acts:
        cands = []
        for e in msp:
            if e.dxftype() == "LINE" and (Vec3(e.dxf.end) - Vec3(e.dxf.start)).magnitude <= tol:
                continue
            if e.dxftype() == "POLYLINE" and (e.is_poly_face_mesh or e.is_polygon_mesh):
                continue
            cands.append(e)
        for cluster in E._find_duplicates(cands, tol):
            cluster = sorted(cluster, key=lambda x: x.dxf.handle or "")
            if remove_cross_layer_duplicates:
                keep = next((c for c in cluster if c.dxf.layer != "0"), cluster[0])
                for c in cluster:
                    if c is keep:
                        continue
                    rec("remove_duplicate", c, kept_handle=keep.dxf.handle)
                    removed_dups += 1
                    msp.delete_entity(c)
                continue
            # default: remove duplicates within each layer; keep one representative per layer
            by_layer: dict[str, list] = defaultdict(list)
            for c in cluster:
                by_layer[c.dxf.layer].append(c)
            for _layer, members in by_layer.items():
                keep = members[0]
                for c in members[1:]:
                    rec("remove_duplicate", c, kept_handle=keep.dxf.handle)
                    removed_dups += 1
                    msp.delete_entity(c)
            if len(by_layer) > 1:
                skipped_cross.append({"type": cluster[0].dxftype(),
                                      "handles": [members[0].dxf.handle for members in by_layer.values()],
                                      "layers": sorted(by_layer)})

    after = _entity_counts(doc)
    result: dict[str, Any] = {
        "ok": True,
        "file": path.name,
        "dry_run": bool(dry_run),
        "actions": acts,
        "tolerance": tol,
        "source_sha256": src_hash,
        "source_unchanged": _sha256(path) == src_hash,
        "before": before,
        "after": after,
        "summary": {
            "removed_zero_length": removed_zero,
            "removed_duplicates": removed_dups,
            "moved_from_layer_0": moved_layer0,
            "cross_layer_duplicate_groups_skipped": len(skipped_cross),
            "entities_removed_total": before["modelspace_entities"] - after["modelspace_entities"],
        },
        "changes": changes[:1000],
        "changes_truncated": len(changes) > 1000,
        "skipped_cross_layer_duplicates": skipped_cross[:100],
        "issues_before": audit_before.get("summary") if audit_before.get("ok") else None,
    }
    if dry_run:
        result["output_path"] = None
        result["note"] = "dry_run: nothing was written."
        return finish(result, "auto_fix", "Review 'changes'; call again with dry_run=false to write the *_clean.dxf copy.")
    try:
        _save_doc_atomic(doc, out)
    except Exception as exc:
        return finish({"ok": False, "error": {"code": "WRITE_FAILED", "message": f"{type(exc).__name__}: {exc}"}}, "auto_fix")

    # verification: re-open the written file and re-audit it
    reopened = ezdxf.readfile(str(out))
    ver_counts = _entity_counts(reopened)
    audit_after = E.audit(str(out), rules=None, tolerance=tol, max_crops=0)
    same_layer_left = _same_layer_duplicate_groups(reopened, tol)
    by_rule_after = (audit_after.get("summary") or {}).get("by_rule", {}) if audit_after.get("ok") else {}
    expected_removed = removed_zero + removed_dups
    checks = {
        "reopened_ok": True,
        "entity_count_matches": ver_counts["modelspace_entities"] == before["modelspace_entities"] - expected_removed,
        "no_zero_length_left": ("zero_length" not in acts) or by_rule_after.get("zero_length_entity", 0) == 0,
        "reaudit_ok": bool(audit_after.get("ok")),
        "no_same_layer_duplicates_left": ("duplicates" not in acts) or same_layer_left == 0,
        "layer_0_cleared": ("layer0" not in acts) or ver_counts["on_layer_0"] == 0,
        "source_unchanged": _sha256(path) == src_hash,
    }
    result.update({
        "output_path": str(out),
        "after_on_disk": ver_counts,
        "issues_after": audit_after.get("summary") if audit_after.get("ok") else None,
        "verification": {"passed": all(checks.values()), "checks": checks},
        "source_unchanged": checks["source_unchanged"],
        "not_fixed": [
            "unclosed_polyline, non_zero_z and dim_text_override are reported by cad_audit but not changed automatically.",
            "Only exactly overlapping duplicates (within tolerance) are removed; partially overlapping collinear lines are not merged.",
            "When identical geometry lies on different layers, one copy per layer is kept (duplicates within each layer are removed) unless remove_cross_layer_duplicates=true.",
        ],
    })
    return finish(result, "auto_fix")


# ---------------------------------------------------------------------------
# dxf_to_boq_xlsx
# ---------------------------------------------------------------------------

_AREA_UNIT = "{u}²"
MODELSPACE_LABEL = "(modelspace)"


def _text(cell, value) -> None:
    """Write text coming from the DXF or the user as a literal string (never as a formula)."""
    s = "" if value is None else str(value)
    cell.value = s
    cell.data_type = "s"
    if s[:1] in ("=", "+", "-", "@", chr(9), chr(13)):
        cell.quotePrefix = True


def _case_groups(names) -> list[str]:
    """One representative per case-insensitive name (DXF names are case-insensitive; Excel '=' too)."""
    seen: dict[str, str] = {}
    for n in sorted(names):
        seen.setdefault(n.casefold(), n)
    return [seen[k] for k in sorted(seen)]


def _collect_rows(doc, include_blocks: bool, lf: float, af: float) -> tuple[list[dict[str, Any]], list[str]]:
    rows: list[dict[str, Any]] = []
    for e, top, depth in E.iter_modelspace(doc, expand_blocks=include_blocks):
        t = e.dxftype()
        if t == "INSERT":
            continue
        m = E.entity_measure(e)
        handle = getattr(e.dxf, "handle", None)
        src_handle = getattr(top.dxf, "handle", None) if top is not None else None
        rows.append({
            "handle": handle or "",
            "source_insert": src_handle or "",
            "type": t,
            "layer": e.dxf.layer,
            "block": top.dxf.name if top is not None else MODELSPACE_LABEL,
            "in_block": top is not None,
            "length": float(m["length"]) * lf,
            "area": float(m["area"]) * af,
        })
    for r in rows:
        r["basis"] = "면적" if r["area"] > 0 else ("길이" if r["length"] > 0 else "개수")
    return rows, list(dict.fromkeys(E.EXPANSION_WARNINGS))


def _block_counts(doc) -> list[dict[str, Any]]:
    counts: dict[str, dict[str, Any]] = {}
    for e, name, cnt in E._insert_instances(doc):
        b = counts.setdefault(name, {"block": name, "count": 0, "layers": Counter()})
        b["count"] += cnt
        b["layers"][e.dxf.layer] += cnt
    nested: Counter = Counter()
    for _e, name, cnt in E._insert_instances(doc):
        E._nested_counts(doc, name, cnt, 0, frozenset({name}), nested)
    out = []
    for name in sorted(set(counts) | {n for n in nested if not n.startswith("*")}):
        b = counts.get(name, {"block": name, "count": 0, "layers": Counter()})
        out.append({"block": name, "count": b["count"], "nested_total_count": b["count"] + nested.get(name, 0),
                    "layers": ", ".join(f"{k}:{v}" for k, v in sorted(b["layers"].items()))})
    return out


def boq_xlsx(
    file_path: str,
    output_path: str | None = None,
    output_dir: str | None = None,
    unit: str = "auto",
    assume_source_unit: str | None = None,
    include_blocks: bool = True,
    title: str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    try:
        path, doc = E.load_dxf(file_path)
        u = E._resolve_units(doc, unit, assume_source_unit)
        out = _pick_output(path, output_path, output_dir, "_boq", ".xlsx", overwrite)
    except (SecurityError, E.CadAuditError, ValueError, TypeError) as exc:
        return finish(E._err(exc), "boq")
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    except ImportError:
        return finish({"ok": False, "error": {"code": "MISSING_DEPENDENCY", "message": "openpyxl is required for XLSX output."}}, "boq")

    lf, af = u["length_factor"], u["area_factor"]
    ou = u["output_unit"]
    lu = ou
    au = _AREA_UNIT.format(u=ou)
    rows, expansion_warnings = _collect_rows(doc, include_blocks, lf, af)
    blocks = _block_counts(doc)
    label = "(modelspace)"
    names = {b["block"] for b in blocks} | {r["block"] for r in rows if r["in_block"]}
    while label in names:
        label = "_" + label
    model_label = label
    for r in rows:
        if not r["in_block"]:
            r["block"] = model_label

    bold = Font(bold=True)
    head_fill = PatternFill("solid", fgColor="DDEBF7")
    thin = Side(style="thin", color="999999")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    num3 = "#,##0.000"

    def header(ws, row, labels):
        for j, lab in enumerate(labels, 1):
            c = ws.cell(row, j, lab)
            c.font = bold
            c.fill = head_fill
            c.border = border
            c.alignment = Alignment(horizontal="center")

    wb = Workbook()
    ws_sum = wb.active
    ws_sum.title = "요약"
    ws_lay = wb.create_sheet("레이어별")
    ws_typ = wb.create_sheet("레이어x유형")
    ws_blk = wb.create_sheet("블록별")
    ws_det = wb.create_sheet("상세내역")

    # ---- 상세내역 (one row per primitive; plain values) ----
    det_head = ["번호", "핸들", "블록INSERT핸들", "유형", "레이어", "블록", f"길이({lu})", f"면적({au})", "수량 기준", "블록 내부"]
    ws_det.append(det_head)
    for i, r in enumerate(rows, 1):
        rr = i + 1
        ws_det.cell(rr, 1, i)
        _text(ws_det.cell(rr, 2), r["handle"])
        _text(ws_det.cell(rr, 3), r["source_insert"])
        _text(ws_det.cell(rr, 4), r["type"])
        _text(ws_det.cell(rr, 5), r["layer"])
        _text(ws_det.cell(rr, 6), r["block"])
        ws_det.cell(rr, 7, r["length"])
        ws_det.cell(rr, 8, r["area"])
        ws_det.cell(rr, 9, r["basis"])
        ws_det.cell(rr, 10, "예" if r["in_block"] else "아니오")
    n = len(rows)
    last = max(n + 1, 2)
    for c in ws_det[1]:
        c.font = bold
        c.fill = head_fill
    for rr in range(2, last + 1):
        ws_det.cell(rr, 7).number_format = num3
        ws_det.cell(rr, 8).number_format = num3
    for col, w in zip("ABCDEFGHIJ", (7, 10, 14, 12, 18, 16, 14, 14, 10, 10)):
        ws_det.column_dimensions[col].width = w
    ws_det.freeze_panes = "A2"
    D = "'상세내역'"

    def rng(col: str) -> str:
        return f"{D}!${col}$2:${col}${last}"

    # ---- 레이어별 (SUMPRODUCT formulas over 상세내역) ----
    layers = _case_groups({r["layer"] for r in rows})
    ws_lay["A1"] = f"레이어별 수량 집계 (단위: 길이 {lu}, 면적 {au})"
    ws_lay["A1"].font = Font(bold=True, size=12)
    header(ws_lay, 2, ["레이어", "객체수", f"길이({lu})", f"면적({au})", "길이 비율"])
    r0 = 3
    for k, lay in enumerate(layers):
        rr = r0 + k
        _text(ws_lay.cell(rr, 1), lay)
        ws_lay.cell(rr, 2, f'=SUMPRODUCT(({rng("E")}=A{rr})*1)')
        ws_lay.cell(rr, 3, f'=SUMPRODUCT(({rng("E")}=A{rr})*({rng("G")}))')
        ws_lay.cell(rr, 4, f'=SUMPRODUCT(({rng("E")}=A{rr})*({rng("H")}))')
    lay_total = r0 + len(layers)
    ws_lay.cell(lay_total, 1, "합계").font = bold
    for col in "BCD":
        ci = ord(col) - 64
        ws_lay.cell(lay_total, ci, f"=SUM({col}{r0}:{col}{lay_total - 1})" if layers else 0)
    for k in range(len(layers)):
        rr = r0 + k
        ws_lay.cell(rr, 5, f'=IF($C${lay_total}=0,0,C{rr}/$C${lay_total})')
        ws_lay.cell(rr, 5).number_format = "0.0%"
    for rr in range(r0, lay_total + 1):
        for cc in range(1, 6):
            ws_lay.cell(rr, cc).border = border
        ws_lay.cell(rr, 3).number_format = num3
        ws_lay.cell(rr, 4).number_format = num3
    for col, w in zip("ABCDE", (22, 10, 16, 16, 10)):
        ws_lay.column_dimensions[col].width = w

    # ---- 레이어x유형 (산출근거: 수량 x 단가 = 금액 formulas) ----
    lay_repr = {n.casefold(): n for n in layers}
    typ_repr = {n.casefold(): n for n in _case_groups({r["type"] for r in rows})}
    pairs = sorted({(lay_repr[r["layer"].casefold()], typ_repr[r["type"].casefold()], r["basis"]) for r in rows},
                   key=lambda x: (x[0].casefold(), x[1].casefold(), {"면적": 0, "길이": 1, "개수": 2}[x[2]]))
    ws_typ["A1"] = "산출근거표: 레이어·유형별 수량 (노란색 '단가' 칸을 입력하면 금액이 자동 계산됩니다)"
    ws_typ["A1"].font = Font(bold=True, size=12)
    header(ws_typ, 2, ["레이어", "유형", "객체수", f"길이({lu})", f"면적({au})", "수량 기준", "수량", "단가", "금액"])
    t0 = 3
    yellow = PatternFill("solid", fgColor="FFF2CC")
    for k, (lay, typ, basis) in enumerate(pairs):
        rr = t0 + k
        _text(ws_typ.cell(rr, 1), lay)
        _text(ws_typ.cell(rr, 2), typ)
        ws_typ.cell(rr, 6, basis)
        crit = f'({rng("E")}=A{rr})*({rng("D")}=B{rr})*({rng("I")}=F{rr})'
        ws_typ.cell(rr, 3, f'=SUMPRODUCT({crit}*1)')
        ws_typ.cell(rr, 4, f'=SUMPRODUCT({crit}*({rng("G")}))')
        ws_typ.cell(rr, 5, f'=SUMPRODUCT({crit}*({rng("H")}))')
        ws_typ.cell(rr, 7, f'=IF(F{rr}="면적",E{rr},IF(F{rr}="길이",D{rr},C{rr}))')
        ws_typ.cell(rr, 8).fill = yellow
        ws_typ.cell(rr, 9, f'=IF(H{rr}="",0,G{rr}*H{rr})')
    typ_total = t0 + len(pairs)
    ws_typ.cell(typ_total, 1, "합계").font = bold
    for col in "CDEI":  # column G mixes m², m and counts, so it is not summed
        ci = ord(col) - 64
        ws_typ.cell(typ_total, ci, f"=SUM({col}{t0}:{col}{typ_total - 1})" if pairs else 0)
    ws_typ.cell(typ_total, 7, "-")
    for rr in range(t0, typ_total + 1):
        for cc in range(1, 10):
            ws_typ.cell(rr, cc).border = border
        for cc in (4, 5, 7):
            ws_typ.cell(rr, cc).number_format = num3
        ws_typ.cell(rr, 9).number_format = "#,##0"
    for col, w in zip("ABCDEFGHI", (22, 16, 9, 14, 14, 9, 14, 10, 14)):
        ws_typ.column_dimensions[col].width = w

    # ---- 블록별 ----
    ws_blk["A1"] = (f"블록별 수량 집계 (블록 내부 기하 길이·면적은 삽입 축척 반영, 단위 {lu})" if include_blocks
                   else "블록별 수량 집계 (블록 전개 제외: 블록 내부 길이·면적은 산출하지 않음)")
    ws_blk["A1"].font = Font(bold=True, size=12)
    header(ws_blk, 2, ["블록", "삽입 개수", "중첩 포함 개수", "삽입 레이어(개수)", f"내부 길이({lu})", f"내부 면적({au})"])
    b0 = 3
    for k, b in enumerate(blocks):
        rr = b0 + k
        _text(ws_blk.cell(rr, 1), b["block"])
        ws_blk.cell(rr, 2, b["count"])
        ws_blk.cell(rr, 3, b["nested_total_count"])
        _text(ws_blk.cell(rr, 4), b["layers"])
        if include_blocks:
            ws_blk.cell(rr, 5, f'=SUMPRODUCT(({rng("F")}=A{rr})*({rng("J")}="예")*({rng("G")}))')
            ws_blk.cell(rr, 6, f'=SUMPRODUCT(({rng("F")}=A{rr})*({rng("J")}="예")*({rng("H")}))')
        else:
            ws_blk.cell(rr, 5, "-")
            ws_blk.cell(rr, 6, "-")
    rr = b0 + len(blocks)
    _text(ws_blk.cell(rr, 1), model_label)
    ws_blk.cell(rr, 2, "-")
    ws_blk.cell(rr, 3, "-")
    ws_blk.cell(rr, 5, f'=SUMPRODUCT(({rng("J")}="아니오")*({rng("G")}))')
    ws_blk.cell(rr, 6, f'=SUMPRODUCT(({rng("J")}="아니오")*({rng("H")}))')
    blk_total = rr + 1
    ws_blk.cell(blk_total, 1, "합계").font = bold
    ws_blk.cell(blk_total, 2, f"=SUM(B{b0}:B{rr - 1})" if blocks else 0)
    ws_blk.cell(blk_total, 5, f"=SUM(E{b0}:E{rr})")
    ws_blk.cell(blk_total, 6, f"=SUM(F{b0}:F{rr})")
    for r_ in range(b0, blk_total + 1):
        for cc in range(1, 7):
            ws_blk.cell(r_, cc).border = border
        ws_blk.cell(r_, 5).number_format = num3
        ws_blk.cell(r_, 6).number_format = num3
    for col, w in zip("ABCDEF", (20, 11, 15, 26, 16, 16)):
        ws_blk.column_dimensions[col].width = w

    # ---- 요약 ----
    _text(ws_sum["A1"], title or f"산출근거 요약 - {path.name}")
    ws_sum["A1"].font = Font(bold=True, size=14)
    meta = [
        ("원본 파일", path.name),
        ("도면 단위($INSUNITS)", u["source_unit"]),
        ("산출 단위", f"길이 {lu}, 면적 {au}"),
        ("블록 전개", "포함" if include_blocks else "제외"),
        ("생성", f"cad-audit-mcp {__version__} / {_dt.datetime.now().strftime('%Y-%m-%d %H:%M')}"),
    ]
    for k, (a, b) in enumerate(meta, 3):
        ws_sum.cell(k, 1, a).font = bold
        _text(ws_sum.cell(k, 2), b)
    header(ws_sum, 9, ["항목", "값", "단위"])
    summary_rows = [
        ("상세 객체 수", f"=COUNTA({rng('A')})" if n else "=0", "개"),
        ("총 길이", f"='레이어별'!C{lay_total}", lu),
        ("총 면적", f"='레이어별'!D{lay_total}", au),
        ("레이어 수", f"=COUNTA('레이어별'!A{r0}:A{lay_total - 1})" if layers else "=0", "개"),
        ("블록 삽입 개수", f"='블록별'!B{blk_total}", "개"),
        ("금액 합계(단가 입력 시)", f"='레이어x유형'!I{typ_total}", ""),
    ]
    for k, (a, fml, un) in enumerate(summary_rows, 10):
        ws_sum.cell(k, 1, a)
        ws_sum.cell(k, 2, fml)
        ws_sum.cell(k, 3, un)
        for cc in range(1, 4):
            ws_sum.cell(k, cc).border = border
    ws_sum["B11"].number_format = num3
    ws_sum["B12"].number_format = num3
    ws_sum["B15"].number_format = "#,##0"
    notes = [
        "주의:",
        "- 총 면적은 닫힌 폴리선과 해치 면적을 각각 더합니다(같은 구역의 경계선+해치는 중복 계산될 수 있음). '레이어x유형' 시트에서 유형별로 확인하세요.",
        "- 총 길이에는 원 둘레와 닫힌 도형의 둘레가 포함됩니다.",
        "- 중복선이 있으면 길이가 이중 계산됩니다. 먼저 dxf_auto_fix로 정리한 *_clean.dxf를 쓰세요.",
    ] + [f"- {w}" for w in u["unit_warnings"]]
    for k, s in enumerate(notes, 17):
        ws_sum.cell(k, 1, s)
    ws_sum.column_dimensions["A"].width = 26
    ws_sum.column_dimensions["B"].width = 40
    ws_sum.column_dimensions["C"].width = 10

    for ws in wb.worksheets:
        ws.page_setup.orientation = "landscape"
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.print_title_rows = "1:2" if ws.title != "요약" else None
    wb.calculation.fullCalcOnLoad = True

    buf = io.BytesIO()
    wb.save(buf)
    try:
        atomic_write_bytes(out, buf.getvalue())
    except OSError as exc:
        return finish({"ok": False, "error": {"code": "WRITE_FAILED", "message": str(exc)}}, "boq")

    by_layer: dict[str, dict[str, float]] = defaultdict(lambda: {"count": 0, "length": 0.0, "area": 0.0})
    lay_json = {n.casefold(): n for n in layers}
    for r in rows:
        g = by_layer[lay_json.get(r["layer"].casefold(), r["layer"])]
        g["count"] += 1
        g["length"] += r["length"]
        g["area"] += r["area"]
    result = {
        "ok": True,
        "file": path.name,
        "output_path": str(out),
        "units": {k: u[k] for k in ("source_insunits", "source_unit", "output_unit")},
        "length_unit": lu,
        "area_unit": au,
        "unit_warnings": u["unit_warnings"],
        "include_blocks": include_blocks,
        "sheets": ["요약", "레이어별", "레이어x유형", "블록별", "상세내역"],
        "detail_rows": n,
        "layers": [{"layer": k, "count": int(v["count"]), "length": E._r(v["length"]), "area": E._r(v["area"])}
                   for k, v in sorted(by_layer.items())],
        "blocks": blocks,
        "totals": {
            "entities": n,
            "length": E._r(sum(r["length"] for r in rows)),
            "area": E._r(sum(r["area"] for r in rows)),
            "block_inserts": sum(b["count"] for b in blocks),
        },
        "formula_sheets": ["요약", "레이어별", "레이어x유형", "블록별"],
        "notes": [
            "Layer/type/block totals are Excel formulas (SUMPRODUCT exact matches, so layer names containing ~ * ? are not treated as wildcards) over the 상세내역 sheet.",
            "Areas of closed polylines and hatches are summed separately.",
        ],
    }
    if expansion_warnings:
        result["expansion_warnings"] = expansion_warnings[:50]
    return finish(result, "boq")


# ---------------------------------------------------------------------------
# dxf_qa_report_html
# ---------------------------------------------------------------------------

_RULE_KO = {
    "zero_length_entity": "길이 0 객체",
    "duplicate_entity": "중복 객체",
    "unclosed_polyline": "닫히지 않은 폴리선",
    "entities_on_layer_0": "0 레이어 객체",
    "empty_layers": "빈 레이어",
    "non_zero_z": "Z≠0 객체",
    "dim_text_override": "치수 문자 수정",
}
_SEV_KO = {"error": "오류", "warning": "경고", "info": "정보"}


def _img_data_uri(p: str | Path | None) -> str | None:
    if not p:
        return None
    try:
        data = Path(p).read_bytes()
    except OSError:
        return None
    return "data:image/png;base64," + base64.b64encode(data).decode("ascii")


def _fmt(x: float) -> str:
    return f"{x:,.3f}".rstrip("0").rstrip(".") if x else "0"


def qa_report_html(
    file_path: str,
    output_path: str | None = None,
    output_dir: str | None = None,
    tolerance: float = 1e-3,
    max_crops: int = 12,
    unit: str = "auto",
    assume_source_unit: str | None = None,
    language: str = "ko",
    title: str | None = None,
    compare_with: str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    tmpdir = None
    try:
        path, doc = E.load_dxf(file_path)
        if language not in ("ko", "en"):
            raise E.CadAuditError("INVALID_ARGUMENT", "language must be 'ko' or 'en'")
        tolerance = float(tolerance)
        if not (0 < tolerance < 1e6):
            raise E.CadAuditError("INVALID_ARGUMENT", "tolerance must be a positive number")
        max_crops = int(max_crops)
        if not (0 <= max_crops <= 24):
            raise E.CadAuditError("INVALID_ARGUMENT", "max_crops must be between 0 and 24")
        E._resolve_units(doc, unit, assume_source_unit)
        cmp_path = None
        if compare_with:
            cmp_path, _cmp_doc = E.load_dxf(compare_with)
        out = _pick_output(path, output_path, output_dir, "_qa_report", ".html", overwrite)
    except (SecurityError, E.CadAuditError, ValueError, TypeError) as exc:
        return finish(E._err(exc), "report")

    ko = language == "ko"
    try:
        # scratch dir next to the (already validated) output, so CAD_AUDIT_ALLOWED_DIRS still permits it
        tmpdir = Path(tempfile.mkdtemp(prefix=".cadqa_", dir=str(out.parent)))
        aud = E.audit(str(path), output_dir=str(tmpdir / "crops"), tolerance=tolerance, max_crops=max_crops)
        if not aud.get("ok"):
            return finish(aud, "report")
        bom = E.extract_bom(str(path), group_by="layer", unit=unit, assume_source_unit=assume_source_unit)
        blocks = _block_counts(doc)
        prev = E.render_preview(str(path), str(tmpdir / "overview.png"), dpi=100)
        cmp_aud = E.audit(str(cmp_path), rules=None, tolerance=tolerance, max_crops=0) if cmp_path else None
        cmp_prev = E.render_preview(str(cmp_path), str(tmpdir / "compare.png"), dpi=100) if cmp_path else None

        esc = html.escape
        L = (lambda k, e: k if ko else e)
        sev_color = {"error": "#c62828", "warning": "#ef6c00", "info": "#1565c0"}
        gate = bool(aud["gate_passed"])
        summ = aud["summary"]
        parts: list[str] = []
        parts.append("<!DOCTYPE html><html lang=\"%s\"><head><meta charset=\"utf-8\">" % language)
        parts.append("<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">")
        parts.append(f"<title>{esc(title or (L('도면 검수 보고서', 'Drawing QA report') + ' - ' + path.name))}</title>")
        parts.append("""<style>
body{font-family:'Malgun Gothic','Apple SD Gothic Neo','Noto Sans KR',Arial,sans-serif;margin:24px;color:#222;max-width:1100px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;border-bottom:2px solid #ddd;padding-bottom:4px;margin-top:28px}
.meta{color:#555;font-size:13px}.badge{display:inline-block;padding:4px 12px;border-radius:14px;color:#fff;font-weight:bold}
table{border-collapse:collapse;width:100%;font-size:13px;margin-top:8px}th,td{border:1px solid #ccc;padding:5px 7px;text-align:left;vertical-align:top}
th{background:#eef3f8}td.num{text-align:right;font-variant-numeric:tabular-nums}
.cards{display:flex;gap:12px;flex-wrap:wrap;margin-top:10px}.card{border:1px solid #ddd;border-radius:8px;padding:10px 16px;min-width:110px}
.card b{display:block;font-size:20px}.imgs{display:flex;gap:14px;flex-wrap:wrap}.imgs figure{margin:0;border:1px solid #ddd;padding:6px;max-width:320px}
.imgs img{max-width:100%;height:auto}.ov img{max-width:100%;border:1px solid #ddd}td.sev{white-space:nowrap}figcaption{font-size:12px;color:#444;margin-top:4px}
.small{font-size:12px;color:#666}@media print{body{margin:8mm}}
</style></head><body>""")
        parts.append(f"<h1>{esc(title or L('도면 검수 보고서', 'Drawing QA report'))}</h1>")
        parts.append(f"<div class=meta>{esc(path.name)} · {L('생성', 'generated')} {_dt.datetime.now().strftime('%Y-%m-%d %H:%M')} · cad-audit-mcp {__version__}</div>")
        badge_txt = L("통과", "PASS") if gate else L("보완 필요", "FAIL")
        parts.append(f"<p><span class=badge style=\"background:{'#2e7d32' if gate else '#c62828'}\">{badge_txt}</span> "
                     f"<span class=small>{L('오류 또는 경고가 하나라도 있으면 보완 필요로 판정합니다.', 'Any error or warning marks the drawing as FAIL; info items do not.')}</span></p>")

        bs = summ["by_severity"]
        parts.append("<div class=cards>")
        for key, lab in (("error", L("오류", "Errors")), ("warning", L("경고", "Warnings")), ("info", L("정보", "Info"))):
            parts.append(f"<div class=card style=\"border-top:4px solid {sev_color[key]}\"><b>{bs.get(key, 0)}</b>{lab}</div>")
        parts.append(f"<div class=card><b>{summ['issues_total']}</b>{L('전체 지적', 'Total issues')}</div>")
        parts.append(f"<div class=card><b>{esc(str(aud['units']))}</b>{L('도면 단위', 'Drawing units')}</div></div>")

        if cmp_aud and cmp_aud.get("ok"):
            parts.append(f"<h2>{L('정리 전·후 비교', 'Before / after comparison')}</h2>")
            parts.append(f"<table><tr><th></th><th>{esc(cmp_path.name)}</th><th>{esc(path.name)}</th></tr>")
            parts.append(f"<tr><td>{L('파일', 'File')}</td><td>{esc(cmp_path.name)}</td><td>{esc(path.name)}</td></tr>")
            parts.append(f"<tr><td>{L('판정', 'Gate')}</td><td>{L('통과','PASS') if cmp_aud['gate_passed'] else L('보완 필요','FAIL')}</td><td>{badge_txt}</td></tr>")
            rules_all = sorted(set(cmp_aud["summary"]["by_rule"]) | set(summ["by_rule"]))
            for rl in rules_all:
                nm = _RULE_KO.get(rl, rl) if ko else rl
                parts.append(f"<tr><td>{esc(nm)}</td><td class=num>{cmp_aud['summary']['by_rule'].get(rl, 0)}</td><td class=num>{summ['by_rule'].get(rl, 0)}</td></tr>")
            parts.append("</table><div class=imgs>")
            u1 = _img_data_uri(cmp_prev.get("path")) if cmp_prev and cmp_prev.get("ok") else None
            u2 = _img_data_uri(prev.get("path")) if prev.get("ok") else None
            if u1:
                parts.append(f"<figure><img src=\"{u1}\" alt=\"before\"><figcaption>{esc(cmp_path.name)}</figcaption></figure>")
            if u2:
                parts.append(f"<figure><img src=\"{u2}\" alt=\"after\"><figcaption>{esc(path.name)}</figcaption></figure>")
            parts.append("</div>")
        else:
            ov = _img_data_uri(prev.get("path")) if prev.get("ok") else None
            if ov:
                parts.append(f"<h2>{L('도면 전체 보기', 'Drawing overview')}</h2><div class=ov><img src=\"{ov}\" alt=\"overview\"></div>")

        # issues table
        parts.append(f"<h2>{L('지적 사항', 'Issues')}</h2>")
        issues = aud["issues"]
        if not issues:
            parts.append(f"<p>{L('지적 사항이 없습니다.', 'No issues found.')}</p>")
        else:
            parts.append("<table><tr><th>#</th><th>" + L("구분", "Severity") + "</th><th>" + L("항목", "Rule") +
                         "</th><th>" + L("객체", "Entity") + "</th><th>" + L("레이어", "Layer") + "</th><th>" + L("좌표", "Location") +
                         "</th><th>" + L("내용", "Message") + "</th><th>" + L("조치 방법", "Fix hint") + "</th></tr>")
            for k, it in enumerate(issues, 1):
                loc = f"({it['location'][0]}, {it['location'][1]})" if it.get("location") else ""
                sev = _SEV_KO.get(it["severity"], it["severity"]) if ko else it["severity"]
                rule = _RULE_KO.get(it["rule"], it["rule"]) if ko else it["rule"]
                ent = f"{it.get('type') or ''} {it.get('handle') or ''}".strip()
                parts.append(
                    f"<tr><td>{k}</td><td style=\"color:{sev_color.get(it['severity'], '#000')};font-weight:bold\" class=sev>{esc(sev)}</td>"
                    f"<td>{esc(rule)}</td><td>{esc(ent)}</td><td>{esc(str(it.get('layer') or ''))}</td><td>{esc(loc)}</td>"
                    f"<td>{esc(it['message'])}</td><td class=small>{esc(it['fix_hint'])}</td></tr>")
            parts.append("</table>")
            if aud.get("issues_truncated"):
                parts.append(f"<p class=small>{L('지적 목록은 일부만 표시됩니다.', 'Issue list truncated.')} ({len(issues)}/{aud.get('issues_total')})</p>")

        crops = aud.get("defect_crops") or []
        embedded = 0
        if crops:
            parts.append(f"<h2>{L('결함 위치 확대 이미지', 'Defect crops')}</h2><div class=imgs>")
            for c in crops:
                uri = _img_data_uri(c["path"])
                if not uri:
                    continue
                embedded += 1
                rule = _RULE_KO.get(c["rule"], c["rule"]) if ko else c["rule"]
                parts.append(f"<figure><img src=\"{uri}\" alt=\"crop {c['index']}\"><figcaption>#{c['index']} {esc(rule)}"
                             f"{(' · ' + esc(str(c['handle']))) if c.get('handle') else ''}</figcaption></figure>")
            parts.append("</div>")
            parts.append(f"<p class=small>{L('빨간 원이 결함 위치입니다. 확대 이미지는 우선순위가 높은 결함 일부만 보여 줍니다.', 'Red circles mark defect locations; crops show a prioritized subset of defects.')}</p>")

        # quantities
        warnings: list[str] = []
        if not bom.get("ok"):
            warnings.append("quantity table unavailable: " + str((bom.get("error") or {}).get("message", "BOM failed")))
            parts.append(f"<p class=small>{L('수량표를 만들지 못했습니다.', 'Quantity table unavailable.')}</p>")
        if cmp_path and not (cmp_aud and cmp_aud.get("ok")):
            warnings.append("compare_with could not be audited; comparison omitted")
        if bom.get("ok"):
            lu, au = bom["length_unit"], bom["area_unit"].replace("^2", "²")
            parts.append(f"<h2>{L('레이어별 수량', 'Quantities by layer')}</h2>")
            parts.append(f"<table><tr><th>{L('레이어', 'Layer')}</th><th>{L('객체수', 'Entities')}</th><th>{L('길이', 'Length')} ({esc(lu)})</th><th>{L('면적', 'Area')} ({esc(au)})</th></tr>")
            for g in bom["groups"]:
                parts.append(f"<tr><td>{esc(g['group'])}</td><td class=num>{g['entity_count']}</td><td class=num>{_fmt(g['length'])}</td><td class=num>{_fmt(g['area'])}</td></tr>")
            t = bom["totals"]
            parts.append(f"<tr><th>{L('합계', 'Total')}</th><th class=num>{t['entities']}</th><th class=num>{_fmt(t['length'])}</th><th class=num>{_fmt(t['area'])}</th></tr></table>")
            parts.append(f"<p class=small>{L('면적은 닫힌 폴리선과 해치를 각각 더합니다. 중복선이 있으면 길이가 이중 계산됩니다.', 'Areas of closed polylines and hatches are summed separately; duplicate lines double-count lengths.')}</p>")
            for w in bom.get("unit_warnings", []):
                parts.append(f"<p class=small>{esc(w)}</p>")
        if blocks:
            parts.append(f"<h2>{L('블록 수량', 'Block counts')}</h2><table><tr><th>{L('블록', 'Block')}</th><th>{L('삽입 개수', 'Inserts')}</th><th>{L('중첩 포함', 'Incl. nested')}</th><th>{L('삽입 레이어', 'Insert layers')}</th></tr>")
            for b in blocks:
                parts.append(f"<tr><td>{esc(b['block'])}</td><td class=num>{b['count']}</td><td class=num>{b['nested_total_count']}</td><td>{esc(b['layers'])}</td></tr>")
            parts.append("</table>")

        parts.append(f"<h2>{L('검사 기준', 'Rules checked')}</h2><p class=small>" + esc(", ".join(
            (_RULE_KO.get(r_, r_) if ko else r_) for r_ in aud["rules_checked"])) +
            f" · tolerance={aud['tolerance']}</p>")
        parts.append(f"<p class=small>{L('이 보고서는 cad-audit-mcp가 DXF 기하를 직접 계산해 생성했습니다. 최종 판단은 담당자가 도면을 확인해 내려 주세요.', 'Generated by cad-audit-mcp from DXF geometry. Final judgement rests with the responsible engineer.')}</p>")
        parts.append("</body></html>")
        try:
            atomic_write_text(out, "\n".join(parts))
        except OSError as exc:
            return finish({"ok": False, "error": {"code": "WRITE_FAILED", "message": str(exc)}}, "report")
    finally:
        if tmpdir is not None:
            shutil.rmtree(tmpdir, ignore_errors=True)

    result = {
        "ok": True,
        "file": path.name,
        "output_path": str(out),
        "language": language,
        "gate_passed": gate,
        "summary": summ,
        "units": aud["units"],
        "defect_crops_embedded": embedded,
        "issues_listed": len(aud["issues"]),
        "quantities": {"length_unit": bom.get("length_unit"), "area_unit": bom.get("area_unit"),
                       "totals": bom.get("totals"), "layers": len(bom.get("groups", []))},
        "blocks": blocks,
        "compare_with": cmp_path.name if cmp_path else None,
        "self_contained": True,
    }
    if warnings:
        result["warnings"] = warnings
    if cmp_aud and cmp_aud.get("ok"):
        result["compare_summary"] = cmp_aud["summary"]
    return finish(result, "report")


def _guard(tool: str, fn):
    """Turn unexpected runtime failures into the structured error schema."""
    import functools

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except (SecurityError, E.CadAuditError) as exc:
            return finish(E._err(exc), tool)
        except Exception as exc:  # noqa: BLE001 - report, never crash the MCP server
            return finish({"ok": False, "error": {"code": "INTERNAL_ERROR",
                                                  "message": f"{type(exc).__name__}: {exc}"}},
                          tool, None) | {"next_step": "Unexpected failure; check that the DXF opens in CAD and retry. If it persists, report the error message."}
    return wrapper


auto_fix = _guard("auto_fix", auto_fix)
boq_xlsx = _guard("boq", boq_xlsx)
qa_report_html = _guard("report", qa_report_html)
