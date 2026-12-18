"""Các bước xử lý video: tải, nhận lời, dịch, lồng tiếng, render."""
import asyncio, json, os, re, subprocess, sys, wave
from pathlib import Path

import numpy as np

SR = 44100  # tần số lấy mẫu khi trộn âm thanh

# (giọng nữ, giọng nam) của Microsoft Edge TTS. Xem thêm: edge-tts --list-voices
VOICES = {
    'vi': ('vi-VN-HoaiMyNeural', 'vi-VN-NamMinhNeural'),
    'en': ('en-US-JennyNeural', 'en-US-GuyNeural'),
    'es': ('es-ES-ElviraNeural', 'es-ES-AlvaroNeural'),
    'pt': ('pt-BR-FranciscaNeural', 'pt-BR-AntonioNeural'),
    'de': ('de-DE-KatjaNeural', 'de-DE-ConradNeural'),
    'fr': ('fr-FR-DeniseNeural', 'fr-FR-HenriNeural'),
    'ja': ('ja-JP-NanamiNeural', 'ja-JP-KeitaNeural'),
    'ko': ('ko-KR-SunHiNeural', 'ko-KR-InJoonNeural'),
    'id': ('id-ID-GadisNeural', 'id-ID-ArdiNeural'),
    'th': ('th-TH-PremwadeeNeural', 'th-TH-NiwatNeural'),
    'ro': ('ro-RO-AlinaNeural', 'ro-RO-EmilNeural'),
}
LANG_NAMES = {
    'vi': 'tiếng Việt', 'en': 'English', 'es': 'Español', 'pt': 'Português', 'de': 'Deutsch',
    'fr': 'Français', 'ja': '日本語', 'ko': '한국어', 'id': 'Bahasa Indonesia', 'th': 'ภาษาไทย', 'ro': 'Română',
}


def run(cmd, cwd=None):
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0  # không nháy cửa sổ đen
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, creationflags=flags)
    if p.returncode:
        raise RuntimeError(p.stderr.decode('utf-8', 'replace')[-700:] or 'Lệnh thất bại')
    return p.stdout


# ---------- 1. Tải ----------
def download(url, job_dir):
    import yt_dlp
    opts = {
        'outtmpl': str(Path(job_dir) / 'source.%(ext)s'),
        'format': 'bv*[height<=1080]+ba/b[height<=1080]/b',
        'merge_output_format': 'mp4',
        'noplaylist': True, 'quiet': True, 'no_warnings': True,
    }
    with yt_dlp.YoutubeDL(opts) as y:
        info = y.extract_info(url, download=True)
    files = [f for f in Path(job_dir).glob('source.*') if f.suffix.lower() in ('.mp4', '.mkv', '.webm', '.mov')]
    if not files:
        raise RuntimeError('Tải xong nhưng không tìm thấy file video.')
    return files[0].name, (info or {}).get('title') or url


# ---------- 2. Nhận lời ----------
_model = None
_model_name = None


def transcribe(path):
    global _model, _model_name
    from faster_whisper import WhisperModel
    name = os.environ.get('WHISPER_MODEL', 'small')
    if _model is None or _model_name != name:
        _model = WhisperModel(name, device='cpu', compute_type='int8')
        _model_name = name
    it, info = _model.transcribe(str(path), vad_filter=True, beam_size=5)
    segs = [{'start': float(s.start), 'end': float(s.end), 'text': s.text.strip()} for s in it if s.text.strip()]
    if not segs:
        raise RuntimeError('Không nhận ra lời nói nào trong video.')
    return segs, info.language


# ---------- 3. Dịch ----------
def _gemini_generate(system, payload, max_tokens=4096):
    """Gọi Gemini REST generateContent; khóa gửi qua header, không ghi log."""
    import urllib.error, urllib.parse, urllib.request
    key = os.environ.get('GEMINI_API_KEY', '')
    if not key:
        raise RuntimeError('Chưa nhập khóa API Gemini. Mở Cài đặt để nhập khóa.')
    model = os.environ.get('GEMINI_MODEL', 'gemini-2.5-flash').strip()
    if not re.fullmatch(r'[A-Za-z0-9._-]{3,80}', model):
        raise RuntimeError('Tên mô hình Gemini không hợp lệ. Ví dụ đúng: gemini-2.5-flash')
    url = ('https://generativelanguage.googleapis.com/v1beta/models/'
           + urllib.parse.quote(model, safe='') + ':generateContent')
    body = json.dumps({'systemInstruction': {'parts': [{'text': system}]},
                       'contents': [{'role': 'user', 'parts': [{'text': payload}]}],
                       'generationConfig': {'maxOutputTokens': max_tokens,
                                            'responseMimeType': 'application/json'}}).encode('utf-8')
    req = urllib.request.Request(url, data=body, method='POST',
                                 headers={'Content-Type': 'application/json', 'x-goog-api-key': key})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            data = json.loads(r.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        if e.code in (400, 401, 403):
            raise RuntimeError('Khóa Gemini không đúng, không có quyền, hoặc mô hình không khả dụng. Kiểm tra lại trong Cài đặt.')
        if e.code == 404:
            raise RuntimeError('Không tìm thấy mô hình Gemini này. Kiểm tra lại tên mô hình, ví dụ gemini-2.5-flash.')
        if e.code == 429:
            raise RuntimeError('Gemini đang giới hạn tần suất/hết hạn mức. Chờ một lúc rồi thử lại.')
        raise RuntimeError(f'Gemini trả lỗi HTTP {e.code}. Thử lại sau.')
    except Exception as e:
        raise RuntimeError(f'Không kết nối được Gemini: {type(e).__name__}')
    try:
        return ''.join(part.get('text', '') for part in data['candidates'][0]['content']['parts'])
    except Exception:
        raise RuntimeError('Gemini không trả về nội dung dịch. Thử lại hoặc đổi mô hình.')


# OpenAI-compatible: OpenAI / DeepSeek / OpenRouter / Custom (base URL + model + key)
_COMPAT = {
    'openai': ('https://api.openai.com/v1', 'OPENAI_API_KEY', 'OPENAI_MODEL', 'gpt-4o-mini', 'OpenAI'),
    'deepseek': ('https://api.deepseek.com/v1', 'DEEPSEEK_API_KEY', 'DEEPSEEK_MODEL', 'deepseek-chat', 'DeepSeek'),
    'openrouter': ('https://openrouter.ai/api/v1', 'OPENROUTER_API_KEY', 'OPENROUTER_MODEL', 'openai/gpt-4o-mini', 'OpenRouter'),
    'custom': ('', 'CUSTOM_API_KEY', 'CUSTOM_MODEL', '', 'Custom'),
}

def _compat_generate(provider, system, payload, max_tokens=4096):
    import urllib.error, urllib.request
    base, key_env, model_env, default_model, label = _COMPAT[provider]
    if provider == 'custom':
        base = os.environ.get('CUSTOM_BASE_URL', '').strip().rstrip('/')
        if not re.match(r'^https?://[^\s]+$', base):
            raise RuntimeError('Base URL Custom chưa đúng. Ví dụ: https://api.example.com/v1')
    key = os.environ.get(key_env, '')
    if not key:
        raise RuntimeError(f'Chưa nhập khóa API {label}. Mở Cài đặt để nhập khóa.')
    model = os.environ.get(model_env, default_model).strip() or default_model
    if not model or len(model) > 120 or any(ch.isspace() for ch in model):
        raise RuntimeError(f'Tên mô hình {label} chưa đúng.')
    body = json.dumps({'model': model, 'temperature': 0.2, 'max_tokens': max_tokens,
                       'messages': [{'role': 'system', 'content': system},
                                    {'role': 'user', 'content': payload}]}).encode('utf-8')
    req = urllib.request.Request(base + '/chat/completions', data=body, method='POST',
        headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            data = json.loads(r.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        if e.code in (400, 401, 403):
            raise RuntimeError(f'Khóa {label} không đúng, không có quyền, hoặc mô hình không khả dụng.')
        if e.code == 404:
            raise RuntimeError(f'Không tìm thấy mô hình/địa chỉ {label}. Kiểm tra lại model và Base URL.')
        if e.code == 429:
            raise RuntimeError(f'{label} đang giới hạn tần suất/hết hạn mức. Chờ một lúc rồi thử lại.')
        raise RuntimeError(f'{label} trả lỗi HTTP {e.code}. Thử lại sau.')
    except Exception as e:
        raise RuntimeError(f'Không kết nối được {label}: {type(e).__name__}')
    try:
        return data['choices'][0]['message']['content'] or ''
    except Exception:
        raise RuntimeError(f'{label} không trả về nội dung dịch. Thử lại hoặc đổi mô hình.')


def provider_generate(system, payload, max_tokens=4096):
    provider = os.environ.get('TRANSLATE_PROVIDER', 'anthropic')
    if provider == 'gemini':
        return _gemini_generate(system, payload, max_tokens)
    if provider in _COMPAT:
        return _compat_generate(provider, system, payload, max_tokens)
    import anthropic
    if not os.environ.get('ANTHROPIC_API_KEY'):
        raise RuntimeError('Chưa nhập khóa API Anthropic. Mở Cài đặt để nhập khóa.')
    msg = anthropic.Anthropic().messages.create(
        model=os.environ.get('CLAUDE_MODEL', 'claude-sonnet-5-5'), max_tokens=max_tokens,
        system=system, messages=[{'role': 'user', 'content': payload}])
    return ''.join(b.text for b in msg.content if b.type == 'text')



def translate(segs, target_code, log):
    system = (
        f"Bạn là biên dịch phụ đề video. Dịch từng câu sang {LANG_NAMES[target_code]}. "
        "Đầu vào là mảng JSON gồm các phần tử {i, sec, t}: i là số thứ tự, sec là thời lượng giây, t là câu gốc. "
        "Trả về đúng một mảng JSON có cùng số phần tử, mỗi phần tử {i, t} với t là bản dịch. "
        "Dịch tự nhiên đúng giọng người nói, giữ nguyên tên riêng, và đủ ngắn để đọc kịp trong thời lượng sec. "
        "Chỉ trả về JSON, không giải thích, không dùng markdown."
    )
    out = []
    for k in range(0, len(segs), 40):
        batch = segs[k:k + 40]
        payload = json.dumps([{'i': i, 'sec': round(s['end'] - s['start'], 1), 't': s['text']}
                              for i, s in enumerate(batch)], ensure_ascii=False)
        by = None
        for attempt in range(3):
            txt = provider_generate(system, payload)
            try:
                arr = json.loads(txt[txt.index('['):txt.rindex(']') + 1])
                cand = {int(x['i']): str(x['t']).strip() for x in arr}
                if set(cand) == set(range(len(batch))):
                    by = cand
                    break
            except Exception:
                pass
            log(f'Kết quả dịch lô {k // 40 + 1} chưa đúng định dạng, thử lại ({attempt + 1}/3)')
        if by is None:
            raise RuntimeError('Không dịch được: kết quả trả về sai định dạng nhiều lần.')
        out += [{**s, 'text': by[i]} for i, s in enumerate(batch)]
    return out


# ---------- 4. Phụ đề ----------
def _ts(t):
    ms = int(round(t * 1000))
    return f'{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}'


def write_srt(segs, path):
    lines = []
    for i, s in enumerate(segs):
        end = max(s['end'], s['start'] + 0.8)
        if i + 1 < len(segs):
            end = min(end, segs[i + 1]['start'])
        lines += [str(i + 1), f"{_ts(s['start'])} --> {_ts(max(end, s['start'] + 0.3))}", s['text'], '']
    Path(path).write_text('\n'.join(lines), encoding='utf-8')


# ---------- 5. Lồng tiếng ----------
def synth(text, voice, out, tries=3):
    import edge_tts
    last = None
    for _ in range(tries):
        try:
            asyncio.run(edge_tts.Communicate(text, voice).save(str(out)))
            return
        except Exception as e:  # mạng chập chờn
            last = e
    raise RuntimeError(f'Không tạo được giọng đọc: {last}')


def decode(path, tempo=1.0, cwd=None):
    cmd = ['ffmpeg', '-v', 'error', '-i', str(path)]
    if abs(tempo - 1) > 0.01:
        cmd += ['-filter:a', f'atempo={tempo:.3f}']
    cmd += ['-f', 's16le', '-ar', str(SR), '-ac', '1', '-']
    return np.frombuffer(run(cmd, cwd), dtype=np.int16).astype(np.float32) / 32768.0


def duration(path):
    out = run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', str(path)])
    return float(out.decode().strip())


def build_dub(source, segs, lang, gender, bg_volume, work, out_wav, log, tick=lambda: None):
    """Tạo một file wav: tiếng gốc nhỏ lại + giọng đọc đặt đúng mốc thời gian từng câu."""
    work = Path(work)
    total = duration(source)
    mix = np.zeros(int(total * SR) + SR, dtype=np.float32)
    try:
        bg = decode(source) * bg_volume
        mix[:min(len(bg), len(mix))] += bg[:len(mix)]
    except RuntimeError:
        log('Video không có âm thanh gốc, chỉ dùng giọng đọc.')
    voice = VOICES[lang][1 if gender == 'male' else 0]
    for i, s in enumerate(segs):
        clip = work / f'tts_{lang}_{i}.mp3'
        synth(s['text'], voice, clip)
        a = decode(clip)
        nxt = segs[i + 1]['start'] if i + 1 < len(segs) else total
        slot = max(0.5, nxt - s['start'])
        dur = len(a) / SR
        if dur > slot:  # đọc nhanh lên (tối đa 1.5x) để khỏi chồng sang câu sau
            a = decode(clip, min(dur / slot, 1.5))
        st = int(s['start'] * SR)
        end = min(st + len(a), len(mix))
        mix[st:end] += a[:end - st]
        clip.unlink(missing_ok=True)
        if i % 10 == 0:
            log(f'Lồng tiếng {i + 1}/{len(segs)} câu')
    peak = float(np.abs(mix).max())
    if peak > 0.98:
        mix *= 0.98 / peak
    with wave.open(str(out_wav), 'wb') as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(SR)
        w.writeframes((mix * 32767).astype(np.int16).tobytes())


# ---------- 6. Render ----------
# Tùy chọn phụ đề + che chữ gốc. Mọi giá trị đều qua danh sách trắng/kẹp khoảng
# ở normalize_render_options() nên không chèn được filter FFmpeg tùy ý.
SUB_FONTS = ('Arial', 'DejaVu Sans', 'Tahoma', 'Verdana')
RENDER_DEFAULTS = {
    'sub_font': 'Arial', 'sub_size': 16, 'sub_color': '#FFFFFF',
    'sub_outline_color': '#000000', 'sub_outline': 2, 'sub_bold': False,
    'sub_box': False, 'sub_box_opacity': 0.6,
    'sub_position': 'bottom', 'sub_margin_v': 30,
    'cover_mode': 'none', 'cover_region': 'bottom',
    'cover_y': 82, 'cover_height': 15, 'cover_opacity': 0.85, 'cover_blur': 20,
    'cover_strength': 60, 'cover_sensitivity': 50,
}


def _clamp(v, lo, hi, default):
    try:
        return max(lo, min(hi, type(default)(v)))
    except (TypeError, ValueError):
        return default


def _hex_color(v, default):
    import re
    v = str(v or '').strip()
    return v.upper() if re.fullmatch(r'#[0-9A-Fa-f]{6}', v) else default


def normalize_render_options(opts=None):
    o = {**RENDER_DEFAULTS, **(opts or {})}
    o['sub_font'] = o['sub_font'] if o['sub_font'] in SUB_FONTS else 'Arial'
    o['sub_size'] = _clamp(o['sub_size'], 10, 48, 16)
    o['sub_color'] = _hex_color(o['sub_color'], '#FFFFFF')
    o['sub_outline_color'] = _hex_color(o['sub_outline_color'], '#000000')
    o['sub_outline'] = _clamp(o['sub_outline'], 0, 6, 2)
    o['sub_bold'] = bool(o['sub_bold']); o['sub_box'] = bool(o['sub_box'])
    o['sub_box_opacity'] = _clamp(o['sub_box_opacity'], 0.0, 1.0, 0.6)
    o['sub_position'] = o['sub_position'] if o['sub_position'] in ('bottom', 'top') else 'bottom'
    o['sub_margin_v'] = _clamp(o['sub_margin_v'], 0, 200, 30)
    o['cover_mode'] = o['cover_mode'] if o['cover_mode'] in ('none', 'blur', 'black', 'noise_inpaint', 'ocr_bbox') else 'none'
    o['cover_region'] = o['cover_region'] if o['cover_region'] in ('bottom', 'top', 'custom') else 'bottom'
    o['cover_y'] = _clamp(o['cover_y'], 0, 95, 82)
    o['cover_height'] = _clamp(o['cover_height'], 5, 60, 15)
    o['cover_opacity'] = _clamp(o['cover_opacity'], 0.0, 1.0, 0.85)
    o['cover_blur'] = _clamp(o['cover_blur'], 1, 50, 20)
    o['cover_strength'] = _clamp(o['cover_strength'], 0, 100, 60)
    o['cover_sensitivity'] = _clamp(o['cover_sensitivity'], 0, 100, 50)
    if o['cover_region'] == 'bottom':
        o['cover_y'], o['cover_height'] = 82, 18
    elif o['cover_region'] == 'top':
        o['cover_y'], o['cover_height'] = 0, 15
    o['cover_height'] = min(o['cover_height'], 100 - o['cover_y'])
    return o


def _ass_color(hex_color, opacity=1.0):
    # ASS dùng &HAABBGGRR, alpha 00 = đục, FF = trong suốt.
    r, g, b = hex_color[1:3], hex_color[3:5], hex_color[5:7]
    alpha = round((1 - opacity) * 255)
    return f'&H{alpha:02X}{b}{g}{r}&'


def subtitle_style(opts=None):
    o = normalize_render_options(opts)
    border = 3 if o['sub_box'] else 1
    return (f"FontName={o['sub_font']},FontSize={o['sub_size']},"
            f"PrimaryColour={_ass_color(o['sub_color'])},"
            f"OutlineColour={_ass_color(o['sub_outline_color'])},"
            f"BackColour={_ass_color('#000000', o['sub_box_opacity'])},"
            f"Bold={-1 if o['sub_bold'] else 0},BorderStyle={border},"
            f"Outline={o['sub_outline']},Shadow=0,"
            f"Alignment={8 if o['sub_position'] == 'top' else 2},MarginV={o['sub_margin_v']}")


STYLE = subtitle_style()


def _noise_chain(src, dst, x, y, w, h, o, tag, enable=None):
    """Che nhiễu/inpaint-like: thu nhỏ-phóng to vùng (lấp chi tiết chữ), blur nhẹ
    rồi thêm hạt nhiễu để hòa với nền, tự nhiên hơn hộp đen/blur cả dải."""
    s = o['cover_strength'] / 100
    radius = max(2, round(4 + s * 26))
    grain = max(2, round(3 + s * 22))
    shrink = max(4, round(6 + s * 26))
    en = f":enable='between(t,{enable[0]:.2f},{enable[1]:.2f})'" if enable else ''
    return (f"[{src}]split[a{tag}][b{tag}];"
            f"[b{tag}]crop=w=iw*{w:.4f}:h=ih*{h:.4f}:x=iw*{x:.4f}:y=ih*{y:.4f},"
            f"scale=iw/{shrink}:ih/{shrink}:flags=bilinear,scale=iw*{shrink}:ih*{shrink}:flags=bicubic,"
            f"boxblur=luma_radius={radius}:luma_power=2,noise=alls={grain}:allf=t+u[c{tag}];"
            f"[a{tag}][c{tag}]overlay=x=W*{x:.4f}:y=H*{y:.4f}{en}[{dst}]")


def _ocr_segments(job_dir, source_name, o):
    """Dò chữ gốc bằng RapidOCR trên khung hình mẫu; trả [(start,end,x,y,w,h)] theo tỉ lệ.
    Trả [] nếu thiếu thư viện/không thấy chữ để render tự lùi về che vùng."""
    import glob, os, shutil
    try:
        from rapidocr_onnxruntime import RapidOCR
    except Exception:
        return []
    work = Path(job_dir) / 'ocr_frames'
    shutil.rmtree(work, ignore_errors=True); work.mkdir(exist_ok=True)
    try:
        dur = max(1.0, duration(Path(job_dir) / source_name))
        interval = max(1.0, dur / 240)  # tối đa ~240 khung mẫu
        run(['ffmpeg', '-y', '-v', 'error', '-i', source_name,
             '-vf', f'fps=1/{interval:.3f},scale=960:-2', '-q:v', '4',
             str(work / '%05d.jpg')], cwd=job_dir)
        engine = RapidOCR()
        threshold = 0.90 - o['cover_sensitivity'] * 0.005
        raw = []
        for i, frame in enumerate(sorted(glob.glob(str(work / '*.jpg')))):
            try:
                from PIL import Image
                fw, fh = Image.open(frame).size
                result, _ = engine(frame)
            except Exception:
                continue
            if not result:
                continue
            t0 = i * interval
            for box, _text, score in result:
                if float(score) < threshold:
                    continue
                xs = [float(pt[0]) for pt in box]; ys = [float(pt[1]) for pt in box]
                x = max(0.0, min(xs) / fw - 0.01); y = max(0.0, min(ys) / fh - 0.008)
                w = min(1 - x, (max(xs) - min(xs)) / fw + 0.02)
                h = min(1 - y, (max(ys) - min(ys)) / fh + 0.016)
                if w >= 0.02 and h >= 0.012:
                    raw.append([t0, t0 + interval, x, y, w, h])
        # Gộp hộp gần giống nhau ở các khung liên tiếp thành một đoạn thời gian.
        merged = []
        for seg in sorted(raw, key=lambda s: (s[2], s[3], s[0])):
            hit = None
            for m in merged:
                if (abs(m[2]-seg[2]) < 0.03 and abs(m[3]-seg[3]) < 0.03
                        and abs(m[4]-seg[4]) < 0.05 and seg[0] <= m[1] + interval * 1.5):
                    hit = m; break
            if hit:
                hit[1] = max(hit[1], seg[1])
                hit[2] = min(hit[2], seg[2]); hit[3] = min(hit[3], seg[3])
                hit[4] = max(hit[4], seg[4]); hit[5] = max(hit[5], seg[5])
            else:
                merged.append(list(seg))
        merged.sort(key=lambda s: s[0])
        return [tuple(m) for m in merged[:60]]  # giới hạn độ dài filter
    except Exception:
        return []
    finally:
        shutil.rmtree(work, ignore_errors=True)


def render(job_dir, source_name, wav_name, srt_name, out_name, options=None):
    """Chạy ffmpeg trong thư mục job; options=None giữ nguyên hành vi cũ."""
    import re
    o = normalize_render_options(options)
    if srt_name and not re.fullmatch(r'[A-Za-z0-9_.-]+', srt_name):
        raise ValueError('Tên file phụ đề không hợp lệ.')
    cmd = ['ffmpeg', '-y', '-v', 'error', '-i', source_name]
    if wav_name:
        cmd += ['-i', wav_name]
    cover = o['cover_mode'] != 'none'
    if cover or srt_name:
        y, h = o['cover_y'] / 100, o['cover_height'] / 100
        if o['cover_mode'] == 'black':
            chain = f"[0:v]drawbox=x=0:y=ih*{y:.4f}:w=iw:h=ih*{h:.4f}:color=black@{o['cover_opacity']:.3f}:t=fill[v0]"
        elif o['cover_mode'] == 'blur':
            chain = (f"[0:v]split[a][b];[b]crop=w=iw:h=ih*{h:.4f}:x=0:y=ih*{y:.4f},"
                     f"boxblur=luma_radius={o['cover_blur']}:luma_power=2[blurred];"
                     f"[a][blurred]overlay=x=0:y=H*{y:.4f}[v0]")
        elif o['cover_mode'] == 'noise_inpaint':
            chain = _noise_chain('0:v', 'v0', 0, y, 1, h, o, 'r')
        elif o['cover_mode'] == 'ocr_bbox':
            segs = _ocr_segments(job_dir, source_name, o)
            if segs:
                parts, src = [], '0:v'
                for i, (t0, t1, bx, by, bw, bh) in enumerate(segs):
                    dst = f'v{i}' if i == len(segs) - 1 else f'm{i}'
                    parts.append(_noise_chain(src, 'v0' if dst == f'v{len(segs)-1}' else dst,
                                              bx, by, bw, bh, o, i, (t0, t1)))
                    src = 'v0' if i == len(segs) - 1 else dst
                chain = ';'.join(parts)
            else:  # OCR không khả dụng/không thấy chữ: lùi về che nhiễu theo vùng
                chain = _noise_chain('0:v', 'v0', 0, y, 1, h, o, 'r')
        else:
            chain = '[0:v]null[v0]'
        if srt_name:
            chain += f";[v0]subtitles={srt_name}:force_style='{subtitle_style(o)}'[vout]"
        else:
            chain += ';[v0]null[vout]'
        cmd += ['-filter_complex', chain, '-map', '[vout]']
        cmd += ['-map', '1:a:0'] if wav_name else ['-map', '0:a?']
        cmd += ['-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20', '-pix_fmt', 'yuv420p']
    else:
        cmd += ['-map', '0:v:0'] + (['-map', '1:a:0'] if wav_name else ['-map', '0:a?'])
        cmd += ['-c:v', 'copy']
    cmd += (['-c:a', 'aac', '-b:a', '160k'] if wav_name else ['-c:a', 'copy'])
    cmd += ['-shortest', '-movflags', '+faststart', out_name]
    run(cmd, cwd=job_dir)
