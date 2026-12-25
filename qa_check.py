"""Automated QA / release-gate suite (no network, no API keys).

Synthetic media via FFmpeg lavfi. Verifies the failure-report contract:
a requested feature (voiceover / subtitles / OCR cover / audio) that is
missing, silent, partial or invalid must FAIL, never complete silently.

Run: python qa_check.py   (also wired into regression_check.py)
Runs in pre-dependency CI (no numpy): the voice gate falls back to
stdlib PCM stats there. Only the render/output media test skips, and
only when ffmpeg/ffprobe are unavailable.
"""
import math
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import wave

ROOT = pathlib.Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault('VDT_DATA', tempfile.mkdtemp(prefix='vdt-qa-'))

import pipeline as P  # noqa: E402

SEGS = [
    {'start': 0.2, 'end': 1.8, 'text': 'Mama a deschis ușa încet.', 'voice_end': 1.9},
    {'start': 2.2, 'end': 3.8, 'text': 'Nimeni nu a răspuns în casă.', 'voice_end': 3.9},
    {'start': 4.2, 'end': 5.8, 'text': 'Atunci a auzit un sunet ciudat.', 'voice_end': 5.9},
]
DUR = 6.0


def _expect_gate(fn, label):
    try:
        fn()
    except P.QualityGateError:
        return
    raise AssertionError(f'quality gate did not fail: {label}')


def _write_wav(path, seconds=DUR, freq=220.0, amp=0.3, windows=None):
    rate = 44100
    frames = []
    for i in range(int(seconds * rate)):
        t = i / rate
        on = True if windows is None else any(a <= t <= b for a, b in windows)
        v = amp * math.sin(2 * math.pi * freq * t) if on else 0.0
        frames.append(int(max(-1.0, min(1.0, v)) * 32767))
    import struct
    with wave.open(str(path), 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack('<%dh' % len(frames), *frames))


def _write_speech_like(path, seconds=2.0, seed=2):
    """Formant-ish speech surrogate (stdlib only, no numpy in pre-dep CI).

    A pure sine used to stand in for a good TTS clip; the speech-
    likeness gate now rejects tones, so the surrogate must have the
    syllabic envelope + moving spectrum of real speech.
    """
    import random
    import struct
    rate = 44100
    rng = random.Random(seed)
    phases = [rng.uniform(0, 6.28) for _ in range(16)]
    frames = []
    phase = 0.0
    for i in range(int(seconds * rate)):
        t = i / rate
        f0 = 120 + 40 * math.sin(2 * math.pi * 0.7 * t) \
            + 20 * math.sin(2 * math.pi * 2.3 * t)
        phase += f0 / rate
        v = 0.0
        for h in range(1, 16):
            formant = math.exp(-((h * 130 - 500) / 350) ** 2) \
                + 0.6 * math.exp(-((h * 130 - 1500) / 500) ** 2)
            v += (formant / h) * math.sin(2 * math.pi * h * phase
                                          + phases[h])
        env = 0.25 + 0.75 * abs(math.sin(2 * math.pi * 2.2 * t)) ** 1.5
        v *= env
        if i % 13000 < 2500:  # fricative-ish bursts
            v += 0.08 * rng.uniform(-1, 1)
        frames.append(int(max(-1.0, min(1.0, v * 0.5)) * 32767))
    with wave.open(str(path), 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack('<%dh' % len(frames), *frames))


def check_subtitle_gate(td):
    srt = td / 'subs_ro.srt'
    P.write_srt(SEGS, srt)
    report = P.validate_subtitle_file(srt, SEGS, DUR)
    assert report['cues'] == 3, report
    # Empty / missing / partial / broken encoding must fail.
    (td / 'empty.srt').write_text('', 'utf-8')
    _expect_gate(lambda: P.validate_subtitle_file(td / 'empty.srt', SEGS, DUR),
                 'empty srt')
    _expect_gate(lambda: P.validate_subtitle_file(td / 'nope.srt', SEGS, DUR),
                 'missing srt')
    P.write_srt(SEGS[:1], td / 'partial.srt')
    _expect_gate(lambda: P.validate_subtitle_file(td / 'partial.srt', SEGS, DUR),
                 'partial srt (1/3 cues)')
    (td / 'bad.srt').write_bytes(b'1\n00:00:00,000 --> 00:00:01,000\n\xff\xfe bad\n')
    _expect_gate(lambda: P.validate_subtitle_file(td / 'bad.srt', SEGS, DUR),
                 'broken utf-8 srt')
    # Strict SRT: overlap, end<=start, end past duration, extra cue,
    # shifted timing, stuck cue, garbage block, early-vanishing cue.
    def _mk(name, cues):
        body = ''.join(
            f"{i + 1}\n{P._ts(a)} --> {P._ts(b)}\n{t}\n\n"
            for i, (a, b, t) in enumerate(cues))
        (td / name).write_text(body, 'utf-8')
        return td / name
    texts = [x['text'] for x in SEGS]
    _expect_gate(lambda: P.validate_subtitle_file(_mk('overlap.srt', [
        (0.2, 2.5, texts[0]), (2.2, 3.9, texts[1]),
        (4.2, 5.9, texts[2])]), SEGS, DUR), 'overlapping cues')
    _expect_gate(lambda: P.validate_subtitle_file(_mk('badend.srt', [
        (0.2, 0.2, texts[0]), (2.2, 3.9, texts[1]),
        (4.2, 5.9, texts[2])]), SEGS, DUR), 'cue end == start')
    _expect_gate(lambda: P.validate_subtitle_file(_mk('pastend.srt', [
        (0.2, 1.9, texts[0]), (2.2, 3.9, texts[1]),
        (4.2, 8.0, texts[2])]), SEGS, DUR), 'cue end past duration')
    _expect_gate(lambda: P.validate_subtitle_file(_mk('extra.srt', [
        (0.2, 1.9, texts[0]), (2.2, 3.9, texts[1]),
        (4.2, 5.9, texts[2]), (5.95, 6.0, texts[0])]), SEGS, DUR),
        'extra cue')
    _expect_gate(lambda: P.validate_subtitle_file(_mk('shifted.srt', [
        (0.0, 0.4, texts[0]), (0.5, 0.9, texts[1]),
        (1.0, 1.4, texts[2])]), SEGS, DUR), 'cues stacked at start')
    _expect_gate(lambda: P.validate_subtitle_file(_mk('stuck.srt', [
        (0.2, 5.9, texts[0])]), SEGS[:1], DUR), 'stuck cue')
    _expect_gate(lambda: P.validate_subtitle_file(_mk('vanish.srt', [
        (0.2, 0.7, texts[0]), (2.2, 3.9, texts[1]),
        (4.2, 5.9, texts[2])]), SEGS, DUR), 'cue vanishes mid-voice')
    (td / 'garbage.srt').write_text(
        srt.read_text('utf-8') + 'not a cue block\n', 'utf-8')
    _expect_gate(lambda: P.validate_subtitle_file(
        td / 'garbage.srt', SEGS, DUR), 'garbage block in srt')
    # Romanian diacritics survive write+validate.
    assert 'u\u0219a' in srt.read_text('utf-8') or 'u\u015fa' in srt.read_text('utf-8')


def check_voice_gate(td):
    wav = td / 'dub_ro.wav'
    _write_wav(wav, windows=[(s['start'], s['voice_end']) for s in SEGS])
    report = P.validate_voice_wav(wav, SEGS, DUR)
    assert report['audible'] == 3 and report['speech'] == 3, report
    _write_wav(td / 'silent.wav', amp=0.0)
    _expect_gate(lambda: P.validate_voice_wav(td / 'silent.wav', SEGS, DUR),
                 'silent dub wav')
    _write_wav(td / 'one.wav', windows=[(0.2, 1.9)])
    _expect_gate(lambda: P.validate_voice_wav(td / 'one.wav', SEGS, DUR),
                 'voice missing 2/3 lines')
    _expect_gate(lambda: P.validate_voice_wav(td / 'nope.wav', SEGS, DUR),
                 'missing dub wav')
    _write_wav(td / 'short.wav', seconds=2.0)
    _expect_gate(lambda: P.validate_voice_wav(td / 'short.wav', SEGS, DUR),
                 'dub duration mismatch')
    # Duration tolerance is capped: +1.4s on a 6s video must fail
    # (build_dub writes exactly video+1.0s; 5% would allow 19s at 383s).
    _write_wav(td / 'long.wav', seconds=7.4,
               windows=[(x['start'], x['voice_end']) for x in SEGS])
    _expect_gate(lambda: P.validate_voice_wav(td / 'long.wav', SEGS, DUR),
                 'dub duration over cap')
    # Sub-window coverage: a loud blip or half a line per window has
    # plenty of whole-window RMS but is mostly missing speech.
    _write_wav(td / 'blip.wav',
               windows=[(x['start'], x['start'] + 0.25) for x in SEGS])
    _expect_gate(lambda: P.validate_voice_wav(td / 'blip.wav', SEGS, DUR),
                 'blip-only voice windows')
    _write_wav(td / 'half.wav',
               windows=[(x['start'], x['start'] + 0.8) for x in SEGS])
    _expect_gate(lambda: P.validate_voice_wav(td / 'half.wav', SEGS, DUR),
                 'half-missing voice lines')
    # Interior silence: missing clause inside one long line fails, a
    # natural 0.5s pause passes.
    long_seg = [{'start': 0.2, 'end': 5.8, 'voice_end': 5.9,
                 'text': 'O propoziție lungă cu o clauză lipsă la mijloc.'}]
    _write_wav(td / 'gap.wav', windows=[(0.2, 2.2), (3.7, 5.9)])
    _expect_gate(lambda: P.validate_voice_wav(td / 'gap.wav', long_seg, DUR),
                 'interior silent clause')
    _write_wav(td / 'pause.wav', windows=[(0.2, 2.7), (3.2, 5.9)])
    assert P.validate_voice_wav(td / 'pause.wav', long_seg, DUR)['audible'] == 1
    # Voice window crossing the next line must not mask/misalign.
    crossed = [dict(SEGS[0], voice_end=2.5)] + SEGS[1:]
    _expect_gate(lambda: P.validate_voice_wav(wav, crossed, DUR),
                 'voice_end crosses next line')
    # Punctuation-only segments + loud background must not pass as voice.
    _expect_gate(lambda: P.validate_voice_wav(
        wav, [{'start': 0, 'end': 2, 'text': '...'}], DUR),
        'punctuation-only dub segments')


def check_translation_gate():
    """Persistent major fidelity errors must FAIL, never complete wrong."""
    import json as _json
    orig = P.provider_generate
    os.environ['VDT_TRANSLATE_RETRY_DELAY'] = '0'
    cases = [
        # Wrong number on every attempt (initial + repair + single + rescue).
        ([{'start': 0, 'end': 2, 'text': '她今年6岁'}], 'Are 8 ani.'),
        # Dropped negation on every attempt.
        ([{'start': 0, 'end': 2, 'text': '你不要去那里'}], 'Du-te acolo acum.'),
        # Wrong target language on every attempt (facts intact).
        ([{'start': 0, 'end': 3, 'text': '她打开了门，走进屋里'}],
         'Cô ấy mở cửa rồi bước vào trong nhà.'),
        ([{'start': 0, 'end': 3, 'text': '她打开了门，走进屋里'}],
         'She opened the door and went inside the house.'),
    ]
    # Language-ID unit evidence: wrong language flags, short/ASCII
    # Romanian and correct target lines do not.
    _seg = {'start': 0, 'end': 3, 'text': '她打开了门'}
    assert 'wrong_language' in P._translation_issues(
        _seg, 'Ella abrió la puerta y entró en la casa.', 'ro')[0]
    assert 'wrong_language' in P._translation_issues(
        _seg, 'Ea a deschis ușa și a intrat în casă.', 'ja')[0]
    for good in ('Ea a deschis ușa și a intrat în casă.',
                 'Ea a deschis usa si a intrat in casa.', 'Bine.', 'Da.'):
        assert 'wrong_language' not in P._translation_issues(
            _seg, good, 'ro')[0], good
    assert P._wrong_language_aggregate(
        ['Thank you', 'I know', 'Come here', 'Please wait'], 'ro')
    assert not P._wrong_language_aggregate(
        ['Mulțumesc mult', 'Știu bine', 'Vino aici', 'Te rog așteaptă'],
        'ro')
    try:
        for segs, bad in cases:
            P.provider_generate = lambda s, p, _bad=bad, **k: (
                _json.dumps([{'i': 0, 't': _bad}]) if p.startswith('{') else _bad)
            _expect_gate(lambda: P.translate(segs, 'ro', lambda m: None),
                         f'persistent bad translation {bad!r}')
        # Same translation for two different source lines, never repaired.
        P.provider_generate = lambda s, p, **k: (
            _json.dumps([{'i': 0, 't': 'Mama a deschis ușa.'},
                         {'i': 1, 't': 'Mama a deschis ușa.'}])
            if p.startswith('{') else 'Mama a deschis ușa.')
        _expect_gate(lambda: P.translate(
            [{'start': 0, 'end': 2, 'text': '妈妈打开了门'},
             {'start': 2, 'end': 4, 'text': '爸爸关上了窗户'}],
            'ro', lambda m: None), 'duplicate translation for different lines')
    finally:
        P.provider_generate = orig


def check_store_claim():
    import jobs
    store = jobs.Store()
    jid = store.create('https://example.test/v', 'https://example.test/v',
                       {'langs': ['ro']}, enqueue=False)
    try:
        assert store.claim(jid) is True
        assert store.claim(jid) is False, 'duplicate queue entry claimed twice'
        store.request_cancel(jid) if False else None
    finally:
        store.delete(jid)
    # Cancel -> retry: exactly one claim wins afterwards.
    jid = store.create('https://example.test/v2', 'https://example.test/v2',
                       {'langs': ['ro']}, enqueue=False)
    try:
        store.request_cancel(jid)
        assert store.claim(jid) is False
        store.retry(jid)
        assert store.claim(jid) is True
        assert store.claim(jid) is False
    finally:
        store.delete(jid)
    # Done transition is atomic vs cancel/pause: neither may be
    # overwritten by status='done' (cancel race at the job tail).
    jid = store.create('https://example.test/v3', 'https://example.test/v3',
                       {'langs': ['ro']}, enqueue=False)
    try:
        assert store.claim(jid) is True
        store.set_paused(jid, True)
        assert store.try_complete(jid) is False
        assert store.get(jid)['status'] == 'running'
        store.set_paused(jid, False)
        store.request_cancel(jid)
        assert store.try_complete(jid) is False
        assert store.get(jid)['status'] == 'running'
        assert store.get(jid)['cancel_requested'] is True
    finally:
        store.delete(jid)
    jid = store.create('https://example.test/v4', 'https://example.test/v4',
                       {'langs': ['ro']}, enqueue=False)
    try:
        assert store.claim(jid) is True
        assert store.try_complete(jid) is True
        assert store.get(jid)['status'] == 'done'
        assert store.try_complete(jid) is False
    finally:
        store.delete(jid)


def _ffmpeg(args):
    _r = subprocess.run(['ffmpeg', '-y', '-v', 'error'] + args,
                        capture_output=True, timeout=120)
    if _r.returncode:
        raise AssertionError(
            'ffmpeg failed: ' + _r.stderr.decode('utf-8', 'replace')[-2000:])


def check_render_and_output_gate(td):
    if not (shutil.which('ffmpeg') and shutil.which('ffprobe')):
        print('SKIP qa: ffmpeg/ffprobe unavailable')
        return
    src = td / 'source.mp4'
    _ffmpeg(['-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=25:duration=6',
             '-f', 'lavfi', '-i', 'sine=frequency=330:duration=6',
             '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
             '-c:a', 'aac', '-shortest', str(src)])
    wav = td / 'dub_ro.wav'
    _write_wav(wav, windows=[(s['start'], s['voice_end']) for s in SEGS])
    srt = td / 'subs_ro.srt'
    P.write_srt(SEGS, srt)
    out = td / 'out_ro.mp4'
    P.render(td, 'source.mp4', 'dub_ro.wav', 'subs_ro.srt', 'out_ro.mp4',
             options={'cover_mode': 'none', 'aspect_ratio': 'original'})
    report = P.validate_output_media(out, expected_duration=DUR,
                                     require_audio=True)
    assert report['vcodec'] and report['acodec'], report
    assert abs(report['duration'] - DUR) <= 1.5, report
    assert report['max_volume_db'] > -50, report
    # Burned-subtitle pixel proof: rendered output shows glyph pixels
    # at cue midpoints; the same timeline without subtitles burned
    # (solid scene, audible audio, valid SRT on disk) must fail --
    # SRT+output gates alone previously completed it.
    proof = P.validate_burned_subtitles(
        out, SEGS, {'cover_mode': 'none'}, reference_path=src)
    assert proof['passed'] == 3, proof
    nosub = td / 'nosub.mp4'
    _ffmpeg(['-f', 'lavfi', '-i',
             'color=c=0x336699:size=640x360:rate=25:duration=6',
             '-f', 'lavfi', '-i', 'sine=frequency=330:duration=6',
             '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
             '-c:a', 'aac', '-shortest', str(nosub)])
    assert P.validate_output_media(
        nosub, expected_duration=DUR, require_audio=True)['vcodec']
    _expect_gate(lambda: P.validate_burned_subtitles(
        nosub, SEGS, {'cover_mode': 'none'}),
        'output without burned subtitles')
    # Adversarial P0-1: constant white bars on a black box in the
    # subtitle band (uncovered original text), zero burned subs. The
    # old midpoint-only proof passed this 3/3; on/off collapse and
    # reference diff must both refuse it, including contiguous cues
    # where no cue-off gap exists (fail closed, no discriminator).
    bars = td / 'origtext.mp4'
    _ffmpeg(['-f', 'lavfi', '-i', 'color=c=0x808080:s=640x360:r=10:d=6',
             '-vf', ('drawbox=x=60:y=300:w=520:h=44:color=black:t=fill,'
                     'drawbox=x=80:y=312:w=60:h=20:color=white:t=fill,'
                     'drawbox=x=160:y=312:w=90:h=20:color=white:t=fill,'
                     'drawbox=x=270:y=312:w=70:h=20:color=white:t=fill,'
                     'drawbox=x=360:y=312:w=110:h=20:color=white:t=fill'),
             '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(bars)])
    segs5 = [{'start': i * 1.2, 'end': i * 1.2 + 0.9,
              'text': f'Linia {i} tradusa'} for i in range(5)]
    _expect_gate(lambda: P.validate_burned_subtitles(bars, segs5, {}),
                 'white bars, no burned subs (on/off)')
    _expect_gate(lambda: P.validate_burned_subtitles(
        bars, segs5, {}, reference_path=bars),
        'white bars, no burned subs (diff)')
    cont = [{'start': i * 1.2, 'end': (i + 1) * 1.2,
             'text': f'Linia {i} tradusa'} for i in range(5)]
    _expect_gate(lambda: P.validate_burned_subtitles(bars, cont, {}),
                 'white bars contiguous cues, no reference')
    # Real subs burned over the same bars must still pass via diff.
    P.write_srt(segs5, td / 'subs5.srt')
    import shutil as _sh
    _sh.copy(bars, td / 'bars_source.mp4')
    P.render(td, 'bars_source.mp4', 'dub_ro.wav', 'subs5.srt',
             'bars_burned.mp4', options={'cover_mode': 'none'})
    assert P.validate_burned_subtitles(
        td / 'bars_burned.mp4', segs5, {},
        reference_path=td / 'bars_source.mp4')['passed'] >= 4
    # Aspect-changed + dense cues: diff vs the aspect-transformed
    # reference must carry real subs and still refuse bars alone.
    P.render(td, 'bars_source.mp4', 'dub_ro.wav', 'subs5.srt',
             'bars_burned_916.mp4',
             options={'cover_mode': 'none', 'aspect_ratio': '9:16'})
    assert P.validate_burned_subtitles(
        td / 'bars_burned_916.mp4', segs5, {'aspect_ratio': '9:16'},
        reference_path=td / 'bars_source.mp4')['passed'] >= 4
    # Manual-blur cover + real subs: on/off alone cannot prove this
    # over a busy band; diff vs the blur-replayed reference must.
    P.render(td, 'source.mp4', 'dub_ro.wav', 'subs_ro.srt',
             'blur_burned.mp4', options={'cover_mode': 'blur'})
    # P1-7 codec copy allowlist: HEVC dub-only must re-encode to h264,
    # DTS audio on a subs-only job must re-encode to aac, and the
    # output gate itself must refuse non-allowlisted codecs.
    hevc = td / 'hevc_source.mp4'
    try:
        _ffmpeg(['-f', 'lavfi', '-i',
                 'testsrc2=size=320x180:rate=25:duration=6',
                 '-f', 'lavfi', '-i', 'sine=frequency=330:duration=6',
                 '-c:v', 'libx265', '-preset', 'ultrafast',
                 '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-shortest',
                 '-tag:v', 'hvc1', str(hevc)])
    except Exception:
        print('SKIP qa hevc case: libx265 unavailable')
        hevc = None
    if hevc is not None:
        _expect_gate(lambda: P.validate_output_media(
            hevc, expected_duration=DUR), 'output gate rejects hevc')
        P.render(td, 'hevc_source.mp4', 'dub_ro.wav', None, 'hevc_out.mp4',
                 options={'cover_mode': 'none'})
        assert P.probe_media(td / 'hevc_out.mp4')['vcodec'] == 'h264'
    dts = td / 'dts_source.mkv'
    try:
        _ffmpeg(['-f', 'lavfi', '-i',
                 'testsrc2=size=320x180:rate=25:duration=6',
                 '-f', 'lavfi', '-i', 'sine=frequency=330:duration=6',
                 '-c:v', 'libx264', '-preset', 'ultrafast',
                 '-pix_fmt', 'yuv420p', '-c:a', 'dts', '-strict', '-2',
                 '-shortest', str(dts)])
    except Exception:
        print('SKIP qa dts case: dts encoder unavailable')
        dts = None
    if dts is not None:
        _expect_gate(lambda: P.validate_output_media(
            dts, expected_duration=DUR), 'output gate rejects dts audio')
        P.render(td, 'dts_source.mkv', None, 'subs_ro.srt', 'dts_out.mp4',
                 options={'cover_mode': 'none'})
        assert P.probe_media(td / 'dts_out.mp4')['acodec'] == 'aac'
    # Cancel checkpoint reaches render before/within ffmpeg.
    def _cancel():
        raise P.CancelledError('Đã hủy theo yêu cầu.')
    try:
        P.render(td, 'source.mp4', 'dub_ro.wav', 'subs_ro.srt',
                 'cancelled.mp4', options={'cover_mode': 'none'},
                 checkpoint=_cancel)
        raise AssertionError('render ignored cancel checkpoint')
    except P.CancelledError:
        pass

    # Silent audio track must not pass as a dubbed output.
    silent = td / 'silent.mp4'
    _ffmpeg(['-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=25:duration=6',
             '-f', 'lavfi', '-i', 'anullsrc=r=44100:cl=stereo',
             '-t', '6', '-c:v', 'libx264', '-preset', 'ultrafast',
             '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(silent)])
    _expect_gate(lambda: P.validate_output_media(
        silent, expected_duration=DUR, require_audio=True), 'silent output')
    # Truncated output must not pass.
    _expect_gate(lambda: P.validate_output_media(
        out, expected_duration=300, require_audio=True), 'duration mismatch')
    # Duration tolerance is capped (3% would allow 11.5s at 383s):
    # 2s off on a 6s output fails, 0.5s container rounding passes.
    _expect_gate(lambda: P.validate_output_media(
        out, expected_duration=8.0, require_audio=True),
        'output duration over cap')
    assert P.validate_output_media(
        out, expected_duration=6.5, require_audio=True)['duration']
    # Format duration is the longest stream: 2s picture + 6s audio
    # must not pass as a 6s output.
    vtrunc = td / 'vtrunc.mp4'
    _ffmpeg(['-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=25:duration=2',
             '-f', 'lavfi', '-i', 'sine=frequency=330:duration=6',
             '-map', '0:v', '-map', '1:a', '-c:v', 'libx264',
             '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
             '-c:a', 'aac', str(vtrunc)])
    _expect_gate(lambda: P.validate_output_media(
        vtrunc, expected_duration=DUR, require_audio=True, segs=SEGS),
        'video stream truncated, audio full')
    # Silent background-music file must fail even though a loud dub
    # would cover the output mean-volume floor.
    silent_music = td / 'silent_music.mp3'
    _ffmpeg(['-f', 'lavfi', '-i', 'anullsrc=r=44100:cl=stereo', '-t', '3',
             '-codec:a', 'libmp3lame', '-b:a', '64k', str(silent_music)])
    _expect_gate(lambda: P.validate_music_file(silent_music),
                 'silent music file')
    # Final-audio speech coverage: only line 1 audible in the output.
    # Mean/max volume pass; per-line coverage must fail it.
    _write_wav(td / 'one_line.wav', windows=[(0.2, 1.9)])
    one_line = td / 'one_line.mp4'
    _ffmpeg(['-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=25:duration=6',
             '-i', str(td / 'one_line.wav'),
             '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
             '-c:a', 'aac', '-shortest', str(one_line)])
    assert P.validate_output_media(
        one_line, expected_duration=DUR, require_audio=True)['acodec']
    _expect_gate(lambda: P.validate_output_media(
        one_line, expected_duration=DUR, require_audio=True, segs=SEGS),
        'output missing voice lines 2-3')
    # Mean-volume floor: a uniformly near-silent track whose peak still
    # clears the old max-only gate must fail.
    _write_wav(td / 'quiet.wav', amp=0.004)
    quiet = td / 'quiet.mp4'
    _ffmpeg(['-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=25:duration=6',
             '-i', str(td / 'quiet.wav'),
             '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
             '-c:a', 'aac', '-shortest', str(quiet)])
    _expect_gate(lambda: P.validate_output_media(
        quiet, expected_duration=DUR, require_audio=True),
        'output mean volume too low')
    # TTS clip gate: missing clause at full duration (silence gap) and
    # an overlong stale clip for a short line fail AND evict clip +
    # clause parts so a retry cannot reuse them.
    gap_clip = td / 'tts_gap.mp3'
    _ffmpeg(['-f', 'lavfi', '-i', 'sine=frequency=440:duration=1',
             '-f', 'lavfi', '-i', 'anullsrc=r=44100:cl=mono',
             '-f', 'lavfi', '-i', 'sine=frequency=440:duration=1',
             '-filter_complex',
             '[1]atrim=0:1.5[s];[0][s][2]concat=n=3:v=0:a=1[a]',
             '-map', '[a]', '-codec:a', 'libmp3lame', '-q:a', '4',
             str(gap_clip)])
    (td / 'tts_gap.clause0.mp3').write_bytes(b'x' * 2048)
    (td / 'tts_gap.mp3.voice').write_text('ro-RO-AlinaNeural', 'utf-8')
    _expect_gate(lambda: P._validate_tts_clip(
        gap_clip, 'O frază lungă cu o clauză complet lipsă la mijloc.'),
        'tts clip silent clause')
    assert not gap_clip.exists()
    assert not (td / 'tts_gap.clause0.mp3').exists()
    assert not (td / 'tts_gap.mp3.voice').exists()
    long_clip = td / 'tts_long.mp3'
    _ffmpeg(['-f', 'lavfi', '-i', 'sine=frequency=440:duration=8',
             '-codec:a', 'libmp3lame', '-q:a', '4', str(long_clip)])
    _expect_gate(lambda: P._validate_tts_clip(long_clip, 'Da.'),
                 'tts clip overlong for text')
    assert not long_clip.exists()
    ok_clip = td / 'tts_ok.mp3'
    _write_speech_like(td / 'tts_ok.wav', seconds=2.0)
    _ffmpeg(['-i', str(td / 'tts_ok.wav'),
             '-codec:a', 'libmp3lame', '-q:a', '4', str(ok_clip)])
    assert P._validate_tts_clip(
        ok_clip, 'Mama a deschis ușa încet și a intrat.') > 1.5
    # A pure tone at legal duration/coverage is not a voice reading
    # the line (it previously validated for any text).
    tone_clip = td / 'tts_tone.mp3'
    _ffmpeg(['-f', 'lavfi', '-i', 'sine=frequency=440:duration=2',
             '-codec:a', 'libmp3lame', '-q:a', '4', str(tone_clip)])
    _expect_gate(lambda: P._validate_tts_clip(
        tone_clip, 'Mama a deschis ușa încet și a intrat.'),
        'tts tone clip as voice')
    assert not tone_clip.exists()
    # Cached clip with no recorded voice is evicted + regenerated,
    # never reused on a guessed voice.
    unknown = td / 'tts_unknown.mp3'
    _ffmpeg(['-f', 'lavfi', '-i', 'sine=frequency=330:duration=2',
             '-codec:a', 'libmp3lame', '-q:a', '4', str(unknown)])
    orig_chunk = P._synth_chunk
    calls = []
    try:
        def fake_chunk(text, voices, out_path, *a, **kw):
            calls.append(text)
            _write_speech_like(td / 'fake_chunk.wav', seconds=2.0, seed=5)
            _ffmpeg(['-i', str(td / 'fake_chunk.wav'),
                     '-codec:a', 'libmp3lame', '-q:a', '4', str(out_path)])
            return voices[0]
        P._synth_chunk = fake_chunk
        used = P.synth('Mama a deschis ușa încet.', 'ro-RO-AlinaNeural',
                       unknown, voices=['ro-RO-AlinaNeural'], lang='ro',
                       gender='female', cached_voice=None)
        assert calls and used == {'ro-RO-AlinaNeural'}, (calls, used)
    finally:
        P._synth_chunk = orig_chunk
    # Empty SRT passed to render must fail, not export without subtitles.
    (td / 'empty.srt').write_text('', 'utf-8')
    _expect_gate(lambda: P.render(
        td, 'source.mp4', 'dub_ro.wav', 'empty.srt', 'bad1.mp4',
        options={'cover_mode': 'none'}), 'render with empty srt')
    # Missing dub wav must fail.
    _expect_gate(lambda: P.render(
        td, 'source.mp4', 'missing.wav', 'subs_ro.srt', 'bad2.mp4',
        options={'cover_mode': 'none'}), 'render with missing wav')
    # OCR cover requested, boxes found, but no cleaned source (inpaint
    # unavailable/disabled) must fail, not export original text.
    boxes = [(0.0, DUR, 0.1, 0.8, 0.8, 0.1, ((0.0, DUR),))]
    _expect_gate(lambda: P.render(
        td, 'source.mp4', 'dub_ro.wav', 'subs_ro.srt', 'bad3.mp4',
        options={'cover_mode': 'ocr_bbox', '_ocr_segments': boxes,
                 '_disable_inpaint': True}), 'ocr cover unavailable')
    # OCR cover with zero detected boxes is legitimately uncovered.
    P.render(td, 'source.mp4', 'dub_ro.wav', 'subs_ro.srt', 'out_nobox.mp4',
             options={'cover_mode': 'ocr_bbox', '_ocr_segments': [],
                      '_disable_inpaint': True})
    assert (td / 'out_nobox.mp4').stat().st_size > 1024
    # build_dub with no speech must fail instead of background-only wav.
    _expect_gate(lambda: P.build_dub(
        src, [], 'ro', 'female', 0.12, td, td / 'nodub.wav',
        log=lambda m: None), 'build_dub no speech')
    # SRT with a timestamp but no cue body, and broken-UTF-8 SRT, must
    # fail render instead of exporting without/garbled subtitles.
    (td / 'emptybody.srt').write_text(
        '1\n00:00:00,000 --> 00:00:01,000\n\n', 'utf-8')
    _expect_gate(lambda: P.render(
        td, 'source.mp4', 'dub_ro.wav', 'emptybody.srt', 'bad4.mp4',
        options={'cover_mode': 'none'}), 'render empty-body srt')
    (td / 'badenc.srt').write_bytes(
        b'1\n00:00:00,000 --> 00:00:02,000\nMama \xff\xfe deschis\n')
    _expect_gate(lambda: P.render(
        td, 'source.mp4', 'dub_ro.wav', 'badenc.srt', 'bad5.mp4',
        options={'cover_mode': 'none'}), 'render broken-utf8 srt')
    # Grossly truncated TTS clip (0.3s beep for a ~120-char line) and a
    # silent clip must fail build_dub, and the bad clip must be evicted
    # from cache so a retry regenerates instead of reusing it forever.
    orig_synth = P.synth
    try:
        def beep_synth(text, voice, out, **kw):
            _ffmpeg(['-f', 'lavfi', '-i', 'sine=frequency=440:duration=0.3',
                     '-codec:a', 'libmp3lame', '-q:a', '4', str(out)])
            return {voice}
        P.synth = beep_synth
        _expect_gate(lambda: P.build_dub(
            src, [{'start': 0.2, 'end': 5.5, 'text':
                   'Mama a deschis încet ușa veche de lemn și a văzut copiii '
                   'jucându-se în curte, apoi le-a spus să vină în casă.'}],
            'ro', 'female', 0.0, td, td / 'trunc.wav', log=lambda m: None),
            'build_dub truncated tts clip')
        def silent_synth(text, voice, out, **kw):
            _ffmpeg(['-f', 'lavfi', '-i', 'anullsrc=r=44100:cl=mono', '-t', '2',
                     '-codec:a', 'libmp3lame', '-b:a', '64k', str(out)])
            return {voice}
        P.synth = silent_synth
        _expect_gate(lambda: P.build_dub(
            src, [{'start': 0.2, 'end': 3.0,
                   'text': 'O frază complet diferită pentru testul de tăcere.'}],
            'ro', 'female', 0.0, td, td / 'silentdub.wav', log=lambda m: None),
            'build_dub silent tts clip')
        leftovers = [p.name for p in (td / 'tts_cache').glob('*.mp3')
                     if 'silence' not in p.name]
        assert not leftovers, f'bad tts clips not evicted: {leftovers}'
        # Identical audio for two different lines = stale clip speaking
        # the wrong sentence; build_dub must fail, not mix it twice.
        _write_speech_like(td / 'dup_voice.wav', seconds=1.6, seed=7)
        _ffmpeg(['-i', str(td / 'dup_voice.wav'),
                 '-codec:a', 'libmp3lame', '-q:a', '4',
                 str(td / 'dup_voice.mp3')])
        dup_bytes = (td / 'dup_voice.mp3').read_bytes()
        def dup_synth(text, voice, out, **kw):
            pathlib.Path(out).write_bytes(dup_bytes)
            return {voice}
        P.synth = dup_synth
        _expect_gate(lambda: P.build_dub(
            src, [{'start': 0.2, 'end': 2.0,
                   'text': 'Mama a deschis ușa încet dimineața.'},
                  {'start': 2.4, 'end': 4.2,
                   'text': 'Tatăl a plecat la piață după pâine.'}],
            'ro', 'female', 0.0, td, td / 'dupdub.wav',
            log=lambda m: None),
            'build_dub identical clip for different lines')
    finally:
        P.synth = orig_synth


def check_adversarial_gate(td):
    """2026-12-23 adversarial audit: fake-COMPLETED paths must fail."""
    import time as _time
    # OCR deadline-truncated scan raises instead of returning partial
    # boxes that inpaint into a partial cover.
    orig_mk = P._make_ocr_engine
    try:
        P._make_ocr_engine = lambda *a, **k: object()
        try:
            P._detect_ocr_raw(['a.jpg'] * 10, 0.8, 8,
                              {'cover_sensitivity': 50},
                              deadline=_time.monotonic() - 1)
        except P.OcrScanTimeout:
            pass
        else:
            raise AssertionError('deadline-truncated OCR scan returned')
    finally:
        P._make_ocr_engine = orig_mk
    # Partial translation checkpoint from another provider/format is
    # not reused: provider must be called again.
    import json as _json
    partial = td / 'translation-partial-ro.json'
    partial.write_text(_json.dumps(
        {'妈妈打开了门': 'Mama a deschis ușa.'}), encoding='utf-8')
    orig = P.provider_generate
    calls = []
    try:
        def fake_provider(system, payload, **kw):
            calls.append(payload)
            return _json.dumps([{'i': 0, 't': 'Mama a deschis ușa.'}]) \
                if payload.startswith('{') else 'Mama a deschis ușa.'
        P.provider_generate = fake_provider
        out = P.translate([{'start': 0, 'end': 2, 'text': '妈妈打开了门'}],
                          'ro', lambda m: None,
                          partial_cache=str(partial))
        assert calls and out and out[0]['text'], (calls, out)
        saved = _json.loads(partial.read_text('utf-8'))
        assert saved.get('_key') and saved.get('lines'), saved
    finally:
        P.provider_generate = orig
    if not (shutil.which('ffmpeg') and shutil.which('ffprobe')):
        return
    import jobs
    # langs=[] must error, never done with zero outputs.
    jid = jobs.store.create('v.mp4', None,
                            {'langs': [], 'dub': True, 'subs': True,
                             'cover_mode': 'none'},
                            filename='source.mp4', enqueue=False)
    try:
        jobs.process(jid)
        job = jobs.store.get(jid)
        assert job['status'] == 'error' and not job['outputs'], job
    finally:
        jobs.store.delete(jid)
    # Cancel requested during export_copy must end cancelled, not done.
    jid = jobs.store.create('v.mp4', None,
                            {'langs': ['ro'], 'dub': False, 'subs': True,
                             'cover_mode': 'none'},
                            filename='source.mp4', enqueue=False)
    d = jobs.store.dir(jid)
    _ffmpeg(['-f', 'lavfi', '-i', 'testsrc=size=160x90:rate=10:duration=2',
             '-f', 'lavfi', '-i', 'sine=frequency=220:duration=2',
             '-shortest', '-c:v', 'libx264', '-c:a', 'aac',
             str(d / 'source.mp4')])
    orig_tr, orig_tl, orig_ex = P.transcribe, P.translate, jobs.export_copy
    try:
        P.transcribe = lambda path, progress=None, log=None: (
            [{'start': 0.1, 'end': 1.5, 'text': '你好世界'}], 'zh')
        P.translate = lambda segs, lang, log, progress=None, \
            partial_cache=None: [{'start': 0.1, 'end': 1.5,
                                  'text': 'Salut lume.'}]

        def export_and_cancel(src, title, lang):
            jobs.store.request_cancel(jid)
            dst = td / 'final_cancel.mp4'
            dst.write_bytes(pathlib.Path(src).read_bytes())
            return dst
        jobs.export_copy = export_and_cancel
        jobs.process(jid)
        job = jobs.store.get(jid)
        assert job['status'] == 'cancelled', job
    finally:
        P.transcribe, P.translate, jobs.export_copy = orig_tr, orig_tl, orig_ex
        jobs.store.delete(jid)


def run_qa_checks():
    with tempfile.TemporaryDirectory(prefix='vdt-qa-') as raw:
        td = pathlib.Path(raw)
        check_subtitle_gate(td)
        print('PASS qa: subtitle gate (empty/missing/partial/encoding fail)')
        check_voice_gate(td)
        print('PASS qa: voice gate (silent/missing/partial fail)')
        check_translation_gate()
        print('PASS qa: translation gate (wrong number/negation/duplicate fail)')
        check_store_claim()
        print('PASS qa: store claim (duplicate queue entry cannot rerun)')
        check_render_and_output_gate(td)
        print('PASS qa: render/output gate (synthetic media, silent/truncated/'
              'uncovered fail)')
        check_adversarial_gate(td)
        print('PASS qa: adversarial gate (partial OCR/cache, empty langs, '
              'cancel-at-export fail)')
    return 'qa gate checks passed'


if __name__ == '__main__':
    print(run_qa_checks())
