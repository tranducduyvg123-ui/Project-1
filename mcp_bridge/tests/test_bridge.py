"""Phase 0 acceptance tests: jail, denylist, redaction, dispatch. Stdlib only."""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from mcp_bridge.audit import AuditLog
from mcp_bridge.policy import redact
from mcp_bridge.server import handle
from mcp_bridge.tools_read import ReadTools


def _repo(tmp: Path) -> ReadTools:
    (tmp / "main.py").write_text("import os\nimport helper\nAPI_KEY = 'sk-abcdefghijklmnopqrstuvwx'\n")
    (tmp / "helper.py").write_text("X = 1\n")
    (tmp / ".env").write_text("SECRET=should-not-leak\n")
    (tmp / "cookies.txt").write_text("session=should-not-leak\n")
    return ReadTools(tmp)


def test_jail_and_denylist():
    with tempfile.TemporaryDirectory() as d:
        tools = _repo(Path(d))
        for bad in ("../outside.py", "/etc/passwd", ".env", "cookies.txt"):
            try:
                tools.read_source_file(bad)
                raise AssertionError(f"allowed {bad}")
            except (PermissionError, FileNotFoundError):
                pass


def test_redaction_and_read():
    with tempfile.TemporaryDirectory() as d:
        tools = _repo(Path(d))
        out = tools.read_source_file("main.py")
        assert "sk-abcdefghijklmnopqrstuvwx" not in out["content"]
        assert "[REDACTED]" in out["content"]
        assert "should-not-leak" not in redact("token=abc123456789 Bearer abcdefghijklmnop")


def test_structure_deps_architecture():
    with tempfile.TemporaryDirectory() as d:
        tools = _repo(Path(d))
        paths = [e["path"] for e in tools.get_project_structure()["entries"]]
        assert "main.py" in paths and ".env" not in paths and "cookies.txt" not in paths
        deps = tools.get_module_dependencies("main.py")
        assert deps["internal"] == ["helper"] and "os" in deps["external"]
        assert "pipeline.py" in tools.get_architecture_report()["modules"]


def test_dispatch_read_only_and_audit():
    with tempfile.TemporaryDirectory() as d:
        tools = _repo(Path(d))
        audit_path = Path(d) / "audit.jsonl"
        audit = AuditLog(audit_path)
        resp = handle(tools, audit, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = [t["name"] for t in resp["result"]["tools"]]
        assert "muse.read_source_file" in names
        assert not any("patch" in n or "run_" in n for n in names)
        resp = handle(tools, audit, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                     "params": {"name": "muse.apply_approved_patch", "arguments": {}}})
        assert "error" in resp
        resp = handle(tools, audit, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                     "params": {"name": "muse.read_source_file", "arguments": {"path": "helper.py"}}})
        assert resp["result"]["isError"] is False
        assert audit_path.is_file() and "muse.read_source_file" in audit_path.read_text()


if __name__ == "__main__":
    test_jail_and_denylist(); test_redaction_and_read()
    test_structure_deps_architecture(); test_dispatch_read_only_and_audit()
    print("mcp_bridge phase0 tests OK")
