"""Security guards for cad-audit-mcp: path confinement, size/entity limits, atomic writes."""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

MAX_FILE_BYTES = 100 * 1024 * 1024  # 100 MB
MAX_ENTITIES = 500_000
ALLOWED_EXTENSIONS = frozenset({".dxf"})

_URL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
_DRIVE_REL_RE = re.compile(r"^[a-zA-Z]:(?![\\/])")
_WIN_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_SYSTEM_SYMLINK_ROOTS = frozenset({"/tmp", "/var", "/etc", "/bin", "/sbin", "/lib", "/lib64"})


class SecurityError(ValueError):
    """Raised when a path violates the security policy."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


def get_allowed_dirs() -> list[Path]:
    raw = os.environ.get("CAD_AUDIT_ALLOWED_DIRS", "").strip()
    dirs: list[Path] = []
    for part in raw.split(os.pathsep) if raw else []:
        part = part.strip()
        if part:
            dirs.append(Path(part).expanduser().resolve())
    return dirs


def _is_link_or_junction(p: Path) -> bool:
    try:
        if p.is_symlink():
            return True
    except OSError:
        return True
    is_junc = getattr(p, "is_junction", None)
    if callable(is_junc):
        try:
            if is_junc():
                return True
        except OSError:
            pass
    return False


def validate_path(
    raw_path: str | os.PathLike[str],
    *,
    must_exist: bool = True,
    allowed_extensions: frozenset[str] | None = ALLOWED_EXTENSIONS,
    check_size: bool = True,
    allow_dir: bool = False,
) -> Path:
    """Validate an input/output path and return its resolved absolute Path.

    Blocks URLs, UNC paths, drive-relative paths, NTFS ADS, '..' segments,
    reserved device names, symlinks/junctions (target or ancestry), disallowed
    extensions, files outside CAD_AUDIT_ALLOWED_DIRS, and oversized files.
    """
    if raw_path is None:
        raise SecurityError("INVALID_PATH", "Path must not be empty.")
    s = os.fspath(raw_path)
    if isinstance(s, bytes):
        s = s.decode("utf-8", "replace")
    s = s.strip()
    if not s or "\x00" in s:
        raise SecurityError("INVALID_PATH", "Path must be a non-empty string without NUL bytes.")
    if _URL_SCHEME_RE.match(s):
        raise SecurityError("URL_FORBIDDEN", "URLs are not allowed; pass a local file path.")
    if s.startswith("\\\\") or s.startswith("//") or s.startswith("\\\\?\\") or s.startswith("\\\\.\\"):
        raise SecurityError("UNC_FORBIDDEN", "UNC or device paths are not allowed.")
    if _DRIVE_REL_RE.match(s):
        raise SecurityError("INVALID_PATH", "Drive-relative paths are forbidden.")
    colon_check = s[2:] if (len(s) >= 2 and s[1] == ":" and s[0].isalpha()) else s
    if ":" in colon_check:
        raise SecurityError("INVALID_PATH", "Colon/ADS stream syntax is forbidden in path.")

    norm_parts = s.replace("\\", "/").split("/")
    if ".." in norm_parts:
        raise SecurityError("PATH_TRAVERSAL", "Path traversal ('..') is forbidden.")
    for seg in norm_parts:
        stem = seg.rstrip(" .").split(".", 1)[0].upper()
        if stem and stem in _WIN_RESERVED_NAMES:
            raise SecurityError("INVALID_PATH", f"Reserved device name forbidden: {seg}")

    p = Path(s).expanduser()
    if _is_link_or_junction(p):
        raise SecurityError("SYMLINK_FORBIDDEN", "Symlinks/junctions are not allowed.")
    check_p = p if p.is_absolute() else Path.cwd() / p
    for parent in [check_p, *check_p.parents]:
        if str(parent) in _SYSTEM_SYMLINK_ROOTS:
            continue
        if parent.exists() and _is_link_or_junction(parent):
            raise SecurityError("SYMLINK_FORBIDDEN", "Symlink/junction in path ancestry is forbidden.")

    resolved = check_p.resolve()

    if allowed_extensions is not None and resolved.suffix.lower() not in allowed_extensions:
        raise SecurityError(
            "INVALID_EXTENSION",
            f"File extension '{resolved.suffix.lower() or '(none)'}' is not allowed; expected one of {sorted(allowed_extensions)}.",
        )

    allowed = get_allowed_dirs()
    if allowed and not any(_is_within(resolved, base) for base in allowed):
        raise SecurityError("PATH_OUTSIDE_ALLOWED_DIRS", "Path is outside CAD_AUDIT_ALLOWED_DIRS.")

    if must_exist:
        if not resolved.exists():
            raise SecurityError("FILE_NOT_FOUND", f"File does not exist: {resolved.name}")
        if not resolved.is_file():
            raise SecurityError("NOT_A_FILE", "Path is not a regular file.")
        if check_size and resolved.stat().st_size > MAX_FILE_BYTES:
            raise SecurityError("FILE_TOO_LARGE", f"File exceeds the {MAX_FILE_BYTES // (1024 * 1024)} MB limit.")
    else:
        if resolved.exists() and resolved.is_dir() and not allow_dir:
            raise SecurityError("OUTPUT_IS_DIR", "Output path is a directory.")
        if resolved.exists() and _is_link_or_junction(resolved):
            raise SecurityError("SYMLINK_FORBIDDEN", "Refusing to overwrite a symlink.")
        if not resolved.parent.exists():
            resolved.parent.mkdir(parents=True, exist_ok=True)
    return resolved


def _is_within(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
        return True
    except ValueError:
        return False


def validate_output_dir(raw_dir: str | os.PathLike[str] | None, default_parent: Path) -> Path:
    target = default_parent / "cad_audit_output" if (raw_dir is None or str(raw_dir).strip() == "") else raw_dir
    out = validate_path(target, must_exist=False, allowed_extensions=None, allow_dir=True)
    if out.exists() and not out.is_dir():
        raise SecurityError("OUTPUT_NOT_DIR", "output_dir exists and is not a directory.")
    out.mkdir(parents=True, exist_ok=True)
    return out


def atomic_write_bytes(target: Path, data: bytes) -> Path:
    """Write bytes atomically via a temp file in the same directory + os.replace."""
    target = Path(target)
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return target


def atomic_write_text(target: Path, text: str) -> Path:
    return atomic_write_bytes(target, text.encode("utf-8"))
