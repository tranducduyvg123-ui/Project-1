# Local OCR optimization report

Baseline audited at commit `182e7ca`. The existing architecture was kept:
RapidOCR detector-only on ONNX Runtime, full-frame plus caption-zone passes,
temporal clustering, glyph masks, local LaMa plates, and OpenCV Telea
fallback. No external OCR/AI-vision API, dependency, or rewrite was added.

## Audit map

- RapidOCR initialization/invocation: `pipeline._make_ocr_engine`,
  `pipeline._ocr_engine_call`, `pipeline._rapidocr_detect_frame`.
- Sampling: `pipeline._ocr_sample_interval`, `pipeline._detect_ocr_raw`;
  scene cuts from FFmpeg in `pipeline._scene_cut_times`.
- Normalization/filtering/dedupe/clustering:
  `pipeline._ocr_detection_box`, `_sanitize_ocr_box`,
  `_dedupe_detections`, `_cluster_ocr_detections`.
- Classification/eligibility: `pipeline._classify_ocr_region`, with explicit
  `ocr_include_regions` / `ocr_exclude_regions` overrides.
- Mask/inpaint: `pipeline._text_glyph_mask`, `_validate_inpaint_mask`,
  `_polygon_mask`, `_inpaint_backend_policy`, `_build_lama_plates`,
  `inpaint_frame_boxes`.
- Preview/scan: `pipeline.ocr_scan_video`, `_scan_preview_thumbnails`,
  `main.py` `/api/ocr-scan*`, `app.js` scan state/results.
- Providers: LaMa is explicitly `CPUExecutionProvider`. RapidOCR owns its
  sessions; diagnostics probe session providers when available and otherwise
  report `package_default_unprobed` rather than claiming CUDA.

## Changes

1. Detection geometry: normalized polygon and source region are preserved;
   dedupe also removes contained duplicates and prefers full-frame provenance
   on detector-only score ties.
2. Classification: subtitle, target, persistent corner overlay, uncertain,
   and explicit include/exclude eligibility are separate from detection.
   Detector-only confidence is serialized as `score: null`, not a fabricated
   calibrated percentage.
3. Tracking: baseline evidence is scene-scoped, intervals are clamped at
   scene cuts, and boxes carry track ID, observations, scene ID, and
   tentative/confirmed/temporarily-missing/terminated state.
4. Mask/backend: binary mask validation, polygon-constrained glyph masks
   when polygon retains most glyph evidence, deterministic
   LaMa-plate/Telea-fill/Telea-glyph policy, scale-aware Telea radius, and
   backend/mask-coverage counts.
5. Preview/performance: scan sampling matches render sampling (bounded at
   about 360 frames), validating/tracking/generating-preview stages,
   review/backend/fallback flags, structured diagnostics, cooperative scan
   cancellation, and a thread-guarded reusable single-frame preview engine.
6. Cache schema versions were bumped to `ocr-cache-v9-local-ocr` and
   `segment-plate-v9-local-ocr`; no configuration migration is required
   because new options default to empty/false.

## Verification

- Baseline before changes: `ci_check.py` 14/14 groups, about 5.8 s on the VM.
- After changes: `ci_check.py` 15/15 groups with system Python and with the
  cv2 venv. The new group covers labeled synthetic duplicate/contained
  detections, adjacent lines, false positives, corner overlay, brief text,
  scene-cut stale tracks, explicit include/exclude, polygon/provenance,
  backend policy, mask validation, diagnostics, and scan cancellation wiring.
- Synthetic cluster benchmark: the pre-change output bridged a 2.5 s scene
  cut with intervals ending at 3.5 s; after the change intervals end at the
  2.5 s cut. Cluster time was 6.41 ms before and 4.59 ms after on the same
  small synthetic set (single-run VM timing, not a performance claim).
- Synthetic mask benchmark (720x720 gradient, white text): mask coverage
  0.3921, glyph residual 0.088 before inpaint and 0.0 after Telea. This is a
  regression benchmark, not real-video precision/recall evidence.

## Limitations

- RapidOCR and ONNX Runtime were not installed in the VM system Python, so
  real RapidOCR provider selection and LaMa inference still need laptop/CI
  packaged verification.
- No labeled real-video dataset exists in the repo; precision/recall,
  short-lived-text miss rate, peak RAM/VRAM, and 95% cover success are not
  claimed from synthetic tests.
- Moving/rotated text still uses static geometry per exact-extent subgroup;
  polygon constraint reduces mask damage but is not a motion tracker.
- Uncertain/review regions remain eligible under the user's explicit OCR
  cover setting and are flagged in preview/diagnostics; explicit exclude
  regions are the hard opt-out.
