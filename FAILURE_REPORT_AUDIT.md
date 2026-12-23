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
