# Testing / build notes

## Why builds kept failing
The repo is flattened: the same modules exist as root files (`pipeline.py`),
are restored by CI into `app/`, and the spec stages them again as `vdt_app/`.
Three names for one codebase let PyInstaller's modulegraph register
`pipeline` under a flat/`app` name (or shadow it with an on-disk `app/`
folder from datas), so `vdt_app.pipeline` was missing from the PYZ and the
packaged self-test died on import. Each fix patched one symptom.

## Rules now
- One canonical packaged name: `vdt_app.*` (desktop.py frozen branch).
- Spec stages `vdt_app/` + `build/static/` from root files; never bundles
  `app/` datas; forces `vdt_app.pipeline` into the PYZ and fails the build
  immediately if any `vdt_app.*` module is missing.
- `python ci_check.py` = fail-fast gate (syntax, voice catalog, unit checks,
  spec guards) in seconds, before any heavy download/build.

## Workflow edits still needed (browser, App lacks Workflows permission)
In `.github/workflows/build.yml`:
1. setup-python: add `cache: pip` and `cache-dependency-path: requirements*.txt`.
2. After checkout/setup-python, before Restore layout, add:
   `- name: Fast checks` / `run: python ci_check.py`
3. Add `concurrency: {group: build-${{ github.ref }}, cancel-in-progress: true}`
   and job `timeout-minutes: 30` so stale runs stop burning 8 minutes.
4. Long term: commit a real `vdt_app/` package (and `vdt_app/static/`),
   delete flat duplicates + Restore-layout step, desktop imports vdt_app only.
