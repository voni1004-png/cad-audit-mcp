"""Deterministic DXF inspection, BOM quantity takeoff, drawing QA audit and rendering."""

from __future__ import annotations

import csv
import io
import json
import math
import re
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable

import ezdxf
from ezdxf import bbox as ezbbox
from ezdxf import units as ezunits
from ezdxf.math import Matrix44, Vec3

from . import __version__
from .security import (
    MAX_ENTITIES,
    SecurityError,
    atomic_write_bytes,
    atomic_write_text,
    validate_output_dir,
    validate_path,
)

VERSION = __version__

# ---------------------------------------------------------------------------
# Units
# ---------------------------------------------------------------------------

_UNIT_ALIASES = {
    "mm": "mm", "millimeter": "mm", "millimeters": "mm", "millimetre": "mm",
    "cm": "cm", "centimeter": "cm", "centimeters": "cm",
    "m": "m", "meter": "m", "meters": "m", "metre": "m",
    "km": "km",
    "inch": "in", "inches": "in", "in": "in", '"': "in",
    "ft": "ft", "feet": "ft", "foot": "ft", "'": "ft",
    "yd": "yd", "yard": "yd", "yards": "yd",
}
# meters per unit
_TO_M = {
    "mm": 0.001, "cm": 0.01, "m": 1.0, "km": 1000.0,
    "in": 0.0254, "ft": 0.3048, "yd": 0.9144,
}
_INSUNITS_NAME = {
    0: "unitless", 1: "in", 2: "ft", 3: "mi", 4: "mm", 5: "cm", 6: "m", 7: "km",
    8: "microinch", 9: "mil", 10: "yd", 11: "angstrom", 12: "nm", 13: "um",
    14: "dm", 15: "dam", 16: "hm", 17: "gm", 18: "au", 19: "ly", 20: "pc",
    21: "us_survey_ft", 22: "us_survey_in", 23: "us_survey_yd", 24: "us_survey_mi",
}


class CadAuditError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


def _insunits(doc) -> tuple[int, str, float | None]:
    code = int(doc.header.get("$INSUNITS", 0) or 0)
    name = _INSUNITS_NAME.get(code, "unitless")
    to_m: float | None = None
    try:
        factor = ezunits.METER_FACTOR[code] if 0 <= code < len(ezunits.METER_FACTOR) else None
        if factor:
            to_m = 1.0 / float(factor)
    except Exception:
        to_m = None
    if name in _TO_M:
        to_m = _TO_M[name]
    return code, name, to_m


def _resolve_units(doc, unit: str, assume_source_unit: str | None = None) -> dict[str, Any]:
    code, src_name, src_to_m = _insunits(doc)
    warnings: list[str] = []
    if src_to_m is None and assume_source_unit:
        a = _UNIT_ALIASES.get(assume_source_unit.strip().lower())
        if not a:
            raise CadAuditError("INVALID_UNIT", f"Unknown assume_source_unit: {assume_source_unit}")
        src_name, src_to_m = a, _TO_M[a]
    u = (unit or "auto").strip().lower()
    if u == "auto":
        if src_to_m is None:
            warnings.append(
                "Drawing units are unitless/unknown ($INSUNITS=0). Quantities are reported in raw drawing units; "
                "pass unit=... together with assume_source_unit=... to convert."
            )
        return {
            "source_insunits": code, "source_unit": src_name, "output_unit": src_name,
            "length_factor": 1.0, "area_factor": 1.0, "unit_warnings": warnings,
        }
    target = _UNIT_ALIASES.get(u)
    if not target:
        raise CadAuditError("INVALID_UNIT", f"Unknown unit '{unit}'. Use auto, mm, cm, m, km, inch, ft or yd.")
    if src_to_m is None:
        warnings.append(
            f"Drawing units are unitless/unknown; values are treated as if already in {target} (no conversion)."
        )
        lf = 1.0
    else:
        lf = src_to_m / _TO_M[target]
    return {
        "source_insunits": code, "source_unit": src_name, "output_unit": target,
        "length_factor": lf, "area_factor": lf * lf, "unit_warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def load_dxf(file_path: str | Path):
    path = validate_path(file_path, must_exist=True)
    try:
        doc = ezdxf.readfile(str(path))
    except ezdxf.DXFStructureError as exc:
        # try recovery loader for minor structural issues
        try:
            from ezdxf import recover
            doc, auditor = recover.readfile(str(path))
        except Exception:
            raise CadAuditError("INVALID_DXF", f"Not a valid DXF file: {exc}") from None
    except OSError as exc:
        raise CadAuditError("READ_ERROR", f"Could not read file: {exc}") from None
    except Exception as exc:  # ezdxf raises DXFError subclasses / Unicode errors
        raise CadAuditError("INVALID_DXF", f"Could not parse DXF: {type(exc).__name__}: {exc}") from None
    n = len(doc.entitydb)
    if n > MAX_ENTITIES:
        raise SecurityError("TOO_MANY_ENTITIES", f"DXF has {n} objects, exceeding MAX_ENTITIES={MAX_ENTITIES}.")
    return path, doc


def _err(exc: Exception) -> dict[str, Any]:
    code = getattr(exc, "code", type(exc).__name__)
    return {"ok": False, "error": {"code": code, "message": getattr(exc, "message", str(exc))}}


# ---------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------

def _bulge_segment(p0: tuple[float, float], p1: tuple[float, float], b: float) -> tuple[float, float]:
    """Return (arc_length, signed_segment_area) for a bulge segment."""
    c = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
    if abs(b) <= 1e-12 or c <= 0.0:
        return c, 0.0
    theta = 4.0 * math.atan(b)
    r = c * (1.0 + b * b) / (4.0 * abs(b))
    return r * abs(theta), 0.5 * r * r * (theta - math.sin(theta))


def polyline_metrics(points: list[tuple[float, float, float]], closed: bool) -> dict[str, float]:
    """Exact length/area of a 2D polyline with bulges (shoelace + signed arc segments).

    Coordinates are shifted to the first vertex before the shoelace sum to keep precision
    on large survey/UTM coordinates.
    """
    n = len(points)
    if n == 0:
        return {"length": 0.0, "area": 0.0, "gap": 0.0}
    ox, oy = points[0][0], points[0][1]
    pts = [(p[0] - ox, p[1] - oy, p[2]) for p in points]
    gap = math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1])
    seg_count = n if closed else n - 1
    length = 0.0
    shoelace = 0.0
    arc_area = 0.0
    for i in range(seg_count):
        x0, y0, b = pts[i]
        x1, y1, _ = pts[(i + 1) % n]
        seg_len, seg_area = _bulge_segment((x0, y0), (x1, y1), b)
        length += seg_len
        shoelace += x0 * y1 - x1 * y0
        arc_area += seg_area
    geom_closed = n > 2 and gap <= 1e-9
    if geom_closed and not closed:
        # closing edge from last vertex to first (adds the missing shoelace term)
        shoelace += pts[-1][0] * pts[0][1] - pts[0][0] * pts[-1][1]
        seg_len, seg_area = _bulge_segment((pts[-1][0], pts[-1][1]), (pts[0][0], pts[0][1]), pts[-1][2])
        length += seg_len
        arc_area += seg_area
    area = abs(0.5 * shoelace + arc_area) if (closed or geom_closed) else 0.0
    return {"length": length, "area": area, "gap": gap}


def _flatten_path_length(entity) -> float:
    from ezdxf import path as ezpath
    try:
        p = ezpath.make_path(entity)
    except Exception:
        return 0.0
    pts = list(p.flattening(distance=0.001, segments=16))
    total = 0.0
    for a, b in zip(pts, pts[1:]):
        total += (b - a).magnitude
    return total


def _poly_signed_area(pts: list[tuple[float, float]]) -> float:
    if len(pts) < 3:
        return 0.0
    ox, oy = pts[0]
    s_ = 0.0
    for (x0, y0), (x1, y1) in zip(pts, pts[1:] + pts[:1]):
        s_ += (x0 - ox) * (y1 - oy) - (x1 - ox) * (y0 - oy)
    return 0.5 * s_


def _path_area(entity) -> float:
    """Hatch area: outer loops minus holes plus islands, using nesting depth (orientation independent)."""
    from ezdxf import path as ezpath
    try:
        paths = [p for p in ezpath.from_hatch(entity)]
    except Exception:
        return 0.0

    def flat_area(p) -> float:
        return abs(_poly_signed_area([(v.x, v.y) for v in p.flattening(distance=0.0005, segments=16)]))

    try:
        from ezdxf.path import nesting
        structure = nesting.make_polygon_structure(paths)
    except Exception:
        structure = None
    if not structure:
        return abs(sum(_poly_signed_area([(v.x, v.y) for v in p.flattening(distance=0.0005, segments=16)]) for p in paths))

    total = 0.0

    def walk(node, depth: int) -> None:
        nonlocal total
        # node is [path, [children...]]
        if isinstance(node, (list, tuple)):
            p, children = node[0], (node[1] if len(node) > 1 else [])
        else:
            p, children = node, []
        total += ((-1) ** depth) * flat_area(p)
        for ch in children:
            walk(ch, depth + 1)

    for top in structure:
        walk(top, 0)
    return abs(total)


def _ellipse_area(e) -> float:
    a = Vec3(e.dxf.major_axis).magnitude
    b = a * float(e.dxf.ratio)
    sweep = float(e.dxf.end_param) - float(e.dxf.start_param)
    if sweep <= 0:
        sweep += math.tau
    if abs(sweep - math.tau) < 1e-9:
        return math.pi * a * b
    return 0.0


def _arc_sweep(e) -> float:
    s = math.radians(float(e.dxf.start_angle))
    t = math.radians(float(e.dxf.end_angle))
    sw = (t - s) % math.tau
    return sw if sw > 1e-12 else math.tau


def _lwpoly_points(e) -> list[tuple[float, float, float]]:
    return [(float(x), float(y), float(b)) for x, y, _sw, _ew, b in e.get_points("xyseb")]


def _poly2d_points(e) -> list[tuple[float, float, float]]:
    return [(float(v.dxf.location.x), float(v.dxf.location.y), float(v.dxf.get("bulge", 0.0))) for v in e.vertices]


def entity_measure(e) -> dict[str, Any]:
    """Length / area of a single (already transformed) entity in drawing units."""
    t = e.dxftype()
    res: dict[str, Any] = {"type": t, "length": 0.0, "area": 0.0, "closed": None}
    try:
        if t == "LINE":
            res["length"] = (Vec3(e.dxf.end) - Vec3(e.dxf.start)).magnitude
        elif t == "CIRCLE":
            r = float(e.dxf.radius)
            res["length"] = math.tau * r
            res["area"] = math.pi * r * r
            res["closed"] = True
        elif t == "ARC":
            r = float(e.dxf.radius)
            res["length"] = r * _arc_sweep(e)
        elif t == "LWPOLYLINE":
            m = polyline_metrics(_lwpoly_points(e), bool(e.closed))
            res.update(length=m["length"], area=m["area"], closed=bool(e.closed) or m["gap"] <= 1e-9)
        elif t == "POLYLINE":
            mode = e.get_mode()
            if mode == "AcDb3dPolyline":
                vs = [Vec3(v.dxf.location) for v in e.vertices]
                ln = sum((b - a).magnitude for a, b in zip(vs, vs[1:]))
                if e.is_closed and len(vs) > 1:
                    ln += (vs[0] - vs[-1]).magnitude
                res.update(length=ln, closed=bool(e.is_closed))
            elif mode == "AcDb2dPolyline":
                m = polyline_metrics(_poly2d_points(e), bool(e.is_closed))
                res.update(length=m["length"], area=m["area"], closed=bool(e.is_closed) or m["gap"] <= 1e-9)
        elif t == "ELLIPSE":
            res["length"] = _flatten_path_length(e)
            res["area"] = _ellipse_area(e)
        elif t in ("SPLINE", "HELIX"):
            res["length"] = _flatten_path_length(e)
            if t == "SPLINE" and e.closed:
                from ezdxf import path as _ezp
                pp = _ezp.make_path(e)
                res["area"] = abs(_poly_signed_area([(v.x, v.y) for v in pp.flattening(distance=0.0005, segments=16)]))
                res["closed"] = True
        elif t == "HATCH":
            res["area"] = _path_area(e)
            res["closed"] = True
        elif t == "SOLID" or t == "TRACE":
            pts = [e.dxf.vtx0, e.dxf.vtx1, e.dxf.vtx3, e.dxf.vtx2]
            s = 0.0
            for a, b in zip(pts, pts[1:] + pts[:1]):
                s += a.x * b.y - b.x * a.y
            res["area"] = abs(0.5 * s)
        elif t == "3DFACE":
            pass
    except Exception as exc:  # never crash the whole BOM on one bad entity
        res["measure_error"] = f"{type(exc).__name__}: {exc}"
    return res


# ---------------------------------------------------------------------------
# Block expansion
# ---------------------------------------------------------------------------

MAX_EXPANDED_ENTITIES = 2_000_000
EXPANSION_WARNINGS: list[str] = []


def _minsert_count(insert) -> int:
    try:
        r = max(int(insert.dxf.get("row_count", 1) or 1), 1)
        c = max(int(insert.dxf.get("column_count", 1) or 1), 1)
        return r * c
    except Exception:
        return 1


def iter_modelspace(doc, expand_blocks: bool = True, max_depth: int = 16):
    """Yield (entity, top_insert_or_None, depth) with INSERT expanded to virtual entities.

    Layer '0' entities inside a block inherit the INSERT layer (CAD convention).
    Guards against circular block references and expansion bombs (nested MINSERT arrays).
    """
    budget = {"n": 0}
    EXPANSION_WARNINGS.clear()

    def rec(insert, top, depth, inherited_layer, ancestors: frozenset):
        name = insert.dxf.name
        if name in ancestors:
            EXPANSION_WARNINGS.append(f"circular block reference skipped: {name}")
            return
        if depth >= max_depth:
            EXPANSION_WARNINGS.append(f"block nesting deeper than {max_depth} skipped: {name}")
            return
        mcount = _minsert_count(insert)
        if mcount > MAX_EXPANDED_ENTITIES:
            raise SecurityError("EXPANSION_LIMIT", "MINSERT array exceeds the expansion limit.")
        try:
            instances = insert.multi_insert() if mcount > 1 else [insert]
        except Exception:
            instances = [insert]
        for inst in instances:
            try:
                virt_iter = inst.virtual_entities()
            except Exception as exc:
                EXPANSION_WARNINGS.append(f"block {name} could not be expanded: {type(exc).__name__}")
                continue
            while True:
                try:
                    v = next(virt_iter)
                except StopIteration:
                    break
                except Exception as exc:
                    EXPANSION_WARNINGS.append(f"entity in block {name} skipped: {type(exc).__name__}")
                    continue
                budget["n"] += 1
                if budget["n"] > MAX_EXPANDED_ENTITIES:
                    raise SecurityError("EXPANSION_LIMIT", f"Expanded block entities exceed {MAX_EXPANDED_ENTITIES}.")
                if v.dxftype() == "INSERT":
                    lyr = v.dxf.layer if v.dxf.layer != "0" else inherited_layer
                    yield from rec(v, top, depth + 1, lyr, ancestors | {name})
                    continue
                if v.dxf.layer == "0" and inherited_layer:
                    try:
                        v.dxf.layer = inherited_layer
                    except Exception:
                        pass
                yield v, top, depth + 1

    for e in doc.modelspace():
        if e.dxftype() == "INSERT" and expand_blocks:
            yield e, e, 0  # the insert itself (for counts)
            yield from rec(e, e, 0, e.dxf.layer, frozenset())
        else:
            yield e, None, 0


def _insert_instances(doc):
    """Yield (insert, block_name, count) for top-level inserts with MINSERT expansion."""
    for e in doc.modelspace().query("INSERT"):
        try:
            cnt = int(e.mcount)
        except Exception:
            cnt = 1
        yield e, e.dxf.name, max(cnt, 1)


def _nested_counts(doc, block_name: str, mult: int, depth: int, seen: frozenset, out: Counter) -> None:
    if depth > 16 or block_name not in doc.blocks:
        return
    for e in doc.blocks[block_name]:
        if e.dxftype() == "INSERT":
            try:
                c = int(e.mcount)
            except Exception:
                c = 1
            c = max(c, 1) * mult
            out[e.dxf.name] += c
            if e.dxf.name not in seen:
                _nested_counts(doc, e.dxf.name, c, depth + 1, seen | {e.dxf.name}, out)


# ---------------------------------------------------------------------------
# cad_inspect
# ---------------------------------------------------------------------------

def _r(x: float, n: int = 6) -> float:
    return round(float(x), n)


def _pt(p) -> list[float]:
    v = Vec3(p)
    return [_r(v.x), _r(v.y), _r(v.z)]


def inspect(file_path: str) -> dict[str, Any]:
    try:
        path, doc = load_dxf(file_path)
    except (SecurityError, CadAuditError) as exc:
        return _err(exc)
    msp = doc.modelspace()
    code, unit_name, _ = _insunits(doc)
    type_counts = Counter(e.dxftype() for e in msp)
    layer_counts: Counter = Counter(e.dxf.layer for e in msp)
    block_layer_counts: Counter = Counter()
    for b in doc.blocks:
        if b.name.lower().startswith(("*model_space", "*paper_space")):
            continue
        for e in b:
            block_layer_counts[e.dxf.layer] += 1

    layers = []
    for lay in sorted(doc.layers, key=lambda l: l.dxf.name.lower()):
        name = lay.dxf.name
        layers.append({
            "name": name,
            "entities_in_modelspace": layer_counts.get(name, 0),
            "entities_in_blocks": block_layer_counts.get(name, 0),
            "color": abs(int(lay.color)),
            "linetype": lay.dxf.linetype,
            "on": not lay.is_off(),
            "frozen": lay.is_frozen(),
            "locked": lay.is_locked(),
        })

    insert_counts: Counter = Counter()
    for _e, name, cnt in _insert_instances(doc):
        insert_counts[name] += cnt
    blocks = []
    for b in doc.blocks:
        if b.name.startswith("*"):
            continue
        attdefs = [a.dxf.tag for a in b if a.dxftype() == "ATTDEF"]
        blocks.append({
            "name": b.name,
            "entities": len(b),
            "insert_count": insert_counts.get(b.name, 0),
            "attdefs": attdefs,
            "is_xref": bool(b.block.dxf.flags & 4) if b.block is not None else False,
        })

    try:
        ext = ezbbox.extents(msp, fast=False)
        extents = {"min": _pt(ext.extmin), "max": _pt(ext.extmax),
                   "size": [_r(ext.extmax.x - ext.extmin.x), _r(ext.extmax.y - ext.extmin.y), _r(ext.extmax.z - ext.extmin.z)]} if ext.has_data else None
    except Exception:
        extents = None

    texts = list(msp.query("TEXT MTEXT"))
    dims = list(msp.query("DIMENSION"))
    text_samples = []
    for t in texts[:20]:
        try:
            s = t.plain_text() if t.dxftype() == "MTEXT" else t.dxf.text
        except Exception:
            s = ""
        text_samples.append({"type": t.dxftype(), "layer": t.dxf.layer, "text": s[:120]})
    dim_summary = []
    for d in dims[:50]:
        try:
            m = d.get_measurement()
            m = _r(m) if isinstance(m, (int, float)) else None
        except Exception:
            m = None
        dim_summary.append({
            "handle": d.dxf.handle, "layer": d.dxf.layer, "dimtype": int(d.dxf.dimtype) & 7,
            "dimtype_name": {0: "linear_rotated", 1: "aligned", 2: "angular", 3: "diameter", 4: "radius", 5: "angular_3point", 6: "ordinate", 8: "arc_length"}.get(int(d.dxf.dimtype) & 15, "unknown"),
            "measurement": m, "text_override": d.dxf.get("text", ""),
        })

    layouts = [l.name for l in doc.layouts]
    return {
        "ok": True,
        "file": path.name,
        "dxf_version": doc.dxfversion,
        "acad_release": doc.acad_release,
        "units": {"insunits": code, "name": unit_name, "measurement": int(doc.header.get("$MEASUREMENT", 1) or 0)},
        "extents": extents,
        "modelspace_entity_count": sum(type_counts.values()),
        "entity_types": dict(sorted(type_counts.items())),
        "layers": layers,
        "blocks": blocks,
        "block_inserts_total": sum(insert_counts.values()),
        "text": {"count": len(texts), "samples": text_samples, "truncated": len(texts) > len(text_samples)},
        "dimensions": {"count": len(dims), "items": dim_summary, "truncated": len(dims) > len(dim_summary)},
        "layouts": layouts,
        "total_objects_in_database": len(doc.entitydb),
    }


# ---------------------------------------------------------------------------
# cad_extract_bom
# ---------------------------------------------------------------------------

_LENGTH_TYPES = {"LINE", "ARC", "CIRCLE", "LWPOLYLINE", "POLYLINE", "SPLINE", "ELLIPSE", "HELIX"}


def _fmt_num(x: float) -> str:
    return f"{x:.4f}".rstrip("0").rstrip(".") if x else "0"


def extract_bom(
    file_path: str,
    group_by: str = "layer",
    unit: str = "auto",
    include_blocks: bool = True,
    include_text_labels: bool = False,
    output_format: str = "json",
    assume_source_unit: str | None = None,
) -> dict[str, Any]:
    try:
        path, doc = load_dxf(file_path)
        if group_by not in ("layer", "block", "type"):
            raise CadAuditError("INVALID_ARGUMENT", "group_by must be one of: layer, block, type")
        if output_format not in ("json", "csv", "markdown"):
            raise CadAuditError("INVALID_ARGUMENT", "output_format must be one of: json, csv, markdown")
        u = _resolve_units(doc, unit, assume_source_unit)
    except (SecurityError, CadAuditError) as exc:
        return _err(exc)

    lf, af = u["length_factor"], u["area_factor"]
    groups: dict[str, dict[str, Any]] = {}

    def g(key: str) -> dict[str, Any]:
        if key not in groups:
            groups[key] = {"group": key, "entity_count": 0, "length": 0.0, "area": 0.0,
                           "length_by_type": defaultdict(float), "area_by_type": defaultdict(float),
                           "count_by_type": Counter()}
        return groups[key]

    block_inserts: dict[str, dict[str, Any]] = {}
    totals = {"length": 0.0, "area": 0.0, "entities": 0}
    skipped_inserts = 0

    try:
        for e, top, depth in iter_modelspace(doc, expand_blocks=include_blocks):
            t = e.dxftype()
            if t == "INSERT":
                if depth == 0:
                    name = e.dxf.name
                    try:
                        cnt = max(int(e.mcount), 1)
                    except Exception:
                        cnt = 1
                    bi = block_inserts.setdefault(name, {"block": name, "count": 0, "layers": Counter(), "attributes": defaultdict(Counter)})
                    bi["count"] += cnt
                    bi["layers"][e.dxf.layer] += cnt
                    for a in getattr(e, "attribs", []) or []:
                        bi["attributes"][a.dxf.tag][a.dxf.text] += 1
                if not include_blocks:
                    skipped_inserts += 1
                continue
            m = entity_measure(e)
            if group_by == "layer":
                key = e.dxf.layer
            elif group_by == "type":
                key = t
            else:
                key = top.dxf.name if top is not None else "(modelspace)"
            gg = g(key)
            gg["entity_count"] += 1
            gg["count_by_type"][t] += 1
            gg["length"] += m["length"]
            gg["area"] += m["area"]
            if m["length"]:
                gg["length_by_type"][t] += m["length"]
            if m["area"]:
                gg["area_by_type"][t] += m["area"]
            totals["length"] += m["length"]
            totals["area"] += m["area"]
            totals["entities"] += 1

    except SecurityError as exc:
        return _err(exc)
    expansion_warnings = list(dict.fromkeys(EXPANSION_WARNINGS))

    out_groups = []
    for key in sorted(groups):
        gg = groups[key]
        out_groups.append({
            "group": key,
            "entity_count": gg["entity_count"],
            "length": _r(gg["length"] * lf),
            "area": _r(gg["area"] * af),
            "count_by_type": dict(sorted(gg["count_by_type"].items())),
            "length_by_type": {k: _r(v * lf) for k, v in sorted(gg["length_by_type"].items())},
            "area_by_type": {k: _r(v * af) for k, v in sorted(gg["area_by_type"].items())},
        })

    blocks_out = []
    nested_total: Counter = Counter()
    for _e, name, cnt in _insert_instances(doc):
        _nested_counts(doc, name, cnt, 0, frozenset({name}), nested_total)
    for name in sorted(block_inserts):
        bi = block_inserts[name]
        blocks_out.append({
            "block": name,
            "count": bi["count"],
            "nested_total_count": bi["count"] + nested_total.get(name, 0),
            "by_layer": dict(sorted(bi["layers"].items())),
            "attributes": {tag: dict(vals.most_common()) for tag, vals in sorted(bi["attributes"].items())},
        })
    for name in sorted(set(nested_total) - set(block_inserts)):
        if not name.startswith("*"):
            blocks_out.append({"block": name, "count": 0, "nested_total_count": nested_total[name], "by_layer": {}, "attributes": {}})

    labels = None
    if include_text_labels:
        labels = defaultdict(list)
        for t in doc.modelspace().query("TEXT MTEXT"):
            try:
                s = t.plain_text() if t.dxftype() == "MTEXT" else t.dxf.text
            except Exception:
                continue
            if s.strip():
                labels[t.dxf.layer].append(s.strip()[:200])
        labels = dict(labels)

    out_unit = u["output_unit"]
    result: dict[str, Any] = {
        "ok": True,
        "file": path.name,
        "group_by": group_by,
        "units": {k: u[k] for k in ("source_insunits", "source_unit", "output_unit")},
        "conversion_applied": abs(lf - 1.0) > 1e-15 and not (u["source_unit"] == "unitless" and not assume_source_unit),
        "length_unit": out_unit,
        "area_unit": f"{out_unit}^2",
        "unit_warnings": u["unit_warnings"],
        "include_blocks": include_blocks,
        "groups": out_groups,
        "blocks": blocks_out,
        "totals": {
            "entities": totals["entities"],
            "length": _r(totals["length"] * lf),
            "area": _r(totals["area"] * af),
            "block_inserts": sum(b["count"] for b in blocks_out),
        },
        "notes": [
            "Lengths: LINE, ARC, CIRCLE circumference, polylines (exact bulge arcs), SPLINE/ELLIPSE (flattened approximation).",
            "Areas: closed polylines (shoelace + exact bulge segments), CIRCLE, full ELLIPSE, HATCH (outer minus holes), SOLID.",
            "Overlapping closed polylines and hatches are summed separately; inspect area_by_type / length_by_type before reporting net floor areas or linear runs.",
            "totals.entities counts primitives after block expansion when include_blocks=true (can exceed cad_inspect modelspace_entity_count).",
            "Block geometry is expanded with INSERT scale/rotation; layer-0 entities inside blocks inherit the INSERT layer.",
        ],
    }
    if labels is not None:
        result["text_labels"] = labels
    if expansion_warnings:
        result["expansion_warnings"] = expansion_warnings[:50]
    if output_format != "json":
        result["formatted"] = _format_bom(result, output_format)
    return result


def _format_bom(res: dict[str, Any], fmt: str) -> str:
    lu, au = res["length_unit"], res["area_unit"]
    header = ["group", "entity_count", f"length ({lu})", f"area ({au})"]
    rows = [[x["group"], str(x["entity_count"]), _fmt_num(x["length"]), _fmt_num(x["area"])] for x in res["groups"]]
    rows.append(["TOTAL", str(res["totals"]["entities"]), _fmt_num(res["totals"]["length"]), _fmt_num(res["totals"]["area"])])
    brows = [[b["block"], str(b["count"]), str(b["nested_total_count"])] for b in res["blocks"]]
    if fmt == "csv":
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(header)
        w.writerows(rows)
        if brows:
            w.writerow([])
            w.writerow(["block", "count", "nested_total_count"])
            w.writerows(brows)
        return buf.getvalue()
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(r) + " |" for r in rows]
    if brows:
        lines += ["", "| block | count | nested_total_count |", "|---|---|---|"]
        lines += ["| " + " | ".join(r) + " |" for r in brows]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Rendering & vision tokens
# ---------------------------------------------------------------------------

def _render_png(doc, target: Path, *, dpi: int = 150, layers: list[str] | None = None,
                window: tuple[float, float, float, float] | None = None,
                max_px: int = 2400, highlight: list[tuple[float, float]] | None = None,
                fmt: str = "png") -> dict[str, Any]:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from ezdxf.addons.drawing import Frontend, RenderContext
    from ezdxf.addons.drawing.matplotlib import MatplotlibBackend
    from ezdxf.addons.drawing.config import Configuration, BackgroundPolicy

    msp = doc.modelspace()
    fig = plt.figure(dpi=dpi)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_axis_off()
    ctx = RenderContext(doc)
    cfg = Configuration(background_policy=BackgroundPolicy.WHITE)
    backend = MatplotlibBackend(ax)
    layer_set = {l.lower() for l in layers} if layers else None

    def flt(e) -> bool:
        if layer_set is None:
            return True
        return e.dxf.layer.lower() in layer_set

    Frontend(ctx, backend, config=cfg).draw_layout(msp, finalize=True, filter_func=flt)
    ax.set_aspect("equal", adjustable="box")
    if window is not None:
        x0, y0, x1, y1 = window
        ax.set_xlim(x0, x1)
        ax.set_ylim(y0, y1)
    if highlight:
        xs = [p[0] for p in highlight]
        ys = [p[1] for p in highlight]
        ax.scatter(xs, ys, s=220, facecolors="none", edgecolors="red", linewidths=2.0, zorder=10)
    # size figure to data aspect
    xmin, xmax = ax.get_xlim()
    ymin, ymax = ax.get_ylim()
    w = max(abs(xmax - xmin), 1e-9)
    h = max(abs(ymax - ymin), 1e-9)
    base = 10.0
    if w >= h:
        fw, fh = base, max(base * h / w, 0.5)
    else:
        fw, fh = max(base * w / h, 0.5), base
    scale = min(1.0, max_px / (max(fw, fh) * dpi))
    fig.set_size_inches(fw * scale, fh * scale)
    buf = io.BytesIO()
    fig.savefig(buf, format=fmt, dpi=dpi, facecolor="white")
    plt.close(fig)
    data = buf.getvalue()
    atomic_write_bytes(target, data)
    from PIL import Image
    if fmt == "png":
        with Image.open(io.BytesIO(data)) as im:
            width, height = im.size
    else:
        width = height = 0
    return {"path": str(target), "width": width, "height": height, "bytes": len(data)}


def vision_tokens_anthropic(w: int, h: int) -> int:
    if w <= 0 or h <= 0:
        return 0
    scale = min(1.0, 1568.0 / max(w, h), math.sqrt(1_150_000.0 / (w * h)))
    return math.ceil(math.ceil(w * scale) * math.ceil(h * scale) / 750.0)


def vision_tokens_openai(w: int, h: int) -> int:
    if w <= 0 or h <= 0:
        return 0
    s = min(1.0, 2048.0 / max(w, h))
    w, h = w * s, h * s
    short = min(w, h)
    if short > 768:
        s2 = 768.0 / short
        w, h = w * s2, h * s2
    tiles = math.ceil(w / 512.0) * math.ceil(h / 512.0)
    return 85 + 170 * tiles


def vision_tokens_gemini(w: int, h: int) -> int:
    if w <= 0 or h <= 0:
        return 0
    if w <= 384 and h <= 384:
        return 258
    return 258 * math.ceil(w / 768.0) * math.ceil(h / 768.0)


def _vision(w: int, h: int) -> dict[str, int]:
    return {"anthropic": int(vision_tokens_anthropic(w, h)), "openai_high": vision_tokens_openai(w, h),
            "gemini": vision_tokens_gemini(w, h)}


def render_preview(file_path: str, output_path: str, layers: list[str] | None = None, dpi: int = 150,
                   bbox: list[float] | None = None) -> dict[str, Any]:
    try:
        path, doc = load_dxf(file_path)
        fmt = Path(str(output_path)).suffix.lower().lstrip(".")
        if fmt not in ("png", "pdf"):
            raise CadAuditError("INVALID_EXTENSION", "output_path must end with .png or .pdf")
        out = validate_path(output_path, must_exist=False, allowed_extensions=frozenset({".png", ".pdf"}))
        dpi = int(dpi)
        if not 30 <= dpi <= 600:
            raise CadAuditError("INVALID_ARGUMENT", "dpi must be between 30 and 600")
        window = None
        if bbox is not None:
            if len(bbox) != 4:
                raise CadAuditError("INVALID_ARGUMENT", "bbox must be [xmin, ymin, xmax, ymax]")
            x0, y0, x1, y1 = (float(v) for v in bbox)
            if x1 <= x0 or y1 <= y0:
                raise CadAuditError("INVALID_ARGUMENT", "bbox must satisfy xmax > xmin and ymax > ymin")
            window = (x0, y0, x1, y1)
    except (SecurityError, CadAuditError, ValueError, TypeError) as exc:
        return _err(exc)
    try:
        info = _render_png(doc, out, dpi=dpi, layers=layers, window=window, fmt=fmt)
    except Exception as exc:
        return {"ok": False, "error": {"code": "RENDER_FAILED", "message": f"{type(exc).__name__}: {exc}"}}
    info.update(ok=True, file=path.name, format=fmt, layers=layers, bbox=bbox, dpi=dpi)
    if fmt == "png":
        info["vision_tokens"] = _vision(info["width"], info["height"])
    return info


# ---------------------------------------------------------------------------
# Audit rules
# ---------------------------------------------------------------------------

MAX_ISSUES = 1000

ALL_RULES = [
    "zero_length_entity", "duplicate_entity", "unclosed_polyline", "entities_on_layer_0",
    "empty_layers", "non_zero_z", "dim_text_override",
]
_SEVERITY = {
    "zero_length_entity": "error",
    "duplicate_entity": "warning",
    "unclosed_polyline": "warning",
    "entities_on_layer_0": "warning",
    "empty_layers": "info",
    "non_zero_z": "warning",
    "dim_text_override": "error",
}
_FIX = {
    "zero_length_entity": "Delete the zero-length/zero-radius entity (e.g. AutoCAD OVERKILL or ERASE); it breaks offsets, hatching and CAM toolpaths.",
    "duplicate_entity": "Run OVERKILL to merge overlapping duplicate geometry; duplicates double-count lengths/areas in quantity takeoff.",
    "unclosed_polyline": "Close the polyline (PEDIT > Close or set the closed flag / snap the end vertex to the start) so area and hatch boundaries are computed correctly.",
    "entities_on_layer_0": "Move modelspace entities from layer '0' to the proper discipline layer (layer 0 is reserved for geometry inside block definitions).",
    "empty_layers": "Purge unused layers (PURGE) to keep the layer table clean.",
    "non_zero_z": "Flatten the entity to Z=0 (FLATTEN or set elevation/Z to 0); stray Z values cause snapping and measurement errors in 2D workflows.",
    "dim_text_override": "Restore the associative dimension text (set text override to '<>') or correct the geometry; the displayed value differs from the measured value.",
}
_OPEN_LAYER_RE = re.compile(r"CENTER|CENTRE|\bCL\b|^CL|AXIS|GRID|CONTOUR|TOPO|ROAD|PIPE|WIRE|LEADER|^DIM|ANNO|TEXT", re.I)


def _wcs_points_z(e) -> list[float]:
    t = e.dxftype()
    zs: list[float] = []
    try:
        if t == "LINE":
            zs = [e.dxf.start.z, e.dxf.end.z]
        elif t in ("CIRCLE", "ARC", "ELLIPSE"):
            c = e.dxf.center
            ext = Vec3(e.dxf.get("extrusion", (0, 0, 1)))
            if abs(ext.z) > 0.999999 and abs(ext.x) < 1e-9 and abs(ext.y) < 1e-9 and ext.z > 0:
                zs = [c.z]
            else:
                zs = [e.ocs().to_wcs(c).z]
        elif t == "LWPOLYLINE":
            ext = Vec3(e.dxf.get("extrusion", (0, 0, 1)))
            elev = float(e.dxf.get("elevation", 0.0) or 0.0)
            if abs(ext.x) < 1e-9 and abs(ext.y) < 1e-9 and ext.z > 0:
                zs = [elev]
            else:
                zs = [e.ocs().to_wcs((float(x), float(y), elev)).z for x, y, *_ in e.get_points("xy")] or [elev]
        elif t == "POLYLINE":
            zs = [v.dxf.location.z for v in e.vertices] if e.is_3d_polyline else [float(e.dxf.elevation.z)]
        elif t in ("TEXT", "MTEXT", "INSERT", "ATTRIB", "ATTDEF"):
            zs = [e.dxf.insert.z]
        elif t == "POINT":
            zs = [e.dxf.location.z]
        elif t in ("SOLID", "TRACE", "3DFACE"):
            zs = [e.dxf.get(k).z for k in ("vtx0", "vtx1", "vtx2", "vtx3") if e.dxf.hasattr(k)]
        elif t == "SPLINE":
            zs = [p.z for p in e.control_points] + [p.z for p in e.fit_points]
        elif t == "DIMENSION":
            zs = [e.dxf.defpoint.z]
    except Exception:
        zs = []
    return [float(z) for z in zs]


def _entity_anchor(e) -> tuple[float, float] | None:
    """Representative WCS XY point of an entity (for defect coordinates)."""
    t = e.dxftype()
    try:
        if t == "LINE":
            a, b = Vec3(e.dxf.start), Vec3(e.dxf.end)
            return ((a.x + b.x) / 2, (a.y + b.y) / 2)
        if t in ("CIRCLE", "ARC"):
            c = e.ocs().to_wcs(e.dxf.center) if e.dxf.hasattr("extrusion") else Vec3(e.dxf.center)
            return (c.x, c.y)
        if t == "LWPOLYLINE":
            pts = _poly_wcs_points(e)[0]
            return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)) if pts else None
        if t == "POLYLINE":
            vs = [v.dxf.location for v in e.vertices]
            return (sum(p.x for p in vs) / len(vs), sum(p.y for p in vs) / len(vs)) if vs else None
        if t in ("TEXT", "MTEXT", "INSERT"):
            return (e.dxf.insert.x, e.dxf.insert.y)
        if t == "POINT":
            return (e.dxf.location.x, e.dxf.location.y)
        if t == "ELLIPSE":
            return (e.dxf.center.x, e.dxf.center.y)
        if t == "DIMENSION":
            p = e.dxf.get("text_midpoint", e.dxf.defpoint)
            return (p.x, p.y)
        ext = ezbbox.extents([e], fast=True)
        if ext.has_data:
            return ((ext.extmin.x + ext.extmax.x) / 2, (ext.extmin.y + ext.extmax.y) / 2)
    except Exception:
        return None
    return None


def _entity_bbox(e) -> tuple[float, float, float, float] | None:
    try:
        ext = ezbbox.extents([e], fast=False)
        if ext.has_data:
            return (ext.extmin.x, ext.extmin.y, ext.extmax.x, ext.extmax.y)
    except Exception:
        pass
    a = _entity_anchor(e)
    return (a[0], a[1], a[0], a[1]) if a else None


def _close(a: Iterable[float], b: Iterable[float], tol: float) -> bool:
    return all(abs(x - y) <= tol for x, y in zip(a, b))


def _arc_mid_wcs(arc) -> Vec3:
    sw = _arc_sweep(arc)
    mid = math.radians(float(arc.dxf.start_angle)) + sw * 0.5
    c = Vec3(arc.dxf.center)
    r = float(arc.dxf.radius)
    return arc.ocs().to_wcs(Vec3(c.x + r * math.cos(mid), c.y + r * math.sin(mid), c.z))


def _poly_wcs_points(e) -> tuple[list[tuple[float, float, float]], float]:
    """Polyline vertices in WCS XY (bulge sign flipped when OCS is mirrored), plus a Z reference."""
    if e.dxftype() == "LWPOLYLINE":
        raw = _lwpoly_points(e)
        elev = float(e.dxf.get("elevation", 0.0) or 0.0)
    else:
        raw = _poly2d_points(e)
        elev = float(e.dxf.elevation.z)
    ext = Vec3(e.dxf.get("extrusion", (0, 0, 1)))
    if abs(ext.x) < 1e-12 and abs(ext.y) < 1e-12 and ext.z > 0:
        return raw, elev
    ocs = e.ocs()
    flip = -1.0 if ext.dot(Vec3(0, 0, 1)) < 0 else 1.0
    out = []
    zs = []
    for x, y, b in raw:
        w = ocs.to_wcs((x, y, elev))
        out.append((w.x, w.y, b * flip))
        zs.append(w.z)
    return out, (sum(zs) / len(zs) if zs else 0.0)


def _dup_signature_anchor(e):
    """Return (anchor_xy, kind) for duplicate detection candidates."""
    t = e.dxftype()
    if t == "LINE":
        a, b = Vec3(e.dxf.start), Vec3(e.dxf.end)
        return ((a.x + b.x) / 2, (a.y + b.y) / 2, (a.z + b.z) / 2)
    if t in ("CIRCLE", "ARC"):
        c = e.ocs().to_wcs(e.dxf.center)
        return (c.x, c.y, c.z)
    if t in ("LWPOLYLINE", "POLYLINE"):
        return _entity_anchor(e) and (*_entity_anchor(e), 0.0)
    if t == "INSERT":
        p = e.dxf.insert
        return (p.x, p.y, p.z)
    if t in ("TEXT",):
        p = e.dxf.insert
        return (p.x, p.y, p.z)
    return None


def _same_geometry(a, b, tol: float) -> bool:
    ta, tb = a.dxftype(), b.dxftype()
    if ta != tb:
        return False
    try:
        if ta == "LINE":
            a0, a1, b0, b1 = Vec3(a.dxf.start), Vec3(a.dxf.end), Vec3(b.dxf.start), Vec3(b.dxf.end)
            return (_close(a0, b0, tol) and _close(a1, b1, tol)) or (_close(a0, b1, tol) and _close(a1, b0, tol))
        if ta == "CIRCLE":
            na, nb = Vec3(a.dxf.get("extrusion", (0, 0, 1))).normalize(), Vec3(b.dxf.get("extrusion", (0, 0, 1))).normalize()
            if abs(na.dot(nb)) < 1 - 1e-6:
                return False
            return _close(a.ocs().to_wcs(a.dxf.center), b.ocs().to_wcs(b.dxf.center), tol) and abs(a.dxf.radius - b.dxf.radius) <= tol
        if ta == "ARC":
            if abs(a.dxf.radius - b.dxf.radius) > tol:
                return False
            if not _close(a.ocs().to_wcs(a.dxf.center), b.ocs().to_wcs(b.dxf.center), tol):
                return False
            if not _close(_arc_mid_wcs(a), _arc_mid_wcs(b), tol):
                return False
            a0, a1, b0, b1 = Vec3(a.start_point), Vec3(a.end_point), Vec3(b.start_point), Vec3(b.end_point)
            return (_close(a0, b0, tol) and _close(a1, b1, tol)) or (_close(a0, b1, tol) and _close(a1, b0, tol))
        if ta in ("LWPOLYLINE", "POLYLINE"):
            if ta == "LWPOLYLINE":
                pa, za = _poly_wcs_points(a)
                pb, zb = _poly_wcs_points(b)
                ca, cb = bool(a.closed), bool(b.closed)
                if abs(za - zb) > tol:
                    return False
            else:
                if a.get_mode() != b.get_mode() or a.get_mode() != "AcDb2dPolyline":
                    return False
                pa, za = _poly_wcs_points(a)
                pb, zb = _poly_wcs_points(b)
                ca, cb = bool(a.is_closed), bool(b.is_closed)
                if abs(za - zb) > tol:
                    return False
            if len(pa) != len(pb) or ca != cb or len(pa) < 2:
                return False
            n = len(pa)

            def match(seq_a, seq_b, shift_ok):
                shifts = range(n) if shift_ok else range(1)
                for s in shifts:
                    if all(abs(seq_a[i][0] - seq_b[(i + s) % n][0]) <= tol and abs(seq_a[i][1] - seq_b[(i + s) % n][1]) <= tol
                           and abs(seq_a[i][2] - seq_b[(i + s) % n][2]) <= tol * 10 + 1e-9 for i in range(n)):
                        return True
                return False

            rev_b = [(x, y, -pb[(n - 2 - i) % n][2]) for i, (x, y, _b) in enumerate(reversed(pb))] if ca else \
                    [(x, y, -(pb[len(pb) - 2 - i][2] if i < len(pb) - 1 else 0.0)) for i, (x, y, _b) in enumerate(reversed(pb))]
            return match(pa, pb, ca) or match(pa, rev_b, ca)
        if ta == "INSERT":
            if a.dxf.name != b.dxf.name:
                return False
            if not _close(a.dxf.insert, b.dxf.insert, tol):
                return False
            rot = abs((float(a.dxf.rotation) - float(b.dxf.rotation)) % 360.0)
            if min(rot, 360.0 - rot) > 1e-6:
                return False
            if not all(abs(float(a.dxf.get(k, 1.0)) - float(b.dxf.get(k, 1.0))) <= 1e-9 for k in ("xscale", "yscale", "zscale")):
                return False
            if any(int(a.dxf.get(k, 1)) != int(b.dxf.get(k, 1)) for k in ("row_count", "column_count")):
                return False
            return all(abs(float(a.dxf.get(k, 0.0)) - float(b.dxf.get(k, 0.0))) <= tol for k in ("row_spacing", "column_spacing"))
        if ta == "TEXT":
            return a.dxf.text == b.dxf.text and _close(a.dxf.insert, b.dxf.insert, tol)
    except Exception:
        return False
    return False


def _find_duplicates(entities: list, tol: float) -> list[list]:
    cell = max(tol * 2.0, 1e-9)
    buckets: dict[tuple, list[int]] = defaultdict(list)
    anchors: list[tuple | None] = []
    parent = list(range(len(entities)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for idx, e in enumerate(entities):
        anc = _dup_signature_anchor(e)
        anchors.append(anc)
        if anc is None:
            continue
        key = tuple(math.floor(c / cell) for c in anc)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for dz in (-1, 0, 1):
                    for j in buckets.get((key[0] + dx, key[1] + dy, key[2] + dz), ()):
                        if find(j) == find(idx):
                            continue
                        if _same_geometry(entities[j], e, tol):
                            ri, rj = find(idx), find(j)
                            if ri != rj:
                                parent[ri] = rj
        buckets[key].append(idx)
    clusters: dict[int, list] = defaultdict(list)
    for i, e in enumerate(entities):
        if anchors[i] is not None:
            clusters[find(i)].append(e)
    return [c for c in clusters.values() if len(c) >= 2]


def _sample_polyline_xy(pts3: list[tuple[float, float, float]], per_arc: int = 8) -> list[tuple[float, float]]:
    """Vertices plus intermediate samples along bulge arcs (for turning-angle estimation)."""
    out: list[tuple[float, float]] = []
    n = len(pts3)
    for i in range(n - 1):
        x0, y0, b = pts3[i]
        x1, y1, _ = pts3[i + 1]
        out.append((x0, y0))
        if abs(b) > 1e-12:
            theta = 4.0 * math.atan(b)
            cx, cy, r = _bulge_center((x0, y0), (x1, y1), b)
            a0 = math.atan2(y0 - cy, x0 - cx)
            for k in range(1, per_arc):
                a = a0 + theta * k / per_arc
                out.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    out.append((pts3[-1][0], pts3[-1][1]))
    return out


def _bulge_center(p0, p1, b) -> tuple[float, float, float]:
    # center = midpoint + perpendicular offset; bulge>0 => arc CCW, center left of chord
    mx, my = (p0[0] + p1[0]) / 2, (p0[1] + p1[1]) / 2
    dx, dy = p1[0] - p0[0], p1[1] - p0[1]
    c = math.hypot(dx, dy)
    # signed distance from chord midpoint to center: (c/2) * (1/b - b) / 2 ... derived: d = c*(1-b^2)/(4b)
    d = c * (1 - b * b) / (4 * b)
    nx, ny = -dy / c, dx / c
    r = c * (1 + b * b) / (4 * abs(b))
    return mx + nx * d, my + ny * d, r


def _turning_angle(pts: list[tuple[float, float]]) -> float:
    total = 0.0
    dirs = []
    for a, b in zip(pts, pts[1:]):
        if math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-12:
            dirs.append(math.atan2(b[1] - a[1], b[0] - a[0]))
    for d0, d1 in zip(dirs, dirs[1:]):
        d = (d1 - d0 + math.pi) % math.tau - math.pi
        total += d
    return abs(math.degrees(total))


_NUM_RE = re.compile(r"[-+]?\d+(?:[ ,]\d{3})*(?:\.\d+)?|[-+]?\.\d+")


def doc_dimlfac(d) -> float:
    try:
        return float(d.override().get("dimlfac", 1.0))
    except Exception:
        return 1.0


def dimtype_of(d) -> int:
    try:
        return int(d.dxf.dimtype) & 15
    except Exception:
        return 0


def _dim_override_issue(d, tol: float) -> dict[str, Any] | None:
    raw = d.dxf.get("text", "") or ""
    if raw == "" or raw == "<>":
        return None
    if "<>" in raw:
        return None  # placeholder keeps the measured value
    if dimtype_of(d) in (2, 5, 8):
        return None  # angular / arc-length dims: displayed unit formatting differs; skip in v0.1
    if raw.strip() == "":
        return {"kind": "suppressed_dim_text", "severity": "info", "shown": raw}
    try:
        from ezdxf.tools.text import plain_mtext
        cleaned = plain_mtext(raw) if "\\" in raw or "{" in raw else raw
    except Exception:
        cleaned = raw
    cleaned = cleaned.replace("%%d", "").replace("%%D", "")
    try:
        meas = d.get_measurement()
    except Exception:
        meas = None
    if not isinstance(meas, (int, float)):
        return None
    expected = float(meas)
    nums = _NUM_RE.findall(cleaned.replace("\\S", " "))
    if not nums:
        return {"kind": "non_numeric_override", "severity": "info", "shown": cleaned, "measured": expected}
    lfac = abs(doc_dimlfac(d)) or 1.0
    targets = [expected] if abs(lfac - 1.0) < 1e-12 else [expected * lfac, expected]
    best = None
    for nm in nums:
        txt = nm.replace(" ", "").replace(",", "")
        try:
            shown = float(txt)
        except ValueError:
            continue
        decimals = len(txt.split(".")[1]) if "." in txt else 0
        rounding = 0.5 * 10 ** (-decimals) + 1e-9
        ok = any(abs(shown - t_) <= max(rounding, tol) for t_ in targets)
        if best is None or ok:
            best = (shown, txt, ok)
        if ok:
            break
    shown, txt, ok = best
    if not ok:
        return {"kind": "value_mismatch", "severity": "error", "shown": cleaned, "shown_value": shown, "measured": targets[0]}
    return {"kind": "hardcoded_same_value", "severity": "info", "shown": cleaned, "shown_value": shown, "measured": expected}


def audit(file_path: str, output_dir: str | None = None, rules: list[str] | None = None, tolerance: float = 1e-3,
          max_crops: int = 6, crop_size_px: int = 256) -> dict[str, Any]:
    try:
        path, doc = load_dxf(file_path)
        tol = float(tolerance)
        if not (0 < tol < 1e6):
            raise CadAuditError("INVALID_ARGUMENT", "tolerance must be a positive number")
        active = list(ALL_RULES) if not rules else list(rules)
        unknown = [r for r in active if r not in ALL_RULES]
        if unknown:
            raise CadAuditError("INVALID_ARGUMENT", f"Unknown rules: {unknown}. Valid: {ALL_RULES}")
        max_crops = max(0, min(int(max_crops), 24))
    except (SecurityError, CadAuditError, ValueError, TypeError) as exc:
        return _err(exc)

    msp = doc.modelspace()
    ents = list(msp)
    issues: list[dict[str, Any]] = []
    code, unit_name, _ = _insunits(doc)

    def add(rule: str, e, location, message: str, severity: str | None = None, **extra):
        item = {
            "rule": rule,
            "severity": severity or _SEVERITY[rule],
            "handle": getattr(e.dxf, "handle", None) if e is not None else None,
            "type": e.dxftype() if e is not None else None,
            "layer": e.dxf.layer if e is not None and e.dxf.hasattr("layer") else None,
            "location": [_r(location[0]), _r(location[1])] if location else None,
            "message": message,
            "fix_hint": _FIX[rule],
        }
        item.update(extra)
        issues.append(item)

    # zero length
    if "zero_length_entity" in active:
        for e in ents:
            t = e.dxftype()
            try:
                if t == "LINE":
                    ln = (Vec3(e.dxf.end) - Vec3(e.dxf.start)).magnitude
                    if ln <= tol:
                        add("zero_length_entity", e, _entity_anchor(e), f"LINE has zero length ({ln:.3g}).", length=_r(ln, 9))
                elif t in ("CIRCLE", "ARC"):
                    r = float(e.dxf.radius)
                    if r <= tol:
                        add("zero_length_entity", e, _entity_anchor(e), f"{t} has zero radius ({r:.3g}).", radius=_r(r, 9))
                    elif t == "ARC" and r * _arc_sweep(e) <= tol:
                        add("zero_length_entity", e, _entity_anchor(e), "ARC has zero sweep length.")
                elif t in ("LWPOLYLINE", "POLYLINE"):
                    m = entity_measure(e)
                    npts = len(list(e.vertices)) if t == "POLYLINE" else len(e)
                    if npts >= 2 and m["length"] <= tol:
                        add("zero_length_entity", e, _entity_anchor(e), f"{t} has zero total length.")
            except Exception:
                continue

    # duplicates (skip zero-length entities to avoid double reporting)
    if "duplicate_entity" in active:
        cands = []
        for e in ents:
            if e.dxftype() == "LINE" and (Vec3(e.dxf.end) - Vec3(e.dxf.start)).magnitude <= tol:
                continue
            cands.append(e)
        for cluster in _find_duplicates(cands, tol):
            cluster.sort(key=lambda x: x.dxf.handle or "")
            keep = cluster[0]
            layers = sorted({c.dxf.layer for c in cluster})
            loc = _entity_anchor(keep)
            add("duplicate_entity", keep, loc,
                f"{len(cluster)} overlapping {keep.dxftype()} entities at the same location.",
                duplicates=len(cluster) - 1, handles=[c.dxf.handle for c in cluster],
                cross_layer=len(layers) > 1, layers=layers,
                bbox=list(_entity_bbox(keep) or ()))

    # unclosed / nearly closed polylines
    if "unclosed_polyline" in active:
        for e in ents:
            t = e.dxftype()
            if t == "LWPOLYLINE":
                pts3, closed = _poly_wcs_points(e)[0], bool(e.closed)
            elif t == "POLYLINE" and e.get_mode() == "AcDb2dPolyline":
                pts3, closed = _poly_wcs_points(e)[0], bool(e.is_closed)
            else:
                continue
            if closed or len(pts3) < 3:
                continue
            if _OPEN_LAYER_RE.search(e.dxf.layer or ""):
                continue
            xy = [(p[0], p[1]) for p in pts3]
            gap = math.hypot(xy[0][0] - xy[-1][0], xy[0][1] - xy[-1][1])
            m = polyline_metrics(pts3, False)
            per = m["length"]
            if gap <= tol:
                add("unclosed_polyline", e, xy[-1],
                    "Polyline endpoints coincide but the closed flag is not set.",
                    severity="info", subtype="missing_closed_flag", gap=_r(gap, 9))
                continue
            # unit-aware absolute cap: 50 mm
            unit_to_mm = {"mm": 1.0, "cm": 10.0, "m": 1000.0, "km": 1e6, "in": 25.4, "ft": 304.8}.get(unit_name)
            abs_cap = 50.0 / unit_to_mm if unit_to_mm else max(tol * 10, 0.02 * per)
            max_gap = min(abs_cap, max(tol * 10, 0.02 * per))
            if gap > max_gap or per < 4.0 * gap:
                continue
            turn = _turning_angle(_sample_polyline_xy(pts3))
            closing_turn = _turning_angle(_sample_polyline_xy(pts3) + [xy[0]])
            if not (150.0 <= turn <= 480.0 or 300.0 <= closing_turn <= 420.0):
                continue
            add("unclosed_polyline", e, ((xy[0][0] + xy[-1][0]) / 2, (xy[0][1] + xy[-1][1]) / 2),
                f"Polyline is nearly closed but leaves a gap of {gap:.6g} {unit_name}.",
                subtype="nearly_closed", gap=_r(gap, 9), perimeter=_r(per))

    # layer 0
    if "entities_on_layer_0" in active:
        on0 = [e for e in ents if e.dxf.layer == "0" and e.dxftype() not in ("VIEWPORT",)]
        for e in on0:
            add("entities_on_layer_0", e, _entity_anchor(e), f"{e.dxftype()} is left on layer '0' in modelspace.")

    # empty layers
    if "empty_layers" in active:
        used: Counter = Counter()
        for e in doc.entitydb.values():
            if e.dxf.hasattr("layer") and e.dxftype() not in ("LAYER",):
                used[e.dxf.layer] += 1
        empty = [l.dxf.name for l in doc.layers
                 if l.dxf.name.lower() not in ("0", "defpoints") and used.get(l.dxf.name, 0) == 0]
        if empty:
            add("empty_layers", None, None, f"{len(empty)} unused layer(s): {', '.join(sorted(empty)[:20])}",
                layers=sorted(empty))

    # non-zero Z
    is_3d = any(e.dxftype() in ("3DFACE", "3DSOLID", "MESH", "SURFACE", "BODY", "REGION", "HELIX") for e in ents) or \
        any(e.dxftype() == "POLYLINE" and e.is_3d_polyline for e in ents)
    if "non_zero_z" in active:
        for e in ents:
            zs = _wcs_points_z(e)
            bad = [z for z in zs if abs(z) > tol]
            if bad:
                add("non_zero_z", e, _entity_anchor(e), f"{e.dxftype()} has non-zero Z ({bad[0]:.6g}).",
                    severity="info" if is_3d else None, z=_r(bad[0]))

    # dimension overrides
    if "dim_text_override" in active:
        for d in msp.query("DIMENSION"):
            r = _dim_override_issue(d, tol)
            if r:
                sev = r.pop("severity")
                kind = r.pop("kind")
                if sev == "error":
                    msg = f"Dimension text '{r.get('shown')}' differs from measured value {r.get('measured'):.6g}."
                elif kind == "hardcoded_same_value":
                    msg = f"Dimension text '{r.get('shown')}' is hard-coded (matches measurement, but not associative)."
                elif kind == "suppressed_dim_text":
                    msg = "Dimension text is suppressed (blank override)."
                else:
                    msg = f"Dimension text '{r.get('shown')}' is a non-numeric override."
                add("dim_text_override", d, _entity_anchor(d), msg, severity=sev, subtype=kind, **{
                    k: (_r(v) if isinstance(v, float) else v) for k, v in r.items()})

    issues_truncated = len(issues) > MAX_ISSUES
    all_issues_count = len(issues)
    sev_counts = Counter(i["severity"] for i in issues)
    rule_counts = Counter(i["rule"] for i in issues)
    gate_passed = sev_counts.get("error", 0) == 0 and sev_counts.get("warning", 0) == 0

    # ---- crops ----
    crops: list[dict[str, Any]] = []
    crop_errors: list[str] = []
    out_dir_str = None
    located = [i for i in issues if i["location"] and i["severity"] in ("error", "warning")]
    order = {"error": 0, "warning": 1}
    located.sort(key=lambda i: order.get(i["severity"], 2))
    try:
        ext = ezbbox.extents(msp, fast=False)
        full_bb = (ext.extmin.x, ext.extmin.y, ext.extmax.x, ext.extmax.y) if ext.has_data else (0, 0, 1, 1)
    except Exception:
        full_bb = (0, 0, 1, 1)
    diag = math.hypot(full_bb[2] - full_bb[0], full_bb[3] - full_bb[1]) or 1.0

    baseline_full = None
    aliases: list = []
    if located and max_crops > 0:
        try:
            odir = validate_output_dir(output_dir, path.parent)
            out_dir_str = str(odir)
        except (SecurityError, CadAuditError) as exc:
            return _err(exc)
        # Baseline size is derived from the drawing aspect ratio (same sizing rule as _render_png), no render needed.
        w_d = max(abs(full_bb[2] - full_bb[0]), 1e-9)
        h_d = max(abs(full_bb[3] - full_bb[1]), 1e-9)
        if w_d >= h_d:
            fw, fh = 10.0, max(10.0 * h_d / w_d, 0.5)
        else:
            fw, fh = max(10.0 * w_d / h_d, 0.5), 10.0
        sc = min(1.0, 2048 / (max(fw, fh) * 150))
        baseline_full = {"width": int(fw * sc * 150), "height": int(fh * sc * 150), "estimated": True}
        baseline_full["vision_tokens"] = _vision(baseline_full["width"], baseline_full["height"])
        chosen: list[dict[str, Any]] = []
        aliases: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for i in located:
            if len(chosen) >= max_crops:
                break
            # skip crops whose centre is very close to an existing crop
            if any(math.hypot(i["location"][0] - c["location"][0], i["location"][1] - c["location"][1]) < diag * 0.01 for c in chosen):
                aliases.append((i, next(c for c in chosen if math.hypot(i["location"][0] - c["location"][0], i["location"][1] - c["location"][1]) < diag * 0.01)))
                continue
            chosen.append(i)
        for n, i in enumerate(chosen, 1):
            e = None
            bb = i.get("bbox")
            if not bb and i.get("handle"):
                ent = doc.entitydb.get(i["handle"])
                bb = _entity_bbox(ent) if ent is not None else None
            cx, cy = i["location"]
            if bb:
                half = max(bb[2] - bb[0], bb[3] - bb[1]) * 0.75
            else:
                half = 0.0
            half = max(half, diag * 0.04)
            half = min(half, diag * 0.25)
            window = (cx - half, cy - half, cx + half, cy + half)
            target = Path(out_dir_str) / f"{path.stem}_defect_{n:02d}_{i['rule']}.png"
            try:
                dpi = 100
                cinfo = _render_png(doc, target, dpi=dpi, window=window, max_px=crop_size_px,
                                    highlight=[(cx, cy)])
                # enforce crop pixel cap
                from PIL import Image
                with Image.open(target) as im:
                    w, h = im.size
                    if max(w, h) > crop_size_px:
                        s = crop_size_px / max(w, h)
                        im = im.convert("RGB").resize((max(1, int(w * s)), max(1, int(h * s))))
                        b = io.BytesIO()
                        im.save(b, format="PNG")
                        atomic_write_bytes(target, b.getvalue())
                        w, h = im.size
                crops.append({"index": n, "rule": i["rule"], "handle": i["handle"], "path": str(target),
                              "window": [_r(v) for v in window], "width": w, "height": h,
                              "vision_tokens": _vision(w, h)})
                i["crop"] = str(target)
            except Exception as exc:
                crop_errors.append(f"crop {n} failed: {type(exc).__name__}: {exc}")

    if baseline_full is None:
        w_d = max(abs(full_bb[2] - full_bb[0]), 1e-9)
        h_d = max(abs(full_bb[3] - full_bb[1]), 1e-9)
        if w_d >= h_d:
            fw, fh = 10.0, max(10.0 * h_d / w_d, 0.5)
        else:
            fw, fh = max(10.0 * w_d / h_d, 0.5), 10.0
        sc = min(1.0, 2048 / (max(fw, fh) * 150))
        baseline_full = {"width": int(fw * sc * 150), "height": int(fh * sc * 150), "estimated": True}
        baseline_full["vision_tokens"] = _vision(baseline_full["width"], baseline_full["height"])

        for child, owner in aliases:
            if owner.get("crop"):
                child["crop"] = owner["crop"]

    contact_sheet = None
    if crops:
        try:
            from PIL import Image, ImageDraw
            ims = [Image.open(c["path"]).convert("RGB") for c in crops]
            cols = 1 if len(ims) == 1 else (2 if len(ims) <= 4 else 3)
            rows = math.ceil(len(ims) / cols)
            cw = max(im.width for im in ims)
            ch = max(im.height for im in ims)
            sheet = Image.new("RGB", (cols * cw, rows * ch), "white")
            draw = ImageDraw.Draw(sheet)
            for k, im in enumerate(ims):
                x, y = (k % cols) * cw, (k // cols) * ch
                sheet.paste(im, (x, y))
                draw.rectangle([x, y, x + cw - 1, y + ch - 1], outline=(180, 180, 180))
                draw.text((x + 4, y + 4), f"#{crops[k]['index']} {crops[k]['rule']}", fill=(200, 0, 0))
                im.close()
            sp = Path(out_dir_str) / f"{path.stem}_defects_contact_sheet.png"
            b = io.BytesIO()
            sheet.save(b, format="PNG")
            atomic_write_bytes(sp, b.getvalue())
            contact_sheet = {"path": str(sp), "width": sheet.width, "height": sheet.height,
                             "tiles": len(crops), "vision_tokens": _vision(sheet.width, sheet.height)}
        except Exception as exc:
            crop_errors.append(f"contact sheet failed: {type(exc).__name__}: {exc}")

    crop_tokens = {k: sum(c["vision_tokens"][k] for c in crops) for k in ("anthropic", "openai_high", "gemini")}
    savings = {}
    if baseline_full:
        for k, base in baseline_full["vision_tokens"].items():
            review = contact_sheet["vision_tokens"][k] if contact_sheet else crop_tokens[k]
            savings[k] = {
                "full_drawing_tokens": base,
                "review_tokens": review,
                "review_payload": "contact_sheet" if contact_sheet else "none (no defects)",
                "separate_crop_tokens_sum": crop_tokens[k],
                "saved_tokens": base - review,
                "savings_pct": _r(100.0 * (base - review) / base, 2) if base else 0.0,
            }

    result = {
        "ok": True,
        "file": path.name,
        "gate_passed": gate_passed,
        "tolerance": tol,
        "units": unit_name,
        "rules_checked": active,
        "summary": {
            "issues_total": len(issues),
            "by_severity": {k: sev_counts.get(k, 0) for k in ("error", "warning", "info")},
            "by_rule": dict(sorted(rule_counts.items())),
        },
        "issues": issues[:MAX_ISSUES],
        "issues_truncated": issues_truncated,
        "issues_total": all_issues_count,
        "defect_crops": crops,
        "contact_sheet": contact_sheet,
        "output_dir": out_dir_str,
        "vision_token_savings": savings,
        "vision_baseline_full_drawing": baseline_full,
        "render_errors": crop_errors,
        "estimated_json_response_tokens": 0,
        "gate_policy": "gate_passed is false when any error or warning issue exists; info issues do not fail the gate.",
    }
    json_tokens = math.ceil(len(json.dumps(result, ensure_ascii=False)) / 4.0)
    result["estimated_json_response_tokens"] = json_tokens
    for k, v in result["vision_token_savings"].items():
        base = v["full_drawing_tokens"]
        net = base - v["review_tokens"] - json_tokens
        v["net_saved_tokens_incl_json"] = net
        v["net_savings_pct_incl_json"] = _r(100.0 * net / base, 2) if base else 0.0
    return result


def check_credits() -> dict[str, Any]:
    return {
        "ok": True,
        "mode": "local_free",
        "version": VERSION,
        "credits_required": 0,
        "message": (
            "cad-audit-mcp runs fully locally on DXF files and is free and open source (MIT). "
            "No credits, API keys or network access are required."
        ),
        "supported_inputs": [".dxf (ASCII/Binary, R12 - R2018+)"],
        "planned_cloud_features": [
            {"feature": "DWG -> DXF automatic conversion", "status": "planned", "billing": "credit-based (future)"},
            {"feature": "Batch audit of large drawing sets with PDF/Excel reports", "status": "planned", "billing": "credit-based (future)"},
        ],
    }
