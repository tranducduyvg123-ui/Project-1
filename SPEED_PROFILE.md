# Speed profile — 1–5 min video ≤ 5 min total (2026-12-23, VM)

Scope: FAILURE_REPORT_AUDIT.md §9 code (6d8255d) plus concurrent cover
changes present in the working tree during measurement. VM = 4 shared
vCPU, no GPU/NVENC, no TTS/translation keys. Laptop numbers remain
unmeasured; nothing here proves the Acer Nitro target.

## Where the wall goes (383.5s real video, 1024x576@25)

Background chain (OCR → inpaint) overlaps ASR/translation/TTS; render
waits for it. Rates are ×video-duration:

| Stage | Wall | Rate | Source |
|---|---|---|---|
| OCR detect | ~90–108s | 0.24–0.28× | §7 107.8s; §8 640px zone crop 109→69ms/frame after |
| LaMa plates (22) | 119s | 0.31× | §9 plate window; cap 120s / 40% of inpaint budget |
| Inpaint loop + decode + intermediate encode | ~184s | 0.48× | §9 inpaint 303s − plates |
| **Background total** | **~400s** | **~1.05×** | sequential OCR→inpaint in one thread |
| Final export (veryfast crf20 + subs, CPU) | cpu 0.46× | wall ~0.2–0.3× VM | measured 30s slice, rusage |
| Intermediate encode (ultrafast crf23) | cpu 0.16× | inside loop wall | measured 30s slice |
| Decode | cpu 0.04× | — | measured |

ASR (GPU turbo, beam 2, word timestamps), translation (6 workers,
batch 12) and TTS (3 workers) are GPU/network-bound and overlap the
background window; they only add wall if they outlast it. No identical-
output win found there (dropping word timestamps risks sync; more TTS
workers risks Edge throttling → fallback-voice change).

**VM total ≈ 1.3× duration.** A 300s video ≈ 390s on VM — misses the
300s target; 180s ≈ 235s and 90s ≈ 117s meet it. The laptop (8c/16t,
OCR 2 workers, LaMa intra 4, NVENC intermediate+final, GPU ASR) should
be materially faster, but that is an estimate, not evidence.

Budget arithmetic also cannot meet the target at the top end:
`jobs._stage_budgets(300)` gives `ocr_background=330s` > `total=300s`,
and render waits until deadline+60s. Budgets are guardrails, but a
5-minute video needs background ≤ ~240s to leave room for export.

## Inpaint loop breakdown (60s slice, 200–260s, Telea path, timers)

Loop compute ~12s/60s video (0.20×) on this slice; cumulative timers:
`_inpaint_roi` 4.6s (cv2.inpaint 2.3s, `_detail_blend` 1.8s),
`_glyph_components` 3.8s (connectedComponents 3.0s shared),
`_subtitle_presence` 2.8s, `_text_glyph_mask` 1.6s,
`_fragment_cleanup` 1.6s, residual gate 0.75s (1fps).
cv2 threads=2 confirmed optimal (1: same/slower, 4: +50% wall);
output hashes identical at 1/2/4 threads.

## Identical-output patch applied (SPEED_PATCH_identical-output.patch)

1. `_glyph_components` vectorized (was Python loop over components).
2. `_subtitle_presence` hands its 0–70/0–140 strict labellings + gray
   to the final full-res `_presence_at_scale` confirm (was re-labelled).
3. `_fragment_cleanup` seed-count ≤20 precheck + LUT mask.
4. `_detail_blend` caches inv-alpha and inside/ring counts per mask.
5. `_inpaint_roi` caches downscaled segment mask per mask object.
6. Inpaint frame loop precomputes box intervals once (was re-coalescing
   all 81 boxes every frame).

Evidence: A/B on the 60s real slice, 3 interleaved rounds, process CPU
time base 21.63s avg vs patched 19.84s avg (**1.09×, −8.3% loop CPU**),
**all 1204 output frames hash-identical** every round, quality counters
identical. `_inpaint_unit_check` + `_ocr_scan_unit_check` pass.
Wall rounds were swamped by concurrent agents (load 2–8); CPU time is
the reliable figure. Expected full-video saving ~10–15s of loop wall.

LaMa batch 8 vs 4 measured on 8 real plates: output identical
(max abs diff 0) but slower (wall 45.3s vs 42.4s, cpu 65.6s vs 62.1s,
under concurrent load) — batch 4 stays.

Not implemented (statistical, not pixel-identical): detail-blend grain
RNG (`default_rng().standard_normal`, ~1.0ms/call, 282 calls/30s slice
≈2.7% of loop) → `cv2.randn` ~0.1ms, same Gaussian distribution/amp.
Cover/naturalness slice should decide.

## Levers if the laptop still misses (quality trades, in order)

1. **Plate window** (0.31× duration, pure quality purchase): halving
   the 120s/40% cap saves ~60s on a 383s video; smudge returns on
   unplated chunks. First knob to turn, per-duration cap preferable.
2. **Double encode**: inpaint intermediate (cq/crf23) + final export
   re-encode. Merging saves the intermediate encode (~0.1× wall) and a
   generation of quality loss, but breaks cleaned-source cache,
   multi-language reuse and background overlap. Architectural.
3. **OCR sampling 0.8s** and zone-crop 640px already applied; further
   cuts risk short-line coverage (§7).
4. Export default `balanced` (NVENC p3 cq21 / veryfast crf20) is a
   user quality choice; `fast` exists. Not changed.

## Concurrency note

`pipeline.py`/`jobs.py` were being edited by other agents throughout
(pipeline 472638→506982 bytes during this slice; cover agent changed
`_inpaint_roi` to half-res radius-2 and added naturalness counters).
Patch was applied by exact-block replacement with each anchor verified
unique in the then-current file, and the standalone `.patch` is kept
for re-application if a whole-file overwrite clobbers it. Not pushed.
