"""Path jail, denylist and secret redaction for the read-only MCP bridge."""
from __future__ import annotations

import fnmatch
import re
from pathlib import Path

DENY_PATTERNS = (
    ".env", ".env.*", "credentials*", "*secret*", "*.pem", "*.key",
    "id_rsa*", "cookies.txt", "*.cookie", "*.p12", "*.pfx",
)
DENY_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", "dist", "build"}
MEDIA_EXTS = {".mp4", ".mkv", ".mov", ".avi", ".mp3", ".wav", ".png", ".jpg", ".jpeg", ".webp", ".ico", ".onnx", ".bin", ".exe", ".dll", ".zip"}

_SECRET_PATTERNS = [
    (re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|password|passwd|secret|cookie)\b(\s*[:=]\s*)([^\s\"',;]+)"), r"\1\2[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"), "[REDACTED]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "[REDACTED]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"), "Bearer [REDACTED]"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "[REDACTED PRIVATE KEY]"),
]


def redact(text: str) -> str:
    out = text
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def is_denied(rel: Path) -> bool:
    parts = rel.parts
    if any(p in DENY_DIRS for p in parts):
        return True
    name = rel.name.lower()
    if any(fnmatch.fnmatch(name, p) for p in DENY_PATTERNS):
        return True
    if rel.suffix.lower() in MEDIA_EXTS:
        return True
    return False


class PathJail:
    def __init__(self, root: str | Path):
        self.root = Path(root).expanduser().resolve()
        if not self.root.is_dir():
            raise ValueError(f"repo root is not a directory: {self.root}")

    def resolve(self, rel: str = ".", *, must_exist: bool = True) -> Path:
        if rel is None or rel == "":
            rel = "."
        p = Path(rel)
        if p.is_absolute():
            raise PermissionError("absolute paths are not allowed")
        target = (self.root / p).resolve()
        if target != self.root and self.root not in target.parents:
            raise PermissionError("path escapes repository root")
        rel_path = target.relative_to(self.root)
        if str(rel_path) != "." and is_denied(rel_path):
            raise PermissionError(f"path is denylisted: {rel_path}")
        if must_exist and not target.exists():
            raise FileNotFoundError(str(rel_path))
        return target

    def rel(self, path: Path) -> str:
        return str(path.resolve().relative_to(self.root))
