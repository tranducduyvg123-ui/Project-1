"""Read-only MCP tools. No shell, no writes to the repo, no pipeline import."""
from __future__ import annotations

import ast
import subprocess
from pathlib import Path

from .policy import DENY_DIRS, PathJail, is_denied, redact

MAX_BYTES = 200_000
MAX_ENTRIES = 2_000


class ReadTools:
    def __init__(self, root: str | Path):
        self.jail = PathJail(root)

    # muse.get_project_structure
    def get_project_structure(self, path: str = ".", max_depth: int = 3) -> dict:
        base = self.jail.resolve(path)
        max_depth = max(0, min(int(max_depth), 6))
        entries: list[dict] = []

        def walk(cur: Path, depth: int) -> None:
            if len(entries) >= MAX_ENTRIES:
                return
            for child in sorted(cur.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
                rel = Path(self.jail.rel(child))
                if child.name in DENY_DIRS or is_denied(rel):
                    continue
                item = {"path": str(rel), "type": "dir" if child.is_dir() else "file"}
                if child.is_file():
                    item["size"] = child.stat().st_size
                entries.append(item)
                if child.is_dir() and depth < max_depth:
                    walk(child, depth + 1)
                if len(entries) >= MAX_ENTRIES:
                    return

        if base.is_dir():
            walk(base, 0)
        else:
            entries.append({"path": self.jail.rel(base), "type": "file", "size": base.stat().st_size})
        return {"root": ".", "entries": entries, "truncated": len(entries) >= MAX_ENTRIES}

    # muse.read_source_file
    def read_source_file(self, path: str, start_line: int = 1, end_line: int | None = None) -> dict:
        target = self.jail.resolve(path)
        if not target.is_file():
            raise ValueError("not a file")
        raw = target.read_bytes()[: MAX_BYTES + 1]
        truncated = len(raw) > MAX_BYTES
        text = raw[:MAX_BYTES].decode("utf-8", errors="replace")
        lines = text.splitlines()
        start = max(1, int(start_line))
        end = min(len(lines), int(end_line)) if end_line else len(lines)
        selected = "\n".join(lines[start - 1 : end])
        return {
            "path": self.jail.rel(target),
            "start_line": start,
            "end_line": end,
            "total_lines": len(lines),
            "truncated": truncated,
            "content": redact(selected),
        }

    # muse.get_module_dependencies
    def get_module_dependencies(self, path: str) -> dict:
        target = self.jail.resolve(path)
        if target.suffix != ".py":
            raise ValueError("only .py modules are supported")
        tree = ast.parse(target.read_text(encoding="utf-8", errors="replace"))
        internal, external = set(), set()
        local_modules = {p.stem for p in self.jail.root.glob("*.py")}
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                top = name.split(".")[0]
                (internal if top in local_modules else external).add(name)
        return {"path": self.jail.rel(target), "internal": sorted(internal), "external": sorted(external)}

    def _git(self, args: list[str]) -> str:
        proc = subprocess.run(
            ["git", "-C", str(self.jail.root), *args],
            capture_output=True, text=True, timeout=20, check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(redact((proc.stderr or proc.stdout).strip()[:1000]) or "git failed")
        return proc.stdout

    # muse.get_git_status
    def get_git_status(self) -> dict:
        out = self._git(["status", "--porcelain=v1", "--branch"])
        lines = out.splitlines()
        branch = lines[0][3:] if lines and lines[0].startswith("## ") else ""
        changes = []
        for line in lines[1:]:
            rel = line[3:].strip().strip('"')
            if rel and not is_denied(Path(rel)):
                changes.append({"status": line[:2], "path": rel})
        return {"branch": branch, "changes": changes}

    # muse.get_git_diff
    def get_git_diff(self, path: str | None = None, staged: bool = False, max_bytes: int = 100_000) -> dict:
        args = ["diff", "--no-ext-diff"]
        if staged:
            args.append("--cached")
        if path:
            target = self.jail.resolve(path, must_exist=False)
            args += ["--", self.jail.rel(target)]
        diff = self._git(args)
        # Refuse diffs touching denylisted files.
        for line in diff.splitlines():
            if line.startswith(("+++ b/", "--- a/")):
                rel = line[6:].strip()
                if rel != "/dev/null" and is_denied(Path(rel)):
                    raise PermissionError(f"diff touches denylisted path: {rel}")
        limit = max(1_000, min(int(max_bytes), MAX_BYTES))
        raw = diff.encode("utf-8", errors="replace")
        return {"diff": redact(raw[:limit].decode("utf-8", errors="replace")), "truncated": len(raw) > limit}

    # muse.get_architecture_report
    def get_architecture_report(self, topic: str | None = None) -> dict:
        known = {
            "desktop.py": "FastAPI/Uvicorn on 127.0.0.1 + pywebview; --selftest",
            "main.py": "Internal API: settings, jobs, upload, OCR scan/preview, voice preview",
            "jobs.py": "Queue, checkpoints, cache, render worker",
            "pipeline.py": "Download, ASR, translation, TTS, subtitles, RapidOCR, LaMa/Telea, FFmpeg/NVENC",
            "settings.py": "Configuration and provider settings",
            "paths.py": "Data/output directories",
            "index.html/app.js/style.css": "Desktop UI",
            "ci_check.py/regression_check.py": "CI and regression gates",
            "mcp_bridge/": "Independent read-only MCP bridge (Phase 0); does not import pipeline",
        }
        report = {"modules": known, "notes": "MCP bridge is read-only and isolated from OCR/render."}
        if topic and "ocr" in topic.lower():
            doc = self.jail.root / "OCR_LOCAL_OPTIMIZATION.md"
            if doc.is_file():
                report["ocr_doc_excerpt"] = redact(doc.read_text(encoding="utf-8", errors="replace")[:8000])
        return report

    # muse.get_test_results
    def get_test_results(self, run_id: str | None = None) -> dict:
        candidates = ["TEST-REPORT.md", "test-results.md", "OCR_LOCAL_OPTIMIZATION.md"]
        results = []
        for name in candidates:
            p = self.jail.root / name
            if p.is_file() and not is_denied(Path(name)):
                results.append({"file": name, "excerpt": redact(p.read_text(encoding="utf-8", errors="replace")[:8000])})
        return {"run_id": run_id, "results": results, "note": "Phase 0 only reads stored reports; it never runs tests."}
