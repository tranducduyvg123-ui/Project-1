"""Các bước xử lý video: tải, nhận lời, dịch, lồng tiếng, render."""
import asyncio, json, os, subprocess, sys, wave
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
def translate(segs, target_code, log):
    import anthropic
    client = anthropic.Anthropic()
    model = os.environ.get('CLAUDE_MODEL', 'claude-sonnet-5-5')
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
            msg = client.messages.create(model=model, max_tokens=4096, system=system,
                                         messages=[{'role': 'user', 'content': payload}])
            txt = ''.join(b.text for b in msg.content if b.type == 'text')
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
STYLE = ("FontName=Arial,FontSize=16,PrimaryColour=&H00FFFFFF&,OutlineColour=&H00000000&,"
         "BorderStyle=1,Outline=2,Shadow=0,MarginV=30")


def render(job_dir, source_name, wav_name, srt_name, out_name):
    """Chạy ffmpeg trong thư mục job và dùng tên file tương đối để khỏi lỗi đường dẫn Windows."""
    cmd = ['ffmpeg', '-y', '-v', 'error', '-i', source_name]
    if wav_name:
        cmd += ['-i', wav_name]
    cmd += ['-map', '0:v:0'] + (['-map', '1:a:0'] if wav_name else ['-map', '0:a?'])
    if srt_name:
        cmd += ['-vf', f"subtitles={srt_name}:force_style='{STYLE}'",
                '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20', '-pix_fmt', 'yuv420p']
    else:
        cmd += ['-c:v', 'copy']
    cmd += (['-c:a', 'aac', '-b:a', '160k'] if wav_name else ['-c:a', 'copy'])
    cmd += ['-shortest', '-movflags', '+faststart', out_name]
    run(cmd, cwd=job_dir)
