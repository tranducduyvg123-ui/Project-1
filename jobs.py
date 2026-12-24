"""Hàng đợi công việc: lưu trạng thái ra file và xử lý lần lượt từng video."""
import contextvars, copy, hashlib, json, os, queue, re, shutil, threading, time, uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

try:
    from . import paths, settings, pipeline as P
except ImportError:  # flat-root regression/source run
    import paths, settings, pipeline as P

DATA = paths.DATA_DIR
JOBS_DIR = paths.JOBS_DIR


class Store:
    def __init__(self):
        self.lock = threading.RLock()
        self.q = queue.Queue()
        self.jobs = {}
        self.file = DATA / 'jobs.json'
        JOBS_DIR.mkdir(parents=True, exist_ok=True)
        if self.file.exists():
            try:
                raw = json.loads(self.file.read_text('utf-8'))
                self.jobs = {j['id']: j for j in raw
                             if isinstance(j, dict) and j.get('id')}
            except Exception:
                try:
                    self.file.replace(self.file.with_suffix('.json.bak'))
                except Exception:
                    pass
                self.jobs = {}
        for j in self.jobs.values():
            j.setdefault('status', 'error')
            if j['status'] in ('queued', 'running'):
                j['status'] = 'error'
                j['error'] = 'Chương trình đã tắt khi đang xử lý. Bấm Thử lại để chạy lại.'
        self._save()

    def _save(self):
        tmp = self.file.with_suffix('.tmp')
        tmp.write_text(json.dumps(list(self.jobs.values()), ensure_ascii=False), encoding='utf-8')
        tmp.replace(self.file)

    def dir(self, job_id):
        d = JOBS_DIR / job_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def create(self, source, url, options, filename=None, enqueue=True):
        jid = uuid.uuid4().hex[:10]
        job = {'id': jid, 'created': time.time(), 'source': source, 'url': url, 'file': filename,
               'title': source if url else Path(source).stem, 'options': copy.deepcopy(options), 'batch_id': (options or {}).get('batch_id'), 'settings_hash': _digest(options or {}), 'status': 'queued', 'step': None,
               'steps': ['download','transcribe','translate','dub','render'], 'progress': 0, 'stage_progress': 0, 'detail': None, 'eta_seconds': None, 'started_at': None, 'finished_at': None, 'paused': False, 'cancel_requested': False, 'meta': {}, 'log': [], 'outputs': [], 'error': None}
        with self.lock:
            self.jobs[jid] = job
            self._save()
        if enqueue:
            self.q.put(jid)
        return jid

    def update(self, jid, **kw):
        with self.lock:
            self.jobs[jid].update(kw)
            self._save()

    def log(self, jid, msg):
        with self.lock:
            lg = self.jobs[jid]['log']
            lg.append(time.strftime('%H:%M:%S ') + msg)
            del lg[:-200]
            self._save()

    def snapshot(self):
        with self.lock:
            return sorted(copy.deepcopy(list(self.jobs.values())), key=lambda j: -j['created'])

    def get(self, jid):
        with self.lock:
            j = self.jobs.get(jid)
            return copy.deepcopy(j) if j else None

    def claim(self, jid):
        """Atomically claim a queued job; stale queue entries no-op.

        Cancel leaves the old queue entry behind and retry enqueues a
        second one; without a claim both entries ran the job (duplicate
        API/TTS spend and duplicate export). Only queued/paused jobs can
        be claimed, exactly once.
        """
        with self.lock:
            j = self.jobs.get(jid)
            if not j or j.get('status') not in ('queued', 'paused'):
                return False
            if j.get('cancel_requested'):
                return False
            j['status'] = 'running'
            self._save()
            return True

    def try_complete(self, jid):
        """Atomically transition running -> done iff not paused/cancelled.

        The old tail (checkpoint(); update(status='done')) lost a cancel
        or pause requested in between: request_cancel set the flag, then
        the done update overwrote it and the job completed anyway.
        Returns False when the caller must re-checkpoint (paused) or
        honour the cancel; the flag check and the transition share the
        store lock with request_cancel/set_paused, so no race remains.
        """
        with self.lock:
            j = self.jobs.get(jid)
            if not j or j.get('status') != 'running':
                return False
            if j.get('cancel_requested') or j.get('paused'):
                return False
            j.update(status='done', step=None, progress=100,
                     stage_progress=100, detail=None, eta_seconds=0,
                     finished_at=time.time(), paused=False)
            self._save()
            return True

    def retry(self, jid):
        with self.lock:
            j = self.jobs[jid]
            if j.get('status') in ('queued', 'running'):
                return False  # double-click retry must not enqueue twice
            j.update(status='queued', step=None, progress=0, stage_progress=0, detail=None, eta_seconds=None, started_at=None, finished_at=None, paused=False, cancel_requested=False, meta={}, error=None, outputs=[], log=[])
            self._save()
        self.q.put(jid)
        return True

    def set_paused(self, jid, paused):
        with self.lock:
            j=self.jobs[jid]
            if j['status'] in ('done','error','cancelled'): raise ValueError('Job đã kết thúc.')
            j['paused']=bool(paused); self._save()
    def request_cancel(self, jid):
        with self.lock:
            j=self.jobs[jid]
            if j['status'] in ('done','error','cancelled'): raise ValueError('Job đã kết thúc.')
            j['cancel_requested']=True; j['paused']=False
            if j['status'] in ('queued','paused'):
                j.update(status='cancelled',step=None,eta_seconds=None,finished_at=time.time())
            self._save()
    def delete(self, jid):
        with self.lock:
            self.jobs.pop(jid, None)
            self._save()
        shutil.rmtree(JOBS_DIR / jid, ignore_errors=True)


store = Store()
_PROCESS_LOCK = threading.Lock()  # RAM thấp: tuyệt đối một job nặng tại một thời điểm
# Background OCR/inpaint futures by job id. Cancel/error returns while
# the thread still writes ocr-cache/cleaned files in the job dir; an
# immediate retry/delete then races it (rmtree vs write, same tmp
# names). Retry waits via requeue, delete is refused while active.
_OCR_ACTIVE = {}
_OCR_ACTIVE_LOCK = threading.Lock()


def ocr_active(jid):
    with _OCR_ACTIVE_LOCK:
        fut = _OCR_ACTIVE.get(jid)
    return bool(fut is not None and not fut.done())


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()


def _format_seconds(seconds):
    seconds = max(0.0, float(seconds or 0))
    if seconds < 60:
        return f'{seconds:.1f} giây'
    return f'{int(seconds // 60)} phút {seconds % 60:.0f} giây'


def _stage_budgets(duration_seconds):
    """Wall-clock budgets for the 1-5 minute / max-5-minute target.

    OCR runs in background, so its budget overlaps ASR/translation/TTS and
    is not added to the sequential total. Budgets are diagnostic guardrails:
    exceeding one logs immediately instead of discovering an 8-minute job
    only at render time.
    """
    dur = max(0.0, float(duration_seconds or 0))
    if dur <= 300:
        return {
            'download': 20 if dur > 60 else 10,
            'transcribe': min(60, max(20, dur * 0.25)),
            'translate': 30 if dur > 60 else 15,
            'dub': 60 if dur > 60 else 30,
            'render': 110 if dur > 60 else 45,
            # Render waits for OCR background, so its deadline must leave
            # room inside the 300s total (300s video -> 240s, not 330s).
            'ocr_background': min(240, max(90, dur * 0.8)) if dur > 60 else 90,
            'total': 300,
        }
    return {'download': 60, 'transcribe': dur * 0.35, 'translate': 60,
            'dub': dur * 0.5, 'render': dur * 0.7,
            # Real 383s video: 0.5x gave a 105s detect deadline for
            # 416 samples; coverage was 48s of 383s. OCR overlaps
            # ASR/translation/TTS, so give it 0.9x before truncating.
            'ocr_background': dur * 0.9, 'total': dur * 1.5}


def _detect_budget_seconds(ocr_budget, duration_seconds, source_size=None,
                           fps=30.0):
    """Seconds of the OCR background window detection may consume.

    The old fixed 0.72 split left only 28% for inpaint when detection
    ran long (67s of a 240s window at 300s), guaranteeing a cheap-tail
    cover. Reserve the predicted inpaint cost first and cap
    detection at what remains, so a slow detect cannot silently eat
    cover quality. The margin is x1.1, not x1.35: predicted already
    runs 8-17% over measured loop wall and the typical box was
    recalibrated to real active area, so x1.35 double-counted and
    starved detection itself -- a 300s slice hit the 106s detect cap
    during zone rescan (13/469 frames unscanned, fail-closed) while
    OCR+loop would have fit the 240s window. Plate slack absorbs
    detect overrun first; the partial-tail gate still guards cover.
    The floor keeps detection meaningful when the predicted
    inpaint alone exceeds the window (inpaint then runs partial to
    its deadline instead of detection being starved to nothing).
    """
    budget = max(0.0, float(ocr_budget or 0))
    if budget <= 0:
        return 0.0
    old_cap = max(30.0, budget * 0.72)
    dur = max(0.0, float(duration_seconds or 0))
    size = source_size if (source_size and len(source_size) == 2
                           and source_size[0] and source_size[1]) else (1280, 720)
    predicted = 0.0
    estimator = getattr(P, '_inpaint_predicted_seconds', None)
    if estimator is not None and dur > 0:
        try:
            # One typical full-duration subtitle line; real boxes are
            # unknown until detection finishes, which is exactly the
            # point of reserving before it starts.
            typical = [(0.0, dur, 0.18, 0.80, 0.65, 0.11, ((0.0, dur),))]
            predicted = float(estimator(dur, fps or 30.0, size, typical) or 0)
        except Exception:
            predicted = 0.0
    if predicted <= 0:
        return min(budget, old_cap)
    reserve = predicted * 1.1
    floor = min(old_cap, max(30.0, budget * 0.40))
    return min(budget, old_cap, max(floor, budget - reserve))


def _source_fingerprint(path):
    """Full streaming content fingerprint for cross-job cache reuse.

    Sampled head/mid/tail hashing collided for files differing outside
    the samples, reusing another video's transcript/translation cache.
    Delegates to pipeline._content_fingerprint (same SHA-256) so the
    transcript/OCR/inpaint cache keys share one memoized hash of the
    source instead of re-reading it per stage.
    """
    return P._content_fingerprint(path)


def _cache_load(path, key):
    """Đọc cache trong thư mục job; sai khóa/hỏng file thì coi như chưa có."""
    try:
        data = json.loads(Path(path).read_text('utf-8'))
        if data.get('key') != key:
            return None
        try:
            os.utime(path)  # LRU: eviction order is last use, not birth
        except Exception:
            pass
        return data['value']
    except Exception:
        return None


def _cache_save(path, key, value):
    """Lưu cache để Thử lại chạy tiếp; lỗi ghi cache không làm hỏng job."""
    try:
        path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps({'key': key, 'value': value}, ensure_ascii=False), encoding='utf-8')
        tmp.replace(path)
    except Exception:
        pass


# Export context for the running job: (output_dir_snapshot, job_id).
# export_copy keeps its historical 3-argument call shape, so the batch
# snapshot output dir (not live Settings) and the deterministic staging
# name travel through this contextvar instead of extra parameters.
_EXPORT_CONTEXT = contextvars.ContextVar('vdt_export_context', default=None)


def _final_base_name(title):
    return re.sub(r'\s+', ' ', re.sub(r'[\\/:*?"<>|\r\n\t]+', ' ', title)).strip(' .')[:80] or 'video'


def export_copy(src, title, lang):
    """Stage a finished render in the output dir under a hidden name.

    The final-named file must not exist before the whole job completes:
    previously each language was exported under its finished name
    inside the loop, so a cancel after the copy (or a later language
    failing) left a finished-looking MP4 for a cancelled/error job,
    and retry exported the same language again as ``(2)``. Now the
    copy lands as ``.vdt-staging-<job>-<lang>.mp4`` (deterministic per
    job+language, so a retry replaces its own staging file instead of
    accumulating duplicates) and publish_export() renames it to the
    readable final name only inside the atomic done transition.
    """
    ctx = _EXPORT_CONTEXT.get() or {}
    out_dir = Path(ctx['output_dir']) if ctx.get('output_dir') \
        else settings.output_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    job_id = re.sub(r'[^A-Za-z0-9_-]', '', str(ctx.get('job_id') or '')) \
        or uuid.uuid4().hex[:10]
    safe_lang = re.sub(r'[^A-Za-z0-9_-]', '', str(lang)) or 'out'
    dst = out_dir / f'.vdt-staging-{job_id}-{safe_lang}.mp4'
    # Atomic staged copy: a full disk / crash mid-copy must never leave
    # a truncated MP4 looking finished. Copy beside the destination,
    # verify the byte count, then rename; clean the partial on failure.
    tmp = out_dir / f'.{dst.name}.{uuid.uuid4().hex[:8]}.part'
    try:
        shutil.copy2(src, tmp)
        if tmp.stat().st_size != Path(src).stat().st_size:
            raise RuntimeError('Chép video thành phẩm bị thiếu dữ liệu; thử lại.')
        tmp.replace(dst)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return dst


def publish_export(staged, title, lang):
    """Rename a staged export to its final readable name, never clobbering.

    Same directory as the staged file (the snapshot output dir), so the
    rename is atomic; os.link claims the final name without overwriting
    a file that appeared after the existence check.
    """
    staged = Path(staged)
    out_dir = staged.parent
    base = _final_base_name(title)
    n = 1
    while True:
        name = f'{base} - {lang}.mp4' if n == 1 else f'{base} - {lang} ({n}).mp4'
        dst = out_dir / name
        try:
            os.link(staged, dst)
            break
        except FileExistsError:
            n += 1
            continue
        except OSError:
            # Filesystem without hard links: fall back to check+rename.
            if dst.exists():
                n += 1
                continue
            staged.replace(dst)
            return dst
    try:
        staged.unlink()
    except OSError:
        pass  # final file is published; hidden staging residue is inert
    return dst


def _publish_and_complete(jid, staged_outputs, checkpoint):
    """Atomically publish staged exports and transition running -> done.

    Publishing happens under the store lock together with the
    cancel/pause check, so a cancel either lands first (nothing is
    published, checkpoint raises) or is rejected after done; there is
    no window with a final-named file for a non-done job, and no
    done job whose files were never published. The wait loop only
    iterates while the job is still running and paused/cancel-pending,
    sleeping between checks: the old ``while not try_complete:
    checkpoint()`` spun unbounded (holding the process lock) when the
    status had changed under the job, because checkpoint only raises
    on cancel and blocks on pause.
    """
    while True:
        with store.lock:
            j = store.jobs.get(jid)
            status = (j or {}).get('status')
            if j and status == 'running' \
                    and not j.get('cancel_requested') \
                    and not j.get('paused'):
                published = []
                try:
                    outputs = []
                    for entry in staged_outputs:
                        final = publish_export(entry['staged'],
                                               entry['title'],
                                               entry['lang'])
                        published.append(final)
                        outputs.append({'lang': entry['lang'],
                                        'name': entry['name'],
                                        'size': final.stat().st_size,
                                        'path': str(final)})
                except Exception:
                    # Roll back any final names claimed in this attempt;
                    # the job stays running and the caller's error path
                    # marks it error and cleans the staging files.
                    for final in published:
                        try:
                            final.unlink(missing_ok=True)
                        except OSError:
                            pass
                    raise
                j.update(status='done', step=None, progress=100,
                         stage_progress=100, detail=None, eta_seconds=0,
                         finished_at=time.time(), paused=False,
                         outputs=outputs)
                store._save()
                return outputs
        if status != 'running':
            checkpoint()  # raises when a cancel is pending
            raise RuntimeError(
                f'Trạng thái job đã thay đổi ({status or "không còn tồn tại"}) '
                'trước khi hoàn thành; không xuất file cuối.')
        # Running but paused (checkpoint blocks) or cancel-pending
        # (checkpoint raises); sleep so a flag race can never spin.
        checkpoint()
        time.sleep(0.25)


def _validate_job_options(o):
    """Fail-closed option check for the jobs layer; error str or None.

    main.Options validates the API path, but old jobs.json rows and
    direct Store.create calls bypass it, and normalize_render_options
    silently replaces every invalid value with a default: gender
    "Male" dubbed female, a mistyped cover_region moved the manual
    blur band to the bottom, sub_position/export_speed/encoder/font/
    colours all downgraded without a word, bg_volume outside 0-1
    mixed raw. A requested setting that cannot be honoured must
    fail the job by name, never complete with a substitute.
    """
    import math as _math
    langs = o.get('langs') or []
    if not langs or any(l not in P.VOICES for l in langs):
        return 'Chưa chọn ngôn ngữ đầu ra hợp lệ; không hoàn thành job không có video xuất.'
    for _k in ('dub', 'subs', 'music_enabled', 'music_ducking',
               'sub_bold', 'sub_italic', 'sub_underline', 'sub_box',
               'ocr_diagnostics'):
        if _k in o and not isinstance(o[_k], bool):
            return f'Tùy chọn {_k} không hợp lệ ({o[_k]!r}); không xuất video sai cài đặt đã chọn.'
    if not (o.get('dub') or o.get('subs')):
        return 'Hãy bật lồng tiếng hoặc phụ đề.'
    _enums = {
        'gender': ('female', 'male'),
        'voice_profile': tuple(P.VOICE_PROFILES),
        'cover_mode': ('none', 'blur', 'ocr_bbox'),
        'cover_region': ('bottom', 'top', 'custom'),
        'aspect_ratio': ('original', '9:16', '16:9', '1:1', '4:5'),
        'aspect_mode': ('fit', 'fill', 'blur_pad'),
        'sub_position': ('bottom', 'top'),
        'export_speed': ('fast', 'balanced', 'quality'),
        'export_encoder': ('auto', 'cpu'),
    }
    for _k, _allowed in _enums.items():
        if o.get(_k) not in _allowed:
            return (f'Tùy chọn {_k} không hợp lệ: {o.get(_k)!r}; '
                    'không xuất video sai cài đặt đã chọn.')
    _ranges = {
        'bg_volume': (0, 1), 'sub_size': (8, 24), 'sub_outline': (0, 4),
        'sub_weight': (100, 900), 'sub_shadow': (0, 8),
        'sub_letter_spacing': (-2, 10), 'sub_line_spacing': (0.9, 2.0),
        'sub_scale_x': (50, 120), 'sub_box_opacity': (0, 1),
        'sub_margin_v': (0, 80), 'cover_x': (0, 96), 'cover_y': (0, 96),
        'cover_width': (4, 100), 'cover_height': (4, 60),
        'cover_opacity': (0, 1), 'cover_blur': (1, 50),
        'cover_strength': (0, 100), 'cover_sensitivity': (0, 100),
        'cover_padding': (0, 200), 'music_volume': (0, 1),
        'music_fade_in': (0, 15), 'music_fade_out': (0, 15),
        'aspect_offset_x': (-50, 50), 'aspect_offset_y': (-50, 50),
    }
    for _k, (_lo, _hi) in _ranges.items():
        _v = o.get(_k)
        if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                or not _math.isfinite(float(_v)) or not _lo <= float(_v) <= _hi:
            return (f'Tùy chọn {_k} ngoài khoảng hợp lệ: {_v!r} '
                    f'(cần {_lo}..{_hi}); không xuất video sai cài đặt đã chọn.')
    for _k in ('voice_rate', 'voice_pitch', 'voice_volume'):
        _v = o.get(_k)
        if _v is not None and (isinstance(_v, bool)
                               or not isinstance(_v, (int, float))
                               or not _math.isfinite(float(_v))
                               or not -50 <= float(_v) <= 50):
            return f'Tùy chọn {_k} không hợp lệ: {_v!r}; không xuất video sai giọng đã chọn.'
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .&'_-]{0,63}",
                        str(o.get('sub_font') or '')):
        return f"Font phụ đề không hợp lệ: {o.get('sub_font')!r}; không xuất video sai font đã chọn."
    for _k in ('sub_color', 'sub_outline_color', 'sub_shadow_color'):
        if not re.fullmatch(r'#[0-9A-Fa-f]{6}', str(o.get(_k) or '')):
            return f'Màu {_k} không hợp lệ: {o.get(_k)!r}; không xuất video sai màu đã chọn.'
    if o.get('music_enabled'):
        if float(o.get('music_volume', 0.15) or 0) <= 0:
            return 'Đã bật nhạc nền nhưng âm lượng nhạc bằng 0; tăng âm lượng hoặc tắt nhạc nền.'
        if not re.fullmatch(r'[a-f0-9]{16}', str(o.get('music_id') or '')):
            return 'Đã bật nhạc nền nhưng chưa chọn file nhạc hợp lệ.'
    if o.get('cover_mode') == 'blur' and float(o.get('cover_opacity', 1) or 0) <= 0:
        return 'Đã bật che mờ thủ công nhưng độ đục bằng 0; tăng độ đục hoặc tắt che text.'
    _locked = o.get('locked_voices') or {}
    if not isinstance(_locked, dict):
        return 'Giọng đã khóa của lô không hợp lệ; không xuất video có thể sai giọng.'
    for _lang, _voice in _locked.items():
        if _lang not in P.VOICES or _voice not in P.voice_catalog()[_lang][o['gender']]:
            return (f'Giọng đã khóa {_voice!r} không thuộc ngôn ngữ/giới '
                    'đã chọn; không xuất video sai giọng.')
    _env = o.get('env_snapshot') or {}
    if not isinstance(_env, dict):
        return 'Ảnh chụp cài đặt của lô không hợp lệ.'
    if _env.get('TRANSLATE_PROVIDER') and \
            _env['TRANSLATE_PROVIDER'] not in settings.PROVIDERS:
        return (f"Nhà cung cấp dịch không hợp lệ: "
                f"{_env['TRANSLATE_PROVIDER']!r}; không dịch bằng nhà cung cấp khác.")
    if _env.get('WHISPER_MODEL') and \
            _env['WHISPER_MODEL'] not in settings.WHISPER_MODELS:
        return f"Mô hình nhận lời không hợp lệ: {_env['WHISPER_MODEL']!r}."
    if _env.get('VDT_COOKIE_SOURCE') and _env['VDT_COOKIE_SOURCE'] not in \
            ('none', 'coccoc', 'chrome', 'edge', 'firefox', 'file'):
        return f"Nguồn cookie không hợp lệ: {_env['VDT_COOKIE_SOURCE']!r}."
    for _k in ('ocr_include_regions', 'ocr_exclude_regions'):
        _regions = o.get(_k) or []
        if not isinstance(_regions, (list, tuple)):
            return f'Vùng OCR {_k} không hợp lệ.'
        for _r in _regions:
            try:
                _x, _y, _w, _h = [float(v) for v in _r[:4]]
                _ok = (len(_r) >= 4 and all(
                    _math.isfinite(v) for v in (_x, _y, _w, _h))
                    and 0 <= _x < 1 and 0 <= _y < 1
                    and 0 < _w <= 1 - _x and 0 < _h <= 1 - _y)
            except Exception:
                _ok = False
            if not _ok:
                return (f'Vùng OCR {_k} không hợp lệ: {_r!r}; '
                        'không che text sai vùng đã chọn.')
    return None


def process(jid):
    if ocr_active(jid):
        # Previous run's OCR/inpaint thread still owns the job dir.
        threading.Timer(5.0, lambda: store.q.put(jid)).start()
        return
    if not store.claim(jid):
        return  # stale/duplicate queue entry or already finished
    job = store.get(jid)
    o = {**P.RENDER_DEFAULTS, 'langs': ['vi'], 'dub': True, 'subs': True,
         'gender': 'female', 'bg_volume': 0.12, 'voice_profile':'natural','voice_rate':0,'voice_pitch':0,'voice_volume':0, **(job.get('options') or {})}
    # Fail closed on degenerate options (old jobs.json / direct create
    # bypass main.check): langs=[] previously ran transcribe, looped
    # zero languages and marked done with zero outputs.
    _langs_raw = o.get('langs') or []
    langs = list(dict.fromkeys(
        l for l in _langs_raw if isinstance(l, str)))
    o['langs'] = langs
    _option_error = _validate_job_options(o)
    if _option_error:
        store.update(jid, status='error', error=_option_error,
                     finished_at=time.time(), paused=False)
        store.log(jid, 'Lỗi: ' + _option_error)
        return
    d = store.dir(jid)
    def log(m):
        j=store.get(jid) or {}; stage=j.get('step'); pct=j.get('stage_progress')
        store.log(jid, (f"[{stage} {round(pct or 0)}%] " if stage else '')+str(m))
    def _meta(**kw):
        j=store.get(jid) or {}; m={**(j.get('meta') or {}),**{k:v for k,v in kw.items() if v not in (None,'','?')}}
        store.update(jid,meta=m)
    _orig_log=log
    def log(m):
        s=str(m)
        mm=re.search(r'encoder=([\w.-]+).*?tỉ lệ=([^/,]+)/([^,]+)',s)
        if mm:_meta(encoder=mm.group(1),aspect=f"{mm.group(2)} · {mm.group(3)}")
        mm=re.search(r'Đang xuất \(([^)]+)\): ([\d.]+) fps, tốc độ ([^,]+), khung (\d+)',s)
        if mm:_meta(encoder=mm.group(1),fps=mm.group(2),speed=mm.group(3),frame=int(mm.group(4)))
        mm=re.search(r'Giọng thực tế đang dùng: ([^ ]+)',s) or re.search(r'Giọng thực tế: ([^.]+)\.',s)
        if mm:_meta(voice=mm.group(1))
        _orig_log(m)
    _Cancelled = P.CancelledError
    # Batch env snapshot, filled in when the job starts applying it.
    # checkpoint() re-asserts it so no mid-job Settings save (or any
    # other env writer) can leak a different provider/model/ASR/cookie
    # into stages that read os.environ live; settings.hold_env()
    # additionally defers apply_env itself, which also protects the
    # API keys the snapshot deliberately does not persist.
    _snapshot_env = {}
    def _reassert_snapshot_env():
        for _k, _v in _snapshot_env.items():
            if _v:
                if os.environ.get(_k) != _v:
                    os.environ[_k] = _v
            elif _k in os.environ:
                os.environ.pop(_k, None)
    def checkpoint():
        _reassert_snapshot_env()
        while True:
            j=store.get(jid) or {}
            if j.get('cancel_requested'): raise _Cancelled('Đã hủy theo yêu cầu.')
            if not j.get('paused'): return
            store.update(jid,eta_seconds=None); time.sleep(0.5)
            _reassert_snapshot_env()
    langs = o['langs']
    steps = ['download','transcribe','translate','dub','render']
    per_lang = ['translate'] + (['dub'] if o['dub'] else []) + ['render']
    weights={'download':10,'transcribe':25,'translate':15,'dub':30,'render':20}
    units=[('download',None),('transcribe',None)]+[(n,l) for l in langs for n in per_lang]
    total=sum(weights[n] for n,_ in units); done_weight=0.0; started=time.time(); cur=[None,None]
    stage_state={'key':None,'started':started,'frac':0.0,'advance_at':started}
    timings={}; stage_started={}; process_started=time.monotonic(); budgets={}
    # Stability first: atomic per-stage checkpoint so a crash/retry resumes
    # from validated artifacts instead of restarting (or trusting partials).
    _ckpt_path = d / 'checkpoint.json'
    _ckpt = {}
    try:
        _ckpt = json.loads(_ckpt_path.read_text('utf-8')) or {}
    except Exception:
        _ckpt = {}
    _done_stages = set(_ckpt.get('done') or [])
    def _save_ckpt(stage_key=None, status='running'):
        if stage_key: _done_stages.add(stage_key)
        try:
            tmp = _ckpt_path.with_suffix('.tmp')
            tmp.write_text(json.dumps({'done': sorted(_done_stages),
                'status': status, 'timings': timings,
                'heartbeat': time.time()}, ensure_ascii=False), 'utf-8')
            tmp.replace(_ckpt_path)
        except Exception:
            pass
    def _artifact_ok(fname, min_bytes=1024):
        try:
            f = d / fname
            return f.is_file() and f.stat().st_size >= min_bytes and P.duration(f) > 0
        except Exception:
            return False
    def report(frac=0,current=None,total_count=None,label=None):
        checkpoint()  # pause/cancel honoured inside long stages, not only between them
        frac=max(0,min(1,float(frac or 0))); overall=100*(done_weight+weights.get(cur[0],0)*frac)/max(1,total)
        now=time.time(); key=(cur[0],cur[1])
        if stage_state['key'] != key or frac < stage_state['frac']-0.001:
            stage_state.update(key=key,started=now,frac=frac,advance_at=now)
        elif frac > stage_state['frac']+0.001:
            stage_state.update(frac=frac,advance_at=now)
        stage_elapsed=max(0.01,now-stage_state['started'])
        # ETA theo tốc độ tiến triển thật của giai đoạn hiện tại. Nếu xuất đứng
        # khung hình, heartbeat làm ETA thành None thay vì giữ số cũ sai lệch.
        if frac>=0.02 and now-stage_state['advance_at']<=10:
            # Stage-local ETA + budget for future stages. Extrapolating
            # total weight from one stage inflated ETA (14m35 screenshot).
            stage_eta=stage_elapsed*(1-frac)/frac
            future=sum(budgets.get(n,0) for n,l in units if weights.get(n,0) and (n,l) not in [(cur[0],cur[1])] and units.index((n,l))>units.index((cur[0],cur[1]))) if budgets and (cur[0],cur[1]) in units else 0
            eta=int(min(stage_eta+future, budgets.get('total',900) if budgets else 900))
        else:
            eta=None
        detail={'current':current,'total':total_count,'label':label,'lang':cur[1]} if label else None
        store.update(jid,step=cur[0],progress=round(min(99,overall),1),stage_progress=round(frac*100,1),detail=detail,eta_seconds=eta,started_at=started)
    def step(name,lang=None):
        cur[0],cur[1]=name,lang; stage_started[(name,lang)]=time.monotonic(); report(0)
    def finish(name,lang=None):
        nonlocal done_weight
        elapsed=time.monotonic()-stage_started.pop((name,lang),time.monotonic())
        key=name if not lang else f'{name}:{lang}'
        timings[key]=round(timings.get(key,0)+elapsed,2)
        labels={'download':'Tải','transcribe':'Nhận lời','translate':'Dịch','dub':'Lồng tiếng','render':'Xuất video'}
        budget=budgets.get(name)
        suffix=f" / ngân sách {_format_seconds(budget)}" if budget else ''
        log(f"Thời gian {labels.get(name,name)}: {_format_seconds(elapsed)}{suffix}.")
        if budget and elapsed>budget:
            log(f"CẢNH BÁO TỐC ĐỘ: {labels.get(name,name)} vượt ngân sách {_format_seconds(elapsed-budget)}; kiểm tra GPU/mạng/cache trong log giai đoạn này.")
        _meta(timings=dict(timings),budgets=dict(budgets))
        _save_ckpt(key)
        done_weight+=weights[name]; report(1)
    def cb(name,lang=None):
        return lambda frac,current=None,total_count=None,label=None: (cur.__setitem__(0,name),cur.__setitem__(1,lang),report(frac,current,total_count,label))[2]
    ocr_pool=None; ocr_future=None; ocr_started=None; ocr_deadline=None
    ocr_result=None  # (segs, cleaned) hoisted: every language reuses it
    staged_outputs=[]  # rendered languages awaiting atomic publish
    def _cleanup_staged():
        # Cancel/error must leave no final-named artifact; staged files
        # are hidden, but remove them so retries/output dirs stay clean.
        for _entry in staged_outputs:
            try:
                Path(_entry['staged']).unlink(missing_ok=True)
            except Exception:
                pass
        staged_outputs.clear()
    _env_restore=[None]
    _export_ctx_token=[None]
    _env_held=[False]
    def _restore_env():
        before=_env_restore[0]
        if before is not None:
            for _k,_v in before.items():
                if _v is None: os.environ.pop(_k,None)
                else: os.environ[_k]=_v
            _env_restore[0]=None
        _snapshot_env.clear()
        if _export_ctx_token[0] is not None:
            _EXPORT_CONTEXT.reset(_export_ctx_token[0])
            _export_ctx_token[0]=None
        if _env_held[0]:
            _env_held[0]=False
            # Applies any Settings saved mid-job, now that this job's
            # snapshot no longer needs protection.
            settings.release_env()
    _watchdog_stop = threading.Event()
    def _watchdog():
        warned_at = 0.0
        while not _watchdog_stop.wait(15):
            idle = time.time() - stage_state['advance_at']
            _save_ckpt()
            if idle > 180 and time.time() - warned_at > 180:
                warned_at = time.time()
                log(f'WATCHDOG: giai đoạn {cur[0]} không tiến triển {idle:.0f} giây; '
                    'job vẫn được giữ, checkpoint đã lưu để thử lại không mất phần đã xong.')
    threading.Thread(target=_watchdog, daemon=True, name='vdt-watchdog').start()
    store.update(jid, status='running', error=None, steps=steps, step=None, progress=0, stage_progress=0, detail=None, eta_seconds=None, started_at=started, finished_at=None, outputs=[], meta={'aspect':f"{o.get('aspect_ratio','original')} · {o.get('aspect_mode','fit')}",'export_speed':o.get('export_speed','balanced'),'voice':('Đang chờ giọng thực tế' if o['dub'] else 'Không lồng tiếng'),'langs':langs})
    try:
        # Batch snapshot wins over live settings for the WHOLE job,
        # applied before download (cookie source) and the OCR thread,
        # and held against mid-job Settings saves: save() persists but
        # defers apply_env until this job ends, and checkpoint()
        # re-asserts the snapshot values. An empty snapshot value means
        # unset at batch creation, so a Settings change must not leak
        # in through the empty slot. Prior env is restored at job end.
        settings.hold_env(); _env_held[0]=True
        _snapshot_env.update(o.get('env_snapshot') or {})
        _env_restore[0] = {k: os.environ.get(k) for k in _snapshot_env}
        _reassert_snapshot_env()
        # Output dir is part of the batch snapshot too (main.check);
        # older/direct jobs fall back to the dir at job start, never
        # the live Settings value at export time.
        _export_ctx_token[0] = _EXPORT_CONTEXT.set({
            'output_dir': str(o.get('output_dir_snapshot')
                              or settings.output_dir()),
            'job_id': jid})
        checkpoint()
        if job['url']:
            step('download')
            existing = d / job['file'] if job.get('file') else None
            if existing and existing.is_file() and existing.stat().st_size > 0:
                name = job['file']  # Thử lại: dùng file đã tải xong, không tải lại
                # A file truncated after the download (disk/crash) is
                # still playable and would complete as a shorter
                # video; compare against the duration recorded when
                # the download finished (legacy jobs have none).
                _want_dur = float(job.get('source_duration') or 0)
                if _want_dur > 10:
                    try:
                        _got_dur = P.duration(existing)
                    except Exception:
                        _got_dur = 0
                    if _got_dur and _got_dur < _want_dur - max(2.0, 0.05 * _want_dur):
                        raise P.QualityGateError(
                            f'Video đã tải bị cụt ({_got_dur:.0f}s so với '
                            f'{_want_dur:.0f}s lúc tải xong); xóa job và '
                            'thêm lại link để tải lại.')
                log('Dùng lại video đã tải từ lần chạy trước.')
            else:
                log('Đang tải video...')
                name, title = P.download(job['url'], d, progress=cb('download'))
                try:
                    _dl_dur = P.duration(d / name)
                except Exception:
                    _dl_dur = 0
                store.update(jid, title=title, file=name,
                             source_duration=_dl_dur or None)
            finish('download')
        else:
            step('download'); name = job['file']; log('File local đã sẵn sàng, bỏ qua tải.'); finish('download')
        source = d / name
        # Admission probe before OCR/ASR/translate/TTS spend: an
        # audio-only file named .mp4, an 8K/3-hour source or a file
        # with no audio used to burn API money and fail at render.
        _admission = P.validate_input_video(
            source, require_audio=bool(o.get('dub') or o.get('subs')))
        log(f"Video đầu vào: {_admission['width']}x{_admission['height']}, "
            f"{_format_seconds(_admission['duration'])}, "
            f"{_admission['vcodec']}/{_admission['acodec'] or 'không tiếng'}.")
        # Aspect fail-closed, before any ASR/translate/TTS spend: a
        # requested ratio whose source size cannot be probed used to
        # render silently at the original aspect (aspect_filter
        # returns (None, None) on probe failure) and complete.
        _expected_size = None
        if o.get('aspect_ratio') not in (None, 'original'):
            _source_size = None
            try:
                _source_size = P._video_size(source)
            except Exception:
                _source_size = None
            if not _source_size or not _source_size[0] or not _source_size[1]:
                raise P.QualityGateError(
                    f"Đã chọn tỉ lệ {o.get('aspect_ratio')} nhưng không đọc được "
                    'kích thước video gốc; không xuất video sai tỉ lệ đã chọn. '
                    'Hãy thử file video khác.')
            _expected_size = P.aspect_output_size(_source_size, o)
            if not _expected_size:
                raise P.QualityGateError(
                    f"Đã chọn tỉ lệ {o.get('aspect_ratio')} nhưng không tính được "
                    'kích thước đầu ra; không xuất video sai tỉ lệ đã chọn.')
            log(f"Tỉ lệ đầu ra {o.get('aspect_ratio')} ({o.get('aspect_mode')}): "
                f"{_source_size[0]}x{_source_size[1]} -> "
                f"{_expected_size[0]}x{_expected_size[1]}.")
        if o.get('music_enabled'):
            mid = str(o.get('music_id') or '')
            found = [x for x in (DATA / 'music').glob(mid + '.*')
                     if x.suffix.lower() in ('.mp3', '.wav', '.m4a', '.ogg', '.flac')] if re.fullmatch(r'[a-f0-9]{16}', mid) else []
            if not found:
                raise RuntimeError('Đã bật nhạc nền nhưng không tìm thấy file nhạc đã tải lên. Hãy chọn lại file nhạc.')
            o['music_file'] = 'music' + found[0].suffix.lower()
            shutil.copy2(found[0], d / o['music_file'])
            P.validate_music_file(d / o['music_file'])
            log(f"Nhạc nền: {found[0].name}, âm lượng {round(float(o.get('music_volume', 0.15)) * 100)}%"
                + (', tự giảm khi có giọng đọc.' if o.get('music_ducking', True) else '.'))

        try:
            video_duration=P.duration(source)
        except Exception:
            video_duration=0
        budgets=_stage_budgets(video_duration)
        if video_duration:
            log(f"Mục tiêu tốc độ: video {_format_seconds(video_duration)}, tổng tối đa {_format_seconds(budgets['total'])}; ngân sách nhận lời {_format_seconds(budgets['transcribe'])}, dịch {_format_seconds(budgets['translate'])}, lồng tiếng {_format_seconds(budgets['dub'])}, xuất {_format_seconds(budgets['render'])} (OCR nền {_format_seconds(budgets['ocr_background'])} chạy song song).")
            _meta(video_duration=round(video_duration,1),budgets=dict(budgets))
        # Env snapshot was applied and held at job start (above).
        log(f"Che text gốc: chế độ {o.get('cover_mode') or 'none'}.")
        if o.get('cover_mode') == 'ocr_bbox':
            P.prewarm_lama(log=lambda m: store.log(jid, '[che text nền] ' + str(m)))
            # OCR is CPU work; ASR/translation/TTS mostly wait on GPU/network.
            # Overlap them instead of discovering OCR only at render time.
            ocr_started = time.monotonic()
            ocr_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='vdt-ocr')
            ocr_deadline = ocr_started + budgets.get('ocr_background', 90)
            # Budget split: reserve predicted inpaint first (see
            # _detect_budget_seconds); the old fixed 0.72 detection cap
            # left only 28% for inpaint when detection ran long.
            _ocr_size = None; _ocr_fps = 30.0
            try:
                _meta_probe = P.probe_video_metadata(source)
                if _meta_probe.get('width') and _meta_probe.get('height'):
                    _ocr_size = (_meta_probe['width'], _meta_probe['height'])
                if _meta_probe.get('fps'):
                    _ocr_fps = float(_meta_probe['fps'])
            except Exception:
                pass
            if _ocr_size is None:
                try:
                    _ocr_size = P._video_size(source)
                except Exception:
                    _ocr_size = None
            _detect_seconds = _detect_budget_seconds(
                budgets.get('ocr_background', 90), video_duration,
                _ocr_size, _ocr_fps)
            log(f"Ngân sách nền OCR {_format_seconds(budgets.get('ocr_background', 90))}: "
                f"dò chữ tối đa {_format_seconds(_detect_seconds)}, "
                f"dự trữ che text {_format_seconds(max(0.0, budgets.get('ocr_background', 90) - _detect_seconds))}.")
            def _ocr_then_inpaint():
                # Chain inpainting right after OCR in the background so the
                # render stage does not wait for either: both overlap
                # ASR/translation/TTS (GPU/network bound).
                detect_deadline = ocr_started + _detect_seconds
                segs = P.ocr_segments_cached(
                    d, name, dict(o),
                    lambda m: store.log(jid, '[ocr nền] ' + str(m)),
                    deadline=detect_deadline)
                store.log(jid, f'[ocr nền] Dò xong {len(segs)} vùng chữ; '
                               'bắt đầu che text tự nhiên.')
                cleaned = None
                if segs:
                    try:
                        cleaned = P.inpaint_ocr_source(
                            d, name, segs, dict(o),
                            log=lambda m: store.log(jid, '[che text nền] ' + str(m)),
                            deadline=ocr_deadline)
                    except Exception as exc:
                        store.log(jid, '[che text nền] Inpaint lỗi '
                                       f'{type(exc).__name__}: {exc}')
                        cleaned = None
                return segs, cleaned
            ocr_future = ocr_pool.submit(_ocr_then_inpaint)
            with _OCR_ACTIVE_LOCK:
                _OCR_ACTIVE[jid] = ocr_future
            log('Đang quét OCR + che text tự nhiên ở nền song song với nhận lời/dịch/lồng tiếng.')
        checkpoint(); step('transcribe')
        tkey = _digest({'source': _source_fingerprint(source),
                        'whisper': os.environ.get('WHISPER_MODEL', 'large-v3-turbo'), 'asr_backend': 'fw-word-ts-sync-v4'})
        transcript_cache = DATA / 'cache' / 'transcript' / f'{tkey}.json'
        cached = _cache_load(transcript_cache, tkey) or _cache_load(d / 'transcript-cache.json', tkey)
        _segs_from_cache = bool(cached and isinstance(cached, dict)
                                and cached.get('segs')
                                and cached.get('lang'))
        if _segs_from_cache:
            segs, src_lang = P.normalize_segments(cached['segs']), cached['lang']
            # A speechless or out-of-timeline cached transcript must
            # not fail/complete identically on every retry: evict it
            # and re-run ASR in this same run.
            _cache_bad = (
                ((o['dub'] or o['subs']) and not P._speech_segments(segs))
                or (video_duration and segs and (
                    float(segs[0]['start']) >= video_duration
                    or float(segs[-1]['end']) > video_duration + 2.0)))
            if _cache_bad:
                for _bad_cache in (transcript_cache,
                                   d / 'transcript-cache.json'):
                    try:
                        Path(_bad_cache).unlink(missing_ok=True)
                    except Exception:
                        pass
                log('Cache nhận lời không đạt kiểm tra (trống/lệch thời lượng); đã xóa và nhận lời lại.')
                _segs_from_cache = False
            else:
                log(f'Dùng lại kết quả nhận lời đã lưu: {len(segs)} câu, ngôn ngữ gốc: {src_lang}')
        if not _segs_from_cache:
            log('Đang nhận dạng lời nói (lần đầu có thể mất thời gian tải mô hình)...')
            segs, src_lang = P.transcribe(source, progress=cb('transcribe'), log=log)
            _cache_save(transcript_cache, tkey, {'segs': segs, 'lang': src_lang}); _cache_save(d / 'transcript-cache.json', tkey, {'segs': segs, 'lang': src_lang})
            log(f'Nhận được {len(segs)} câu, ngôn ngữ gốc: {src_lang}')
        finish('transcribe')
        if (o['dub'] or o['subs']) and not P._speech_segments(segs):
            if _segs_from_cache:
                # A speechless cached transcript would be reloaded on
                # every retry and fail identically forever; evict it so
                # a retry re-runs ASR instead of trusting the bad cache.
                for _bad_cache in (transcript_cache,
                                   d / 'transcript-cache.json'):
                    try:
                        Path(_bad_cache).unlink(missing_ok=True)
                    except Exception:
                        pass
            raise P.QualityGateError(
                'Không nhận được câu thoại nào nhưng lồng tiếng/phụ đề đang bật; '
                'không xuất video thiếu giọng/phụ đề. Tắt hai chức năng này '
                'nếu video thật sự không có lời.')

        for lang in langs:
            checkpoint(); step('translate',lang)
            # ASR language ID can be wrong (Spanish detected as
            # Portuguese): skipping translation then ships subtitle+
            # voice in the wrong language. Positive wrong-language
            # evidence on the transcript revokes the skip.
            _src_wrong_lang = (lang == src_lang
                               and P._transcript_wrong_language(segs, lang))
            if _src_wrong_lang:
                log(f'Nhận lời báo ngôn ngữ gốc là {P.LANG_NAMES[lang]} '
                    'nhưng nội dung có dấu hiệu ngôn ngữ khác; vẫn dịch '
                    'để không xuất phụ đề/giọng sai ngôn ngữ.')
            if lang == src_lang and not _src_wrong_lang:
                tr = segs
                log(f'Ngôn ngữ gốc đã là {P.LANG_NAMES[lang]}, bỏ qua bước dịch.')
            else:
                # Cache bản dịch theo nội dung gốc + nhà cung cấp/model: Thử lại
                # sau lỗi lồng tiếng không dịch lại (vừa tốn API vừa đổi nội dung
                # làm mất cache giọng đọc), đổi model dịch thì tự dịch mới.
                model_key = '|'.join(os.environ.get(k, '') for k in (
                    'TRANSLATE_PROVIDER', 'CLAUDE_MODEL', 'GEMINI_MODEL', 'OPENAI_MODEL',
                    'DEEPSEEK_MODEL', 'OPENROUTER_MODEL', 'CUSTOM_MODEL', 'CUSTOM_BASE_URL'))
                trkey = _digest({'segs': segs, 'lang': lang, 'models': model_key, 'sync': 'fidelity-glossary-v10-sign-namegate'})
                translation_cache = DATA / 'cache' / 'translation' / f'{trkey}.json'
                _tr_cached = _cache_load(translation_cache, trkey) or _cache_load(d / f'translation-cache-{lang}.json', trkey)
                tr = None
                if isinstance(_tr_cached, dict) \
                        and _tr_cached.get('aligned_src') == len(segs) \
                        and isinstance(_tr_cached.get('segs'), list) \
                        and len(_tr_cached['segs']) == len(segs):
                    tr = _tr_cached['segs']
                elif isinstance(_tr_cached, list) \
                        and len(_tr_cached) == len(segs):
                    tr = _tr_cached  # legacy exact-count cache
                elif _tr_cached:
                    # A merged/fragment cache with fewer lines than the
                    # source is indistinguishable from a cache that
                    # dropped half the lines and stretched the last
                    # span (zip checks then pass on the head only).
                    # Evict and retranslate in this run instead of
                    # dubbing/subtitling a partial translation.
                    for _bad_cache in (translation_cache,
                                       d / f'translation-cache-{lang}.json'):
                        try:
                            Path(_bad_cache).unlink(missing_ok=True)
                        except Exception:
                            pass
                    log('Cache dịch lệch số câu so với bản gốc; đã xóa và dịch lại để không thiếu câu.')
                if tr:
                    tr = P._canonicalize_names(P.normalize_segments(tr, resplit=False))
                    log(f'Dùng lại bản dịch {P.LANG_NAMES[lang]} đã lưu từ lần chạy trước.')
                else:
                    log(f'Đang dịch sang {P.LANG_NAMES[lang]}...')
                    # Provider-wide transient outage (HTTP 503/empty):
                    # wait and resume from the per-sentence checkpoint
                    # instead of failing the whole job (Luis 2026-12-23:
                    # job died at 31% on one 503). Auth/balance/model
                    # errors are not transient and fail immediately.
                    for _attempt in range(3):
                        try:
                            tr = P.translate(segs, lang, log, progress=cb('translate',lang), partial_cache=str(d / f'translation-partial-{lang}.json'))
                            break
                        except RuntimeError as _exc:
                            if not P._is_transient_provider_error(_exc) or _attempt == 2:
                                raise
                            _wait = (20, 45)[_attempt]
                            log(f'Nhà cung cấp dịch lỗi tạm thời ({_exc}); chờ {_wait}s rồi dịch tiếp từ checkpoint (lần {_attempt + 2}/3).')
                            # Sliced wait: pause/cancel honoured during
                            # the provider backoff, not after 20/45s.
                            _waited = 0.0
                            while _waited < _wait:
                                checkpoint()
                                time.sleep(min(0.5, _wait - _waited))
                                _waited += 0.5
                    _fallback_lines = sum(1 for _a, _b in zip(segs, tr)
                                          if _a.get('text') == _b.get('text')
                                          and re.search(r'[\u3400-\u9fff]', str(_b.get('text') or '')))
                    _unresolved = sum(1 for _a, _b in zip(segs, tr)
                                      if P._translation_issues(_a, _b.get('text'), lang)[0])
                    if _fallback_lines or _unresolved:
                        log(f'{max(_fallback_lines, _unresolved)} câu dịch chưa đạt trung thực nên không lưu cache dịch; thử lại sẽ dịch lại các câu này.')
                    else:
                        _tr_value = {'aligned_src': len(segs), 'segs': tr}
                        _cache_save(translation_cache, trkey, _tr_value); _cache_save(d / f'translation-cache-{lang}.json', trkey, _tr_value)
            if lang != src_lang or _src_wrong_lang:
                # Timeline coverage: zip() below silently truncates, so a
                # cached translation missing its tail lines used to dub/
                # subtitle only the head and still complete. Merged
                # fragments keep the span, so check span + line count.
                _tr_covers = (
                    bool(tr) and len(tr) >= max(1, len(segs) // 2)
                    and float(tr[0]['start']) <= float(segs[0]['start']) + 2.0
                    and float(tr[-1]['end']) >= float(segs[-1]['end']) - 2.0)
                if segs and not _tr_covers:
                    for _bad_cache in (translation_cache,
                                       d / f'translation-cache-{lang}.json'):
                        try:
                            Path(_bad_cache).unlink(missing_ok=True)
                        except Exception:
                            pass
                    raise P.QualityGateError(
                        f'Bản dịch thiếu câu/mất đoạn cuối '
                        f'({len(tr)}/{len(segs)} câu); không lồng tiếng/'
                        'phụ đề một phần. Cache dịch lỗi đã xóa, '
                        'bấm Thử lại để dịch lại.')
                # Same major-fidelity set as pipeline.translate()'s gate,
                # applied to cached translations too (a cached wrong
                # number/negation must not complete on retry).
                _unusable = sum(
                    1 for _a, _b in zip(segs, tr)
                    if set(P._translation_issues(_a, _b.get('text'), lang)[0])
                    & P._TRANSLATION_GATE_ISSUES)
                _agg_lang = P._wrong_language_aggregate(
                    [_b.get('text') for _b in tr], lang)
                if _agg_lang and not _unusable:
                    _unusable = len(tr)  # systematic wrong language
                # Duplicate output for different source lines (the
                # per-line issue check cannot see this; translate()'s
                # batch gate can, cached translations bypass it).
                _dup_texts = {}
                for _a, _b in zip(segs, tr):
                    _key = str(_b.get('text') or '').strip().casefold()
                    if _key:
                        _dup_texts.setdefault(_key, set()).add(
                            str(_a.get('text') or '').strip().casefold())
                _unusable += sum(1 for _srcs in _dup_texts.values()
                                 if len(_srcs) > 1)
                if _unusable:
                    # Evict the bad cached translation or every retry
                    # reloads it and fails/completes identically forever.
                    for _bad_cache in (translation_cache,
                                       d / f'translation-cache-{lang}.json'):
                        try:
                            Path(_bad_cache).unlink(missing_ok=True)
                        except Exception:
                            pass
                    raise P.QualityGateError(
                        f'Dịch còn {_unusable} câu trống/còn chữ gốc/lỗi nhà cung cấp/'
                        'sai số/mất phủ định/đổi tên/mất câu hỏi/thiếu nội dung/'
                        'sai ngôn ngữ đích/trùng câu; không lồng '
                        'tiếng/phụ đề bằng nội dung lỗi. '
                        'Cache dịch lỗi đã xóa, checkpoint câu đã dịch được giữ, '
                        'bấm Thử lại để dịch tiếp.')
            finish('translate',lang)

            wav = None
            if not o['dub']:
                step('dub',lang); finish('dub',lang)
            if o['dub']:
                checkpoint(); step('dub',lang); log(f'Đang tạo giọng đọc {P.LANG_NAMES[lang]}...')
                wav = f'dub_{lang}.wav'
                _dub_key = _digest({'tr': tr, 'lang': lang, 'gender': o.get('gender'),
                                    # Wav embeds source duration + background
                                    # audio: never reuse across sources.
                                    'source': _source_fingerprint(source),
                                    'voice': (o.get('locked_voices') or {}).get(lang),
                                    'profile': o.get('voice_profile'), 'rate': o.get('voice_rate'),
                                    'pitch': o.get('voice_pitch'), 'vol': o.get('voice_volume'),
                                    'bg': o.get('bg_volume'),
                                    'gtts_fallback': os.environ.get('GTTS_FALLBACK', '1'),
                                    'v': 'prosody-v6'})
                _dub_key_file = d / f'dub_{lang}.key'
                _dub_reuse = (f'dub:{lang}' in _done_stages and _artifact_ok(wav)
                              and _dub_key_file.is_file()
                              and _dub_key_file.read_text('utf-8').strip() == _dub_key)
                _timings_file = d / f'dub_{lang}.timings.json'
                _saved_timed = None
                if _dub_reuse:
                    try:
                        _cand_timed = json.loads(_timings_file.read_text('utf-8'))
                        # Reuse only with complete voice_end timings for
                        # every line; a missing/corrupt timings file used
                        # to silently restore the old sub/voice drift.
                        # Rebuild is cheap: TTS clips are cached per line.
                        if (isinstance(_cand_timed, list)
                                and len(_cand_timed) == len(tr)
                                and all(isinstance(_s, dict)
                                        and isinstance(_s.get('voice_end'), (int, float))
                                        and str(_s.get('text') or '') == str(_t.get('text') or '')
                                        and abs(float(_s.get('start', -99)) - float(_t['start'])) <= 0.01
                                        and abs(float(_s.get('end', -99)) - float(_t['end'])) <= 0.01
                                        and float(_t['start']) < float(_s['voice_end'])
                                        and (not video_duration
                                             or float(_s['voice_end']) <= video_duration + 1.0)
                                        for _s, _t in zip(_cand_timed, tr))):
                            _saved_timed = _cand_timed
                    except Exception:
                        _saved_timed = None
                    if _saved_timed is None:
                        _dub_reuse = False
                        log('Checkpoint giọng đọc thiếu timings đầy đủ; tạo lại '
                            'từ cache từng câu để giữ đồng bộ phụ đề/giọng.')
                def _evict_dub_checkpoint():
                    # A bad checkpoint wav must not be reused on retry:
                    # drop wav/key/timings and the done-stage mark.
                    for _bad in (d / wav, _dub_key_file, _timings_file):
                        try:
                            Path(_bad).unlink(missing_ok=True)
                        except Exception:
                            pass
                    _done_stages.discard(f'dub:{lang}')
                    _save_ckpt()
                _voice_report = None
                if _dub_reuse:
                    try:
                        _voice_report = P.validate_voice_wav(
                            d / wav, _saved_timed, video_duration)
                        tr = _saved_timed
                        log('Checkpoint: dùng lại giọng đọc đã hoàn thành từ lần chạy trước.')
                    except P.QualityGateError as _exc:
                        # Reused wav is silent/truncated/misaligned:
                        # evict and rebuild in this run (TTS clips are
                        # cached) instead of failing every retry on the
                        # same checkpoint.
                        log(f'Checkpoint giọng đọc không đạt kiểm tra '
                            f'({_exc}); đã xóa và tạo lại từ cache từng câu.')
                        _evict_dub_checkpoint()
                        _dub_reuse = False
                if not _dub_reuse:
                    _timed = P.build_dub(source, tr, lang, o['gender'], o['bg_volume'], d, d / wav, log, voice_profile=o.get('voice_profile','natural'), voice_rate=o.get('voice_rate'), voice_pitch=o.get('voice_pitch'), voice_volume=o.get('voice_volume'), locked_voice=(o.get('locked_voices') or {}).get(lang), tick=lambda c,t: cb('dub',lang)(c/max(1,t),c,t,'câu đã lồng tiếng'), checkpoint=checkpoint)
                    if _timed:
                        tr = _timed
                        try:
                            _timings_file.write_text(
                                json.dumps(_timed, ensure_ascii=False), encoding='utf-8')
                        except Exception:
                            pass
                    _dub_key_file.write_text(_dub_key, encoding='utf-8')
                    try:
                        _voice_report = P.validate_voice_wav(
                            d / wav, tr, video_duration)
                    except P.QualityGateError:
                        _evict_dub_checkpoint()
                        raise
                log(f"Kiểm tra giọng đọc đạt: {_voice_report['audible']}/"
                    f"{_voice_report['speech']} câu có tiếng, "
                    f"peak {_voice_report['peak']}, độ phủ tối thiểu "
                    f"{_voice_report.get('min_coverage', 1):.0%}.")
                finish('dub',lang)

            checkpoint(); step('render',lang); log('Đang xuất video...')
            srt = None
            if o['subs']:
                srt = f'subs_{lang}.srt'
                P.write_srt(tr, d / srt)
                _sub_report = P.validate_subtitle_file(d / srt, tr, video_duration)
                log(f"Kiểm tra phụ đề đạt: {_sub_report['cues']} câu, "
                    f"đến {_sub_report['last_end']:.1f}s.")
            out = f'out_{lang}.mp4'
            render_options = dict(o)
            if ocr_future is not None or ocr_result is not None:
                if ocr_result is None:
                    try:
                        # Remaining time from the original deadline, not a
                        # fresh budget window starting at render.
                        _wait = max(5.0, (ocr_deadline or time.monotonic())
                                    - time.monotonic() + 60)
                        # Poll instead of one blocking result(_wait):
                        # cancel/pause during the OCR wait was ignored
                        # until render's first progress callback.
                        _ocr_wait_end = time.monotonic() + _wait
                        while not ocr_future.done():
                            checkpoint()
                            if time.monotonic() > _ocr_wait_end:
                                raise TimeoutError(
                                    'OCR/che text nền quá hạn chờ')
                            time.sleep(0.25)
                        ocr_result = ocr_future.result()
                    except _Cancelled:
                        if ocr_pool is not None:
                            ocr_pool.shutdown(wait=False)
                        ocr_future = None
                        raise
                    except Exception as exc:
                        ocr_pool.shutdown(wait=False); ocr_future = None
                        raise P.QualityGateError(
                            f'OCR/che text nền lỗi ({type(exc).__name__}); '
                            'không quét lại, không xuất video còn chữ gốc. '
                            'Bấm Thử lại để chạy lại che text.') from exc
                    finally:
                        if ocr_future is not None:
                            ocr_pool.shutdown(wait=False); ocr_future = None
                    timings['ocr_background'] = round(time.monotonic() - ocr_started, 2)
                    _meta(timings=dict(timings))
                ocr_segs, cleaned = ocr_result
                render_options['_ocr_segments'] = ocr_segs
                # Background already attempted inpaint once; render must
                # never retry it (that retry added ~3 minutes and made
                # a 9m01 job). No cleaned source + boxes = render fails
                # the quality gate instead of exporting uncovered.
                render_options['_disable_inpaint'] = True
                if cleaned:
                    render_options['_cleaned_source'] = cleaned
                log(f"OCR nền xong: {len(ocr_segs)} vùng che, bản đã che: {cleaned or 'không có'}, {_format_seconds(timings.get('ocr_background', 0))} (chạy song song).")
            # Atomic output: render to .tmp, validate, then replace. A crash
            # mid-export can never leave a corrupt file looking finished.
            tmp_out = f'out_{lang}.tmp.mp4'
            (d / tmp_out).unlink(missing_ok=True)
            P.render(d, name, wav, srt, tmp_out, options=render_options, progress=cb('render',lang), log=log, checkpoint=checkpoint)
            # Geometry/fps/audio-presence are part of the request at
            # every aspect, not just a chosen ratio: original-aspect
            # output from a small first stream, a gross fps change,
            # or a subs-only export that dropped the original audio
            # all completed before. Admission already required a
            # source audio stream (dub or subs), so the output must
            # carry audio; loudness floors stay dub/music-scoped.
            _gate_size = _expected_size
            if _gate_size is None and _admission.get('display_width'):
                _gate_size = (_admission['display_width'],
                              _admission['display_height'])
            _out_report = P.validate_output_media(
                d / tmp_out, expected_duration=video_duration,
                require_audio=True,
                audible_audio=bool(o['dub'] or o.get('music_enabled')),
                segs=tr if o['dub'] else None,
                expected_size=_gate_size,
                expected_fps=_admission.get('fps') or 0)
            log(f"Kiểm tra video xuất đạt: {_out_report['width']}x{_out_report['height']}, "
                f"{_out_report['duration']:.1f}s, codec {_out_report['vcodec']}"
                + (f"/{_out_report['acodec']}, âm lượng mean {_out_report.get('mean_volume_db')} dB/max {_out_report.get('max_volume_db')} dB."
                   if _out_report.get('acodec') else '.'))
            (d / tmp_out).replace(d / out)
            finish('render',lang)
            checkpoint()  # cancel during validate/copy must not end done
            title = store.get(jid)['title']
            # Stage only: the final-named file is published for every
            # language together inside the atomic done transition, so
            # cancel/error after this copy leaves no finished-looking
            # artifact and retry cannot duplicate this language.
            staged = export_copy(d / out, title, lang)
            staged_outputs.append({'lang': lang, 'name': out,
                                   'title': title, 'staged': staged})
            checkpoint()
            # Keep dub wav until job done: it is the resume checkpoint.
            log(f'Đã xuất xong bản {lang}; sẽ lưu file cuối khi toàn bộ job hoàn thành.')
        total_elapsed = time.monotonic() - process_started
        timings['total'] = round(total_elapsed, 2); _meta(timings=dict(timings))
        breakdown = ', '.join(f"{k} {_format_seconds(v)}" for k, v in timings.items() if k != 'total')
        verdict=''
        if budgets.get('total'):
            verdict=(' Đạt mục tiêu tối đa 5 phút.' if total_elapsed<=budgets['total']
                     else f" Vượt mục tiêu {_format_seconds(total_elapsed-budgets['total'])}.")
        log(f'Tổng thời gian xử lý: {_format_seconds(total_elapsed)}' + (f' ({breakdown}).' if breakdown else '.') + verdict)
        if len(staged_outputs) != len(langs):
            raise P.QualityGateError(
                f'Chỉ xuất được {len(staged_outputs)}/{len(langs)} ngôn ngữ; '
                'không hoàn thành job thiếu video đầu ra.')
        # Atomic publish + done transition under the store lock: a
        # cancel/pause landing after the last checkpoint either blocks
        # publication or is rejected after done, and the wait loop
        # cannot busy-spin if the status changed under the job.
        outputs = _publish_and_complete(jid, staged_outputs, checkpoint)
        staged_outputs.clear()  # published; nothing left to clean up
        for _out in outputs:
            _meta(output=_out['path'], output_name=Path(_out['path']).name)
            log(f"Đã lưu: {_out['path']}")
        _watchdog_stop.set(); _save_ckpt(status='done')
        _restore_env()
        log('Hoàn thành.')
    except _Cancelled as e:
        _cleanup_staged()
        _restore_env()
        _watchdog_stop.set(); _save_ckpt(status='cancelled')
        if ocr_pool is not None: ocr_pool.shutdown(wait=False)
        store.update(jid, status='cancelled', step=None, eta_seconds=None, finished_at=time.time(), paused=False, error=None); log(str(e))
    except Exception as e:
        if (store.get(jid) or {}).get('cancel_requested'):
            _cleanup_staged()
            _restore_env()
            _watchdog_stop.set(); _save_ckpt(status='cancelled')
            if ocr_pool is not None: ocr_pool.shutdown(wait=False)
            store.update(jid, status='cancelled', step=None, eta_seconds=None, finished_at=time.time(), paused=False, error=None); log('Đã hủy theo yêu cầu.')
            return
        _cleanup_staged()
        _restore_env()
        _watchdog_stop.set(); _save_ckpt(status='error')
        if ocr_pool is not None: ocr_pool.shutdown(wait=False)
        store.update(jid, status='error', error=str(e)[:700], finished_at=time.time(), paused=False)
        log('Lỗi: ' + str(e)[:300])


_PRUNE_LOCK = threading.Lock()
_last_prune_at = [0.0]


def prune_caches(reason='', force=False, protected_paths=()):
    """Bounded cache eviction at safe points (startup / job end).

    Supplies the evictor with what it must never touch: every
    running/queued/paused job (by status), job dirs whose background
    OCR/inpaint thread is still writing, caller-protected preview/scan
    dirs, and music files referenced by any retained job (a retry
    re-copies music from DATA/music).  Throttled, and fail-safe: an
    eviction error is swallowed here and inside paths.evict_caches, so
    it can never fail or delay-fail a job.
    """
    now = time.time()
    with _PRUNE_LOCK:
        if not force and now - _last_prune_at[0] < 300:
            return {}
        _last_prune_at[0] = now
    def _live_state():
        # Cheap live read (no deepcopy of logs): revalidate may run
        # once per deletion candidate during eviction.
        with store.lock:
            jobs = list(store.jobs.values())
            job_states = {j['id']: {'status': j.get('status'),
                                    'finished_at': j.get('finished_at')}
                          for j in jobs}
            referenced_music = {
                str((j.get('options') or {}).get('music_id'))
                for j in jobs if (j.get('options') or {}).get('music_id')}
        return {
            'job_states': job_states,
            'referenced_music': referenced_music,
            'protected_paths': [JOBS_DIR / jid for jid in list(_OCR_ACTIVE)
                                if ocr_active(jid)]
                               + list(protected_paths or ()),
        }
    try:
        live = _live_state()
        # revalidate closes the snapshot race: a job retried or
        # created (referencing old music) after this snapshot must
        # not lose its source/resume/music to the stale snapshot.
        return paths.evict_caches(
            DATA, protected_paths=live['protected_paths'],
            job_states=live['job_states'],
            referenced_music=live['referenced_music'],
            revalidate=_live_state)
    except Exception:
        return {}


def worker():
    while True:
        jid = store.q.get()
        try:
            job = store.get(jid) or {}
            if job.get('paused') and job.get('status') in ('queued', 'paused'):
                # Do not head-of-line block the batch: requeue shortly.
                import threading as _th
                _th.Timer(2.0, lambda: store.q.put(jid)).start()
                continue
            with _PROCESS_LOCK:
                process(jid)
            # Job end is a safe eviction point: this job is terminal
            # (or paused/cancelled with checkpoints protected by
            # status), queued jobs stay protected by status.
            prune_caches('job-end')
        except Exception as e:  # không để luồng xử lý chết
            try:
                store.update(jid, status='error', error=str(e)[:700])
            except Exception:
                pass
