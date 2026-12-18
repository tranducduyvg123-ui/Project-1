"""Hàng đợi công việc: lưu trạng thái ra file và xử lý lần lượt từng video."""
import copy, hashlib, json, os, queue, re, shutil, threading, time, uuid
from pathlib import Path

from . import paths, settings, pipeline as P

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
                self.jobs = {j['id']: j for j in json.loads(self.file.read_text('utf-8'))}
            except Exception:
                self.jobs = {}
        for j in self.jobs.values():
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

    def create(self, source, url, options, filename=None):
        jid = uuid.uuid4().hex[:10]
        job = {'id': jid, 'created': time.time(), 'source': source, 'url': url, 'file': filename,
               'title': source if url else Path(source).stem, 'options': options, 'status': 'queued', 'step': None,
               'steps': [], 'progress': 0, 'log': [], 'outputs': [], 'error': None}
        with self.lock:
            self.jobs[jid] = job
            self._save()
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

    def retry(self, jid):
        with self.lock:
            j = self.jobs[jid]
            j.update(status='queued', step=None, progress=0, error=None, outputs=[], log=[])
            self._save()
        self.q.put(jid)

    def delete(self, jid):
        with self.lock:
            self.jobs.pop(jid, None)
            self._save()
        shutil.rmtree(JOBS_DIR / jid, ignore_errors=True)


store = Store()


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()


def _cache_load(path, key):
    """Đọc cache trong thư mục job; sai khóa/hỏng file thì coi như chưa có."""
    try:
        data = json.loads(Path(path).read_text('utf-8'))
        return data['value'] if data.get('key') == key else None
    except Exception:
        return None


def _cache_save(path, key, value):
    """Lưu cache để Thử lại chạy tiếp; lỗi ghi cache không làm hỏng job."""
    try:
        path = Path(path)
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps({'key': key, 'value': value}, ensure_ascii=False), encoding='utf-8')
        tmp.replace(path)
    except Exception:
        pass


def export_copy(src, title, lang):
    """Chép video thành phẩm ra thư mục của người dùng với tên dễ đọc."""
    out_dir = settings.output_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    base = re.sub(r'\s+', ' ', re.sub(r'[\\/:*?"<>|\r\n\t]+', ' ', title)).strip(' .')[:80] or 'video'
    dst, n = out_dir / f'{base} - {lang}.mp4', 2
    while dst.exists():
        dst = out_dir / f'{base} - {lang} ({n}).mp4'
        n += 1
    shutil.copy2(src, dst)
    return dst


def process(jid):
    job = store.get(jid)
    if not job:
        return
    o = {**P.RENDER_DEFAULTS, 'langs': ['vi'], 'dub': True, 'subs': True,
         'gender': 'female', 'bg_volume': 0.12, 'voice_profile':'natural','voice_rate':0,'voice_pitch':0,'voice_volume':0, **(job.get('options') or {})}
    d = store.dir(jid)
    log = lambda m: store.log(jid, m)
    langs = o['langs']
    steps = (['download'] if job['url'] else []) + ['transcribe'] + ['translate'] + (['dub'] if o['dub'] else []) + ['render']
    per_lang = ['translate'] + (['dub'] if o['dub'] else []) + ['render']
    total = (1 if job['url'] else 0) + 1 + len(langs) * len(per_lang)
    done = 0

    def step(name):
        store.update(jid, step=name, progress=int(100 * done / total))

    store.update(jid, status='running', error=None, steps=steps, step=None, progress=0, outputs=[])
    try:
        if job['url']:
            step('download')
            existing = d / job['file'] if job.get('file') else None
            if existing and existing.is_file() and existing.stat().st_size > 0:
                name = job['file']  # Thử lại: dùng file đã tải xong, không tải lại
                log('Dùng lại video đã tải từ lần chạy trước.')
            else:
                log('Đang tải video...')
                name, title = P.download(job['url'], d)
                store.update(jid, title=title, file=name)
            done += 1
        else:
            name = job['file']
        source = d / name
        if o.get('music_enabled'):
            mid = str(o.get('music_id') or '')
            found = [x for x in (DATA / 'music').glob(mid + '.*')
                     if x.suffix.lower() in ('.mp3', '.wav', '.m4a', '.ogg', '.flac')] if re.fullmatch(r'[a-f0-9]{16}', mid) else []
            if not found:
                raise RuntimeError('Đã bật nhạc nền nhưng không tìm thấy file nhạc đã tải lên. Hãy chọn lại file nhạc.')
            o['music_file'] = 'music' + found[0].suffix.lower()
            shutil.copy2(found[0], d / o['music_file'])
            log(f"Nhạc nền: {found[0].name}, âm lượng {round(float(o.get('music_volume', 0.15)) * 100)}%"
                + (', tự giảm khi có giọng đọc.' if o.get('music_ducking', True) else '.'))

        step('transcribe')
        tkey = _digest({'file': name, 'size': source.stat().st_size,
                        'whisper': os.environ.get('WHISPER_MODEL', 'small')})
        cached = _cache_load(d / 'transcript-cache.json', tkey)
        if cached and cached.get('segs') and cached.get('lang'):
            segs, src_lang = cached['segs'], cached['lang']
            log(f'Dùng lại kết quả nhận lời đã lưu: {len(segs)} câu, ngôn ngữ gốc: {src_lang}')
        else:
            log('Đang nhận dạng lời nói (lần đầu có thể mất thời gian tải mô hình)...')
            segs, src_lang = P.transcribe(source)
            _cache_save(d / 'transcript-cache.json', tkey, {'segs': segs, 'lang': src_lang})
            log(f'Nhận được {len(segs)} câu, ngôn ngữ gốc: {src_lang}')
        done += 1

        outputs = []
        for lang in langs:
            step('translate')
            if lang == src_lang:
                tr = segs
                log(f'Ngôn ngữ gốc đã là {P.LANG_NAMES[lang]}, bỏ qua bước dịch.')
            else:
                # Cache bản dịch theo nội dung gốc + nhà cung cấp/model: Thử lại
                # sau lỗi lồng tiếng không dịch lại (vừa tốn API vừa đổi nội dung
                # làm mất cache giọng đọc), đổi model dịch thì tự dịch mới.
                model_key = '|'.join(os.environ.get(k, '') for k in (
                    'TRANSLATE_PROVIDER', 'CLAUDE_MODEL', 'GEMINI_MODEL', 'OPENAI_MODEL',
                    'DEEPSEEK_MODEL', 'OPENROUTER_MODEL', 'CUSTOM_MODEL', 'CUSTOM_BASE_URL'))
                trkey = _digest({'segs': segs, 'lang': lang, 'models': model_key})
                tr = _cache_load(d / f'translation-cache-{lang}.json', trkey)
                if tr and len(tr) == len(segs):
                    log(f'Dùng lại bản dịch {P.LANG_NAMES[lang]} đã lưu từ lần chạy trước.')
                else:
                    log(f'Đang dịch sang {P.LANG_NAMES[lang]}...')
                    tr = P.translate(segs, lang, log)
                    _cache_save(d / f'translation-cache-{lang}.json', trkey, tr)
            done += 1

            wav = None
            if o['dub']:
                step('dub'); log(f'Đang tạo giọng đọc {P.LANG_NAMES[lang]}...')
                wav = f'dub_{lang}.wav'
                P.build_dub(source, tr, lang, o['gender'], o['bg_volume'], d, d / wav, log, voice_profile=o.get('voice_profile','natural'), voice_rate=o.get('voice_rate',0), voice_pitch=o.get('voice_pitch',0), voice_volume=o.get('voice_volume',0))
                done += 1

            step('render'); log('Đang xuất video...')
            srt = None
            if o['subs']:
                srt = f'subs_{lang}.srt'
                P.write_srt(tr, d / srt)
            out = f'out_{lang}.mp4'
            P.render(d, name, wav, srt, out, options=o)
            done += 1
            title = store.get(jid)['title']
            final = export_copy(d / out, title, lang)
            if wav:
                (d / wav).unlink(missing_ok=True)  # file âm thanh tạm khá nặng
            outputs.append({'lang': lang, 'name': out, 'size': final.stat().st_size, 'path': str(final)})
            store.update(jid, outputs=list(outputs))
            log(f'Đã lưu: {final}')
        store.update(jid, status='done', step=None, progress=100)
        log('Hoàn thành.')
    except Exception as e:
        store.update(jid, status='error', error=str(e)[:700])
        log('Lỗi: ' + str(e)[:300])


def worker():
    while True:
        jid = store.q.get()
        try:
            process(jid)
        except Exception as e:  # không để luồng xử lý chết
            try:
                store.update(jid, status='error', error=str(e)[:700])
            except Exception:
                pass
