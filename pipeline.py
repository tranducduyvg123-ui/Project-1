"""Các bước xử lý video: tải, nhận lời, dịch, lồng tiếng, render."""
import asyncio, hashlib, json, os, random, re, subprocess, sys, time, wave
from pathlib import Path

# numpy imported lazily inside audio mixing (heavy dep; keeps module import light)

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
# Giọng dự phòng khi giọng chính bị dịch vụ Edge TTS đóng kết nối (quá tải
# từng giọng / giới hạn tần suất). Tiếng Việt chỉ có hai giọng HoaiMy (nữ) và
# NamMinh (nam) nên dự phòng là giọng còn lại; các ngôn ngữ khác mặc định
# cũng luân phiên nữ/nam trong VOICES, riêng tiếng Anh có thêm giọng cùng giới.
VOICE_FALLBACKS = {
    'vi': {'female': ('vi-VN-HoaiMyNeural', 'vi-VN-NamMinhNeural'),
           'male': ('vi-VN-NamMinhNeural', 'vi-VN-HoaiMyNeural')},
    'en': {'female': ('en-US-JennyNeural', 'en-US-AriaNeural', 'en-US-MichelleNeural', 'en-US-GuyNeural'),
           'male': ('en-US-GuyNeural', 'en-US-ChristopherNeural', 'en-US-EricNeural', 'en-US-JennyNeural')},
}
# Edge TTS dễ đóng kết nối với đoạn quá dài và khi gọi dồn dập: chia nhỏ câu,
# gọi tuần tự từng câu, nghỉ ngắn giữa các lần gọi và chờ giãn dần khi lỗi.
TTS_CHUNK_CHARS = 220
TTS_BASE_DELAY = 0.8   # giây; nhân đôi sau mỗi lần lỗi, cộng nhiễu ngẫu nhiên
TTS_MAX_DELAY = 3.0
TTS_PAUSE = 0.35       # nghỉ giữa hai lần gọi dịch vụ thành công
# Dự phòng khi Edge TTS đóng kết nối bền bỉ (vd giọng ro-RO): gTTS (Google
# Translate TTS, nhẹ, không cần khóa) hỗ trợ mọi ngôn ngữ trong VOICES.
VOICE_PROFILES = {
 'natural': {'rate':0,'pitch':0,'volume':0}, 'warm': {'rate':-5,'pitch':-5,'volume':5},
 'energetic': {'rate':12,'pitch':8,'volume':10}, 'calm': {'rate':-12,'pitch':-8,'volume':0},
 'cinematic': {'rate':-8,'pitch':-12,'volume':8}, 'news': {'rate':5,'pitch':-3,'volume':8},
 'youthful': {'rate':8,'pitch':15,'volume':5}, 'mature': {'rate':-6,'pitch':-15,'volume':8}}
# Giọng Edge bổ sung theo phong cách khi ngôn ngữ có nhiều giọng (hiện tiếng Anh);
# ngôn ngữ khác giữ giọng mặc định và khác nhau bằng rate/pitch/volume.
VOICE_PROFILE_VOICES = {'en': {
 'female': {'natural':'en-US-JennyNeural','warm':'en-US-AriaNeural','energetic':'en-US-AriaNeural','calm':'en-US-MichelleNeural','cinematic':'en-US-MichelleNeural','news':'en-US-JennyNeural','youthful':'en-US-AriaNeural','mature':'en-US-MichelleNeural'},
 'male': {'natural':'en-US-GuyNeural','warm':'en-US-ChristopherNeural','energetic':'en-US-EricNeural','calm':'en-US-ChristopherNeural','cinematic':'en-US-ChristopherNeural','news':'en-US-GuyNeural','youthful':'en-US-EricNeural','mature':'en-US-ChristopherNeural'}}}
VOICE_LOCALES={'vi':'vi-VN','en':'en-US','es':'es-ES','pt':'pt-BR','de':'de-DE','fr':'fr-FR','ja':'ja-JP','ko':'ko-KR','id':'id-ID','th':'th-TH','ro':'ro-RO'}
def voice_catalog():
    """Catalog giọng đã kiểm chứng theo ngôn ngữ/quốc gia đích."""
    cat={}
    for lang,(female,male) in VOICES.items():
        cat[lang]={'locale':VOICE_LOCALES[lang],
          'female':list(dict.fromkeys([female]+list(VOICE_FALLBACKS.get(lang,{}).get('female',())))),
          'male':list(dict.fromkeys([male]+list(VOICE_FALLBACKS.get(lang,{}).get('male',()))))}
    return cat
def validate_voice_catalog():
    cat=voice_catalog(); errors=[]
    if set(cat)!=set(VOICE_LOCALES): errors.append('thiếu/thừa ngôn ngữ')
    for lang,info in cat.items():
        for gender in ('female','male'):
            voices=info[gender]
            if not voices: errors.append(f'{lang}/{gender} trống')
            for v in voices:
                if not v.startswith(info['locale']+'-'): errors.append(f'{v} không thuộc {info["locale"]}')
        for gender,profiles in VOICE_PROFILE_VOICES.get(lang,{}).items():
            for profile,v in profiles.items():
                if not v.startswith(info['locale']+'-'): errors.append(f'profile {lang}/{gender}/{profile} sai ngôn ngữ: {v}')
    if errors: raise ValueError('; '.join(errors))
    return cat
def voice_tuning(profile='natural', rate=None, pitch=None, volume=None):
    base=dict(VOICE_PROFILES.get(profile,VOICE_PROFILES['natural']))
    for k,v in [('rate',rate),('pitch',pitch),('volume',volume)]:
        if v is not None: base[k]=max(-50,min(50,int(v)))
    return base
GTTS_LANGS = {'vi','en','es','pt','de','fr','ja','ko','id','th','ro'}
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
def download(url, job_dir, progress=None):
    import yt_dlp
    opts = {
        'outtmpl': str(Path(job_dir) / 'source.%(ext)s'),
        'format': 'bv*[height<=1080]+ba/b[height<=1080]/b',
        'merge_output_format': 'mp4',
        'noplaylist': True, 'quiet': True, 'no_warnings': True,
        'progress_hooks': [lambda d: progress and progress(min(1,(d.get('downloaded_bytes') or 0)/max(1,d.get('total_bytes') or d.get('total_bytes_estimate') or 1)), d.get('downloaded_bytes'), d.get('total_bytes') or d.get('total_bytes_estimate'), 'byte đã tải')] if progress else [],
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


def transcribe(path, progress=None):
    global _model, _model_name
    from faster_whisper import WhisperModel
    name = os.environ.get('WHISPER_MODEL', 'small')
    if _model is None or _model_name != name:
        _model = WhisperModel(name, device='cpu', compute_type='int8')
        _model_name = name
    it, info = _model.transcribe(str(path), vad_filter=True, beam_size=5)
    segs=[]
    for seg in it:
        if seg.text.strip(): segs.append({'start': float(seg.start), 'end': float(seg.end), 'text': seg.text.strip()})
        if progress and getattr(info,'duration',0): progress(min(1,float(seg.end)/info.duration), round(float(seg.end),1), round(float(info.duration),1), 'giây đã nhận lời')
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



def translate(segs, target_code, log, progress=None):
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
        if progress: progress(len(out)/max(1,len(segs)), len(out), len(segs), 'câu đã dịch')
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
def _voice_candidates(lang, gender, preferred=None, profile='natural'):
    """Danh sách giọng thử lần lượt: giọng đã chọn trước, rồi giọng dự phòng."""
    gender = 'male' if gender == 'male' else 'female'
    if lang in VOICE_FALLBACKS:
        cand = list(VOICE_FALLBACKS[lang][gender])
    else:
        female, male = VOICES[lang]
        cand = [male, female] if gender == 'male' else [female, male]
    if lang not in VOICES: raise ValueError(f'Ngôn ngữ giọng đọc không hỗ trợ: {lang}')
    locale=VOICE_LOCALES[lang]
    cand=[v for v in cand if v.startswith(locale+'-')]  # dự phòng cùng ngôn ngữ/quốc gia, không bao giờ giọng nước khác
    pv=(VOICE_PROFILE_VOICES.get(lang,{}).get(gender,{}).get(profile))
    if pv:
        cand=[pv]+[v for v in cand if v!=pv]
    if preferred in cand:  # giọng vừa thành công được ưu tiên cho câu tiếp theo
        cand = cand[cand.index(preferred):] + cand[:cand.index(preferred)]
    return cand


def _candidates_for_voice(voice):
    for lang, info in voice_catalog().items():
        if voice in info['female']+info['male']:
            return _voice_candidates(lang, 'male' if voice in info['male'] and voice not in info['female'] else 'female', preferred=voice)
    for lang, pair in VOICES.items():
        if voice in pair:
            return _voice_candidates(lang, 'male' if voice == pair[1] else 'female', preferred=voice)
    return [voice]


def _valid_audio(path):
    """File cache chỉ được dùng lại khi có nội dung và đọc được thời lượng."""
    try:
        p = Path(path)
        return p.is_file() and p.stat().st_size >= 1024 and duration(p) > 0.1
    except Exception:
        return False


def _tts_chunks(text, limit=TTS_CHUNK_CHARS):
    """Chia câu dài thành đoạn ngắn theo dấu câu/mệnh đề/từ để TTS ổn định."""
    text = re.sub(r'\s+', ' ', str(text or '')).strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    def pack(pieces):
        out, cur = [], ''
        for piece in pieces:
            piece = piece.strip()
            if not piece:
                continue
            if len(piece) > limit:  # một từ/cụm không có khoảng trắng vẫn phải cắt cứng
                if cur:
                    out.append(cur); cur = ''
                out += [piece[i:i + limit] for i in range(0, len(piece), limit)]
            elif not cur:
                cur = piece
            elif len(cur) + 1 + len(piece) <= limit:
                cur += ' ' + piece
            else:
                out.append(cur); cur = piece
        if cur:
            out.append(cur)
        return out

    sentences = re.split(r'(?<=[.!?…。！？])\s+', text)
    pieces = []
    for s in sentences:
        if len(s) <= limit:
            pieces.append(s)
        else:  # câu quá dài: tách tiếp theo mệnh đề, rồi theo từ
            for clause in re.split(r'(?<=[,;:，；：])\s*', s):
                pieces += [clause] if len(clause) <= limit else pack(clause.split(' '))
    return pack(pieces)


def _env_float(name, default, lo, hi):
    try:
        return max(lo, min(hi, float(os.environ.get(name, default))))
    except (TypeError, ValueError):
        return default


def _tts_pause():
    pause = _env_float('EDGE_TTS_PAUSE', TTS_PAUSE, 0.0, 3.0)
    if pause:
        time.sleep(pause * random.uniform(0.8, 1.3))


def _synth_once(text, voice, out, tuning=None):
    """Một lần gọi Edge TTS, ghi ra file tạm rồi mới thay file đích khi hợp lệ."""
    import edge_tts, inspect
    kwargs = {}
    try:
        params = inspect.signature(edge_tts.Communicate.__init__).parameters
    except (TypeError, ValueError):
        params = {}
    # Tắt retry nội bộ của thư viện (nếu bản mới hỗ trợ) để vòng chờ giãn dần
    # ở _synth_chunk điều tiết nhịp gọi, tránh dồn dập khi bị giới hạn IP.
    if 'max_retries' in params:
        kwargs['max_retries'] = 0
    if 'retry_delay' in params:
        kwargs['retry_delay'] = 0
    t=voice_tuning(**(tuning or {})) if tuning else voice_tuning()
    # Edge TTS nhận rate/volume dạng +0%, pitch dạng +0Hz.
    for k,fmt in [('rate','{:+d}%'),('pitch','{:+d}Hz'),('volume','{:+d}%')]:
        if k in params: kwargs[k]=fmt.format(t[k])
    tmp = out.with_name(out.name + '.part.mp3')
    tmp.unlink(missing_ok=True)
    timeout = _env_float('EDGE_TTS_TIMEOUT', 90.0, 30.0, 180.0)

    async def save():
        await edge_tts.Communicate(text, voice, **kwargs).save(str(tmp))

    try:
        asyncio.run(asyncio.wait_for(save(), timeout=timeout))
        if not _valid_audio(tmp):
            raise RuntimeError('dịch vụ không trả về âm thanh hợp lệ')
        tmp.replace(out)
    finally:
        tmp.unlink(missing_ok=True)


def _lang_for_voices(voices):
    for lang, pair in VOICES.items():
        if any(v in pair for v in voices):
            return lang
    for v in voices:  # giọng dự phòng cùng ngôn ngữ, vd en-US-AriaNeural
        if isinstance(v, str) and v[:2] in VOICES:
            return v[:2]
    return None


def _gtts_once(text, lang, out):
    """Một lần gọi gTTS, ghi file tạm rồi thay đích khi hợp lệ."""
    from gtts import gTTS
    tmp = out.with_name(out.name + '.gtts.part.mp3')
    tmp.unlink(missing_ok=True)
    try:
        gTTS(text=text, lang=lang).save(str(tmp))
        if not _valid_audio(tmp):
            raise RuntimeError('gTTS không trả về âm thanh hợp lệ')
        tmp.replace(out)
    finally:
        tmp.unlink(missing_ok=True)


def _tts_job_state(prefer_gtts=False):
    """Trạng thái TTS dùng chung cho một job (không reset theo từng câu).

    ``prefer_gtts`` bám suốt job sau lần Edge hỏng đầu tiên;
    ``fallback_logged`` bảo đảm chỉ thông báo chuyển giọng một lần.
    Chấp nhận bool cũ để các caller ngoài build_dub vẫn tương thích.
    """
    if isinstance(prefer_gtts, dict):
        prefer_gtts.setdefault('prefer_gtts', False)
        prefer_gtts.setdefault('fallback_logged', False)
        return prefer_gtts
    return {'prefer_gtts': bool(prefer_gtts), 'fallback_logged': False}


def _gtts_chunk(text, lang, out, log, label, state=None):
    """gTTS dự phòng: thử lại giãn dần, đoạn dài chia <=180 ký tự rồi nối."""
    if lang not in GTTS_LANGS or os.environ.get('GTTS_FALLBACK', '1') == '0':
        return None
    attempts = int(_env_float('GTTS_MAX_ATTEMPTS', 3, 1, 5))
    chunks = _tts_chunks(text, 180) or [text]
    last = None
    for attempt in range(1, attempts + 1):
        try:
            if len(chunks) == 1:
                _gtts_once(chunks[0], lang, out)
            else:
                parts = []
                for idx, chunk in enumerate(chunks):
                    digest = hashlib.sha256(chunk.encode('utf-8')).hexdigest()[:12]
                    part = out.with_name(f'{out.stem}.gtts{idx + 1}-{digest}.mp3')
                    if not _valid_audio(part):
                        _gtts_once(chunk, lang, part)
                    parts.append(part)
                _concat_mp3(parts, out)
            if state is not None:
                state['prefer_gtts'] = True
                if log and not state.get('fallback_logged'):
                    state['fallback_logged'] = True
                    log(f'Đã chuyển sang gTTS dự phòng ({lang}) cho các câu còn lại trong job này.')
            elif log:
                log(f'Đã chuyển sang gTTS dự phòng ({lang}).')
            return f'gtts-{lang}'
        except Exception as e:
            last = e
            if attempt < attempts:
                delay = min(3.0, 0.8 * (2 ** (attempt - 1))) * random.uniform(0.75, 1.35)
                if log:
                    log(f'{label}: gTTS dự phòng lỗi (lần {attempt}/{attempts}), chờ {delay:.0f} giây rồi thử lại.')
                time.sleep(delay)
    if log:
        _err = re.sub(r"\s+", " ", str(last)).strip()[:200]
        log(f'{label}: gTTS dự phòng cũng lỗi: {_err}')
    return None


def _synth_chunk(text, voices, out, tries, log, label, lang=None, prefer_gtts=False, tuning=None):
    """Thử lần lượt các giọng với thời gian chờ nhân đôi + nhiễu ngẫu nhiên."""
    attempts = int(_env_float('EDGE_TTS_MAX_ATTEMPTS', min(tries, 2), 1, 8))  # 2 failures -> gTTS, no long per-sentence stall
    base = _env_float('EDGE_TTS_BASE_DELAY', TTS_BASE_DELAY, 0.5, 15.0)
    lang = lang or _lang_for_voices(voices)
    state = _tts_job_state(prefer_gtts)
    if state['prefer_gtts'] and lang:  # Edge đã hỏng ở câu trước: bám gTTS cả job
        used = _gtts_chunk(text, lang, out, log, label, state=state)
        if used:
            return used
        if lang in GTTS_LANGS and os.environ.get('GTTS_FALLBACK', '1') != '0':
            # Không quay lại Edge giữa job (tránh đổi giọng + chờ lỗi từng câu).
            raise RuntimeError(
                f'Không tạo được giọng gTTS dự phòng cho {label.lower()}. '
                'Các câu đã tạo xong được giữ lại; chờ vài phút rồi bấm Thử lại.')
        state['prefer_gtts'] = False  # gTTS bị tắt/không hỗ trợ: mới thử lại Edge
    last, tried = None, []
    for attempt in range(1, attempts + 1):
        voice = voices[(attempt - 1) % len(voices)]
        tried.append(voice)
        try:
            _synth_once(text, voice, out, tuning=tuning)
            return voice
        except Exception as e:  # đóng kết nối 1006, quá tải giọng, giới hạn IP...
            last = e
        if attempt < attempts:
            delay = min(TTS_MAX_DELAY, base * (2 ** (attempt - 1))) * random.uniform(0.75, 1.35)
            nxt = voices[attempt % len(voices)]
            if log:
                log(f'{label}: giọng {voice} bị dịch vụ đóng kết nối/lỗi tạm thời '
                    f'(lần {attempt}/{attempts}), chờ {delay:.0f} giây rồi thử giọng {nxt}.')
            time.sleep(delay)
    if lang:  # Edge failed: switch once; shared state keeps gTTS sticky for job
        used = _gtts_chunk(text, lang, out, log, label, state=state)
        if used:
            return used
    detail = re.sub(r'\s+', ' ', str(last)).strip()[:260]
    raise RuntimeError(
        f'Không tạo được giọng đọc cho {label.lower()} sau {attempts} lần thử '
        f'với các giọng {", ".join(dict.fromkeys(tried))} và gTTS dự phòng. Edge TTS đang '
        'đóng kết nối, có thể do giọng quá tải hoặc mạng/IP bị giới hạn tần suất. '
        'Các câu đã tạo xong được giữ lại: chờ vài phút, tắt VPN/proxy hoặc đổi '
        f'mạng rồi bấm Thử lại để chạy tiếp. Chi tiết: {detail}')


def _concat_mp3(parts, out):
    """Nối các đoạn mp3 của một câu dài thành một file, ghi qua file tạm."""
    lst = out.with_name(out.name + '.concat.txt')
    tmp = out.with_name(out.name + '.part.mp3')
    lst.write_text(''.join("file '%s'\n" % str(p.resolve()).replace("'", "'\\''") for p in parts),
                   encoding='utf-8')
    try:
        try:
            run(['ffmpeg', '-y', '-v', 'error', '-f', 'concat', '-safe', '0',
                 '-i', str(lst), '-c', 'copy', str(tmp)])
        except RuntimeError:  # tham số mã hóa khác nhau giữa các đoạn: mã hóa lại
            run(['ffmpeg', '-y', '-v', 'error', '-f', 'concat', '-safe', '0',
                 '-i', str(lst), '-codec:a', 'libmp3lame', '-q:a', '4', str(tmp)])
        if not _valid_audio(tmp):
            raise RuntimeError('Không nối được các đoạn giọng đọc của câu dài.')
        tmp.replace(out)
    finally:
        lst.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)


def synth(text, voice, out, tries=5, voices=None, log=None, label='Giọng đọc', lang=None, prefer_gtts=False, tuning=None, cached_voice=None):
    """Tạo giọng đọc cho một câu; dùng lại cache, chia đoạn dài, đổi giọng khi lỗi.

    Trả về giọng đã tạo thành công để câu sau ưu tiên giọng đó (tránh quay lại
    giọng đang quá tải và giữ giọng nhất quán). File `out` hợp lệ sẵn có được
    dùng lại nguyên vẹn, nên bấm Thử lại sẽ chạy tiếp từ câu chưa xong.
    """
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    cand = list(dict.fromkeys(voices)) if voices else _candidates_for_voice(voice)
    if lang:
        if lang not in VOICES: raise ValueError(f'Ngôn ngữ giọng đọc không hỗ trợ: {lang}')
        cand=[v for v in cand if v.startswith(VOICE_LOCALES[lang]+'-')]
        if not cand: raise ValueError(f'Không có giọng {VOICE_LOCALES[lang]} hợp lệ.')
    state = _tts_job_state(prefer_gtts)
    if _valid_audio(out):
        # Cache không tự cho biết giọng đã tạo; caller có file .voice thì
        # truyền vào để không ghi đè dấu gTTS bằng giọng Edge đầu danh sách.
        if cached_voice:
            if str(cached_voice).startswith('gtts-'):
                state['prefer_gtts'] = True
            return cached_voice
        return f'gtts-{lang}' if state['prefer_gtts'] and lang else cand[0]
    chunks = _tts_chunks(text)
    if not chunks or not re.search(r'[^\W_]', text, re.UNICODE):
        raise RuntimeError(f'{label} không có nội dung đọc được (chỉ có dấu câu/ký tự đặc biệt).')
    if len(chunks) == 1:
        used = _synth_chunk(chunks[0], cand, out, tries, log, label, lang=lang, prefer_gtts=state, tuning=tuning)
        _tts_pause()
        return used
    parts = []
    used = f'gtts-{lang}' if state['prefer_gtts'] and lang else cand[0]
    for idx, chunk in enumerate(chunks):
        digest = hashlib.sha256(chunk.encode('utf-8')).hexdigest()[:12]
        part = out.with_name(f'{out.stem}.part{idx + 1}-{digest}.mp3')
        part_voice = part.with_name(part.name + '.voice')
        if _valid_audio(part) and part_voice.is_file():
            saved_part_voice = part_voice.read_text('utf-8').strip()
            if saved_part_voice:
                used = saved_part_voice
                if used.startswith('gtts-'):
                    state['prefer_gtts'] = True
        if not _valid_audio(part):  # đoạn đã xong từ lần chạy trước được giữ lại
            rotated = cand[cand.index(used):] + cand[:cand.index(used)] if used in cand else cand
            used = _synth_chunk(chunk, rotated, part, tries, log,
                                 f'{label} (đoạn {idx + 1}/{len(chunks)})',
                                 lang=lang, prefer_gtts=state, tuning=tuning)
            try:
                part_voice.write_text(used, encoding='utf-8')
            except OSError:
                pass
            _tts_pause()
        parts.append(part)
    _concat_mp3(parts, out)
    return used


def decode(path, tempo=1.0, cwd=None):
    cmd = ['ffmpeg', '-v', 'error', '-i', str(path)]
    if abs(tempo - 1) > 0.01:
        cmd += ['-filter:a', f'atempo={tempo:.3f}']
    cmd += ['-f', 's16le', '-ar', str(SR), '-ac', '1', '-']
    import numpy as np
    return np.frombuffer(run(cmd, cwd), dtype=np.int16).astype(np.float32) / 32768.0


def duration(path):
    out = run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', str(path)])
    return float(out.decode().strip())


def build_dub(source, segs, lang, gender, bg_volume, work, out_wav, log, tick=lambda: None, voice_profile='natural', voice_rate=None, voice_pitch=None, voice_volume=None):
    """Tạo một file wav: tiếng gốc nhỏ lại + giọng đọc đặt đúng mốc thời gian từng câu."""
    work = Path(work)
    total = duration(source)
    import numpy as np
    mix = np.zeros(int(total * SR) + SR, dtype=np.float32)
    try:
        bg = decode(source) * bg_volume
        mix[:min(len(bg), len(mix))] += bg[:len(mix)]
    except RuntimeError:
        log('Video không có âm thanh gốc, chỉ dùng giọng đọc.')
    # Gọi TTS tuần tự từng câu (không song song) để tránh bị giới hạn tần suất.
    # Mỗi câu cache theo hash nội dung trong thư mục job và không bị xóa sau khi
    # trộn, nên Thử lại chỉ tạo tiếp các câu chưa xong.
    tuning=voice_tuning(voice_profile,voice_rate,voice_pitch,voice_volume)
    candidates = _voice_candidates(lang, gender, profile=voice_profile)
    tts_state = _tts_job_state()  # một state cho cả job: bám gTTS + log chuyển giọng 1 lần
    cache_dir = work / 'tts_cache'
    cache_dir.mkdir(parents=True, exist_ok=True)
    reused = 0
    for i, s in enumerate(segs):
        text = re.sub(r'\s+', ' ', str(s['text'] or '')).strip()
        if not re.search(r'[^\W_]', text, re.UNICODE):
            log(f'Lồng tiếng {i + 1}/{len(segs)} câu: bỏ qua câu chỉ có dấu câu.'); tick(i+1,len(segs)); continue
        digest = hashlib.sha256(f"tts-v3|{lang}|{gender}|{voice_profile}|{tuning}|{text}".encode('utf-8')).hexdigest()[:16]
        clip = cache_dir / f'tts_{lang}_{i:04d}_{digest}.mp3'
        was_cached = _valid_audio(clip)
        voice_file = clip.with_name(clip.name + '.voice')
        saved_voice = ''
        if was_cached and voice_file.is_file():
            # Câu cache tạo bằng giọng dự phòng thì các câu sau bám giọng đó,
            # tránh đổi giọng giữa video khi chạy tiếp sau lỗi.
            saved_voice = voice_file.read_text('utf-8').strip()
            if saved_voice.startswith('gtts-'):
                tts_state['prefer_gtts'] = True
            if saved_voice in candidates:
                candidates = candidates[candidates.index(saved_voice):] + candidates[:candidates.index(saved_voice)]
        used = synth(text, candidates[0], clip, voices=candidates, log=log,
                     label=f'Lồng tiếng câu {i + 1}/{len(segs)}', lang=lang,
                     prefer_gtts=tts_state, tuning=tuning,
                     cached_voice=saved_voice or None)
        if str(used).startswith('gtts-'):
            tts_state['prefer_gtts'] = True
        if not (was_cached and saved_voice):
            try:
                voice_file.write_text(used, encoding='utf-8')
            except OSError:
                pass
        if used in candidates:  # bám giọng vừa thành công cho các câu sau
            candidates = candidates[candidates.index(used):] + candidates[:candidates.index(used)]
        reused += 1 if was_cached else 0
        a = decode(clip)
        nxt = segs[i + 1]['start'] if i + 1 < len(segs) else total
        slot = max(0.5, nxt - s['start'])
        dur = len(a) / SR
        if dur > slot:  # đọc nhanh lên (tối đa 1.5x) để khỏi chồng sang câu sau
            a = decode(clip, min(dur / slot, 1.5))
        st = int(s['start'] * SR)
        end = min(st + len(a), len(mix))
        mix[st:end] += a[:end - st]
        log(f'Lồng tiếng {i + 1}/{len(segs)} câu'
            + (' (dùng lại bản đã tạo trước đó)' if was_cached else ''))
        tick(i+1,len(segs))
    if reused:
        log(f'Đã dùng lại {reused}/{len(segs)} câu giọng đọc đã tạo từ lần chạy trước.')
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
    'music_enabled': False, 'music_volume': 0.15, 'music_fade_in': 2.0,
    'music_fade_out': 3.0, 'music_ducking': True, 'music_file': '',
    'export_speed': 'balanced', 'export_encoder': 'auto',
    'aspect_ratio': 'original', 'aspect_mode': 'fit',
    'aspect_offset_x': 0, 'aspect_offset_y': 0,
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


ASPECT_RATIOS = {'original': None, '9:16': 9/16, '16:9': 16/9, '1:1': 1.0, '4:5': 4/5}


def aspect_output_size(source_size, options=None):
    """Kích thước canvas đích: giữ xấp xỉ số pixel nguồn, cạnh chẵn, tối đa 1920."""
    o = normalize_render_options(options)
    ratio = ASPECT_RATIOS[o['aspect_ratio']]
    if not source_size or ratio is None:
        return None
    sw, sh = max(2, int(source_size[0])), max(2, int(source_size[1]))
    import math
    w = math.sqrt(sw * sh * ratio); h = w / ratio
    long_edge = max(w, h)
    if long_edge > 1920:
        w *= 1920 / long_edge; h *= 1920 / long_edge
    even = lambda v: max(2, int(round(v / 2)) * 2)
    return even(w), even(h)


def aspect_filter(src, dst, source_size, options=None):
    """Filter đổi tỉ lệ một lượt; trả (filter, (w,h)) hoặc (None,None) nếu giữ gốc."""
    o = normalize_render_options(options)
    size = aspect_output_size(source_size, o)
    if not size:
        return None, None
    w, h = size
    fx = 0.5 + o['aspect_offset_x'] / 100
    fy = 0.5 + o['aspect_offset_y'] / 100
    if o['aspect_mode'] == 'fill':
        chain = (f"[{src}]scale={w}:{h}:force_original_aspect_ratio=increase:flags=bicubic,"
                 f"crop={w}:{h}:x='(iw-ow)*{fx:.3f}':y='(ih-oh)*{fy:.3f}',setsar=1[{dst}]")
    elif o['aspect_mode'] == 'blur_pad':
        bw, bh = max(2, w // 16 * 2), max(2, h // 16 * 2)
        chain = (f"[{src}]split[afg][abg];"
                 f"[abg]scale={w}:{h}:force_original_aspect_ratio=increase:flags=bilinear,"
                 f"crop={w}:{h}:x='(iw-ow)*{fx:.3f}':y='(ih-oh)*{fy:.3f}',"
                 f"scale={bw}:{bh}:flags=bilinear,scale={w}:{h}:flags=bicubic,"
                 f"boxblur=luma_radius=2:luma_power=1:chroma_radius=1:chroma_power=1[ablur];"
                 f"[afg]scale={w}:{h}:force_original_aspect_ratio=decrease:flags=bicubic[afit];"
                 f"[ablur][afit]overlay=x='(W-w)*{fx:.3f}':y='(H-h)*{fy:.3f}',setsar=1[{dst}]")
    else:  # fit: giữ toàn bộ hình, đệm đen theo vị trí lệch
        chain = (f"[{src}]scale={w}:{h}:force_original_aspect_ratio=decrease:flags=bicubic,"
                 f"pad={w}:{h}:x='(ow-iw)*{fx:.3f}':y='(oh-ih)*{fy:.3f}':color=black,setsar=1[{dst}]")
    return chain, size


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
    # Migrate removed modes: black/noise -> manual blur; keep OCR premium.
    if o['cover_mode'] in ('black','noise_inpaint','noise'): o['cover_mode']='blur'
    o['cover_mode'] = o['cover_mode'] if o['cover_mode'] in ('none', 'blur', 'ocr_bbox') else 'none'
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
    o['music_enabled'] = bool(o.get('music_enabled'))
    o['music_volume'] = _clamp(o.get('music_volume', 0.15), 0.0, 1.0, 0.15)
    o['music_fade_in'] = _clamp(o.get('music_fade_in', 2.0), 0.0, 15.0, 2.0)
    o['music_fade_out'] = _clamp(o.get('music_fade_out', 3.0), 0.0, 15.0, 3.0)
    o['music_ducking'] = bool(o.get('music_ducking', True))
    mf = str(o.get('music_file') or '')
    o['music_file'] = mf if re.fullmatch(r'music\.(mp3|wav|m4a|ogg|flac)', mf) else ''
    o['export_speed'] = o.get('export_speed') if o.get('export_speed') in ('fast','balanced','quality') else 'balanced'
    o['export_encoder'] = o.get('export_encoder') if o.get('export_encoder') in ('auto','cpu') else 'auto'
    ratio = str(o.get('aspect_ratio') or 'original').strip().lower().replace(' ', '')
    ratio = {'goc':'original','gốc':'original','source':'original','9/16':'9:16','16/9':'16:9','1/1':'1:1','4/5':'4:5'}.get(ratio, ratio)
    o['aspect_ratio'] = ratio if ratio in ASPECT_RATIOS else 'original'
    mode = str(o.get('aspect_mode') or 'fit').strip().lower()
    mode = {'crop':'fill','fill_crop':'fill','pad':'fit','blur':'blur_pad','blurred':'blur_pad','blurred_pad':'blur_pad'}.get(mode, mode)
    o['aspect_mode'] = mode if mode in ('fit','fill','blur_pad') else 'fit'
    o['aspect_offset_x'] = _clamp(o.get('aspect_offset_x', 0), -50, 50, 0)
    o['aspect_offset_y'] = _clamp(o.get('aspect_offset_y', 0), -50, 50, 0)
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


def _even_at_least(value, minimum=2):
    return max(minimum, int(round(float(value) / 2)) * 2)


def _numeric_box(box, size):
    """Fraction box -> even pixel box clamped inside the probed source frame."""
    x, y, w, h = [float(v) for v in box]
    sw, sh = int(size[0]), int(size[1])
    px = min(max(0, int(x * sw / 2) * 2), max(0, sw - 4))
    py = min(max(0, int(y * sh / 2) * 2), max(0, sh - 4))
    pw = min(_even_at_least(w * sw, 4), sw - px)
    ph = min(_even_at_least(h * sh, 4), sh - py)
    if pw % 2: pw -= 1
    if ph % 2: ph -= 1
    return px, py, max(2, pw), max(2, ph)


def _box_union(a, b):
    x0, y0 = min(a[2], b[2]), min(a[3], b[3])
    x1 = max(a[2] + a[4], b[2] + b[4]); y1 = max(a[3] + a[5], b[3] + b[5])
    return [min(a[0], b[0]), max(a[1], b[1]), x0, y0, x1 - x0, y1 - y0]


def _merge_ocr_boxes(segs, max_boxes=12):
    """Merge nearby/time-overlapping OCR boxes and hard-cap filter graph size."""
    boxes = [list(map(float, seg)) for seg in (segs or []) if len(seg) >= 6]
    changed = True
    while changed:
        changed = False
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                a, b = boxes[i], boxes[j]
                time_close = a[0] <= b[1] + 1.0 and b[0] <= a[1] + 1.0
                near = (a[2] <= b[2] + b[4] + 0.03 and b[2] <= a[2] + a[4] + 0.03 and
                        a[3] <= b[3] + b[5] + 0.03 and b[3] <= a[3] + a[5] + 0.03)
                if time_close and near:
                    boxes[i] = _box_union(a, b); del boxes[j]
                    changed = True; break
            if changed: break
    while len(boxes) > max_boxes:
        best = None
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                u = _box_union(boxes[i], boxes[j])
                cost = u[4] * u[5] - boxes[i][4] * boxes[i][5] - boxes[j][4] * boxes[j][5]
                if best is None or cost < best[0]: best = (cost, i, j, u)
        _, i, j, u = best; boxes[i] = u; del boxes[j]
    return [tuple(b) for b in sorted(boxes, key=lambda b: (b[0], b[3], b[2]))]


def _simplify_ocr_boxes(segs, max_bands=3):
    """Fallback cover: a few always-on union bands, no per-box enable timing."""
    bands = []
    for seg in sorted((list(map(float, s)) for s in (segs or [])), key=lambda s: (s[3], s[2])):
        hit = next((b for b in bands if seg[3] <= b[3] + b[5] + 0.04 and b[3] <= seg[3] + seg[5] + 0.04), None)
        if hit is None: bands.append(seg)
        else: hit[:] = _box_union(hit, seg)
    while len(bands) > max_bands:
        bands.sort(key=lambda b: b[3])
        gaps = [(bands[i + 1][3] - (bands[i][3] + bands[i][5]), i) for i in range(len(bands) - 1)]
        i = min(gaps)[1]; bands[i] = _box_union(bands[i], bands[i + 1]); del bands[i + 1]
    return [tuple(b) for b in bands]


def _blurred_cover_chain(src, dst, boxes, o, size, tag='c', use_enable=True):
    """One blurred full-frame branch, numeric crops/overlays for every box.

    The old graph split/scaled/boxblurred per OCR box with expressions such as
    scale=iw/17:ih/17.  A short text box could shrink to 2 px high, where
    boxblur radius 2 is invalid; that branch then produced no frames and the
    overlay waited forever at frame 0 for every encoder.  Here all geometry
    is precomputed from ffprobe, the tiny intermediate is at least 8x8, and
    scale-back dimensions are exact.
    """
    boxes = [tuple(map(float, b)) for b in boxes]
    if not boxes or not size:
        return f'[{src}]null[{dst}]'
    sw, sh = _even_at_least(size[0]), _even_at_least(size[1])
    strength = o['cover_strength'] / 100
    shrink = max(4, round(6 + strength * 26))
    small_w = min(sw, _even_at_least(sw / shrink, 8))
    small_h = min(sh, _even_at_least(sh / shrink, 8))
    parts = [f'[{src}]split[cmain{tag}][csrc{tag}]',
             f'[csrc{tag}]scale={small_w}:{small_h}:flags=bilinear,'
             f'boxblur=luma_radius=2:luma_power=1:chroma_radius=1:chroma_power=1,scale={sw}:{sh}:flags=bilinear[cblur{tag}]']
    if len(boxes) == 1:
        blurred = [f'cblur{tag}']
    else:
        blurred = [f'cb{tag}_{i}' for i in range(len(boxes))]
        parts.append(f"[cblur{tag}]split={len(boxes)}" + ''.join(f'[{b}]' for b in blurred))
    current = f'cmain{tag}'
    for i, box in enumerate(boxes):
        t0, t1 = box[0], box[1]
        x, y, w, h = _numeric_box(box[2:6], (sw, sh))
        patch = f'cp{tag}_{i}'
        parts.append(f'[{blurred[i]}]crop=w={w}:h={h}:x={x}:y={y}[{patch}]')
        out = dst if i == len(boxes) - 1 else f'cm{tag}_{i}'
        enable = f":enable='between(t,{max(0.0,t0):.2f},{max(t0,t1):.2f})'" if use_enable else ''
        parts.append(f'[{current}][{patch}]overlay=x={x}:y={y}{enable}[{out}]')
        current = out
    return ';'.join(parts)


def _blur_chain(src, dst, x, y, w, h, o, tag, enable=None, size=(1280, 720)):
    """Compatibility wrapper for one manual/OCR region."""
    t0, t1 = enable if enable else (0.0, 0.0)
    return _blurred_cover_chain(src, dst, [(t0, t1, x, y, w, h)], o, size,
                                tag=tag, use_enable=bool(enable))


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
        return _merge_ocr_boxes(raw, max_boxes=12)
    except Exception:
        return []
    finally:
        shutil.rmtree(work, ignore_errors=True)

def _has_audio(path):
    try:
        out = run(['ffprobe', '-v', 'error', '-select_streams', 'a', '-show_entries',
                   'stream=index', '-of', 'csv=p=0', str(path)])
        return bool(out.decode().strip())
    except Exception:
        return False


def music_audio_filter(o, dur, main_idx, music_idx):
    o=normalize_render_options(o); dur=max(0.5,float(dur))
    fi=min(o['music_fade_in'],dur/2); fo=min(o['music_fade_out'],dur/2)
    main_src=f'{main_idx}:a:0' if main_idx is not None else '0:a:0'
    chain=f"[{main_src}]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo[maina]"
    chain+=(f";[{music_idx}:a:0]atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,"
            f"aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,volume={o['music_volume']:.3f}")
    if fi>0.05: chain+=f",afade=t=in:st=0:d={fi:.3f}"
    if fo>0.05: chain+=f",afade=t=out:st={max(0.0,dur-fo):.3f}:d={fo:.3f}"
    chain+='[mus]'
    if o['music_ducking']:
        chain+=(";[maina]asplit=2[main1][side];[mus][side]sidechaincompress=threshold=0.02:ratio=8:attack=20:release=300[duck];"
                "[main1][duck]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[aout]")
    else:
        chain+=';[maina][mus]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[aout]'
    return chain


EXPORT_ENCODERS = ('h264_nvenc', 'h264_qsv', 'h264_amf', 'libx264')
_ENCODER_CACHE = None

def _probe_encoder(name):
    """Encoder có trong ffmpeg chưa chắc dùng được (thiếu GPU/driver): thử encode thật 3 khung."""
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0
    cmd = ['ffmpeg','-hide_banner','-loglevel','error','-f','lavfi','-i',
           'testsrc=size=256x144:rate=10','-frames:v','3'] + video_codec_args(name) + ['-f','null','-']
    try:
        return subprocess.run(cmd,capture_output=True,timeout=10,creationflags=flags).returncode == 0
    except Exception:
        return False

def _encoder_probe_cache():
    import tempfile
    cache_file = Path(tempfile.gettempdir()) / 'video-dub-tool-encoders.json'
    try:
        exe = __import__('shutil').which('ffmpeg') or 'ffmpeg'
        stamp = f"{exe}:{Path(exe).stat().st_mtime_ns if Path(exe).exists() else 0}"
    except Exception:
        stamp = ''
    data = {}
    try:
        cached = json.loads(cache_file.read_text(encoding='utf-8'))
        if cached.get('stamp') == stamp and isinstance(cached.get('probe'), dict):
            data = {k: bool(v) for k,v in cached['probe'].items() if k in EXPORT_ENCODERS}
    except Exception:
        pass
    return cache_file, stamp, data

def _encoder_usable(name, listed=None):
    """Probe tuần tự, cache từng encoder; máy ít RAM không probe song song."""
    global _ENCODER_CACHE
    if _ENCODER_CACHE is None:
        _ENCODER_CACHE = {}
    if name in _ENCODER_CACHE:
        return _ENCODER_CACHE[name]
    cache_file, stamp, data = _encoder_probe_cache()
    if name in data:
        _ENCODER_CACHE[name] = data[name]
        return data[name]
    if listed is None:
        try:
            listed = run(['ffmpeg','-hide_banner','-encoders']).decode('utf-8','replace')
        except Exception:
            listed = ''
    ok = name in listed and _probe_encoder(name)
    _ENCODER_CACHE[name] = ok
    data[name] = ok
    try:
        cache_file.write_text(json.dumps({'stamp':stamp,'probe':data}), encoding='utf-8')
    except Exception:
        pass
    return ok

def available_video_encoders(force=False):
    """Danh sách encoder dùng được theo ưu tiên NVENC -> QSV -> AMF -> libx264.
    Chỉ dùng cho kiểm tra/chẩn đoán; render thường dừng probe ở GPU đầu tiên."""
    global _ENCODER_CACHE
    if force:
        _ENCODER_CACHE = {}
    try:
        listed = run(['ffmpeg','-hide_banner','-encoders']).decode('utf-8','replace')
    except Exception:
        listed = ''
    found = [e for e in EXPORT_ENCODERS if _encoder_usable(e, listed)]
    return found or ['libx264']

def choose_video_encoder(options=None):
    """Ưu tiên RTX/NVENC; chỉ probe QSV/AMF khi encoder trước không dùng được."""
    o = normalize_render_options(options)
    if o['export_encoder'] == 'cpu':
        return 'libx264'
    try:
        listed = run(['ffmpeg','-hide_banner','-encoders']).decode('utf-8','replace')
    except Exception:
        listed = ''
    for encoder in EXPORT_ENCODERS:
        if _encoder_usable(encoder, listed):
            return encoder
    return 'libx264'

def fallback_video_encoders(chosen):
    """Sinh encoder dự phòng lười: QSV/AMF chỉ bị probe nếu NVENC render lỗi."""
    if chosen == 'copy':
        return
    start = EXPORT_ENCODERS.index(chosen) + 1 if chosen in EXPORT_ENCODERS else 0
    for encoder in EXPORT_ENCODERS[start:]:
        if encoder == 'libx264' or _encoder_usable(encoder):
            yield encoder

def video_codec_args(encoder, speed='balanced'):
    """Cân bằng giữ nguyên chất lượng cũ trên CPU (veryfast/CRF20)."""
    speed = speed if speed in ('fast','balanced','quality') else 'balanced'
    if encoder == 'h264_nvenc':
        preset,cq = {'fast':('p2','24'),'balanced':('p4','21'),'quality':('p6','19')}[speed]
        return ['-c:v',encoder,'-preset',preset,'-rc','vbr','-cq',cq,'-b:v','0','-surfaces','16','-rc-lookahead','0','-pix_fmt','nv12']
    if encoder == 'h264_qsv':
        preset,q = {'fast':'veryfast','balanced':'medium','quality':'slow'}[speed], {'fast':'24','balanced':'21','quality':'19'}[speed]
        return ['-c:v',encoder,'-preset',preset,'-global_quality',q,'-async_depth','1','-look_ahead','0','-pix_fmt','nv12']
    if encoder == 'h264_amf':
        quality,qp = {'fast':('speed','26'),'balanced':('balanced','23'),'quality':('quality','20')}[speed]
        return ['-c:v',encoder,'-usage','transcoding','-quality',quality,'-rc','cqp','-qp_i',qp,'-qp_p',qp,'-pix_fmt','nv12']
    preset,crf = {'fast':('ultrafast','23'),'balanced':('veryfast','20'),'quality':('medium','18')}[speed]
    return ['-c:v','libx264','-preset',preset,'-crf',crf,'-threads','4','-x264opts','rc-lookahead=10:sync-lookahead=0','-pix_fmt','yuv420p']

def _video_size(path):
    try:
        out = run(['ffprobe','-v','error','-select_streams','v:0','-show_entries','stream=width,height','-of','csv=p=0',str(path)]).decode().strip()
        w,h = out.split(',')[:2]; return int(w),int(h)
    except Exception:
        return None


def run_unit_checks():
    """Kiểm tra hồi quy không cần mạng: catalog giọng, tuning, nhạc, phụ đề/che chữ."""
    validate_voice_catalog()
    for lang in VOICES:
        for gender in ('female','male'):
            for profile in VOICE_PROFILES:
                cand=_voice_candidates(lang,gender,profile=profile)
                assert cand and all(v.startswith(VOICE_LOCALES[lang]+'-') for v in cand), (lang,gender,profile,cand)
    assert voice_tuning('energetic',999,-999,None)=={'rate':50,'pitch':-50,'volume':10}
    o=normalize_render_options({'music_enabled':True,'music_volume':9,'music_fade_in':99,'music_fade_out':-1,'music_file':'evil.mp3;rm','sub_font':'Bad','sub_color':'red','cover_mode':'bad','cover_y':999})
    assert o['music_volume']==1 and o['music_fade_in']==15 and o['music_fade_out']==0 and o['music_file']==''
    assert o['sub_font']=='Arial' and o['sub_color']=='#FFFFFF' and o['cover_mode']=='none' and o['cover_y']==82
    f=music_audio_filter({'music_enabled':True,'music_volume':0.15,'music_fade_in':2,'music_fade_out':3,'music_ducking':True},10,1,2)
    assert 'volume=0.150' in f and 'afade=t=in' in f and 'afade=t=out:st=7.000' in f and 'sidechaincompress' in f
    assert 'FontName=Arial' in subtitle_style({'sub_font':'Arial','sub_size':24})
    import inspect; assert all('progress' in inspect.signature(f).parameters for f in (download,transcribe,translate,render))
    nc=_blur_chain('0:v','v0',0,.82,1,.15,normalize_render_options({'cover_strength':100}),'t')
    assert normalize_render_options({'cover_mode':'black'})['cover_mode']=='blur'
    assert normalize_render_options({'cover_mode':'noise_inpaint'})['cover_mode']=='blur'
    assert normalize_render_options({'export_speed':'bad'})['export_speed']=='balanced'
    ao=normalize_render_options({'aspect_ratio':'9/16','aspect_mode':'crop','aspect_offset_x':999,'aspect_offset_y':-999})
    assert ao['aspect_ratio']=='9:16' and ao['aspect_mode']=='fill' and ao['aspect_offset_x']==50 and ao['aspect_offset_y']==-50
    assert aspect_output_size((1920,1080),{'aspect_ratio':'9:16'})==(1080,1920)
    assert aspect_output_size((576,1024),{'aspect_ratio':'16:9'})==(1024,576)
    assert aspect_output_size((1920,1080),{'aspect_ratio':'original'}) is None
    for mode,needle in (('fit','pad=1080:1920'),('fill','crop=1080:1920'),('blur_pad','boxblur')):
        af,asz=aspect_filter('v0','v1',(1920,1080),{'aspect_ratio':'9:16','aspect_mode':mode,'aspect_offset_x':25})
        assert asz==(1080,1920) and needle in af and 'setsar=1' in af
    assert video_codec_args('libx264','balanced')[1:6]==['libx264','-preset','veryfast','-crf','20']
    _tts_fallback_unit_check()
    _watchdog_unit_check()
    assert '-surfaces' in video_codec_args('h264_nvenc','fast') and '-async_depth' in video_codec_args('h264_qsv','fast')
    assert 'h264_nvenc' in video_codec_args('h264_nvenc','fast') and 'h264_qsv' in video_codec_args('h264_qsv','quality') and 'h264_amf' in video_codec_args('h264_amf','balanced')
    assert 'noise=' not in nc and 'chroma_radius=1' in nc and 'iw/' not in nc and 'trunc(iw*' not in nc
    many=[(i,i+1,0.05+(i%5)*0.18,0.05+(i//5)*0.12,0.08,0.03) for i in range(40)]
    merged=_merge_ocr_boxes(many); assert 0 < len(merged) <= 12
    simple=_simplify_ocr_boxes(many); assert 0 < len(simple) <= 3
    ocr_chain=_blurred_cover_chain('vsrc','v0',[(0,4,.6192,.2188,.1856,.057),(0,75,.516,.6467,.0658,.0371)],normalize_render_options({'cover_strength':100}),(1280,720),tag='ocr')
    assert ocr_chain.count('boxblur=')==1 and 'scale=iw/' not in ocr_chain and 'crop=w=238:h=42:x=792:y=156' in ocr_chain
    assert 'scale=40:22' in ocr_chain  # tiny intermediate stays >=8px for boxblur
    # Fallback regression: detailed+simple OCR stall at frame 0, no-cover must
    # still be attempted with the same encoder (not banned across stages).
    _saved={k:globals()[k] for k in ('_render_once','choose_video_encoder','_ocr_segments')}
    _attempts=[]
    def _fake_render_once(*args,**kwargs):
        oo=args[5] if len(args)>5 else kwargs.get('options') or {}
        _attempts.append((oo.get('_cover_stage'),oo.get('cover_mode'),kwargs.get('encoder')))
        if oo.get('cover_mode')!='none': raise RenderStalledError(kwargs.get('encoder'),25,0,0.4)
        return 'ok'
    try:
        globals()['_render_once']=_fake_render_once
        globals()['choose_video_encoder']=lambda options=None:'h264_nvenc'
        globals()['_ocr_segments']=lambda *a,**k:[(0,4,.6,.2,.18,.05)]
        assert render('/tmp','in.mp4','voice.wav','sub.srt','out.mp4',{'cover_mode':'ocr_bbox','aspect_ratio':'1:1','aspect_mode':'fill'})=='ok'
        assert _attempts==[('detailed','ocr_bbox','h264_nvenc'),('simple','ocr_bbox','h264_nvenc'),('none','none','h264_nvenc')],_attempts
    finally:
        globals().update(_saved)
    return f"{len(VOICES)} ngôn ngữ × 2 giới × {len(VOICE_PROFILES)} phong cách; nhạc/phụ đề/che chữ/tỉ lệ khung đạt"


def _tts_fallback_unit_check():
    """Edge hỏng câu đầu -> gTTS bám cả job, chỉ log chuyển giọng một lần."""
    import tempfile
    saved = {k: globals()[k] for k in ('_synth_once', '_gtts_once', '_valid_audio', '_tts_pause')}
    edge_calls, gtts_calls, logs = [], [], []
    _real_sleep = time.sleep; time.sleep = lambda _s: None
    def fake_edge(text, voice, out, tuning=None):
        edge_calls.append(voice)
        raise RuntimeError('edge closed')
    def fake_gtts(text, lang, out):
        gtts_calls.append(lang)
        Path(out).write_bytes(b'x' * 2048)
    try:
        globals()['_synth_once'] = fake_edge
        globals()['_gtts_once'] = fake_gtts
        globals()['_valid_audio'] = lambda p: Path(p).is_file() and Path(p).stat().st_size >= 1024
        globals()['_tts_pause'] = lambda: None
        state = _tts_job_state()
        with tempfile.TemporaryDirectory() as td:
            for i in range(5):
                used = synth(f'Propoziția {i + 1}.', VOICES['ro'][0], Path(td) / f'{i}.mp3',
                             tries=2, voices=list(VOICES['ro']), log=logs.append,
                             label=f'Lồng tiếng câu {i + 1}/5', lang='ro', prefer_gtts=state)
                assert used == 'gtts-ro', used
                logs.append(f'Lồng tiếng {i + 1}/5 câu')
            cached = Path(td) / 'cached.mp3'; cached.write_bytes(b'x' * 2048)
            assert synth('Cache.', VOICES['ro'][0], cached, voices=list(VOICES['ro']),
                         lang='ro', prefer_gtts=state, cached_voice='gtts-ro') == 'gtts-ro'
        assert len(edge_calls) == 2, edge_calls  # chỉ câu đầu thử Edge
        assert gtts_calls == ['ro'] * 5, gtts_calls
        assert state == {'prefer_gtts': True, 'fallback_logged': True}, state
        fallback_logs = [x for x in logs if 'gTTS dự phòng' in x]
        assert fallback_logs == ['Đã chuyển sang gTTS dự phòng (ro) cho các câu còn lại trong job này.'], logs
        assert sum(bool(re.fullmatch(r'Lồng tiếng \d+/5 câu', x)) for x in logs) == 5, logs
    finally:
        time.sleep = _real_sleep
        globals().update(saved)


RENDER_STALL_TIMEOUT = 25.0

class RenderStalledError(RuntimeError):
    """FFmpeg còn chạy nhưng frame/thời gian xuất không tiến triển."""
    def __init__(self, encoder, timeout, frame=-1, seconds=-1.0):
        self.encoder = encoder; self.frame = frame; self.seconds = seconds
        super().__init__(f'Xuất bằng {encoder} bị đứng khung hình quá {timeout:.0f} giây.')

def _sanitized_ffmpeg_cmd(cmd):
    """Lệnh chẩn đoán không lộ tên file/đường dẫn/phụ đề của người dùng."""
    out=[]; skip=False
    for i,arg in enumerate(cmd):
        arg=str(arg)
        if skip:
            out.append('<input>'); skip=False; continue
        if arg=='-i':
            out.append(arg); skip=True; continue
        if i==len(cmd)-1 and not arg.startswith('-'):
            out.append('<output>'); continue
        if arg=='-filter_complex':
            out.append(arg); continue
        if i and cmd[i-1]=='-filter_complex':
            arg=re.sub(r"subtitles=[^:;]+", 'subtitles=<srt>', arg)
            arg=re.sub(r"force_style='[^']*'", "force_style='<style>'", arg)
            out.append(arg[:700]); continue
        out.append(arg)
    return ' '.join(out)

def _terminate_process(proc):
    if proc.poll() is not None:
        return
    try:
        proc.terminate(); proc.wait(timeout=3)
    except Exception:
        try:
            proc.kill(); proc.wait(timeout=3)
        except Exception:
            pass


def _ffmpeg_progress_position(stats,best_frame=-1,best_sec=-1.0):
    """Parse one FFmpeg -progress snapshot; out_time_ms is microseconds."""
    raw_frame=str(stats.get('frame','')).strip()
    frame=int(raw_frame) if raw_frame.isdigit() else best_frame
    sec=best_sec
    for key in ('out_time_us','out_time_ms'):
        raw=str(stats.get(key,'')).strip()
        if raw.lstrip('-').isdigit():
            sec=max(sec,int(raw)/1e6)
    return frame,sec

def _run_ffmpeg_progress(cmd, cwd, dur, progress=None, log=None, encoder='ffmpeg', stall_timeout=RENDER_STALL_TIMEOUT):
    """Chạy FFmpeg với watchdog theo frame/out_time thật.

    Heartbeat vẫn gọi progress cùng mốc để UI bỏ ETA cũ khi đứng; log chỉ ghi
    khi có tiến triển và tối đa mỗi 15 giây, tránh spam như ảnh chụp lỗi.
    """
    import queue, threading
    from collections import deque
    flags=subprocess.CREATE_NO_WINDOW if sys.platform=='win32' else 0
    proc=subprocess.Popen(cmd,cwd=cwd,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                          text=True,creationflags=flags)
    lines=queue.Queue(); errors=deque(maxlen=40)
    def pump(stream, sink):
        try:
            for line in stream:
                sink(line.rstrip())
        except Exception:
            pass
        finally:
            if sink is lines.put:
                lines.put(None)
    threading.Thread(target=pump,args=(proc.stdout,lines.put),daemon=True).start()
    threading.Thread(target=pump,args=(proc.stderr,errors.append),daemon=True).start()
    stats={}; started=time.monotonic(); last_advance=started; last_log=started
    best_frame=-1; best_sec=-1.0; last_reported=-1.0; last_heartbeat=started; logged_advance=False
    while True:
        try:
            line=lines.get(timeout=0.25)
        except queue.Empty:
            line=''
        now=time.monotonic()
        if line is None:
            break
        if line and '=' in line:
            k,v=line.strip().split('=',1); stats[k]=v
            frame,sec=_ffmpeg_progress_position(stats,best_frame,best_sec)
            if frame>best_frame or sec>best_sec+0.05:
                best_frame=max(best_frame,frame); best_sec=max(best_sec,sec); last_advance=now
                if progress and (best_sec-last_reported>=0.25 or best_sec>=dur):
                    last_reported=best_sec; last_heartbeat=now
                    progress(min(1,best_sec/dur),round(min(best_sec,dur),1),round(dur,1),'giây video đã xuất')
                if log and now-last_log>=15:
                    last_log=now; logged_advance=True
                    log(f"Đang xuất ({encoder}): {stats.get('fps','?')} fps, tốc độ {stats.get('speed','?')}, khung {best_frame}, {min(best_sec,dur):.1f}/{dur:.1f} giây.")
        if progress and now-last_heartbeat>=5:
            last_heartbeat=now
            sec=max(0.0,best_sec)
            progress(min(1,sec/dur),round(min(sec,dur),1),round(dur,1),'giây video đã xuất')
        if proc.poll() is None and now-last_advance>=stall_timeout:
            if log:
                log(f"Xuất bằng {encoder} đứng ở khung {max(0,best_frame)}, {max(0,best_sec):.1f}/{dur:.1f} giây quá {stall_timeout:.0f} giây; dừng FFmpeg để chuyển encoder dự phòng.")
            _terminate_process(proc)
            raise RenderStalledError(encoder,stall_timeout,best_frame,best_sec)
        if proc.poll() is not None and lines.empty():
            break
    proc.wait()
    if proc.returncode:
        raise RuntimeError(('\n'.join(errors))[-700:] or 'Xuất video thất bại')
    if progress: progress(1,round(dur,1),round(dur,1),'giây video đã xuất')
    if log:
        elapsed=max(0.01,time.monotonic()-started); frames=int(stats.get('frame') or 0) if str(stats.get('frame','')).isdigit() else 0
        log(f"Xuất xong ({encoder}): {frames/elapsed:.1f} fps, tốc độ {stats.get('speed','?')}, {elapsed:.1f} giây.")
    return stats

def _watchdog_unit_check():
    import tempfile
    # Parser checks are safe in every runtime, including the packaged GUI exe.
    assert _ffmpeg_progress_position({'frame':'30','out_time_ms':'1000000'})==(30,1.0)
    assert _ffmpeg_progress_position({'frame':'31','out_time_us':'1250000'},30,1.0)==(31,1.25)
    assert _ffmpeg_progress_position({'frame':'bad','out_time_ms':'bad'},30,1.0)==(30,1.0)
    if getattr(sys,'frozen',False):
        # Packaged selftest: sys.executable is VideoDubTool.exe (console=False),
        # not Python, so `sys.executable -c ...` cannot simulate FFmpeg progress
        # and previously tripped the 2-second simulated watchdog. Exercise the
        # real progress runner with bundled FFmpeg instead, allowing generous
        # startup time; the real render watchdog below remains 25 seconds.
        stats=_run_ffmpeg_progress(
            ['ffmpeg','-hide_banner','-loglevel','error','-progress','pipe:1','-nostats',
             '-f','lavfi','-i','testsrc=size=160x90:rate=10:duration=1',
             '-c:v','libx264','-pix_fmt','yuv420p','-f','null','-'],
            tempfile.gettempdir(),1,encoder='libx264',stall_timeout=15)
        assert int(stats.get('frame') or 0)>0
    else:
        # Source/CI simulation: here sys.executable really is Python. Keep the
        # short timeouts so a stalled child is proven to be terminated quickly.
        code=("import time; print('frame=0',flush=True); "
              "print('out_time_ms=1000000',flush=True); time.sleep(5)")
        started=time.monotonic()
        try:
            _run_ffmpeg_progress([sys.executable,'-c',code],tempfile.gettempdir(),10,
                                 encoder='h264_nvenc',stall_timeout=0.3)
        except RenderStalledError as e:
            assert e.encoder=='h264_nvenc' and time.monotonic()-started<3
        else:
            raise AssertionError('watchdog did not stop stalled process')
        ok=("print('frame=30',flush=True); print('out_time_ms=1000000',flush=True); "
            "print('progress=end',flush=True)")
        stats=_run_ffmpeg_progress([sys.executable,'-c',ok],tempfile.gettempdir(),1,
                                   encoder='libx264',stall_timeout=2)
        assert stats.get('frame')=='30'
    assert RENDER_STALL_TIMEOUT==25.0  # real renders keep the stall watchdog
    safe=_sanitized_ffmpeg_cmd(['ffmpeg','-i','private-name.mp4','-filter_complex',
                                "subtitles=secret.srt:force_style='FontName=Arial'",'out.mp4'])
    assert 'private-name' not in safe and 'secret.srt' not in safe and '<output>' in safe

def _render_once(job_dir, source_name, wav_name, srt_name, out_name, options=None, progress=None, log=None, encoder=None):
    """Chạy ffmpeg trong thư mục job; options=None giữ nguyên hành vi cũ.

    Nhạc nền (music_enabled + music_file trong thư mục job): lặp tới hết video,
    fade in/out, ducking sidechain dưới giọng đọc khi bật music_ducking.
    Mọi số đều đã kẹp khoảng ở normalize_render_options nên filter an toàn.
    """
    import re
    o = normalize_render_options(options)
    if srt_name and not re.fullmatch(r'[A-Za-z0-9_.-]+', srt_name):
        raise ValueError('Tên file phụ đề không hợp lệ.')
    music = bool(o['music_enabled'] and o['music_file']
                 and (Path(job_dir) / o['music_file']).is_file())
    if o['music_enabled'] and not music:
        raise RuntimeError('Đã bật nhạc nền nhưng không tìm thấy file nhạc. Hãy chọn lại file nhạc.')
    threads = 2  # RAM thấp: 2 luồng lọc/decode, tránh giữ nhiều khung hình
    cmd = ['ffmpeg', '-y', '-v', 'error', '-threads', '2', '-filter_complex_threads', str(threads), '-i', source_name]
    main_idx = None
    if wav_name:
        cmd += ['-i', wav_name]; main_idx = 1
    elif music and not _has_audio(Path(job_dir) / source_name):
        cmd += ['-f', 'lavfi', '-i', 'anullsrc=channel_layout=stereo:sample_rate=44100']
        main_idx = 1
    music_idx = None
    if music:
        music_idx = 2 if main_idx == 1 else 1
        cmd += ['-stream_loop', '-1', '-i', o['music_file']]
    cover = o['cover_mode'] != 'none'
    aspect = o['aspect_ratio'] != 'original'
    chains = []
    if cover or srt_name or aspect:
        size = _video_size(Path(job_dir) / source_name)
        # Normalize timestamps before split/overlay enable so t=0 is the first
        # frame even when the source container starts at a nonzero PTS.
        chain = '[0:v]settb=AVTB,setpts=PTS-STARTPTS[vsrc]'
        y, h = o['cover_y'] / 100, o['cover_height'] / 100
        stage = o.get('_cover_stage') or 'detailed'
        if o['cover_mode'] == 'blur':
            if not size: raise RuntimeError('Không đọc được kích thước video để che text gốc.')
            chain += ';' + _blurred_cover_chain(
                'vsrc', 'v0', [(0, 0, 0, y, 1, h)], o, size, tag='manual', use_enable=False)
        elif o['cover_mode'] == 'ocr_bbox':
            if not size: raise RuntimeError('Không đọc được kích thước video để che text gốc.')
            segs = o.get('_ocr_segments')
            if segs is None: segs = _ocr_segments(job_dir, source_name, o)
            if segs and stage == 'simple':
                boxes = _simplify_ocr_boxes(segs)
                chain += ';' + _blurred_cover_chain('vsrc', 'v0', boxes, o, size,
                                                    tag='ocrsimple', use_enable=False)
            elif segs:
                boxes = _merge_ocr_boxes(segs, max_boxes=12)
                chain += ';' + _blurred_cover_chain('vsrc', 'v0', boxes, o, size,
                                                    tag='ocr', use_enable=True)
            else:
                chain += ';' + _blurred_cover_chain(
                    'vsrc', 'v0', [(0, 0, 0, y, 1, h)], o, size, tag='ocrfallback', use_enable=False)
        else:
            chain += ';[vsrc]null[v0]'
        afilter, asize = aspect_filter('v0', 'v1', size, o)
        if afilter:
            chain += ';' + afilter
            base = 'v1'
        elif size and size[0] % 2 == 0 and size[1] % 2 == 0:
            base = 'v0'
        else:
            chain += ";[v0]scale='trunc(iw/2)*2':'trunc(ih/2)*2'[veven]"
            base = 'veven'
        chain += f";[{base}]subtitles={srt_name}:force_style='{subtitle_style(o)}'[vtmp]" if srt_name else f';[{base}]null[vtmp]'
        chain += ';[vtmp]setpts=PTS-STARTPTS[vout]'
        chains.append(chain)
        encoder = encoder or choose_video_encoder(o)
        vmap, vcodec = '[vout]', video_codec_args(encoder, o['export_speed'])
    else:
        encoder = 'copy'
        vmap, vcodec = '0:v:0', ['-c:v', 'copy']
    if music:
        dur = max(0.5, duration(Path(job_dir) / source_name))
        achain = music_audio_filter(o, dur, main_idx, music_idx)
        chains.append(achain)
        amap, acodec = '[aout]', ['-c:a', 'aac', '-b:a', '160k']
    else:
        amap = '1:a:0' if wav_name else '0:a?'
        acodec = ['-c:a', 'aac', '-b:a', '160k'] if wav_name else ['-c:a', 'copy']
    if chains:
        cmd += ['-filter_complex', ';'.join(chains)]
    cmd += ['-map', vmap, '-map', amap] + vcodec + acodec
    # Không +faststart: tránh ghi lại toàn file sau encode; MP4 vẫn phát/tải lên bình thường.
    source_dur = max(0.5, duration(Path(job_dir) / source_name))
    cmd += ['-max_muxing_queue_size', '256', '-t', f'{source_dur:.3f}', out_name]
    try: (Path(job_dir) / out_name).unlink(missing_ok=True)
    except Exception: pass
    if log:
        mode = {'fast':'Nhanh','balanced':'Cân bằng','quality':'Chất lượng'}[o['export_speed']]
        log(f"Xuất video một lượt: encoder={encoder}, chế độ={mode}, tỉ lệ={o['aspect_ratio']}/{o['aspect_mode']}, luồng lọc={threads}" + (' (copy stream, không encode lại).' if encoder=='copy' else '.'))
        log('Lệnh FFmpeg (đã ẩn tên file): ' + _sanitized_ffmpeg_cmd(cmd))
    cmd[1:1]=['-progress','pipe:1','-nostats']
    _run_ffmpeg_progress(cmd, job_dir, source_dur, progress=progress, log=log, encoder=encoder)



def render(job_dir, source_name, wav_name, srt_name, out_name, options=None, progress=None, log=None):
    """Export with graph simplification before giving up.

    Detailed OCR -> simplified always-on union bands -> no cover.  A stall at
    frame 0/1 is treated as a filter/input graph problem, so the graph is
    simplified immediately instead of burning 25s on every encoder with the
    same graph.  Crucially, stalled encoders are reset for each simpler stage:
    the old code kept them banned across stages, so the no-cover fallback was
    skipped entirely after all encoders stalled on the OCR graph.
    """
    o = normalize_render_options(options)
    needs_encode = bool(srt_name or o['cover_mode'] != 'none' or o['aspect_ratio'] != 'original')
    chosen = choose_video_encoder(o) if needs_encode else 'copy'
    ocr_segs = None
    if o['cover_mode'] == 'ocr_bbox':
        ocr_segs = o.get('_ocr_segments')
        if ocr_segs is None:
            ocr_segs = _ocr_segments(job_dir, source_name, o)
    if o['cover_mode'] == 'ocr_bbox':
        stages = [('detailed', 'ocr_bbox'), ('simple', 'ocr_bbox'), ('none', 'none')]
    elif o['cover_mode'] == 'blur':
        stages = [('detailed', 'blur'), ('none', 'none')]
    else:
        stages = [('none', 'none')]
    last = None
    for stage_index, (stage, cover_mode) in enumerate(stages):
        stalled = set()  # reset per stage so simpler/no-cover graphs get tried
        encoder_iter = iter([chosen]) if chosen == 'copy' else _encoder_sequence(chosen)
        for encoder in encoder_iter:
            if encoder in stalled:
                continue
            oo = dict(o); oo['cover_mode'] = cover_mode; oo['_cover_stage'] = stage
            if ocr_segs is not None: oo['_ocr_segments'] = ocr_segs
            try:
                return _render_once(job_dir, source_name, wav_name, srt_name, out_name,
                                    oo, progress, log=log, encoder=encoder)
            except RenderStalledError as e:
                last = e; stalled.add(encoder)
                frame0 = getattr(e, 'frame', -1) <= 1
                if log:
                    if frame0 and stage_index < len(stages) - 1:
                        log(f"{encoder} đứng ở khung đầu với che text {stage}; tự đơn giản hóa che text rồi thử lại.")
                    else:
                        log(f"{encoder} bị đứng khung hình nên bị loại trong giai đoạn này; tự chuyển encoder dự phòng tiếp theo.")
                if frame0 and stage_index < len(stages) - 1:
                    break  # same graph would stall other encoders too; simplify first
            except Exception as e:
                last = e
                if log:
                    detail = re.sub(r'\s+', ' ', str(e)).strip()[:220]
                    log(f"Xuất bằng {encoder} chưa được ({detail}), tự thử encoder dự phòng hoặc đơn giản hóa/tắt che text gốc nếu cần.")
    raise RuntimeError('Xuất video thất bại. Hãy thử lại; nếu vẫn lỗi, đổi kiểu che text gốc hoặc tắt che text.') from last

def _encoder_sequence(chosen):
    yield chosen
    yield from fallback_video_encoders(chosen)
