# MCP collaboration phases — plan only (not implemented)

Phase 0 (implemented): read-only local STDIO. Everything below requires
explicit Luis approval per phase before implementation.

## Phase 1 — Review exchange (write to bridge queue only)
- `muse.submit_technical_question`, `muse.submit_review_feedback`,
  `muse.propose_patch`: append to a local queue/report store with IDs,
  diff/patch hash and base commit. ChatGPT never commands Muse directly;
  Muse evaluates, Luis approves any resulting action.
- Scope `review:write`; audit log; size/rate limits; redaction on ingest.

## Phase 2 — Approved tests
- `muse.run_approved_tests(test_id, approval_id)`: fixed allowlist only
  (`ci_check`, `regression`, `node_check`, `packaged_selftest`), no free
  shell/args, secret-filtered env, timeout, bounded redacted output,
  one-time expiring approval ticket bound to test_id + base commit.

## Phase 3 — Approved patch
- `muse.apply_approved_patch(proposal_id, approval_id)`: verify patch hash,
  base commit unchanged, allowlisted paths, denylist untouched;
  `git apply --check` first; apply to separate branch/worktree only;
  never auto-commit/push/merge. Luis decides merge.

## Phase 4 — Remote ChatGPT
- Streamable HTTP + OAuth via approved hosting/tunnel, TLS, audience/issuer
  checks, short-lived tokens, least-privilege scopes (default `repo:read`).
- Never expose the dev machine or desktop FastAPI directly to the internet.

## Approval model (all write phases)
Propose → Luis reviews exact diff/test + hash → one-time expiring ticket →
execute → audit + report. Expired/reused/hash-mismatched tickets are refused.
