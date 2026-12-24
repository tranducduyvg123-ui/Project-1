"""Đường dẫn và môi trường chạy: khác nhau giữa chạy từ mã nguồn và bản đóng gói (.exe)."""
import logging, os, sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

APP_NAME = 'VideoDubTool'
FROZEN = bool(getattr(sys, 'frozen', False))
BASE = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent.parent))  # nơi chứa static, bin


def _data_dir():
    if os.environ.get('VDT_DATA'):
        return Path(os.environ['VDT_DATA'])
    if sys.platform == 'win32':
        return Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local') / APP_NAME
    return Path.home() / '.local' / 'share' / APP_NAME


DATA_DIR = _data_dir()
JOBS_DIR = DATA_DIR / 'jobs'
DATA_DIR.mkdir(parents=True, exist_ok=True)
JOBS_DIR.mkdir(parents=True, exist_ok=True)

# Mô hình Whisper tải về nằm cạnh dữ liệu của app, không rải khắp ổ đĩa.
os.environ.setdefault('HF_HOME', str(DATA_DIR / 'models'))

# ffmpeg đi kèm bản cài đặt.
_bin = BASE / 'bin'
if _bin.is_dir():
    os.environ['PATH'] = str(_bin) + os.pathsep + os.environ.get('PATH', '')


def documents_dir():
    if sys.platform == 'win32':
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(260)
            if ctypes.windll.shell32.SHGetFolderPathW(0, 5, 0, 0, buf) == 0:  # 5 = thư mục Documents
                return Path(buf.value)
        except Exception:
            pass
    return Path.home() / 'Documents'


def setup_logging():
    """Bản .exe không có cửa sổ lệnh, nên ghi nhật ký ra file để tìm lỗi."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, 'w')
    if sys.stderr is None:
        sys.stderr = open(os.devnull, 'w')
    h = RotatingFileHandler(DATA_DIR / 'app.log', maxBytes=1_000_000, backupCount=2, encoding='utf-8')
    h.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s: %(message)s'))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(h)


# ---------------------------------------------------------------------------
# Bounded cache eviction (P1-9 tail).
#
# Everything regenerable the app writes under the data dir used to grow
# forever: local previews (a full source copy + proxy each, never
# deleted), OCR scans (only the newest few known to the in-memory
# registry were kept, so every restart orphaned the rest), the shared
# TTS / inpaint / transcript / translation caches, uploaded music, and
# the heavy intermediates (source, cleaned inpaint, rendered out_*.mp4,
# dub wav) kept in every finished job dir even though the final video
# was already exported.  On Luis's laptop that is unbounded disk growth
# of roughly 3x the source size per job plus a copy per preview/scan.
#
# evict_caches() enforces a size cap + TTL/LRU per area.  Hard rules:
#   * never delete anything belonging to a running/queued/paused job,
#     a caller-protected path (running OCR scan, transcoding preview,
#     background-OCR job dir), or a resume checkpoint of a job that can
#     still be retried (error/cancelled keep source, checkpoint.json,
#     transcript/translation caches+partials, dub wav, music copy);
#   * never touch models/ (Whisper/LaMa), cuda12/, config, cookies,
#     jobs.json, app.log, or the user's output dir;
#   * never follow symlinks, never delete outside the known cache
#     roots, and never raise: an eviction failure must not fail a job.
# Cache hits refresh mtime (jobs._cache_load, pipeline TTS/inpaint), so
# mtime order is a real LRU order, not just creation order.
# Kill switch: VDT_CACHE_EVICT=0.  Caps (MB): VDT_TTS_CACHE_MAX_MB,
# VDT_INPAINT_CACHE_MAX_MB, VDT_PREVIEW_MAX_MB, VDT_OCR_SCAN_MAX_MB,
# VDT_MUSIC_MAX_MB, VDT_TEXT_CACHE_MAX_MB, VDT_JOBS_MAX_MB.
import re as _re
import time as _time

_MB = 1024 * 1024
_EVICT_DEFAULTS = {
    # area: (cap_bytes, ttl_seconds, grace_seconds, keep_newest_dirs)
    'tts': (512 * _MB, 30 * 86400, 3600, 0),  # grace covers a long dub reading clips at mix time
    'inpaint': (2048 * _MB, 14 * 86400, 1800, 0),
    'transcript': (256 * _MB, 90 * 86400, 600, 0),
    'translation': (256 * _MB, 90 * 86400, 600, 0),
    'previews': (1024 * _MB, 48 * 3600, 600, 3),
    'ocr_scans': (1024 * _MB, 48 * 3600, 600, 4),
    'music': (256 * _MB, 90 * 86400, 600, 0),
    # jobs: cap applies to the whole jobs/ tree; TTL is the grace after
    # which a done job's heavy intermediates go even under the cap.
    'jobs': (8192 * _MB, 7 * 86400, 3600, 0),
}
_EVICT_ENV_MB = {
    'tts': 'VDT_TTS_CACHE_MAX_MB', 'inpaint': 'VDT_INPAINT_CACHE_MAX_MB',
    'previews': 'VDT_PREVIEW_MAX_MB', 'ocr_scans': 'VDT_OCR_SCAN_MAX_MB',
    'music': 'VDT_MUSIC_MAX_MB', 'jobs': 'VDT_JOBS_MAX_MB',
    'transcript': 'VDT_TEXT_CACHE_MAX_MB',
    'translation': 'VDT_TEXT_CACHE_MAX_MB',
}
# Heavy files of a DONE job: output already exported, all regenerable.
_DONE_HEAVY = _re.compile(
    r'^(source([.-].+)?|out_.+\.mp4|dub_.+\.wav|music\..+|.+\.uploading)$')
# Regenerable files of an error/cancelled job.  Source, dub wav,
# checkpoint and caches stay: retry resumes from them.
_RETRY_HEAVY = _re.compile(
    r'^(source-inpaint.+\.mp4|out_.+\.tmp\.mp4|.+\.uploading)$')
_HEAVY_DIRS = ('ocr_frames', 'tts_cache', 'frames')
_TTS_GROUP = _re.compile(r'^(tts_[a-z]+_[0-9a-f]+)(?:-gtts)?(?:\..*)?$')


def _evict_limits(overrides=None):
    limits = {}
    for area, (cap, ttl, grace, keep) in _EVICT_DEFAULTS.items():
        env = _EVICT_ENV_MB.get(area)
        if env and os.environ.get(env):
            try:
                cap = max(0, int(float(os.environ[env]) * _MB))
            except Exception:
                pass  # a typo'd env cap must not break eviction/startup
        limits[area] = {'cap': cap, 'ttl': ttl, 'grace': grace, 'keep': keep}
    for area, vals in (overrides or {}).items():
        if area in limits and isinstance(vals, dict):
            limits[area].update(vals)
    return limits


def _norm(p):
    try:
        return os.path.normcase(os.path.abspath(str(p)))
    except Exception:
        return str(p)


def _within(path, roots):
    p = _norm(path)
    return any(p == r or p.startswith(r + os.sep) for r in roots)


class _Evictor:
    def __init__(self, roots, protected, now, revalidate=None,
                 job_states=None, referenced_music=None, data_dir=None):
        self.roots = [_norm(r) for r in roots]
        self.protected = [_norm(p) for p in (protected or ())]
        self.now = now
        # Snapshot-race guard: job_states/referenced_music/protected
        # are a snapshot taken before eviction starts. A job retried
        # (done -> queued/running), a job created referencing old
        # music, or a preview/scan starting to transcode/run after
        # the snapshot was still deleted by the stale snapshot.
        # revalidate() returns fresh state (dict or
        # (job_states, referenced_music) tuple); candidates are
        # re-checked against it immediately before deletion.
        self.revalidate = revalidate
        self.job_states = job_states
        self.referenced_music = referenced_music
        self.data_dir = _norm(data_dir) if data_dir else None
        self._fresh = None
        self._fresh_at = 0.0
        self.stats = {'deleted_files': 0, 'deleted_bytes': 0,
                      'errors': 0, 'by_area': {}}

    def _area(self, area):
        return self.stats['by_area'].setdefault(
            area, {'deleted_files': 0, 'deleted_bytes': 0})

    def refresh(self, force=False):
        if self.revalidate is None:
            return None
        now = _time.monotonic()
        if not force and self._fresh is not None \
                and now - self._fresh_at < 0.1:
            return self._fresh
        try:
            fresh = self.revalidate()
        except Exception:
            return self._fresh
        if isinstance(fresh, (tuple, list)):
            fresh = {'job_states': fresh[0] if len(fresh) > 0 else None,
                     'referenced_music': fresh[1] if len(fresh) > 1 else None}
        if isinstance(fresh, dict):
            self._fresh = fresh
            self._fresh_at = now
        return self._fresh

    def _fresh_status(self, jid):
        fresh = self.refresh(force=True)
        if not fresh or not isinstance(fresh.get('job_states'), dict):
            return None, False
        state = fresh['job_states'].get(jid)
        if isinstance(state, dict):
            return state.get('status'), True
        return state, jid in fresh['job_states']

    def _snapshot_status(self, jid):
        if not isinstance(self.job_states, dict):
            return None
        state = self.job_states.get(jid)
        return state.get('status') if isinstance(state, dict) else state

    def job_changed(self, jid):
        """True when live state no longer matches the snapshot."""
        if self.revalidate is None:
            return False
        status, present = self._fresh_status(jid)
        if not present:
            return False  # deleted meanwhile: orphan rules apply
        return status != self._snapshot_status(jid)

    def music_referenced_now(self, stem):
        if self.revalidate is None:
            return False
        fresh = self.refresh(force=True)
        if not fresh or fresh.get('referenced_music') is None:
            return False
        return str(stem) in {str(m) for m in fresh['referenced_music']}

    def is_protected(self, path):
        p = _norm(path)
        if any(p == q or p.startswith(q + os.sep)
               for q in self.protected):
            return True
        if self.revalidate is not None and self.data_dir:
            fresh = self.refresh()
            for q in (fresh or {}).get('protected_paths') or ():
                qn = _norm(q)
                if p == qn or p.startswith(qn + os.sep):
                    return True
            # Job/music paths whose live state moved since snapshot.
            rel = os.path.relpath(p, self.data_dir).split(os.sep)
            if len(rel) >= 2 and rel[0] == 'jobs':
                if self.job_changed(rel[1]):
                    return True
            elif len(rel) >= 2 and rel[0] == 'music':
                if self.music_referenced_now(Path(rel[1]).stem):
                    return True
        return False

    def delete_file(self, area, path, size=None):
        """Fail-safe single-file delete; True when gone."""
        try:
            path = Path(path)
            if path.is_symlink() or self.is_protected(path) \
                    or not _within(path, self.roots) \
                    or _norm(path) in self.roots:
                return False
            if size is None:
                size = path.stat().st_size
            path.unlink()
        except FileNotFoundError:
            return True
        except Exception:
            self.stats['errors'] += 1
            return False
        self.stats['deleted_files'] += 1
        self.stats['deleted_bytes'] += int(size or 0)
        a = self._area(area)
        a['deleted_files'] += 1
        a['deleted_bytes'] += int(size or 0)
        return True

    def delete_tree(self, area, path):
        """Fail-safe recursive delete of one cache/job subdir."""
        try:
            path = Path(path)
            if path.is_symlink() or self.is_protected(path) \
                    or not _within(path, self.roots) \
                    or _norm(path) in self.roots:
                return False
            if not path.exists():
                return True
            if path.is_file():
                return self.delete_file(area, path)
            ok = True
            for dirpath, dirnames, filenames in os.walk(path, topdown=False):
                # Never descend into symlinked dirs (os.walk does not by
                # default) and never unlink a symlink's target.
                for name in filenames:
                    if not self.delete_file(area, Path(dirpath) / name):
                        ok = False
                for name in dirnames:
                    sub = Path(dirpath) / name
                    try:
                        if sub.is_symlink():
                            sub.unlink()
                        else:
                            sub.rmdir()
                    except FileNotFoundError:
                        pass
                    except Exception:
                        self.stats['errors'] += 1
                        ok = False
            try:
                path.rmdir()
            except FileNotFoundError:
                pass
            except Exception:
                self.stats['errors'] += 1
                ok = False
            return ok
        except Exception:
            self.stats['errors'] += 1
            return False


def _scan_files(root):
    """[(path, size, mtime)] for regular files directly under root."""
    out = []
    try:
        with os.scandir(root) as it:
            for entry in it:
                try:
                    if entry.is_symlink() or not entry.is_file():
                        continue
                    st = entry.stat()
                    out.append((Path(entry.path), st.st_size, st.st_mtime))
                except Exception:
                    continue
    except Exception:
        return out
    return out


def _scan_dirs(root):
    """[(path, total_size, newest_mtime)] for subdirs of root."""
    out = []
    try:
        with os.scandir(root) as it:
            children = [e for e in it
                        if not e.is_symlink() and e.is_dir()]
    except Exception:
        return out
    for entry in children:
        size, newest = 0, 0.0
        try:
            dir_mtime = entry.stat().st_mtime
            for dirpath, _dirs, files in os.walk(entry.path):
                for name in files:
                    try:
                        p = Path(dirpath) / name
                        if p.is_symlink():
                            continue
                        st = p.stat()
                        size += st.st_size
                        newest = max(newest, st.st_mtime)
                    except Exception:
                        continue
        except Exception:
            continue
        # Age by newest content, not dir mtime (which any stray touch
        # refreshes); empty dirs fall back to their own mtime.
        out.append((Path(entry.path), size, newest or dir_mtime))
    return out


def _prune_file_area(ev, area, root, lim, group_key=None, keep_stems=None):
    files = _scan_files(root)
    if not files:
        return
    groups = {}
    for path, size, mtime in files:
        key = group_key(path.name) if group_key else path.name
        g = groups.setdefault(key, {'files': [], 'size': 0, 'newest': 0.0})
        g['files'].append((path, size))
        g['size'] += size
        g['newest'] = max(g['newest'], mtime)
    # Grace/kept groups are excluded from the cap accounting: one big
    # in-flight clip must not flush the whole cache trying to reach a
    # cap it alone already exceeds.
    total = sum(g['size'] for k, g in groups.items()
                if ev.now - g['newest'] >= lim['grace']
                and not (keep_stems is not None and k in keep_stems))
    # Oldest (least recently used) first.
    for key, g in sorted(groups.items(), key=lambda kv: kv[1]['newest']):
        age = ev.now - g['newest']
        if age < lim['grace']:
            continue  # possibly being written/read by a running job
        if keep_stems is not None and key in keep_stems:
            continue
        stale_part = '.part.' in key or key.endswith('.part')
        if not (stale_part and age > 3600) \
                and age <= lim['ttl'] and total <= lim['cap']:
            continue
        if area == 'music' and ev.music_referenced_now(key):
            continue  # referenced by a job created after snapshot
        freed = 0
        for path, size in g['files']:
            if ev.delete_file(area, path, size):
                freed += size
        total -= freed


def _prune_dir_area(ev, area, root, lim):
    dirs = _scan_dirs(root)
    if not dirs:
        return
    total = sum(size for p, size, m in dirs
                if ev.now - m >= lim['grace'] and not ev.is_protected(p))
    newest_first = sorted(dirs, key=lambda d: -d[2])
    keep = {_norm(p) for p, _s, _m in newest_first[:lim['keep']]}
    newest = _norm(newest_first[0][0]) if newest_first else None
    total -= sum(size for p, size, _m in dirs if _norm(p) == newest
                 and ev.now - _m >= lim['grace']
                 and not ev.is_protected(p))
    for path, size, mtime in sorted(dirs, key=lambda d: d[2]):
        age = ev.now - mtime
        if age < lim['grace'] or ev.is_protected(path):
            continue
        over_cap, expired = total > lim['cap'], age > lim['ttl']
        if not over_cap and not expired:
            continue
        # keep_newest shields from TTL (the UI may still show those
        # previews/scans) but not from the size cap, except the single
        # newest dir, which may be on screen right now.
        if expired and not over_cap and _norm(path) in keep:
            continue
        if over_cap and _norm(path) == newest:
            continue
        if ev.delete_tree(area, path):
            total -= size


def _prune_job_heavy(ev, job_dir, pattern):
    freed = 0
    for path, size, _mtime in _scan_files(job_dir):
        if pattern.match(path.name) and ev.delete_file('jobs', path, size):
            freed += size
    for name in _HEAVY_DIRS:
        sub = Path(job_dir) / name
        if sub.is_dir() and not sub.is_symlink():
            size = sum(s for _p, s, _m in
                       [(p, sz, m) for p, sz, m in _scan_dirs(job_dir)
                        if p == sub])
            if ev.delete_tree('jobs', sub):
                freed += size
    return freed


def _prune_jobs(ev, jobs_dir, lim, job_states):
    if job_states is None:
        return  # caller did not say what is running: touch nothing
    dirs = _scan_dirs(jobs_dir)
    if not dirs:
        return
    total = sum(size for _p, size, _m in dirs)
    info = {}
    for path, size, mtime in dirs:
        state = job_states.get(path.name)
        if isinstance(state, dict):
            status = state.get('status')
            finished = state.get('finished_at') or mtime
        else:
            status, finished = state, mtime
        info[path.name] = (path, size, mtime, status, float(finished or mtime))
    # Orphan dirs (job deleted but rmtree failed / crash): only after a
    # long grace, so a just-created job missing from a stale snapshot
    # can never be mistaken for an orphan.
    for _jid, (path, size, mtime, status, _fin) in list(info.items()):
        if status is None and ev.now - mtime > 30 * 86400 \
                and not ev.job_changed(_jid) \
                and not ev.is_protected(path):
            if ev.delete_tree('jobs', path):
                total -= size
                del info[path.name]
    # Done jobs past the grace: heavy intermediates go even under cap.
    for _jid, (path, size, mtime, status, finished) in info.items():
        if status == 'done' and ev.now - finished > lim['ttl'] \
                and not ev.job_changed(_jid) \
                and not ev.is_protected(path):
            total -= _prune_job_heavy(ev, path, _DONE_HEAVY)
    if total <= lim['cap']:
        return
    # Over cap: oldest done first (heavy, then whole dir), then oldest
    # error/cancelled regenerable files.  Running/queued/paused and
    # unknown statuses are never candidates, whatever the pressure.
    by_age = sorted(info.values(), key=lambda v: v[4])
    for path, _size, mtime, status, finished in by_age:
        if total <= lim['cap']:
            return
        if status == 'done' and ev.now - finished > lim['grace'] \
                and not ev.job_changed(path.name) \
                and not ev.is_protected(path):
            total -= _prune_job_heavy(ev, path, _DONE_HEAVY)
    for path, size, mtime, status, finished in by_age:
        if total <= lim['cap']:
            return
        if status in ('error', 'cancelled') \
                and ev.now - finished > lim['grace'] \
                and not ev.job_changed(path.name) \
                and not ev.is_protected(path):
            total -= _prune_job_heavy(ev, path, _RETRY_HEAVY)
    for path, size, mtime, status, finished in by_age:
        if total <= lim['cap']:
            return
        if status == 'done' and ev.now - finished > 86400 \
                and not ev.job_changed(path.name) \
                and not ev.is_protected(path):
            # Re-measure: heavy pruning above already shrank this dir.
            current = dict((p.name, s) for p, s, _m in _scan_dirs(jobs_dir))
            if ev.delete_tree('jobs', path):
                total -= current.get(path.name, 0)


def _inpaint_cache_roots(data_dir):
    """Where pipeline._shared_cache_dir() actually writes.

    That helper predates VDT_DATA and resolves LOCALAPPDATA/VideoDubTool
    (== DATA_DIR on Windows) or ~/.cache/video-dub-tool, so prune the
    real location plus DATA/cache/inpaint in case they ever converge.
    """
    local = os.environ.get('LOCALAPPDATA')
    base = Path(local) / APP_NAME if local else \
        Path.home() / '.cache' / 'video-dub-tool'
    roots = [base / 'cache' / 'inpaint', Path(data_dir) / 'cache' / 'inpaint']
    seen, out = set(), []
    for r in roots:
        if _norm(r) not in seen:
            seen.add(_norm(r))
            out.append(r)
    return out


def evict_caches(data_dir=None, *, protected_paths=(), job_states=None,
                 referenced_music=None, now=None, limits=None, log=None,
                 revalidate=None):
    """Enforce cache caps/TTL under the data dir.  Never raises.

    job_states: {job_id: status | {'status':, 'finished_at':}}; when
    None, job dirs are left completely alone.  referenced_music: set of
    music_id stems still referenced by some job; when None, music/ is
    left alone.  protected_paths: dirs/files of work in flight right
    now (running OCR scans, transcoding previews, background-OCR jobs).
    Returns deletion stats.
    """
    stats = {'deleted_files': 0, 'deleted_bytes': 0, 'errors': 0,
             'by_area': {}}
    try:
        if os.environ.get('VDT_CACHE_EVICT') == '0':
            return stats
        data = Path(data_dir) if data_dir else DATA_DIR
        lim = _evict_limits(limits)
        tts_root = Path(os.environ['VDT_TTS_CACHE']) \
            if os.environ.get('VDT_TTS_CACHE') else data / 'cache' / 'tts'
        inpaint_roots = _inpaint_cache_roots(data)
        ev = _Evictor([data, tts_root, *inpaint_roots], protected_paths,
                      float(now) if now is not None else _time.time(),
                      revalidate=revalidate, job_states=job_states,
                      referenced_music=referenced_music, data_dir=data)
        stats = ev.stats
        _prune_file_area(
            ev, 'tts', tts_root, lim['tts'],
            group_key=lambda n: (_TTS_GROUP.match(n).group(1)
                                 if _TTS_GROUP.match(n) else n))
        for root in inpaint_roots:
            _prune_file_area(ev, 'inpaint', root, lim['inpaint'])
        _prune_file_area(ev, 'transcript', data / 'cache' / 'transcript',
                         lim['transcript'])
        _prune_file_area(ev, 'translation', data / 'cache' / 'translation',
                         lim['translation'])
        _prune_dir_area(ev, 'previews', data / 'previews', lim['previews'])
        _prune_dir_area(ev, 'ocr_scans', data / 'ocr-scans',
                        lim['ocr_scans'])
        if referenced_music is not None:
            _prune_file_area(
                ev, 'music', data / 'music', lim['music'],
                group_key=lambda n: Path(n).stem,
                keep_stems={str(m) for m in referenced_music})
        _prune_jobs(ev, data / 'jobs', lim['jobs'], job_states)
        # Crash orphans in the data root (single files, long grace).
        for path, size, mtime in _scan_files(data):
            if ev.now - mtime <= 3600:
                continue
            if _re.match(r'^(ocr-preview-.+|config\.json\.tmp-.+|'
                         r'jobs\.json\.tmp)$', path.name):
                ev.delete_file('orphans', path, size)
        if log and stats['deleted_files']:
            try:
                log('Dọn cache: đã xóa %d file (%.1f MB) quá hạn/quá dung '
                    'lượng.' % (stats['deleted_files'],
                                stats['deleted_bytes'] / _MB))
            except Exception:
                pass
    except Exception:
        stats['errors'] = stats.get('errors', 0) + 1
    return stats
