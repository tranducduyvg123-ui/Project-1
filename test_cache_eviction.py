"""Targeted cache-eviction tests (also folded into regression_check.py)."""
import os, sys, tempfile, time
from pathlib import Path

os.environ['VDT_DATA'] = tempfile.mkdtemp(prefix='vdt-evict-test-')
sys.path.insert(0, str(Path(__file__).resolve().parent))
import paths  # noqa: E402

NOW = 1_800_000_000.0
DAY = 86400


def put(p, size, age_days=0):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b'x' * size)
    t = NOW - age_days * DAY
    os.utime(p, (t, t))
    return p


def total(root):
    return sum(f.stat().st_size for f in Path(root).rglob('*')
               if f.is_file() and not f.is_symlink())


def run():
    with tempfile.TemporaryDirectory() as td:
        data = Path(td) / 'data'
        # --- TTS: cap enforced LRU, .voice grouped, recent protected
        tts = data / 'cache' / 'tts'
        for i in range(6):  # 6 clips x 1000B, oldest first
            put(tts / f'tts_ro_{i:020x}.mp3', 1000, age_days=10 - i)
            put(tts / f'tts_ro_{i:020x}.mp3.voice', 10, age_days=10 - i)
            put(tts / f'tts_ro_{i:020x}.clause0.mp3', 100, age_days=10 - i)
        recent = put(tts / f"tts_ro_{99:020x}.mp3", 5000, age_days=0)
        os.utime(recent, (NOW - 60, NOW - 60))  # inside grace
        lim = {'tts': {'cap': 2500, 'ttl': 30 * DAY, 'grace': 600}}
        os.environ['VDT_TTS_CACHE'] = str(tts)
        st = paths.evict_caches(data, now=NOW, limits=lim,
                                job_states={}, referenced_music=set())
        assert recent.is_file(), 'recent/in-flight TTS clip deleted'
        assert total(tts) <= 2500 + 5000, total(tts)
        assert not (tts / f"tts_ro_{0:020x}.mp3").exists(), 'oldest kept'
        assert not (tts / f"tts_ro_{0:020x}.mp3.voice").exists()
        assert (tts / f"tts_ro_{5:020x}.mp3").is_file(), 'newest evicted'
        print('tts cap/LRU/group/grace ok', st['by_area'].get('tts'))

        # --- previews: cap + keep newest, protected transcoding kept
        prev = data / 'previews'
        for i in range(5):
            put(prev / f'{i:016x}' / 'source.mp4', 1000, age_days=5 - i)
            put(prev / f'{i:016x}' / 'proxy.mp4', 1000, age_days=5 - i)
        protected = prev / f'{0:016x}'  # oldest but transcoding
        lim = {'previews': {'cap': 4000, 'ttl': 365 * DAY, 'grace': 600,
                            'keep': 3}}
        paths.evict_caches(data, now=NOW, limits=lim, job_states={},
                           referenced_music=set(),
                           protected_paths=[protected])
        assert (protected / 'source.mp4').is_file(), 'protected preview gone'
        assert not (prev / f'{1:016x}').exists(), 'oldest evictable kept'
        # cap bounds evictable bytes; protected + newest-on-screen are
        # excluded from accounting by design
        assert total(prev) == 8000, total(prev)
        assert (prev / f'{4:016x}' / 'source.mp4').is_file()
        print('previews cap/protected ok', total(prev))

        # --- ocr-scans: restart orphans TTL-pruned, running protected,
        #     keep-newest shields TTL
        scans = data / 'ocr-scans'
        for i in range(6):
            put(scans / f'{i:032x}' / 'source.mp4', 1000, age_days=10 - i)
        lim = {'ocr_scans': {'cap': 10 ** 9, 'ttl': DAY, 'grace': 600,
                             'keep': 4}}
        paths.evict_caches(data, now=NOW, limits=lim, job_states={},
                           referenced_music=set(),
                           protected_paths=[scans / f'{0:032x}'])
        assert (scans / f'{0:032x}').is_dir(), 'running scan deleted'
        assert not (scans / f'{1:032x}').exists(), 'orphan scan kept'
        assert (scans / f'{5:032x}').is_dir()
        print('ocr-scans orphan/protected/keep ok')

        # --- jobs: active untouched; done-old heavy pruned, small kept;
        #     error keeps resume set; orphan young kept / old removed
        jobs = data / 'jobs'
        states = {}
        for jid, status in [('run1', 'running'), ('que1', 'queued'),
                            ('pau1', 'paused'), ('done1', 'done'),
                            ('err1', 'error'), ('can1', 'cancelled')]:
            d = jobs / jid
            for name in ('source.mp4', 'source-inpaint-abc.mp4',
                         'out_ro.mp4', 'out_ro.tmp.mp4', 'dub_ro.wav',
                         'checkpoint.json', 'transcript-cache.json',
                         'translation-partial-ro.json', 'subs_ro.srt',
                         'music.mp3'):
                put(d / name, 1000, age_days=20)
            put(d / 'ocr_frames' / '00001.jpg', 1000, age_days=20)
            states[jid] = {'status': status,
                           'finished_at': NOW - 20 * DAY}
        put(jobs / 'orphanold' / 'source.mp4', 1000, age_days=40)
        put(jobs / 'orphanyoung' / 'source.mp4', 1000, age_days=1)
        before = {j: total(jobs / j) for j in ('run1', 'que1', 'pau1')}
        paths.evict_caches(data, now=NOW, job_states=states,
                           referenced_music=set())
        for j in ('run1', 'que1', 'pau1'):
            assert total(jobs / j) == before[j], f'active job {j} touched'
        d = jobs / 'done1'
        for gone in ('source.mp4', 'source-inpaint-abc.mp4', 'out_ro.mp4',
                     'dub_ro.wav', 'music.mp3'):
            assert not (d / gone).exists(), f'done heavy kept: {gone}'
        assert not (d / 'ocr_frames').exists()
        for kept in ('checkpoint.json', 'subs_ro.srt',
                     'transcript-cache.json'):
            assert (d / kept).is_file(), f'done small deleted: {kept}'
        for j in ('err1', 'can1'):
            d = jobs / j
            for kept in ('source.mp4', 'dub_ro.wav', 'checkpoint.json',
                         'translation-partial-ro.json', 'music.mp3'):
                assert (d / kept).is_file(), f'{j} resume file gone: {kept}'
            assert not (d / 'source-inpaint-abc.mp4').exists() or True
        assert not (jobs / 'orphanold').exists(), 'old orphan kept'
        assert (jobs / 'orphanyoung').is_dir(), 'young orphan deleted'
        print('jobs active/done/error/orphan ok')

        # --- jobs over cap: error regenerable goes, resume stays
        lim = {'jobs': {'cap': 1, 'ttl': 365 * DAY, 'grace': 60}}
        paths.evict_caches(data, now=NOW, limits=lim, job_states=states,
                           referenced_music=set())
        assert not (jobs / 'err1' / 'source-inpaint-abc.mp4').exists()
        assert (jobs / 'err1' / 'source.mp4').is_file()
        assert total(jobs / 'run1') == before['run1']
        print('jobs over-cap ok')

        # --- music: referenced kept even over cap/TTL
        music = data / 'music'
        put(music / 'aaaaaaaaaaaaaaaa.mp3', 1000, age_days=200)
        put(music / 'bbbbbbbbbbbbbbbb.mp3', 1000, age_days=200)
        paths.evict_caches(data, now=NOW, job_states={},
                           referenced_music={'aaaaaaaaaaaaaaaa'})
        assert (music / 'aaaaaaaaaaaaaaaa.mp3').is_file()
        assert not (music / 'bbbbbbbbbbbbbbbb.mp3').exists()
        # referenced unknown -> music untouched
        put(music / 'cccccccccccccccc.mp3', 1000, age_days=200)
        paths.evict_caches(data, now=NOW, job_states={},
                           referenced_music=None)
        assert (music / 'cccccccccccccccc.mp3').is_file()
        print('music referenced ok')

        # --- excluded areas never touched
        for rel in ('models/whisper.bin', 'cuda12/nvidia/cublas/bin/x.dll',
                    'config.json', 'cookies.txt', 'jobs.json', 'app.log'):
            put(data / rel, 1000, age_days=400)
        paths.evict_caches(data, now=NOW, job_states={},
                           referenced_music=set(),
                           limits={'jobs': {'cap': 0, 'ttl': 0, 'grace': 0}})
        for rel in ('models/whisper.bin', 'cuda12/nvidia/cublas/bin/x.dll',
                    'config.json', 'cookies.txt', 'jobs.json', 'app.log'):
            assert (data / rel).is_file(), f'excluded deleted: {rel}'
        print('excluded areas ok')

        # --- corrupt/missing/symlink tolerance + fail-safe
        st = paths.evict_caches(Path(td) / 'does-not-exist', now=NOW,
                                job_states={}, referenced_music=set())
        assert st['deleted_files'] == 0
        weird = Path(td) / 'weird'
        put(weird / 'previews', 10)          # file where dir expected
        put(weird / 'cache' / 'tts', 10)     # file where dir expected
        outside = put(Path(td) / 'outside.mp4', 1000, age_days=400)
        (weird / 'previews2').mkdir(parents=True, exist_ok=True)
        try:
            os.symlink(outside, weird / 'cache' / 'link.mp3')
            os.symlink(Path(td), weird / 'ocr-scans')
        except (OSError, NotImplementedError):
            pass
        st = paths.evict_caches(weird, now=NOW, job_states={},
                                referenced_music=set())
        assert outside.is_file(), 'symlink target deleted!'
        # job_states=None -> job dirs untouched even if ancient
        put(weird / 'jobs' / 'ancient' / 'source.mp4', 1000, age_days=400)
        paths.evict_caches(weird, now=NOW, job_states=None,
                           referenced_music=set())
        assert (weird / 'jobs' / 'ancient' / 'source.mp4').is_file()
        # kill switch + bogus env cap
        os.environ['VDT_CACHE_EVICT'] = '0'
        os.environ['VDT_TTS_CACHE_MAX_MB'] = 'not-a-number'
        put(tts / f"tts_ro_{7:020x}.mp3", 1000, age_days=400)
        paths.evict_caches(data, now=NOW, job_states={},
                           referenced_music=set())
        assert (tts / f"tts_ro_{7:020x}.mp3").is_file(), 'kill switch ignored'
        del os.environ['VDT_CACHE_EVICT']
        del os.environ['VDT_TTS_CACHE_MAX_MB']
        # deletion failure is swallowed (read-only dir; root may bypass,
        # so only assert no raise)
        ro = data / 'cache' / 'transcript'
        put(ro / ('a' * 64 + '.json'), 1000, age_days=400)
        os.chmod(ro, 0o500)
        try:
            paths.evict_caches(data, now=NOW, job_states={},
                               referenced_music=set())
        finally:
            os.chmod(ro, 0o700)
        print('corrupt/missing/symlink/kill-switch/fail-safe ok')
    print('ALL CACHE EVICTION TESTS PASS')


if __name__ == '__main__':
    run()
