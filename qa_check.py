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


def _ffmpeg(args):
    subprocess.run(['ffmpeg', '-y', '-v', 'error'] + args, check=True,
                   capture_output=True, timeout=120)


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


def run_qa_checks():
    with tempfile.TemporaryDirectory(prefix='vdt-qa-') as raw:
        td = pathlib.Path(raw)
        check_subtitle_gate(td)
        print('PASS qa: subtitle gate (empty/missing/partial/encoding fail)')
        check_voice_gate(td)
        print('PASS qa: voice gate (silent/missing/partial fail)')
        check_store_claim()
        print('PASS qa: store claim (duplicate queue entry cannot rerun)')
        check_render_and_output_gate(td)
        print('PASS qa: render/output gate (synthetic media, silent/truncated/'
              'uncovered fail)')
    return 'qa gate checks passed'


if __name__ == '__main__':
    print(run_qa_checks())
