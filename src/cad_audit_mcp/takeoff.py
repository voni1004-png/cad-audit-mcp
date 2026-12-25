"""v0.3 trustworthy takeoff workflow: inspect source, integrity audit, mapping proposal, measurement,
proof overlay, clean copy and BOQ report.

Status contract (all v0.3 tools):
  status = ok | warning | needs_confirmation | error
  ok     = true only when status == "ok"
When status is needs_confirmation, final numbers are not returned in "items"/"totals"; they are moved to
"provisional_items"/"provisional_totals" so an agent cannot quote them as confirmed.
"""

from __future__ import annotations

import fnmatch
import hashlib
import html
import json
import math
import os
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import ezdxf
from ezdxf.math import Vec3

from . import __version__
from . import deliver as D
from . import engine as E
from . import source as S
from .security import SecurityError, atomic_write_text, validate_output_dir, validate_path

SCHEMA_VERSION = "2.0"

PALETTE = ["#0072B2", "#E69F00", "#009E73", "#D55E00", "#CC79A7", "#56B4E9", "#F0E442", "#882255", "#44AA99", "#AA4499"]

ERROR_NEXT = {
    "FILE_NOT_FOUND": "Check that the drawing path exists and is spelled correctly, then retry.",
    "INVALID_EXTENSION": "Pass a local .dxf or .dwg file.",
    "UNSUPPORTED_FORMAT": "Pass a .dwg or .dxf exported from a CAD program.",
    "INVALID_DXF": "The drawing could not be parsed; re-export it as DXF and retry.",
    "DWG_CONVERTER_NOT_FOUND": S.NO_CONVERTER_HINT,
    "DWG_CONVERSION_FAILED": "Try the other converter with converter='oda' or converter='libredwg', or export DXF from your CAD program.",
    "INVALID_MAPPING": "Fix the mapping (see message). Call cad_propose_takeoff_map to get layer/block names and a draft mapping.",
    "MAPPING_REQUIRED": "Pass mapping={\"items\":[...]} or mapping_path=<json>. Call cad_propose_takeoff_map for a draft.",
    "TAKEOFF_NOT_FOUND": "Run cad_measure_qto first and pass the takeoff_id it returned.",
    "TAKEOFF_STALE": "The drawing changed after the takeoff was measured. Run cad_measure_qto again.",
    "TAKEOFF_UNCONFIRMED": "The takeoff is not confirmed (needs_confirmation). Resolve confirmation_required and measure again.",
    "OUTPUT_EXISTS": "Choose another output path, or pass overwrite=true (the source drawing is never overwritten).",
    "WOULD_OVERWRITE_SOURCE": "Choose an output path different from the source drawing.",
    "INVALID_ARGUMENT": "Fix the argument named in the message and retry.",
}


class TakeoffError(ValueError):
    def __init__(self, code: str, message: str, next_step: str | None = None) -> None:
        self.code = code
        self.message = message
        self.next_step = next_step
        super().__init__(f"[{code}] {message}")


def error_result(exc: Exception) -> dict[str, Any]:
    code = getattr(exc, "code", type(exc).__name__)
    nxt = getattr(exc, "next_step", None) or ERROR_NEXT.get(code, "Check the error code and message, fix the input, then retry.")
    return {"schema_version": SCHEMA_VERSION, "ok": False, "status": "error",
            "error": {"code": code, "message": getattr(exc, "message", str(exc))},
            "error_code": code, "next_step": nxt}


def _guard(fn):
    def inner(*a, **kw):
        try:
            return fn(*a, **kw)
        except (SecurityError, E.CadAuditError, S.SourceError, TakeoffError, ValueError, TypeError) as exc:
            return error_result(exc)
    inner.__name__ = fn.__name__
    inner.__doc__ = fn.__doc__
    return inner


def _finalize(res: dict[str, Any], status: str, next_step: str, next_detail: dict[str, Any] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "ok": status == "ok", "status": status}
    out.update(res)
    out["next_step"] = next_step
    if next_detail:
        out["next_step_detail"] = next_detail
    return out


def _r(x: float, n: int = 6) -> float:
    return round(float(x), n)


# ---------------------------------------------------------------------------
# Source context and trust checks
# ---------------------------------------------------------------------------

def _extents(doc) -> list[float] | None:
    try:
        from ezdxf import bbox as ezbbox
        bb = ezbbox.extents(doc.modelspace(), fast=True)
        if bb.has_data:
            return [_r(bb.extmin.x, 3), _r(bb.extmin.y, 3), _r(bb.extmax.x, 3), _r(bb.extmax.y, 3)]
    except Exception:
        pass
    return None


def _dimension_unit_check(doc) -> dict[str, Any]:
    """Compare DIMENSION measured values with numeric text overrides."""
    checked = 0
    ratios: list[float] = []
    for d in doc.modelspace().query("DIMENSION"):
        try:
            txt = (d.dxf.get("text", "") or "").strip()
            if not txt or txt == "<>":
                continue
            m = re.fullmatch(r"[^\d\-+]*([-+]?\d{1,3}(?:,\d{3})+(?:\.\d+)?|[-+]?\d+(?:[.,]\d+)?).*", txt.replace(" ", ""))
            if not m:
                continue
            raw = m.group(1)
            if re.fullmatch(r"[-+]?\d{1,3}(,\d{3})+(\.\d+)?", raw):
                raw = raw.replace(",", "")
            shown = float(raw.replace(",", "."))
            meas = float(d.get_measurement()) if not isinstance(d.get_measurement(), Vec3) else None
            if meas is None or meas <= 0 or shown <= 0:
                continue
            checked += 1
            ratios.append(shown / meas)
        except Exception:
            continue
    if not ratios:
        return {"dimensions_with_numeric_override": 0}
    ratios.sort()
    med = ratios[len(ratios) // 2]
    return {"dimensions_with_numeric_override": checked, "median_text_to_measurement_ratio": _r(med, 6)}


def unit_assessment(doc, effective_unit: str | None = None) -> dict[str, Any]:
    code, name, to_m = E._insunits(doc)
    if effective_unit and effective_unit in E._TO_M:
        name, to_m = effective_unit, E._TO_M[effective_unit]
    ext = _extents(doc)
    out: dict[str, Any] = {"insunits": code, "unit": name, "known": to_m is not None, "extents": ext, "suspicions": []}
    if ext:
        w, h = abs(ext[2] - ext[0]), abs(ext[3] - ext[1])
        diag = math.hypot(w, h)
        out["extents_diagonal"] = _r(diag, 3)
        if to_m is not None and diag > 0:
            diag_m = diag * to_m
            out["extents_diagonal_m"] = _r(diag_m, 3)
            if diag_m > 100_000:
                out["suspicions"].append(
                    f"Drawing extents are about {diag_m:,.0f} m across if $INSUNITS={name}; the unit may be smaller than declared (e.g. drawn in mm but declared otherwise) or the drawing contains far-away stray objects.")
            elif diag_m < 0.05:
                out["suspicions"].append(
                    f"Drawing extents are only {diag_m:.4g} m across if $INSUNITS={name}; the unit may be larger than declared.")
    dim = _dimension_unit_check(doc)
    out["dimension_check"] = dim
    ratio = dim.get("median_text_to_measurement_ratio")
    if ratio and (ratio > 1.5 or ratio < 0.67):
        out["suspicions"].append(
            f"Dimension text differs from measured geometry by a median factor of {ratio:.4g}; dimension overrides or a unit/scale mismatch.")
    return out


def source_trust(info: dict[str, Any]) -> dict[str, Any]:
    """Warnings about the source itself (conversion, integrity, units)."""
    doc = info["doc"]
    warnings: list[dict[str, Any]] = []
    conv = info.get("conversion")
    if conv and conv.get("converter") == "libredwg":
        warnings.append({"code": "LIBREDWG_LOW_CONFIDENCE",
                         "message": "DWG was converted with LibreDWG, which can drop or distort entities in complex drawings. Verify against the original DWG or use ODA File Converter."})
    if info["format"].get("extension_mismatch"):
        warnings.append({"code": "EXTENSION_MISMATCH",
                         "message": f"File extension {info['format']['extension']} does not match the detected content format ({info['format']['format']})."})
    if info.get("audit_errors"):
        warnings.append({"code": "DXF_STRUCTURE_ERRORS",
                         "message": f"The DXF reader reported {info['audit_errors']} structural errors (recovered). Some entities may be missing."})
    integ = S.integrity_indicators(doc)
    if integ["proxy_entities"]:
        warnings.append({"code": "PROXY_ENTITIES",
                         "message": f"{integ['proxy_entities']} proxy entities (custom objects) cannot be measured."})
    if integ["solid_or_3d_entities"]:
        warnings.append({"code": "SOLID_3D_ENTITIES",
                         "message": f"{integ['solid_or_3d_entities']} 3D solid/surface/region entities are not measured."})
    broken_xrefs = [x["name"] for x in integ["xrefs"] if x["empty"]]
    if broken_xrefs:
        warnings.append({"code": "UNRESOLVED_XREF", "message": f"External references without geometry: {broken_xrefs[:10]}."})
    if integ["undefined_block_inserts"]:
        warnings.append({"code": "UNDEFINED_BLOCK", "message": f"INSERT references missing block definitions: {integ['undefined_block_inserts'][:10]}."})
    units = unit_assessment(doc)
    for s in units["suspicions"]:
        warnings.append({"code": "UNIT_SUSPECT", "message": s})
    return {"warnings": warnings, "integrity": integ, "units": units}


def _source_block(info: dict[str, Any]) -> dict[str, Any]:
    fmt = info["format"]
    out = {"file": info["source_path"].name, "sha256": info["source_sha256"], "format": fmt["format"]}
    if fmt["format"] == "dwg":
        out["dwg_version"] = fmt.get("dwg_version")
    if info.get("conversion"):
        out["conversion"] = info["conversion"]
    out["reader_audit"] = {"errors": info.get("audit_errors", 0), "fixes": info.get("audit_fixes", 0)}
    return out


def _check_converter_arg(converter: str | None) -> str | None:
    if converter is None:
        return None
    c = str(converter).strip().lower()
    if c not in ("auto", "oda", "libredwg"):
        raise TakeoffError("INVALID_ARGUMENT", "converter must be auto, oda or libredwg")
    return c


# ---------------------------------------------------------------------------
# 1. cad_inspect_source
# ---------------------------------------------------------------------------

@_guard
def inspect_source(file_path: str, converter: str | None = None) -> dict[str, Any]:
    converter = _check_converter_arg(converter)
    info = S.load_source(file_path, converter)
    doc = info["doc"]
    base = E.inspect(str(info["dxf_path"]))
    trust = source_trust(info)
    det = S.detect_converters()
    layers = base.get("layers", [])
    res = {
        "source": _source_block(info),
        "dxf_version": base.get("dxf_version"),
        "units": trust["units"],
        "extents": trust["units"].get("extents"),
        "layers": layers,
        "blocks": base.get("blocks"),
        "modelspace_entity_count": trust["integrity"]["modelspace_entities"],
        "entity_types": trust["integrity"]["by_type"],
        "integrity": {k: v for k, v in trust["integrity"].items() if k != "by_type"},
        "paperspace": {"entities": trust["integrity"]["paperspace_entities"],
                       "note": "Only modelspace is measured; paperspace layouts (title blocks, viewports) are excluded."},
        "dwg_converters": det,
        "warnings": trust["warnings"],
        "measurement_space": "modelspace",
    }
    if isinstance(res["layers"], list) and len(res["layers"]) > 200:
        res["layers_truncated"] = True
        res["layers"] = res["layers"][:200]
    status = "warning" if trust["warnings"] or not trust["units"]["known"] else "ok"
    if not trust["units"]["known"]:
        res["confirmation_needed_before_measurement"] = [
            {"code": "UNIT_UNSET", "message": "$INSUNITS is 0 (unitless). Confirm the drawing unit and pass assume_source_unit to cad_measure_qto."}]
    return _finalize(res, status,
                     "Review units, warnings and layers. Next: cad_audit_integrity, then cad_propose_takeoff_map.",
                     {"tool": "cad_propose_takeoff_map", "suggested_args": {"file_path": file_path}})


# ---------------------------------------------------------------------------
# 2. cad_audit_integrity
# ---------------------------------------------------------------------------

def _default_out_dir(info: dict[str, Any], output_dir: str | None) -> Path:
    return validate_output_dir(output_dir, info["source_path"].parent)


@_guard
def audit_integrity(file_path: str, output_dir: str | None = None, tolerance: float = 1e-3, max_crops: int = 6,
                    converter: str | None = None) -> dict[str, Any]:
    converter = _check_converter_arg(converter)
    info = S.load_source(file_path, converter)
    out_dir = _default_out_dir(info, output_dir)
    aud = E.audit(str(info["dxf_path"]), output_dir=str(out_dir), tolerance=tolerance, max_crops=max_crops)
    if not aud.get("ok"):
        err = aud.get("error") or {}
        raise TakeoffError(err.get("code", "AUDIT_FAILED"), err.get("message", "audit failed"))
    trust = source_trust(info)
    res = {
        "source": _source_block(info),
        "gate_passed": aud.get("gate_passed"),
        "summary": aud.get("summary"),
        "issues": aud.get("issues"),
        "issues_truncated": aud.get("issues_truncated"),
        "defect_crops": aud.get("defect_crops"),
        "contact_sheet": aud.get("contact_sheet"),
        "output_dir": aud.get("output_dir"),
        "integrity": trust["integrity"],
        "units": trust["units"],
        "warnings": trust["warnings"],
        "conversion_loss_check": _conversion_loss_note(info),
    }
    status = "warning" if (trust["warnings"] or not aud.get("gate_passed")) else "ok"
    return _finalize(res, status,
                     "If duplicates or zero-length entities exist, cad_measure_qto excludes exact duplicates by default; cad_auto_clean writes a cleaned copy. Next: cad_propose_takeoff_map.",
                     {"tool": "cad_propose_takeoff_map", "suggested_args": {"file_path": file_path}})


def _conversion_loss_note(info: dict[str, Any]) -> dict[str, Any]:
    if info["format"]["format"] != "dwg":
        return {"applicable": False, "reason": "Source is DXF; no conversion was performed."}
    integ_note = {
        "applicable": True,
        "method": "DWG entity counts cannot be read without a DWG parser, so loss is estimated from the converted DXF: reader audit errors, proxy entities, unsupported entities, unresolved xrefs and undefined blocks.",
        "converter": info["conversion"]["converter"],
        "optional_cross_check": "If both ODA File Converter and LibreDWG are installed, convert with each (converter='oda' / 'libredwg') and compare entity_types from cad_inspect_source.",
    }
    return integ_note


# ---------------------------------------------------------------------------
# Geometry records
# ---------------------------------------------------------------------------

LENGTH_TYPES = frozenset({"LINE", "ARC", "CIRCLE", "LWPOLYLINE", "POLYLINE", "ELLIPSE", "SPLINE", "HELIX"})
AREA_TYPES = frozenset({"LWPOLYLINE", "POLYLINE", "CIRCLE", "ELLIPSE", "SPLINE", "HATCH", "SOLID", "TRACE"})


_VIRT_SEQ = [0]


class Rec:
    __slots__ = ("e", "type", "layer", "handle", "block", "insert_handle", "depth", "length2d", "length3d",
                 "area", "closed", "anchor", "bbox", "z_nonzero", "item", "excluded_dup", "multi_match")

    def __init__(self, e, top, depth):
        self.e = e
        self.type = e.dxftype()
        self.layer = e.dxf.layer if e.dxf.hasattr("layer") else "0"
        if top is not None and depth > 0:
            self.block = top.dxf.name
            self.insert_handle = top.dxf.handle
            _VIRT_SEQ[0] += 1
            self.handle = f"{top.dxf.handle}/v{_VIRT_SEQ[0]}"
        else:
            self.block = None
            self.insert_handle = None
            self.handle = e.dxf.handle
        self.depth = depth
        self.item = None
        self.excluded_dup = False
        self.multi_match: list[str] = []


def _xy_length(e) -> tuple[float, float]:
    """Return (2D projected length, 3D length)."""
    t = e.dxftype()
    m = E.entity_measure(e)
    l3 = float(m["length"])
    try:
        if t == "LINE":
            a, b = Vec3(e.dxf.start), Vec3(e.dxf.end)
            return math.hypot(b.x - a.x, b.y - a.y), l3
        if t == "POLYLINE" and e.get_mode() == "AcDb3dPolyline":
            vs = [Vec3(v.dxf.location) for v in e.vertices]
            l2 = sum(math.hypot(b.x - a.x, b.y - a.y) for a, b in zip(vs, vs[1:]))
            if e.is_closed and len(vs) > 1:
                l2 += math.hypot(vs[0].x - vs[-1].x, vs[0].y - vs[-1].y)
            return l2, l3
    except Exception:
        pass
    return l3, l3


def _collect(doc) -> tuple[list[Rec], list[dict[str, Any]], list[str]]:
    recs: list[Rec] = []
    inserts: list[dict[str, Any]] = []
    _VIRT_SEQ[0] = 0
    for e, top, depth in E.iter_modelspace(doc, expand_blocks=True):
        if e.dxftype() == "INSERT":
            if depth == 0:
                try:
                    cnt = max(int(e.mcount), 1)
                except Exception:
                    cnt = 1
                inserts.append({"e": e, "name": e.dxf.name, "layer": e.dxf.layer, "handle": e.dxf.handle,
                                "count": cnt, "point": (float(e.dxf.insert.x), float(e.dxf.insert.y)),
                                "sx": float(e.dxf.get("xscale", 1.0)), "sy": float(e.dxf.get("yscale", 1.0)),
                                "item": None, "excluded_dup": False})
            continue
        r = Rec(e, top, depth)
        l2, l3 = _xy_length(e)
        m = E.entity_measure(e)
        r.length2d, r.length3d = l2, l3
        r.area = float(m["area"])
        r.closed = m.get("closed")
        anc = E._entity_anchor(e)
        r.anchor = anc
        r.bbox = E._entity_bbox(e)
        try:
            zs = E._wcs_points_z(e)
        except Exception:
            zs = []
        r.z_nonzero = any(abs(z) > 1e-6 for z in zs)
        recs.append(r)
    # nested inserts (blocks inside blocks), so count items can count nested symbols
    def nested(insert, top_handle, depth, ancestors):
        name = insert.dxf.name
        if depth > 16 or name in ancestors or name not in doc.blocks:
            return
        try:
            children = list(insert.virtual_entities())
        except Exception:
            return
        for v in children:
            if v.dxftype() != "INSERT":
                continue
            inserts.append({"e": v, "name": v.dxf.name, "layer": v.dxf.layer if v.dxf.layer != "0" else insert.dxf.layer,
                            "handle": f"{top_handle}/n{len(inserts)}", "count": max(E._minsert_count(v), 1),
                            "point": (float(v.dxf.insert.x), float(v.dxf.insert.y)),
                            "sx": float(v.dxf.get("xscale", 1.0)), "sy": float(v.dxf.get("yscale", 1.0)),
                            "item": None, "excluded_dup": False, "nested": True, "top_name": None})
            nested(v, top_handle, depth + 1, ancestors | {name})

    for ins in [i for i in inserts if not i.get("nested")]:
        if ins["count"] == 1:
            nested(ins["e"], ins["handle"], 1, frozenset())
            continue
        try:
            instances = list(ins["e"].multi_insert())
        except Exception:
            instances = []
        for inst in instances:
            nested(inst, ins["handle"], 1, frozenset())
    warnings = list(dict.fromkeys(E.EXPANSION_WARNINGS))
    return recs, inserts, warnings


# ---------------------------------------------------------------------------
# Mapping
# ---------------------------------------------------------------------------

def _load_mapping(mapping: Any, mapping_path: str | None) -> dict[str, Any]:
    if mapping is None and not mapping_path:
        raise TakeoffError("MAPPING_REQUIRED", "No takeoff mapping was provided.")
    if mapping is not None and mapping_path:
        raise TakeoffError("INVALID_ARGUMENT", "Pass either mapping or mapping_path, not both.")
    if mapping_path:
        p = validate_path(mapping_path, must_exist=True, allowed_extensions=frozenset({".json"}))
        try:
            mapping = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            raise TakeoffError("INVALID_MAPPING", f"mapping_path is not valid JSON: {exc}") from None
    if isinstance(mapping, str):
        try:
            mapping = json.loads(mapping)
        except Exception as exc:
            raise TakeoffError("INVALID_MAPPING", f"mapping string is not valid JSON: {exc}") from None
    if isinstance(mapping, list):
        mapping = {"items": mapping}
    if not isinstance(mapping, dict) or not isinstance(mapping.get("items"), list) or not mapping["items"]:
        raise TakeoffError("INVALID_MAPPING", "mapping must be an object with a non-empty 'items' list.")
    names = set()
    norm_items = []
    for i, it in enumerate(mapping["items"]):
        if not isinstance(it, dict):
            raise TakeoffError("INVALID_MAPPING", f"items[{i}] must be an object.")
        name = str(it.get("item", "")).strip()
        if not name:
            raise TakeoffError("INVALID_MAPPING", f"items[{i}] has no 'item' name.")
        if name in names:
            raise TakeoffError("INVALID_MAPPING", f"Duplicate item name: {name}")
        names.add(name)
        measure = str(it.get("measure", "")).strip().lower()
        if measure not in ("length", "area", "count"):
            raise TakeoffError("INVALID_MAPPING", f"items[{i}] ({name}): measure must be length, area or count.")
        norm = {"item": name, "measure": measure}
        for key in ("layers", "types", "blocks", "exclude_layers"):
            v = it.get(key) or []
            if isinstance(v, str):
                v = [v]
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                raise TakeoffError("INVALID_MAPPING", f"items[{i}] ({name}): {key} must be a list of strings.")
            norm[key] = list(v)
        if measure == "count" and not norm["blocks"] and not norm["layers"] and not norm["types"]:
            raise TakeoffError("INVALID_MAPPING", f"items[{i}] ({name}): count needs blocks, layers or types.")
        if measure != "count" and not norm["layers"] and not norm["types"] and not norm["blocks"]:
            raise TakeoffError("INVALID_MAPPING", f"items[{i}] ({name}): {measure} needs layers, types or blocks.")
        if norm["types"]:
            allowed = LENGTH_TYPES if measure == "length" else AREA_TYPES if measure == "area" else None
            if allowed is not None:
                bad = [t for t in norm["types"] if t.upper() not in allowed]
                if bad:
                    raise TakeoffError("INVALID_MAPPING",
                                       f"items[{i}] ({name}): types {bad} cannot provide a {measure} measurement.")
            norm["types"] = [t.upper() for t in norm["types"]]
        norm_items.append(norm)
    overlap = str(mapping.get("overlap", "exclusive")).lower()
    if overlap not in ("exclusive", "allow"):
        raise TakeoffError("INVALID_MAPPING", "overlap must be 'exclusive' or 'allow'.")
    return {"items": norm_items, "overlap": overlap}


def _match_name(value: str, patterns: list[str]) -> bool:
    v = value.lower()
    return any(fnmatch.fnmatchcase(v, p.lower()) for p in patterns)


def _in_roi(anchor, roi) -> bool:
    if roi is None or anchor is None:
        return roi is None
    return roi[0] <= anchor[0] <= roi[2] and roi[1] <= anchor[1] <= roi[3]


def _rec_matches(r: Rec, it: dict[str, Any], roi) -> bool:
    if not _in_roi(r.anchor, roi):
        return False
    if it["exclude_layers"] and _match_name(r.layer, it["exclude_layers"]):
        return False
    if it["measure"] == "count":
        if it["blocks"]:
            return False  # block counts are handled on inserts
        if r.type == "INSERT":
            return False
    else:
        allowed = LENGTH_TYPES if it["measure"] == "length" else AREA_TYPES
        if r.type not in allowed:
            return False
    if it["layers"] and not _match_name(r.layer, it["layers"]):
        return False
    if it["types"] and r.type not in it["types"]:
        return False
    if it["blocks"]:
        if r.block is None:
            return False
        if not _match_name(r.block, it["blocks"]) and not (r.block.upper().startswith("*U")):
            return False
        if r.block.upper().startswith("*U") and not _match_name(r.block, it["blocks"]):
            return False
    return True


def _insert_matches(ins: dict[str, Any], it: dict[str, Any], roi) -> bool:
    if it["measure"] != "count" or not it["blocks"]:
        return False
    if not _in_roi(ins["point"], roi):
        return False
    if it["exclude_layers"] and _match_name(ins["layer"], it["exclude_layers"]):
        return False
    if it["layers"] and not _match_name(ins["layer"], it["layers"]):
        return False
    return _match_name(ins["name"], it["blocks"])


# ---------------------------------------------------------------------------
# Duplicates
# ---------------------------------------------------------------------------

def _segment_of(r: Rec):
    """Return ((x0,y0),(x1,y1)) if the record is a straight 2-point segment."""
    e = r.e
    try:
        if r.type == "LINE":
            a, b = Vec3(e.dxf.start), Vec3(e.dxf.end)
            return (a.x, a.y), (b.x, b.y)
        if r.type == "LWPOLYLINE" and len(e) == 2 and not e.closed:
            pts = E._lwpoly_points(e)
            if abs(pts[0][2]) < 1e-12:
                w, _z = E._poly_wcs_points(e)
                return (w[0][0], w[0][1]), (w[1][0], w[1][1])
        if r.type == "POLYLINE" and e.get_mode() == "AcDb2dPolyline" and len(e.vertices) == 2 and not e.is_closed:
            w, _z = E._poly_wcs_points(e)
            if len(w) == 2 and abs(w[0][2]) < 1e-12:
                return (w[0][0], w[0][1]), (w[1][0], w[1][1])
    except Exception:
        return None
    return None


def _collinear_overlaps(recs: list[Rec], tol: float) -> list[dict[str, Any]]:
    """Detect partial (non-identical) overlaps between straight segments."""
    segs = []
    for r in recs:
        s = _segment_of(r)
        if s and math.hypot(s[1][0] - s[0][0], s[1][1] - s[0][1]) > tol:
            segs.append((r, s))
    found = []
    n = len(segs)
    if n > 4000:
        return [{"note": f"partial overlap check skipped: {n} segments > 4000"}]
    for i in range(n):
        ri, (a0, a1) = segs[i]
        dx, dy = a1[0] - a0[0], a1[1] - a0[1]
        ln = math.hypot(dx, dy)
        ux, uy = dx / ln, dy / ln
        for j in range(i + 1, n):
            rj, (b0, b1) = segs[j]
            # distance of b endpoints to line i
            d0 = abs((b0[0] - a0[0]) * uy - (b0[1] - a0[1]) * ux)
            d1 = abs((b1[0] - a0[0]) * uy - (b1[1] - a0[1]) * ux)
            if d0 > tol or d1 > tol:
                continue
            tb0 = (b0[0] - a0[0]) * ux + (b0[1] - a0[1]) * uy
            tb1 = (b1[0] - a0[0]) * ux + (b1[1] - a0[1]) * uy
            lo, hi = min(tb0, tb1), max(tb0, tb1)
            ov = min(ln, hi) - max(0.0, lo)
            if ov <= tol:
                continue
            same = abs(lo - 0.0) <= tol and abs(hi - ln) <= tol
            if same:
                continue  # identical overlap is handled by duplicate detection
            found.append({"handles": [ri.handle, rj.handle], "overlap_length": ov,
                          "layers": sorted({ri.layer, rj.layer})})
    return found


def _duplicate_clusters(recs: list[Rec], tol: float) -> list[list[Rec]]:
    """Exact-duplicate clusters, treating LINE and 2-point LWPOLYLINE/POLYLINE as the same segment."""
    parent = list(range(len(recs)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i, j):
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[ri] = rj

    # same-type duplicates via existing engine logic
    idx_of = {id(r.e): i for i, r in enumerate(recs)}
    cands = [r.e for r in recs if r.type in ("LINE", "ARC", "CIRCLE", "LWPOLYLINE", "POLYLINE")]
    for cl in E._find_duplicates(cands, tol):
        ids = [idx_of[id(e)] for e in cl if id(e) in idx_of]
        for k in ids[1:]:
            union(ids[0], k)
    # cross-type: segments
    segs = [(i, _segment_of(r)) for i, r in enumerate(recs)]
    segs = [(i, s) for i, s in segs if s]
    for a in range(len(segs)):
        ia, (p0, p1) = segs[a]
        for b in range(a + 1, len(segs)):
            ib, (q0, q1) = segs[b]
            if recs[ia].type == recs[ib].type:
                continue
            if (E._close((*p0, 0), (*q0, 0), tol) and E._close((*p1, 0), (*q1, 0), tol)) or \
               (E._close((*p0, 0), (*q1, 0), tol) and E._close((*p1, 0), (*q0, 0), tol)):
                union(ia, ib)
    groups: dict[int, list[Rec]] = defaultdict(list)
    for i, r in enumerate(recs):
        groups[find(i)].append(r)
    return [g for g in groups.values() if len(g) > 1]


def _same_insert(a: dict[str, Any], b: dict[str, Any], tol: float) -> bool:
    if a["name"].lower() != b["name"].lower() or a["count"] != b["count"]:
        return False
    if math.hypot(a["point"][0] - b["point"][0], a["point"][1] - b["point"][1]) > tol:
        return False
    if any(abs(a[k] - b[k]) > 1e-9 for k in ("sx", "sy")):
        return False
    try:
        ra, rb = float(a["e"].dxf.get("rotation", 0.0)), float(b["e"].dxf.get("rotation", 0.0))
        d = abs(ra - rb) % 360.0
        if min(d, 360.0 - d) > 1e-6:
            return False
    except Exception:
        pass
    return True


def _insert_dup_clusters(inserts: list[dict[str, Any]], tol: float) -> list[list[dict[str, Any]]]:
    """Duplicate block inserts: same name, position within tol, same scale/rotation/array count."""
    parent = list(range(len(inserts)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(inserts)):
        for j in range(i + 1, len(inserts)):
            if _same_insert(inserts[i], inserts[j], tol):
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[ri] = rj
    groups: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for i, ins in enumerate(inserts):
        groups[find(i)].append(ins)
    return [g for g in groups.values() if len(g) > 1]


# ---------------------------------------------------------------------------
# Artifacts (takeoff records)
# ---------------------------------------------------------------------------

def takeoff_dir() -> Path:
    d = S.cache_dir() / "takeoffs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _save_takeoff(record: dict[str, Any]) -> Path:
    p = takeoff_dir() / f"{record['takeoff_id']}.json"
    atomic_write_text(p, json.dumps(record, ensure_ascii=False, indent=1))
    return p


def load_takeoff(takeoff_id: str) -> dict[str, Any]:
    if not re.fullmatch(r"[0-9a-f]{16}", str(takeoff_id or "")):
        raise TakeoffError("TAKEOFF_NOT_FOUND", f"Invalid takeoff_id: {takeoff_id}")
    p = takeoff_dir() / f"{takeoff_id}.json"
    if not p.is_file():
        raise TakeoffError("TAKEOFF_NOT_FOUND", f"No takeoff record for takeoff_id {takeoff_id}.")
    rec = json.loads(p.read_text(encoding="utf-8"))
    # the stored path is re-validated (allowed dirs, symlinks, extension) before it is read again
    src = validate_path(rec["source_path"], must_exist=False, allowed_extensions=S.SOURCE_EXTENSIONS)
    if not src.is_file() or S.sha256_file(src) != rec["source_sha256"]:
        raise TakeoffError("TAKEOFF_STALE", "The source drawing is missing or changed since this takeoff was measured.")
    return rec


# ---------------------------------------------------------------------------
# 3. cad_propose_takeoff_map
# ---------------------------------------------------------------------------

_COUNT_HINT = re.compile(r"TREE|PLANT|FURN|EQUIP|LIGHT|POLE|MANHOLE|SIGN|DOOR|WINDOW|SYMBOL|BLOCK|식재|수목|시설", re.I)
_AREA_HINT = re.compile(r"AREA|HATCH|PAVE|ZONE|FLOOR|ROOM|포장|면적|구역", re.I)
_SKIP_HINT = re.compile(r"^(DEFPOINTS)$|TEXT|ANNO|DIM|TITLE|도곽|문자|치수", re.I)


@_guard
def propose_takeoff_map(file_path: str, converter: str | None = None, roi_bbox: list[float] | None = None) -> dict[str, Any]:
    converter = _check_converter_arg(converter)
    roi = _check_roi(roi_bbox)
    info = S.load_source(file_path, converter)
    doc = info["doc"]
    trust = source_trust(info)
    recs, inserts, exp_warn = _collect(doc)
    code, unit_name, _ = E._insunits(doc)
    layers: dict[str, dict[str, Any]] = {}
    for r in recs:
        if not _in_roi(r.anchor, roi):
            continue
        L = layers.setdefault(r.layer, {"layer": r.layer, "entities": 0, "by_type": Counter(), "length": 0.0,
                                        "closed_area": 0.0, "from_blocks": 0, "in_blocks": Counter()})
        L["entities"] += 1
        L["by_type"][r.type] += 1
        L["length"] += r.length2d
        if r.closed:
            L["closed_area"] += r.area
        elif r.type in ("HATCH", "SOLID", "TRACE"):
            L["closed_area"] += r.area
        if r.block:
            L["from_blocks"] += 1
            L["in_blocks"][r.block] += 1
    texts: dict[str, list[str]] = defaultdict(list)
    for t in doc.modelspace().query("TEXT MTEXT"):
        try:
            s = t.plain_text() if t.dxftype() == "MTEXT" else t.dxf.text
        except Exception:
            continue
        if s and s.strip() and len(texts[t.dxf.layer]) < 5:
            texts[t.dxf.layer].append(s.strip()[:80])
    layer_rows = []
    draft = []
    for name in sorted(layers):
        L = layers[name]
        layer_rows.append({
            "layer": name, "entities": L["entities"], "by_type": dict(sorted(L["by_type"].items())),
            "length": _r(L["length"]), "closed_area": _r(L["closed_area"]),
            "entities_from_blocks": L["from_blocks"], "blocks": dict(L["in_blocks"].most_common(5)),
            "text_samples": texts.get(name, []),
        })
        if _SKIP_HINT.search(name):
            continue
        types = L["by_type"]
        if L["closed_area"] > 0 and (sum(types.get(t, 0) for t in ("HATCH",)) > 0 or _AREA_HINT.search(name)):
            d = {"item": name, "measure": "area", "layers": [name]}
            if types.get("HATCH"):
                d["types"] = ["HATCH"]
            draft.append(d)
        elif L["length"] > 0:
            draft.append({"item": name, "measure": "length", "layers": [name]})
    block_rows = []
    by_block: dict[str, dict[str, Any]] = {}
    for ins in inserts:
        if not _in_roi(ins["point"], roi):
            continue
        b = by_block.setdefault(ins["name"], {"block": ins["name"], "count": 0, "layers": Counter(),
                                              "anonymous_dynamic": ins["name"].upper().startswith("*U"),
                                              "non_uniform_scale": False})
        b["count"] += ins["count"]
        b["layers"][ins["layer"]] += ins["count"]
        if abs(abs(ins["sx"]) - abs(ins["sy"])) > 1e-9:
            b["non_uniform_scale"] = True
    for name in sorted(by_block):
        b = by_block[name]
        block_rows.append({"block": name, "count": b["count"], "by_layer": dict(sorted(b["layers"].items())),
                           "anonymous_dynamic": b["anonymous_dynamic"], "non_uniform_scale": b["non_uniform_scale"]})
        if not name.startswith("*"):
            draft.append({"item": f"{name} (count)", "measure": "count", "blocks": [name]})
    res = {
        "source": _source_block(info),
        "units": trust["units"],
        "length_unit": unit_name,
        "layers": layer_rows[:300],
        "blocks": block_rows[:300],
        "draft_mapping": {"items": draft[:100], "overlap": "exclusive"},
        "mapping_schema": {
            "items": [{"item": "name", "measure": "length | area | count", "layers": ["glob, case-insensitive"],
                       "types": ["LINE", "LWPOLYLINE", "..."], "blocks": ["block name glob (count, or geometry inside blocks)"],
                       "exclude_layers": ["glob"]}],
            "overlap": "exclusive (default: first matching item wins) | allow (an entity may count in several items)",
            "notes": [
                "layers, types and blocks combine with AND; omitted filters match everything.",
                "Block geometry is expanded with scale/rotation; entities on layer 0 inside a block inherit the INSERT layer.",
                "Only modelspace is measured. Use roi_bbox to restrict to a region when details or legends share modelspace.",
            ],
        },
        "warnings": trust["warnings"],
    }
    if exp_warn:
        res["expansion_warnings"] = exp_warn[:20]
    anon = [b["block"] for b in block_rows if b["anonymous_dynamic"]]
    if anon:
        res["warnings"] = res["warnings"] + [{"code": "ANONYMOUS_BLOCKS",
                                              "message": f"Anonymous blocks {anon[:10]} may be dynamic block instances; match them by their anonymous name or by layer."}]
    status = "warning" if res["warnings"] or not trust["units"]["known"] else "ok"
    if not trust["units"]["known"]:
        res["confirmation_needed_before_measurement"] = [
            {"code": "UNIT_UNSET", "resolve_with": {"assume_source_unit": "<mm|cm|m|...>"},
             "message": "$INSUNITS is 0. Ask the user for the drawing unit before measuring."}]
    return _finalize(res, status,
                     "Review draft_mapping with the user or by layer names, edit it, then call cad_measure_qto with the confirmed mapping.",
                     {"tool": "cad_measure_qto", "suggested_args": {"file_path": file_path, "mapping": "<confirmed mapping>"}})


def _check_roi(roi_bbox) -> tuple[float, float, float, float] | None:
    if roi_bbox is None:
        return None
    if isinstance(roi_bbox, str):
        roi_bbox = json.loads(roi_bbox)
    if not isinstance(roi_bbox, (list, tuple)) or len(roi_bbox) != 4:
        raise TakeoffError("INVALID_ARGUMENT", "roi_bbox must be [xmin, ymin, xmax, ymax].")
    x0, y0, x1, y1 = (float(v) for v in roi_bbox)
    if x1 < x0 or y1 < y0:
        raise TakeoffError("INVALID_ARGUMENT", "roi_bbox must have xmin<=xmax and ymin<=ymax.")
    return x0, y0, x1, y1


# ---------------------------------------------------------------------------
# 4. cad_measure_qto
# ---------------------------------------------------------------------------

def _units_for(doc, unit: str, assume_source_unit: str | None) -> dict[str, Any]:
    """Resolve units. Unlike v0.2, assume_source_unit also overrides a declared $INSUNITS when given."""
    if assume_source_unit:
        a = E._UNIT_ALIASES.get(str(assume_source_unit).strip().lower())
        if not a:
            raise TakeoffError("INVALID_ARGUMENT", f"Unknown assume_source_unit: {assume_source_unit}")
        code, declared, _ = E._insunits(doc)
        target_arg = (unit or "auto").strip().lower()
        target = a if target_arg == "auto" else E._UNIT_ALIASES.get(target_arg)
        if not target:
            raise TakeoffError("INVALID_ARGUMENT", f"Unknown unit '{unit}'.")
        lf = E._TO_M[a] / E._TO_M[target]
        return {"source_insunits": code, "source_unit": a, "declared_unit": declared, "output_unit": target,
                "length_factor": lf, "area_factor": lf * lf, "unit_warnings": [], "assumed": True}
    res = E._resolve_units(doc, unit or "auto", None)
    res["assumed"] = False
    return res


@_guard
def measure_qto(
    file_path: str,
    mapping: Any = None,
    mapping_path: str | None = None,
    unit: str = "auto",
    assume_source_unit: str | None = None,
    exclude_duplicates: bool = True,
    accept_duplicates: bool = False,
    duplicate_scope: str = "within_item",
    tolerance: float = 1e-3,
    z_mode: str | None = None,
    roi_bbox: list[float] | None = None,
    proof: bool = True,
    output_dir: str | None = None,
    converter: str | None = None,
) -> dict[str, Any]:
    converter = _check_converter_arg(converter)
    roi = _check_roi(roi_bbox)
    mp = _load_mapping(mapping, mapping_path)
    if duplicate_scope not in ("within_item", "global"):
        raise TakeoffError("INVALID_ARGUMENT", "duplicate_scope must be within_item or global.")
    if z_mode not in (None, "project_2d", "true_3d"):
        raise TakeoffError("INVALID_ARGUMENT", "z_mode must be project_2d or true_3d.")
    tol = float(tolerance)
    if not (0 < tol < 1e6):
        raise TakeoffError("INVALID_ARGUMENT", "tolerance must be a positive number.")
    info = S.load_source(file_path, converter)
    doc = info["doc"]
    trust = source_trust(info)
    u = _units_for(doc, unit, assume_source_unit)
    if u.get("assumed"):
        # re-assess unit plausibility with the unit the caller confirmed
        trust["warnings"] = [w for w in trust["warnings"] if w["code"] != "UNIT_SUSPECT"]
        re_units = unit_assessment(doc, u["source_unit"])
        trust["units"] = {**trust["units"], "effective_unit": u["source_unit"], "suspicions": re_units["suspicions"]}
        for msg in re_units["suspicions"]:
            trust["warnings"].append({"code": "UNIT_SUSPECT", "message": msg})
    lf, af = u["length_factor"], u["area_factor"]

    recs, inserts, exp_warn = _collect(doc)
    items = mp["items"]
    warnings: list[dict[str, Any]] = list(trust["warnings"])
    confirm: list[dict[str, Any]] = []

    # assignment
    multi = 0
    for r in recs:
        matched = [it["item"] for it in items if it["measure"] != "count" or not it["blocks"]
                   if _rec_matches(r, it, roi)]
        if not matched:
            continue
        if mp["overlap"] == "allow":
            r.multi_match = matched
        else:
            r.item = matched[0]
            if len(matched) > 1:
                r.multi_match = matched
                multi += 1
    for ins in inserts:
        matched = [it["item"] for it in items if _insert_matches(ins, it, roi)]
        if matched:
            ins["item"] = matched[0] if mp["overlap"] != "allow" else matched
            if len(matched) > 1 and mp["overlap"] != "allow":
                multi += 1
    if multi:
        warnings.append({"code": "ITEM_OVERLAP",
                         "message": f"{multi} entities/blocks matched more than one item; each was assigned to the first matching item (overlap=exclusive)."})

    # duplicates
    measured = [r for r in recs if r.item is not None or r.multi_match]
    clusters = _duplicate_clusters(measured, tol)
    dup_report = {"clusters": 0, "excluded_entities": 0, "excluded_length": 0.0, "cross_item_clusters": 0,
                  "scope": duplicate_scope, "excluded_handles": []}
    dup_present = 0
    for cl in clusters:
        owners = {(r.item if mp["overlap"] != "allow" else tuple(r.multi_match)) for r in cl}
        if duplicate_scope == "within_item" and len(owners) > 1:
            dup_report["cross_item_clusters"] += 1
            dup_present += 1
            continue
        dup_present += 1
        dup_report["clusters"] += 1
        if exclude_duplicates:
            cl_sorted = sorted(cl, key=lambda r: str(r.handle))
            for r in cl_sorted[1:]:
                r.excluded_dup = True
                dup_report["excluded_entities"] += 1
                dup_report["excluded_length"] += r.length2d
                dup_report["excluded_handles"].append(r.handle)
    ins_measured = [i for i in inserts if i["item"] is not None]
    ins_dup_extra = 0
    ins_clusters: list[list[dict[str, Any]]] = []
    if duplicate_scope == "within_item":
        by_owner: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for i in ins_measured:
            owners = i["item"] if isinstance(i["item"], list) else [i["item"]]
            by_owner["|".join(sorted(owners))].append(i)
        for group in by_owner.values():
            ins_clusters.extend(_insert_dup_clusters(group, tol))
        # duplicates of the same block that were assigned to different items are reported, not removed
        cross = 0
        for cl in _insert_dup_clusters(ins_measured, tol):
            owners = {"|".join(sorted(i["item"])) if isinstance(i["item"], list) else i["item"] for i in cl}
            if len(owners) > 1:
                cross += 1
        if cross:
            dup_report["cross_item_clusters"] += cross
            dup_present += cross
    else:
        ins_clusters = _insert_dup_clusters(ins_measured, tol)
    for cl in ins_clusters:
        dup_present += 1
        dup_report["clusters"] += 1
        if exclude_duplicates:
            cl_sorted = sorted(cl, key=lambda i: str(i["handle"]))
            for i in cl_sorted[1:]:
                i["excluded_dup"] = True
                ins_dup_extra += i["count"]
    dup_report["excluded_block_inserts"] = ins_dup_extra
    dup_report["excluded_length"] = _r(dup_report["excluded_length"] * lf)
    if dup_report["cross_item_clusters"]:
        warnings.append({"code": "CROSS_ITEM_DUPLICATES",
                         "message": f"{dup_report['cross_item_clusters']} duplicate groups span different items and were kept (duplicate_scope=within_item). Use duplicate_scope='global' to drop them."})
    if dup_present and not exclude_duplicates and not accept_duplicates:
        confirm.append({"code": "DUPLICATES_INCLUDED", "resolve_with": {"exclude_duplicates": True, "accept_duplicates": True},
                        "message": f"{dup_present} duplicate groups are included because exclude_duplicates=false. Exclude them, or pass accept_duplicates=true to confirm they should be counted."})
    if dup_present and exclude_duplicates:
        total_measured = max(len(measured), 1)
        if dup_report["excluded_entities"] >= 3 and dup_report["excluded_entities"] / total_measured > 0.2:
            warnings.append({"code": "MANY_DUPLICATES_EXCLUDED",
                             "message": f"{dup_report['excluded_entities']} of {total_measured} measured entities were exact duplicates (>20%). Check the proof image for stacked copies."})

    partial_all = _collinear_overlaps([r for r in measured if not r.excluded_dup and (r.item is not None or r.multi_match)], tol)
    partial_skipped = [p for p in partial_all if "note" in p]
    partial = [p for p in partial_all if "handles" in p]
    if partial_skipped:
        warnings.append({"code": "PARTIAL_OVERLAP_CHECK_SKIPPED",
                         "message": partial_skipped[0]["note"] + ". Partial overlaps were not checked; lengths may be over-counted."})
    if partial:
        warnings.append({"code": "PARTIAL_OVERLAP",
                         "message": f"{len(partial)} pairs of straight segments overlap partially or collinearly; exact-duplicate exclusion does not remove partial overlaps, so lengths may be over-counted.",
                         "samples": [{**p, "overlap_length": _r(p["overlap_length"] * lf)} for p in partial[:10]]})

    # units
    if not trust["units"]["known"] and not assume_source_unit:
        confirm.append({"code": "UNIT_UNSET", "resolve_with": {"assume_source_unit": "<mm|cm|m|in|ft>"},
                        "message": "$INSUNITS is 0 (unitless). Confirm the unit with the user and pass assume_source_unit."})

    # Z
    z_recs = [r for r in measured if r.z_nonzero and not r.excluded_dup]
    if z_recs and z_mode is None:
        confirm.append({"code": "NON_ZERO_Z", "resolve_with": {"z_mode": "project_2d | true_3d"},
                        "message": f"{len(z_recs)} measured entities have non-zero Z. Choose z_mode: project_2d (plan length) or true_3d."})
    use_3d = z_mode == "true_3d"

    # compute items
    out_items = []
    open_area_skipped = 0
    area_overlap_items: list[dict[str, Any]] = []
    detail_entities: list[dict[str, Any]] = []
    for idx, it in enumerate(items):
        name = it["item"]
        color = PALETTE[idx % len(PALETTE)]
        row: dict[str, Any] = {"item": name, "measure": it["measure"], "color": color, "entity_count": 0}
        handles: list[str] = []
        if it["measure"] == "count" and it["blocks"]:
            total = 0
            for ins in inserts:
                owners = ins["item"] if isinstance(ins["item"], list) else [ins["item"]]
                if name not in owners or ins["excluded_dup"]:
                    continue
                total += ins["count"]
                handles.append(ins["handle"])
                detail_entities.append({"item": name, "handle": ins["handle"], "kind": "insert", "block": ins["name"],
                                        "layer": ins["layer"], "count": ins["count"], "point": list(ins["point"])})
            row.update(quantity=total, unit="ea", entity_count=len(handles))
        else:
            val = 0.0
            by_type: Counter = Counter()
            unit_s = u["output_unit"] if it["measure"] == "length" else (
                f"{u['output_unit']}^2" if it["measure"] == "area" else "ea")
            hatch_area = 0.0
            boundary_area = 0.0
            for r in recs:
                owners = r.multi_match if mp["overlap"] == "allow" else [r.item]
                if name not in owners or r.excluded_dup:
                    continue
                if it["measure"] == "length":
                    q = r.length3d if use_3d else r.length2d
                    val += q * lf
                    unit_s = u["output_unit"]
                elif it["measure"] == "area":
                    if r.type in ("LWPOLYLINE", "POLYLINE", "SPLINE", "ELLIPSE") and not r.closed:
                        open_area_skipped += 1
                        continue
                    q = r.area
                    val += q * af
                    if r.type == "HATCH":
                        hatch_area += q
                    else:
                        boundary_area += q
                    unit_s = f"{u['output_unit']}^2"
                else:
                    val += 1
                    unit_s = "ea"
                row["entity_count"] += 1
                by_type[r.type] += 1
                handles.append(r.handle)
                detail_entities.append({"item": name, "handle": r.handle, "kind": "entity", "type": r.type,
                                        "layer": r.layer, "block": r.block})
            row.update(quantity=_r(val), unit=unit_s if row["entity_count"] or it["measure"] != "count" else "ea",
                       by_type=dict(sorted(by_type.items())))
            if it["measure"] == "count":
                row["unit"] = "ea"
                row["quantity"] = int(val)
        if it["measure"] == "area" and hatch_area > 0 and boundary_area > 0:
            area_overlap_items.append({"item": name, "hatch_area": _r(hatch_area * af),
                                       "boundary_area": _r(boundary_area * af)})
        row["sample_handles"] = handles[:10]
        row["matched"] = len(handles)
        out_items.append(row)
    if area_overlap_items:
        warnings.append({"code": "AREA_HATCH_AND_BOUNDARY",
                         "message": "Area items include both HATCH and closed boundary curves (polyline/circle/spline); if the hatch fills the boundary the area is counted twice. Restrict the item with types, e.g. HATCH only.",
                         "items": area_overlap_items})
    if open_area_skipped:
        warnings.append({"code": "OPEN_POLYLINE_NO_AREA",
                         "message": f"{open_area_skipped} open polylines/splines matched an area item and were not given an area. Close them or measure length."})

    # unmapped measurable entities
    counted_insert_handles = {i["handle"].split("/")[0] for i in inserts if i["item"] is not None}
    unmapped: dict[str, dict[str, Any]] = {}
    measurable_total = 0
    unmapped_n = 0
    for r in recs:
        if r.type not in LENGTH_TYPES and r.type not in AREA_TYPES:
            continue
        if not _in_roi(r.anchor, roi):
            continue
        measurable_total += 1
        counted_block = r.block is not None and r.insert_handle in counted_insert_handles
        if r.item is None and not r.multi_match and not counted_block:
            unmapped_n += 1
            g = unmapped.setdefault(r.layer, {"layer": r.layer, "entities": 0, "length": 0.0, "by_type": Counter()})
            g["entities"] += 1
            g["length"] += r.length2d * lf
            g["by_type"][r.type] += 1
    unmapped_rows = [{"layer": g["layer"], "entities": g["entities"], "length": _r(g["length"]),
                      "by_type": dict(sorted(g["by_type"].items()))} for g in sorted(unmapped.values(), key=lambda g: -g["entities"])]
    ratio = unmapped_n / measurable_total if measurable_total else 0.0
    if unmapped_n:
        warnings.append({"code": "UNMAPPED_ENTITIES",
                         "message": f"{unmapped_n} of {measurable_total} measurable modelspace entities ({ratio:.0%}) are not in any item."})

    if exp_warn:
        warnings.append({"code": "BLOCK_EXPANSION", "message": "; ".join(exp_warn[:5])})
    nonuni = [i["name"] for i in inserts if abs(abs(i["sx"]) - abs(i["sy"])) > 1e-6]
    if nonuni:
        warnings.append({"code": "NON_UNIFORM_BLOCK_SCALE",
                         "message": f"{len(nonuni)} block inserts have non-uniform scale; arcs inside them become ellipses and lengths are approximated."})
    anon_unmatched = []
    for i in inserts:
        if i["name"].upper().startswith("*U") and i["item"] is None and any(it["blocks"] for it in items):
            anon_unmatched.append(i["name"])
    if anon_unmatched:
        warnings.append({"code": "ANONYMOUS_BLOCKS",
                         "message": f"{len(anon_unmatched)} inserts of anonymous blocks ({sorted(set(anon_unmatched))[:5]}) were not counted; they may be dynamic block instances."})

    # confidence
    codes = {w["code"] for w in warnings}
    if confirm:
        status = "needs_confirmation"
    elif warnings:
        status = "warning"
    else:
        status = "ok"
    confidence = "high"
    if status == "warning":
        confidence = "medium"
    if codes & {"LIBREDWG_LOW_CONFIDENCE", "PROXY_ENTITIES", "DXF_STRUCTURE_ERRORS", "UNIT_SUSPECT"} or ratio > 0.2:
        confidence = "low"
    if status == "needs_confirmation":
        confidence = "low"

    totals = {
        "length": _r(sum(r_["quantity"] for r_ in out_items if r_["measure"] == "length")),
        "area": _r(sum(r_["quantity"] for r_ in out_items if r_["measure"] == "area")),
        "count": int(sum(r_["quantity"] for r_ in out_items if r_["measure"] == "count")),
        "length_unit": u["output_unit"],
        "area_unit": f"{u['output_unit']}^2",
    }

    takeoff_id = hashlib.sha256(json.dumps({
        "src": info["source_sha256"], "mapping": mp, "unit": unit, "assume": assume_source_unit,
        "ex": exclude_duplicates, "acc": accept_duplicates, "scope": duplicate_scope, "tol": tol,
        "z": z_mode, "roi": roi, "conv": converter,
    }, sort_keys=True, default=str).encode()).hexdigest()[:16]

    record = {
        "takeoff_id": takeoff_id,
        "version": __version__,
        "source_path": str(info["source_path"]),
        "source_sha256": info["source_sha256"],
        "dxf_path": str(info["dxf_path"]),
        "source": _source_block(info),
        "mapping": mp,
        "status": status,
        "confidence": confidence,
        "units": {k: u[k] for k in ("source_insunits", "source_unit", "output_unit")},
        "items": out_items,
        "totals": totals,
        "duplicates": dup_report,
        "unmapped": unmapped_rows[:100],
        "unmapped_ratio": round(ratio, 4),
        "warnings": warnings,
        "confirmation_required": confirm,
        "entities": detail_entities,
        "roi_bbox": list(roi) if roi else None,
        "z_mode": z_mode or ("project_2d" if not z_recs else None),
        "converter": (info.get("conversion") or {}).get("converter") or converter,
        "options": {"exclude_duplicates": exclude_duplicates, "duplicate_scope": duplicate_scope, "tolerance": tol},
    }

    proof_info = None
    if proof:
        out_dir = _default_out_dir(info, output_dir)
        try:
            proof_info = render_proof_for_record(record, doc, out_dir, recs=recs, inserts=inserts)
            record["proof"] = proof_info
        except Exception as exc:
            warnings.append({"code": "PROOF_RENDER_FAILED", "message": f"{type(exc).__name__}: {exc}"})
            if status == "ok":
                status = "warning"
                record["status"] = status
    record_path = _save_takeoff(record)

    res: dict[str, Any] = {
        "takeoff_id": takeoff_id,
        "takeoff_record": str(record_path),
        "source": record["source"],
        "confidence": confidence,
        "units": record["units"],
        "duplicates": {k: v for k, v in dup_report.items() if k != "excluded_handles"},
        "unmapped": unmapped_rows[:30],
        "unmapped_ratio": round(ratio, 4),
        "warnings": warnings,
        "measurement_space": "modelspace",
        "z_mode": record["z_mode"],
    }
    if proof_info:
        res["proof_image"] = proof_info.get("path")
        if proof_info.get("item_crops"):
            res["proof_item_crops"] = proof_info["item_crops"]
    if status == "needs_confirmation":
        res["confirmation_required"] = confirm
        res["provisional_items"] = out_items
        res["provisional_totals"] = totals
        res["note"] = "Numbers are provisional and must not be quoted as final until confirmation_required is resolved."
        nxt = "Resolve each confirmation_required item (see resolve_with), then call cad_measure_qto again."
    else:
        res["items"] = out_items
        res["totals"] = totals
        nxt = "Check the proof image and warnings, then call cad_export_boq_report with takeoff_id for Excel/HTML."
    detail = ({"tool": "cad_measure_qto", "suggested_args": {"file_path": file_path, "resolve": [c["resolve_with"] for c in confirm]}}
              if status == "needs_confirmation" else
              {"tool": "cad_export_boq_report", "suggested_args": {"takeoff_id": takeoff_id}})
    return _finalize(res, status, nxt, detail)


# ---------------------------------------------------------------------------
# 5. proof overlay
# ---------------------------------------------------------------------------

def _font_props():
    try:
        from matplotlib import font_manager
        for cand in ("Noto Sans CJK KR", "Noto Sans KR", "NanumGothic", "Malgun Gothic", "Gothic A1"):
            for f in font_manager.fontManager.ttflist:
                if f.name == cand:
                    return font_manager.FontProperties(fname=f.fname)
    except Exception:
        pass
    return None


def _draw_entity(ax, e, color: str, lw: float = 2.0, fill: bool = False) -> bool:
    from ezdxf import path as ezpath
    t = e.dxftype()
    try:
        if t == "HATCH":
            paths = list(ezpath.from_hatch(e))
        elif t in ("SOLID", "TRACE"):
            pts = [e.dxf.vtx0, e.dxf.vtx1, e.dxf.vtx3, e.dxf.vtx2]
            xs = [p.x for p in pts] + [pts[0].x]
            ys = [p.y for p in pts] + [pts[0].y]
            ax.fill(xs, ys, color=color, alpha=0.45, zorder=5)
            return True
        elif t == "POINT":
            ax.plot([e.dxf.location.x], [e.dxf.location.y], marker="o", color=color, zorder=6)
            return True
        else:
            paths = [ezpath.make_path(e)]
    except Exception:
        return False
    drew = False
    for p in paths:
        try:
            pts = list(p.flattening(distance=0.01 * max(1.0, 1.0), segments=8))
        except Exception:
            continue
        if len(pts) < 2:
            continue
        xs = [v.x for v in pts]
        ys = [v.y for v in pts]
        if t == "HATCH":
            ax.fill(xs, ys, color=color, alpha=0.35, zorder=4)
        ax.plot(xs, ys, color=color, linewidth=lw, zorder=6, solid_capstyle="round")
        drew = True
    return drew


def _banner_text(record: dict[str, Any]) -> str | None:
    if record["status"] == "ok":
        return None
    codes = [c["code"] for c in record.get("confirmation_required", [])] + [w["code"] for w in record.get("warnings", [])]
    label = "NEEDS CONFIRMATION" if record["status"] == "needs_confirmation" else "WARNING"
    return f"{label}: " + ", ".join(dict.fromkeys(codes))[:160]


def render_proof_for_record(record: dict[str, Any], doc, out_dir: Path, recs=None, inserts=None,
                            items_filter: list[str] | None = None, roi=None, dpi: int = 130) -> dict[str, Any]:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.lines import Line2D
    from ezdxf.addons.drawing import Frontend, RenderContext
    from ezdxf.addons.drawing.matplotlib import MatplotlibBackend
    from ezdxf.addons.drawing.config import Configuration, BackgroundPolicy, ColorPolicy

    if recs is None or inserts is None:
        recs, inserts, _ = _collect(doc)
    by_handle_rec = {r.handle: r for r in recs}
    by_handle_ins = {i["handle"]: i for i in inserts}
    colors = {it["item"]: it["color"] for it in record["items"]}
    fp = _font_props()

    fig = plt.figure(figsize=(14, 10), dpi=dpi)
    ax = fig.add_axes([0.02, 0.04, 0.70, 0.88])
    ax.set_axis_off()
    ctx = RenderContext(doc)
    cfg = Configuration(background_policy=BackgroundPolicy.WHITE, color_policy=ColorPolicy.CUSTOM, custom_fg_color="#c8c8c8")
    try:
        Frontend(ctx, backend=MatplotlibBackend(ax), config=cfg).draw_layout(doc.modelspace(), finalize=True)
    except Exception:
        pass
    full_bb = _extents(doc)
    ax.set_aspect("equal", adjustable="box")

    drawn = Counter()
    boxes: dict[str, list[float]] = {}

    def grow(item, bb):
        if bb is None:
            return
        b = boxes.get(item)
        if b is None:
            boxes[item] = list(bb)
        else:
            b[0], b[1] = min(b[0], bb[0]), min(b[1], bb[1])
            b[2], b[3] = max(b[2], bb[2]), max(b[3], bb[3])

    for d in record["entities"]:
        item = d["item"]
        if items_filter and item not in items_filter:
            continue
        color = colors.get(item, "#000000")
        if d["kind"] == "insert":
            ins = by_handle_ins.get(d["handle"])
            x, y = d["point"]
            ax.scatter([x], [y], s=90, color=color, edgecolors="black", linewidths=0.6, zorder=7)
            drawn[item] += 1
            grow(item, (x, y, x, y))
            continue
        r = by_handle_rec.get(d["handle"])
        if r is None:
            continue
        if _draw_entity(ax, r.e, color):
            drawn[item] += 1
            grow(item, r.bbox if r.bbox else (r.anchor + r.anchor if r.anchor else None))

    view = roi or record.get("roi_bbox") or full_bb
    if view:
        px = max((view[2] - view[0]) * 0.05, 1e-6)
        py = max((view[3] - view[1]) * 0.05, 1e-6)
        ax.set_xlim(view[0] - px, view[2] + px)
        ax.set_ylim(view[1] - py, view[3] + py)

    # scale bar
    try:
        x0, x1 = ax.get_xlim()
        span = abs(x1 - x0)
        raw = span / 5
        mag = 10 ** math.floor(math.log10(raw)) if raw > 0 else 1
        step = min((1, 2, 5, 10), key=lambda s: abs(s * mag - raw)) * mag
        y0, y1 = ax.get_ylim()
        bx = min(x0, x1) + span * 0.03
        by = min(y0, y1) + abs(y1 - y0) * 0.04
        ax.plot([bx, bx + step], [by, by], color="black", linewidth=3, zorder=8)
        unit = record["units"]["source_unit"]
        ax.text(bx + step / 2, by + abs(y1 - y0) * 0.012, f"{step:g} {unit}", ha="center", fontsize=8, zorder=8)
    except Exception:
        pass

    # legend
    handles = [Line2D([0], [0], color="#c8c8c8", lw=2, label="not measured")]
    for it in record["items"]:
        if items_filter and it["item"] not in items_filter:
            continue
        q = it["quantity"]
        handles.append(Line2D([0], [0], color=it["color"], lw=4,
                              label=f"{it['item']}: {q:g} {it['unit']}" if isinstance(q, (int, float)) else f"{it['item']}"))
    leg = fig.legend(handles=handles, loc="center left", bbox_to_anchor=(0.73, 0.5), frameon=False, prop=fp, fontsize=9)
    banner = _banner_text(record)
    title = f"Proof overlay - {record['source']['file']} - takeoff {record['takeoff_id']}"
    fig.text(0.02, 0.955, title, fontsize=11, fontproperties=fp)
    if banner:
        fig.text(0.02, 0.925, banner, fontsize=9, color="white", fontproperties=fp,
                 bbox={"facecolor": "#b00020" if record["status"] == "needs_confirmation" else "#c77700", "pad": 3})
    suffix = "" if not items_filter else "_sel_" + hashlib.sha1("|".join(items_filter).encode("utf-8")).hexdigest()[:8]
    target = out_dir / f"{Path(record['source']['file']).stem}_proof_{record['takeoff_id']}{suffix}.png"
    fig.savefig(target, dpi=dpi, facecolor="white")

    crops = []
    if not items_filter:
        for it in record["items"]:
            bb = boxes.get(it["item"])
            if not bb:
                continue
            pad_x = max((bb[2] - bb[0]) * 0.08, 1e-6)
            pad_y = max((bb[3] - bb[1]) * 0.08, 1e-6)
            if bb[2] - bb[0] < 1e-9:
                pad_x = max(pad_x, 1.0)
            if bb[3] - bb[1] < 1e-9:
                pad_y = max(pad_y, 1.0)
            ax.set_xlim(bb[0] - pad_x, bb[2] + pad_x)
            ax.set_ylim(bb[1] - pad_y, bb[3] + pad_y)
            idx = record["items"].index(it) + 1
            slug = re.sub(r"[^A-Za-z0-9]+", "_", it["item"]).strip("_")[:24]
            tag = hashlib.sha1(it["item"].encode("utf-8")).hexdigest()[:6]
            cp = out_dir / f"{Path(record['source']['file']).stem}_proof_{record['takeoff_id']}_{idx:02d}_{slug + '_' if slug else ''}{tag}.png"
            fig.savefig(cp, dpi=90, facecolor="white")
            crops.append({"item": it["item"], "path": str(cp)})
            if len(crops) >= 8:
                break
    plt.close(fig)
    return {"path": str(target), "item_crops": crops, "drawn_by_item": dict(drawn), "banner": banner}


@_guard
def render_proof_overlay(takeoff_id: str, output_dir: str | None = None, items: list[str] | None = None,
                         roi_bbox: list[float] | None = None, dpi: int = 130) -> dict[str, Any]:
    rec = load_takeoff(takeoff_id)
    roi = _check_roi(roi_bbox)
    if items is not None:
        if isinstance(items, str):
            items = [items]
        known = {it["item"] for it in rec["items"]}
        bad = [i for i in items if i not in known]
        if bad:
            raise TakeoffError("INVALID_ARGUMENT", f"Unknown items {bad}. Known: {sorted(known)}")
    info = S.load_source(rec["source_path"], rec.get("converter"))
    out_dir = _default_out_dir(info, output_dir)
    pr = render_proof_for_record(rec, info["doc"], out_dir, items_filter=items, roi=roi, dpi=int(dpi))
    status = rec["status"] if rec["status"] != "needs_confirmation" else "needs_confirmation"
    res = {"takeoff_id": takeoff_id, "proof_image": pr["path"], "item_crops": pr["item_crops"],
           "drawn_by_item": pr["drawn_by_item"], "banner": pr["banner"], "warnings": rec["warnings"],
           "confidence": rec["confidence"]}
    if status == "needs_confirmation":
        res["confirmation_required"] = rec["confirmation_required"]
    return _finalize(res, status, "Open the proof image and check that the colored objects match the intended items.")


# ---------------------------------------------------------------------------
# 6. cad_auto_clean
# ---------------------------------------------------------------------------

@_guard
def auto_clean(file_path: str, output_path: str | None = None, output_dir: str | None = None,
               actions: list[str] | None = None, tolerance: float = 1e-3, layer0_target: str = "LAYER0_MOVED",
               remove_cross_layer_duplicates: bool = False, dry_run: bool = False, overwrite: bool = False,
               converter: str | None = None) -> dict[str, Any]:
    converter = _check_converter_arg(converter)
    info = S.load_source(file_path, converter)
    src = info["source_path"]
    dxf = Path(info["dxf_path"])
    if output_path:
        target = validate_path(output_path, must_exist=False, allowed_extensions=frozenset({".dxf"}))
        if target.resolve() == src.resolve():
            raise TakeoffError("WOULD_OVERWRITE_SOURCE", "Output path is the source drawing.")
        out_arg = str(target)
    elif info["format"]["format"] == "dwg":
        d = validate_output_dir(output_dir, src.parent) if output_dir else validate_path(
            str(src.parent), must_exist=False, allowed_extensions=None, allow_dir=True)
        base = d / f"{src.stem}_clean.dxf"
        if not overwrite:
            base = D._free_path(d / src.name, "_clean", ".dxf")
        out_arg = str(base)
    else:
        out_arg = None
    res = D.auto_fix(str(dxf), output_path=out_arg, output_dir=output_dir, actions=actions, tolerance=tolerance,
                     layer0_target=layer0_target, remove_cross_layer_duplicates=remove_cross_layer_duplicates,
                     dry_run=dry_run, overwrite=overwrite)
    if not res.get("ok"):
        err = res.get("error") or {}
        raise TakeoffError(err.get("code", "CLEAN_FAILED"), err.get("message", "clean failed"))
    trust = source_trust(info)
    changes = res.get("changes") or res.get("change_log") or []
    log_path = None
    if not dry_run and res.get("output_path"):
        log_path = Path(res["output_path"]).with_suffix(".changes.json")
        if log_path.exists() and not overwrite:
            n = 2
            while log_path.exists():
                log_path = Path(res["output_path"]).with_suffix(f".changes_{n}.json")
                n += 1
        atomic_write_text(log_path, json.dumps({
            "schema_version": SCHEMA_VERSION, "source": str(src), "source_sha256": info["source_sha256"],
            "output": res.get("output_path"), "changes": changes,
            "summary": {k: res.get(k) for k in res if k.startswith("removed") or k.startswith("moved")},
        }, ensure_ascii=False, indent=1, default=str))
    out = {
        "source": _source_block(info),
        "source_unchanged": S.sha256_file(src) == info["source_sha256"],
        "output_path": res.get("output_path"),
        "change_log_path": str(log_path) if log_path else None,
        "dry_run": res.get("dry_run", dry_run),
        "changes_count": len(changes) if isinstance(changes, list) else None,
        "changes_sample": changes[:20] if isinstance(changes, list) else changes,
        "verification": res.get("verification"),
        "warnings": trust["warnings"],
        "limitations": [
            "Only exact duplicates, zero-length entities and modelspace layer-0 entities are changed.",
            "Partial collinear overlaps, open polylines, Z values and dimension text overrides are not fixed.",
        ],
    }
    for k in ("removed_duplicates", "removed_zero_length", "moved_layer0", "before", "after"):
        if k in res:
            out[k] = res[k]
    verified = dry_run or (res.get("verification") or {}).get("passed", True)
    status = "ok" if verified and not trust["warnings"] else "warning"
    if not verified:
        out["warnings"] = out["warnings"] + [{"code": "CLEAN_VERIFICATION_FAILED", "message": "The cleaned copy did not pass re-audit verification."}]
    return _finalize(out, status, "Measure the cleaned copy with cad_measure_qto if duplicates affected quantities; otherwise measure the original (duplicates are excluded by default).")


# ---------------------------------------------------------------------------
# 7. cad_export_boq_report
# ---------------------------------------------------------------------------

def _pick_report_base(src: Path, output_dir: str | None, takeoff_id: str, overwrite: bool) -> Path:
    d = validate_output_dir(output_dir, src.parent) if output_dir else src.parent
    base = d / f"{src.stem}_takeoff_{takeoff_id}"
    if not overwrite:
        n = 1
        cand = base
        while cand.with_suffix(".xlsx").exists() or cand.with_suffix(".html").exists():
            n += 1
            cand = d / f"{src.stem}_takeoff_{takeoff_id}_{n}"
        base = cand
    return base


@_guard
def export_boq_report(takeoff_id: str, output_dir: str | None = None, title: str | None = None,
                      language: str = "ko", overwrite: bool = False, allow_unconfirmed: bool = False) -> dict[str, Any]:
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image as XLImage
    from openpyxl.styles import Font, PatternFill

    rec = load_takeoff(takeoff_id)
    if rec["status"] == "needs_confirmation" and not allow_unconfirmed:
        res = {"takeoff_id": takeoff_id, "confirmation_required": rec["confirmation_required"],
               "note": "No report was written because the takeoff is not confirmed."}
        return _finalize(res, "needs_confirmation", "Resolve confirmation_required in cad_measure_qto and measure again, or pass allow_unconfirmed=true to export a report marked UNCONFIRMED.")
    src = Path(rec["source_path"])
    base = _pick_report_base(src, output_dir, takeoff_id, overwrite)
    xlsx = base.with_suffix(".xlsx")
    htmlp = base.with_suffix(".html")
    xlsx = validate_path(str(xlsx), must_exist=False, allowed_extensions=frozenset({".xlsx"}))
    htmlp = validate_path(str(htmlp), must_exist=False, allowed_extensions=frozenset({".html"}))
    for p in (xlsx, htmlp):
        if p.resolve() == src.resolve():
            raise TakeoffError("WOULD_OVERWRITE_SOURCE", "Output path is the source drawing.")

    unconfirmed = rec["status"] == "needs_confirmation"
    wb = Workbook()
    ws = wb.active
    ws.title = "요약"
    bold = Font(bold=True)
    ws["A1"] = title or f"물량 산출 보고서 - {src.name}"
    ws["A1"].font = Font(bold=True, size=14)
    rows = [
        ("상태", ("UNCONFIRMED - " if unconfirmed else "") + rec["status"]),
        ("신뢰도", rec["confidence"]),
        ("takeoff_id", takeoff_id),
        ("원본", src.name),
        ("SHA-256", rec["source_sha256"]),
        ("단위", rec["units"]["output_unit"]),
        ("측정 공간", "modelspace"),
    ]
    for i, (k, v) in enumerate(rows, start=3):
        ws.cell(i, 1, k).font = bold
        ws.cell(i, 2, v)
    if unconfirmed or rec["status"] == "warning":
        ws["B3"].fill = PatternFill("solid", fgColor="F8CBAD")

    wq = wb.create_sheet("물량표")
    headers = ["항목", "측정", "수량", "단위", "객체 수", "색상"]
    for c, h in enumerate(headers, start=1):
        wq.cell(1, c, h).font = bold
    start = 2
    for i, it in enumerate(rec["items"]):
        rr = start + i
        wq.cell(rr, 1, it["item"])
        wq.cell(rr, 2, it["measure"])
        wq.cell(rr, 3, it["quantity"])
        wq.cell(rr, 4, it["unit"])
        wq.cell(rr, 5, it["entity_count"])
        wq.cell(rr, 6, it["color"])
    end = start + len(rec["items"]) - 1
    tr = end + 2
    for m, label in (("length", "길이 합계"), ("area", "면적 합계"), ("count", "개수 합계")):
        wq.cell(tr, 1, label).font = bold
        if len(rec["items"]):
            wq.cell(tr, 3, f'=SUMIF(B{start}:B{end},"{m}",C{start}:C{end})')
        else:
            wq.cell(tr, 3, 0)
        tr += 1

    wa = wb.create_sheet("감사요약")
    wa.cell(1, 1, "코드").font = bold
    wa.cell(1, 2, "내용").font = bold
    rr = 2
    for c in rec["confirmation_required"]:
        wa.cell(rr, 1, "CONFIRM: " + c["code"])
        wa.cell(rr, 2, c["message"])
        rr += 1
    for w in rec["warnings"]:
        wa.cell(rr, 1, w["code"])
        wa.cell(rr, 2, w["message"])
        rr += 1
    wa.cell(rr + 1, 1, "중복 제외").font = bold
    wa.cell(rr + 1, 2, json.dumps({k: v for k, v in rec["duplicates"].items() if k != "excluded_handles"}, ensure_ascii=False))
    rr += 3
    wa.cell(rr, 1, "매핑되지 않은 레이어").font = bold
    rr += 1
    for g in rec["unmapped"][:50]:
        wa.cell(rr, 1, g["layer"])
        wa.cell(rr, 2, f"{g['entities']} entities, length {g['length']}")
        rr += 1

    wd = wb.create_sheet("상세내역")
    for c, h in enumerate(["항목", "핸들", "종류", "유형/블록", "레이어"], start=1):
        wd.cell(1, c, h).font = bold
    for i, d in enumerate(rec["entities"][:50000], start=2):
        wd.cell(i, 1, d["item"])
        wd.cell(i, 2, str(d["handle"]))
        wd.cell(i, 3, d["kind"])
        wd.cell(i, 4, d.get("type") or d.get("block"))
        wd.cell(i, 5, d["layer"])

    proof = rec.get("proof") or {}
    wp = wb.create_sheet("근거이미지")
    img_paths = []
    for cand in [proof.get("path")] + [c.get("path") for c in proof.get("item_crops", [])]:
        if not cand:
            continue
        try:
            img_paths.append(str(validate_path(cand, must_exist=True, allowed_extensions=frozenset({".png"}))))
        except (SecurityError, OSError):
            continue
    row = 1
    embedded = 0
    for p in img_paths:
        if p and Path(p).is_file():
            try:
                img = XLImage(p)
                scale = min(1.0, 900 / max(img.width, 1))
                img.width = int(img.width * scale)
                img.height = int(img.height * scale)
                wp.add_image(img, f"A{row}")
                row += int(img.height / 20) + 2
                embedded += 1
            except Exception:
                wp.cell(row, 1, str(p))
                row += 1
    wb.save(xlsx)

    # HTML
    ko = language != "en"
    def esc(x):
        return html.escape(str(x))
    parts = ["<!doctype html><html><head><meta charset='utf-8'><title>takeoff report</title>",
             "<style>body{font-family:sans-serif;margin:24px}table{border-collapse:collapse}td,th{border:1px solid #bbb;padding:4px 8px}"
             ".banner{padding:8px;color:#fff;font-weight:bold}.needs_confirmation{background:#b00020}.warning{background:#c77700}.ok{background:#2e7d32}"
             "img{max-width:100%;border:1px solid #ccc;margin:8px 0}</style></head><body>"]
    parts.append(f"<h1>{esc(title or ('물량 산출 보고서' if ko else 'Quantity takeoff report'))}</h1>")
    parts.append(f"<div class='banner {esc(rec['status'])}'>{esc(('UNCONFIRMED - ' if unconfirmed else '') + rec['status'])} / confidence: {esc(rec['confidence'])}</div>")
    parts.append(f"<p>{esc(src.name)} · takeoff {esc(takeoff_id)} · unit {esc(rec['units']['output_unit'])}</p>")
    parts.append("<h2>" + ("물량표" if ko else "Quantities") + "</h2><table><tr><th>item</th><th>measure</th><th>quantity</th><th>unit</th><th>objects</th></tr>")
    for it in rec["items"]:
        parts.append(f"<tr><td><span style='display:inline-block;width:12px;height:12px;background:{esc(it['color'])}'></span> {esc(it['item'])}</td>"
                     f"<td>{esc(it['measure'])}</td><td style='text-align:right'>{esc(it['quantity'])}</td><td>{esc(it['unit'])}</td><td>{esc(it['entity_count'])}</td></tr>")
    parts.append("</table>")
    parts.append("<h2>" + ("감사 요약" if ko else "Audit summary") + "</h2><ul>")
    for c in rec["confirmation_required"]:
        parts.append(f"<li><b>CONFIRM {esc(c['code'])}</b>: {esc(c['message'])}</li>")
    for w in rec["warnings"]:
        parts.append(f"<li><b>{esc(w['code'])}</b>: {esc(w['message'])}</li>")
    if not rec["warnings"] and not rec["confirmation_required"]:
        parts.append("<li>" + ("경고 없음" if ko else "No warnings") + "</li>")
    parts.append("</ul>")
    if rec["unmapped"]:
        parts.append("<h3>" + ("매핑되지 않은 레이어" if ko else "Unmapped layers") + "</h3><ul>")
        for g in rec["unmapped"][:30]:
            parts.append(f"<li>{esc(g['layer'])}: {g['entities']} entities, length {g['length']}</li>")
        parts.append("</ul>")
    parts.append("<h2>" + ("근거 이미지" if ko else "Proof images") + "</h2>")
    for p in img_paths:
        if p and Path(p).is_file():
            uri = D._img_data_uri(p)
            if uri:
                parts.append(f"<img src='{uri}' alt='proof'>")
    parts.append("</body></html>")
    atomic_write_text(htmlp, "".join(parts))

    status = rec["status"]
    res = {"takeoff_id": takeoff_id, "xlsx_path": str(xlsx), "html_path": str(htmlp),
           "embedded_images": embedded, "confidence": rec["confidence"], "warnings": rec["warnings"],
           "unconfirmed": unconfirmed}
    return _finalize(res, status, "Open the HTML report (images embedded) and the XLSX; totals are SUMIF formulas over the quantity table.")
