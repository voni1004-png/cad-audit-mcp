"""DWG/DXF source loading for v0.3: format detection, local DWG converter discovery and safe conversion.

DWG files are converted to DXF with a converter that is already installed on the user's machine
(ODA File Converter or LibreDWG dwg2dxf). Nothing is bundled or downloaded. Converted copies are
cached in a per-user cache directory, never next to the source drawing.
"""

from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

import ezdxf

from . import engine as E
from .security import SecurityError, validate_path

SOURCE_EXTENSIONS = frozenset({".dxf", ".dwg"})

DWG_VERSIONS = {
    "AC1006": "R10", "AC1009": "R11/R12", "AC1012": "R13", "AC1014": "R14", "AC1015": "2000",
    "AC1018": "2004", "AC1021": "2007", "AC1024": "2010", "AC1027": "2013", "AC1032": "2018",
}

ODA_LICENSE_NOTE = (
    "ODA File Converter is free to download, but ODA permits non-members to use it for non-commercial "
    "purposes only. cad-audit-mcp only calls a copy the user installed; it does not bundle or redistribute it."
)

_CONVERT_TIMEOUT = float(os.environ.get("CAD_AUDIT_DWG_TIMEOUT", "180") or 180)


class SourceError(ValueError):
    def __init__(self, code: str, message: str, next_step: str | None = None) -> None:
        self.code = code
        self.message = message
        self.next_step = next_step
        super().__init__(f"[{code}] {message}")


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sniff_format(path: Path) -> dict[str, Any]:
    """Detect the real file format from content, not only the extension."""
    with open(path, "rb") as fh:
        head = fh.read(64)
    ext = path.suffix.lower()
    if head[:6] in {k.encode() for k in DWG_VERSIONS} or (head[:2] == b"AC" and head[2:4].isdigit()):
        ver = head[:6].decode("ascii", "replace")
        return {"format": "dwg", "dwg_version_code": ver, "dwg_version": DWG_VERSIONS.get(ver, "unknown"),
                "extension": ext, "extension_mismatch": ext != ".dwg"}
    if head.startswith(b"AutoCAD Binary DXF"):
        return {"format": "dxf", "dxf_encoding": "binary", "extension": ext, "extension_mismatch": ext != ".dxf"}
    text = head.lstrip(b"\xef\xbb\xbf").lstrip()
    if text[:1] == b"0" or b"SECTION" in head:
        return {"format": "dxf", "dxf_encoding": "ascii", "extension": ext, "extension_mismatch": ext != ".dxf"}
    return {"format": "unknown", "extension": ext, "extension_mismatch": False}


# ---------------------------------------------------------------------------
# Converter discovery
# ---------------------------------------------------------------------------

def _which(name: str) -> str | None:
    return shutil.which(name)


def _oda_candidates() -> list[Path]:
    cands: list[Path] = []
    env = os.environ.get("CAD_AUDIT_ODA_CONVERTER", "").strip()
    if env:
        cands.append(Path(env).expanduser())
    for name in ("ODAFileConverter", "ODAFileConverter.exe"):
        w = _which(name)
        if w:
            cands.append(Path(w))
    sysname = platform.system()
    if sysname == "Windows":
        for base in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                     os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")):
            root = Path(base) / "ODA"
            try:
                if root.is_dir():
                    for d in sorted(root.iterdir(), reverse=True):
                        exe = d / "ODAFileConverter.exe"
                        if exe.is_file():
                            cands.append(exe)
            except OSError:
                pass
    elif sysname == "Darwin":
        cands.append(Path("/Applications/ODAFileConverter.app/Contents/MacOS/ODAFileConverter"))
    else:
        for p in ("/usr/bin/ODAFileConverter", "/usr/local/bin/ODAFileConverter", "/opt/ODAFileConverter/ODAFileConverter"):
            cands.append(Path(p))
        for d in (Path.home() / "Applications", Path("/opt"), Path.home() / ".local" / "bin"):
            try:
                if d.is_dir():
                    for f in sorted(d.glob("ODAFileConverter*")):
                        if f.is_file():
                            cands.append(f)
                        elif f.is_dir() and (f / "ODAFileConverter").is_file():
                            cands.append(f / "ODAFileConverter")
            except OSError:
                pass
    out: list[Path] = []
    for c in cands:
        try:
            if c.is_file() and c not in out:
                out.append(c)
        except OSError:
            continue
    return out


def _libredwg_candidates() -> list[Path]:
    cands: list[Path] = []
    env = os.environ.get("CAD_AUDIT_DWG2DXF", "").strip()
    if env:
        cands.append(Path(env).expanduser())
    for name in ("dwg2dxf", "dwg2dxf.exe"):
        w = _which(name)
        if w:
            cands.append(Path(w))
    out: list[Path] = []
    for c in cands:
        try:
            if c.is_file() and c not in out:
                out.append(c)
        except OSError:
            continue
    return out


def _version_of(exe: Path, args: list[str]) -> str | None:
    try:
        cp = subprocess.run([str(exe), *args], capture_output=True, timeout=15)
        txt = (cp.stdout + b"\n" + cp.stderr).decode("utf-8", "replace")
        m = re.search(r"(\d+\.\d+(?:\.\d+)*)", txt)
        return m.group(1) if m else None
    except Exception:
        return None


def detect_converters() -> dict[str, Any]:
    oda = _oda_candidates()
    lib = _libredwg_candidates()
    preferred = os.environ.get("CAD_AUDIT_DWG_CONVERTER", "auto").strip().lower() or "auto"
    order: list[str] = []
    if preferred == "libredwg":
        order = ["libredwg", "oda"]
    else:
        order = ["oda", "libredwg"]
    chosen = None
    for name in order:
        if name == "oda" and oda:
            chosen = "oda"
            break
        if name == "libredwg" and lib:
            chosen = "libredwg"
            break
    return {
        "oda_file_converter": {"found": bool(oda), "path": str(oda[0]) if oda else None,
                               "license_note": ODA_LICENSE_NOTE},
        "libredwg_dwg2dxf": {"found": bool(lib), "path": str(lib[0]) if lib else None,
                             "reliability": "lower: LibreDWG can drop or distort entities in complex drawings"},
        "preferred": preferred,
        "selected": chosen,
        "xvfb_available": bool(_which("xvfb-run")) if platform.system() == "Linux" else None,
    }


NO_CONVERTER_HINT = (
    "No DWG converter was found on this machine. Install ODA File Converter (free download from opendesign.com; "
    "non-members: non-commercial use only) or LibreDWG dwg2dxf, or set CAD_AUDIT_ODA_CONVERTER / CAD_AUDIT_DWG2DXF "
    "to the executable path. Alternatively export the drawing to DXF in your CAD program and pass the .dxf file."
)


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------

def cache_dir() -> Path:
    env = os.environ.get("CAD_AUDIT_CACHE_DIR", "").strip()
    if env:
        base = Path(env).expanduser()
    elif platform.system() == "Windows":
        base = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "cad-audit-mcp" / "cache"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache"))) / "cad-audit-mcp"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _run(cmd: list[str], timeout: float, env: dict[str, str] | None = None) -> tuple[int, str]:
    try:
        cp = subprocess.run(cmd, capture_output=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return -9, f"timeout after {timeout:.0f}s"
    except OSError as exc:
        return -1, f"{type(exc).__name__}: {exc}"
    return cp.returncode, (cp.stdout + b"\n" + cp.stderr).decode("utf-8", "replace")[-2000:]


def _convert_oda(exe: Path, src: Path, work: Path) -> tuple[Path | None, str]:
    in_dir = work / "in"
    out_dir = work / "out"
    in_dir.mkdir()
    out_dir.mkdir()
    staged = in_dir / "source.dwg"
    shutil.copyfile(src, staged)
    cmd = [str(exe), str(in_dir), str(out_dir), "ACAD2018", "DXF", "0", "1", "*.dwg"]
    env = None
    if platform.system() == "Linux" and not os.environ.get("DISPLAY") and _which("xvfb-run"):
        cmd = [_which("xvfb-run"), "-a", *cmd]
    rc, log = _run(cmd, _CONVERT_TIMEOUT, env)
    produced = sorted(out_dir.glob("*.dxf")) + sorted(out_dir.glob("*.DXF"))
    if not produced:
        return None, f"ODA File Converter produced no DXF (exit {rc}). {log.strip()[:500]}"
    return produced[0], log


def _convert_libredwg(exe: Path, src: Path, work: Path) -> tuple[Path | None, str]:
    out = work / "source_libredwg.dxf"
    rc, log = _run([str(exe), "-y", "-o", str(out), str(src)], _CONVERT_TIMEOUT)
    if not out.is_file() or out.stat().st_size == 0:
        return None, f"dwg2dxf produced no DXF (exit {rc}). {log.strip()[:500]}"
    return out, log


def convert_dwg(src: Path, converter: str | None = None) -> dict[str, Any]:
    """Convert a DWG to a cached DXF. Returns conversion metadata; raises SourceError on failure."""
    det = detect_converters()
    name = (converter or "auto").lower()
    if name == "auto":
        name = det["selected"]
    if name not in ("oda", "libredwg"):
        raise SourceError("DWG_CONVERTER_NOT_FOUND", "This file is a DWG and no DWG converter is installed.", NO_CONVERTER_HINT)
    exe_path = det["oda_file_converter"]["path"] if name == "oda" else det["libredwg_dwg2dxf"]["path"]
    if not exe_path:
        raise SourceError("DWG_CONVERTER_NOT_FOUND", f"Requested DWG converter '{name}' is not installed.", NO_CONVERTER_HINT)
    exe = Path(exe_path)
    digest = sha256_file(src)
    ver = _version_of(exe, ["--version"]) if name == "libredwg" else None
    key = hashlib.sha256(f"{digest}|{name}|{ver or exe.name}|ACAD2018".encode()).hexdigest()[:32]
    cdir = cache_dir() / "dwg"
    cdir.mkdir(parents=True, exist_ok=True)
    cached = cdir / f"{key}.dxf"
    meta = {"converter": name, "converter_path": str(exe), "converter_version": ver,
            "cache_path": str(cached), "from_cache": False,
            "reliability": "high" if name == "oda" else "low"}
    if cached.is_file():
        meta["from_cache"] = True
        return {"dxf_path": cached, **meta}
    work = Path(tempfile.mkdtemp(prefix="cad_dwg_", dir=str(cdir)))
    t0 = time.time()
    try:
        if name == "oda":
            produced, log = _convert_oda(exe, src, work)
        else:
            produced, log = _convert_libredwg(exe, src, work)
        if produced is None:
            raise SourceError("DWG_CONVERSION_FAILED", log,
                              "Try the other converter (converter=...), re-save the DWG in your CAD program, or export DXF directly.")
        try:
            ezdxf.readfile(str(produced))
        except Exception:
            try:
                from ezdxf import recover
                recover.readfile(str(produced))
            except Exception as exc:
                raise SourceError("DWG_CONVERSION_FAILED",
                                  f"The converter output is not a readable DXF: {type(exc).__name__}: {exc}",
                                  "Try the other converter or export DXF from your CAD program.") from None
        tmp_cached = cached.with_name(f".{cached.name}.{os.getpid()}.tmp")
        shutil.copyfile(produced, tmp_cached)
        os.replace(tmp_cached, cached)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    meta["seconds"] = round(time.time() - t0, 3)
    return {"dxf_path": cached, **meta}


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def load_source(file_path: str | Path, converter: str | None = None) -> dict[str, Any]:
    """Validate and load a DXF or DWG. Returns dict with path, doc, format info, conversion info, auditor info."""
    path = validate_path(file_path, must_exist=True, allowed_extensions=SOURCE_EXTENSIONS)
    fmt = sniff_format(path)
    info: dict[str, Any] = {"source_path": path, "source_sha256": sha256_file(path), "format": fmt,
                            "conversion": None, "audit_errors": 0, "audit_fixes": 0, "recovered": False}
    if fmt["format"] == "unknown":
        raise SourceError("UNSUPPORTED_FORMAT", f"{path.name} is neither a DWG nor a DXF file (content check).",
                          "Pass a .dwg or .dxf file exported from a CAD program.")
    dxf_path = path
    if fmt["format"] == "dwg":
        conv = convert_dwg(path, converter)
        dxf_path = Path(conv.pop("dxf_path"))
        info["conversion"] = conv
    from ezdxf import recover
    try:
        doc, auditor = recover.readfile(str(dxf_path))
        info["recovered"] = True
        info["audit_errors"] = len(auditor.errors)
        info["audit_fixes"] = len(auditor.fixes)
        info["audit_error_samples"] = [str(getattr(e, "message", e))[:200] for e in auditor.errors[:5]]
    except Exception as exc:
        raise E.CadAuditError("INVALID_DXF", f"Could not parse drawing: {type(exc).__name__}: {exc}") from None
    n = len(doc.entitydb)
    if n > E.MAX_ENTITIES:
        raise SecurityError("TOO_MANY_ENTITIES", f"Drawing has {n} objects, exceeding MAX_ENTITIES={E.MAX_ENTITIES}.")
    info["dxf_path"] = dxf_path
    info["doc"] = doc
    return info


SUPPORTED_MEASURE_TYPES = frozenset({
    "LINE", "ARC", "CIRCLE", "LWPOLYLINE", "POLYLINE", "ELLIPSE", "SPLINE", "HELIX", "HATCH", "SOLID", "TRACE", "INSERT",
})
NON_GEOMETRIC_TYPES = frozenset({"TEXT", "MTEXT", "DIMENSION", "POINT", "ATTRIB", "ATTDEF", "LEADER", "MULTILEADER",
                                 "VIEWPORT", "IMAGE", "WIPEOUT", "TOLERANCE"})


def integrity_indicators(doc) -> dict[str, Any]:
    msp = list(doc.modelspace())
    by_type = Counter(e.dxftype() for e in msp)
    proxy = by_type.get("ACAD_PROXY_ENTITY", 0)
    unsupported = {t: c for t, c in by_type.items()
                   if t not in SUPPORTED_MEASURE_TYPES and t not in NON_GEOMETRIC_TYPES}
    solids = sum(by_type.get(t, 0) for t in ("3DSOLID", "BODY", "REGION", "SURFACE", "MESH"))
    xrefs = []
    undefined_inserts = []
    anonymous = Counter()
    for e in doc.modelspace().query("INSERT"):
        name = e.dxf.name
        if name not in doc.blocks:
            undefined_inserts.append(name)
            continue
        blk = doc.blocks[name]
        try:
            if blk.block is not None and blk.block.is_xref:
                xrefs.append({"name": name, "empty": len(blk) == 0})
        except Exception:
            pass
        if name.upper().startswith("*U"):
            anonymous[name] += 1
    paperspace = 0
    for layout in doc.layouts:
        if layout.name.lower() != "model":
            paperspace += sum(1 for e in layout if e.dxftype() != "VIEWPORT")
    total = len(msp)
    return {
        "modelspace_entities": total,
        "by_type": dict(sorted(by_type.items())),
        "proxy_entities": proxy,
        "proxy_ratio": round(proxy / total, 4) if total else 0.0,
        "unsupported_for_measurement": dict(sorted(unsupported.items())),
        "unsupported_ratio": round(sum(unsupported.values()) / total, 4) if total else 0.0,
        "solid_or_3d_entities": solids,
        "xrefs": xrefs,
        "undefined_block_inserts": sorted(set(undefined_inserts)),
        "anonymous_block_inserts": dict(sorted(anonymous.items())),
        "paperspace_entities": paperspace,
    }
