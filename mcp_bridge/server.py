"""MCP Bridge Phase 0: read-only STDIO server (JSON-RPC 2.0, newline-delimited).

Usage:
    python -m mcp_bridge.server --root /path/to/repo [--audit-log PATH]

No network listener, no shell tool, no write tool. Safe for local Codex STDIO.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .audit import AuditLog
from .tools_read import ReadTools

TOOLS = [
    {"name": "muse.get_project_structure", "description": "List repository structure (read-only).",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}, "max_depth": {"type": "integer"}}}},
    {"name": "muse.read_source_file", "description": "Read a source file inside the repo (redacted, bounded).",
     "inputSchema": {"type": "object", "required": ["path"], "properties": {"path": {"type": "string"}, "start_line": {"type": "integer"}, "end_line": {"type": "integer"}}}},
    {"name": "muse.get_module_dependencies", "description": "AST import dependencies of a .py module (no code execution).",
     "inputSchema": {"type": "object", "required": ["path"], "properties": {"path": {"type": "string"}}}},
    {"name": "muse.get_git_status", "description": "Git branch and changed files (denylisted paths omitted).",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "muse.get_git_diff", "description": "Git diff (redacted, bounded; denylisted diffs refused).",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}, "staged": {"type": "boolean"}, "max_bytes": {"type": "integer"}}}},
    {"name": "muse.get_architecture_report", "description": "Static architecture/module map.",
     "inputSchema": {"type": "object", "properties": {"topic": {"type": "string"}}}},
    {"name": "muse.get_test_results", "description": "Read stored test/benchmark reports (never runs tests).",
     "inputSchema": {"type": "object", "properties": {"run_id": {"type": "string"}}}},
]

DISPATCH = {
    "muse.get_project_structure": lambda t, a: t.get_project_structure(a.get("path", "."), a.get("max_depth", 3)),
    "muse.read_source_file": lambda t, a: t.read_source_file(a["path"], a.get("start_line", 1), a.get("end_line")),
    "muse.get_module_dependencies": lambda t, a: t.get_module_dependencies(a["path"]),
    "muse.get_git_status": lambda t, a: t.get_git_status(),
    "muse.get_git_diff": lambda t, a: t.get_git_diff(a.get("path"), bool(a.get("staged", False)), a.get("max_bytes", 100_000)),
    "muse.get_architecture_report": lambda t, a: t.get_architecture_report(a.get("topic")),
    "muse.get_test_results": lambda t, a: t.get_test_results(a.get("run_id")),
}


def handle(tools: ReadTools, audit: AuditLog, msg: dict) -> dict | None:
    method = msg.get("method", "")
    mid = msg.get("id")
    params = msg.get("params") or {}
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": params.get("protocolVersion", "2024-11-05"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "muse-mcp-bridge", "version": "0.1.0-phase0"},
            "instructions": "Read-only repository inspection. No writes, no shell, no secrets. "
                            "Patch/test execution requires a later approved phase.",
        }}
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name", "")
        args = params.get("arguments") or {}
        if name not in DISPATCH:
            audit.record(name, args, False, "unknown tool")
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown tool: {name}"}}
        try:
            result = DISPATCH[name](tools, args)
            audit.record(name, args, True)
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                "structuredContent": result, "isError": False}}
        except Exception as exc:  # noqa: BLE001 - report to client, keep server alive
            audit.record(name, args, False, f"{type(exc).__name__}: {exc}")
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}], "isError": True}}
    if mid is None:
        return None
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method: {method}"}}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Muse MCP Bridge Phase 0 (read-only STDIO)")
    ap.add_argument("--root", default=os.environ.get("MUSE_MCP_ROOT", "."))
    ap.add_argument("--audit-log", default=os.environ.get(
        "MUSE_MCP_AUDIT_LOG", str(Path.home() / ".local/share/muse-mcp-bridge/audit.jsonl")))
    ns = ap.parse_args(argv)
    tools = ReadTools(ns.root)
    audit = AuditLog(ns.audit_log or None)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = handle(tools, audit, msg)
        if resp is not None:
            try:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
            except BrokenPipeError:
                return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
