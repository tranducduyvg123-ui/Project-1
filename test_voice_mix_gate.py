"""Mocked alternating-voice tests for P0-4 (intra-line voice mixing)
and P1-10 (locked-voice same-gender fallback candidates).

Run: python3 test_voice_mix_gate.py
No network/ffmpeg TTS: _synth_chunk is mocked to alternate voices the
way Edge fallback / gTTS kick-in does mid-line.
"""
import hashlib
import os
import pathlib
import tempfile

import numpy as np

os.environ.pop('VDT_TTS_CACHE', None)
os.environ['VDT_TTS_WORKERS'] = '1'

import pipeline as P

JENNY, ARIA, MICHELLE = ('en-US-JennyNeural', 'en-US-AriaNeural',
                        'en-US-MichelleNeural')
ALINA, GTTS_RO = 'ro-RO-AlinaNeural', 'gtts-ro-female'

P._validate_tts_clip = lambda *a, **k: 1.0
P._tts_pause = lambda: None
P._concat_mp3 = lambda parts, out: pathlib.Path(out).write_bytes(b'x' * 4096)
P.duration = lambda _p: 10.0


def _decode(path, tempo=1.0):
    seed = int(hashlib.sha256(str(path).encode()).hexdigest()[:6], 16)
    tt = np.arange(P.SR // 2) / P.SR
    f0 = 110 + seed % 50 + 25 * np.sin(2 * np.pi * 1.9 * tt)
    sig = sum((0.25 / h) * np.sin(2 * np.pi * h * f0 * tt + h * seed % 7)
              for h in range(1, 8))
    return (sig * (0.3 + 0.7 * np.abs(np.sin(2 * np.pi * 2.3 * tt)))
            ).astype(np.float32)


P.decode = _decode

CALLS = []
MODE = {'kind': 'alternate_en', 'fail_gtts_redo': False,
        'fail_edge_redo': False}


def fake_chunk(text, voices, out, tries, log, label, lang=None,
               prefer_gtts=False, tuning=None, gender=None):
    out = pathlib.Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(b'x' * 4096)
    state_gtts = isinstance(prefer_gtts, dict) and prefer_gtts.get('prefer_gtts')
    if MODE['kind'] == 'alternate_ro':
        if state_gtts and 'gtts' in out.name and MODE['fail_gtts_redo']:
            used = ALINA  # GTTS_FALLBACK=0: redo falls back to Edge
        elif state_gtts:
            used = GTTS_RO
        elif 'clause1' in out.name or '.part2-' in out.name:
            used = GTTS_RO
        else:
            used = ALINA
    elif MODE['kind'] == 'fallback_aria':
        used = ARIA if ARIA in voices else voices[0]
    else:  # alternate_en
        if MODE['fail_edge_redo'] and 'unify' in out.name \
                and 'clause1' in out.name:
            used = ARIA  # backend ignores the locked voice
        elif len(voices) == 1:
            used = voices[0]
        elif 'clause1' in out.name or '.part2-' in out.name \
                or '.part4-' in out.name:
            used = ARIA
        else:
            used = voices[0]
    CALLS.append((text, tuple(voices), out.name, used))
    return used


P._synth_chunk = fake_chunk

LONG_EN = ('She opened the old wooden door very slowly indeed, '
           'then she looked inside the dark and quiet room, '
           'and she called her brother by his full name.')
LONG_RO = ('Ea a deschis încet ușa veche de lemn din curte, '
           'apoi a privit în camera întunecată și liniștită, '
           'și și-a strigat fratele pe numele lui întreg.')


def dub(td, segs, lang, gender, locked):
    logs = []
    timed = P.build_dub('source.mp4', segs, lang, gender, 0.0, td,
                        pathlib.Path(td) / 'dub.wav', logs.append,
                        locked_voice=locked)
    assert (pathlib.Path(td) / 'dub.wav').is_file()
    return timed, logs


def test_synth_multipart_union_and_cached_parts():
    MODE.update(kind='alternate_en', fail_gtts_redo=False,
                fail_edge_redo=False)
    text = ' '.join([LONG_EN] * 3)  # >220 chars -> multi-part
    assert len(P._tts_chunks(text)) > 1
    with tempfile.TemporaryDirectory() as td:
        out = pathlib.Path(td) / 'line.mp3'
        CALLS.clear()
        used = P.synth(text, JENNY, out, voices=[JENNY, ARIA, MICHELLE],
                       lang='en', gender='female')
        assert used == {JENNY, ARIA}, used  # not just the last part
        # Cached whole clip: .voice set encoding round-trips.
        assert P._encode_voice_set(used) == f'{ARIA},{JENNY}'
        assert P.synth(text, JENNY, out, voices=[JENNY, ARIA],
                       lang='en', gender='female',
                       cached_voice=P._encode_voice_set(used)) == used
        # Old single-voice .voice format still readable.
        assert P._voice_set(ALINA) == {ALINA}
        assert P._encode_voice_set({ALINA}) == ALINA
        # Force redo whole in locked voice: mixed cached parts evicted.
        CALLS.clear()
        used2 = P.synth(text, JENNY, out, voices=[JENNY, ARIA],
                        lang='en', gender='female',
                        cached_voice=used, force_voice=JENNY)
        assert used2 == {JENNY}, used2
        assert CALLS and all(c[1] == (JENNY,) for c in CALLS), CALLS
    print('PASS synth multi-part union + cached .voice parts + force redo')


def test_build_dub_mixed_clause_redo_locked():
    MODE.update(kind='alternate_en', fail_gtts_redo=False,
                fail_edge_redo=False)
    segs = [{'start': 0.0, 'end': 2.0, 'text': LONG_EN},
            {'start': 3.0, 'end': 5.0, 'text': 'Then everything went quiet.'}]
    with tempfile.TemporaryDirectory() as td:
        CALLS.clear()
        _timed, logs = dub(td, segs, 'en', 'female', JENNY)
        assert any('lẫn giọng' in m for m in logs), logs
        redo = [c for c in CALLS if 'unify' in c[2]]
        assert redo and all(c[1] == (JENNY,) and c[3] == JENNY
                            for c in redo), CALLS
        cache = pathlib.Path(td) / 'tts_cache'
        uclips = [q for q in cache.glob('*-unify-*.mp3')
                  if '.clause' not in q.name and '.silence' not in q.name]
        assert len(uclips) == 1, list(cache.iterdir())
        assert P._read_voice_file(
            pathlib.Path(str(uclips[0]) + '.voice')) == {JENNY}
        clause_voices = [P._read_voice_file(p) for p in
                         cache.glob('*-unify-*.clause*.mp3.voice')]
        assert clause_voices and all(v == {JENNY} for v in clause_voices)
        # Second run: cached mixed line (.voice = set) is gated and
        # redone from the cached unify clip, no new TTS calls.
        mixed = [p for p in cache.glob('*.mp3.voice')
                 if len(P._read_voice_file(p)) > 1]
        assert mixed, [p.name for p in cache.iterdir()]
        CALLS.clear()
        dub(td, segs, 'en', 'female', JENNY)
        assert not CALLS, CALLS
        # Cached clause PARTS mixed, whole clip gone: union from the
        # part .voice files must still trigger the whole-line redo.
        for q in list(cache.glob('*-unify-*')):
            q.unlink()
        whole = [q for q in cache.glob('tts_en_*.mp3')
                 if '.clause' not in q.name and '.silence' not in q.name
                 and len(P._read_voice_file(
                     pathlib.Path(str(q) + '.voice'))) > 1]
        assert len(whole) == 1, whole
        whole[0].unlink()
        pathlib.Path(str(whole[0]) + '.voice').unlink()
        CALLS.clear()
        dub(td, segs, 'en', 'female', JENNY)
        assert CALLS and all('unify' in c[2] for c in CALLS), CALLS
    print('PASS build_dub mixed-clause line redo whole in locked voice '
          '(+ cached mixed .voice re-gated)')


def test_build_dub_edge_gtts_mix_redo_asserts_gtts():
    MODE.update(kind='alternate_ro', fail_gtts_redo=False,
                fail_edge_redo=False)
    segs = [{'start': 0.0, 'end': 2.0, 'text': LONG_RO},
            {'start': 3.0, 'end': 5.0, 'text': 'Apoi totul a tăcut.'}]
    with tempfile.TemporaryDirectory() as td:
        _timed, logs = dub(td, segs, 'ro', 'female', ALINA)
        assert any('Edge/gTTS' in m for m in logs), logs
        cache = pathlib.Path(td) / 'tts_cache'
        gclips = list(cache.glob('*-gtts.mp3'))
        assert len(gclips) == 2, list(cache.iterdir())
        for g in gclips:
            assert P._read_voice_file(
                pathlib.Path(str(g) + '.voice')) == {GTTS_RO}
        # Stale Edge clause part cached under the gTTS redo clip must
        # be evicted and regenerated as gTTS, not rejoined.
        gwhole = [g for g in gclips if '.clause' in
                  ' '.join(q.name for q in cache.glob(g.stem + '.clause*'))]
        assert gwhole, list(cache.iterdir())
        g = gwhole[0]
        part0 = cache / f'{g.stem}.clause0.mp3'
        pathlib.Path(str(part0) + '.voice').write_text(ALINA)
        g.unlink(); pathlib.Path(str(g) + '.voice').unlink()
        CALLS.clear()
        dub(td, segs, 'ro', 'female', ALINA)
        assert any('clause0' in c[2] and c[3] == GTTS_RO for c in CALLS), CALLS
    print('PASS build_dub Edge/gTTS intra-line mix -> gTTS redo, '
          're-checked == {gtts-*}')


def test_gtts_redo_returning_edge_fails_closed():
    MODE.update(kind='alternate_ro', fail_gtts_redo=True,
                fail_edge_redo=False)
    segs = [{'start': 0.0, 'end': 2.0, 'text': LONG_RO},
            {'start': 3.0, 'end': 5.0, 'text': 'Apoi totul a tăcut.'}]
    with tempfile.TemporaryDirectory() as td:
        try:
            dub(td, segs, 'ro', 'female', ALINA)
        except P.QualityGateError as exc:
            assert 'gTTS' in str(exc), exc
        else:
            raise AssertionError('gTTS redo returning Edge must fail')
        cache = pathlib.Path(td) / 'tts_cache'
        assert not list(cache.glob('*-gtts.mp3')), list(cache.iterdir())
    print('PASS gTTS redo returning Edge fails closed + redo evicted')


def test_edge_redo_still_mixed_fails_closed():
    MODE.update(kind='alternate_en', fail_gtts_redo=False,
                fail_edge_redo=True)
    segs = [{'start': 0.0, 'end': 2.0, 'text': LONG_EN},
            {'start': 3.0, 'end': 5.0, 'text': 'Then everything went quiet.'}]
    with tempfile.TemporaryDirectory() as td:
        try:
            dub(td, segs, 'en', 'female', JENNY)
        except P.QualityGateError as exc:
            assert 'lẫn giọng' in str(exc), exc
        else:
            raise AssertionError('still-mixed Edge redo must fail')
        cache = pathlib.Path(td) / 'tts_cache'
        assert not [q for q in cache.glob('*-unify-*.mp3')
                    if '.clause' not in q.name], list(cache.iterdir())
    print('PASS Edge redo still mixed fails closed + redo evicted')


def test_locked_voice_fallback_candidates():
    MODE.update(kind='alternate_en', fail_gtts_redo=False,
                fail_edge_redo=False)
    segs = [{'start': 0.0, 'end': 2.0, 'text': 'A short quiet line.'}]
    with tempfile.TemporaryDirectory() as td:
        CALLS.clear()
        dub(td, segs, 'en', 'female', ARIA)  # locked != profile voice
        first_voices = CALLS[0][1]
        assert first_voices[0] == ARIA, first_voices
        assert set(first_voices) == {JENNY, ARIA, MICHELLE}, first_voices
    with tempfile.TemporaryDirectory() as td:
        CALLS.clear()
        dub(td, segs, 'en', 'male', 'en-US-ChristopherNeural')
        first_voices = CALLS[0][1]
        assert first_voices[0] == 'en-US-ChristopherNeural', first_voices
        assert set(first_voices) == {'en-US-GuyNeural',
                                     'en-US-ChristopherNeural',
                                     'en-US-EricNeural'}, first_voices
    print('PASS locked-first + remaining same-gender fallback candidates')


def test_all_lines_fallback_same_gender_completes():
    MODE.update(kind='fallback_aria', fail_gtts_redo=False,
                fail_edge_redo=False)
    segs = [{'start': 0.0, 'end': 2.0, 'text': 'First quiet line here.'},
            {'start': 3.0, 'end': 5.0, 'text': 'Second quiet line here.'}]
    with tempfile.TemporaryDirectory() as td:
        _timed, logs = dub(td, segs, 'en', 'female', JENNY)
        assert any(ARIA in m for m in logs), logs
        cache = pathlib.Path(td) / 'tts_cache'
        assert not list(cache.glob('*-unify-*')), list(cache.iterdir())
        assert not list(cache.glob('*-gtts.mp3')), list(cache.iterdir())
    print('PASS locked overloaded -> all lines same-gender fallback, '
          'one consistent voice, no gTTS downgrade')


if __name__ == '__main__':
    test_synth_multipart_union_and_cached_parts()
    test_build_dub_mixed_clause_redo_locked()
    test_build_dub_edge_gtts_mix_redo_asserts_gtts()
    test_gtts_redo_returning_edge_fails_closed()
    test_edge_redo_still_mixed_fails_closed()
    test_locked_voice_fallback_candidates()
    test_all_lines_fallback_same_gender_completes()
    print('ALL PASS')
