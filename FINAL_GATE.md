# Video Dub Tool — Final Gate Checklist

Updated 2026-12-24. A build is **final only when every gate below passes on
Luis's Acer Nitro laptop** (i7-11800H, 8 GB RAM, RTX 3050 Ti). VM/CI evidence
alone never marks a build final or synced.

## Proven on VM / CI

- [x] Regression suite 23/23 (incl. qa_check quality gate) + `ci_check OK` before packaging.
- [x] Fail-closed quality gate: missing/silent voice, empty/partial subtitles,
      untranslated lines, unavailable OCR cover, silent/truncated output all
      FAIL the job instead of completing degraded (FAILURE_REPORT_AUDIT.md).
- [x] Original-text cover on Luis's real 383.5s video: inpaint 148.8s,
      internal gate 190/190 sampled frames, no blur band, original text
      unreadable; detail-blend texture 0.39x -> 0.93x of surroundings.
- [x] Subtitle/voice sync simulation: cues follow real placed voice_end,
      drift 0.15-0.8s (was up to 2.6s).
- [x] Export speed (VM CPU, libx264, 90s segment): fast 13.9s, balanced 30.4s.
- [x] CPU-budget scheduling: thread caps from real quota (cgroup/
      affinity/env), plates only from true slack; full 383.5s OCR+
      inpaint background 283.2/345.2s and real90 73.9/90s on the
      1.5-CPU VM (was partial tail fail-closed).
- [x] Batch: one settings snapshot + locked voice per language/gender/style;
      deterministic prosody; energetic preset keeps clause rhythm even on
      gTTS redo.
- [x] Stability guards: ASR relaxed retry, gTTS/download/provider timeouts
      and transient retries, corrupt-config backup recovery, checkpoint
      timings guard, atomic render + atomic final copy, empty-SRT guard.
- [x] Local OCR only; no API AI-vision for reading/covering original text.

## Still required before final (laptop evidence)

- [ ] Windows build from current main succeeds in CI (packaged selftest).
- [ ] Installed app UI matches the approved demo; no overlapping controls.
- [ ] Real render with Luis's API key + real TTS: translation faithful,
      voice gender/locale correct, energetic preset natural, subtitle /
      voice / cover synchronized end to end.
- [ ] Total render time on the Acer Nitro (NVENC): 1-5 min video <= 5 min;
      ~90s video toward 2-2.5 min.
- [ ] Cover judged ~95% natural on a real render (no readable original
      text, no visible rectangular blur/smudge) at Luis's own scoring.
      Measurable denominator (2026-12-24): gate-sampled present covered
      frames only (absent excluded), natural = blurred-texture ratio
      0.35-2.2x ring AND mask-edge seam <=3.0, plus residual pass;
      logged as natural X/Y every run. clean full rerun natural 255/263, v41 rerun 249/257,
      residual gate 231/259, independent RapidOCR v41 clean 0/103 >=2 CJK (baseline 4/103);
      post-4794ee5 CPU-budget scheduling round: full cover now
      completes inside VM budget (bg 283.2/345.2s, no partial tail;
      real90 bg 73.9/90s) but natural 266/284=93.7% < 95 and
      residual 251/284, independent clean 2/103 >=2 CJK both
      in-scene/texture, no readable subtitle; plates 0/4/8 all
      ~93.7 natural -- laptop render + Luis scoring decide.
      Post-e3d46bf cover round (audit section 20): detail-blend
      texture/seam measured restore + escalation/polygon/dark-shard
      fixes, metric unchanged: full natural 281/281, residual
      264/281, blurred 0, bg 314.3/345.2s contended; real90
      natural 61/61, bg 86.0/90s; independent clean 3/103 >=2 CJK
      all in-scene/texture, no readable subtitle. VM naturalness
      gate now passes; laptop render + Luis scoring still decide.
      Post-03898ea residual/diverse round (audit section 21):
      residual-mass classification (17 fails = background mass, no
      readable subtitle), saturation residual+mask, karaoke
      highlight and red-text cover fixes: full residual 284/284,
      natural 284/284, blurred 0, independent clean 2/103 >=2 CJK
      in-scene; real90 61/61 both, bg 79.4/90s; diverse Latin/
      vertical/1080p/karaoke/colored/top/twoline letters ->0
      (karaoke 2); e2e synthetic+real30 done with voice/subtitle/
      output validators. Full bg 346.6/345.2s with deadline tail
      under contention -- clean rerun still owed; laptop render +
      Luis scoring still decide.
      Post-5507685 round (audit section 22): clean reruns settle bg
      -- v50 316.6/345.2s and v51 311.8/345.2s, deadline tail 0/0,
      residual+natural 284/284 both; mid-luma residual candidate
      closes semi-transparent/grey glyph blind spot (was 0.0);
      independent drift measured from output: cue onset -0.33s vs
      voice, offset linger 0.15-0.83s. Laptop render + Luis
      scoring still decide.
- [ ] Batch of several videos with one setting, no per-video tuning,
      consistent voice/subtitles across the batch.
- [ ] Luis confirms the installed build himself. Only then: final.
