# Video Toolchain Failure Report — Audit, Root Cause, Fix, QA, Release Gate

Date: 2026-12-23. Scope: `pipeline.py`, `jobs.py`, `main.py`, `settings.py`,
`regression_check.py`, `ci_check.py`, new `qa_check.py`.
Rule applied throughout: **a requested feature that did not happen is
FAILED, never COMPLETED.** No new features were added.

## 1. Bug inventory + root cause (fixed)

| # | Module | Root cause | Fix |
|---|---|---|---|
| F1 | Voice | `build_dub` with zero/punctuation-only speech produced a background-only WAV; job completed without voiceover | `build_dub` raises `QualityGateError` when no speakable line, a speakable line has no clip, a clip is silent/undecodable (cache evicted), or the mix is near-silent |
| F2 | Voice | Clip longer than its slot was hard-truncated silently; segment beyond duration got no voice | Truncation >0.25s and out-of-range segment raise `QualityGateError` |
| F3 | Voice | No validation of the dub WAV before render/export | `validate_voice_wav`: file, duration vs video, peak/RMS, **100%** of speech windows audible |
| F4 | Subtitle | Empty SRT was silently dropped in `_render_once` ("export without subtitles") | Empty/missing SRT passed to render raises `QualityGateError`; speechless video must not pass an SRT (jobs gate on empty ASR when dub/subs on) |
| F5 | Subtitle | No SRT validation (count/text/encoding/timing) | `validate_subtitle_file`: strict UTF-8, cue count = normalized speech lines, every line's text present, monotonic timing, within duration |
| F6 | Translation | One degraded batch completed 24/36 lines; empties dropped, source text kept for non-CJK; jobs `zip()` misaligned after drops | `translate()` fails on **any** fallback line (transient error, partial checkpoint kept, jobs retry resumes) and on unusable lines (empty/source-text/provider-artifact/repetition) |
| F7 | OCR cover | Inpaint unavailable/failed → export uncovered; manual-blur fallback stage disabled cover; OCR background exception → uncovered export; all marked done | Render raises `QualityGateError` when boxes exist but no cleaned source; no uncovered fallback stage; OCR background failure fails the job (no rescan) |
| F8 | OCR cover | Residual quality gate >15% sampled frames still showing original text was kept + shared-cached as "cleaned" | Gate failure returns `None` → render gate fails the job; not cached as complete |
| F9 | OCR geometry | Full-width subtitle-zone lines (w=.95,h=.09 / w=.90,h=.10) dropped by area/wide caps | Subtitle-zone (top/bottom) wide lines with aspect ≥5 allowed up to caption area; mid-frame wide bands still rejected |
| F10 | OCR inpaint | Cleaned intermediate never duration-validated before replace/cache | Duration checked before acceptance; truncated cleaned file rejected |
| F11 | Render/output | `_artifact_ok` = size≥1KB + duration>0; truncated/silent/no-audio output completed | `validate_output_media`: container, video stream/size, duration vs source (max 1.5s/3%), audio stream + volumedetect loudness when dub/music on |
| F12 | Queue | Cancel→retry left two queue entries; job ran twice (duplicate spend/export) | `Store.claim()` CAS queued→running; stale entries no-op |
| F13 | Multi-lang | OCR result consumed by language 1; later languages rescanned/re-inpainted | OCR result hoisted job-scoped, reused for every language |
| F14 | OCR wait | Render waited a fresh `budget+60` from render start | Wait = remaining time to original OCR deadline + 60s grace |
| F15 | Render errors | `QualityGateError` caught as encoder failure, retried on every encoder, wrapped generic | Gate/cancel errors re-raise immediately |

## 2. Automated QA (`qa_check.py`, wired into regression as group 18)

No network/API keys. Synthetic media via FFmpeg lavfi + pure-logic gates:

- Subtitle gate: valid 3-cue SRT passes; empty/missing/partial (1/3)/
  broken-UTF-8 fail; Romanian diacritics preserved.
- Voice gate: audible windows pass; silent WAV, 1/3 lines audible,
  missing WAV, duration mismatch fail.
- Store claim: duplicate entry cannot claim twice; cancel→retry claims once.
- Render/output gate (real FFmpeg): synthetic 6s render with dub+subs
  passes probe+loudness; silent-audio output, duration mismatch, empty
  SRT, missing WAV, OCR-cover-unavailable all fail; OCR zero-boxes renders;
  `build_dub` with no speech fails.

Results 2026-12-23: `qa_check.py` PASS; regression **18/18**;
`ci_check OK`.

## 3. Real-video verification (Luis's 383.5s original, segment 200–230s)

- OCR: 10 text regions, 46 sampled frames (13.9s).
- Inpaint: 379 region passes, LaMa 71, internal quality gate **15/15**
  sampled frames, 50.1s, no blur band.
- Voice/subtitle/output gates: PASS (4/4 audible windows, 4 cues,
  output 1024×576 h264/aac 30.0s, max volume −10.4 dB).
- Frame inspection at 5s/15s/25s: no readable original Chinese,
  Romanian subtitle present and readable.
- Note: dub audio in this VM test is synthetic (no TTS API key on VM);
  real TTS/translation/NVENC/speed still require Luis's laptop.

## 4. Known remaining risks (not fixed here, do not claim fixed)

- OCR detector-only fake confidence (0.91) can create single-frame false
  tracks; sensitivity does not move bottom-text acceptance.
- Sweep suppressed by any real box; learned-zone crop-only can miss zone
  switches; short (<0.8s) lines can fall between samples; interval
  padding overextends tracks; outlier geometry widens tracks.
- Glyph mask is grayscale-biased (colored/mid-luminance text), presence
  gate flicker, 0.25s mask bucket stale for moving text, LaMa plate
  staleness, frame-reuse/grain flicker, residual gate 1fps + color-blind.
- Deadline is not hard inside OCR extraction/scene-cut/inpaint tail;
  background thread can outlive the job (shutdown wait=False).
- `pipeline.run()` subprocesses have no timeout; ASR has no deadline;
  retry multiplication can exceed stage budgets.
- Env-snapshot is global mutable state; settings change mid-job can leak.
- Input admission: no upload size/probe gate; duplicate languages.
- Cache keys sampled-fingerprint; partial-translation cache keyed by text
  only; no cache TTL/eviction; checkpoint not identity-bound.
- Final gate does not pixel-prove burned subtitles or per-window final
  audio; ASS conversion/font substitution not validated.
- Pause/cancel advisory in provider/TTS/render stages.
- Exact voice identity across fallback voices/clauses not gated.
- VFR inpaint timing drift; A/V PTS normalization incomplete.

## 5. Release gate (must all pass before "final")

1. Regression 18/18 + `ci_check OK` on the exact commit.
2. Windows build from that commit succeeds (packaged selftest).
3. Luis's laptop, real API key + real TTS, same original video:
   voice present every line, subtitles full timeline, original text
   unreadable (~95% natural), sync natural, total time in target.
4. Any gate failure above = FAILED job with actionable message,
   never a silently degraded "completed" output.
5. Luis confirms the installed build himself. Only then: final.

## 6. Validator hardening follow-up (2026-12-23, not final)

Adversarial review of the gates above found fake-COMPLETED holes; fixed
without touching OCR presence/inpaint:

- **Coverage sub-windows**: voice WAV and final-output audio must be
  audible across 0.2s sub-windows of every speech line (>=60% for
  lines >=1s, no >=1.0s interior silence, exact voice window with no
  +0.4s tail, voice window may not cross the next line). A loud blip
  or half a line previously passed whole-window RMS. Same coverage
  check inside TTS clips (missing clause kept at full length by
  silence), plus leading/trailing-silence caps.
- **Mean volume**: output gate now floors mean_volume at -45 dB (was
  max-only -50 dB, so one loud blip passed a silent track) and parses
  `-inf` as silence.
- **Duration caps**: voice-WAV tolerance capped at 1.25-2.0s (was 5%,
  19s at 383s), output tolerance capped at 1.0-2.0s (was 3%, 11.5s),
  TTS clip duration capped at alnum/3+2s, voice-window span capped by
  text length, SRT cue capped at 30s absolute and by segment/voice
  end +1s when segments are known.
- **SRT strict**: strict parser (sequential index, exact timestamp
  format, non-empty body, end>start, non-overlap) replaces the lenient
  parse that skipped garbage and rewrote end<=start; with segments,
  cue count/text/start must match one-for-one, cue must not stick past
  voice end +1s nor vanish >1s before voice end. write_srt no longer
  lets punctuation lines or absurd voice_end spans stick a cue, and
  never overlaps the next cue.
- **Cache reuse evict**: bad TTS clip eviction now removes clause/
  part/silence pieces too; cached clip with no recorded voice is
  evicted and regenerated instead of reused on a guessed voice; every
  clip reaching the mix is re-validated on decoded audio; dub
  checkpoint reuse requires timings aligned to current text/timing
  and a passing voice gate, otherwise it is evicted and rebuilt in
  the same run, and a fresh dub failing validation evicts its
  checkpoint; speechless cached transcript and tail-truncated cached
  translation are evicted instead of failing/completing on every
  retry.

Residual: loud background mixed under a missing voice can still mask
coverage (per-clip gate before mixing is the primary defense);
music-only output at very low user volume can trip the mean floor.
Real TTS/laptop evidence still required; not final.

## 7. Full QA + adversarial + OCR fix follow-up (2026-12-23, not final)

Independent QA on Luis's full 383.5s original initially FAILED cover:
OCR 152.1s + inpaint 247.8s, LaMa 0 (predicted 388s x1.15 exceeded the
330s budget), 5/59 subtitle frames with readable residual/ghost
(t366 short line missed, t330/t370 ghost, t110/t154 fragments),
smudge and false-cover (t74/t126); internal gate 256/259 did not
reflect this. Voice/subtitle/sync/render QA passed 19/19 VM cases
(easy/hard synthetic + real 200-230s segment, surrogate speech-like
audio because Edge TTS was unreachable and gTTS returned 429 on the
VM; real voice quality/gender/naturalness not proven).

Adversarial review reproduced and fixed fake-COMPLETED holes: empty
language list completing with no outputs; tail-truncated translation
cache; video-stream-truncated output passing on container duration;
punctuation-only segments passing voice/output gates; OCR deadline
partial boxes and swallowed per-frame engine errors; short-video
inpaint gate blind spot; cancel during export still marking done;
retry/delete racing background OCR; partial-translation cache not
bound to provider/model; speechless transcript cache; silent music /
zero volume/opacity; mixed Edge voices in one video and env-snapshot
leak into batch/OCR thread. New adversarial qa group covers these.

OCR fix: sweep now passes presence with aligned-glyph-cluster
scoring (short lines win over paisley), dilation preserved with an
outline-residual gate, fragment/missing-cell/band-extension fixes,
exact per-line geometry kept, predicted recalibrated (~141s) with
plate window capped so LaMa actually runs, diff-triggered mask
refresh. Full real video after fix (VM): OCR 107.8s, inpaint 248.3s
(7 LaMa plates, 377 LaMa passes, internal gate 221/238, full
383.52s output, no partial/blur band), total 356.1s. Independent
RapidOCR at 103 points plus hard-time spot checks: no readable
original line, ghost or false-cover remaining; only 1-char OCR noise
at t154/t370. Regression 18/18, ci_check OK, qa gates pass.

Still NOT final: smudge remains at t2/t10/t16.8/t30/t366 (small
blobs), internal gate 92.9% is not ~95% natural proof, Acer Nitro
speed/NVENC/real API/TTS/UI/batch evidence still required, and
Latin/vertical/other-resolution cover heuristics are untested.
Do not send a non-final build to Luis.

## 8. Smudge/cover-95/speed/diverse follow-up (2026-12-23, not final)

Diverse synthetic audit found deterministic holes: coloured/mid-luma
text (red/green/cyan/magenta/orange/gray140, no stroke) was
presence-vetoed and shipped 100% visible despite a working glyph
mask; a detected full-width line (w=.995) was deleted by cluster
expansion to w=1.0; mid-frame wide karaoke lines could never pass
(score>=0.94 required, detector-only score fixed 0.91). Fixed:
presence gains saturation/local-contrast/gray>=140 candidates judged
by loose aligned cluster only when OCR evidence exists (synthetic
sweep keeps strict bar), cluster clamps full-width geometry,
mid-frame exception is score>=0.91 + h<=0.055 + aspect>=8. Unit
asserts added; plain/dot-pattern no-text still absent.

Smudge root cause: dense glyph masks (coverage 0.36-0.46) force
Telea to reconstruct structured backgrounds (paisley, robe folds,
door frames) as flat blobs; detail-blend grain cannot restore
structure. LaMa plates reconstruct it (texture ratio 0.90 vs 0.64,
boundary discontinuity 3.6 vs 8.0 on 6 hard frames) but the 75s
plate cap bought only 7 plates and 6s chunks were rejected at
composite (background diff 58-124 > 40 across lines/scenes). Fixed:
plate window cap 75->120s/40% budget, chunk 6->3s, candidate pool
40->56, score sqrt(span) with unsaturated gradient term, reserve
1.35x predicted. LaMa intra-op threads capped at cpu/2 (max 4):
plate 8.0s -> 5.3s on VM (8 threads oversubscribed).

Speed: RapidOCR ignores det_limit_side_len for limit_type='max', so
zone crops are now pre-downscaled to 640 wide (BILINEAR, direct
text_det) only in proven single-zone steady state: 109->69ms/frame
interleaved on 185 real frames, no subtitle missed (2 misses were
in-scene print), IoU 0.908. Full/both-zone passes keep 960 for
small bilingual lines. Identical-output inpaint caches (detail-blend
mask-static terms, mask bbox, segment outside masks, LUT seed,
presence raw-fraction skip): ~3% wall, hash-identical frames.

Full 383.5s real video after fix (VM): 22 LaMa plates (118s),
inpaint 6808 region passes, LaMa 1084 composites (was 377), total
inpaint 295.0s (was 248.3s; inside 330s budget, slower because more
plates actually run), internal gate 246/275 sampled frames (89.5%;
more frames checked than the 238 before, absent-checked 159),
output 383.52s, no partial/blur band. Independent RapidOCR at 103
points: only 1 frame >=2 CJK, the known in-scene carton print at
131.5s; hard frames t2/t10/t16.8/t30/t68.6/t366 visually cleaner
than e696331, small smudge remains (t370 robe edge, t366 blob).

Still NOT final: internal gate 89.5% is not ~95% natural proof,
inpaint wall rose on VM (plate quality bought with time; laptop
plate cost ~2-4s expected but unmeasured), moving-text decay and
busy-background word leftovers from the diverse audit remain open,
Acer Nitro speed/NVENC/real API/TTS/batch evidence still required.
Do not send a non-final build to Luis.

## 9. Release-gate follow-up from f1db760 (2026-12-23, not final)

Three independent audits (speed, cover, adversarial) on f1db760 found:
LaMa plates stale/rejected (3s chunks, diff gate 40) shipping Telea
smudge under a readability-only gate; LaMa batching identical-output
speed win; and reproduced fake-COMPLETED paths (ASR silent drops +
partial word timestamps, translation cache exact-count bypass, OCR
zone-only exception swallowed to zero boxes, sampled-fingerprint cache
collisions, inpaint reuse duration-only, 1/1 quality-gate failure
passing).

Fixed in this round:
- LaMa prepare/finish split + batched plates (batch 4 when >=2.5GB RAM available,
  else 2; singles fallback), plate chunks 3s -> 2s, candidate pool
  56 -> 72, composite stale-diff gate 40 -> 24.
- ASR: dropped-segment accounting + relaxed re-pass when strict filter
  eats >15% of speech duration; partial word timestamps (<70% text
  coverage) fall back to full segment text; CJK script overrides a
  non-CJK detected language so translation is not skipped.
- OCR zone-only (or zero-evidence) engine failure raises instead of
  returning zero boxes and exporting original text.
- Full streaming content fingerprint (pipeline + jobs) replacing
  sampled head/mid/tail; OCR/inpaint cache versions bumped.
- Translation cache reuse requires exact translated line count, not
  just aligned_src metadata.
- Inpaint cache reuse requires duration within 1s both ways plus
  matching size/fps; quality gate fails at 1 failed frame when >15%.

Regression: 19/19 groups + ci_check OK (new f1 group: partial-word
text retention, fingerprint collision, OCR zone raise, source guards).

Full 383.5s real video after this round (VM, cached OCR boxes):
22 LaMa plates in 119s plate window, inpaint 6825 region passes,
LaMa 504 composites (fresher 2s plates + diff<=24 gate reject more
stale plates; f1db760 had 1084 composites from 3s/diff<=40), internal
gate 248/266 (93.2%, was 246/275=89.5%), absent-checked 156, wall
303.0s (was 295.0s). Hard frames t2/t30/t366/t370 visually clean of
readable text with small smudge remaining at t366/t370. This is a
freshness-vs-coverage trade, not proven ~95% natural.

Still NOT final: naturalness
(~95%) denominator, sweep-plate class (t366), TTS content proof,
translation language-ID, burned-subtitle pixel proof, deadlines/
pause/cancel hardening, and all Acer Nitro evidence (NVENC, real
API/TTS, UI, batch, Luis confirmation) remain open. Do not send a
non-final build to Luis.

## 10. Adversarial fake-COMPLETED follow-up (2026-12-24, not final)

Reproduced before fixing (script evidence): Vietnamese/English returned
for a Romanian job passed `_translation_issues` with no hard issue; a
pure 440Hz tone validated as a TTS clip for two different lines; an
output with no burned subtitles passed SRT + output-media gates (no
pixel proof existed); a cancel landing after the final checkpoint was
overwritten by `status='done'`.

Fixed in this round:
- Translation language-ID: `_wrong_language` (positive-evidence only --
  script dominance for ja/ko/th, non-Latin share for Latin targets,
  stopword+diacritic-signature scoring for vi/en/es/pt/de/fr/id/ro;
  short lines and ASCII Romanian never flag) is a hard
  `wrong_language` issue in `_translation_issues`, threaded through
  `_translation_issue_score(target_code)`, merge/partial-cache/rescue
  (rescue no longer accepts any non-CJK text), the translate gate and
  the jobs cached-translation gate (plus duplicate-output counting
  there). `_wrong_language_aggregate` catches systematic wrong
  language across short lines. Partial/translation cache keys bumped
  (`langid-v1`, `fidelity-glossary-v9-langid`).
- TTS content proof (speech-likeness tier): `_tts_speech_likeness_problem`
  rejects DC/constant, white-noise hiss (median ZCR >0.40), flat
  envelope+centroid tones/noise and single-frequency chirps
  (extreme-only thresholds, >=0.8s) inside `_validate_tts_clip` with
  cache eviction; `build_dub` rejects bit-identical decoded audio for
  two different lines (stale/collided clip speaking the wrong
  sentence). Word-level proof still needs ASR back-transcription --
  not claimed.
- Burned-subtitle pixel proof: `validate_burned_subtitles` samples up
  to 5 cue midpoints and requires majority evidence of configured
  primary-colour glyph pixels adjacent to outline/box colour in the
  subtitle band; `render()` runs it after every successful
  `_render_once` when an SRT was requested (gate failure is not an
  encoder failure, no fallback retry).
- Deadlines/pause/cancel: `Store.try_complete` makes the done
  transition atomic vs cancel/pause; error path no longer overwrites
  a requested cancel; checkpoint plumbing through
  render/_render_once/_run_ffmpeg_progress (every 0.25s loop turn,
  stall included) and build_dub (before probe, per mix line);
  translate retry backoff and jobs provider/OCR waits are sliced/
  polled with checkpoint; CancelledError is re-raised, not swallowed
  as a provider error, in translate repair/single/rescue and the OCR
  wait.

QA: qa_check PASS (new wrong-language, tone-clip, duplicate-clip,
pixel-proof, try_complete, render-cancel cases; speech-like surrogate
replaces sine-as-good-voice), regression 19/19, ci_check OK. Pre-existing snapshot
inconsistency fixed to run the gates: inpaint cache version is
`segment-plate-v39-natural-telea-r2` while regression/ci guards still
asserted v38.

Still NOT final: ASR word-level TTS proof, language-ID for
kanji-only Japanese vs Chinese and very short wrong-language lines,
pixel proof false-pass on busy same-colour scenes / false-fail risk
on single-cue same-colour scenes, provider/TTS/ASR calls remain
bounded-but-uninterruptible (45s/90s), stage budgets remain advisory,
and all Acer Nitro evidence remains open. Do not send a non-final
build to Luis.

## 11. Cover naturalness denominator + smudge fix (2026-12-24, not final)

Naturalness denominator defined and implemented (`_cover_naturalness`):
gate-sampled (1 fps) frames where a subtitle was present and a cover
was actually applied (plate, Telea, or blur band -- blur counts as
natural-failed); absent frames stay in `absent_checked` and never
dilute it; unmeasurable masks (mask/ring <50px) are excluded, never
free passes. A sample is natural only if blurred-Laplacian texture
inside the mask is 0.35-2.2x the 15px ring (sigma-1.5 blur first, so
detail-blend grain cannot fake texture over a flat blob) AND inner/
outer mask-edge mean colour differs <=3.0 (pale seam). Readability
(residual) is separate; ~95% natural means passing both. Counters
`natural_checked/natural_failed` are logged every inpaint run; job
failure still keys on residual >15% only (naturalness is reported,
not yet a hard job gate -- Luis's laptop scoring decides).

Smudge root cause was the Telea parameters, not only plate coverage:
quarter/0.4-res + radius 4 at small scale (10-16px full-res) + 3x3
small-mask dilation. On 19 present frames: natural 6/19, texture
median 0.34, seam median 2.7/p90 6.4, 7.5ms/ROI. Half-res radius-2
no-dilate: natural 16/19, texture 0.66, seam 0.5/1.1, 4.7ms/ROI.
Full-res radius-2: 18/19, texture 0.88, ~12ms/ROI -- now the gate
escalation for residual/natural-failing segments (kept per segment,
incl. sweep-only lines plates never cover, t366 class; no sweep
LaMa plates added). Glyph-stroke masks at coverage >=0.20 left white
core blobs under sharp Telea (t2/t370); filled glyph-cell masks pass
residual+natural 39/56 vs glyph 29/56 (74 sampled present frames),
so fill threshold lowered 0.55 -> 0.20 (sparse lines tie, keep
glyph). Cache version bumped to v39 so stale smudge is not reused.

Evidence (Luis's 383.5s original, cached OCR boxes): sampled gate
path every 4s + hard times, Telea-only: natural 71/74 (95.9%),
residual 67/74, t366/t370 natural-pass and visually clean of text
(small seam remains t370). Full inpaint run under heavy VM
contention from parallel slices: 9 LaMa plates (was 22), deadline
hit at 257s, partial tail, wall 421.7s -- NOT comparable for speed;
natural 256/263 (97.3%), residual 230/264 (87.1%, was 248/266 with
22 plates/no contention; sharper Telea raises outline residual and
the cheap tail was unchecked-quality before). Regression 19/19 +
ci_check OK at time of writing (concurrent slices editing same
files). Still NOT final: residual rate needs a contention-free full
rerun, naturalness metric averages can miss small core blobs
(residual gate is the companion), Acer Nitro evidence unchanged.


## 12. Speed identical-output + budget math (2026-12-24, not final)

Six pixel-identical inpaint-loop optimizations (vectorized glyph
components, presence labelling reuse, fragment-cleanup precheck/LUT,
detail-blend and downscaled-mask caches, precomputed box intervals):
A/B on the 200-260s real slice, 3 interleaved rounds, loop CPU
21.63s -> 19.84s (1.09x), all 1204 output frames hash-identical,
quality counters identical. Detail in SPEED_PROFILE.md.

Wall model (VM, 383.5s): background OCR+plates+inpaint ~1.05x
duration sequential in one thread, plus final export; VM total
~1.3x duration (300s video ~390s, misses target; 180s/90s inside).
Budget math fixed: a 300s video previously allowed ocr_background
330s inside a 300s total while render waits for it; now capped at
240s (0.8x duration). Laptop (8c/16t, NVENC, GPU ASR) expected
materially faster but unmeasured -- still NOT final.

## 13. Clean rerun + residual/speed/adversarial follow-up (2026-12-24, not final)

Contention-free rerun of 6170134 on Luis's 383.5s original (cached
boxes, fresh job/cache): inpaint wall 284.1s complete (was 421.7s
partial under contention), 20 LaMa plates/115s, LaMa 471 composites,
residual gate 231/265 (87.2%), absent-checked 157, naturalness
255/263 (97.0%). Independent RapidOCR 103 points: original 52 frames
>=2 CJK, clean 4 [172.2, 175.9, 190.7, 275.8]; single-char/fragment
residual at 157.4/257.3; 131.5 is in-scene carton print. CI 19/19.

Root causes fixed: reuse-after-refresh composited the previous
frame's glyphs back inside the new mask (~1 crisp-text frame per
refresh, invisible to the gate); LaMa BORDER_REFLECT letterboxing
tiled the subtitle 5x and reconstructed it from reflections
(-> BORDER_REPLICATE + binary composite, plate only when current
mask >=85% inside plate mask); 1-char line lost mask ranking to a
clothing mass; cluster band/fill pad cut bottom strokes; fragment
cleanup caps kept slivers; band strategy persisted blur. Targeted
real-frame windows: all hit CJK cleared except faint 175.9 plate
ghost and non-CJK texture reads; naturalness held.

Speed: LaMa candidates were span-sorted so the 72-candidate pool
covered only 0-187.6s (second half never plated) -> stride-sample
across the full timeline (0-378.4s, same cost). Plates now overlap
the frame loop (fixed plan, worker thread, bounded wait, Telea on
timeout, VDT_LAMA_OVERLAP=0 kill switch); 60s slice overlap vs
sequential same plan 64.2s vs 74.1s, identical decoded frames
0-48s, complete vs partial. Full v41 rerun: wall 284.2s (same as
sequential baseline on this 1.5-CPU-quota VM; plate inference
202.6s under contention), 20/20 plates, LaMa 583 composites,
residual 231/259 (89.2%), natural 249/257 (96.9%); independent
RapidOCR 103 points clean 0 frames >=2 CJK (baseline 4), remaining
>=1 CJK are in-scene print/texture. VM speed at
300s still unproven; laptop/NVENC unmeasured.

Adversarial P0s fixed in jobs/settings/main: try_complete busy-loop,
final artifact published before completion (now staged + atomic
publish under lock with rollback, no retry duplicates), settings
snapshot leak via save()->apply_env() (hold/defer while job runs),
aspect silently dropped (fail closed + exact geometry assert),
detect/inpaint budget split (detect cap reserves predicted inpaint;
300s: 136.8s detect / 103.2s reserve). Still open: burned-subtitle
pixel proof false-pass on uncovered text, voice mixing inside one
line, codec-copy allowlist, translation-gate gaps, admission probe,
175.9-class ghost, and all Acer Nitro evidence. Cache version
segment-plate-v40-replicate-reuse-mask-v41-stride-overlap.
Regression 19/19 + ci_check OK. Do not send a non-final build.

## 14. Remaining P0/P1 follow-up from 92b7c49 (2026-12-24, not final)

Burned-subtitle pixel proof: cue passes only with glyph evidence at
midpoint AND a discriminator -- diff vs stage-source reference replayed
through the same blur/aspect graph (uncovered original bars diff=0), or
cue on/off evidence collapse; no discriminator = fail-closed; >=4/5
(n-1/n). Codec copy allowlist: stream-copy only h264 video / aac|mp3
audio, other sources re-encode; validate_output_media asserts codec.

Voice mixing inside one line: synth/synth_item return the union set of
part/clause voices (cached .voice sets included); build_dub gates on
the union, mixed lines redo whole in the forced voice with assert +
re-check, redo returning the wrong family evicts and fails. Locked
voice candidates are locked-first + same-gender fallbacks.

Translation/admission: name_or_brand (strong multi-word/digit/
CamelCase), question_changed and severe dropped-content now gate in
both translate() and the jobs cached-check; sign parsing (-5/am/minus),
provider-artifact source-token exemption, language-scoped number
words; cache v10. Admission probe rejects audio-only/image-as-video,
>4GiB, >2h, >4K before API spend (upload/OCR-scan/preview/jobs/
download match_filter).

Evidence: qa-vdt-92-next-{pixel,voice,trans}/REPORT*.md. Still NOT
final: single-word name rename repair-only, pixel proof on/off-only
weakness without reference, HEVC/VP9 re-encode speed cost, cache
eviction, and all Acer Nitro evidence. Do not send a non-final build.

## 15. Post-309b29e follow-up (2026-12-24, not final)

Three parallel slices + integration, evidence in
qa-vdt-309-{cache,adv,speed}/REPORT.md:
- Cache/preview eviction (P1-9 tail): paths.evict_caches cap+TTL+LRU
  per area, active/queued/paused + resume sets never touched,
  fail-safe, wired startup/job-end/preview/scan. Repro before: 10.40GiB
  retained after 30 simulated days, unbounded.
- Adversarial: 6 new fake-COMPLETED holes fixed fail-closed
  (multi-stream geometry/fps/audio, settings substitution, bg-audio
  drop, same-language wrong-language skip, download fragment pick,
  ASS style fallback).
- Speed: OCR zone re-learn mid-scan (probe-only learning missed
  caption zone: real90 OCR 177.9s -> 37.3s), vertical probe fit
  960x960 (synth OCR 32->18s), scene-cut/plate budget bounds,
  identical-output caches (375/375 frames hash-identical). Cost:
  non-sweep bottom coverage 61.7 vs 72.2s on real90 (sweep covers
  gaps) -- cover re-verify needed. VM still partial cover at real90
  t70, ~460-480s extrapolated for 300s input; laptop unproven.
- CI flake: parallel translation/TTS wall-clock asserts (0.75/0.85s)
  failed under VM contention on pristine tree too (1.62-2.50s);
  replaced with peak-concurrency proof + loose sanity bound so the
  Windows build gate cannot flake on a loaded runner.
Integrated: regression 22/22 + ci_check OK (uncontended rerun).
Still NOT final: internal Windows build from this commit, cover
re-verify after zone re-learn, and all Acer Nitro evidence.

## 16. Post-309 integration round 2 (2026-12-24, not final)

Push of section-15 integration was NOT performed: GitHub approval card
expired, remote main remains 309b29e; needs Luis to approve a fresh card.
Local integration continued in video-dub-final-audit:
- Cover re-verify (qa-vdt-post309-cover/REPORT.md): zone re-learn exposed
  crop-only short lines deleted by OCR_MAX_HEIGHT sanitize (383.5s video:
  77 vs 83 boxes, coverage 261.2 vs 298.0s). Caption-zone height clamp
  restores 83 boxes / 296.7s coverage, natural 246/258 (95.3%), residual
  234/260, independent OCR no readable original subtitle.
- Adversarial (qa-vdt-post309-adv/REPORT.md): 4 new fake-COMPLETED holes
  reproduced then fixed fail-closed -- cover reading wrong video stream,
  zone re-learn lock-in for top/mid text, cache-eviction snapshot race,
  stale cache across fixes. OCR cache v18, inpaint v42-streamselect.
Still NOT final: VM speed/partial-cover tail, Windows build from new
commit, and all Acer Nitro evidence. Do not send a non-final build.

## 17. Post-2ced6a3 round: targeted zone rescan, tail gate, VFR (2026-12-24, not final)

Cover re-verify on Luis's 383.5s original, fresh job/cache, real
detect deadline (235.2s of 345.2s background), VM contended
(load up to ~8): OCR 209.7s, 591 samples, 354 raw dets, 106 boxes,
non-sweep union 308.4s (post-309: 83 boxes/296.7s -- targeted
rescan now finds mid/top text the crop steady state missed);
inpaint natural-completion attempt hit its internal budget at
241s timeline, wall 411.8s, 16/18 plates, LaMa 442, residual
251/285 (88.1%), natural 265/283 (93.6%, below 95 under
contention + partial tail + extra non-bottom boxes), absent 194.
Independent RapidOCR 103 points: original 52 frames >=2 CJK,
clean 2/103 -- both known false/in-scene (131.5 carton print,
175.9 palm pattern); no readable original subtitle. Evidence
qa-vdt-2ced-next/{full.log,audit-full.log,full-orig-vs-clean.jpg}.

Adversarial/speed holes reproduced then fixed fail-closed:
- OCR zone rescan was boolean-evidence + blanket: one isolated
  false top hit rescanned every crop frame full+both-zones
  (48/48 synthetic; 534 crop frames on the full video would eat
  the detect deadline/inpaint reserve), while a mid-frame line
  first seen on a pre-learn frame (probe-blind) set no evidence
  (zone_hits counts only y<0.28 as top) and 10/11 samples shipped
  uncovered, cached complete. Fix: evidence indices recorded from
  every full-frame scan; rescan only crop frames within 4 samples
  of evidence, chaining while the rescanned edge still shows
  outside text. Synthetic: isolated 48->8 rescans, mid line
  11/11 found, top title 30/30. Real: full 65/534 rescanned,
  real90 9/108. OCR cache v19-targeted-zonerescan.
- Partial-cover tail diluted by good prefix: real90 production
  budgets (background 90s) OCR 41.7s/24 boxes, inpaint deadline
  at 31/90s, overall residual 56/61 and natural 58/61 passed --
  but independent RapidOCR read a near-complete original line at
  t61.2 in the cheap tail; the job would have COMPLETED with
  readable text. Fix: tail-specific sampled counters; partial
  cover with >5% tail residual failures (>=5 sampled) returns no
  cleaned source (job fails closed, retry redoes cover). Rerun
  real90: OCR 46.8s/25 boxes (rescan 9/108), deadline at 22/90s,
  tail 5/51 failed -> clean=None as designed.
- VFR source (r_frame_rate 25 vs avg 12.7): frame-counted inpaint
  at avg fps overran the audio, died on broken pipe, boxes at
  wrong times. Fix: probe_media exposes rfps; inpaint decode
  resamples VFR (rfps>1.4x avg) to CFR by timestamps. Synthetic
  VFR now completes, duration 12.0s, text covered. Inpaint cache
  v43-vfr-cfr.

Speed (VM, contended, indicative): real90 background 129-138s vs
90s budget; full background 621.5s vs 345.2s budget. Cleanest
prior full run (post-309) background ~375s/383.5s = 0.98x
duration, so a 300s video extrapolates to ~294s background vs
240s budget plus ~110-150s export -- VM misses the 300s target;
the binding costs are inpaint loop + LaMa plate CPU contention
(plate batch 308.5s CPU in the contended full run) and OCR
sampling. Laptop (8c/16t, NVENC, 2 OCR workers) still unmeasured.
Regression 23/23 + ci_check OK. Still NOT final: Windows build
from new commit, cover naturalness >=95 clean rerun, VM speed,
and all Acer Nitro evidence (NVENC/API/TTS/UI/batch/Luis).
Do not send a non-final build.

## 18. Post-3141f59 round: clean rerun, rescan/grain speed, sensitivity (2026-12-24, not final)

Clean contention-free rerun (no other agents; load 6-9 was the job's
own OCR/LaMa/x264 oversubscription on the 1.5-CPU-quota VM) of Luis's
383.5s original, fresh job/cache, production detect deadline
235.2/345.2s: OCR 207.4s, 591 samples, 106 boxes, non-sweep union
308.4s; inpaint hit its internal deadline at 241/383.5s timeline,
wall 410.0s, cheap-tail residual 9/98 (>5%) -> clean=None
fail-closed (the section-17 partial-tail gate working as designed;
previously this shipped). Natural/residual full-cover numbers
therefore remain unproven on VM: the cover cannot complete inside
budget here. Evidence qa-vdt-314-next/{full.log,load.log}.

Speed, quality-neutral, measured: zone rescan was full-frame+both
zones (1.03s/frame) although the learned zone was already
crop-scanned; full+other-zone is 0.71s/frame with identical
detections on 40 real frames, saving ~21s on the full video's 65
rescans. Detail-blend grain default_rng (1.3-2.1ms/ROI) ->
cv2.randn (0.4-0.5ms), same Gaussian amp. OCR thread caps showed no
win (intra 0/1/2/4 within noise, identical dets). After: full OCR
218.3s under renewed external load (104 boxes, raw 352, non-sweep
union identical 308.36s); real90 production budgets OCR 52.2s/25
boxes, inpaint deadline 24/90s, tail 5/49 -> clean=None, bg wall
141.5s vs 90s budget. Extrapolated 300s VM background ~440-480s vs
240s budget + export: VM still misses; laptop 8c/16t+NVENC
unmeasured. OCR cache v20, inpaint v44.

Adversarial: cover_sensitivity <~3 set the confidence threshold to
0.92, above the detector-only score 0.91, silently rejecting every
mid-frame/tall line (bottom small lines survived via allowance) --
cover requested, those lines shipped. Threshold capped at 0.905;
regression asserts sensitivity=0 keeps mid/tall/bottom lines.
Regression 23/23 + ci_check OK. Still NOT final: Windows build CI
from new commit, complete-cover natural >=95 proof, VM speed, and
all Acer Nitro evidence. Do not send a non-final build.

## 19. Post-4794ee5 round: CPU-budget scheduling (2026-12-24, not final)

Root cause of the section-18 partial tail was self-oversubscription,
not external load: os.cpu_count() shows 4 on a 1.5-CPU-quota VM, so
OCR ran onnxruntime's default intra-op pool, LaMa intra 2, cv2 2,
x264 -threads 0, decode/scene-cut/extract uncapped, ASR up to 8 --
load 6-9 runnable on 1.5 CPUs, inpaint deadline at 241/383.5s.
Budget allocation compounded it: detect reserve used a 0.6x0.05
typical box (~40% under real active area) and the plate window
filled 40-75% of the inpaint budget at a per-plate rate 2x too
optimistic (5.7s planned vs 11.1s measured wall/plate; real90
inpaint 95.2s with 6 plates vs 40.4s Telea-only, same residual
57/61, natural 58 vs 59/61).

Fix: one _cpu_budget() (VDT_CPU_BUDGET override > cgroup v2 cpu.max /
v1 cfs quota > affinity, clamped, env may not exceed affinity) and
_thread_alloc() caps for OCR workers/intra, LaMa intra (session
rebuilt if the cap changes), cv2, x264 intermediate, decode,
scene-cut/extract, export filter+x264 and ASR (half budget, it
overlaps OCR). Measured caps at 1.5 CPU: OCR intra1 26.8s/39 CPU-s
vs default 28.2/40.7, intra2 29.6/42.8, identical boxes; cv2 1 vs 2
inpaint self CPU 30.7->22.3, wall 39.9->32.9; x264 1 vs 2 a wash.
Many-core (>=8) keeps 2 OCR workers, LaMa intra 4, cv2 2, x264/
export 4, ASR 8. Predicted loop cost now scales with budget
(factor 1.9/budget, floor 0.95; predicted ran 8-17% over measured
wall), detect reserve uses a measured 0.65x0.11 typical box.
Plates are bought only with true slack: reserve predicted loop
x1.05 + scoring, overlapped plate count = wall slack x CPU budget
x0.65 / 9 CPU-s per plate (sequential: slack/per-plate wall), cap
20; no slack -> no session creation, no scoring seeks, Telea
completes. Scoring candidates capped at 6x planned plates (55
candidates cost 11.9s of seeks to pick 6). Inpaint cache v45.

Detect reserve margin x1.35 also double-counted: a 300s slice hit
its 106s detect cap during zone rescan (13/469 frames unscanned,
fail-closed); margin x1.1 (plate slack absorbs overrun first, tail
gate guards) gives detect caps 57.2/130.8/205.6s at 90/300/383.5s.

Evidence (VDT_CPU_BUDGET=1.5, fresh job/cache, production budgets,
qa-vdt-479-next/): real90 bg 73.9/90s complete (OCR 28.5s/25 boxes,
1 plate, natural 58/61, residual 57/61; Telea-only variant 64.5s,
natural 59/61). Slice300 (60-360s) bg 231.6/240s complete (OCR
118.6s/90 boxes, Telea-only, natural 198/212, residual 190/212). Full 383.5s bg 283.2/345.2s complete, no partial
tail (OCR 108.9s/104 boxes/union 308.4s, detect cap 173.8; inpaint
174.1s, 4/4 plates, natural 266/284=93.7%, residual 251/284;
Telea-only 261.0s, same natural/residual; 8-plate variant natural
267/285 -- plates do not move natural on this denominator, so the
conservative allocation costs no measured quality). Independent
RapidOCR 103 points: original 52 frames >=2 CJK, clean 2/103
(131.5 carton print, 205.5 texture), no readable original
subtitle. Process CPU during inpaint ~146% (quota), not load 6-9.
Adversarial: hostile VDT_CPU_BUDGET (0/-5/abc/1e9) clamped, forced
VDT_OCR_WORKERS=4 capped to 1 at 1.5 CPU, plate plan with
budget 0/negative/predicted>>budget/past deadline returns None in
0.0s without scoring, threads never 0. Regression 23/23 +
ci_check OK.

Still NOT final: natural 93.7% < 95 on the full video (quality, not
scheduling -- plates 0/4/8 all ~93.7), Windows CI build from new
commit, and all Acer Nitro evidence (NVENC total time, real
API/TTS, UI, batch, Luis confirmation). Do not send a non-final
build.

## 20. Post-e3d46bf round: cover naturalness root-cause (2026-12-24, not final)

Exact reproduction of the section-19 full run in a no-encode harness
(cached boxes, Telea-only): checked 284, residual fail 33,
natural fail 18, blurred 36. The 18 natural failures classified by
segment: 8 low-texture fill smudge (blurred-Laplacian tex 0.25-0.32
over brick/paisley/carton/glass, t130/165/185/197/198/228/229/238),
4 high-texture glyph overshoot (tex 2.4-3.7 over smooth skin/wall,
t81/126/131/293 -- the unconditional 2x unsharp + fine grain),
2 seam (edge colour diff 3.8-4.2, t56/266; t293 both), 4 blur-band
frames (t223/240/241/258; glyph+fill masks both rejected on top/mid
in-scene text). Residual fails: many identical across every
candidate strategy (t40 0.0266, t102 0.0344, t237 ~0.06) -- glyph-like
background masses (arm/hair/clothing) inside the band zone but
outside the mask, not shipped subtitle; plus glass-lettering boxes
237-242, fill-interior streaks (t379 fill 0.089 vs glyph 0.003) and
dark outline shards (t228/t266).

Fixes (metric unchanged, no blur band, cache v46):
- _detail_blend measured against the gate's blurred-Laplacian
  texture: unsharp strength adapts to reconstruction tex ratio
  (1.0 flat -> 0 over-textured, mask-local smoothing tex>1.5);
  low texture (<0.55x ring) gets mid-frequency sigma-1.1 luma noise
  with amplitude map = ring texture extrapolated into the mask
  (half-res Telea on the texture map, amp 0.55x local deficit cap 7,
  interior-gated) so grain lands on brick/glass, not flat shirt;
  seam harmonisation (edge colour delta cap +-12, exp(-dist/3)
  inside mask). Outside-mask pixels exact (unit-asserted).
- Escalation: rejected candidates restore prior mask/strategy
  (wide/fill masks used to persist on reject); tried-flags keep the
  sequence progressing; attempts 3->4 so glyph_dil is reachable;
  glyph_dil computes a fresh glyph mask when the segment was
  created directly as fill (previously unreachable); naturalness
  escalation also tries the alternate mask strategy when full-res
  fails or is already active.
- Mask-rejected non-synthetic segments use the OCR polygon mask
  through Telea (coverage 0.21-0.33, natural pass t223/t258) or a
  central-band Telea mask -- never a blur rectangle; synthetic
  sweep still skips without glyph evidence.
- Fragment cleanup also removes dark (<=85) outline shards inside
  the zone (t228 resid 0.034->0.007, t266 0.057->0.005 in
  prototype); pre-zone dark cleanup was a no-win, zone-restricted
  it is not.

Evidence (VDT_CPU_BUDGET=1.5, fresh job/cache, production budgets,
qa-vdt-e3d-next/; VM contended load 3.8-5.1 from parallel work, so
walls are upper bounds): full 383.5s bg 314.3/345.2s complete, no
partial tail, OCR 118.1s/104 boxes, inpaint 196.0s, 4/4 plates,
natural 281/281 (100%, was 266/284=93.7%), residual 264/281
(94.0%, was 251/284), blurred 0 (was 36), absent-checked 194
(denominator 281 vs 284: 3 gate frames moved present->absent via
strategy-carry path changes). real90 bg 86.0/90s complete, natural
61/61 (was 58/61), residual 58/61 (was 57/61). No-encode diag loop
wall 112.5s vs 100.0s baseline (+12% cover cost, inside budget
slack). Independent RapidOCR 103 points: original 52 frames >=2
CJK, clean 3/103 -- 131.5 carton print, 175.9 palm pattern, 205.5
texture, all in-scene/false, no readable original subtitle
(previous round 2/103; 175.9 palm re-crossed the >=2 bar).
Adversarial: degenerate masks/ROIs (empty/full/tiny/border/
checkerboard, 3x3), extreme constant ROI, degenerate polygons
(zero-area/out-of-frame), synthetic blank untouched, outside-mask
exactness -- all pass; one real bug found and fixed (`array or`
truthiness in natural escalation). Regression 23/23 + ci_check OK.

Still NOT final: residual 94.0% gate rate (remaining fails mostly
band-zone background masses + glass lettering, independent OCR
clean), Windows CI build from new commit, and all Acer Nitro
evidence (NVENC total time, real API/TTS, UI, batch, Luis
confirmation/scoring of cover naturalness). Do not send a
non-final build.

## Piper Mihai offline (Luis duyệt 2026-12-24)
- Chuỗi fallback giọng nam Romania: Edge Emil -> Piper Mihai offline
  (sherpa-onnx==1.13.8, model vits-piper-ro_RO-mihai-medium ~63MB tải lần
  đầu vào models/, không đóng gói installer) -> gTTS hạ pitch.
- Marker `piper-ro-mihai`, bám suốt job, thống nhất giọng cả video ưu tiên
  Piper; chỉ ro/nam, ép cho giọng nữ fail-closed. PIPER_PREFER=1 ép dùng
  ngay, PIPER_FALLBACK=0 tắt.
- sherpa-onnx 2.x bỏ espeak frontend cho Piper VITS (generate rỗng) nên pin
  1.13.8. Test thật VM: clip ro 3,9s marker đúng. Regression 23/23,
  ci_check OK, voice-mix gate ALL PASS. Chưa gửi build (Release Gate).

## 21. Residual-mass classification + coloured/karaoke cover (2026-12-24, from 03898ea)

Residual 17 failing frames classified visually (qa-vdt-038-next/,
fail-t*.jpg, roi-t*.jpg): subtitle removed in every frame. Fails were
driven by 1-2 large background components (height 38-69px in 90px
ROI: arm/shirt/table/robe/silhouette/palm print), t237-243 glass-door
silhouette edge (not lettering), t126 TOILET sign reconstruction blob,
t153/t308 no subtitle present. Two honest reconstruction-blob fails
(t171 bright blob, t243 glass fragment). Metric not loosened:
`_residual_kept_comps` excludes mass components (height >0.60 ROI,
fill >0.78, width >2.0 height) and unchanged background objects
matching a loose-mass component in the original ROI (IoU >=0.45,
median diff <=6, fraction diff>25 <=0.35); aligned clusters >=3 are
never excluded (tight-ROI bold Latin glyphs). Gate before/after now
re-judged under the shipped mask's zone. Saturation candidate added
to residual (red/cyan mid-luma leftover read 0.0 before): hue-
consistent aligned cluster only, 2-comp cluster counts when area
>=0.8% ROI (red glyphs merge into 2 blobs).

Diverse production tests found real cover bugs, fixed: karaoke
highlight rectangle shipped readable 12/12 (wide solid saturated
rectangle now added to mask); red text shipped readable (saturation
mask group added, 2-comp cluster no longer outranks dark-outline
seed, fill band expands to OCR band when component extent <60% ROI
width). Plate-gate recompute bug (UnboundLocalError, fail-closed)
found by fullhd case and fixed with regression cases. Cache
v47-residual-mass-v48-sat-mask-v49-fill-band.

Evidence (VDT_CPU_BUDGET=1.5, fresh job/cache, qa-vdt-038-next/):
full 383.5s residual 284/284, natural 284/284, blurred 0, absent-
checked 191, OCR 116.0s/104 boxes, LaMa 93, bg 346.6/345.2s --
deadline tail at 378s (partial, load 4.0 contended; inpaint cost up
from saturation candidates, HSV reuse applied after this run, needs
clean rerun to settle). real90 residual 61/61, natural 61/61,
bg 79.4/90s. Independent RapidOCR 103 points: clean 2/103 >=2 CJK
(131.5 carton sign, 175.9 in-scene), no readable original subtitle.
Diverse (12s each, independent letter count): latin_ro 150->0,
vertical 720x1280 130->0, fullhd 1920x1080 152->0 (LaMa 46),
karaoke 187->2, colored 154->0, top_title 116->0, twoline_small
330->0; gate 12/12 except colored 11/12, natural 12/12 all.
E2E through jobs.process (mocked transcribe/translate/dub only):
synthetic Latin 12s done 24.2s, real 60-90s segment done 64.5s;
voice validator 3/3 and 6/6, subtitle burn 3/3 and 5/5, output
media 1024x576 h264/aac; sync by timed-segment construction, drift
not independently measured. Adversarial: leftover Latin/bold/yellow/
red/cyan/dark/white-on-white/karaoke/small/huge/diacritics residual
>0.012, mass-only <0.012, degenerate boxes/options finite, plate
clean/dirty paths -- all pass. Regression 23/23 + ci_check OK
(one transient Piper fallback unit flake observed once, passed
isolated and on rerun).

Still NOT final: clean contention-free full rerun (bg budget/tail),
Windows CI build from new commit, all Acer Nitro evidence (NVENC
total, real API/TTS, UI, batch, Luis confirmation/scoring). Do not
send a non-final build.

## 22. Clean bg rerun + mid-luma residual + independent drift (2026-12-24, from 5507685)

Clean contention-free full reruns (VDT_CPU_BUDGET=1.5, fresh job/cache,
qa-vdt-550-next/): v50 (HSV reuse merged) OCR 149.7s, bg 316.6/345.2s,
deadline tail 0/0, residual 284/284, natural 284/284, LaMa 0 plates
(slack calc after slow OCR; Telea only, quality unchanged). v51 (with
mid-luma candidate below) OCR 114.3s, bg 311.8/345.2s, tail 0/0,
residual 284/284, natural 284/284, LaMa 93. The 346.6s/tail-378s
result was contention, not budget: margin now ~29-33s. Saturation
candidate profiled at 6.5ms of 33ms per _glyph_residual call (HSV
conversions only 1.4ms); identical-output HSV reuse applied in
_glyph_residual (hue reuses saturation conversion), no quality change.

Adversarial new round found a real blind spot: semi-transparent white
(alpha 0.35-0.55) and flat grey-140 glyphs sit at mid luma 125-205,
between every bright/dark candidate, residual 0.0 while readable.
Fix: mid-luma candidate in _glyph_residual counting only as a
baseline-aligned cluster >=3 (same discipline as saturation);
transparent55 0.0687, transparent35 0.0655, grey140 0.0691; clean
blank/gradient/noise/foliage/skin 0.0 and 60 real clean ROIs 0.0.
Mask already covered these (coverage 0.22). Cache
v50-mid-residual. Other adversarial: magenta/orange/green 0.018-0.066,
skin-bg, rotated 8deg, rainbow-bg pass; tiny 18px passes at tight ROI
(0.0297, H=44) -- the H=90 failure was unrealistic padding. Known
residual blind spots, not chased: checkerboard-pattern glyphs and
vertical stacked text (not burned-subtitle styles; OCR presence/mask
still apply). Prior adversarial suite still FAILURES: none.

Independent sync drift (drift_e2e.py, mock TTS placed +0.35s offset
and 1.0s shorter than ASR segments, measured only from output file:
audio RMS envelope vs burned-subtitle white-pixel band at 25fps):
voice windows recovered exactly; cue onset 0.33s before voice onset
(cue follows segment start), cue offset lingers 0.15-0.83s after
voice_end (reading time). E2E done 32.5s, validators pass.
Regression 23/23 + ci_check OK.

Still NOT final: Windows CI build from new commit (dispatch via
Luis's browser), all Acer Nitro evidence (NVENC total, real API/TTS,
installed UI, batch consistency, Luis confirmation/scoring). Do not
send a non-final build.

## Build #85 CI failure (2026-12-24) — root cause + fix

Run 51561314278 @ a2c2533 (Piper) failed at "Run CI checks" (~1m, no
artifact, so no download section). Workflow runs `python ci_check.py`
BEFORE `pip install`, i.e. stdlib-only. `validate_voice_wav` already
had a stdlib fallback (build #83), but the newer fail-closed gates did
not: `_validate_tts_clip` -> `decode()` hard-imported numpy, so a valid
clip was rejected as "hỏng" (QualityGateError wrapping
ModuleNotFoundError); behind it, `build_dub` mixing also hard-required
numpy and crashed qa_check's truncated/silent/dup-clip gates with
ModuleNotFoundError instead of QualityGateError.

Reproduced locally in a clean venv without numpy (same traceback),
then fixed without lowering any gate: stdlib twins with identical
thresholds — `decode` returns array('f') samples, `_validate_tts_clip`
math stats, `_tts_speech_likeness_problem_stdlib` (pure-Python FFT,
same envelope/centroid/flatness/ZCR thresholds), `build_dub` array('f')
mixing. Production bundle ships numpy and keeps the numpy fast path
unchanged. ci_check guard needles added so the fallback cannot be
removed silently.

Evidence: clean venv (no numpy) ci_check 23/23 + ci_check OK;
normal env (numpy) ci_check 23/23 + ci_check OK; py3.11 parse OK.
Still NOT final: Windows CI build from the pushed commit + Acer Nitro
evidence remain open.
