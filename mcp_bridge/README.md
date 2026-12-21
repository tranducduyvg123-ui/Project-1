# Muse MCP Bridge — Phase 0 (read-only local STDIO)

Independent module for ChatGPT/Codex collaboration. It does **not** import
`pipeline.py`, does not touch OCR/render/jobs, opens no network listener, and
exposes no write or shell tool.

## Tools (all read-only)
- `muse.get_project_structure` — repo tree (bounded, denylist filtered)
- `muse.read_source_file` — bounded, line-ranged, secret-redacted file read
- `muse.get_module_dependencies` — AST imports, no code execution
- `muse.get_git_status` / `muse.get_git_diff` — fixed git argv, no shell;
  diffs touching denylisted files are refused
- `muse.get_architecture_report` — static module map
- `muse.get_test_results` — reads stored reports only; never runs tests

## Security
- Path jail: only inside `--root`; absolute/`..`/symlink escapes rejected.
- Denylist: `.env*`, `credentials*`, `*secret*`, keys/certs, `cookies.txt`,
  media/model/build artifacts, `.git`, caches/venvs.
- Output redaction for API keys, tokens, bearer headers, private keys.
- Audit log (JSONL, params redacted): default
  `~/.local/share/muse-mcp-bridge/audit.jsonl`, override with
  `--audit-log` / `MUSE_MCP_AUDIT_LOG` (empty disables).
- Later phases (review exchange, approved tests, approved patch, remote
  OAuth) are intentionally **not** in Phase 0.

## Run / connect (Codex local)
```bash
python -m mcp_bridge.server --root /path/to/Project-1
```
Copy `config.example.toml` into `~/.codex/config.toml`, adjust paths, restart
Codex, then `/mcp` to verify. ChatGPT web needs a later remote OAuth phase;
do not expose this STDIO server or the desktop FastAPI to the internet.

## Tests
```bash
python -m pytest mcp_bridge/tests -q   # or: python mcp_bridge/tests/test_bridge.py
```
