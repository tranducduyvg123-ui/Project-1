import os, re, shutil, subprocess, sys, threading, uuid
from pathlib import Path
from typing import List, Literal, Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

try:
    from . import __version__, paths, settings  # noqa: F401
    from . import jobs, pipeline as P
except ImportError:  # flat-root regression/source run
    __version__ = 'dev'
    import paths, settings, jobs, pipeline as P
import json

app = FastAPI(title='Video Dub Tool')
# Bản đóng gói: static nằm ở _MEIPASS/static (xem VideoDubTool.spec, tránh shadow package app).
# Chạy từ mã nguồn: app/static cạnh thư mục gốc dự án.
STATIC = paths.BASE / 'static' if (paths.BASE / 'static').is_dir() else paths.BASE / 'app' / 'static'


class Options(BaseModel):
    langs: List[str] = Field(default_factory=lambda: ['vi'])
    dub: bool = True
    subs: bool = True
    gender: Literal['female', 'male'] = 'female'
    bg_volume: float = Field(0.12, ge=0, le=1)
    voice_profile: Literal['natural','warm','energetic','calm','cinematic','news','youthful','mature'] = 'natural'
    voice_rate: Optional[int] = Field(None, ge=-50, le=50)
    voice_pitch: Optional[int] = Field(None, ge=-50, le=50)
    voice_volume: Optional[int] = Field(None, ge=-50, le=50)
    # Style phụ đề mặc định: Arial Narrow trắng đậm nghiêng, viền đen dày ôm chữ
    sub_font: str = Field('Arial Narrow', max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9 .&'_-]{0,63}$")
    sub_size: int = Field(19, ge=8, le=24)
    sub_color: str = Field('#FFFFFF', pattern=r'^#[0-9A-Fa-f]{6}$')
    sub_outline_color: str = Field('#000000', pattern=r'^#[0-9A-Fa-f]{6}$')
    sub_outline: int = Field(2, ge=0, le=4)
    sub_bold: bool = True
    sub_italic: bool = True
    sub_underline: bool = False
    sub_weight: int = Field(900, ge=100, le=900)
    sub_shadow: int = Field(0, ge=0, le=8)
    sub_shadow_color: str = Field('#000000', pattern=r'^#[0-9A-Fa-f]{6}$')
    sub_letter_spacing: float = Field(0, ge=-2, le=10)
    sub_line_spacing: float = Field(1.05, ge=0.9, le=2.0)
    sub_scale_x: int = Field(90, ge=50, le=120)
    sub_box: bool = False
    sub_box_opacity: float = Field(1.0, ge=0, le=1)
    sub_position: Literal['bottom', 'top'] = 'bottom'
    sub_margin_v: int = Field(14, ge=0, le=80)
    # Che chữ/nội dung gốc
    cover_mode: Literal['none', 'blur', 'ocr_bbox'] = 'ocr_bbox'
    @field_validator('cover_mode', mode='before')
    @classmethod
    def _migrate_cover_mode(cls, v):
        if v in ('black', 'noise_inpaint', 'noise'):
            return 'blur'
        if v in ('ocr', 'smart', 'smart_cover', 'auto', 'auto_ocr'):
            return 'ocr_bbox'
        return v
    cover_region: Literal['bottom', 'top', 'custom'] = 'bottom'
    cover_x: float = Field(0, ge=0, le=96)
    cover_y: float = Field(82, ge=0, le=96)
    cover_width: float = Field(100, ge=4, le=100)
    cover_height: float = Field(15, ge=4, le=60)
    cover_opacity: float = Field(1.0, ge=0, le=1)
    cover_blur: int = Field(20, ge=1, le=50)
    cover_strength: int = Field(60, ge=0, le=100)
    cover_sensitivity: int = Field(50, ge=0, le=100)
    cover_padding: int = Field(100, ge=0, le=200)
    ocr_include_regions: list = Field(default_factory=list)
    ocr_exclude_regions: list = Field(default_factory=list)
    ocr_diagnostics: bool = False
    # Nhạc nền (mặc định tắt = hành vi cũ)
    music_enabled: bool = False
    music_id: Optional[str] = Field(None, pattern=r'^[a-f0-9]{16}$')
    music_volume: float = Field(0.15, ge=0, le=1)
    music_fade_in: float = Field(2.0, ge=0, le=15)
    music_fade_out: float = Field(3.0, ge=0, le=15)
    music_ducking: bool = True
    export_speed: Literal['fast', 'balanced', 'quality'] = 'balanced'
    aspect_ratio: Literal['original', '9:16', '16:9', '1:1', '4:5'] = 'original'
    aspect_mode: Literal['fit', 'fill', 'blur_pad'] = 'blur_pad'
    aspect_offset_x: int = Field(0, ge=-50, le=50)
    aspect_offset_y: int = Field(0, ge=-50, le=50)
    batch_id: Optional[str] = Field(None, pattern=r'^[a-f0-9]{8,32}$')
    locked_voices: dict = Field(default_factory=dict)
    env_snapshot: dict = Field(default_factory=dict)


def check(o: Options):
    o.langs = list(dict.fromkeys(o.langs or []))
    if not o.langs or any(l not in P.VOICES for l in o.langs):
        raise HTTPException(400, 'Hãy chọn ít nhất một ngôn ngữ hợp lệ.')
    # Fail closed on aspect even if Options was built bypassing the
    # Literal validation: normalize_render_options would otherwise map
    # an unknown ratio/mode to original/blur_pad and complete silently.
    if o.aspect_ratio not in ('original', '9:16', '16:9', '1:1', '4:5'):
        raise HTTPException(400, f'Tỉ lệ khung hình không hợp lệ: {o.aspect_ratio!r}.')
    if o.aspect_mode not in ('fit', 'fill', 'blur_pad'):
        raise HTTPException(400, f'Chế độ vừa khung không hợp lệ: {o.aspect_mode!r}.')
    if o.music_enabled and not o.music_id:
        raise HTTPException(400, 'Đã bật nhạc nền nhưng chưa chọn file nhạc.')
    if o.music_enabled and o.music_volume <= 0:
        raise HTTPException(400, 'Đã bật nhạc nền nhưng âm lượng nhạc bằng 0.')
    if o.cover_mode == 'blur' and o.cover_opacity <= 0:
        raise HTTPException(400, 'Đã bật che mờ thủ công nhưng độ đục bằng 0.')
    if not (o.dub or o.subs):
        raise HTTPException(400, 'Hãy bật lồng tiếng hoặc phụ đề.')
    if not shutil.which('ffmpeg'):
        raise HTTPException(400, 'Không tìm thấy ffmpeg. Hãy cài lại ứng dụng.')
    _env = {'anthropic': 'ANTHROPIC_API_KEY', 'gemini': 'GEMINI_API_KEY', 'openai': 'OPENAI_API_KEY',
            'deepseek': 'DEEPSEEK_API_KEY', 'openrouter': 'OPENROUTER_API_KEY', 'custom': 'CUSTOM_API_KEY'}
    _key_field = {'anthropic': 'api_key', 'gemini': 'gemini_api_key',
                  'openai': 'openai_api_key', 'deepseek': 'deepseek_api_key',
                  'openrouter': 'openrouter_api_key', 'custom': 'custom_api_key'}
    _cfg = settings.get()
    _prov = _cfg['provider']
    # Saved settings are the source of truth, not os.environ: while a
    # job runs, apply_env is deferred, so env still holds the running
    # job's snapshot and must not misjudge a newly submitted batch.
    if not (_cfg.get(_key_field.get(_prov, 'api_key'))
            or os.environ.get(_env.get(_prov, 'ANTHROPIC_API_KEY'))):
        raise HTTPException(400, f'Chưa nhập khóa API {_prov} nên chưa dịch được. Mở Cài đặt để nhập khóa.')
    if _prov == 'custom' and not _cfg['custom_base_url']:
        raise HTTPException(400, 'Chưa nhập Base URL cho nhà cung cấp Custom trong Cài đặt.')
    data = o.model_dump()
    # One immutable settings snapshot for the whole batch: resolve the exact
    # voice per language/gender/profile once; every job in the batch reuses
    # it even if the UI/settings change while the queue is running.
    data['batch_id'] = data.get('batch_id') or uuid.uuid4().hex[:16]
    data['locked_voices'] = {
        lang: P._voice_candidates(lang, data['gender'], profile=data['voice_profile'])[0]
        for lang in data['langs']}
    # Snapshot provider/model/ASR/cookie env from saved settings (not
    # os.environ, which a running job may be holding at its own
    # snapshot): changing Settings mid-batch must not change later
    # videos in the same batch, and a batch submitted mid-job must
    # still get the settings the user just saved. Keys themselves are
    # never persisted into jobs.json; the running job's env hold keeps
    # a mid-job key change from leaking into it, and the deferred
    # apply lands before the next job starts.
    data['env_snapshot'] = {
        'TRANSLATE_PROVIDER': _cfg['provider'],
        'CLAUDE_MODEL': _cfg['claude_model'],
        'GEMINI_MODEL': _cfg['gemini_model'],
        'OPENAI_MODEL': _cfg['openai_model'],
        'DEEPSEEK_MODEL': _cfg['deepseek_model'],
        'OPENROUTER_MODEL': _cfg['openrouter_model'],
        'CUSTOM_MODEL': _cfg['custom_model'],
        'CUSTOM_BASE_URL': _cfg['custom_base_url'],
        'WHISPER_MODEL': _cfg['whisper_model'],
        'VDT_COOKIE_SOURCE': _cfg.get('cookie_source', 'none'),
        'VDT_COOKIE_PROFILE': _cfg.get('cookie_profile', 'Default'),
        'VDT_COOKIE_FILE': str(paths.DATA_DIR / 'cookies.txt'),
        'GTTS_FALLBACK': os.environ.get('GTTS_FALLBACK', ''),
    }
    # Output dir is part of the batch snapshot: export must not read
    # the live Settings value at copy time.
    data['output_dir_snapshot'] = str(settings.output_dir())
    # Resolve profile tuning once so API-only callers get the preset too.
    _t = P.voice_tuning(data['voice_profile'], data.get('voice_rate'),
                        data.get('voice_pitch'), data.get('voice_volume'))
    data['voice_rate'], data['voice_pitch'], data['voice_volume'] = _t['rate'], _t['pitch'], _t['volume']
    return data


def _prune_caches_bg(force=False):
    """Cache eviction off the request path, protecting live work.

    Running OCR scans and transcoding previews are passed as protected
    paths; jobs.prune_caches adds running/queued/paused jobs and
    background-OCR job dirs.  Fail-safe by construction (see
    paths.evict_caches): a prune error never reaches the UI or a job.
    """
    def run():
        try:
            protected = []
            with _OCR_SCANS_LOCK:
                protected += [paths.DATA_DIR / 'ocr-scans' / e['id']
                              for e in _OCR_SCANS.values()
                              if e.get('status') == 'running']
            with _preview_lock:
                protected += [paths.DATA_DIR / 'previews' / pid
                              for pid, st in _preview_state.items()
                              if st.get('status') == 'transcoding']
            jobs.prune_caches('main', force=force,
                              protected_paths=protected)
        except Exception:
            pass
    threading.Thread(target=run, daemon=True,
                     name='vdt-cache-evict').start()


@app.on_event('startup')
def start():
    settings.load()
    threading.Thread(target=jobs.worker, daemon=True).start()
    # Reclaim previews/scans/caches orphaned by previous runs (the
    # in-memory scan registry starts empty, so old scan dirs were
    # previously never deleted).  Background: never blocks startup.
    _prune_caches_bg(force=True)


@app.get('/api/fonts')
def fonts():
    # Font gợi ý có dấu Romania/Việt + font thật trên máy (đã lọc tên an toàn).
    return {'fonts': P.available_subtitle_fonts()}


# ---------- cấu hình và cài đặt ----------
@app.get('/api/config')
def config():
    c = settings.get()
    _env = {'anthropic': 'ANTHROPIC_API_KEY', 'gemini': 'GEMINI_API_KEY', 'openai': 'OPENAI_API_KEY',
            'deepseek': 'DEEPSEEK_API_KEY', 'openrouter': 'OPENROUTER_API_KEY', 'custom': 'CUSTOM_API_KEY'}
    return {'ffmpeg': bool(shutil.which('ffmpeg')), 'provider': c['provider'],
            'ai_key': bool(os.environ.get(_env.get(c['provider'], 'ANTHROPIC_API_KEY'))),
            'voice_gender': c.get('voice_gender','female'), 'version': __version__, 'langs': [{'code': c, 'name': P.LANG_NAMES[c]} for c in P.VOICES]}


@app.get('/api/settings')
def get_settings():
    c = settings.get()
    def hint(env):
        k = os.environ.get(env, '')
        return bool(k), (('…' + k[-4:]) if len(k) > 8 else '')
    out = {'provider': c['provider'], 'voice_gender': c.get('voice_gender','female'), 'whisper_model': c['whisper_model'],
           'whisper_models': settings.WHISPER_MODELS, 'output_dir': str(settings.output_dir()),
           'data_dir': str(paths.DATA_DIR), 'version': __version__,
           'cookie_source': c.get('cookie_source', 'none'), 'cookie_profile': c.get('cookie_profile', 'Default'),
           'coccoc_profiles': P.coccoc_profiles(),
           'has_cookie_file': (paths.DATA_DIR / 'cookies.txt').is_file()}
    for name, env in [('anthropic', 'ANTHROPIC_API_KEY'), ('gemini', 'GEMINI_API_KEY'),
                      ('openai', 'OPENAI_API_KEY'), ('deepseek', 'DEEPSEEK_API_KEY'),
                      ('openrouter', 'OPENROUTER_API_KEY'), ('custom', 'CUSTOM_API_KEY')]:
        out[f'has_{name}_key'], out[f'{name}_key_hint'] = hint(env)
    out['has_key'], out['key_hint'] = out['has_anthropic_key'], out['anthropic_key_hint']
    for f in ('claude_model', 'gemini_model', 'openai_model', 'deepseek_model',
              'openrouter_model', 'custom_model', 'custom_base_url'):
        out[f] = c[f]
    return out


class SettingsIn(BaseModel):
    api_key: Optional[str] = None  # None: giữ nguyên, chuỗi rỗng: xóa khóa
    whisper_model: Literal['large-v3-turbo', 'distil-large-v3', 'tiny', 'base', 'small', 'medium', 'large-v3'] = 'large-v3-turbo'
    provider: Literal['anthropic', 'gemini', 'openai', 'deepseek', 'openrouter', 'custom'] = 'anthropic'
    gemini_api_key: Optional[str] = None
    openai_api_key: Optional[str] = None
    deepseek_api_key: Optional[str] = None
    openrouter_api_key: Optional[str] = None
    custom_api_key: Optional[str] = None
    claude_model: str = Field('claude-sonnet-5-5', min_length=3, max_length=80, pattern=r'^[A-Za-z0-9._-]+$')
    gemini_model: str = Field('gemini-2.5-flash', min_length=3, max_length=80, pattern=r'^[A-Za-z0-9._-]+$')
    openai_model: str = Field('gpt-4o-mini', min_length=2, max_length=120, pattern=r'^[^\s]+$')
    deepseek_model: str = Field('deepseek-flash', min_length=2, max_length=120, pattern=r'^[^\s]+$')
    openrouter_model: str = Field('openai/gpt-4o-mini', min_length=2, max_length=160, pattern=r'^[^\s]+$')
    custom_model: str = Field('', max_length=160, pattern=r'^[^\s]*$')
    custom_base_url: str = Field('', max_length=300)
    output_dir: str = ''
    cookie_source: Literal['none', 'coccoc', 'chrome', 'edge', 'firefox', 'file'] = 'none'
    cookie_profile: str = 'Default'

    # Regression: dropdown profile trống (profile đã lưu không còn trong danh
    # sách) từng gửi cookie_profile='' làm POST /api/settings trả 422, nên
    # nút Kiểm tra khóa chết trước khi kịp gọi API và UI hiện [object Object].
    # Giá trị trống/không hợp lệ phải về Default thay vì chặn lưu cài đặt.
    @field_validator('cookie_profile', mode='before')
    @classmethod
    def _cookie_profile_default(cls, v):
        v = str(v or '').strip()
        return v if re.fullmatch(r'Default|Profile \d+|Guest Profile', v) else 'Default'

    @field_validator('deepseek_model', mode='before')
    @classmethod
    def _deepseek_model_current(cls, v):
        v = str(v or '').strip()
        if v in ('deepseek-chat', 'deepseek-reasoner', ''):
            return 'deepseek-flash'  # tên cũ đã khai tử 24/07/2026
        return v

    # Trường không liên quan tới khóa (cookie/whisper/provider cũ) không được
    # chặn lưu cài đặt: test-key lưu trước rồi mới gọi API, một giá trị rỗng
    # ở dropdown từng làm mọi nhà cung cấp (DeepSeek, Gemini...) đều lỗi 422.
    @field_validator('provider', mode='before')
    @classmethod
    def _provider_default(cls, v):
        v = str(v or '').strip()
        return v if v in settings.PROVIDERS else 'anthropic'

    @field_validator('whisper_model', mode='before')
    @classmethod
    def _whisper_default(cls, v):
        v = str(v or '').strip()
        return v if v in settings.WHISPER_MODELS else 'large-v3-turbo'

    @field_validator('cookie_source', mode='before')
    @classmethod
    def _cookie_source_default(cls, v):
        v = str(v or '').strip()
        return v if v in ('none', 'coccoc', 'chrome', 'edge', 'firefox', 'file') else 'none'

    @field_validator('claude_model', 'gemini_model', 'openai_model',
                     'openrouter_model', mode='before')
    @classmethod
    def _model_not_empty(cls, v, info):
        defaults = {'claude_model': 'claude-sonnet-5-5',
                    'gemini_model': 'gemini-2.5-flash',
                    'openai_model': 'gpt-4o-mini',
                    'openrouter_model': 'openai/gpt-4o-mini'}
        return str(v or '').strip() or defaults[info.field_name]


class VoiceGenderIn(BaseModel):
    gender: Literal['female', 'male']

@app.post('/api/voice-gender')
def save_voice_gender(body: VoiceGenderIn):
    settings.save(voice_gender=body.gender)
    return {'ok': True, 'voice_gender': body.gender}

@app.post('/api/cookies')
def upload_cookies(file: UploadFile = File(...)):
    """Nhập cookies.txt (Netscape) lưu cục bộ; không trả/ghi giá trị cookie."""
    data = file.file.read(2 * 1024 * 1024 + 1)
    if len(data) > 2 * 1024 * 1024:
        raise HTTPException(400, 'File cookies.txt quá lớn (tối đa 2 MB).')
    try:
        text = data.decode('utf-8')
    except Exception:
        raise HTTPException(400, 'File cookies.txt không phải văn bản UTF-8.')
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.startswith('#')]
    if not lines or not any(len(ln.split('\t')) >= 7 for ln in lines):
        raise HTTPException(400, 'File không đúng định dạng cookies.txt (Netscape). '
                                 'Hãy xuất bằng tiện ích xuất cookie rồi nhập lại.')
    dest = paths.DATA_DIR / 'cookies.txt'
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text, encoding='utf-8')
    try:
        dest.chmod(0o600)
    except Exception:
        pass
    settings.save(cookie_source='file')
    return {'ok': True, 'cookie_source': 'file', 'has_cookie_file': True}


class CookieTestIn(BaseModel):
    source: Literal['none', 'coccoc', 'chrome', 'edge', 'firefox', 'file'] = 'none'
    profile: str = 'Default'

    @field_validator('profile', mode='before')
    @classmethod
    def _profile_default(cls, v):
        v = str(v or '').strip()
        return v if re.fullmatch(r'Default|Profile \d+|Guest Profile', v) else 'Default'


@app.post('/api/cookies/test')
def test_cookies(body: CookieTestIn):
    """Kiểm tra nguồn cookie; chỉ trả số lượng/mã lỗi, không trả giá trị cookie."""
    return P.test_cookie_source(body.source, body.profile,
                                str(paths.DATA_DIR / 'cookies.txt'))


@app.post('/api/settings')
def save_settings(s: SettingsIn):
    out = s.output_dir.strip()
    if out:
        try:
            Path(out).mkdir(parents=True, exist_ok=True)
            probe = Path(out) / '.write_test'
            probe.write_text('x'); probe.unlink()
        except Exception:
            raise HTTPException(400, 'Không ghi được vào thư mục xuất. Hãy chọn thư mục khác.')
    if s.custom_base_url.strip() and not re.match(r'^https?://[^\s]+$', s.custom_base_url.strip()):
        raise HTTPException(400, 'Base URL Custom phải bắt đầu bằng http:// hoặc https://')
    changes = {'provider': s.provider, 'whisper_model': s.whisper_model, 'output_dir': out,
               'claude_model': s.claude_model.strip(), 'gemini_model': s.gemini_model.strip(),
               'openai_model': s.openai_model.strip(), 'deepseek_model': s.deepseek_model.strip(),
               'openrouter_model': s.openrouter_model.strip(), 'custom_model': s.custom_model.strip(),
               'custom_base_url': s.custom_base_url.strip().rstrip('/'), 'cookie_source': s.cookie_source,
               'cookie_profile': s.cookie_profile}
    for f in ('api_key', 'gemini_api_key', 'openai_api_key', 'deepseek_api_key',
              'openrouter_api_key', 'custom_api_key'):
        v = getattr(s, f)
        if v is not None:
            changes[f] = v.strip()
    settings.save(**changes)
    return {'ok': True}


@app.post('/api/settings/test-key')
def test_key():
    provider = settings.get()['provider']
    try:
        P.provider_generate('Trả lời ngắn gọn.', 'ok', max_tokens=64)
        return {'ok': True, 'message': f'Khóa {provider} hoạt động tốt.'}
    except Exception as e:
        # provider_generate maps provider errors to safe Vietnamese messages
        # without keys; never echo raw SDK/HTTP bodies to the UI.
        msg = str(e).strip()[:220]
        if not msg or '[object Object]' in msg:
            msg = f'Không kiểm tra được khóa {provider}. Thử lại sau.'
        return {'ok': False, 'message': msg}


MUSIC_EXTS = ('.mp3', '.wav', '.m4a', '.ogg', '.flac')
MUSIC_MAX_BYTES = 50 * 1024 * 1024


@app.post('/api/music')
def upload_music(file: UploadFile = File(...)):
    """Lưu file nhạc nền dùng chung; trả music_id để gắn vào options của job."""
    ext = Path(file.filename or '').suffix.lower()
    if ext not in MUSIC_EXTS:
        raise HTTPException(400, 'File nhạc phải là mp3, wav, m4a, ogg hoặc flac.')
    music_dir = paths.DATA_DIR / 'music'
    music_dir.mkdir(parents=True, exist_ok=True)
    mid = uuid.uuid4().hex[:16]
    dst = music_dir / f'{mid}{ext}'
    size = 0
    try:
        with open(dst, 'wb') as out:
            while True:
                chunk = file.file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MUSIC_MAX_BYTES:
                    raise HTTPException(400, 'File nhạc quá lớn (tối đa 50 MB).')
                out.write(chunk)
        if size < 1024:
            raise HTTPException(400, 'File nhạc trống hoặc quá nhỏ.')
        probe = subprocess.run(
            ['ffprobe', '-v', 'error', '-select_streams', 'a', '-show_entries',
             'stream=codec_type', '-of', 'csv=p=0', str(dst)],
            capture_output=True, timeout=30, **P.hidden_subprocess_kwargs())
        if b'audio' not in probe.stdout:
            raise HTTPException(400, 'File không chứa âm thanh hợp lệ.')
    except HTTPException:
        dst.unlink(missing_ok=True)
        raise
    except Exception:
        dst.unlink(missing_ok=True)
        raise HTTPException(400, 'Không đọc được file nhạc. Hãy thử file khác.')
    return {'music_id': mid, 'name': Path(file.filename or '').name, 'size': size}


class VoicePreview(BaseModel):
    lang: str = 'vi'; gender: Literal['female','male'] = 'female'
    voice_profile: Literal['natural','warm','energetic','calm','cinematic','news','youthful','mature'] = 'natural'
    voice_rate: int = Field(0, ge=-50, le=50); voice_pitch: int = Field(0, ge=-50, le=50); voice_volume: int = Field(0, ge=-50, le=50)

@app.post('/api/voice-preview')
def voice_preview(body: VoicePreview):
    if body.lang not in P.VOICES: raise HTTPException(400,'Ngôn ngữ không hợp lệ.')
    samples={'vi':'Xin chào, đây là giọng đọc mẫu.','en':'Hello, this is a voice preview.','ro':'Bună ziua, aceasta este o mostră de voce.'}
    out=paths.DATA_DIR/'voice-preview.mp3'; out.unlink(missing_ok=True)
    cand=P._voice_candidates(body.lang,body.gender,profile=body.voice_profile)
    try:
        used=P.synth(samples.get(body.lang,samples['en']),cand[0],out,voices=cand,lang=body.lang,gender=body.gender,
                tuning=P.voice_tuning(body.voice_profile,body.voice_rate,body.voice_pitch,body.voice_volume))
    except Exception as e: raise HTTPException(502,f'Không tạo được giọng mẫu: {str(e)[:200]}')
    return FileResponse(out,media_type='audio/mpeg',filename='voice-preview.mp3',headers={'X-Actual-Voice':','.join(sorted(P._voice_set(used))),'X-Selected-Gender':body.gender})

@app.post('/api/ocr-preview')
def ocr_preview(file: UploadFile = File(...), sensitivity: int = Form(70), padding: int = Form(100)):
    """Preview sanitized OCR boxes on one frame captured from a local video."""
    ext = Path(file.filename or '').suffix.lower()
    if ext not in ('.jpg', '.jpeg', '.png', '.webp'):
        raise HTTPException(400, 'Khung xem trước OCR phải là ảnh jpg, png hoặc webp.')
    if not 0 <= sensitivity <= 100:
        raise HTTPException(400, 'Độ nhạy OCR phải từ 0 đến 100.')
    tmp = paths.DATA_DIR / f'ocr-preview-{uuid.uuid4().hex}{ext}'
    size = 0
    try:
        with open(tmp, 'wb') as out:
            while True:
                chunk = file.file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > 8 * 1024 * 1024:
                    raise HTTPException(400, 'Khung xem trước OCR quá lớn (tối đa 8 MB).')
                out.write(chunk)
        if size < 1024:
            raise HTTPException(400, 'Khung xem trước OCR trống hoặc quá nhỏ.')
        boxes = P.ocr_preview_image(tmp, sensitivity=sensitivity, padding=max(0, min(200, padding)))
        return {'boxes': boxes, 'count': len(boxes)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, f'Không dò được chữ trên khung xem trước: {str(e)[:180]}')
    finally:
        tmp.unlink(missing_ok=True)


def _save_upload_capped(fileobj, dst, max_bytes, label='Video'):
    """Stream an upload to disk with a hard byte cap (no unbounded copy).

    Returns bytes written; raises HTTPException(400) past the cap so a
    multi-GB file cannot fill the disk before admission ever probes it.
    """
    size = 0
    with open(dst, 'wb') as out:
        while True:
            chunk = fileobj.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > max_bytes:
                raise HTTPException(
                    400, f'{label} quá lớn (tối đa '
                    f'{max_bytes / 1024 ** 3:.0f} GB). Hãy cắt/nén video '
                    'rồi thử lại.')
            out.write(chunk)
    return size


# ---------- OCR Auto Scan & Smart Blur (background) ----------
_OCR_SCANS = {}
_OCR_SCANS_LOCK = threading.Lock()
_OCR_SCAN_MAX_BYTES = 4 * 1024 * 1024 * 1024


def _ocr_scan_dir(scan_id):
    if not re.fullmatch(r'[a-f0-9]{32}', scan_id or ''):
        raise HTTPException(404, 'Không tìm thấy phiên quét OCR.')
    return paths.DATA_DIR / 'ocr-scans' / scan_id


def _ocr_scan_snapshot(entry):
    out = {k: entry.get(k) for k in
           ('id', 'name', 'status', 'stage', 'stage_label', 'percent',
            'message', 'error', 'attempt')}
    result = entry.get('result')
    if result:
        result = json.loads(json.dumps(result))
        for preview in result.get('previews') or []:
            for side in ('before', 'after'):
                preview[side + '_url'] = (
                    f"/api/ocr-scan/{entry['id']}/preview/{preview[side]}")
        out['result'] = result
    return out


def _run_ocr_scan(scan_id):
    with _OCR_SCANS_LOCK:
        entry = _OCR_SCANS.get(scan_id)
        if not entry:
            return
        source, options, timeout = entry['source'], entry['options'], entry['timeout']
        cancel_event = entry.setdefault('cancel_event', threading.Event())
    labels = dict(P.OCR_SCAN_STAGES)

    def progress(stage, percent, message):
        with _OCR_SCANS_LOCK:
            current = _OCR_SCANS.get(scan_id)
            if current:
                current.update(stage=stage, stage_label=labels.get(stage, stage),
                               percent=percent, message=message)
    try:
        result = P.ocr_scan_video(source, _ocr_scan_dir(scan_id), options,
                                  progress=progress,
                                  timeout=timeout or None,
                                  cancel_event=cancel_event)
        with _OCR_SCANS_LOCK:
            entry = _OCR_SCANS.get(scan_id)
            if entry:
                entry.update(status='done', stage='preview_ready',
                             stage_label=labels['preview_ready'], percent=100,
                             message='Preview Ready', result=result, error='')
    except Exception as exc:
        with _OCR_SCANS_LOCK:
            entry = _OCR_SCANS.get(scan_id)
            if entry:
                cancelled = cancel_event.is_set()
                entry.update(status='cancelled' if cancelled else 'error', result=None,
                             error=str(exc)[:300] or 'Quét OCR thất bại. Hãy bấm Quét lại.',
                             message='Quét OCR đã bị hủy.' if cancelled else 'Quét OCR chưa xong.')


def _start_ocr_scan(entry):
    entry['cancel_event'] = threading.Event()
    entry.update(status='running', stage='initializing',
                 stage_label='Initializing', percent=0,
                 message='Đang khởi tạo quét OCR…', error='', result=None)
    threading.Thread(target=_run_ocr_scan, args=(entry['id'],),
                     daemon=True).start()


@app.post('/api/ocr-scan')
def create_ocr_scan(file: UploadFile = File(...),
                    sensitivity: int = Form(70), padding: int = Form(100),
                    strength: int = Form(60),
                    timeout: float = Form(0)):
    """SCAN OCR: upload one local video, scan in background, poll status."""
    ext = Path(file.filename or '').suffix.lower()
    if ext not in ('.mp4', '.mov', '.mkv', '.webm', '.avi'):
        raise HTTPException(400, 'SCAN OCR chỉ nhận file video mp4/mov/mkv/webm/avi.')
    scan_id = uuid.uuid4().hex
    scan_dir = _ocr_scan_dir(scan_id)
    scan_dir.mkdir(parents=True, exist_ok=True)
    source = scan_dir / f'source{ext}'
    try:
        size = _save_upload_capped(file.file, source,
                                   min(_OCR_SCAN_MAX_BYTES,
                                       P.input_max_bytes()),
                                   'Video quét OCR')
        if size < 1024:
            raise HTTPException(400, 'File video trống hoặc quá nhỏ.')
        # Admission probe: audio-only/image-as-video must not start a
        # background OCR scan (audio not required for OCR itself).
        try:
            P.validate_input_video(source, require_audio=False)
        except P.QualityGateError as exc:
            raise HTTPException(400, str(exc))
    except HTTPException:
        shutil.rmtree(scan_dir, ignore_errors=True)
        raise
    entry = {'id': scan_id, 'name': Path(file.filename or 'video').name,
             'source': str(source), 'attempt': 1,
             'options': {'cover_sensitivity': sensitivity,
                         'cover_padding': padding,
                         'cover_strength': strength},
             'timeout': timeout if timeout and timeout > 0 else 0}
    with _OCR_SCANS_LOCK:
        _OCR_SCANS[scan_id] = entry
        # Keep only the newest few scans on disk (local app, 8 GB RAM/disk).
        finished = [e for e in _OCR_SCANS.values()
                    if e['id'] != scan_id and e.get('status') != 'running']
        for old in finished[:-4]:
            _OCR_SCANS.pop(old['id'], None)
            shutil.rmtree(paths.DATA_DIR / 'ocr-scans' / old['id'],
                          ignore_errors=True)
    _start_ocr_scan(entry)
    _prune_caches_bg()  # bound ocr-scans/ incl. restart orphans
    return _ocr_scan_snapshot(entry)


@app.get('/api/ocr-scan/{scan_id}')
def get_ocr_scan(scan_id: str):
    with _OCR_SCANS_LOCK:
        entry = _OCR_SCANS.get(scan_id)
        if not entry:
            raise HTTPException(404, 'Không tìm thấy phiên quét OCR.')
        return _ocr_scan_snapshot(entry)


@app.post('/api/ocr-scan/{scan_id}/retry')
def retry_ocr_scan(scan_id: str):
    with _OCR_SCANS_LOCK:
        entry = _OCR_SCANS.get(scan_id)
        if not entry:
            raise HTTPException(404, 'Không tìm thấy phiên quét OCR.')
        if entry.get('status') == 'running':
            raise HTTPException(409, 'Đang quét OCR, hãy chờ xong rồi quét lại.')
        entry['attempt'] = int(entry.get('attempt') or 1) + 1
    _start_ocr_scan(entry)
    _prune_caches_bg()  # bound ocr-scans/ incl. restart orphans
    return _ocr_scan_snapshot(entry)


@app.post('/api/ocr-scan/{scan_id}/cancel')
def cancel_ocr_scan(scan_id: str):
    with _OCR_SCANS_LOCK:
        entry = _OCR_SCANS.get(scan_id)
        if not entry:
            raise HTTPException(404, 'Không tìm thấy phiên quét OCR.')
        if entry.get('status') == 'running':
            entry.setdefault('cancel_event', threading.Event()).set()
            entry.update(message='Đang hủy quét OCR…')
    return _ocr_scan_snapshot(entry)


@app.get('/api/ocr-scan/{scan_id}/preview/{name}')
def ocr_scan_preview(scan_id: str, name: str):
    if not re.fullmatch(r'preview-\d+-(before|after)\.jpg', name or ''):
        raise HTTPException(404, 'Không tìm thấy ảnh xem trước OCR.')
    preview = _ocr_scan_dir(scan_id) / 'previews' / name
    if not preview.is_file():
        raise HTTPException(404, 'Không tìm thấy ảnh xem trước OCR.')
    return FileResponse(preview, media_type='image/jpeg')


# ---------- công việc ----------
@app.get('/api/jobs')
def list_jobs():
    return jobs.store.snapshot()


class NewJobs(BaseModel):
    urls: List[str]
    options: Options = Options()


@app.post('/api/jobs')
def create_jobs(body: NewJobs):
    opts = check(body.options)
    urls = []
    for u in body.urls:
        found = re.findall(r'https?://[^\s]+', u or '')
        urls.extend(found if found else ([u.strip()] if u.strip() else []))
    if not urls:
        raise HTTPException(400, 'Chưa có link nào.')
    if any(not re.match(r'^https?://', u) for u in urls):
        raise HTTPException(400, 'Link phải bắt đầu bằng http:// hoặc https://')
    return {'ids': [jobs.store.create(u, u, opts) for u in urls]}


@app.post('/api/upload')
def upload(files: List[UploadFile] = File(...), options: str = Form('{}')):
    opts = check(Options(**json.loads(options or '{}')))
    for f in files:  # validate ALL before creating any job (no partial batch)
        ext = Path(f.filename or 'v.mp4').suffix.lower()
        if ext not in ('.mp4', '.mov', '.mkv', '.webm', '.avi'):
            raise HTTPException(400, f'Định dạng không hỗ trợ: {f.filename}')
    ids = []
    try:
        for f in files:
            ext = Path(f.filename or 'v.mp4').suffix.lower()
            # Create without enqueueing and write every upload atomically
            # first: a mid-batch failure (disk full, dropped connection)
            # must not leave earlier jobs running with IDs the UI never got.
            jid = jobs.store.create(f.filename, None, opts,
                                    filename=f'source{ext}', enqueue=False)
            ids.append(jid)
            dst = jobs.store.dir(jid) / f'source{ext}'
            tmp = dst.with_suffix(ext + '.uploading')
            size = _save_upload_capped(f.file, tmp, P.input_max_bytes(),
                                       f'Video {f.filename}')
            if size < 1024:
                raise HTTPException(400, f'File trống hoặc quá nhỏ: {f.filename}')
            # Admission probe before enqueue: no job (and no ASR/
            # translate/TTS spend) for audio-only/oversize/8K/no-audio
            # files.  The except below deletes every created job, so a
            # bad file late in a batch leaves no partial batch behind.
            try:
                P.validate_input_video(
                    tmp, require_audio=bool(opts.get('dub')
                                            or opts.get('subs')))
            except P.QualityGateError as exc:
                raise HTTPException(400, f'{f.filename}: {exc}')
            tmp.replace(dst)
    except BaseException:
        for jid in ids:  # nothing enqueued yet, so cleanup is safe
            try:
                jobs.store.delete(jid)
            except Exception:
                pass
        raise
    for jid in ids:
        jobs.store.q.put(jid)
    return {'ids': ids}


@app.post('/api/jobs/{jid}/retry')
def retry(jid: str):
    j = jobs.store.get(jid)
    if not j:
        raise HTTPException(404)
    if j['status'] in ('queued', 'running'):
        raise HTTPException(409, 'Video đang được xử lý.')
    # Retry reuses the original batch snapshot verbatim (voice, provider,
    # settings): re-resolving here made a retry differ from its batch.
    jobs.store.retry(jid)
    return {'ok': True}


@app.post('/api/jobs/{jid}/pause')
def pause_job(jid: str):
    return _job_action(jid, True)
@app.post('/api/jobs/{jid}/resume')
def resume_job(jid: str):
    return _job_action(jid, False)
def _job_action(jid, paused):
    if not jobs.store.get(jid): raise HTTPException(404)
    try: jobs.store.set_paused(jid, paused)
    except ValueError as e: raise HTTPException(409, str(e))
    return {'ok': True, 'paused': paused}
@app.post('/api/jobs/{jid}/cancel')
def cancel_job(jid: str):
    if not jobs.store.get(jid): raise HTTPException(404)
    try: jobs.store.request_cancel(jid)
    except ValueError as e: raise HTTPException(409, str(e))
    return {'ok': True}
# ---------- xem trước file local: thumbnail + proxy khi codec không phát được ----------
_PREVIEW_EXTS = {'.mp4', '.mov', '.mkv', '.webm', '.avi', '.m4v'}
_preview_state = {}
_preview_lock = threading.Lock()

def _preview_dir(pid):
    if not re.fullmatch(r'[a-f0-9]{16}', pid or ''):
        raise HTTPException(404, 'Không tìm thấy bản xem trước.')
    return paths.DATA_DIR / 'previews' / pid

def _preview_info(pid):
    d = _preview_dir(pid)
    meta_file = d / 'meta.json'
    if not meta_file.is_file():
        raise HTTPException(404, 'Không tìm thấy bản xem trước.')
    meta = json.loads(meta_file.read_text(encoding='utf-8'))
    with _preview_lock:
        state = dict(_preview_state.get(pid) or {})
    proxy = d / 'proxy.mp4'
    status = state.get('status') or ('ready' if proxy.is_file() else
                                     'original' if meta.get('playable') else 'pending')
    return {
        'id': pid, 'name': meta.get('name', ''), 'duration': meta.get('duration', 0),
        'width': meta.get('width', 0), 'height': meta.get('height', 0),
        'vcodec': meta.get('vcodec', ''), 'playable': bool(meta.get('playable')),
        'status': status, 'error': state.get('error', ''),
        'thumb_url': f'/api/local-preview/{pid}/thumb' if (d / 'thumb.jpg').is_file() else '',
        'video_url': (f'/api/local-preview/{pid}/proxy' if proxy.is_file()
                      else f'/api/local-preview/{pid}/original' if meta.get('playable') else ''),
    }

def _start_preview_proxy(pid):
    d = _preview_dir(pid)
    with _preview_lock:
        if (_preview_state.get(pid) or {}).get('status') == 'transcoding':
            return
        _preview_state[pid] = {'status': 'transcoding', 'error': ''}
    def work():
        try:
            meta = json.loads((d / 'meta.json').read_text(encoding='utf-8'))
            P.make_preview_proxy(d / meta['source'], d / 'proxy.mp4')
            with _preview_lock:
                _preview_state[pid] = {'status': 'ready', 'error': ''}
        except Exception as exc:  # surfaced to the UI, never a black modal
            with _preview_lock:
                _preview_state[pid] = {'status': 'error',
                                       'error': 'Không tạo được bản xem trước: ' + str(exc)[:200]}
    threading.Thread(target=work, daemon=True).start()

@app.post('/api/local-preview')
def local_preview(file: UploadFile = File(...)):
    ext = Path(file.filename or '').suffix.lower()
    if ext not in _PREVIEW_EXTS:
        raise HTTPException(400, 'Định dạng video chưa hỗ trợ xem trước.')
    pid = uuid.uuid4().hex[:16]
    d = paths.DATA_DIR / 'previews' / pid
    d.mkdir(parents=True, exist_ok=True)
    src = d / ('source' + ext)
    try:
        _save_upload_capped(file.file, src, P.input_max_bytes(),
                            'Video xem trước')
        # Same admission as a job (audio not required to preview):
        # an audio-only/oversize file must not fill previews/ or start
        # a proxy transcode that can never become a job.
        info = P.validate_input_video(src, require_audio=False)
    except P.QualityGateError as exc:
        shutil.rmtree(d, ignore_errors=True)
        raise HTTPException(400, str(exc))
    except BaseException:
        shutil.rmtree(d, ignore_errors=True)
        raise
    playable = P.preview_playable(ext, info.get('vcodec'), info.get('acodec'))
    meta = {'name': file.filename or '', 'source': src.name, 'playable': playable, **info}
    (d / 'meta.json').write_text(json.dumps(meta), encoding='utf-8')
    try:
        P.make_preview_thumbnail(src, d / 'thumb.jpg', info.get('duration', 0))
    except Exception:
        pass
    if not playable:
        _start_preview_proxy(pid)
    _prune_caches_bg()  # bound previews/ (was: never deleted)
    return _preview_info(pid)

@app.get('/api/local-preview/{pid}')
def local_preview_status(pid: str):
    return _preview_info(pid)

@app.post('/api/local-preview/{pid}/proxy')
def local_preview_force_proxy(pid: str):
    _preview_info(pid)  # 404 when unknown
    if not (_preview_dir(pid) / 'proxy.mp4').is_file():
        _start_preview_proxy(pid)
    return _preview_info(pid)

@app.get('/api/local-preview/{pid}/thumb')
def local_preview_thumb(pid: str):
    thumb = _preview_dir(pid) / 'thumb.jpg'
    if not thumb.is_file():
        raise HTTPException(404, 'Chưa có thumbnail.')
    return FileResponse(thumb, media_type='image/jpeg')

@app.get('/api/local-preview/{pid}/original')
def local_preview_original(pid: str):
    d = _preview_dir(pid)
    meta = json.loads((d / 'meta.json').read_text(encoding='utf-8'))
    src = d / meta['source']
    if not src.is_file():
        raise HTTPException(404, 'Không tìm thấy file gốc.')
    return FileResponse(src)

@app.get('/api/local-preview/{pid}/proxy')
def local_preview_proxy_file(pid: str):
    proxy = _preview_dir(pid) / 'proxy.mp4'
    if not proxy.is_file():
        raise HTTPException(404, 'Bản xem trước chưa sẵn sàng.')
    return FileResponse(proxy, media_type='video/mp4')

@app.get('/api/jobs/{jid}/thumbnail')
def job_thumbnail(jid: str):
    j=jobs.store.get(jid)
    if not j: raise HTTPException(404)
    d=jobs.store.dir(jid); thumb=d/'thumb.jpg'
    if not thumb.is_file():
        src=None
        for o in j.get('outputs') or []:
            if Path(o.get('path','')).is_file(): src=Path(o['path']); break
        if src is None and j.get('file') and (d/j['file']).is_file(): src=d/j['file']
        if src is None: raise HTTPException(404,'Chưa có thumbnail.')
        r=subprocess.run(['ffmpeg','-y','-v','error','-ss','1','-i',str(src),'-frames:v','1','-vf','scale=320:-2',str(thumb)],capture_output=True,timeout=30,**P.hidden_subprocess_kwargs())
        if r.returncode or not thumb.is_file(): raise HTTPException(404,'Không tạo được thumbnail.')
    return FileResponse(thumb, media_type='image/jpeg')
@app.delete('/api/jobs/{jid}')
def delete(jid: str):
    j = jobs.store.get(jid)
    if not j:
        raise HTTPException(404)
    if j['status'] == 'running' or jobs.ocr_active(jid):
        raise HTTPException(409, 'Video đang chạy, chờ xong rồi xóa.')
    jobs.store.delete(jid)
    return {'ok': True}


# ---------- mở file và thư mục trên máy ----------
def open_path(path: Path, reveal=False):
    if sys.platform == 'win32':
        if reveal:
            subprocess.Popen(['explorer', f'/select,{path}'])
        else:
            os.startfile(str(path))  # noqa: S606
    elif sys.platform == 'darwin':
        subprocess.Popen(['open', '-R', str(path)] if reveal else ['open', str(path)])
    else:
        subprocess.Popen(['xdg-open', str(path.parent if reveal else path)])


class OpenIn(BaseModel):
    job_id: Optional[str] = None
    name: Optional[str] = None
    target: Literal['output', 'data', 'file'] = 'file'
    reveal: bool = False


@app.post('/api/open')
def open_it(o: OpenIn):
    if o.target == 'output':
        d = settings.output_dir(); d.mkdir(parents=True, exist_ok=True)
        open_path(d)
    elif o.target == 'data':
        open_path(paths.DATA_DIR)
    else:
        j = jobs.store.get(o.job_id or '')
        out = next((x for x in (j or {}).get('outputs', []) if x['name'] == o.name), None)
        if not out or not Path(out['path']).is_file():
            raise HTTPException(404, 'Không tìm thấy file. Có thể bạn đã di chuyển hoặc xóa nó.')
        open_path(Path(out['path']), o.reveal)
    return {'ok': True}


app.mount('/', StaticFiles(directory=STATIC, html=True), name='static')
