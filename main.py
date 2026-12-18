import os, re, shutil, subprocess, sys, threading
from pathlib import Path
from typing import List, Literal, Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__, paths, settings  # noqa: F401  (paths phải nạp trước các thư viện nặng)
from . import jobs, pipeline as P
import json

app = FastAPI(title='Video Dub Tool')
STATIC = paths.BASE / 'app' / 'static'


class Options(BaseModel):
    langs: List[str] = Field(default_factory=lambda: ['vi'])
    dub: bool = True
    subs: bool = True
    gender: Literal['female', 'male'] = 'female'
    bg_volume: float = Field(0.12, ge=0, le=1)
    # Style phụ đề (mặc định = hành vi cũ Arial 16 trắng viền đen)
    sub_font: Literal['Arial', 'DejaVu Sans', 'Tahoma', 'Verdana'] = 'Arial'
    sub_size: int = Field(16, ge=10, le=48)
    sub_color: str = Field('#FFFFFF', pattern=r'^#[0-9A-Fa-f]{6}$')
    sub_outline_color: str = Field('#000000', pattern=r'^#[0-9A-Fa-f]{6}$')
    sub_outline: int = Field(2, ge=0, le=6)
    sub_bold: bool = False
    sub_box: bool = False
    sub_box_opacity: float = Field(0.6, ge=0, le=1)
    sub_position: Literal['bottom', 'top'] = 'bottom'
    sub_margin_v: int = Field(30, ge=0, le=200)
    # Che chữ/nội dung gốc
    cover_mode: Literal['none', 'blur', 'black', 'noise_inpaint', 'ocr_bbox'] = 'none'
    cover_region: Literal['bottom', 'top', 'custom'] = 'bottom'
    cover_y: int = Field(82, ge=0, le=95)
    cover_height: int = Field(15, ge=5, le=60)
    cover_opacity: float = Field(0.85, ge=0, le=1)
    cover_blur: int = Field(20, ge=1, le=50)
    cover_strength: int = Field(60, ge=0, le=100)
    cover_sensitivity: int = Field(50, ge=0, le=100)


def check(o: Options):
    if not o.langs or any(l not in P.VOICES for l in o.langs):
        raise HTTPException(400, 'Hãy chọn ít nhất một ngôn ngữ hợp lệ.')
    if not (o.dub or o.subs):
        raise HTTPException(400, 'Hãy bật lồng tiếng hoặc phụ đề.')
    if not shutil.which('ffmpeg'):
        raise HTTPException(400, 'Không tìm thấy ffmpeg. Hãy cài lại ứng dụng.')
    if not os.environ.get('ANTHROPIC_API_KEY'):
        raise HTTPException(400, 'Chưa nhập khóa API Anthropic nên chưa dịch được. Mở Cài đặt để nhập khóa.')
    return o.model_dump()


@app.on_event('startup')
def start():
    settings.load()
    threading.Thread(target=jobs.worker, daemon=True).start()


# ---------- cấu hình và cài đặt ----------
@app.get('/api/config')
def config():
    return {'ffmpeg': bool(shutil.which('ffmpeg')), 'ai_key': bool(os.environ.get('ANTHROPIC_API_KEY')),
            'version': __version__, 'langs': [{'code': c, 'name': P.LANG_NAMES[c]} for c in P.VOICES]}


@app.get('/api/settings')
def get_settings():
    c = settings.get()
    key = os.environ.get('ANTHROPIC_API_KEY', '')
    return {'has_key': bool(key), 'key_hint': ('…' + key[-4:]) if len(key) > 8 else '',
            'whisper_model': c['whisper_model'], 'whisper_models': settings.WHISPER_MODELS,
            'claude_model': c['claude_model'], 'output_dir': str(settings.output_dir()),
            'data_dir': str(paths.DATA_DIR), 'version': __version__}


class SettingsIn(BaseModel):
    api_key: Optional[str] = None  # None: giữ nguyên, chuỗi rỗng: xóa khóa
    whisper_model: Literal['tiny', 'base', 'small', 'medium', 'large-v3'] = 'small'
    claude_model: str = Field('claude-sonnet-5-5', min_length=3, max_length=80)
    output_dir: str = ''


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
    changes = {'whisper_model': s.whisper_model, 'claude_model': s.claude_model.strip(), 'output_dir': out}
    if s.api_key is not None:
        changes['api_key'] = s.api_key.strip()
    settings.save(**changes)
    return {'ok': True}


@app.post('/api/settings/test-key')
def test_key():
    if not os.environ.get('ANTHROPIC_API_KEY'):
        return {'ok': False, 'message': 'Chưa có khóa. Nhập khóa rồi bấm Lưu trước.'}
    try:
        import anthropic
        anthropic.Anthropic().messages.create(model=os.environ.get('CLAUDE_MODEL', 'claude-sonnet-5-5'),
                                              max_tokens=8, messages=[{'role': 'user', 'content': 'ok'}])
        return {'ok': True, 'message': 'Khóa hoạt động tốt.'}
    except Exception as e:
        name = type(e).__name__
        if 'Authentication' in name or 'PermissionDenied' in name:
            return {'ok': False, 'message': 'Khóa không đúng hoặc không có quyền.'}
        if 'NotFound' in name:
            return {'ok': False, 'message': 'Không tìm thấy mô hình này. Kiểm tra lại tên mô hình dịch.'}
        return {'ok': False, 'message': f'Không kiểm tra được: {str(e)[:160]}'}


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
    urls = [u.strip() for u in body.urls if u.strip()]
    if not urls:
        raise HTTPException(400, 'Chưa có link nào.')
    if any(not re.match(r'^https?://', u) for u in urls):
        raise HTTPException(400, 'Link phải bắt đầu bằng http:// hoặc https://')
    return {'ids': [jobs.store.create(u, u, opts) for u in urls]}


@app.post('/api/upload')
def upload(files: List[UploadFile] = File(...), options: str = Form('{}')):
    opts = check(Options(**json.loads(options or '{}')))
    ids = []
    for f in files:
        ext = Path(f.filename or 'v.mp4').suffix.lower()
        if ext not in ('.mp4', '.mov', '.mkv', '.webm', '.avi'):
            raise HTTPException(400, f'Định dạng không hỗ trợ: {f.filename}')
        jid = jobs.store.create(f.filename, None, opts, filename=f'source{ext}')
        with open(jobs.store.dir(jid) / f'source{ext}', 'wb') as out:
            shutil.copyfileobj(f.file, out)
        ids.append(jid)
    return {'ids': ids}


@app.post('/api/jobs/{jid}/retry')
def retry(jid: str):
    j = jobs.store.get(jid)
    if not j:
        raise HTTPException(404)
    if j['status'] in ('queued', 'running'):
        raise HTTPException(409, 'Video đang được xử lý.')
    check(Options(**j['options']))
    jobs.store.retry(jid)
    return {'ok': True}


@app.delete('/api/jobs/{jid}')
def delete(jid: str):
    j = jobs.store.get(jid)
    if not j:
        raise HTTPException(404)
    if j['status'] == 'running':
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
