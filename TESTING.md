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

## Bundle size (2026-12-20)

Artifact carries installer + portable zip, so every bundled MB counts twice.
cuBLAS+cuDNN wheels are ~967 MB compressed; bundling them took the artifact
579 MB -> ~2.05 GB. Only cudart64_12.dll ships; pipeline downloads pinned,
sha256-verified cuBLAS/cuDNN inference DLLs once on first GPU use into
%LOCALAPPDATA%\VideoDubTool\cuda12 (VDT_NO_CUDA_DOWNLOAD=1 opts out), and
falls back to CPU int8 if the download fails. No Whisper model is bundled.
Expected artifact back near ~579 MB; verify on the next build and check the
log line about downloading CUDA libraries on first GPU transcription.

## Continuous regression gate (2026-12-20)

`python ci_check.py` is the mandatory pre-artifact gate. The existing GitHub
workflow runs it immediately after checkout/setup-python, before dependency
installation, PyInstaller, installer creation and artifact upload. A failure
therefore produces no new artifact for the user to download.

The gate is stdlib-only and network-free. It runs `pipeline.run_unit_checks()`
plus `regression_check.run_regression_checks()` (9 groups):

- [x] All 6 translation providers (Anthropic, Gemini, OpenAI, DeepSeek,
      OpenRouter, Custom): test-key call shape, endpoint/base URL, auth header,
      selected/default model (including `deepseek-flash`), payload and response.
- [x] Translation integration for all 6 providers with mocked JSON responses.
- [x] Provider HTTP 400/401/402/403/404/429/500 and missing-key errors map to
      clear Vietnamese messages; fake keys never appear in errors and
      `[object Object]` is rejected.
- [x] Settings migration: Gemini key/model entered under Claude, DeepSeek
      `deepseek-chat`/`deepseek-reasoner` -> `deepseek-flash`, invalid
      provider/cookie profile repair, corrupt config fallback, and saving one
      provider does not erase another provider's key/model.
- [x] Douyin modal/share URL normalization and cookie source diagnostics
      (Cốc Cốc profile traversal, locked DB, DPAPI, expired/rejected/region),
      without exposing cookie values.
- [x] Voice locale/gender (Romanian male only Emil; gTTS male-pitch marker),
      OCR wide-band rejection/subtitle-zone retention/no-`geq` chain, aspect
      ratio/mode defaults and subtitle safe margins/typography.
- [x] Queue store create/pause/resume/cancel/retry/delete and the five stages.
- [x] UI contract: no duplicate HTML ids; every `$('#id')` exists (except the
      dynamically created video-preview dialog); provider fields exist; queue
      actions have handlers; literal frontend `/api/...` calls match backend
      routes; test-key saves current settings before calling the endpoint.
- [x] Packaged smoke contract in `desktop.selftest()`.

After PyInstaller, the workflow runs `VideoDubTool.exe --selftest` before Inno
Setup/artifact upload. The selftest now also starts the real packaged server
and checks `GET /`, `/api/config`, `/api/settings`, `/api/jobs`, `/api/fonts`,
a no-op `POST /api/cookies/test`, and validation for an invalid voice-gender
POST. It deliberately does not call a real provider, spend API quota, change
saved settings, or create a job.

Local/pytest entry points:

```text
python regression_check.py
python ci_check.py
python -m pytest test_pipeline.py test_regression.py
```

When adding a provider, endpoint, queue action, settings field or UI control,
add its mock/contract case in the same commit. Do not weaken a failing
regression assertion to make a build pass; fix the behavior or document a
reviewed behavior change here.
