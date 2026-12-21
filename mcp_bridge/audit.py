"""Append-only audit log for MCP tool calls (parameters redacted)."""
from __future__ import annotations

import json
import time
from pathlib import Path

from .policy import redact


class AuditLog:
    def __init__(self, path: str | Path | None):
        self.path = Path(path).expanduser() if path else None

    def record(self, tool: str, params: dict, ok: bool, detail: str = "") -> None:
        if not self.path:
            return
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "tool": tool,
            "params": json.loads(redact(json.dumps(params, ensure_ascii=False, default=str))),
            "ok": ok,
            "detail": redact(detail)[:500],
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass  # audit failure must not break read-only tools
