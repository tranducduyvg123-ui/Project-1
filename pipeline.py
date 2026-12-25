"""Các bước xử lý video: tải, nhận lời, dịch, lồng tiếng, render."""
import asyncio, hashlib, json, os, random, re, subprocess, sys, threading, time, wave
from pathlib import Path

# numpy imported lazily inside audio mixing (heavy dep; keeps module import light)

SR = 44100  # tần số lấy mẫu khi trộn âm thanh

# --- CPU budget / thread allocation -------------------------------------
# os.cpu_count() lies under a cgroup/cell quota (VM: 4 visible, 1.5 CPU
# quota): every stage sized itself for 4-16 threads and the job
# oversubscribed itself to load 6-9 (OCR intra-op default + LaMa intra 2
# + cv2 2 + x264 -threads 0 + decode), so the frame loop missed its
# deadline at 241/383.5s and the tail failed closed.  One allocation
# table, derived from the real budget, caps every heavy stage; the sum
# of concurrent CPU threads stays near the budget instead of near the
# sum of each library's default.  VDT_CPU_BUDGET overrides detection
# (cell quotas that are not exposed through cgroup, e.g. this VM).
_CPU_BUDGET_CACHE = None


def _cgroup_cpu_quota():
    """Quota in CPUs from cgroup v2 cpu.max / v1 cfs, or None."""
    try:
        rel = ''
        for line in open('/proc/self/cgroup'):
            parts = line.strip().split(':', 2)
            if len(parts) == 3 and parts[1] == '':
                rel = parts[2].strip('/')
        bases = ['/sys/fs/cgroup']
        if rel:
            bases.insert(0, '/sys/fs/cgroup/' + rel)
        for base in bases:
            try:
                fields = open(base + '/cpu.max').read().split()
                if len(fields) == 2 and fields[0] != 'max':
                    quota, period = float(fields[0]), float(fields[1])
                    if quota > 0 and period > 0:
                        return quota / period
            except Exception:
                pass
            try:
                quota = float(open(base + '/cpu/cpu.cfs_quota_us').read())
                period = float(open(base + '/cpu/cpu.cfs_period_us').read())
                if quota > 0 and period > 0:
                    return quota / period
            except Exception:
                pass
    except Exception:
        pass
    return None


def _cpu_budget():
    """Effective CPUs this process may actually burn (>=0.5)."""
    global _CPU_BUDGET_CACHE
    if _CPU_BUDGET_CACHE is not None:
        return _CPU_BUDGET_CACHE
    budget = None
    raw = os.environ.get('VDT_CPU_BUDGET')
    if raw:
        try:
            value = float(raw)
            if value > 0:
                budget = max(0.5, min(64.0, value))
        except (TypeError, ValueError):
            budget = None
    if budget is None:
        budget = _cgroup_cpu_quota()
    try:
        affinity = len(os.sched_getaffinity(0))
    except Exception:
        affinity = os.cpu_count() or 4
    if budget is None:
        budget = float(affinity)
    else:
        budget = min(budget, float(affinity))
    _CPU_BUDGET_CACHE = max(0.5, float(budget))
    return _CPU_BUDGET_CACHE


def _thread_alloc():
    """Per-stage thread caps for the current CPU budget.

    Measured on the 1.5-CPU VM (real90 slice): OCR intra 1 beat the
    onnxruntime default and intra 2 (26.8s/39 CPU-s vs 28.2/40.7 and
    29.6/42.8, identical boxes); cv2 1 thread beat 2 on small ROIs
    (inpaint self CPU 30.7->22.3, wall 39.9->32.9); x264 1 vs 2 was a
    wash.  Many-core laptops (>=8) keep the previous headroom: 2 OCR
    workers, LaMa intra 4, cv2 2, x264/export 4, ASR 8.
    """
    budget = _cpu_budget()
    if budget >= 8:
        return {'budget': budget, 'ocr_workers': 2, 'ocr_intra': 2,
                'lama_intra': 4, 'cv2': 2, 'x264': 4, 'decode': 2,
                'export': 4, 'asr': 8}
    half = max(1, int(budget // 2)) if budget >= 2 else 1
    return {'budget': budget, 'ocr_workers': 1, 'ocr_intra': 1,
            'lama_intra': 1, 'cv2': 1,
            'x264': max(1, min(2, round(budget / 2))),
            'decode': max(1, min(2, round(budget / 2))),
            'export': max(1, min(4, round(budget / 2))),
            'asr': half}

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
# Giọng dự phòng khi giọng chính bị dịch vụ Edge TTS đóng kết nối. Tuyệt đối
# chỉ dự phòng CÙNG giới đã chọn: ngôn ngữ chỉ có một giọng/giới sẽ thử lại
# chính giọng đó, không bao giờ lặng lẽ đổi nam<->nữ. Tiếng Anh có thêm giọng
# cùng giới để luân phiên khi một giọng quá tải.
VOICE_FALLBACKS = {
    'en': {'female': ('en-US-JennyNeural', 'en-US-AriaNeural', 'en-US-MichelleNeural'),
           'male': ('en-US-GuyNeural', 'en-US-ChristopherNeural', 'en-US-EricNeural')},
}
# Edge TTS dễ đóng kết nối với đoạn quá dài và khi gọi dồn dập: chia nhỏ câu,
# gọi tuần tự từng câu, nghỉ ngắn giữa các lần gọi và chờ giãn dần khi lỗi.
TTS_CHUNK_CHARS = 220
TTS_BASE_DELAY = 0.8   # giây; nhân đôi sau mỗi lần lỗi, cộng nhiễu ngẫu nhiên
TTS_MAX_DELAY = 3.0
TTS_PAUSE = 0.05       # bounded parallelism already paces requests
# Dự phòng khi Edge TTS đóng kết nối bền bỉ (vd giọng ro-RO): gTTS (Google
# Translate TTS, nhẹ, không cần khóa) hỗ trợ mọi ngôn ngữ trong VOICES.
VOICE_PROFILES = {
 'natural': {'rate':0,'pitch':0,'volume':0}, 'warm': {'rate':-5,'pitch':-5,'volume':5},
 'energetic': {'rate':7,'pitch':5,'volume':8}, 'calm': {'rate':-12,'pitch':-8,'volume':0},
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
        if set(info['female']) & set(info['male']): errors.append(f'{lang} có giọng nằm ở cả hai giới')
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
def prosody_plan(text, profile='natural', index=0, total=1, tuning=None):
    """Deterministic sentence-level prosody (Edge has no custom SSML input).

    Edge Communicate accepts only rate/pitch/volume, so emotion is shaped
    per sentence instead of one robotic preset for the whole batch:
    questions lift, exclamations punch, ellipses slow, short lines land,
    long lines move.  A stable hash adds small non-uniform variation --
    same batch/settings/text always renders identically.
    """
    text = re.sub(r'\s+', ' ', str(text or '')).strip()
    base = voice_tuning(profile, **{k: (tuning or {}).get(k) for k in ('rate','pitch','volume') if (tuning or {}).get(k) is not None}) if tuning else voice_tuning(profile)
    # voice_tuning overrides only non-None; rebuild safely:
    base = dict(VOICE_PROFILES.get(profile, VOICE_PROFILES['natural']))
    for k in ('rate','pitch','volume'):
        if tuning and tuning.get(k) is not None:
            base[k] = max(-50, min(50, int(tuning[k])))
    energy = {'energetic':1.0,'youthful':0.8,'news':0.45,'natural':0.55,'warm':0.4,'calm':0.3,'cinematic':0.6,'mature':0.4}.get(profile,0.55)
    digest = int(hashlib.sha256(f'{profile}|{text}'.encode()).hexdigest()[:8],16)  # no index: same line = same voice in every video of the batch
    vary_rate = ((digest % 7) - 3) * energy
    vary_pitch = (((digest >> 3) % 9) - 4) * energy
    # Non-stacking adjustments: take the strongest single contour cue, so a
    # short opening question cannot stack hash+question+short+opening pitch
    # and push a male voice female-leaning (or vice versa).
    pitch_adj, rate_adj, volume = vary_pitch, vary_rate, base['volume']
    pause_ms = 180
    if text.endswith('?'):
        pitch_adj = max(pitch_adj, 5 * energy + 1); pause_ms = 320
    elif text.endswith('!'):
        pitch_adj = max(pitch_adj, 4 * energy + 1); rate_adj = max(rate_adj, 3 * energy); volume += 4; pause_ms = 300
    elif text.endswith(('...','…')):
        pitch_adj = min(pitch_adj, -3); rate_adj = min(rate_adj, -6); pause_ms = 520
    elif text.endswith(('.', '。')):
        pitch_adj = min(pitch_adj, -1); pause_ms = 260
    if len(text) <= 42:
        rate_adj = max(rate_adj, 2 * energy)  # short energetic line punches, not drags
    elif len(text) >= 130:
        rate_adj = max(rate_adj, 3)
    if total > 1 and index == total - 1:
        rate_adj = min(rate_adj, -2); pause_ms = 420  # closing cadence
    # Gender preservation: pitch excursion hard-capped at +-6 Hz from base.
    rate = base['rate'] + max(-8, min(8, rate_adj))
    pitch = base['pitch'] + max(-6, min(6, pitch_adj))
    tuning_out = {'rate': int(round(max(-50,min(50,rate)))),
                  'pitch': int(round(max(-50,min(50,pitch)))),
                  'volume': int(round(max(-50,min(50,volume))))}
    # Clause pauses only where they help and do not explode TTS calls.
    clauses = [text]
    if len(text) >= 70:
        parts = [c.strip() for c in re.split(r'(?<=[,;:—–])\s+|(?<=\.\.\.)\s+', text) if c.strip()]
        merged = []
        for part in parts:
            if merged and len(merged[-1]) < 35:
                merged[-1] = merged[-1] + ' ' + part
            else:
                merged.append(part)
        if len(merged) > 1 and len(merged[-1]) < 18:
            merged[-2] = merged[-2] + ' ' + merged.pop()
        if 1 < len(merged) <= 4:
            clauses = merged
    # Per-clause contour: non-final clauses lift slightly, final clause lands.
    clause_tunings = []
    for ci in range(len(clauses)):
        ct = dict(tuning_out)
        if len(clauses) > 1:
            if ci < len(clauses) - 1:
                ct['pitch'] = int(max(-50, min(50, base['pitch'] + max(-6, min(6, pitch_adj + 2)))))
                ct['rate'] = int(max(-50, min(50, ct['rate'] + 2)))
            else:
                ct['pitch'] = int(max(-50, min(50, base['pitch'] + max(-6, min(6, pitch_adj - 3)))))
                ct['rate'] = int(max(-50, min(50, ct['rate'] - 3)))
        clause_tunings.append(ct)
    return {'tuning': tuning_out, 'pause_ms': pause_ms, 'clauses': clauses,
            'clause_tunings': clause_tunings,
            'clause_pause_ms': 240 if profile in ('energetic','cinematic') else 180}

GTTS_LANGS = {'vi','en','es','pt','de','fr','ja','ko','id','th','ro'}
LANG_NAMES = {
    'vi': 'tiếng Việt', 'en': 'English', 'es': 'Español', 'pt': 'Português', 'de': 'Deutsch',
    'fr': 'Français', 'ja': '日本語', 'ko': '한국어', 'id': 'Bahasa Indonesia', 'th': 'ภาษาไทย', 'ro': 'Română',
}


class _HiddenStartupInfo:
    """Fallback used only by cross-platform regression tests."""

    def __init__(self):
        self.dwFlags = 0
        self.wShowWindow = 0


def hidden_subprocess_kwargs(platform=None):
    """Kwargs that keep console child processes invisible on Windows.

    The packaged app is a GUI executable (PyInstaller ``console=False``), so
    every console child (ffmpeg/ffprobe and helpers spawned by libraries)
    would otherwise allocate a new black console window.  CREATE_NO_WINDOW
    prevents that allocation; STARTUPINFO/SW_HIDE is belt-and-braces for
    children that still create a window.
    """
    if (platform or sys.platform) != 'win32':
        return {}
    startupinfo = getattr(subprocess, 'STARTUPINFO', _HiddenStartupInfo)()
    startupinfo.dwFlags |= getattr(subprocess, 'STARTF_USESHOWWINDOW', 0x00000001)
    startupinfo.wShowWindow = getattr(subprocess, 'SW_HIDE', 0)
    return {
        'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000),
        'startupinfo': startupinfo,
    }


# GUI programs the user explicitly asked to see must not inherit SW_HIDE.
_VISIBLE_GUI_COMMANDS = {
    'explorer', 'explorer.exe', 'chrome', 'chrome.exe', 'msedge', 'msedge.exe',
    'firefox', 'firefox.exe', 'browser', 'browser.exe', 'coccoc', 'coccoc.exe',
}


def _subprocess_command_name(args):
    command = args[0] if args else ''
    if isinstance(command, (list, tuple)):
        command = command[0] if command else ''
    return os.path.basename(str(command)).lower()


def _apply_hidden_console(kwargs, args=(), platform=None):
    """Return kwargs with hidden-console settings, preserving caller options."""
    if (platform or sys.platform) != 'win32':
        return kwargs
    if _subprocess_command_name(args) in _VISIBLE_GUI_COMMANDS:
        return kwargs
    hidden = hidden_subprocess_kwargs(platform)
    flags = int(kwargs.get('creationflags') or 0)
    # CREATE_NEW_CONSOLE would defeat CREATE_NO_WINDOW; this app never wants
    # a visible child console, including helpers spawned inside yt-dlp.
    flags &= ~getattr(subprocess, 'CREATE_NEW_CONSOLE', 0x00000010)
    kwargs['creationflags'] = flags | hidden['creationflags']
    startupinfo = kwargs.get('startupinfo') or hidden['startupinfo']
    startupinfo.dwFlags |= getattr(subprocess, 'STARTF_USESHOWWINDOW', 0x00000001)
    startupinfo.wShowWindow = getattr(subprocess, 'SW_HIDE', 0)
    kwargs['startupinfo'] = startupinfo
    return kwargs


def _install_hidden_console_popen(platform=None):
    """Hide consoles for subprocesses spawned by dependencies too.

    Direct calls below pass hidden_subprocess_kwargs() explicitly.  This
    wrapper covers library-internal calls (notably yt-dlp's ffmpeg
    post-processing) that the app cannot annotate at the call site.

    It must remain a real ``subprocess.Popen`` subclass, never a plain
    function: yt-dlp defines ``class Popen(subprocess.Popen)`` at import
    time, and subclassing a function makes Python treat that function as a
    metaclass, failing packaged selftest with ``TypeError: function code
    must be code, not str`` before yt-dlp can even load.
    """
    if (platform or sys.platform) != 'win32' or getattr(
            subprocess.Popen, '_vdt_hidden_console', False):
        return
    original_popen = subprocess.Popen
    import inspect
    popen_signature = inspect.signature(original_popen)

    class HiddenConsolePopen(original_popen):
        _vdt_hidden_console = True
        _vdt_original = original_popen

        def __init__(self, *args, **kwargs):
            # Bind against the real Popen signature so positional
            # startupinfo/creationflags (and any later positional options
            # such as restore_signals) keep their meaning instead of
            # shifting when hidden-console kwargs are injected.
            bound = popen_signature.bind_partial(*args, **kwargs)
            options = dict(bound.arguments)
            command = options.get('args', ())
            _apply_hidden_console(options, (command,), platform=platform)
            super().__init__(**options)

    subprocess.Popen = HiddenConsolePopen


_install_hidden_console_popen()


def run(cmd, cwd=None, timeout=120):
    """Run a helper subprocess with a hard timeout.

    ffprobe/ffmpeg helpers previously had no timeout at all: one stalled
    probe/decode hung the whole job forever (the jobs watchdog only logs,
    and cancel is only honoured at progress checkpoints). Long legitimate
    callers (audio decode, preview proxy, OCR frame extraction) pass an
    explicit larger/deadline-aware timeout.
    """
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True,
                           timeout=timeout, **hidden_subprocess_kwargs())
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            f'Lệnh {cmd[0] if cmd else "?"} không phản hồi quá '
            f'{timeout:g} giây; đã dừng để tránh treo job.')
    if p.returncode:
        raise RuntimeError(p.stderr.decode('utf-8', 'replace')[-700:] or 'Lệnh thất bại')
    return p.stdout


# ---------- 1. Tải ----------
def normalize_video_url(url):
    """Chuẩn hóa link Douyin về dạng yt-dlp hỗ trợ.

    Douyin web hay đưa link dạng /jingxuan?modal_id=<id> (trang khám phá mở
    video trong modal) — yt-dlp báo Unsupported URL. ID đó chính là aweme_id,
    nên đổi về https://www.douyin.com/video/<id>. Cũng xử lý link chia sẻ
    iesdouyin/share và các query video_id/aweme_id. Link rút gọn v.douyin.com
    không chứa ID thì giữ nguyên để yt-dlp tự theo redirect.
    """
    from urllib.parse import urlparse, parse_qs
    text = str(url or '').strip()
    m = re.search(r'https?://[^\s<>"\']+', text)
    if m:
        text = m.group(0).rstrip(').,;')
    try:
        u = urlparse(text)
    except Exception:
        return text
    host = (u.hostname or '').lower()
    if host not in ('douyin.com', 'www.douyin.com', 'm.douyin.com',
                    'v.douyin.com', 'iesdouyin.com', 'www.iesdouyin.com'):
        return text
    q = parse_qs(u.query)
    for key in ('modal_id', 'video_id', 'aweme_id', 'item_id'):
        vals = q.get(key) or []
        if vals and re.fullmatch(r'\d{6,}', vals[0].strip()):
            return f'https://www.douyin.com/video/{vals[0].strip()}'
    m = re.search(r'/(?:share/)?(?:video|note)/(\d{6,})', u.path or '')
    if m:
        kind = 'note' if '/note/' in u.path else 'video'
        return f'https://www.douyin.com/{kind}/{m.group(1)}'
    return text


def _douyin_url_unit_check():
    cases = {
        'https://www.douyin.com/jingxuan?modal_id=7718335696570954411':
            'https://www.douyin.com/video/7718335696570954411',
        'https://www.douyin.com/discover?modal_id=123456789&x=1':
            'https://www.douyin.com/video/123456789',
        'https://www.iesdouyin.com/share/video/123456789/?region=CN':
            'https://www.douyin.com/video/123456789',
        'https://www.douyin.com/video/123456789?previous_page=app_code_link':
            'https://www.douyin.com/video/123456789',
        'https://v.douyin.com/iAbCdEf/': 'https://v.douyin.com/iAbCdEf/',
        'https://www.youtube.com/watch?v=abc': 'https://www.youtube.com/watch?v=abc',
    }
    for src, want in cases.items():
        got = normalize_video_url(src)
        assert got == want, (src, got, want)


COOKIE_SOURCES = ('none', 'coccoc', 'chrome', 'edge', 'firefox', 'file')
COOKIE_PROFILE_RE = re.compile(r'^(Default|Profile \d+|Guest Profile)$')
COOKIE_GUIDANCE = {
    'browser_db_locked': 'Cơ sở dữ liệu cookie đang bị trình duyệt khóa. Hãy đóng hẳn trình duyệt đã chọn (kể cả chạy nền), rồi thử lại; nếu vẫn lỗi, xuất cookies.txt từ trình duyệt đó và nhập vào app.',
    'dpapi_decrypt_failed': 'Không giải mã được cookie Chromium/DPAPI trên máy này. Hãy dùng cùng tài khoản Windows đã đăng nhập trình duyệt; nếu vẫn lỗi, xuất cookies.txt từ Cốc Cốc/Chrome/Edge/Firefox rồi nhập vào app.',
    'no_douyin_cookies': 'Nguồn đã chọn không có cookie Douyin. Hãy mở Douyin trong đúng trình duyệt/profile, đăng nhập, tải lại trang rồi kiểm tra lại; hoặc chọn profile khác/nhập cookies.txt mới.',
    'cookie_expired': 'Cookie Douyin đã hết hạn. Hãy mở Douyin trong đúng trình duyệt/profile, đăng nhập lại, rồi kiểm tra/thử lại; hoặc nhập cookies.txt mới.',
    'cookie_rejected': 'Douyin vẫn từ chối phiên đăng nhập này. Hãy đăng nhập lại Douyin trong đúng trình duyệt/profile, hoàn tất xác minh nếu có, rồi thử lại; hoặc nhập cookies.txt mới.',
    'region_blocked': 'Video có thể bị giới hạn theo khu vực hoặc không khả dụng với phiên hiện tại. Cookie mới có thể không giải quyết được; hãy kiểm tra video mở được trong trình duyệt, hoặc tải file về máy rồi thêm bằng mục file local.',
    'profile_not_found': 'Không tìm thấy profile/cookie database của trình duyệt đã chọn. Hãy mở trình duyệt đó một lần, chọn đúng profile, hoặc nhập cookies.txt.',
    'unknown': 'Không xác định được nguyên nhân cookie. Hãy bấm Kiểm tra nguồn cookie; nếu vẫn lỗi, đăng nhập lại Douyin hoặc nhập cookies.txt mới.',
}


def coccoc_user_data_dir():
    override = os.environ.get('VDT_COCCOC_USER_DATA')
    if override:
        return Path(override)
    local = os.environ.get('LOCALAPPDATA')
    if local:
        return Path(local) / 'CocCoc' / 'Browser' / 'User Data'
    return Path.home() / 'AppData' / 'Local' / 'CocCoc' / 'Browser' / 'User Data'


def coccoc_profiles(user_data=None):
    """Danh sách profile Cốc Cốc (chỉ tên thư mục/tên hiển thị, không đọc cookie)."""
    base = Path(user_data) if user_data else coccoc_user_data_dir()
    names = {}
    try:
        state = json.loads((base / 'Local State').read_text(encoding='utf-8'))
        info = ((state.get('profile') or {}).get('info_cache') or {})
        if isinstance(info, dict):
            names = {str(k): str((v or {}).get('name') or k) for k, v in info.items()}
    except Exception:
        pass
    found = []
    try:
        children = [x for x in base.iterdir() if x.is_dir()]
    except Exception:
        children = []
    for child in children:
        if not COOKIE_PROFILE_RE.match(child.name):
            continue
        has = (child / 'Network' / 'Cookies').is_file() or (child / 'Cookies').is_file()
        found.append({'id': child.name, 'name': names.get(child.name, child.name),
                      'has_cookie_db': bool(has)})
    if not found:
        found = [{'id': 'Default', 'name': 'Default', 'has_cookie_db': False}]
    return sorted(found, key=lambda x: (x['id'] != 'Default', x['id']))


def _valid_cookie_profile(profile=None):
    profile = str(profile or os.environ.get('VDT_COOKIE_PROFILE') or 'Default').strip()
    return profile if COOKIE_PROFILE_RE.match(profile) else 'Default'


def _cookie_opts(source=None, cookie_file=None, profile=None):
    """Tùy chọn cookie cho yt-dlp. Không bao giờ ghi giá trị cookie ra log."""
    source = (source or os.environ.get('VDT_COOKIE_SOURCE') or 'none').strip().lower()
    if source == 'coccoc':
        # yt-dlp chưa có tên 'coccoc'; Cốc Cốc là Chromium nên dùng bộ đọc
        # Chrome với đường dẫn profile tùy chỉnh. Thư mục cha là User Data,
        # nơi yt-dlp tìm Local State để giải mã DPAPI.
        profile_path = coccoc_user_data_dir() / _valid_cookie_profile(profile)
        return {'cookiesfrombrowser': ('chrome', str(profile_path))}
    if source in ('chrome', 'edge', 'firefox'):
        return {'cookiesfrombrowser': (source,)}
    if source == 'file':
        path = cookie_file or os.environ.get('VDT_COOKIE_FILE') or ''
        if path and Path(path).is_file():
            return {'cookiefile': str(path)}
    return {}


def _needs_cookies(msg):
    return bool(re.search(r'fresh cookies|cookies? (?:are )?(?:needed|required)|login|sign in|403|verify|captcha',
                          str(msg), re.I))


def classify_cookie_error(msg, *, cookie_attempted=True):
    """Phân loại lỗi cookie thành mã an toàn cho log (không kèm raw message)."""
    text = str(msg or '')
    checks = [
        ('browser_db_locked', r'database is locked|database table is locked|unable to open database|being used by another process|sharing violation|permission denied|access is denied|could not copy.*cookie|failed to copy.*cookie'),
        ('dpapi_decrypt_failed', r'dpapi|failed to decrypt|could not decrypt|decrypt.*cookie|app[- ]bound encryption|v20 cookie|keyring|local state.*(?:key|decrypt)|os_crypt'),
        ('region_blocked', r'region|geo|not available in your country|country.*not available|blocked in your (?:country|region)|copyright.*territor'),
        ('cookie_expired', r'cookie.*expired|expired.*cookie|session.*expired|login.*expired'),
        ('profile_not_found', r'could not find .*cookies database|no such file|profile.*not found|browser.*not found|cookies database.*not found'),
        ('no_douyin_cookies', r'no .*cookies|no douyin cookies|cookies.*empty'),
        ('cookie_rejected', r'fresh cookies|cookies? (?:are )?(?:needed|required)|login|sign in|403|verify|captcha|unauthorized|forbidden'),
    ]
    for category, pattern in checks:
        if re.search(pattern, text, re.I):
            return category
    return 'cookie_rejected' if cookie_attempted and _needs_cookies(text) else 'unknown'


def cookie_error_message(category, source=''):
    category = category if category in COOKIE_GUIDANCE else 'unknown'
    label = {'coccoc': 'Cốc Cốc', 'chrome': 'Chrome', 'edge': 'Edge',
             'firefox': 'Firefox', 'file': 'cookies.txt'}.get(source, 'nguồn cookie')
    return (f'Không tải được từ Douyin [cookie:{category}; nguồn:{label}]. '
            + COOKIE_GUIDANCE[category])


def _cookie_counts(cookies):
    now = time.time(); total = douyin = expired = 0
    for cookie in cookies:
        total += 1
        domain = str(getattr(cookie, 'domain', '') or '').lower().lstrip('.')
        if domain == 'douyin.com' or domain.endswith('.douyin.com') or domain.endswith('.iesdouyin.com'):
            douyin += 1
            expires = getattr(cookie, 'expires', None)
            if expires and float(expires) <= now:
                expired += 1
    return total, douyin, expired


def test_cookie_source(source=None, profile=None, cookie_file=None):
    """Kiểm tra nguồn cookie mà không trả tên/giá trị cookie hay đường dẫn."""
    source = (source or os.environ.get('VDT_COOKIE_SOURCE') or 'none').strip().lower()
    profile = _valid_cookie_profile(profile)
    if source not in COOKIE_SOURCES or source == 'none':
        return {'ok': False, 'source': source, 'profile': profile, 'category': 'no_douyin_cookies',
                'message': 'Chưa chọn nguồn cookie. Hãy chọn Cốc Cốc/Chrome/Edge/Firefox hoặc nhập cookies.txt.',
                'total_cookies': 0, 'douyin_cookies': 0, 'expired_douyin_cookies': 0}
    try:
        if source == 'file':
            path = Path(cookie_file or os.environ.get('VDT_COOKIE_FILE') or '')
            if not path.is_file():
                raise FileNotFoundError('cookies database not found')
            from http.cookiejar import MozillaCookieJar
            jar = MozillaCookieJar(str(path)); jar.load(ignore_discard=True, ignore_expires=True)
            cookies = list(jar)
        else:
            from yt_dlp.cookies import extract_cookies_from_browser
            class _Quiet:
                def debug(self, *a): pass
                def info(self, *a): pass
                def warning(self, *a): pass
                def error(self, *a): pass
            if source == 'coccoc':
                browser, prof = 'chrome', str(coccoc_user_data_dir() / profile)
            else:
                browser, prof = source, None
            cookies = list(extract_cookies_from_browser(browser, prof, _Quiet()))
    except Exception as e:
        category = classify_cookie_error(e)
        return {'ok': False, 'source': source, 'profile': profile, 'category': category,
                'message': COOKIE_GUIDANCE[category], 'total_cookies': 0,
                'douyin_cookies': 0, 'expired_douyin_cookies': 0}
    total, douyin, expired = _cookie_counts(cookies)
    if not douyin:
        category = 'no_douyin_cookies'
    elif expired >= douyin:
        category = 'cookie_expired'
    else:
        category = 'ok'
    message = ('Nguồn cookie đọc được và có cookie Douyin còn hạn. Bấm Thử lại ở job bị lỗi.'
               if category == 'ok' else COOKIE_GUIDANCE[category])
    return {'ok': category == 'ok', 'source': source, 'profile': profile, 'category': category,
            'message': message, 'total_cookies': total, 'douyin_cookies': douyin,
            'expired_douyin_cookies': expired}


def _cookie_unit_check():
    import tempfile
    assert _cookie_opts('chrome') == {'cookiesfrombrowser': ('chrome',)}
    assert _cookie_opts('edge') == {'cookiesfrombrowser': ('edge',)}
    assert _cookie_opts('firefox') == {'cookiesfrombrowser': ('firefox',)}
    assert _cookie_opts('none') == {}
    assert _cookie_opts('file', '/khong/ton/tai/cookies.txt') == {}
    old = os.environ.get('VDT_COCCOC_USER_DATA')
    try:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / 'CocCoc' / 'Browser' / 'User Data'
            (base / 'Default' / 'Network').mkdir(parents=True)
            (base / 'Default' / 'Network' / 'Cookies').write_bytes(b'x')
            (base / 'Profile 1').mkdir(parents=True)
            (base / 'Local State').write_text(json.dumps(
                {'profile': {'info_cache': {'Default': {'name': 'Cá nhân'},
                                             'Profile 1': {'name': 'Công việc'}}}}), encoding='utf-8')
            os.environ['VDT_COCCOC_USER_DATA'] = str(base)
            assert _cookie_opts('coccoc') == {'cookiesfrombrowser': ('chrome', str(base / 'Default'))}
            assert _cookie_opts('coccoc', profile='Profile 1')['cookiesfrombrowser'][1] == str(base / 'Profile 1')
            assert _cookie_opts('coccoc', profile='../secret')['cookiesfrombrowser'][1] == str(base / 'Default')
            profiles = coccoc_profiles()
            assert [x['id'] for x in profiles] == ['Default', 'Profile 1']
            assert profiles[0]['name'] == 'Cá nhân' and profiles[0]['has_cookie_db']
            cookie_file = Path(td) / 'cookies.txt'
            cookie_file.write_text(
                '# Netscape HTTP Cookie File\n.douyin.com\tTRUE\t/\tTRUE\t9999999999\tsessionid\tSECRET_VALUE\n',
                encoding='utf-8')
            result = test_cookie_source('file', cookie_file=str(cookie_file))
            assert result['ok'] and result['douyin_cookies'] == 1
            assert 'SECRET_VALUE' not in json.dumps(result)
    finally:
        if old is None: os.environ.pop('VDT_COCCOC_USER_DATA', None)
        else: os.environ['VDT_COCCOC_USER_DATA'] = old
    assert _needs_cookies('ERROR: Fresh cookies needed')
    assert not _needs_cookies('HTTP Error 404')
    cases = {
        'database is locked': 'browser_db_locked',
        'Failed to decrypt with DPAPI': 'dpapi_decrypt_failed',
        'could not find chrome cookies database in C:/secret': 'profile_not_found',
        'Fresh cookies needed': 'cookie_rejected',
        'not available in your country': 'region_blocked',
        'session expired': 'cookie_expired',
    }
    for msg, want in cases.items():
        assert classify_cookie_error(msg) == want, msg
        assert 'secret' not in cookie_error_message(want, 'coccoc')

def _download_rejection(info):
    """Admission reason for a yt-dlp info dict, or None to proceed.

    Checked from metadata before any bytes move: a live stream or a
    multi-hour video must not download for an hour and then burn
    ASR/translate spend.  Unknown duration proceeds (the post-download
    validate_input_video in jobs is the backstop).
    """
    info = info or {}
    if info.get('is_live') or info.get('live_status') == 'is_live':
        return ('Link là livestream đang phát trực tiếp; hãy chờ phát '
                'xong rồi dùng link bản ghi lại.')
    try:
        dur = float(info.get('duration') or 0)
    except (TypeError, ValueError):
        dur = 0
    if dur > input_max_seconds():
        return (f'Video dài {dur / 60:.0f} phút, vượt mức tối đa '
                f'{input_max_seconds() / 60:.0f} phút mỗi job. Hãy cắt '
                'video thành đoạn ngắn hơn (hoặc tăng '
                'VDT_MAX_INPUT_SECONDS).')
    return None


def download(url, job_dir, progress=None):
    import yt_dlp
    url = normalize_video_url(url)
    _rejected = []
    def _match_filter(info, incomplete=False):
        reason = _download_rejection(info)
        if reason:
            _rejected.append(reason)
        return reason
    base = {
        'outtmpl': str(Path(job_dir) / 'source.%(ext)s'),
        'format': 'bv*[height<=1080]+ba/b[height<=1080]/b',
        'merge_output_format': 'mp4',
        'max_filesize': input_max_bytes(),
        'match_filter': _match_filter,
        'noplaylist': True, 'quiet': True, 'no_warnings': True, 'socket_timeout': 30, 'retries': 3, 'fragment_retries': 3,
        'progress_hooks': [lambda d: progress and progress(min(1,(d.get('downloaded_bytes') or 0)/max(1,d.get('total_bytes') or d.get('total_bytes_estimate') or 1)), d.get('downloaded_bytes'), d.get('total_bytes') or d.get('total_bytes_estimate'), 'byte đã tải')] if progress else [],
    }
    cookie = _cookie_opts()
    # Thử không cookie trước; nếu trang đòi cookie/đăng nhập thì tự thử lại
    # bằng nguồn cookie đã chọn trong Cài đặt (nếu có).
    for _stale in Path(job_dir).glob('source.*'):
        try: _stale.unlink()
        except OSError: pass
    attempts = [{}] + ([cookie] if cookie else [])
    info = None
    for i, extra in enumerate(attempts):
        try:
            with yt_dlp.YoutubeDL({**base, **extra}) as y:
                info = y.extract_info(url, download=True)
            break
        except CancelledError:
            raise
        except Exception as e:
            msg = str(e)
            last = i == len(attempts) - 1
            if not last and _needs_cookies(msg):
                continue
            if 'douyin.com' in url and (_needs_cookies(msg) or classify_cookie_error(
                    msg, cookie_attempted=bool(extra)) != 'unknown'):
                source = (os.environ.get('VDT_COOKIE_SOURCE') or 'none').strip().lower()
                if not cookie and _needs_cookies(msg):
                    raise RuntimeError(
                        'Không tải được từ Douyin [cookie:no_douyin_cookies; nguồn:chưa chọn]. '
                        'Vào Cài đặt > Cookie tải video, chọn Cốc Cốc/Chrome/Edge/Firefox '
                        '(đúng profile đã đăng nhập Douyin) hoặc nhập cookies.txt, bấm '
                        'Kiểm tra nguồn cookie rồi Thử lại.') from e
                category = classify_cookie_error(msg, cookie_attempted=bool(extra))
                raise RuntimeError(cookie_error_message(category, source) +
                                   ' Cách khác: tải file video về máy rồi thêm bằng mục file local.') from e
            raise
    # Pick the file yt-dlp says it produced, never glob order: a
    # video-only fragment (source.f137.mp4 / source.webm) left by a
    # failed first attempt sat beside the merged file and files[0]
    # returned whichever the filesystem listed first -- the wrong
    # (silent/truncated) video then ran the whole job.
    chosen = None
    for entry in (info or {}).get('requested_downloads') or []:
        cand = Path(str(entry.get('filepath') or ''))
        if cand.parent == Path(job_dir) and cand.is_file() \
                and cand.suffix.lower() in ('.mp4', '.mkv', '.webm', '.mov'):
            chosen = cand
            break
    if chosen is None:
        files = [f for f in Path(job_dir).glob('source.*')
                 if f.suffix.lower() in ('.mp4', '.mkv', '.webm', '.mov')
                 and not re.fullmatch(r'source\.f\d+\.[^.]+', f.name)]
        if not files:
            if _rejected:
                raise RuntimeError(_rejected[0])
            raise RuntimeError('Tải xong nhưng không tìm thấy file video.')
        _prio = {'.mp4': 0, '.mkv': 1, '.webm': 2, '.mov': 3}
        chosen = sorted(files, key=lambda f: (_prio[f.suffix.lower()],
                                              f.name))[0]
    # A merged-but-truncated file is playable yet shorter than the
    # video that was asked for; admission alone cannot know that.
    try:
        _want = float((info or {}).get('duration') or 0)
    except (TypeError, ValueError):
        _want = 0
    if _want > 10:
        try:
            _got = duration(chosen)
        except Exception:
            _got = 0
        if _got and _got < _want - max(2.0, 0.05 * _want):
            raise RuntimeError(
                f'File tải về bị cụt ({_got:.0f}s so với video '
                f'{_want:.0f}s); bấm Thử lại để tải lại.')
    return chosen.name, (info or {}).get('title') or url


# ---------- 2. Nhận lời ----------
# faster-whisper/CTranslate2 is already the ASR engine. The old code forced
# CPU int8, so an NVIDIA laptop never used its GPU. Turbo is the recommended
# multilingual model (809M params, ~1.62 GB download): near large-v3 accuracy
# with a 4-layer decoder. distil-large-v3 (~1.52 GB) is English-only.
WHISPER_MODELS = ('large-v3-turbo', 'distil-large-v3', 'tiny', 'base',
                  'small', 'medium', 'large-v3')
_model = None
_model_key = None
_cuda_dll_handles = []
_cuda_dll_dirs = []

# cuBLAS+cuDNN wheels are ~967 MB compressed; bundling them doubled the
# Windows artifact (installer + portable) from 579 MB to ~2.05 GB. Only the
# tiny cudart DLL ships in the bundle (enough for CTranslate2 to count CUDA
# devices); cuBLAS/cuDNN inference DLLs download once, on first GPU use,
# into the app data dir and are reused afterwards. No Whisper model is ever
# bundled either. Set VDT_NO_CUDA_DOWNLOAD=1 to stay on CPU.
_CUDA_DLLS = {
    'cublas': ('cublas64_12.dll', 'cublasLt64_12.dll'),
    'cudnn': ('cudnn64_9.dll', 'cudnn_adv64_9.dll', 'cudnn_cnn64_9.dll',
              'cudnn_engines_precompiled64_9.dll',
              'cudnn_engines_runtime_compiled64_9.dll', 'cudnn_graph64_9.dll',
              'cudnn_heuristic64_9.dll', 'cudnn_ops64_9.dll'),
}
_CUDA_WHEELS = (  # pinned PyPI wheels, sha256 verified before extraction
    ('cublas', 'https://files.pythonhosted.org/packages/e2/2a/4f27ca96232e8b5269074a72e03b4e0d43aa68c9b965058b1684d07c6ff8/nvidia_cublas_cu12-12.4.5.8-py3-none-win_amd64.whl',
     '5a796786da89203a0657eda402bcdcec6180254a8ac22d72213abc42069522dc'),
    ('cudnn', 'https://files.pythonhosted.org/packages/ca/f2/7e558cb7016174095e59c6ad164910dd955627140ddbd2f56b4754b6a693/nvidia_cudnn_cu12-9.2.1.18-py3-none-win_amd64.whl',
     '5cda70eac95d7e02d42b377b1088a45a36d57cfb4bfc16a07794755901b3f2ae'),
)


def _cuda_cache_root():
    base = os.environ.get('VDT_DATA') or os.path.join(
        os.environ.get('LOCALAPPDATA') or str(Path.home() / 'AppData' / 'Local'),
        'VideoDubTool')
    return Path(base) / 'cuda12'


def _cuda_dlls_present(root=None):
    root = Path(root) if root else _cuda_cache_root()
    return all((root / 'nvidia' / lib / 'bin' / name).is_file()
               and (root / 'nvidia' / lib / 'bin' / name).stat().st_size > 0
               for lib, names in _CUDA_DLLS.items() for name in names)


def _cuda_wheel_member(lib, member):
    """True only for the wanted inference DLL inside an nvidia wheel."""
    parts = member.replace('\\', '/').split('/')
    return (len(parts) == 4 and parts[0] == 'nvidia' and parts[1] == lib
            and parts[2] == 'bin' and parts[3] in _CUDA_DLLS.get(lib, ()))


def _ensure_cuda_dlls(log=None):
    """Download cuBLAS/cuDNN inference DLLs once; False -> CPU fallback."""
    if sys.platform != 'win32' or os.environ.get('VDT_NO_CUDA_DOWNLOAD'):
        return _cuda_dlls_present()
    if _cuda_dlls_present():
        return True
    import shutil, tempfile, urllib.request, zipfile
    root = _cuda_cache_root()
    try:
        if log:
            log('Lần đầu dùng GPU: đang tải thư viện CUDA/cuDNN khoảng 970 MB '
                '(chỉ một lần, lưu trong thư mục dữ liệu của app)...')
        with tempfile.TemporaryDirectory(prefix='vdt-cuda-') as td:
            for lib, url, sha in _CUDA_WHEELS:
                wheel = Path(td) / f'{lib}.whl'
                digest = hashlib.sha256()
                with urllib.request.urlopen(url, timeout=120) as resp, open(wheel, 'wb') as fh:
                    while True:
                        chunk = resp.read(1024 * 1024)
                        if not chunk:
                            break
                        digest.update(chunk); fh.write(chunk)
                if digest.hexdigest() != sha:
                    raise RuntimeError(f'sha256 không khớp cho {lib}')
                dest = root / 'nvidia' / lib / 'bin'
                dest.mkdir(parents=True, exist_ok=True)
                with zipfile.ZipFile(wheel) as zf:
                    got = [m for m in zf.namelist() if _cuda_wheel_member(lib, m)]
                    if {Path(m).name for m in got} != set(_CUDA_DLLS[lib]):
                        raise RuntimeError(f'wheel {lib} thiếu DLL cần thiết')
                    for m in got:
                        tmp = dest / (Path(m).name + '.part')
                        with zf.open(m) as src, open(tmp, 'wb') as fh:
                            shutil.copyfileobj(src, fh, 1024 * 1024)
                        tmp.replace(dest / Path(m).name)
        ok = _cuda_dlls_present()
        if log:
            log('Đã tải xong thư viện CUDA/cuDNN cho GPU.' if ok
                else 'Tải thư viện CUDA chưa đủ, sẽ nhận dạng bằng CPU.')
        return ok
    except Exception as exc:
        if log:
            log(f'Không tải được thư viện CUDA ({exc}); nhận dạng bằng CPU int8.')
        return False


def _register_cuda_dll_dirs():
    """Make CUDA 12 + cuDNN 9 DLLs discoverable on Windows.

    CTranslate2 dynamically loads cublas64_12.dll/cudnn*_9.dll; having an
    NVIDIA driver alone is not enough. The bundle ships only cudart;
    cuBLAS/cuDNN live in the app-data cache (see _ensure_cuda_dlls), a
    source install's nvidia-*-cu12 packages, or a system CUDA on PATH.
    Registration is idempotent and can be re-run after the download.
    """
    global _cuda_dll_handles, _cuda_dll_dirs
    if sys.platform != 'win32':
        return list(_cuda_dll_dirs)
    roots = [_cuda_cache_root()]
    for base in (getattr(sys, '_MEIPASS', ''), str(Path(sys.executable).parent),
                 str(Path(sys.executable).parent / '_internal')):
        if base:
            roots.append(Path(base))
    try:
        import importlib.util
        for pkg in ('nvidia.cublas', 'nvidia.cudnn', 'nvidia.cuda_runtime'):
            spec = importlib.util.find_spec(pkg)
            for loc in (getattr(spec, 'submodule_search_locations', None) or []):
                roots.append(Path(loc).parent.parent)
    except Exception:
        pass
    candidates = []
    for root in roots:
        candidates += [root / 'nvidia' / 'cublas' / 'bin',
                       root / 'nvidia' / 'cudnn' / 'bin',
                       root / 'nvidia' / 'cuda_runtime' / 'bin', root]
    # A system CUDA/cuDNN install already on PATH remains usable.
    candidates += [Path(x) for x in os.environ.get('PATH', '').split(os.pathsep) if x]
    seen = {x.lower() for x in _cuda_dll_dirs}
    for cand in candidates:
        try:
            key = str(cand.resolve()).lower()
        except Exception:
            key = str(cand).lower()
        if key in seen or not cand.is_dir():
            continue
        seen.add(key)
        names = {x.name.lower() for x in cand.glob('*.dll')}
        if not names.intersection({'cublas64_12.dll', 'cudnn64_9.dll',
                                   'cudnn_ops64_9.dll', 'cudart64_12.dll'}):
            continue
        try:
            _cuda_dll_handles.append(os.add_dll_directory(str(cand)))
        except Exception:
            pass
        _cuda_dll_dirs.append(str(cand))
    if _cuda_dll_dirs:
        os.environ['PATH'] = os.pathsep.join(_cuda_dll_dirs + [os.environ.get('PATH', '')])
    return list(_cuda_dll_dirs)


def _asr_attempts(name, cuda_count=0, supported=()):
    """Ordered (device, compute_type) attempts; pure for unit tests.

    int8_float16 keeps turbo/distil/large comfortably inside a 4 GB laptop
    GPU (RTX 3050 Ti) and 8 GB system RAM. float16 is the CUDA fallback.
    CPU int8 is always last, preserving the previous behaviour.
    """
    attempts = []
    if cuda_count:
        supported = set(supported or ())
        for compute in ('int8_float16', 'float16'):
            if not supported or compute in supported:
                attempts.append(('cuda', compute))
    attempts.append(('cpu', 'int8'))
    return attempts


def _is_cuda_failure(exc):
    text = f'{type(exc).__name__}: {exc}'.lower()
    return isinstance(exc, MemoryError) or any(x in text for x in (
        'cuda', 'cublas', 'cudnn', 'cudart', 'out of memory', 'gpu',
        'library cublas', 'could not locate cudnn', 'no kernel image'))


def _load_whisper_model(name, device, compute_type):
    global _model, _model_key
    key = (name, device, compute_type)
    if _model is not None and _model_key == key:
        return _model
    # Release the previous model first: keeping e.g. small+turbo resident is
    # wasteful on 8 GB RAM / 4 GB VRAM.
    _model = None; _model_key = None
    import gc; gc.collect()
    from faster_whisper import WhisperModel
    kwargs = {'device': device, 'compute_type': compute_type, 'num_workers': 1}
    if device == 'cpu':
        # i7-11800H has 8 physical cores; cap threads to limit RAM/heat.
        # ASR overlaps the OCR background thread: half the budget.
        kwargs['cpu_threads'] = _thread_alloc()['asr']
    _model = WhisperModel(name, **kwargs)
    _model_key = key
    return _model


def _cuda_device_info():
    try:
        import ctranslate2
        count = int(ctranslate2.get_cuda_device_count())
        supported = ctranslate2.get_supported_compute_types('cuda') if count else ()
        return count, supported
    except Exception:
        return 0, ()


def _effective_whisper_model(name, cuda_count):
    if cuda_count and name in ('tiny', 'base', 'small', 'medium'):
        return 'large-v3-turbo'
    if not cuda_count and name in ('large-v3-turbo', 'distil-large-v3', 'large-v3'):
        return 'small'
    return name



# ---------- Segment timing (subtitle/voice sync) ----------
# A burned subtitle/TTS line must never ride one long ASR segment through
# several dialogue turns.  Luis's 2026-12-21 batch showed short Romanian
# lines ("Ce doresti?") stuck on screen across scene changes because
# faster-whisper returned multi-turn segments and every downstream stage
# (translation, TTS slot, SRT end) inherited that whole span.
SEG_MAX_SECONDS = 4.2
SEG_MAX_UNITS = 56.0
SEG_MIN_SECONDS = 0.45

def _text_units(text):
    """Reading/TTS load: CJK glyphs carry roughly a syllable each."""
    units = 0.0
    for ch in str(text or ''):
        if '\u3400' <= ch <= '\u9fff' or '\u3040' <= ch <= '\u30ff' or '\uac00' <= ch <= '\ud7af':
            units += 2.2
        elif ch.isspace():
            units += 0.3
        elif ch.isalnum():
            units += 1.0
    return units

def _join_tokens(tokens):
    out = ''
    for tok in tokens:
        tok = str(tok or '').strip()
        if not tok:
            continue
        if not out or tok[0] in '.,!?;:%)]}' or out[-1] in '([{':
            out += tok
        elif ('\u3400' <= tok[0] <= '\u9fff') or ('\u3400' <= out[-1] <= '\u9fff'):
            out += tok
        else:
            out += ' ' + tok
    return out.strip()

def _split_word_segment(words, seg_start, seg_end):
    """Split one ASR segment at pauses/punctuation using word timestamps."""
    words = [w for w in words if str(w.get('word') or '').strip()]
    if not words:
        return []
    chunks, cur = [], []
    def flush(next_start=None):
        if not cur:
            return
        start = float(cur[0]['start']); end = float(cur[-1]['end'])
        if next_start is not None and next_start > end:
            # Hold briefly into a pause, never through the next turn/scene.
            end += min(0.25, (next_start - end) / 2)
        text = _join_tokens([w['word'] for w in cur])
        # Whisper can stretch one word over a music/montage span
        # (real 383s video: '我今天' timed 120.5-146.1s), leaving the
        # subtitle stuck and the voice slot 25s long. Cap the window
        # by readable length, never beyond SEG_MAX_SECONDS.
        readable = max(0.8, min(SEG_MAX_SECONDS, _text_units(text) / 9.0))
        if end - start > SEG_MAX_SECONDS:
            end = start + readable
        chunks.append({'start': start, 'end': max(end, start + 0.3),
                       'text': text})
        cur.clear()
    for i, word in enumerate(words):
        if cur:
            cur_start = float(cur[0]['start'])
            cur_end = float(cur[-1]['end'])
            gap = float(word['start']) - cur_end
            cur_text = _join_tokens([w['word'] for w in cur])
            dur = cur_end - cur_start
            would_dur = float(word['end']) - cur_start
            would_units = _text_units(cur_text) + _text_units(word['word'])
            sentence_end = cur_text.rstrip().endswith(('.', '!', '?', '。', '！', '？', '…'))
            clause_end = cur_text.rstrip().endswith((',', ';', ':', '，', '；', '：', '—'))
            if ((gap >= 0.32 and dur >= 0.9 and _text_units(cur_text) >= 20)
                    or (gap >= 0.8 and dur >= 0.3 and _text_units(cur_text) >= 8)
                    or (sentence_end and dur >= 1.6 and _text_units(cur_text) >= 20)
                    or (sentence_end and gap >= 0.08 and str(word['word']).strip()[:1].isupper())
                    or (clause_end and dur >= 3.0)
                    or (would_dur > SEG_MAX_SECONDS and dur >= 1.2)
                    or (would_units > SEG_MAX_UNITS and dur >= 1.2)):
                flush(float(word['start']))
        cur.append(word)
    flush()
    return chunks

def _split_text_segment(seg):
    """Fallback for cached transcripts without word timestamps.

    Allocate the segment span proportionally to token load and break at
    punctuation first; this is approximate, but a 20s multi-turn segment
    becomes timed lines instead of one stuck subtitle/voice slot.
    """
    start, end = float(seg['start']), float(seg['end'])
    text = re.sub(r'\s+', ' ', str(seg.get('text') or '')).strip()
    if not text:
        return []
    if _text_units(text) <= SEG_MAX_UNITS:
        # Short line inside a long ASR span: cap its display/TTS window
        # instead of splitting words across tens of seconds.
        readable = max(0.8, min(SEG_MAX_SECONDS, _text_units(text) / 9.0))
        return [{'start': start, 'end': min(end, start + readable), 'text': text}]
    tokens = re.findall(r'[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]|[^\s\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]+', text)
    if len(tokens) < 2:
        return [{'start': start, 'end': end, 'text': text}]
    total_units = max(1.0, sum(_text_units(t) for t in tokens))
    span = max(0.3, end - start)
    chunks, cur, cur_units, consumed = [], [], 0.0, 0.0
    for tok in tokens:
        u = _text_units(tok)
        cur_dur = span * cur_units / total_units
        if cur and cur_dur >= 1.2 and (cur_dur + span * u / total_units > SEG_MAX_SECONDS
                                       or cur_units + u > SEG_MAX_UNITS
                                       or (cur[-1].rstrip().endswith(('.', '!', '?', '。', '！', '？')) and cur_dur >= 0.9)):
            a = start + span * consumed / total_units
            consumed += cur_units
            b = start + span * consumed / total_units
            chunks.append({'start': a, 'end': b, 'text': _join_tokens(cur)})
            cur, cur_units = [], 0.0
        cur.append(tok); cur_units += u
    if cur:
        a = start + span * consumed / total_units
        chunks.append({'start': a, 'end': end, 'text': _join_tokens(cur)})
    return chunks

def normalize_segments(segs, resplit=True):
    """Canonical timed lines for translation, TTS and subtitles."""
    out = []
    for seg in sorted(segs or [], key=lambda x: float(x.get('start') or 0)):
        try:
            start, end = float(seg['start']), float(seg['end'])
        except Exception:
            continue
        if start != start or end != end or start in (float('inf'), float('-inf')) \
                or end in (float('inf'), float('-inf')):
            continue  # NaN/inf ASR timing must never reach mix/SRT
        start = max(0.0, start)
        if end <= start:
            end = start + 0.5
        words = seg.get('words') or []
        if not resplit:
            # Already-timed translated lines: keep exact windows, never invent
            # proportional boundaries by re-splitting translated text.
            parts = [{'start': start, 'end': end, 'text': seg.get('text') or '',
                      'voice_end': seg.get('voice_end')}]
        else:
            # Partial word timestamps must not discard the segment-text
            # remainder (alpha..theta -> alpha beta fake-complete).
            _wt = ''.join(str(w.get('word') or '') for w in words)
            _cov = (len(re.sub(r'\W', '', _wt, flags=re.UNICODE)) /
                    max(1, len(re.sub(r'\W', '', str(seg.get('text') or ''),
                                      flags=re.UNICODE))))
            parts = (_split_word_segment(words, start, end)
                     if words and _cov >= 0.7 else [])
            if not parts:
                parts = _split_text_segment({'start': start, 'end': end,
                                             'text': seg.get('text') or ''})
        out.extend(parts)
    # Clamp overlaps and merge only true fragments (never recreate a
    # multi-turn segment just because a fragment is short).
    cleaned = []
    for seg in out:
        _raw_voice_end = seg.get('voice_end')
        seg = {'start': round(float(seg['start']), 3),
               'end': round(float(seg['end']), 3),
               'text': re.sub(r'\s+', ' ', str(seg['text'])).strip()}
        try:
            _ve = float(_raw_voice_end) if _raw_voice_end is not None else None
        except Exception:
            _ve = None
        if _ve is not None and _ve == _ve and _ve not in (float('inf'), float('-inf')) \
                and _ve > seg['start']:
            seg['voice_end'] = round(_ve, 3)
        if not seg['text']:
            continue
        if cleaned and seg['start'] < cleaned[-1]['end']:
            cleaned[-1]['end'] = max(cleaned[-1]['start'] + 0.3,
                                     min(cleaned[-1]['end'], seg['start']))
        _frag = ((len(seg['text'].split()) <= 2 and len(seg['text']) <= 14 or _text_units(seg['text']) <= 18)
                 and seg['end'] - seg['start'] < 0.6
                 and bool(cleaned) and len(cleaned[-1]['text'].split()) > 2
                 and not seg['text'].rstrip().endswith(('.', '!', '?', '…')))
        _prev_frag = (bool(cleaned) and (len(cleaned[-1]['text'].split()) <= 2
                      and len(cleaned[-1]['text']) <= 14 or _text_units(cleaned[-1]['text']) <= 18)
                      and cleaned[-1]['end'] - cleaned[-1]['start'] < 1.1
                      and len(seg['text'].split()) > 2
                      and not cleaned[-1]['text'].rstrip().endswith(('.', '!', '?', '…')))
        if (cleaned and (seg['end'] - seg['start'] < SEG_MIN_SECONDS or _frag or _prev_frag)
                and not (cleaned[-1]['text'].rstrip().endswith(('.', '!', '?', '。', '！', '？', '…'))
                         and seg['text'].rstrip().endswith(('.', '!', '?', '。', '！', '？', '…'))
                         )
                and seg['start'] - cleaned[-1]['end'] <= 0.7
                and seg['end'] - cleaned[-1]['start'] <= SEG_MAX_SECONDS + 1.2
                and _text_units(cleaned[-1]['text'] + seg['text']) <= SEG_MAX_UNITS):
            cleaned[-1]['end'] = seg['end']
            if seg.get('voice_end'):
                cleaned[-1]['voice_end'] = max(
                    float(cleaned[-1].get('voice_end') or 0), float(seg['voice_end']))
            cleaned[-1]['text'] = _join_tokens([cleaned[-1]['text'], seg['text']])
        else:
            cleaned.append(seg)
    if len(cleaned) > 1:
        merged=[]
        for seg in cleaned:
            if (merged and len(merged[-1]['text'].split())<=2
                and _text_units(merged[-1]['text'])<=18
                and merged[-1]['end']-merged[-1]['start']<1.1
                and not merged[-1]['text'].rstrip().endswith(('.','!','?','…'))
                and not seg['text'].rstrip().endswith(('.','!','?','…'))
                and (not seg['text'][:1].isalpha() or seg['text'][:1].islower())
                and seg['start']-merged[-1]['end']<=0.7
                and seg['end']-merged[-1]['start']<=SEG_MAX_SECONDS+1.2):
                merged[-1]['end']=seg['end']
                merged[-1]['text']=_join_tokens([merged[-1]['text'],seg['text']])
            else:
                merged.append(seg)
        cleaned=merged
    return cleaned

def _canonicalize_names(segs):
    """One spelling per proper name across parallel translation batches."""
    from collections import Counter
    # Romanian comma-below diacritics, never legacy cedilla forms.
    segs = [{**s, 'text': str(s.get('text') or '').replace('ş', 'ș').replace('ţ', 'ț').replace('Ş', 'Ș').replace('Ţ', 'Ț')} for s in (segs or [])]
    variants = {}
    pattern = re.compile(r'\b[A-ZĂÂÎȘȚ][a-zăâîșț]+(?: [A-ZĂÂÎȘȚ][a-zăâîșț]+)+\b')
    for seg in segs or []:
        for name in pattern.findall(str(seg.get('text') or '')):
            key = re.sub(r'\s+', '', name).casefold().translate(str.maketrans('ăâîșț', 'aaist'))
            variants.setdefault(key, Counter())[name] += 1
    # Also catch joined forms (Qiushui) when a spaced form exists.
    joined = {}
    for seg in segs or []:
        for tok in re.findall(r'\b[A-ZĂÂÎȘȚ][a-zăâîșț]{4,}\b', str(seg.get('text') or '')):
            folded = tok.casefold().translate(str.maketrans('ăâîșț', 'aaist'))
            if folded in variants:
                variants[folded][tok] += 1
    replacements = {}
    for key, counter in variants.items():
        if len(counter) > 1:
            canonical = counter.most_common(1)[0][0]
            for form in counter:
                if form != canonical:
                    replacements[form] = canonical
    if not replacements:
        return segs
    out = []
    for seg in segs:
        text = str(seg.get('text') or '')
        for form, canonical in sorted(replacements.items(), key=lambda x: -len(x[0])):
            text = re.sub(r'\b' + re.escape(form) + r'\b', canonical, text)
        out.append({**seg, 'text': text})
    return out

def transcribe(path, progress=None, log=None):
    global _model, _model_key
    name = os.environ.get('WHISPER_MODEL', 'large-v3-turbo')
    if name not in WHISPER_MODELS:
        name = 'large-v3-turbo'
    _register_cuda_dll_dirs()
    cuda_count, supported = _cuda_device_info()
    if cuda_count and not _cuda_dlls_present():
        # GPU present but cuBLAS/cuDNN not downloaded yet (slim bundle).
        if _ensure_cuda_dlls(log):
            _register_cuda_dll_dirs()
        else:
            cuda_count, supported = 0, ()
    effective = _effective_whisper_model(name, cuda_count)
    if effective != name and log:
        if cuda_count:
            log(f'Cấu hình cũ dùng {name}; tự chuyển sang large-v3-turbo trên GPU để nhận dạng nhanh hơn.')
        else:
            log(f'Không dùng được GPU CUDA; chuyển {name} sang small CPU int8 để tránh nhận dạng quá chậm.')
    name = effective
    attempts = _asr_attempts(name, cuda_count, supported)
    last_cuda_error = None
    for idx, (device, compute_type) in enumerate(attempts):
        try:
            if log:
                where = 'GPU NVIDIA CUDA' if device == 'cuda' else 'CPU'
                log(f'Nhận dạng bằng {name} trên {where} ({compute_type})...')
            model = _load_whisper_model(name, device, compute_type)
            # VAD keeps dubbing-sized segments. Beam 5 was needlessly slow:
            # turbo/GPU is accurate with beam 2, CPU small with beam 1.
            # Disabling previous-text conditioning also prevents long-context
            # stalls/repetition on short-form video.
            def _collect(vad, strict):
                it, info = model.transcribe(
                    str(path), vad_filter=vad,
                    vad_parameters={'min_silence_duration_ms': 300,
                                    'speech_pad_ms': 120},
                    word_timestamps=True,
                    beam_size=2 if device == 'cuda' else 1,
                    best_of=1, temperature=0,
                    condition_on_previous_text=False,
                    without_timestamps=False,
                    language='en' if name == 'distil-large-v3' else None)
                found = []
                dropped = []
                for seg in it:
                    # Drop music/noise hallucinations instead of speaking them.
                    if strict and (((getattr(seg, 'no_speech_prob', 0) or 0) > 0.6
                            and (getattr(seg, 'avg_logprob', 0) or 0) < -1.0)
                            or (getattr(seg, 'compression_ratio', 0) or 0) > 2.4):
                        if seg.text.strip():
                            dropped.append(seg)
                        continue
                    if seg.text.strip():
                        words = [{'start': float(w.start), 'end': float(w.end),
                                  'word': str(w.word)} for w in (getattr(seg, 'words', None) or [])]
                        found.append({'start': float(seg.start), 'end': float(seg.end),
                                      'text': seg.text.strip(), 'words': words})
                    if progress and getattr(info, 'duration', 0):
                        progress(min(1, float(seg.end) / info.duration),
                                 round(float(seg.end), 1),
                                 round(float(info.duration), 1),
                                 'giây đã nhận lời')
                return found, info, dropped
            segs, info, _dropped = _collect(True, True)
            if _dropped and log:
                log(f'Nhận dạng đã lọc {len(_dropped)} đoạn nghi nhiễu/nhạc.')
            _drop_dur = sum(max(0.0, float(x.end) - float(x.start))
                            for x in _dropped)
            _keep_dur = sum(max(0.0, x['end'] - x['start']) for x in segs)
            if segs and _drop_dur > 0.15 * max(1.0, _drop_dur + _keep_dur):
                # Strict filter ate a material share of speech: one
                # relaxed pass, keep whichever covers more speech time.
                if log:
                    log('Bộ lọc chặt bỏ quá nhiều lời; thử lượt nới lọc...')
                _relaxed, info, _ = _collect(False, False)
                if sum(max(0.0, x['end'] - x['start'])
                       for x in _relaxed) > _keep_dur:
                    segs = _relaxed
            if not segs:
                # VAD + hallucination filter can swallow quiet/whispered
                # speech whole; one relaxed pass on the same loaded model
                # is cheaper than failing the job outright.
                if log:
                    log('Chưa nhận ra lời ở lượt lọc chặt; thử lại không VAD '
                        'và nới bộ lọc nhiễu...')
                segs, info, _ = _collect(False, False)
            if not segs:
                raise RuntimeError(
                    'Không nhận ra lời nói nào trong video (đã thử cả lượt '
                    'không VAD). Video có thể chỉ có nhạc/không có tiếng '
                    'người; hãy kiểm tra âm thanh gốc rồi thử lại.')
            _lang = 'en' if name == 'distil-large-v3' else info.language
            _all = ''.join(x['text'] for x in segs)
            _cjk = sum(1 for ch in _all if '\u4e00' <= ch <= '\u9fff')
            if _cjk > 0.3 * max(1, len(_all)) and _lang not in ('zh', 'ja', 'ko'):
                # Script contradicts detected language: trusting 'ro'
                # here made jobs skip translation of Chinese speech.
                _lang = 'zh'
            return normalize_segments(segs), _lang
        except Exception as exc:
            # Only CUDA/library/OOM failures fall back. Download, decode and
            # no-speech errors would fail identically on CPU and must surface.
            if device == 'cuda' and idx < len(attempts) - 1 and _is_cuda_failure(exc):
                last_cuda_error = exc
                _model = None; _model_key = None
                import gc; gc.collect()
                if log:
                    log('GPU CUDA không dùng được, tự chuyển sang CPU int8...')
                continue
            raise
    raise RuntimeError(f'Không khởi tạo được nhận dạng lời nói: {last_cuda_error}')


# ---------- 3. Dịch ----------
def _gemini_generate(system, payload, max_tokens=4096, timeout=45, temperature=0.1):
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
                       'generationConfig': {'maxOutputTokens': max_tokens, 'temperature': temperature,
                                            'responseMimeType': 'application/json'}}).encode('utf-8')
    req = urllib.request.Request(url, data=body, method='POST',
                                 headers={'Content-Type': 'application/json', 'x-goog-api-key': key})
    try:
        with urllib.request.urlopen(req, timeout=max(0.5,min(120,timeout))) as r:
            data = json.loads(r.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        # Gemini hay trả 400 cho khóa sai (API_KEY_INVALID) thay vì 401;
        # đọc body chỉ để phân loại, không chép nguyên văn/khóa vào thông báo.
        try:
            detail = e.read().decode('utf-8', 'replace').lower()
        except Exception:
            detail = ''
        if e.code == 400 and ('api key' in detail or 'api_key' in detail):
            raise RuntimeError(_provider_http_error('Google Gemini', 401, model))
        if e.code == 400 and 'model' in detail:
            raise RuntimeError(_provider_http_error('Google Gemini', 404, model))
        raise RuntimeError(_provider_http_error('Google Gemini', e.code, model))
    except Exception as e:
        raise RuntimeError(f'Không kết nối được Gemini: {type(e).__name__}')
    try:
        return ''.join(part.get('text', '') for part in data['candidates'][0]['content']['parts'])
    except Exception:
        raise RuntimeError('Gemini không trả về nội dung dịch. Thử lại hoặc đổi mô hình.')


# OpenAI-compatible: OpenAI / DeepSeek / OpenRouter / Custom (base URL + model + key)
_COMPAT = {
    'openai': ('https://api.openai.com/v1', 'OPENAI_API_KEY', 'OPENAI_MODEL', 'gpt-4o-mini', 'OpenAI'),
    'deepseek': ('https://api.deepseek.com', 'DEEPSEEK_API_KEY', 'DEEPSEEK_MODEL', 'deepseek-flash', 'DeepSeek'),
    'openrouter': ('https://openrouter.ai/api/v1', 'OPENROUTER_API_KEY', 'OPENROUTER_MODEL', 'openai/gpt-4o-mini', 'OpenRouter'),
    'custom': ('', 'CUSTOM_API_KEY', 'CUSTOM_MODEL', '', 'Custom'),
}

# Tên model DeepSeek đã khai tử 24/07/2026: cấu hình cũ còn lưu hai tên này
# phải tự chuyển sang model hiện hành, nếu không cả dịch lẫn kiểm tra khóa
# đều bị API trả 400 dù khóa và số dư vẫn tốt.
_RETIRED_MODELS = {'deepseek': {'deepseek-chat': 'deepseek-flash',
                                'deepseek-reasoner': 'deepseek-flash'}}


def _provider_http_error(label, code, model=''):
    """Thông báo tiếng Việt theo mã HTTP của nhà cung cấp dịch.

    Không chép nguyên văn body lỗi (có thể chứa chi tiết không cần thiết);
    chỉ phân loại theo mã để người dùng biết sửa khóa, nạp số dư, đổi model
    hay chờ giới hạn tần suất.
    """
    if code == 401:
        return f'Khóa API {label} không đúng hoặc đã bị thu hồi. Tạo khóa mới tại trang quản trị {label} rồi nhập lại trong Cài đặt.'
    if code == 402:
        return f'Tài khoản {label} không đủ số dư để gọi API. Nạp thêm số dư rồi thử lại; khóa vẫn giữ nguyên.'
    if code == 403:
        return f'Khóa API {label} không có quyền dùng mô hình này. Kiểm tra quyền của khóa và mô hình đã chọn trong Cài đặt.'
    if code == 404:
        return f'Không tìm thấy mô hình {model or label} tại {label}. Kiểm tra lại tên mô hình trong Cài đặt.'
    if code == 400:
        return (f'{label} từ chối yêu cầu (HTTP 400), thường do tên mô hình không còn khả dụng'
                + (f': {model}.' if model else '.')
                + ' Kiểm tra lại tên mô hình trong Cài đặt.')
    if code == 429:
        return f'{label} đang giới hạn tần suất hoặc hết hạn mức. Chờ một lúc rồi thử lại.'
    if code >= 500:
        return f'Máy chủ {label} đang lỗi (HTTP {code}). Thử lại sau ít phút.'
    return f'{label} trả lỗi HTTP {code}. Thử lại sau.'


def _compat_generate(provider, system, payload, max_tokens=4096, timeout=45, temperature=0.1):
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
    model = _RETIRED_MODELS.get(provider, {}).get(model, model)
    if not model or len(model) > 120 or any(ch.isspace() for ch in model):
        raise RuntimeError(f'Tên mô hình {label} chưa đúng.')
    request_body = {'model': model, 'temperature': temperature, 'max_tokens': max_tokens,
                    'messages': [{'role': 'system', 'content': system},
                                 {'role': 'user', 'content': payload}]}
    if provider == 'deepseek':
        # deepseek-flash enables thinking by default; subtitle batches
        # need direct JSON, not a long reasoning trace consuming the
        # small max_tokens budget and queue capacity.
        request_body['thinking'] = {'type': 'disabled'}
    body = json.dumps(request_body).encode('utf-8')
    req = urllib.request.Request(base + '/chat/completions', data=body, method='POST',
        headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key})
    try:
        with urllib.request.urlopen(req, timeout=max(0.5,min(120,timeout))) as r:
            data = json.loads(r.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        raise RuntimeError(_provider_http_error(label, e.code, model))
    except Exception as e:
        raise RuntimeError(f'Không kết nối được {label}: {type(e).__name__}')
    try:
        return data['choices'][0]['message']['content'] or ''
    except Exception:
        raise RuntimeError(f'{label} không trả về nội dung dịch. Thử lại hoặc đổi mô hình.')


def _provider_generate_once(system, payload, max_tokens=4096, timeout=45,
                            temperature=0.1, provider=None):
    # provider override lets the final per-line repair try a saved
    # fallback provider without mutating the shared env while other
    # batches are still running in parallel.
    provider = provider or os.environ.get('TRANSLATE_PROVIDER', 'anthropic')
    if provider == 'gemini':
        return _gemini_generate(system, payload, max_tokens, timeout, temperature)
    if provider in _COMPAT:
        return _compat_generate(provider, system, payload, max_tokens, timeout, temperature)
    import anthropic
    if not os.environ.get('ANTHROPIC_API_KEY'):
        raise RuntimeError('Chưa nhập khóa API Anthropic. Mở Cài đặt để nhập khóa.')
    model = os.environ.get('CLAUDE_MODEL', 'claude-sonnet-5-5')
    try:
        msg = anthropic.Anthropic(timeout=max(0.5,min(120,timeout))).messages.create(
            model=model, temperature=temperature, max_tokens=max_tokens,
            system=system, messages=[{'role': 'user', 'content': payload}])
    except Exception as e:
        code = getattr(e, 'status_code', None) or getattr(getattr(e, 'response', None), 'status_code', None)
        if code is None:
            name = type(e).__name__
            code = (401 if 'Authentication' in name else 403 if 'PermissionDenied' in name
                    else 404 if 'NotFound' in name else 429 if 'RateLimit' in name else None)
        if code:
            raise RuntimeError(_provider_http_error('Anthropic', code, model)) from e
        raise RuntimeError(f'Không kết nối được Anthropic: {type(e).__name__}') from e
    return ''.join(b.text for b in msg.content if b.type == 'text')


def _is_transient_provider_error(text):
    """True for provider overload/network failures worth retrying.

    Auth/balance/model errors (400/401/402/403/404) are never transient:
    retrying them only wastes time and hides the real fix from the user.
    """
    text = str(text or '')
    return ('Không kết nối được' in text or 'giới hạn tần suất' in text
            or 'nội dung rỗng' in text or 'quá tải' in text
            or any(f'HTTP {code}' in text
                   for code in (408, 409, 425, 429, 500, 502, 503, 504, 529)))


class _ProviderCircuit:
    """Shared adaptive gate for every provider request in this process.

    Build #88 screenshot (2026-12-25): 6 translation batches ran in
    parallel, each provider_generate retried 4x and each batch retried
    4x again with synchronised 3/10/25s waits -- up to 16 requests per
    batch hammering an already-overloaded DeepSeek (HTTP 503 empty).
    This gate is shared across batches/jobs/repair/rescue calls: a
    transient failure halves the concurrency limit (floor 1 = strictly
    sequential probing) and opens a jittered cooldown during which no
    new request starts; successes close the circuit and raise the
    limit gradually (AIMD).  Checkpointed lines are untouched -- the
    gate only paces requests, it never discards translated work.
    """

    def __init__(self):
        self._cond = threading.Condition()
        self._in_flight = 0
        self._limit = None
        self._failures = 0
        self._successes = 0
        self._cooldown_until = 0.0
        self.peak_in_flight = 0
        self.trips = 0
        self._key = None

    def _max_limit(self):
        return int(_env_float('VDT_PROVIDER_CONCURRENCY', 4, 1, 6))

    def _provider_key(self):
        return tuple(os.environ.get(k, '') for k in (
            'TRANSLATE_PROVIDER', 'CLAUDE_MODEL', 'GEMINI_MODEL',
            'OPENAI_MODEL', 'DEEPSEEK_MODEL', 'OPENROUTER_MODEL',
            'CUSTOM_MODEL', 'CUSTOM_BASE_URL'))

    def acquire(self, deadline):
        wait_cb = getattr(_provider_wait_local, 'callback', None)
        key = self._provider_key()
        with self._cond:
            if key != self._key and self._in_flight == 0:
                # Provider/model switched in Settings: the old
                # provider's outage must not block the new one.
                self._key = key
                self._limit = self._max_limit()
                self._failures = 0
                self._successes = 0
                self._cooldown_until = 0.0
            if self._limit is None:
                self._limit = self._max_limit()
            while True:
                now = time.monotonic()
                if now >= self._cooldown_until and self._in_flight < self._limit:
                    self._in_flight += 1
                    self.peak_in_flight = max(self.peak_in_flight, self._in_flight)
                    return key
                wait = max(0.05, min(0.5, self._cooldown_until - now))
                if now + wait >= deadline:
                    # Cooldown outlasts this call's budget: fail transient
                    # now (batch layer backs off and retries from its
                    # checkpoint) instead of queueing a request storm.
                    raise RuntimeError(
                        'Nhà cung cấp đang quá tải (HTTP 503); đang chờ '
                        'giãn cách chống dồn yêu cầu, phần đã dịch được giữ nguyên.')
                self._cond.wait(wait)
                if wait_cb:
                    # Pause/cancel checkpoint while queued, without
                    # holding the gate lock during the callback.
                    self._cond.release()
                    try:
                        wait_cb()
                    finally:
                        self._cond.acquire()

    def release(self, key=None, transient_failure=False, success=False):
        with self._cond:
            self._in_flight = max(0, self._in_flight - 1)
            if self._limit is None:
                self._limit = self._max_limit()
            if key is not None and key != self._key:
                self._cond.notify_all()
                return
            if transient_failure:
                self._failures += 1
                self._successes = 0
                self.trips += 1
                self._limit = max(1, self._limit // 2)
                if self._failures >= 2:
                    scale = _env_float(
                        'VDT_PROVIDER_CIRCUIT_DELAY', 1.0, 0.0, 4.0)
                    cooldown = min(
                        20.0, 2.0 * (2 ** min(self._failures - 2, 4)))
                    cooldown *= scale * random.uniform(0.8, 1.2)
                    self._cooldown_until = max(
                        self._cooldown_until, time.monotonic() + cooldown)
            elif success:
                self._failures = 0
                self._successes += 1
                if self._successes >= max(4, self._limit * 2):
                    self._successes = 0
                    self._limit = min(self._max_limit(), self._limit + 1)
            self._cond.notify_all()

    def reset(self):
        with self._cond:
            self._in_flight = 0
            self._limit = None
            self._failures = 0
            self._successes = 0
            self._cooldown_until = 0.0
            self.peak_in_flight = 0
            self.trips = 0
            self._key = None
            self._cond.notify_all()


_provider_circuit = _ProviderCircuit()
_provider_wait_local = threading.local()


def _reset_provider_circuit():
    _provider_circuit.reset()


def provider_generate(system, payload, max_tokens=4096, timeout=45,
                      temperature=0.1, provider=None):
    """Retry only transient provider failures; never retry auth/balance/model.

    DeepSeek under load returns empty content / HTTP 503 for tens of
    seconds (Luis job died at 31% on 2026-12-23 after 3 retries inside
    ~3s).  Back off exponentially (2s, 4s, 8s) so the provider can
    recover instead of hammering it and then killing the whole job.
    """
    delay = _env_float('PROVIDER_RETRY_DELAY', 2.0, 0.0, 10.0)
    attempts = int(_env_float('PROVIDER_RETRY_ATTEMPTS', 4, 1, 6))
    # ``timeout`` is the budget for the whole call, shared by every retry:
    # previously each of the 4 attempts got the full timeout, so one
    # translate call could take 4x45s+backoff inside a 60s batch deadline
    # (then batch retries x4 and jobs retries x3 multiplied it further).
    # Fast transient failures still retry within the budget; a hung
    # attempt consumes it and the batch/jobs layers decide on a fresh one.
    deadline = time.monotonic() + max(0.1, float(timeout))
    for attempt in range(attempts):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(
                'Không kết nối được nhà cung cấp dịch trong thời gian chờ '
                f'{float(timeout):.0f} giây (HTTP 503).')
        _circuit_key = _provider_circuit.acquire(deadline)
        try:
            _extra = {}
            if temperature != 0.1:
                _extra['temperature'] = temperature
            if provider is not None:
                _extra['provider'] = provider
            out = _provider_generate_once(system, payload, max_tokens,
                                          max(0.1, deadline - time.monotonic()),
                                          **_extra)
            if not str(out or '').strip():
                raise RuntimeError('Nhà cung cấp trả nội dung rỗng (HTTP 503).')
        except RuntimeError as exc:
            _provider_circuit.release(
                _circuit_key,
                transient_failure=_is_transient_provider_error(exc))
            if not _is_transient_provider_error(exc) or attempt == attempts - 1:
                raise
            wait = (min(20.0, delay * (2 ** attempt)) * random.uniform(0.7, 1.3)
                    if delay else 0)
            # Never sleep past the shared deadline; leave >=1s to retry.
            wait = min(wait, max(0.0, (deadline - time.monotonic()) * 0.5))
            if wait:
                time.sleep(wait)
            continue
        _provider_circuit.release(_circuit_key, success=True)
        return out


def _clean_translation_text(value):
    text = str(value or '').strip()
    text = re.sub(r'^```(?:json)?\s*|\s*```$', '', text, flags=re.I).strip()
    text = re.sub(r'^(?:[-*•]\s*)', '', text).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in '"“”':
        text = text[1:-1].strip()
    return re.sub(r'\s+', ' ', text).strip()


def _parse_translation_output(raw, batch_len, first_index=0):
    """Best-effort parser for provider output; never all-or-nothing.

    DeepSeek/OpenAI-compatible models may wrap JSON in fences/prose, return
    an object instead of an array, use 1-based/global indexes, rename the
    text field, or fall back to numbered/plain lines.  Recover every usable
    line and let the caller repair only the missing/bad sentences.
    """
    if batch_len <= 0:
        return {}
    text = str(raw or '')
    text = re.sub(r'<think>.*?</think>', ' ', text, flags=re.I | re.S)
    text = re.sub(r'```(?:json)?', ' ', text, flags=re.I).replace('```', ' ')

    def extract_items(value):
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            for key in ('lines', 'translations', 'results', 'data', 'items', 'output'):
                if isinstance(value.get(key), list):
                    return value[key]
            # {"0": "...", "1": "..."} shape.
            if value and all(re.fullmatch(r'\d+', str(k)) for k in value):
                return [{'i': k, 't': v} for k, v in value.items()]
            if any(k in value for k in ('t', 'text', 'translation', 'translated')):
                return [value]
        return []

    parsed = None
    spans = []
    for opener, closer in (('[', ']'), ('{', '}')):
        a, b = text.find(opener), text.rfind(closer)
        if 0 <= a < b:
            spans.append(text[a:b + 1])
    for span in spans:
        for candidate in (span, re.sub(r',\s*([}\]])', r'\1', span)):
            try:
                parsed = json.loads(candidate)
                break
            except Exception:
                continue
        if parsed is not None:
            break

    items = extract_items(parsed)
    raw_items = []
    for pos, item in enumerate(items):
        if isinstance(item, str):
            raw_items.append((None, pos, item))
            continue
        if not isinstance(item, dict):
            continue
        idx = next((item[k] for k in ('i', 'index', 'id', 'line', 'n') if k in item), None)
        val = next((item[k] for k in ('t', 'text', 'translation', 'translated',
                                      'translated_text', 'content', 'result')
                    if k in item), '')
        if isinstance(val, dict):
            val = next((val[k] for k in ('t', 'text', 'translation') if k in val), '')
        raw_items.append((idx, pos, val))

    numeric = []
    for idx, _pos, _val in raw_items:
        try:
            numeric.append(int(idx))
        except Exception:
            numeric.append(None)
    present = [x for x in numeric if x is not None]
    # Trust explicit indexes: a correct reply that drops i=0 returns
    # 1..9 and must NOT be shifted. Only a complete 1..batch_len set is
    # 1-based numbering; a global range maps by first_index.
    offset = 0
    if present and set(present) == set(range(1, batch_len + 1)):
        offset = 1
    elif present and first_index and all(
            first_index <= x < first_index + batch_len for x in present):
        offset = first_index

    out = {}
    for (idx, pos, val), num in zip(raw_items, numeric):
        local = (num - offset) if num is not None else pos
        if not (0 <= local < batch_len):
            continue  # indexed item out of range: never guess by position
        cleaned = _clean_translation_text(val)
        if cleaned and local not in out:
            out[local] = cleaned
    if out:
        return out

    # Numbered lines: "1. ...", "[1] ...", "1: ...", "1 - ...".
    numbered = {}
    for line in text.splitlines():
        m = re.match(r'\s*(?:[-*•]\s*)?\[?(\d{1,3})\]?\s*[.):\-–]\s*(.+)$', line)
        if m:
            numbered[int(m.group(1))] = _clean_translation_text(m.group(2))
    if numbered:
        keys = sorted(numbered)
        base = 1 if min(keys) == 1 else (first_index if first_index and min(keys) >= first_index else 0)
        return {k - base: v for k, v in numbered.items()
                if 0 <= k - base < batch_len and v}

    lines = [_clean_translation_text(x) for x in text.splitlines()]
    lines = [x for x in lines if x and not re.fullmatch(r'(?i)(json|translations?|kết quả dịch)[:.]?', x)]
    if len(lines) == batch_len:
        return dict(enumerate(lines))
    if batch_len == 1 and lines:
        return {0: ' '.join(lines)}
    return {}


# ---------- Translation fidelity guards ----------
# A fluent subtitle can still be a major mistranslation: 6岁 -> "8 ani",
# a dropped "không/nu", an invented name/number, or context from the next
# line leaking into this one.  These deterministic checks do not try to
# judge style; they catch facts that must survive translation and feed the
# exact issue back into a targeted repair call.  They are per-line, so one
# bad sentence never rejects/retranslates the whole batch (build #48 lesson).
_CN_DIGITS = {'零': 0, '〇': 0, '一': 1, '二': 2, '两': 2, '兩': 2,
              '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8,
              '九': 9}
_CN_UNITS = {'十': 10, '百': 100, '千': 1000, '万': 10000, '萬': 10000,
             '亿': 100000000, '億': 100000000}
# Number words are language-scoped: counting all three languages at
# once parsed Romanian chant "hai hai hai" as Vietnamese hai=2 (x6=12)
# and flagged a correct line number_changed. _WORD_NUMBERS (merged)
# stays only for distinctive-token language voting / legacy callers.
_WORD_NUMBERS_BY_LANG = {
 'ro': {
    'zero': 0, 'unu': 1, 'una': 1, 'doi': 2, 'două': 2, 'doua': 2,
    'trei': 3, 'patru': 4, 'cinci': 5, 'șase': 6, 'sase': 6,
    'șapte': 7, 'sapte': 7, 'opt': 8, 'nouă': 9, 'noua': 9, 'zece': 10,
    'unsprezece': 11, 'doisprezece': 12, 'treisprezece': 13,
    'paisprezece': 14, 'cincisprezece': 15, 'șaisprezece': 16,
    'saisprezece': 16, 'șaptesprezece': 17, 'saptesprezece': 17,
    'optsprezece': 18, 'nouăsprezece': 19, 'nouasprezece': 19,
    'douăzeci': 20, 'douazeci': 20, 'treizeci': 30, 'patruzeci': 40,
    'cincizeci': 50, 'șaizeci': 60, 'saizeci': 60, 'șaptezeci': 70,
    'saptezeci': 70, 'optzeci': 80, 'nouăzeci': 90, 'nouazeci': 90,
    'sută': 100, 'suta': 100, 'sute': 100, 'întâi': 1, 'intai': 1, 'mie': 1000, 'mii': 1000,
    'milion': 1000000, 'milioane': 1000000,
    'primul': 1, 'prima': 1, 'întâiul': 1, 'doilea': 2, 'treilea': 3,
    'treia': 3, 'patrulea': 4, 'patra': 4, 'cincilea': 5, 'cincea': 5,
    'șaselea': 6, 'șasea': 6, 'șaptelea': 7, 'șaptea': 7, 'optulea': 8,
    'opta': 8, 'nouălea': 9, 'zecelea': 10, 'zecea': 10,
 },
 'vi': {
    'không': 0, 'một': 1, 'mốt': 1, 'hai': 2, 'ba': 3, 'bốn': 4,
    'năm': 5, 'lăm': 5, 'sáu': 6, 'bảy': 7, 'tám': 8, 'chín': 9,
    'mười': 10, 'mươi': 10, 'trăm': 100, 'nghìn': 1000, 'ngàn': 1000,
    'triệu': 1000000, 'tỷ': 1000000000,
 },
 'en': {
    'one': 1, 'two': 2, 'three': 3, 'four': 4, 'five': 5, 'six': 6,
    'seven': 7, 'eight': 8, 'nine': 9, 'ten': 10, 'eleven': 11,
    'twelve': 12, 'thirteen': 13, 'fourteen': 14, 'fifteen': 15,
    'sixteen': 16, 'seventeen': 17, 'eighteen': 18, 'nineteen': 19,
    'twenty': 20, 'thirty': 30, 'forty': 40, 'fifty': 50, 'sixty': 60,
    'seventy': 70, 'eighty': 80, 'ninety': 90, 'hundred': 100,
    'thousand': 1000, 'million': 1000000, 'billion': 1000000000,
    'first': 1, 'second': 2, 'third': 3, 'fourth': 4, 'fifth': 5,
    'sixth': 6, 'seventh': 7, 'eighth': 8, 'ninth': 9, 'tenth': 10,
 },
}
_WORD_NUMBERS_BY_LANG.update({
 'es': {'cero':0,'uno':1,'dos':2,'tres':3,'cuatro':4,'cinco':5,'seis':6,
        'siete':7,'ocho':8,'nueve':9,'diez':10,'once':11,'doce':12,
        'trece':13,'catorce':14,'quince':15,'dieciséis':16,'diecisiete':17,
        'dieciocho':18,'diecinueve':19,'veinte':20,'treinta':30,
        'cuarenta':40,'cincuenta':50,'sesenta':60,'setenta':70,
        'ochenta':80,'noventa':90,'cien':100,'ciento':100,'mil':1000,
        'millón':1000000,'millones':1000000},
 'pt': {'zero':0,'dois':2,'duas':2,'três':3,'quatro':4,'cinco':5,'seis':6,
        'sete':7,'oito':8,'nove':9,'dez':10,'onze':11,'doze':12,'treze':13,
        'catorze':14,'quinze':15,'dezesseis':16,'dezessete':17,'dezoito':18,
        'dezenove':19,'vinte':20,'trinta':30,'quarenta':40,'cinquenta':50,
        'sessenta':60,'setenta':70,'oitenta':80,'noventa':90,'cem':100,
        'cento':100,'mil':1000,'milhão':1000000,'milhões':1000000},
 'de': {'null':0,'eins':1,'zwei':2,'drei':3,'vier':4,'fünf':5,'sechs':6,
        'sieben':7,'acht':8,'neun':9,'zehn':10,'elf':11,'zwölf':12,
        'dreizehn':13,'vierzehn':14,'fünfzehn':15,'sechzehn':16,
        'siebzehn':17,'achtzehn':18,'neunzehn':19,'zwanzig':20,
        'dreißig':30,'vierzig':40,'fünfzig':50,'sechzig':60,'siebzig':70,
        'achtzig':80,'neunzig':90,'hundert':100,'tausend':1000,
        'million':1000000,'millionen':1000000},
 'fr': {'zéro':0,'deux':2,'trois':3,'quatre':4,'cinq':5,'six':6,'sept':7,
        'huit':8,'neuf':9,'dix':10,'onze':11,'douze':12,'treize':13,
        'quatorze':14,'quinze':15,'seize':16,'vingt':20,'trente':30,
        'quarante':40,'cinquante':50,'soixante':60,'cent':100,'mille':1000,
        'million':1000000,'millions':1000000},
 'id': {'nol':0,'satu':1,'dua':2,'tiga':3,'empat':4,'lima':5,'enam':6,
        'tujuh':7,'delapan':8,'sembilan':9,'sepuluh':10,'sebelas':11,
        'belas':10,'puluh':10,'ratus':100,'ribu':1000,'juta':1000000},
})
_WORD_NUMBERS = {tok: val for _d in _WORD_NUMBERS_BY_LANG.values()
                 for tok, val in _d.items()}
_ALL_NUMBER_WORDS_RE = '|'.join(
    sorted(map(re.escape, _WORD_NUMBERS), key=len, reverse=True))
_HALF_WORDS = {'jumătate', 'jumatate', 'nửa', 'half'}
_HALF_WORDS_BY_LANG = {'ro': {'jumătate', 'jumatate'},
                       'vi': {'nửa'}, 'en': {'half'}, 'es': {'mitad'},
                       'pt': {'metade'}, 'de': {'halb', 'hälfte'},
                       'fr': {'moitié', 'demi'}, 'id': {'setengah'}}


def _cn_number_value(text):
    """Value of a Chinese numeral run, incl. 十/百/万/亿 and 点 decimals."""
    text = str(text or '')
    if '点' in text or '點' in text:
        whole, _, frac = text.replace('點', '点').partition('点')
        # 三点五万 = 3.5万: a unit after the decimal digits multiplies
        # the whole decimal, it is not part of the fraction.
        multiplier = 1
        while frac and frac[-1] in _CN_UNITS:
            multiplier *= _CN_UNITS[frac[-1]]
            frac = frac[:-1]
        digits = ''.join(str(_CN_DIGITS.get(ch, '')) for ch in frac)
        if not digits:
            return None
        return ((_cn_number_value(whole) or 0)
                + int(digits) / (10 ** len(digits))) * multiplier
    total = section = number = 0
    seen = False
    last_unit = 0
    prev_was_zero = False
    for ch in text:
        if ch in _CN_DIGITS:
            number = _CN_DIGITS[ch]; seen = True
            prev_was_zero = number == 0
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]; seen = True
            if unit >= 10000:
                section = (section + number) * unit
                total += section; section = 0
            else:
                section += (number or 1) * unit
            number = 0
            last_unit = unit
            prev_was_zero = False
        else:
            return None
    # Abbreviated trailing digit: 一万五/三千五/两百五 mean 15000/3500/250
    # (the digit carries the next lower unit).  An explicit 零 before it
    # (一百零五 = 105, 一千零五 = 1005) keeps the plain reading.
    if number and last_unit >= 100 \
            and len(text) >= 2 and text[-2] in _CN_UNITS:
        number = number * (last_unit // 10)
    return float(total + section + number) if seen else None


def _number_values(text, lang=None):
    """Multiset of numeric values: digits, Chinese numerals, number words.

    Comparing values (not merely "some number exists") is what catches
    六岁 -> "Are 8 ani" and invented numbers.  Spelled-out numbers count
    the same as digits, but only in `lang`'s own vocabulary: counting
    every language at once read Romanian chant "hai hai hai" as
    Vietnamese hai=2.  lang=None keeps the legacy merged vocabulary for
    direct callers; a lang with no word table (zh/ja/ko/th) counts
    digits + Chinese numerals only.  Sign is part of the value:
    -5 / âm năm / minus cinci / 负五 are -5, never 5.
    """
    from collections import Counter
    src = str(text or '')
    _words = (_WORD_NUMBERS if lang is None
              else _WORD_NUMBERS_BY_LANG.get(lang, {}))
    _half_words = (_HALF_WORDS if lang is None
                   else _HALF_WORDS_BY_LANG.get(lang, set()))
    # Mark an explicit negative sign with a private-use sentinel glued to
    # the number it negates, so every extraction path below (digits,
    # Chinese numerals, fractions, number words) can apply it by span.
    # Hyphen only when attached to a digit/Chinese numeral and not
    # preceded by a word char: "5-10" (range) and "2026-12-24" (date)
    # stay positive, dialogue dashes never negate a following word.
    _SIGN = '\ue001'
    src = re.sub(r'(?:零下|负|負)(?=[零〇一二两兩三四五六七八九十百千万萬亿億点點\d])',
                 _SIGN, src)
    src = re.sub(r'(?i)\b(?:âm|minus|negative|negativ|negativă|negativul)'
                 r'\s+(?=\d|[零〇一二两兩三四五六七八九十百千万萬亿億点點]|(?:'
                 + _ALL_NUMBER_WORDS_RE + r')\b)', _SIGN, src)
    src = re.sub(r'(?<![\w])[-−](?=\d|[零〇一二两兩三四五六七八九十百千万萬亿億点點])',
                 _SIGN, src)
    def _sign(pos):
        return -1.0 if pos > 0 and src[pos - 1] == _SIGN else 1.0
    # Vietnamese homographs that are not facts: năm nay (this year, not 5),
    # ba mẹ (parents, not 3), thứ hai (Monday, not 2).  Masking them stops
    # correct lines burning repair calls and being degraded by the repair.
    if lang in (None, 'vi'):
        src = re.sub(r'(?i)\bnăm\s+(nay|ngoái|trước|sau|kia|đó|ấy)\b', 'thời gian', src)
    # năm as the noun "year", not the digit 5: năm 2026, đầu/cuối/mỗi năm,
    # năm mới/học, and durations (ba năm = 3 years, mười năm = 10,
    # năm mươi năm = 50, 3 năm).  Without this the parser summed the
    # digit into the duration (ba năm -> 8) and correct translations
    # were flagged number_changed and sent to repair.  năm tuổi/người/
    # giờ/ngày and tháng năm (May) keep the digit reading.
        src = re.sub(r'(?i)\bnăm\s+(?=\d{4}\b)', 'thời gian ', src)
        src = re.sub(r'(?i)\b(đầu|cuối|giữa|mỗi|cả|quanh|hằng|hàng|suốt|trong|vào)\s+năm\b',
                     r'\1 thời gian', src)
        src = re.sub(r'(?i)\bnăm\s+(mới|học)\b', 'thời gian', src)
        src = re.sub(r'(?i)\b(không|một|mốt|hai|ba|bốn|năm|lăm|sáu|bảy|tám|chín|'
                     r'mười|mươi|trăm|nghìn|ngàn|triệu|tỷ|nửa|\d+)\s+năm\b'
                     r'(?!\s+(?:mươi|trăm|nghìn|ngàn|triệu|tỷ)\b)',
                     r'\1 thời gian', src)
        src = re.sub(r'(?i)\bba\s+(mẹ|bố|má|cha|mẹ chồng|mẹ vợ)\b', 'phụ huynh', src)
        src = re.sub(r'(?i)\bthứ\s+(hai|ba|tư|năm|sáu|bảy)\b', 'thứ', src)
        src = re.sub(r'(?i)\bmột\s+(khi|chút|ít|lúc|mình)\b', 'một ít', src)
    # Romanian mai = May only in a date (5 mai, luna mai); mai târziu =
    # later and mai mult = more are not the month, so handle it apart.
    if lang in (None, 'ro'):
        src = re.sub(r'(?i)(\d{1,2}\s+|luna\s+)mai\b', r'\g<1>5', src)
    _months_by_lang = {
        'ro': {'ianuarie':1,'februarie':2,'martie':3,'aprilie':4,'iunie':6,
               'iulie':7,'august':8,'septembrie':9,'octombrie':10,
               'noiembrie':11,'decembrie':12},
        'en': {'january':1,'february':2,'march':3,'april':4,'june':6,
               'july':7,'september':9,'october':10,'november':11,
               'december':12},
        'es': {'enero':1,'febrero':2,'marzo':3,'abril':4,'mayo':5,'junio':6,
               'julio':7,'agosto':8,'septiembre':9,'octubre':10,
               'noviembre':11,'diciembre':12},
        'pt': {'janeiro':1,'fevereiro':2,'março':3,'abril':4,'maio':5,
               'junho':6,'julho':7,'agosto':8,'setembro':9,'outubro':10,
               'novembro':11,'dezembro':12},
        'de': {'januar':1,'februar':2,'märz':3,'april':4,'mai':5,'juni':6,
               'juli':7,'august':8,'september':9,'oktober':10,'november':11,
               'dezember':12},
        'fr': {'janvier':1,'février':2,'mars':3,'avril':4,'mai':5,'juin':6,
               'juillet':7,'août':8,'septembre':9,'octobre':10,'novembre':11,
               'décembre':12},
        'id': {'januari':1,'februari':2,'maret':3,'april':4,'mei':5,'juni':6,
               'juli':7,'agustus':8,'september':9,'oktober':10,'november':11,
               'desember':12}}
    _months = ({k: v for _d in _months_by_lang.values() for k, v in _d.items()}
               if lang is None else _months_by_lang.get(lang, {}))
    if _months:
        src = re.sub(r'(?i)\b(' + '|'.join(map(re.escape, _months)) + r')\b',
                     lambda m: str(_months[m.group(1).casefold()]), src)
    # Percent phrases: the hundred in la sută / phần trăm / per cent is
    # the percent marker, not a second number fact (cincizeci la sută
    # = 50, not 50+100; một trăm phần trăm = 100, not 100+100).
    if lang in (None, 'ro'):
        src = re.sub(r'(?i)\bla\s+(sută|suta)\b', ' la sută', src)
        src = src.replace(' la sută', ' %')
    if lang in (None, 'vi'):
        src = re.sub(r'(?i)\bphần\s+trăm\b', '%', src)
    if lang in (None, 'en'):
        src = re.sub(r'(?i)\bper\s+cent\b', '%', src)
    # "o oră și jumătate" / "một giờ rưỡi" = 1.5: the article/one plus
    # a unit noun plus half is one quantity, not a bare 0.5.
    if lang in (None, 'ro'):
        src = re.sub(r'(?i)\b(?:o|un)\s+([^\W\d_]+)\s+și\s+jumătate\b',
                     r'1,5 \1', src)
    if lang in (None, 'vi'):
        src = re.sub(r'(?i)\bmột\s+([^\W\d_]+)\s+rưỡi\b', r'1,5 \1', src)
    if lang in (None, 'en'):
        src = re.sub(r'(?i)\bone\s+([^\W\d_]+)\s+and\s+a\s+half\b',
                     r'1.5 \1', src)
    # Space/apostrophe thousand separators (10 000, 1 500, 10'000) are
    # one number in ro/vi/en locale formatting, not 10 and 0.
    src = re.sub(r"(?<!\d)(\d{1,3}(?:[ \u00a0\u202f']\d{3})+)([.,]\d+)?(?!\d)",
                 lambda m: re.sub(r"[ \u00a0\u202f']", '', m.group(1))
                 + (m.group(2) or ''), src)
    if lang in (None, 'vi'):
        src = re.sub(r'(?i)\bmột\s+nửa\b', '0,5', src)
    if lang in (None, 'ro'):
        src = re.sub(r'(?i)\b(o|un)\s+(jumătate|jumatate)\b', '0,5', src)
    values = []
    # Chinese percent: 百分之六点五 = 6.5 (the % itself is checked apart).
    consumed = []
    # Year read digit by digit: 二零二六年 = 2026, not 6.  Fractions:
    # 三分之二 = 2/3 (denominator first).  Both consumed before the
    # generic numeral scan can misread their parts.
    for m in re.finditer(r'([零〇一二三四五六七八九]{4})年', src):
        values.append(float(int(''.join(str(_CN_DIGITS[ch])
                                         for ch in m.group(1)))))
        consumed.append(m.span(1))
    for m in re.finditer(r'([零〇一二两兩三四五六七八九十百千万萬亿億]+)分之'
                         r'([零〇一二两兩三四五六七八九十百千万萬亿億点點]+)', src):
        if any(a <= m.start() < b for a, b in consumed) or m.group(1) == '百':
            continue  # 百分之X is percent, handled below, not X/100 here
        den, num = _cn_number_value(m.group(1)), _cn_number_value(m.group(2))
        if den and num is not None:
            values.append(round(_sign(m.start()) * num / den, 4))
            consumed.append(m.span())
    for m in re.finditer(r'百分之([零〇一二两兩三四五六七八九十百千万萬亿億点點]+)', src):
        value = _cn_number_value(m.group(1))
        if value is not None:
            values.append(round(_sign(m.start()) * value, 4))
            consumed.append(m.span())
    # Chinese numerals only where they carry a fact: a unit/measure/age/
    # money/time follows, an ordinal 第 precedes, or the run itself has a
    # place unit/decimal.  一下/一起/一个/一点 are grammar, not numbers.
    for m in re.finditer(r'[零〇一二两兩三四五六七八九十百千万萬亿億点點]+', src):
        if any(a <= m.start() < b for a, b in consumed):
            continue
        run, after = m.group(0), src[m.end():m.end() + 1]
        before = src[m.start() - 1:m.start()]
        if run == '一' and after in '个個下起点儿些样樣边邊':
            continue
        factual = (before in ('第', _SIGN)
                   or after in '岁歲年个月個月日号號天小时時分钟分鐘秒元块塊钱錢'
                   '人次倍公里米厘米斤公斤克升毫升楼樓层層%％' or
                   any(ch in run for ch in '十百千万萬亿億点點') or
                   (len(run) >= 2 and after in '，。！？!?；;：:、 '))
        if not factual:
            continue
        value = _cn_number_value(run)
        if value is None:
            continue
        if after == '半' or src[m.end() + 1:m.end() + 2] == '半':
            value += 0.5  # 六岁半 / 三个半小时: 半 belongs to the value
        values.append(round(_sign(m.start()) * value, 4))
    # 一个半小时 = 1.5h: numeral + 个 + 半 is one quantity; the generic
    # scan skips 一 before 个 and the standalone-半 rule excludes 个.
    for m in re.finditer(r'(一)[个個]半', src):
        if any(a <= m.start() < b for a, b in consumed):
            continue
        _v = _cn_number_value(m.group(1))
        if _v is not None:
            values.append(round(_sign(m.start()) * (_v + 0.5), 4))
            consumed.append(m.span())
    # Standalone 半 before a time unit is a fact (半小时 = 0.5h); 半夜 is not.
    for _m in re.finditer(r'(?<![零〇一二两兩三四五六七八九十百千万萬亿億0-9个個])半(?=小时|小時|天|年|个月|個月)', src):
        values.append(_sign(_m.start()) * 0.5)
    # Written fractions: 2/3, două treimi, trei sferturi, một nửa handled
    # by the half-word logic below.  Consumed so parts are not recounted.
    if lang in (None, 'vi'):
        for m in re.finditer(r'(?i)\b([^\W\d_]+|\d+)\s+phần\s+([^\W\d_]+|\d+)\b', src):
            _vi = _WORD_NUMBERS_BY_LANG['vi']
            _n = float(m.group(1)) if m.group(1).isdigit() else _vi.get(m.group(1).casefold())
            _d = float(m.group(2)) if m.group(2).isdigit() else _vi.get(m.group(2).casefold())
            if _n and _d:
                values.append(round(_sign(m.start()) * _n / _d, 4))
                consumed.append(m.span())
    _den_by_lang = {'ro': {'treimi': 3, 'sferturi': 4, 'cincimi': 5,
                           'șesimi': 6, 'sesimi': 6, 'șeptimi': 7,
                           'septimi': 7, 'optimi': 8, 'noimi': 9,
                           'zecimi': 10},
                    'en': {'thirds': 3, 'quarters': 4}}
    _den_words = ({k: v for _d in _den_by_lang.values() for k, v in _d.items()}
                  if lang is None else _den_by_lang.get(lang, {}))
    for m in re.finditer(r'(\d+)\s*/\s*(\d+)', src):
        _a, _b = int(m.group(1)), int(m.group(2))
        # 23/12 and 12/23 are dates, not fractions: both parts are facts.
        if (_a <= 31 and _b <= 12 and _a > 12) or (_a <= 12 and 12 < _b <= 31) \
                or re.search(r'(?i)(ngày|tháng)\s*$', src[:m.start()]):
            values.extend([float(_a), float(_b)]); consumed.append(m.span()); continue
        if int(m.group(2)):
            values.append(round(_sign(m.start()) * int(m.group(1))
                                / int(m.group(2)), 4))
            consumed.append(m.span())
    if _den_words:
        for m in re.finditer(r'\b([^\W\d_]+)\s+(' + '|'.join(_den_words) + r')\b',
                             src.casefold(), flags=re.UNICODE):
            num = _words.get(m.group(1))
            if num:
                values.append(round(_sign(m.start()) * num
                                    / _den_words[m.group(2)], 4))
                consumed.append(m.span())
    # Arabic digits, Romanian/Vietnamese decimal comma and thousand dots.
    for m in re.finditer(r'\d+(?:[.,]\d+)*', src):
        if any(a <= m.start() < b for a, b in consumed):
            continue
        raw = m.group(0)
        try:
            if re.fullmatch(r'\d{1,3}(?:[.,]\d{3})+', raw):
                value = float(re.sub(r'[.,]', '', raw))
            else:
                value = float(raw.replace(',', '.'))
        except ValueError:
            continue
        values.append(round(_sign(m.start()) * value, 4))
    # Number words with simple compounds (douăzeci și unu, hai mươi mốt,
    # twenty-one, două sute).  Connectors only join number words.
    _word_src = list(src.casefold())
    for a, b in consumed:
        for i in range(max(0, a), min(len(_word_src), b)):
            _word_src[i] = ' '
    _word_text = ''.join(_word_src).replace(_SIGN, ' zznegsignzz ')
    tokens = re.findall(r"[^\W\d_]+(?:-[^\W\d_]+)?", _word_text, flags=re.UNICODE)
    flat = []
    for tok in tokens:
        flat.extend(tok.split('-'))
    # Chant/stutter: the same number word 3+ times in a row ("hai hai
    # hai", "trei trei trei") is vocalisation, not a summed quantity.
    # Collapsing on both sides keeps a faithful chant number-neutral;
    # a genuine count repeated in source and target collapses equally.
    _collapsed, _i = [], 0
    while _i < len(flat):
        _j = _i
        while _j < len(flat) and flat[_j] == flat[_i]:
            _j += 1
        if _j - _i >= 3 and flat[_i] in _words:
            _collapsed.append('zzchantzz')
        else:
            _collapsed.extend(flat[_i:_j])
        _i = _j
    flat = _collapsed
    _connectors = {'ro': {'și', 'si', 'de'}, 'vi': {'và', 'lẻ', 'linh'},
                   'en': {'and'}, 'es': {'y'}, 'pt': {'e'}, 'de': {'und'},
                   'fr': {'et'}, 'id': {'dan'}}
    _connectors = (set().union(*_connectors.values()) if lang is None
                   else _connectors.get(lang, set()))
    total = current = 0.0
    in_number = False
    half = False
    half_negative = False
    pending_negative = False
    last_digit = None  # unit digit just added, for the mươi tens fix
    def flush():
        nonlocal total, current, in_number, last_digit, pending_negative
        if in_number:
            _v = total + current
            values.append(round(-_v if pending_negative else _v, 4))
        total = current = 0.0; in_number = False; last_digit = None
        pending_negative = False
    for _pos, tok in enumerate(flat):
        if tok == 'zznegsignzz':
            flush(); pending_negative = True; continue
        if tok in _half_words or (tok == 'rưỡi' and lang in (None, 'vi')):
            if pending_negative and not in_number:
                half_negative = True
            half = True; flush(); continue
        if tok in _connectors and in_number and _pos + 1 < len(flat) \
                and flat[_pos + 1] in _words:
            # một nghìn không trăm lẻ năm = 1005; două sute de mii =
            # 200000.  The lookahead keeps a plain preposition ("trei
            # de oameni" is not a compound) from gluing two facts.
            continue
        if tok not in _words:
            flush(); continue
        value = _words[tok]
        if tok == 'mươi' and last_digit:
            # hai mươi = 20, bốn trăm năm mươi = 450: the digit before
            # mươi is tens, not units (parser used to give 215/421).
            current += last_digit * 9
            last_digit = None
        elif value >= 100:
            if current == 0 and in_number:
                pass  # không trăm = 0 hundreds, not an implicit 100
            else:
                current = max(current, 1) * value
            if value >= 1000:
                total += current; current = 0
            last_digit = None
        else:
            current += value
            last_digit = value if 0 < value < 10 else None
        in_number = True
    flush()
    if half:
        integers = [i for i, v in enumerate(values) if float(v).is_integer()]
        if integers:
            _last = values[integers[-1]]
            values[integers[-1]] = round(
                _last - 0.5 if _last < 0 else _last + 0.5, 4)
        else:
            values.append(-0.5 if half_negative else 0.5)
    return Counter(values)


def _must_keep_terms(text):
    """Latin proper names / brands / codes that must survive verbatim."""
    src = str(text or '')
    patterns = (
        # (?<![-\w]): "Jean-Luc Qiu Shui" must not yield "Luc Qiu Shui".
        r'(?<![-\w])[A-ZĂÂÎȘȚ][a-zăâîșț]+(?: [A-ZĂÂÎȘȚ][a-zăâîșț]+)+\b',
        r'\b[A-ZĂÂÎȘȚ][a-zăâîșț]+(?:-[A-ZĂÂÎȘȚ][a-zăâîșț]+)+\b',  # Jean-Luc
        r'\b(?:[A-Z][a-z]+|[a-z]+)[A-Z][A-Za-z]*\b',                 # iPhone, DeepSeek
        r'\b[A-Z]{2,}(?:-[A-Z0-9]{1,})*\b',                          # acronyms
        # Model codes only when the tail carries a digit or is a lone
        # letter (iPhone 15, Galaxy S24, Model X): "Shui NASA" is a
        # name next to an acronym, not one must-keep phrase.
        r'\b[A-Za-z]+(?:[- ][A-Z]?\d[A-Za-z0-9]*|[- ][A-Z])\b',
        r'\b[A-Za-z]+\d+(?:[-.][A-Za-z0-9]+)*\b',                    # RTX3050, X2
    )
    found = []
    for pattern in patterns:
        for m in re.finditer(pattern, src):
            term = m.group(0).strip()
            if len(term) >= 3:
                found.append((m.span(), term))
    # Longest span wins; overlapping sub-terms (iPhone inside
    # "iPhone 15") are dropped so one rename is one issue, and a
    # faithful rendering is not failed for a phrase nobody said.
    terms, kept_spans = [], []
    for span, term in sorted(found, key=lambda x: -(x[0][1] - x[0][0])):
        if any(span[0] < b and a < span[1] for a, b in kept_spans):
            continue
        if term.casefold() in {t.casefold() for t in terms}:
            continue
        kept_spans.append(span); terms.append(term)
    return terms


def _is_strong_must_keep(term):
    """Terms whose loss/rename is a release-gating fact change.

    Multi-word names (Qiu Shui), digit-bearing codes (RTX3050,
    iPhone 15) and CamelCase brands (iPhone, DeepSeek) must survive
    verbatim.  A bare acronym stays repair-only: acronyms legitimately
    localise (UN -> ONU) and gating them failed correct jobs.  A single
    capitalised word is likewise repair-only (sentence-initial grammar
    words and localised spellings are too common to gate on).
    """
    term = str(term or '').strip()
    if not term:
        return False
    if any(ch.isdigit() for ch in term):
        return True
    if re.search(r'[a-zăâîșț][A-ZĂÂÎȘȚ]', term):
        return True  # CamelCase
    words = term.split()
    if len(words) >= 2 and not all(w.isupper() for w in words):
        return True  # multi-word name, not an acronym phrase
    if '-' in term and re.search(r'-[A-ZĂÂÎȘȚ]', term):
        return True  # Jean-Luc
    return False


# Issue labels that must FAIL the job (after repair attempts) instead of
# completing with wrong subtitle+voice.  name_or_brand_changed is only
# emitted as hard for strong terms (see _is_strong_must_keep), and
# possible_dropped_content only as hard for long sources truncated
# below 0.35x, so gating both no longer blocks legit localisation or
# concise-but-complete lines.  Shared by pipeline.translate() and the
# jobs-layer cached-translation check so the two gates cannot drift.
_TRANSLATION_GATE_ISSUES = frozenset({
    'empty', 'source_text_left', 'provider_artifact', 'repetition',
    'number_changed', 'percent_dropped', 'negation_changed',
    'name_or_brand_changed', 'question_changed',
    'possible_dropped_content', 'duplicate_of_other_line',
    'wrong_language'})


def _translation_glossary(segs):
    """One spelling per name/brand for the whole video, all batches.

    Multi-word/CamelCase/acronym/code terms always qualify; a single
    capitalised word qualifies when it recurs or appears mid-sentence, so
    sentence-initial grammar words do not become fake glossary entries.
    """
    from collections import Counter
    counts = Counter()
    mid_sentence = Counter()
    strong = set()
    for seg in segs or []:
        text = str(seg.get('text') or '')
        for term in _must_keep_terms(text):
            counts[term] += 1; strong.add(term)
        kept_spans = [m.span() for term in _must_keep_terms(text)
                      for m in re.finditer(re.escape(term), text)]
        for m in re.finditer(r'\b[A-ZĂÂÎȘȚ][a-zăâîșț]{2,}\b', text):
            before = text[:m.start()].rstrip()
            if any(a <= m.start() < b for a, b in kept_spans):
                continue  # already counted as part of a multi-word name
            counts[m.group(0)] += 1
            if before and before[-1] not in '.!?。！？':
                mid_sentence[m.group(0)] += 1
    terms = [t for t, n in counts.items()
             if t in strong or (n >= 2 and mid_sentence[t] >= 1)]
    return sorted(terms, key=lambda t: (-counts[t], t))[:60]


_NEGATION_IDIOMS = ('不过', '不但', '不管', '不错', '不仅', '非常', '非要',
                    '未来', '未必', '别人', '别墅', '无聊', '无论', '无所谓',
                    '没关系', '没事', '莫名')


def _negation_present(text):
    src = str(text or '')
    # Chinese: 不过/不但/不管/不错 are not negation of the main clause.
    zh = re.sub('|'.join(_NEGATION_IDIOMS), '', src)
    if re.search(r'[不没沒别別无無未勿莫非]', zh):
        return True
    # không as digit zero in compounds (không trăm lẻ năm = 1005,
    # không giờ = 0 o'clock) is not negation.
    src = re.sub(r'(?i)\bkhông\s+(trăm|mươi|mười|nghìn|ngàn|triệu|tỷ|giờ|phút)\b',
                 'số', src)
    low = ' ' + src.casefold() + ' '
    return bool(re.search(
        r"\b(nu|nici|fără|fara|niciodată|niciodata|nimeni|nimic|n-am|n-ai|"
        r"n-are|n-a|nu-i|không|chẳng|chưa|đừng|chớ|not|no|never|without|"
        r"n't|don't|doesn't|didn't|can't|cannot|won't)\b", low))


# Language-ID evidence for translated lines. A provider answering in the
# wrong language (Vietnamese/English/Spanish for a Romanian job) used to
# pass every fidelity check -- numbers/negation can match while the
# subtitle+voice are simply not the requested language, a textbook
# fake-COMPLETED. The check is positive-evidence only: a line is flagged
# when another supported language scores strongly and the target does
# not, never merely for lacking target diacritics (ASCII Romanian and
# short lines like "Da."/"Bine." must not burn repairs or fail jobs).
_LANG_STOPWORDS = {
    'vi': 'tôi bạn chúng không đã đang sẽ của và là có này đó rồi với cho '
          'người đi đến trong một các những được rất cũng nhưng vì nên khi '
          'nếu thì mà ở về lên xuống vào lại còn chỉ hơn sau trước bây giờ '
          'cô ấy anh chị em mở cửa nhà bước rồi không nói gì biết muốn '
          'xin chào cảm ơn tạm biệt hôm nay ngày mai đây kia đâu sao thế '
          'nào vậy chứ nhé ơi đừng hãy phải cần làm ăn uống ngủ ngồi đứng '
          'chạy nhìn nghe thấy nghĩ tưởng nhớ quên yêu ghét sợ vui buồn',
    'en': "the and you i he she we they is are was were have has had do "
          "does did not what where when why how this that with for from "
          "but if then than too very can could would should will my your "
          "his her our their me him them us it its at on to of an be been "
          "am don't can't won't didn't isn't let's know want said tell "
          "thank please yes hello goodbye now here there come goes going "
          "open opened door house home inside outside look see hear",
    'es': 'el los las una unos unas y es está están yo tú él ella nosotros '
          'ellos mi tu su con por para pero como cuando donde porque muy '
          'más también sí gracias hola en al del lo le les se me te nos '
          'abrió puerta entró casa quiero quieres tiene tienen voy vas va '
          'vamos ahora aquí allí bien mal hoy mañana ayer siempre nunca',
    'pt': 'o os as um uma eu você ele ela nós eles não está estão com por '
          'para mas como quando onde porque muito também obrigado em ao '
          'do da dos das no na nos nas se me te lhe abriu porta entrou '
          'casa quero quer tem têm vou vai vamos agora aqui ali bem mal '
          'hoje amanhã ontem sempre nunca sim olá',
    'de': 'der die das und ist sind war ich du er sie wir ihr nicht ein '
          'eine einen einem mit von zu den dem des sich auf für im am '
          'auch aber wenn als nach bei noch nur schon sehr wie was wo '
          'warum mein dein sein ihre uns euch mich dich ihm ihnen geht '
          'gehen kommt öffnete tür haus jetzt hier dort gut heute morgen',
    'fr': 'le les des une je tu il elle nous vous ils elles est sont était '
          'et du au aux dans sur avec pour pas ne que qui quoi où quand '
          'comment pourquoi très aussi mais comme chez mon ma mes ton ta '
          'tes son sa ses notre votre leur merci bonjour ouvert porte '
          'entrée maison veux veut ont maintenant ici là bien aujourd',
    'id': 'yang dan di ke dari ini itu saya aku kamu dia kami kita mereka '
          'tidak ada akan sudah dengan untuk pada adalah juga atau tapi '
          'karena ketika sangat rumah pintu masuk dalam membuka buka '
          'ingin mau bisa harus sekarang sini sana baik hari besok '
          'kemarin selalu tidak pernah terima kasih halo',
    'ro': 'și nu este sunt era eu tu el ea noi voi ei ele meu mea mei '
          'mele tău lui nostru noastră cu de la în pe pentru dar că dacă '
          'când unde cum foarte mai mult acasă ușa deschis intrat casă '
          'bine da mulțumesc salut ce cine care acest aceasta acela acum '
          'atunci aici acolo înainte după între fără despre prin spre '
          'lângă vreau vrei vrea avem aveți au fost fi fost ne vă îți '
          'îmi spune spus vine pleacă merge merg deschide închide',
}
_LANG_STOPWORDS = {k: set(v.split()) for k, v in _LANG_STOPWORDS.items()}
# Ambiguous tokens count for every language that uses them; the margin
# rule below decides, so shared words cannot convict on their own.
for _tok, _langs in (('a', 'en es pt ro fr id'), ('la', 'ro es fr'),
                     ('in', 'en ro'), ('si', 'ro es pt'), ('are', 'en ro'),
                     ('casa', 'ro es pt id'), ('de', 'ro es pt fr'),
                     ('en', 'es fr'), ('se', 'ro es pt fr'),
                     ('este', 'ro es pt'), ('eu', 'ro pt'),
                     ('el', 'ro es'), ('ea', 'ro'), ('da', 'ro pt')):
    for _l in _langs.split():
        _LANG_STOPWORDS.setdefault(_l, set()).add(_tok)
# Diacritic signatures: (chars, weight per occurrence capped at 3).
_LANG_SIGNATURES = {
    'vi': 'đơưấầẩẫậắằẳẵặếềểễệốồổỗộớờởỡợứừửữựịọụỵảẻỉủỷạẹìòùỳ',
    'ro': 'șțşţ',
    'de': 'ßäöü',
    'es': 'ñ¡¿',
    'pt': 'ãõ',
    'fr': 'çèêëîïùûÿœ',
}


def _language_scores(text):
    """Stopword+signature evidence per supported Latin-script language."""
    words = re.findall(r"[^\W\d_]+(?:'[^\W\d_]+)?",
                       str(text or '').casefold(), flags=re.UNICODE)
    scores = {}
    for lang, stops in _LANG_STOPWORDS.items():
        seen = {}
        for w in words:
            if w in stops:
                seen[w] = min(2, seen.get(w, 0) + 1)
        scores[lang] = float(sum(seen.values()))
    low = str(text or '').casefold()
    for lang, chars in _LANG_SIGNATURES.items():
        hits = sum(low.count(ch) for ch in chars)
        if hits:
            scores[lang] = scores.get(lang, 0.0) + min(3.0, float(hits))
    return scores, words


def _wrong_language(text, target_code):
    """True only on positive evidence the line is not target_code.

    Script targets (ja/ko/th) require their script to dominate; Latin
    targets reject a material share of non-Latin script. Latin-vs-Latin
    needs >=3 evidence points for another language beating the target
    by >=2, so names, numbers and 1-2 word lines never flag.
    """
    text = str(text or '')
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return False
    def _share(pattern):
        return sum(1 for ch in letters if re.match(pattern, ch)) / len(letters)
    if target_code == 'ja':
        return _share(r'[぀-ヿ㐀-鿿]') < 0.5
    if target_code == 'ko':
        return _share(r'[가-힯]') < 0.5
    if target_code == 'th':
        return _share(r'[฀-๿]') < 0.5
    # Latin incl. Extended Additional (Vietnamese ạ/ệ/ố are U+1EA0-1EF9).
    non_latin = [ch for ch in letters
                 if not re.match(r'[A-Za-zÀ-ɏḀ-ỿ]', ch)]
    if len(non_latin) >= 2 and len(non_latin) > 0.2 * len(letters):
        return True
    # Proper names and quoted titles carry foreign diacritics/stopwords
    # without making the line foreign: "Đức Anh a venit." is Romanian
    # with a Vietnamese name, not a Vietnamese line.  Drop quoted spans
    # and capitalised non-initial tokens before scoring; a genuinely
    # wrong-language line keeps its lowercase stopwords and still flags.
    _scored = re.sub(r'["“”«»][^"“”«»]*["“”«»]', ' ', text)
    _tokens = list(re.finditer(r"[^\W\d_]+(?:'[^\W\d_]+)?", _scored,
                               flags=re.UNICODE))
    _kept = []
    for _idx, _m in enumerate(_tokens):
        _tok = _m.group(0)
        _before = _scored[:_m.start()].rstrip()
        _initial = _idx == 0 or _before[-1:] in '.!?…:;'
        if not _initial and (_tok[:1].isupper() or _tok.isupper()):
            continue
        _kept.append(_tok)
    scores, words = _language_scores(' '.join(_kept))
    if len(words) < 3 or target_code not in scores:
        return False
    target = scores.get(target_code, 0.0)
    best_other = max((s for l, s in scores.items() if l != target_code),
                     default=0.0)
    return best_other >= 3.0 and best_other >= target + 2.0


def _wrong_language_aggregate(texts, target_code):
    """Systematic wrong language across lines (short lines included).

    Per-line evidence needs >=3 words; a provider answering every short
    line in English ("Thank you", "I know", "Come here") slips each
    line yet is plainly not the requested language in aggregate.
    Returns (lang, other_score, target_score) or None.
    """
    texts = [str(t or '') for t in texts if str(t or '').strip()]
    if len(texts) < 3 or target_code not in _LANG_STOPWORDS:
        return None
    totals = {}
    for text in texts:
        scores, _words = _language_scores(text)
        for lang, score in scores.items():
            totals[lang] = totals.get(lang, 0.0) + score
    target = totals.get(target_code, 0.0)
    others = [(s, l) for l, s in totals.items() if l != target_code]
    if not others:
        return None
    best, lang = max(others)
    if best >= 6.0 and best >= 2.0 * target + 4.0:
        return lang, best, target
    return None


def _transcript_wrong_language(segs, target_code):
    """True when a transcript plainly is not target_code.

    jobs skips translation when ASR's detected language equals the
    target; a mis-detected transcript (Spanish speech detected as
    Portuguese) then shipped untranslated subtitle+voice in the
    wrong language. Per-line positive evidence on a clear majority
    (or the aggregate verdict) revokes the skip and the lines go
    through translation instead. Legit target text does not flag:
    _wrong_language needs another language to beat the target.
    """
    texts = [str(s.get('text') or '') for s in (segs or [])
             if re.search(r'[^\W_]', str(s.get('text') or ''), re.UNICODE)]
    if len(texts) < 3:
        return False
    if _wrong_language_aggregate(texts, target_code):
        return True
    flagged = sum(1 for t in texts if _wrong_language(t, target_code))
    return flagged >= 3 and flagged >= 0.7 * len(texts)


def _source_number_lang(text):
    """Language whose number words to count in a source line.

    CJK sources count digits/Chinese numerals only ('zh').  Otherwise
    stopword/diacritic evidence plus distinctive number-word tokens
    vote among the supported Latin languages; a lone distinctive token
    ("five people", "cinci oameni") still decides, because that token
    is exactly the fact being checked.  No evidence -> 'zh' (digits
    only), never the merged vocabulary that read Romanian "hai" as
    Vietnamese 2.
    """
    text = str(text or '')
    cjk = sum(1 for ch in text if '\u3400' <= ch <= '\u9fff')
    latin = sum(1 for ch in text if ch.isalpha() and ord(ch) < 0x250)
    if cjk >= 2 and cjk >= latin:
        return 'zh'
    scores, words = _language_scores(text)
    totals = {}
    for lang, table in _WORD_NUMBERS_BY_LANG.items():
        # A token votes when every language using it agrees on the
        # value (cinco = 5 in es and pt alike); counting it for both
        # is harmless because either winner parses the same fact.
        distinctive = {tok for tok, val in table.items()
                       if all(t[tok] == val for t in
                              _WORD_NUMBERS_BY_LANG.values() if tok in t)}
        votes = len({w for w in words if w in distinctive})
        totals[lang] = scores.get(lang, 0.0) + 2.0 * votes
    if totals:
        best_lang, best = max(totals.items(), key=lambda kv: kv[1])
        if best >= 2.0:
            return best_lang
    return 'zh'


def _translation_issues(source, translated, target_code='ro'):
    """(hard, soft) issue labels for one translated line.

    Hard = a fact changed (number/name/negation/question) or the line is
    unusable; it always earns a targeted repair.  Soft = length/style
    drift; repaired only within a cap so a provider quirk cannot stall
    the job.  Neither ever rejects the whole batch.
    """
    text = _clean_translation_text(translated)
    src = str(source.get('text') or '')
    hard, soft = [], []
    if not text or (sum(ch.isalpha() for ch in text) < 2
                    and not any(ch.isdigit() for ch in text)):
        return ['empty'], []
    seconds = max(0.2, float(source.get('end', 0)) - float(source.get('start', 0)))
    limit = max(24, min(90, int(seconds * 15)))
    if len(text) > limit * 1.35 + 10:
        soft.append('too_long_for_slot')
    # Numbers: exact value multiset, both directions (changed, dropped
    # and invented numbers are all major mistranslations).
    want = _number_values(src, _source_number_lang(src))
    have = _number_values(text, target_code)
    if want != have:
        # A lone spelled "một/one" is often just an article; do not burn a
        # repair on it when the source carried no number at all.
        extra = have - want
        missing = want - have
        # Lone spelled "một" often renders as Romanian article o/un (not
        # counted as a number word), so dropping it is not a fact change.
        if not ((not want and sum(extra.values()) == 1 and list(extra) == [1.0])
                or (not have and sum(missing.values()) == 1 and list(missing) == [1.0])):
            hard.append('number_changed')
    if re.search(r'百分|%|％', src) and not re.search(
            r'(?i)%|\b(procent|percent|phần trăm|la sută|la suta)\b', text):
        hard.append('percent_dropped')
    _missing_terms = [t for t in _must_keep_terms(src)
                      if t.casefold() not in text.casefold()]
    if any(_is_strong_must_keep(t) for t in _missing_terms):
        # Renamed protagonist / dropped brand code: gating (see
        # _TRANSLATION_GATE_ISSUES), not repair-and-ship-anyway.
        hard.append('name_or_brand_changed')
    elif _missing_terms:
        # Bare acronym / single capitalised word: may be legit
        # localisation, so repair-hint only, never a job failure.
        soft.append('name_or_brand_changed')
    # Idioms like 未必/无所谓/没关系/不错 carry no main-clause negation in
    # Chinese, yet their natural Romanian rendering uses "nu"
    # ("Nu neapărat", "Nu contează", "Nu e nimic", "Nu e rău").
    # Flagging that burned repairs and could degrade a correct line, so
    # when the only negation-like token is such an idiom, either target
    # form is accepted; a real negation elsewhere still must survive.
    _idiom_only = (any(i in src for i in _NEGATION_IDIOMS)
                   and not _negation_present(src))
    if not _idiom_only and _negation_present(src) != _negation_present(text):
        hard.append('negation_changed')
    if ('?' in src or '？' in src or '吗' in src or '嗎' in src) and '?' not in text:
        hard.append('question_changed')
    elif re.search(r'为什么|怎么|什么|谁|哪里|多少|几岁|是不是|有没有|能不能|要不要', src) \
            and '?' not in text:
        soft.append('question_mark_missing')
    if '?' in text and not re.search(r'[?？吗嗎]|为什么|怎么|什么|谁|哪里|多少|几岁|是不是|有没有|能不能|要不要', src):
        soft.append('question_added')
    if ('!' in src or '！' in src) and '!' not in text:
        soft.append('exclamation_dropped')
    if re.search(r'[\u3400-\u9fff]', src) and re.search(r'[\u3400-\u9fff]', text):
        hard.append('source_text_left')
    # Wrong target language is unusable even when every fact survives:
    # subtitle+voice in Vietnamese/English for a Romanian job is a
    # missing requested feature, not a completed translation.
    if _wrong_language(text, target_code):
        hard.append('wrong_language')
    if text.casefold() == src.strip().casefold() and len(text) > 3:
        soft.append('untranslated')
    # A token that is in the source dialogue is content, not provider
    # leakage: "nói về JSON" -> "despre JSON" is a correct line.
    # Exemption is per matched token, so a JSON blob around legit
    # dialogue still flags on its braces.
    _src_low = src.casefold()
    _artifact = False
    for _m in re.finditer(
            r'(?i)\b(json|translation|translated text|here is|as an ai)\b'
            r'|[{}\[\]]', text):
        if _m.group(0).casefold() not in _src_low:
            _artifact = True
            break
    if _artifact:
        hard.append('provider_artifact')
    # Provider refusal/error text must never become subtitle/voice.
    # Apology dialogue is exempt: source xin lỗi -> îmi pare rău is real.
    for _m in re.finditer(
            r'(?i)\b(xin lỗi|tôi không thể|không thể dịch|'
            r"i (?:cannot|can't|am unable)|unable to translate|"
            r'rate limit|quota exceeded|invalid api key)\b', text):
        if _m.group(0).casefold() not in _src_low:
            if 'provider_artifact' not in hard:
                hard.append('provider_artifact')
            break
    def _repetitive(_t):
        _w = [w.casefold() for w in
              re.findall(r'[^\W\d_]+', _t, flags=re.UNICODE)]
        if len(_w) < 6:
            return False
        from collections import Counter
        _most = Counter(_w).most_common(1)[0][1]
        _bigrams = list(zip(_w, _w[1:]))
        return (_most / len(_w) > 0.45
                or (_bigrams
                    and Counter(_bigrams).most_common(1)[0][1] >= 3))
    # Legit chant/laughter in the source ("hai hai hai...") faithfully
    # rendered is not a provider loop; only flag repetition the source
    # does not already contain.
    if _repetitive(text) and not _repetitive(src):
        hard.append('repetition')
    src_units, dst_units = _text_units(src), _text_units(text)
    if src_units >= 12 and dst_units > src_units * 2.6:
        soft.append('possible_added_content')
    if src_units >= 30 and dst_units < src_units * 0.35:
        # Long source summarised to under a third: summary-style
        # truncation is a missing-content failure, not style drift.
        # The 30-unit floor keeps short lines (where a terse rendering
        # is legitimately <0.35x) out of the hard gate.
        hard.append('possible_dropped_content')
    elif src_units >= 20 and dst_units < src_units * 0.35:
        soft.append('possible_dropped_content')
    return hard, soft


def _translation_issue_score(source, translated, target_code='ro'):
    """0=good; higher=worse.  Hard fact errors outweigh style drift."""
    hard, soft = _translation_issues(source, translated, target_code)
    if 'empty' in hard:
        return 99.0
    score = 0.0
    for issue in hard:
        score += 4.0 if issue in ('provider_artifact', 'repetition',
                                  'source_text_left',
                                  'wrong_language') else 3.0
    score += 1.0 * len(soft)
    if 'too_long_for_slot' in soft:
        text = _clean_translation_text(translated)
        seconds = max(0.2, float(source.get('end', 0)) - float(source.get('start', 0)))
        limit = max(24, min(90, int(seconds * 15)))
        score += min(2.0, (len(text) - limit) / max(20.0, limit))
    return score


_PROVIDER_KEY_ENVS = {
    'anthropic': 'ANTHROPIC_API_KEY', 'gemini': 'GEMINI_API_KEY',
    'openai': 'OPENAI_API_KEY', 'deepseek': 'DEEPSEEK_API_KEY',
    'openrouter': 'OPENROUTER_API_KEY', 'custom': 'CUSTOM_API_KEY',
}
_PROVIDER_LABELS = {
    'anthropic': 'Anthropic', 'gemini': 'Google Gemini',
    'openai': 'OpenAI', 'deepseek': 'DeepSeek',
    'openrouter': 'OpenRouter', 'custom': 'Custom',
}


def _partial_cache_covers(segs, target_code, partial_cache, provider):
    if not partial_cache:
        return False
    env = {k: os.environ.get(k, '') for k in (
        'TRANSLATE_PROVIDER', 'CLAUDE_MODEL', 'GEMINI_MODEL',
        'OPENAI_MODEL', 'DEEPSEEK_MODEL', 'OPENROUTER_MODEL',
        'CUSTOM_MODEL', 'CUSTOM_BASE_URL')}
    env['TRANSLATE_PROVIDER'] = provider
    key = hashlib.sha256(json.dumps(
        {'lang': target_code, 'v': 'langid-v1',
         'env': [env[k] for k in (
             'TRANSLATE_PROVIDER', 'CLAUDE_MODEL', 'GEMINI_MODEL',
             'OPENAI_MODEL', 'DEEPSEEK_MODEL', 'OPENROUTER_MODEL',
             'CUSTOM_MODEL', 'CUSTOM_BASE_URL')]},
        sort_keys=True).encode('utf-8')).hexdigest()
    try:
        data = json.loads(open(partial_cache, encoding='utf-8').read()) or {}
    except Exception:
        return False
    lines = data.get('lines') if isinstance(data, dict) else None
    return bool(isinstance(lines, dict) and data.get('_key') == key
                and all(str(lines.get(seg['text']) or '').strip()
                        for seg in segs))


def _probe_translation_provider(segs, target_code, log, partial_cache=None):
    primary = os.environ.get('TRANSLATE_PROVIDER', 'anthropic')
    if primary not in _PROVIDER_KEY_ENVS:
        primary = 'anthropic'
    candidates = [primary] + [
        name for name in ('gemini', 'openai', 'openrouter', 'anthropic',
                          'custom', 'deepseek')
        if name != primary and os.environ.get(_PROVIDER_KEY_ENVS[name], '').strip()
        and (name != 'custom' or (
            os.environ.get('CUSTOM_BASE_URL', '').strip()
            and os.environ.get('CUSTOM_MODEL', '').strip()))]
    for candidate in candidates:
        if _partial_cache_covers(segs, target_code, partial_cache, candidate):
            return candidate
    if len(segs) <= 12 or os.environ.get('VDT_TRANSLATE_PROBE', '1') == '0':
        return primary
    timeout = _env_float('VDT_TRANSLATE_PROBE_TIMEOUT', 20, 5, 60)
    old_attempts = os.environ.get('PROVIDER_RETRY_ATTEMPTS')
    errors = []
    try:
        _last_candidate = None
        for round_index in range(4):
            errors = []
            for index, candidate in enumerate(candidates):
                os.environ['TRANSLATE_PROVIDER'] = candidate
                if candidate != _last_candidate:
                    _reset_provider_circuit()
                    _last_candidate = candidate
                os.environ['PROVIDER_RETRY_ATTEMPTS'] = (
                    '3' if index == 0 else '1')
                try:
                    out = provider_generate(
                        f'Bạn là biên dịch phụ đề. Dịch lines sang '
                        f'{LANG_NAMES[target_code]} và chỉ trả mảng JSON '
                        '[{"i":0,"t":"bản dịch"}].',
                        json.dumps({'probe': True, 'glossary': [], 'context_before': [],
                                'lines': [{'i': 0, 'sec': 1.0,
                                           'max_chars': 60,
                                           't': str(segs[0]['text'])[:160],
                                           'numbers': [], 'must_keep': []}],
                                'context_after': []}, ensure_ascii=False),
                        max_tokens=160, timeout=timeout)
                    if not str(out or '').strip():
                        raise RuntimeError(
                            'Nhà cung cấp trả nội dung rỗng (HTTP 503).')
                except Exception as exc:
                    if isinstance(exc, CancelledError):
                        raise
                    errors.append(f"{_PROVIDER_LABELS[candidate]}: {exc}")
                    continue
                if candidate != primary and log:
                    log(f'{_PROVIDER_LABELS[primary]} không dùng được lúc này; '
                        f'tự chuyển sang {_PROVIDER_LABELS[candidate]} bằng khóa '
                        'đã lưu trong Cài đặt cho job này.')
                return candidate
            if round_index < 3:
                wait = (10, 20, 35)[round_index] * _env_float(
                    'VDT_TRANSLATE_RETRY_DELAY', 1.0, 0.0, 4.0)
                if log:
                    log('Kiểm tra nhà cung cấp dịch chưa thành công; '
                        f'chờ {wait:.0f}s rồi thăm dò lại một câu nhỏ, '
                        'chưa chạy hàng loạt lô.')
                time.sleep(wait)
    finally:
        if old_attempts is None:
            os.environ.pop('PROVIDER_RETRY_ATTEMPTS', None)
        else:
            os.environ['PROVIDER_RETRY_ATTEMPTS'] = old_attempts
    raise RuntimeError(
        'Không nhà cung cấp dịch nào trả lời được khi kiểm tra trước '
        '(HTTP 503/quá tải hoặc khóa/model lỗi): ' + ' | '.join(errors)
        + '. Phần đã dịch đã lưu checkpoint; chờ ít phút rồi bấm Thử lại, '
        'hoặc đổi nhà cung cấp trong Cài đặt. Job dừng sớm thay vì chạy '
        'hàng loạt lô vào nhà cung cấp đang lỗi.')


def translate(segs, target_code, log, progress=None, partial_cache=None):
    segs = normalize_segments(segs)
    if not segs:
        return []
    original_provider = os.environ.get('TRANSLATE_PROVIDER')
    selected = _probe_translation_provider(
        segs, target_code, log, partial_cache)
    os.environ['TRANSLATE_PROVIDER'] = selected
    try:
        return _translate_impl(segs, target_code, log, progress,
                               partial_cache)
    finally:
        if original_provider is None:
            os.environ.pop('TRANSLATE_PROVIDER', None)
        else:
            os.environ['TRANSLATE_PROVIDER'] = original_provider


def _translate_impl(segs, target_code, log, progress=None, partial_cache=None):
    segs = normalize_segments(segs)
    if not segs:
        return []
    glossary = _translation_glossary(segs)
    system = (
        f"Bạn là biên dịch phụ đề video. Dịch từng câu sang {LANG_NAMES[target_code]}. "
        "Đầu vào JSON gồm glossary, context_before, lines, context_after. Chỉ dịch lines; ngữ cảnh chỉ để hiểu "
        "người nói, quan hệ, đại từ, tên riêng và mạch hội thoại, tuyệt đối không gộp câu ngữ cảnh, "
        "không lấy thông tin/số/tên từ ngữ cảnh đưa vào line nếu line gốc không có. "
        "Mỗi line có i, sec, max_chars, t và có thể có numbers, must_keep, fix, previous. "
        "Trả về đúng một mảng JSON cùng số phần tử {i, t}, i giữ nguyên như đầu vào; không gộp, tách, "
        "đảo thứ tự hay chuyển ý giữa các line, vì mỗi line khóa với một khoảng thời gian phụ đề/giọng đọc. "
        "TRUNG THỰC TUYỆT ĐỐI: chỉ dịch điều line gốc nói. Không bịa/thêm tên, số, tuổi, tiền, ngày, "
        "quan hệ, nguyên nhân, phủ định hay kết luận không có trong line gốc; không bỏ phủ định, câu hỏi, "
        "số/đơn vị, tên riêng, người nói/người được nói tới, mức độ chắc chắn (muốn/phải/có thể/đã/sẽ). "
        "numbers là các giá trị số bắt buộc giữ đúng; must_keep và glossary phải giữ nguyên cách viết. "
        "Nếu có fix/previous, đó là bản dịch trước bị lỗi: dịch lại line gốc và sửa đúng các lỗi trong fix, "
        "không chép lại previous. "
        "Dịch tự nhiên đúng giọng người nói. max_chars chỉ là mục tiêu mềm để đọc kịp trong sec: "
        "ưu tiên đủ ý và đúng số, không bỏ ý/số chỉ để ép độ dài. "
        "Câu gốc từ nhận dạng giọng nói có thể sai đồng âm hoặc bị cắt mảnh: chỉ sửa khi ngữ cảnh làm rõ "
        "một cách không mơ hồ và không đổi sự kiện; nếu vẫn mơ hồ, chọn cách diễn đạt trung tính, ít cụ thể "
        "nhất mà vẫn đúng phần chắc chắn, tuyệt đối không đoán tên/số/phủ định/quan hệ. "
        "Giữ phủ định và phạm vi phủ định, câu hỏi/cảm thán, đại từ/giống ngữ pháp đúng người được nói tới. "
        "Từ lóng/thành ngữ dịch theo nghĩa, không phiên âm pinyin; tên người tiếng Trung phiên âm nhất quán "
        "một cách viết trong toàn video, không dịch nghĩa tên; tên thương hiệu/sản phẩm Latin giữ nguyên. "
        "Số và phần trăm tiếng Trung đổi sang định dạng đích (10.000, 6,5, %). "
        "Dịch theo ý và thành ngữ tự nhiên của ngôn ngữ đích, không dịch từng chữ; "
        "đại từ/xưng hô phải nhất quán với ngữ cảnh, không đổi người nói. "
        "Chỉ trả về JSON, không giải thích, không dùng markdown."
    )
    if glossary:
        system += ' Glossary bắt buộc giữ nguyên cách viết: ' + ', '.join(glossary) + '.'
    if target_code == 'ro':
        system += ' Dùng dấu Romania ș/ț (comma-below), xưng hô tu/dumneavoastră đúng quan hệ người nói.'

    batch_size = int(_env_float('VDT_TRANSLATE_BATCH', 8 if os.environ.get('TRANSLATE_PROVIDER') == 'deepseek' else 12, 4, 24)) if '_env_float' in globals() else 6
    batches = [segs[k:k + batch_size] for k in range(0, len(segs), batch_size)]
    batch_deadline = _env_float('VDT_TRANSLATE_BATCH_DEADLINE', 60, 20, 240) if '_env_float' in globals() else 75

    # Progress must move as soon as sentences are usable, not only when a
    # whole batch passes a strict gate (the screenshot sat at 0% through
    # repeated whole-batch retries).
    import threading
    _lock = threading.Lock()
    _finished = [0]
    _partial = {}
    def report_progress(batch_index=None, usable=0, final=False):
        if not progress:
            return
        with _lock:
            if final:
                _finished[0] += usable
                _partial.pop(batch_index, None)
            elif batch_index is not None:
                _partial[batch_index] = max(_partial.get(batch_index, 0), usable)
            # Only clean, usable lines count: failed/empty fallback
            # lines must never make the UI claim 93/93 translated.
            estimate = _finished[0] + sum(_partial.values())
            frac = min(1.0, estimate / max(1, len(segs)))
            if _finished[0] < len(segs):
                frac = min(frac, 0.99)
            progress(frac, int(round(estimate)), len(segs), 'câu đã dịch')
    report_progress()
    # Partial checkpoint is keyed by provider/model/language: lines
    # translated by a previous provider (or an old unkeyed format) must
    # not silently complete a batch after Settings changed mid-retry.
    _partial_key = hashlib.sha256(json.dumps(
        {'lang': target_code, 'v': 'langid-v1',
         'env': [os.environ.get(k, '') for k in (
             'TRANSLATE_PROVIDER', 'CLAUDE_MODEL', 'GEMINI_MODEL',
             'OPENAI_MODEL', 'DEEPSEEK_MODEL', 'OPENROUTER_MODEL',
             'CUSTOM_MODEL', 'CUSTOM_BASE_URL')]},
        sort_keys=True).encode('utf-8')).hexdigest()
    _partial_data={}
    if partial_cache:
        try:
            _loaded=json.loads(open(partial_cache,encoding='utf-8').read()) or {}
            if isinstance(_loaded, dict) and _loaded.get('_key') == _partial_key \
                    and isinstance(_loaded.get('lines'), dict):
                _partial_data=_loaded['lines']
        except Exception: _partial_data={}
    _partial_lock=threading.Lock()
    # Lines left untranslated because the provider stayed down through
    # every retry; used at the end to tell one bad batch (degrade and
    # finish) apart from a provider-wide outage (stop, keep checkpoint).
    _transient_fallback=[0]
    _gate_counts={'fallback':0,'hard':0}
    def _partial_get(src):
        v=_partial_data.get(src)
        return v if isinstance(v,str) and v.strip() else None
    def _partial_put(src,val):
        if not partial_cache or not val: return
        with _partial_lock:
            _partial_data[src]=val
            try:
                tmp=str(partial_cache)+'.tmp'
                open(tmp,'w',encoding='utf-8').write(json.dumps(
                    {'_key': _partial_key, 'lines': _partial_data},
                    ensure_ascii=False))
                import os as _os; _os.replace(tmp,partial_cache)
            except Exception: pass

    def work(batch_index, batch):
        _provider_wait_local.callback = report_progress
        first = batch_index * batch_size
        started = time.monotonic()
        best = {}
        best_score = {}
        stats={'calls':0,'empty_raw':0,'guard_rejected':0}
        _deadline=[batch_deadline]  # per-batch; final repair may extend
        def call_timeout():
            return max(3.0,min(45.0,_deadline[0]-(time.monotonic()-started)))

        def line_constraints(i):
            hard, soft = ([], [])
            if i in best:
                hard, soft = issues_for(i)  # incl. duplicate_of_other_line
            return {
                'numbers': sorted(_number_values(
                    batch[i]['text'],
                    _source_number_lang(batch[i]['text'])).elements()),
                'must_keep': _must_keep_terms(batch[i]['text']),
                **({'fix': hard + soft, 'previous': best[i]} if i in best and (hard or soft) else {}),
            }

        def payload_for(indexes):
            # Context = neighbours of the requested lines (repair subsets
            # need their own neighbours, not just batch edges).
            lo = first + min(indexes); hi = first + max(indexes)
            requested = {first + i for i in indexes}
            context = [segs[k]['text'] for k in range(max(0, lo - 3), lo)
                       if k not in requested]
            context_after = [segs[k]['text']
                             for k in range(hi + 1, min(len(segs), hi + 4))
                             if k not in requested]
            relevant = [term for term in glossary
                        if any(term.casefold() in str(t).casefold()
                               for t in context + context_after +
                               [batch[i]['text'] for i in indexes])]
            return json.dumps({
                'glossary': relevant,
                'context_before': context,
                'lines': [{'i': i, 'sec': round(batch[i]['end'] - batch[i]['start'], 1),
                           'max_chars': max(24, min(90, int((batch[i]['end'] - batch[i]['start']) * 15))),
                           't': batch[i]['text'], **line_constraints(i)}
                          for i in indexes],
                'context_after': context_after,
            }, ensure_ascii=False)

        def call(indexes, plain=False):
            if plain:
                lines = '\n'.join(f"{n + 1}. {batch[i]['text']}" for n, i in enumerate(indexes))
                lo = first + min(indexes); hi = first + max(indexes)
                ctx = [segs[k]['text'] for k in range(max(0, lo - 4), lo)] + \
                      [segs[k]['text'] for k in range(hi + 1, min(len(segs), hi + 5))]
                constraints = '; '.join(
                    f"{n + 1}: numbers={line_constraints(i)['numbers']}, "
                    f"must_keep={line_constraints(i)['must_keep']}, "
                    f"fix={line_constraints(i).get('fix', [])}, "
                    f"previous={line_constraints(i).get('previous', '')!r}"
                    for n, i in enumerate(indexes))
                prompt = (f"Ngữ cảnh (chỉ để hiểu, không dịch, không lấy số/tên từ ngữ cảnh): {' | '.join(ctx)}\n"
                          f"Glossary giữ nguyên cách viết: {', '.join(glossary)}\n"
                          f"Ràng buộc từng dòng: {constraints}\n"
                          f"Dịch từng dòng sau sang {LANG_NAMES[target_code]} theo ý tự nhiên và trung thực tuyệt đối: "
                          f"không bịa/thêm/bỏ tên, số, phủ định, câu hỏi hay thông tin; giữ đúng số thứ tự, đại từ và số/tuổi; "
                          f"nếu có fix/previous thì sửa lỗi đó, không chép previous; "
                          f"mỗi dòng một bản dịch, không giải thích:\n{lines}")
                stats['calls']+=1; raw = provider_generate('Bạn là biên dịch phụ đề. Chỉ trả các dòng đã dịch.', prompt,
                                        max_tokens=max(500, len(indexes) * 100), timeout=call_timeout()); stats['empty_raw']+=0 if str(raw or '').strip() else 1
                parsed = _parse_translation_output(raw, len(indexes))
                return {indexes[k]: v for k, v in parsed.items() if k < len(indexes)}
            stats['calls']+=1; raw = provider_generate(system, payload_for(indexes),
                                    max_tokens=200 + len(indexes) * 70, timeout=call_timeout()); stats['empty_raw']+=0 if str(raw or '').strip() else 1
            # Indexes in the payload are local to this batch; parser also
            # repairs 1-based/global numbering.
            parsed = _parse_translation_output(raw, len(batch), first)
            if set(parsed) == set(indexes):
                return {i: parsed[i] for i in indexes}
            # Repair subsets are often renumbered 0..k-1 / 1..k.  That
            # must be detected BEFORE trusting an accidental intersection
            # (indexes=[1,5] renumbered to {0,1} previously assigned the
            # second line's translation to line 1 -- voice/subtitle drift
            # appearing only in later repaired batches).
            subset = _parse_translation_output(raw, len(indexes))
            if len(indexes) < len(batch) and len(subset) == len(indexes):
                return {indexes[k]: v for k, v in subset.items()
                        if k < len(indexes)}
            if set(parsed) & set(indexes):
                return {i: parsed[i] for i in indexes if i in parsed}
            return {indexes[k]: v for k, v in subset.items() if k < len(indexes)}

        def issues_for(i):
            if i not in best:
                return ['empty'], []
            hard, soft = _translation_issues(batch[i], best[i], target_code)
            # Identical output for two different source lines usually means
            # a shifted/duplicated translation, not dialogue repetition.
            mine = _clean_translation_text(best[i]).casefold()
            for j, other in best.items():
                if j != i and _clean_translation_text(other).casefold() == mine \
                        and batch[j]['text'].strip().casefold() != batch[i]['text'].strip().casefold():
                    hard = hard + ['duplicate_of_other_line']
                    break
            return hard, soft

        def merge(candidate):
            for i, text in (candidate or {}).items():
                if i not in range(len(batch)):
                    continue
                score = _translation_issue_score(batch[i], text, target_code)
                # A candidate duplicating another line's output for a
                # different source is penalised at merge time too, so a
                # later repair cannot replace a good line with a copy.
                cleaned = _clean_translation_text(text)
                if any(j != i and _clean_translation_text(other).casefold() == cleaned.casefold()
                       and batch[j]['text'].strip().casefold() != batch[i]['text'].strip().casefold()
                       for j, other in best.items()):
                    score += 3.0
                if i not in best:
                    best[i] = cleaned; best_score[i] = score
                else:
                    # Equal score but fewer hard issues still wins: e.g. a
                    # repair that breaks a duplicated line scores the same
                    # as the (duplicate-penalised) incumbent it replaces.
                    old_hard, old_soft = issues_for(i)
                    new_hard, new_soft = _translation_issues(batch[i], cleaned, target_code)
                    if score > _translation_issue_score(batch[i], cleaned, target_code):
                        new_hard = new_hard + ['duplicate_of_other_line']
                    if score < best_score[i] or (
                            score == best_score[i]
                            and (len(new_hard), len(new_soft)) < (len(old_hard), len(old_soft))):
                        best[i] = cleaned; best_score[i] = score
            usable = sum(1 for i in best if best_score.get(i, 99) < 5
                         and not issues_for(i)[0])
            report_progress(batch_index, usable)
            # Checkpoint clean lines immediately, not only at batch end:
            # a later 503 in this batch (or a crash) must not throw away
            # sentences already paid for and verified.
            for i, text in list(best.items()):
                if text and not issues_for(i)[0]:
                    _partial_put(batch[i]['text'], text)

        def needs_repair():
            # Only hard/empty errors earn another API call. Soft style
            # drift previously triggered repair on nearly every batch,
            # doubling calls and sometimes degrading correct lines.
            return [i for i in range(len(batch)) if issues_for(i)[0]]

        def within_deadline():
            return time.monotonic() - started < _deadline[0]

        for i,seg in enumerate(batch):
            cached=_partial_get(seg['text'])
            if cached and not _translation_issues(seg,cached,target_code)[0]:
                best[i]=cached; best_score[i]=_translation_issue_score(seg,cached,target_code)
        if len(best)==len(batch):
            report_progress(batch_index,len(batch),final=True)
            return batch_index,[{**seg,'text':best[i]} for i,seg in enumerate(batch)]
        # Attempt 1: whole batch. Transient provider errors (empty
        # content / HTTP 503 under load) retry with growing backoff and a
        # renewed deadline -- the old single 3s retry inside a 60s batch
        # deadline killed Luis's whole job at 31% on 2026-12-23.
        # Auth/balance/model errors still surface immediately.  If the
        # provider stays down through every retry, this batch degrades
        # to fallback lines instead of killing the job; translate()
        # only fails when the outage is provider-wide.
        last_err = None
        provider_down = False
        retry_scale = _env_float('VDT_TRANSLATE_RETRY_DELAY', 1.0, 0.0, 4.0)
        for attempt in range(4):
            try:
                merge(call([i for i in range(len(batch)) if i not in best] or list(range(len(batch)))))
                break
            except Exception as exc:
                last_err = exc
                if not _is_transient_provider_error(exc):
                    raise
                if attempt == 3:
                    provider_down = True
                    break
                wait = (5, 15, 35)[attempt] * retry_scale * random.uniform(0.7, 1.3)
                if log:
                    log(f'Dịch lô {batch_index + 1}: nhà cung cấp lỗi tạm thời ({exc}); '
                        f'thử lại sau {wait:.0f}s (lần {attempt + 2}/4), phần đã dịch được giữ nguyên.')
                # Sliced sleep reporting progress: the jobs progress
                # callback is the pause/cancel checkpoint, so a plain
                # 25s sleep ignored cancel for its whole duration.
                _slept = 0.0
                while _slept < wait:
                    time.sleep(min(0.5, wait - _slept))
                    _slept += 0.5
                    report_progress()
                started = time.monotonic()  # renewed deadline per attempt

        # Attempt 2: repair only missing/questionable sentences, never the
        # whole batch again. If parsing recovered almost nothing, use the
        # simpler numbered-line format DeepSeek-like models follow better.
        repair = [] if provider_down else needs_repair()
        if repair and within_deadline():
            try:
                merge(call(repair, plain=len(best) < max(1, len(batch) // 2)))
            except CancelledError:
                raise  # cancel via progress checkpoint is not a provider error
            except Exception as exc:
                last_err = exc

        # Final fallback: one plain call per line still carrying a hard
        # fact error (or unusable), capped so a pathological provider
        # cannot stall the job indefinitely.
        unusable = [] if provider_down else [i for i in range(len(batch))
                    if issues_for(i)[0] or best_score.get(i, 99) >= 5][:6]
        if unusable and within_deadline():
            from concurrent.futures import ThreadPoolExecutor as _TPE
            def _single(i):
                _provider_wait_local.callback = report_progress
                try: return call([i], plain=True), None
                except Exception as exc: return None, exc
            with _TPE(max_workers=min(3,len(unusable))) as _pool:
                for cand,exc in _pool.map(_single,unusable):
                    if isinstance(exc, CancelledError): raise exc
                    if cand: merge(cand)
                    elif exc: last_err=exc

        # Rescue: never burn untranslated CJK source into subtitle/voice
        # when a bare single-line prompt can still get target text. The
        # constrained JSON/plain prompts above can return empty for some
        # lines on DeepSeek-like providers (Luis render 2026-12-23:
        # 2-3/10 lines per batch kept Chinese). Accept any non-CJK
        # result here; fidelity issues are logged, not fatal.
        import re as _re
        rescue=[] if provider_down else [i for i in range(len(batch)) if not (best.get(i) and best_score.get(i,99)<5) and _re.search(r'[㐀-鿿]',str(batch[i].get('text') or ''))][:6]
        if rescue and within_deadline():
            from concurrent.futures import ThreadPoolExecutor as _TPE2
            def _rescue(i):
                _provider_wait_local.callback = report_progress
                src=str(batch[i].get('text') or '')
                try:
                    stats['calls']+=1
                    raw=provider_generate('Bạn là biên dịch phụ đề.',f"Dịch câu sau sang {LANG_NAMES[target_code]}, chỉ trả bản dịch, không giải thích, không giữ chữ Hán:\n{src}",max_tokens=200,timeout=call_timeout())
                except Exception as exc: return i,None,exc
                if not str(raw or '').strip(): stats['empty_raw']+=1
                cand=_clean_translation_text(str(raw or '').strip().splitlines()[0] if str(raw or '').strip() else '')
                cand=_re.sub(r'\s+',' ',_re.sub(r'[㐀-鿿]+',' ',cand)).strip(' ,;')
                return i,(cand if len(cand)>=2 else None),None
            with _TPE2(max_workers=min(3,len(rescue))) as _pool:
                for i,cand,exc in _pool.map(_rescue,rescue):
                    if isinstance(exc, CancelledError): raise exc
                    # Rescue must not accept wrong-language/artifact text:
                    # "any non-CJK" previously burned Vietnamese/English
                    # into a Romanian subtitle+voice and completed.
                    if cand and not (set(_translation_issues(
                            batch[i], cand, target_code)[0])
                            & _TRANSLATION_GATE_ISSUES):
                        best[i]=cand; best_score[i]=min(best_score.get(i,4.0),4.0)
                    elif exc: last_err=exc

        # Final targeted repair: one stubborn line must not fail a
        # 169-line job after 47s (Luis build #90, 1/169 left).  Each
        # remaining hard line gets explicit per-issue instructions
        # (not just a fix label), temperature variants, and finally a
        # saved fallback provider if one exists.  The gate is NOT
        # lowered: a candidate still has to pass every guard to merge,
        # and a line that stays wrong still fails closed below.
        _unresolved = [] if provider_down else [i for i in range(len(batch))
                      if issues_for(i)[0]]
        # Only for a stubborn line or two in an otherwise clean batch:
        # a garbage provider failing most lines must stay bounded.
        _still = _unresolved if 0 < len(_unresolved) <= 2 else []
        if _still:
            _deadline[0] = max(_deadline[0],
                               (time.monotonic() - started) + 60)
            _issue_hint = {
                'number_changed': 'số trong bản dịch không khớp số bắt buộc',
                'wrong_language': 'bản dịch không phải ngôn ngữ đích',
                'negation_changed': 'phủ định bị mất hoặc bị thêm',
                'name_or_brand_changed': 'tên riêng/thương hiệu bị đổi hoặc mất',
                'question_changed': 'câu hỏi bị mất dấu hỏi',
                'percent_dropped': 'phần trăm bị mất',
                'source_text_left': 'còn chữ gốc trong bản dịch',
                'duplicate_of_other_line': 'bản dịch trùng với câu khác',
                'possible_dropped_content': 'bản dịch thiếu nội dung câu gốc',
                'empty': 'bản dịch trống',
                'provider_artifact': 'bản dịch chứa chữ thừa của nhà cung cấp',
                'repetition': 'bản dịch lặp từ bất thường',
            }
            _current = os.environ.get('TRANSLATE_PROVIDER', 'anthropic')
            _fallbacks = [name for name in
                          ('gemini', 'openai', 'openrouter', 'anthropic',
                           'custom', 'deepseek')
                          if name != _current
                          and os.environ.get(_PROVIDER_KEY_ENVS[name], '').strip()
                          and (name != 'custom' or (
                              os.environ.get('CUSTOM_BASE_URL', '').strip()
                              and os.environ.get('CUSTOM_MODEL', '').strip()))]
            _variants = [(0.3, None), (0.6, None)] + \
                        [(0.1, _fallbacks[0])] if _fallbacks else \
                        [(0.3, None), (0.6, None), (0.0, None)]
            for _temp, _prov in _variants:
                _todo = [i for i in _still if issues_for(i)[0]]
                if not _todo or not within_deadline():
                    break
                for i in _todo:
                    if not within_deadline():
                        break
                    _hard, _soft = issues_for(i)
                    _cons = line_constraints(i)
                    _ctx = [segs[k]['text'] for k in
                            range(max(0, first + i - 2),
                                  min(len(segs), first + i + 3))
                            if k != first + i]
                    _prompt = (
                        f"Dịch câu sau sang {LANG_NAMES[target_code]}. "
                        f"Bản dịch trước bị loại vì: "
                        + '; '.join(_issue_hint.get(x, x)
                                    for x in _hard + _soft)
                        + f". Số bắt buộc giữ đúng: {_cons['numbers']}. "
                        f"Tên/thương hiệu giữ nguyên: {_cons['must_keep']}. "
                        f"Ngữ cảnh (chỉ để hiểu, không dịch, không lấy "
                        f"số/tên từ ngữ cảnh): {' | '.join(_ctx)}. "
                        f"Bản dịch trước (không chép lại): "
                        f"{best.get(i, '')!r}. "
                        "Chỉ trả bản dịch của câu này, đúng ngôn ngữ đích, "
                        "không giải thích:\n" + batch[i]['text'])
                    try:
                        stats['calls'] += 1
                        _raw = provider_generate(
                            'Bạn là biên dịch phụ đề. Chỉ trả bản dịch.',
                            _prompt, max_tokens=300,
                            timeout=call_timeout(), temperature=_temp,
                            provider=_prov)
                    except CancelledError:
                        raise
                    except Exception as exc:
                        last_err = exc
                        continue
                    if not str(_raw or '').strip():
                        stats['empty_raw'] += 1
                        continue
                    _cand = _clean_translation_text(
                        str(_raw).strip().splitlines()[0])
                    if _cand:
                        merge({i: _cand})
            for i in _still:
                _hard, _soft = issues_for(i)
                if _hard and log:
                    # Index + issue labels only: enough to diagnose the
                    # stubborn line without logging source dialogue.
                    log(f'Dịch lô {batch_index + 1} câu #{first + i + 1} '
                        f'vẫn còn lỗi {_hard} sau repair cuối; giữ '
                        'checkpoint, không xuất câu sai.')

        fallback = 0
        translated = []
        for i, seg in enumerate(batch):
            text = best.get(i, '')
            if not text or best_score.get(i, 99) >= 5:
                # Never burn untranslated CJK into subtitle/voice (Luis
                # render 2026-12-23: full Chinese lines on screen).
                # An empty line is dropped downstream; wrong-language
                # text is not. Non-CJK source keeps the old fallback.
                src_text = str(seg.get('text') or '').strip()
                text = '' if re.search(r'[㐀-鿿]', src_text) else src_text
                fallback += 1
            translated.append({**seg, 'text': text})
        with _partial_lock:
            _gate_counts['fallback'] += fallback
            _gate_counts['hard'] += sum(
                1 for i in range(len(batch))
                # Major fidelity errors are release-blocking, not just
                # unusable lines: a persistent wrong number/negation, a
                # renamed protagonist (strong must-keep term), a dropped
                # question or a truncated long line must FAIL (retry
                # from checkpoint) instead of completing with wrong
                # subtitle+voice. Weak name changes (bare acronym /
                # single capitalised word) are soft in
                # _translation_issues, so legit localisation still
                # completes; see _TRANSLATION_GATE_ISSUES.
                if set(issues_for(i)[0]) & _TRANSLATION_GATE_ISSUES)
        if provider_down and fallback:
            with _partial_lock:
                _transient_fallback[0] += fallback
            if log:
                log(f'Dịch lô {batch_index + 1}: nhà cung cấp vẫn lỗi sau 4 lần thử ({last_err}); '
                    f'giữ {len(batch) - fallback}/{len(batch)} câu đã dịch, {fallback} câu để trống, '
                    'job vẫn chạy tiếp. Bấm Thử lại sau để dịch bù các câu trống từ checkpoint.')
        for i,seg in enumerate(batch):
            if best.get(i) and not issues_for(i)[0]: _partial_put(seg['text'],best[i])
        stats['guard_rejected']=sum(1 for i in range(len(batch)) if best.get(i) and issues_for(i)[0])
        unresolved = [i for i in range(len(batch)) if issues_for(i)[0]]
        if log:
            log(f"Dịch lô {batch_index+1} chẩn đoán: {stats['calls']} call, {stats['empty_raw']} raw rỗng, {stats['guard_rejected']} bị guard loại, {time.monotonic()-started:.1f}s.")
        if log and (fallback or unresolved):
            log(f'Dịch lô {batch_index + 1}: dùng {len(batch) - fallback}/{len(batch)} câu đã dịch'
                + (f', {fallback} câu giữ nguyên văn do nhà cung cấp không trả bản dịch dùng được' if fallback else '')
                + (f', {len(unresolved)} câu còn lỗi trung thực sau sửa '
                   f'({sorted({x for i in unresolved for x in issues_for(i)[0]})}); '
                   'không lưu cache dịch cho bản này' if unresolved else '')
                + (f' ({last_err})' if fallback and last_err else ''))
        report_progress(batch_index, len(batch) - fallback, final=True)
        return batch_index, translated

    def _finish(flat):
        # Release gate: ANY untranslated/fallback line or unresolved hard
        # fidelity error fails translation (checkpoint intact) instead of
        # completing with missing/wrong subtitle+voice lines. The jobs
        # layer retries transient failures from the partial checkpoint.
        fb = _gate_counts['fallback']
        if fb and _transient_fallback[0]:
            raise RuntimeError(
                f'Nhà cung cấp trả nội dung rỗng (HTTP 503) cho {fb}/{len(segs)} câu '
                'sau nhiều lần thử lại. Phần đã dịch đã lưu checkpoint; chờ ít phút rồi bấm Thử lại, '
                'job sẽ dịch tiếp phần còn thiếu thay vì dịch lại từ đầu.')
        if fb:
            # Provider answered but unusably (garbage/quality fallback):
            # not a transient outage. Labelling it HTTP 503 made the jobs
            # layer retry the whole translation 3 more times (retry
            # multiplication) for a result that would not change.
            raise QualityGateError(
                f'Dịch còn {fb}/{len(segs)} câu không dùng được sau sửa; '
                'không xuất phụ đề/giọng sai nội dung. Phần đã dịch đã lưu '
                'checkpoint; bấm Thử lại để dịch lại các câu này.')
        if _gate_counts['hard']:
            raise QualityGateError(
                f"Dịch còn {_gate_counts['hard']} câu không dùng được "
                '(trống/còn chữ gốc/lỗi nhà cung cấp/sai số/mất phủ định/trùng câu/'
                'sai ngôn ngữ đích) '
                'sau sửa; không xuất phụ đề/giọng sai nội dung. '
                'Bấm Thử lại để dịch lại các câu này.')
        # Systematic wrong language in short lines: each line alone is
        # too short to convict, the whole translation is not.
        _agg = _wrong_language_aggregate(
            [seg.get('text') for seg in flat], target_code)
        if _agg:
            raise QualityGateError(
                f'Bản dịch có dấu hiệu sai ngôn ngữ đích '
                f'({LANG_NAMES[target_code]}): bằng chứng {_agg[0]} '
                f'{_agg[1]:.0f} so với đích {_agg[2]:.0f}; không xuất '
                'phụ đề/giọng sai ngôn ngữ. Bấm Thử lại để dịch lại.')
        return _canonicalize_names(normalize_segments(flat, resplit=False))

    if len(batches) <= 1:
        return _finish(work(0, batches[0])[1])
    from concurrent.futures import ThreadPoolExecutor, as_completed
    workers = int(_env_float('VDT_TRANSLATE_WORKERS', 4, 1, 6)) if '_env_float' in globals() else 4
    results = [None] * len(batches)
    with ThreadPoolExecutor(max_workers=min(workers, len(batches))) as pool:
        futures = [pool.submit(work, i, batch) for i, batch in enumerate(batches)]
        for fut in as_completed(futures):
            idx, translated = fut.result()
            results[idx] = translated
    return _finish([seg for batch in results for seg in batch])


# ---------- 4. Phụ đề ----------
def _ts(t):
    ms = int(round(t * 1000))
    return f'{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}'


def write_srt(segs, path):
    lines = []
    segs = normalize_segments(segs, resplit=False)
    for i, s in enumerate(segs):
        # Keep subtitle on screen for the whole voice slot (segment end
        # plus the same 0.4s gap build_dub may borrow), capped only by
        # the next line.  The old readable-length cap hid long lines
        # while the voice was still speaking them.
        readable = max(0.8, len(str(s['text'])) / 13.0)
        seg_dur = float(s['end']) - float(s['start'])
        # Absurd ASR span for a short line: readable cap (no stuck sub).
        # Normal line: stay for the full voice slot.
        hold = readable if seg_dur > max(6.0, readable * 2) else min(seg_dur + 0.4, 6.0)
        end = float(s['start']) + max(readable if seg_dur <= 6.0 else 0.8, hold)
        end = min(end, float(s['end']) + 0.4) if seg_dur <= 6.0 else end
        end = max(end, s['start'] + 0.8)
        # Actual placed-voice end wins: build_dub may borrow a long free
        # gap (clip longer than seg+0.4) or truncate at the next line.
        # Without this the subtitle vanished seconds before the voice
        # finished (adversarial sim: voice 10-15s, sub gone at 12.4s).
        _ve = s.get('voice_end')
        # Only speakable lines have a placed voice; punctuation lines get
        # voice_end=segment end from build_dub, and an absurd ASR span
        # there stuck the cue on screen for the whole span. The span cap
        # mirrors the clip/coverage duration cap for the line's text.
        if _ve and float(_ve) > s['start'] + 0.1 \
                and re.search(r'[^\W_]', str(s['text']), re.UNICODE):
            _alnum = sum(ch.isalnum() for ch in str(s['text']))
            _ve = min(float(_ve),
                      s['start'] + max(8.0, _alnum / 3.0 + 2.5))
            end = max(_ve + 0.15,
                      min(s['start'] + readable, _ve + 0.8,
                          s['start'] + 6.0))
        if i + 1 < len(segs):
            end = min(end, segs[i + 1]['start'] - 0.04)
        end = max(end, s['start'] + 0.2)
        if i + 1 < len(segs):
            end = min(end, max(s['start'] + 0.1, segs[i + 1]['start'] - 0.04))
            # Strict non-overlap: the +0.1 floor above could still cross a
            # next line starting <0.1s later; touching is the hard limit.
            if segs[i + 1]['start'] > s['start']:
                end = min(end, segs[i + 1]['start'])
        lines += [str(i + 1), f"{_ts(s['start'])} --> {_ts(end)}", s['text'], '']
    Path(path).write_text('\n'.join(lines), encoding='utf-8')


# ---------- 5. Lồng tiếng ----------
def _voice_candidates(lang, gender, preferred=None, profile='natural'):
    """Danh sách giọng thử lần lượt: giọng đã chọn trước, rồi giọng dự phòng."""
    gender = 'male' if gender == 'male' else 'female'
    if lang not in VOICES: raise ValueError(f'Ngôn ngữ giọng đọc không hỗ trợ: {lang}')
    cand = list(voice_catalog()[lang][gender])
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
            return _voice_candidates(lang, 'male' if voice in info['male'] else 'female', preferred=voice)
    for lang, pair in VOICES.items():
        if voice in pair:
            return _voice_candidates(lang, 'male' if voice == pair[1] else 'female', preferred=voice)
    return [voice]


def _valid_audio(path):
    """Cheap cache check; atomic .part replacement prevents partial files.

    The old implementation spawned ffprobe for every sentence/cache probe
    (often several times per sentence), adding noticeable process overhead.
    Decode/mix still validates the audio before it reaches the output.
    """
    try:
        p = Path(path)
        return p.is_file() and p.stat().st_size >= 1024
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


def _voice_gender(lang, voice):
    info = voice_catalog().get(lang or '', {})
    for gender in ('female', 'male'):
        if voice in info.get(gender, []):
            return gender
    return None


def _gtts_marker(lang, gender):
    return f'gtts-{lang}-{"male-pitch" if gender == "male" else "female"}'


def _voice_set(value):
    """Normalize a voice / voice collection to a set of voice names.

    A line synthesized from several parts/clauses can contain more than
    one voice (Edge fallback or gTTS kicking in mid-line), so every
    layer above _synth_chunk must carry the SET of voices actually
    used, never just the last part's voice -- returning only the last
    one made intra-line mixing invisible to build_dub's consistency
    gate (adversarial P0-4). Accepts None, a single name, an iterable
    of names, or the comma-joined .voice-file encoding.
    """
    if not value:
        return set()
    if isinstance(value, str):
        return {v.strip() for v in re.split(r'[,\n;]', value) if v.strip()}
    out = set()
    for item in value:
        out |= _voice_set(item)
    return out


def _encode_voice_set(voices):
    """Encode a voice set for a .voice sidecar file (comma-joined).

    Backward compatible: a single voice encodes to exactly the old
    plain-name format, so existing cached .voice files stay readable.
    """
    return ','.join(sorted(_voice_set(voices)))


def _read_voice_file(path):
    try:
        return _voice_set(Path(path).read_text('utf-8'))
    except Exception:
        return set()


def _write_voice_file(path, voices):
    try:
        Path(path).write_text(_encode_voice_set(voices), encoding='utf-8')
    except OSError:
        pass


def _audio_sample_rate(path):
    out = run(['ffprobe', '-v', 'error', '-select_streams', 'a:0',
               '-show_entries', 'stream=sample_rate', '-of', 'csv=p=0', str(path)])
    return int(float(out.decode().strip() or 44100))


def _pitch_shift_audio(path, factor=0.82):
    """Hạ pitch/formant gTTS để giữ hướng giọng nam, giữ nguyên thời lượng."""
    path = Path(path)
    sr = _audio_sample_rate(path)
    tmp = path.with_name(path.name + '.pitch.part.mp3')
    tmp.unlink(missing_ok=True)
    try:
        run(['ffmpeg', '-y', '-v', 'error', '-i', str(path), '-vn',
             '-filter:a', f'asetrate={sr * factor:.0f},aresample=44100,atempo={1 / factor:.4f}',
             '-codec:a', 'libmp3lame', '-q:a', '3', str(tmp)])
        if not _valid_audio(tmp):
            raise RuntimeError('không hạ pitch được giọng gTTS dự phòng')
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _gtts_once(text, lang, out):
    """Một lần gọi gTTS, ghi file tạm rồi thay đích khi hợp lệ.

    gTTS/requests has no timeout: a stalled connection used to hang the
    whole job forever (watchdog only warns). Save on a daemon thread to a
    unique tmp and replace only from this thread, so a timed-out attempt
    can never overwrite a later good clip.
    """
    from gtts import gTTS
    import threading, uuid
    tmp = out.with_name(f'{out.name}.gtts-{uuid.uuid4().hex[:8]}.part.mp3')
    error = []
    def _save():
        try:
            gTTS(text=text, lang=lang).save(str(tmp))
        except Exception as exc:
            error.append(exc)
    worker = threading.Thread(target=_save, daemon=True, name='vdt-gtts')
    worker.start()
    worker.join(_env_float('GTTS_TIMEOUT', 60.0, 5.0, 180.0))
    try:
        if worker.is_alive():
            raise RuntimeError('gTTS không phản hồi trong thời gian chờ')
        if error:
            raise error[0]
        if not _valid_audio(tmp):
            raise RuntimeError('gTTS không trả về âm thanh hợp lệ')
        tmp.replace(out)
    finally:
        if not worker.is_alive():
            tmp.unlink(missing_ok=True)


def _tts_job_state(prefer_gtts=False):
    """Trạng thái TTS dùng chung cho một job (không reset theo từng câu).

    ``prefer_gtts`` bám suốt job sau lần Edge hỏng đầu tiên;
    ``fallback_logged`` bảo đảm chỉ thông báo chuyển giọng một lần.
    Chấp nhận bool cũ để các caller ngoài build_dub vẫn tương thích.
    """
    if isinstance(prefer_gtts, dict):
        import threading
        prefer_gtts.setdefault('_lock', threading.Lock())
        prefer_gtts.setdefault('prefer_gtts', False)
        prefer_gtts.setdefault('prefer_piper', False)
        prefer_gtts.setdefault('fallback_logged', False)
        prefer_gtts.setdefault('actual_voice', None)
        prefer_gtts.setdefault('actual_logged', False)
        return prefer_gtts
    import threading
    return {'prefer_gtts': bool(prefer_gtts), 'prefer_piper': False, 'fallback_logged': False,
            'actual_voice': None, 'actual_logged': False, '_lock': threading.Lock()}


def _gtts_chunk(text, lang, out, log, label, state=None, gender='female'):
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
            if gender == 'male':
                _pitch_shift_audio(out)  # gTTS ro là giọng nữ: không dùng nguyên trạng cho giọng nam
            marker = _gtts_marker(lang, gender)
            if state is not None:
                state['prefer_gtts'] = True
                _lock = state.get('_lock')
                _should_log = False
                if _lock:
                    with _lock:
                        if log and not state.get('fallback_logged'):
                            state['fallback_logged'] = True; _should_log = True
                elif log and not state.get('fallback_logged'):
                    state['fallback_logged'] = True; _should_log = True
                if _should_log:
                    if gender == 'male':
                        log(f'CẢNH BÁO GIỌNG: Edge TTS giọng nam không dùng được; đã chuyển sang gTTS dự phòng ({lang}) và hạ pitch để giữ hướng giọng nam cho các câu còn lại. Giọng thực tế: {marker}.')
                    else:
                        log(f'CẢNH BÁO GIỌNG: Edge TTS giọng nữ không dùng được; đã chuyển sang gTTS dự phòng ({lang}) cho các câu còn lại. gTTS không cho chọn giới nên giọng thực tế ({marker}) có thể khác giọng nữ đã chọn.')
            elif log:
                log(f'CẢNH BÁO GIỌNG: đã chuyển sang gTTS dự phòng ({lang}); giọng thực tế: {marker}.')
            return marker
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


# --- Piper Mihai offline (Luis duyệt 2026-12-24) ---------------------------
# Giọng nam Romania chạy hoàn toàn offline qua sherpa-onnx, làm lựa chọn/
# fallback an toàn khi Edge TTS (Emil) lỗi: Edge -> Piper -> gTTS hạ pitch.
# Model (~63 MB) tải một lần vào thư mục models của app khi dùng lần đầu,
# không đóng gói vào installer. Tắt bằng PIPER_FALLBACK=0; ép dùng ngay từ
# đầu (không chờ Edge lỗi) bằng PIPER_PREFER=1 cho ro/nam.
PIPER_MARKER = 'piper-ro-mihai'
PIPER_MODEL_URL = ('https://github.com/k2-fsa/sherpa-onnx/releases/download/'
                   'tts-models/vits-piper-ro_RO-mihai-medium.tar.bz2')
_PIPER_TTS = None
_PIPER_LOCK = threading.Lock()


def _piper_applicable(lang, gender):
    return (lang == 'ro' and gender == 'male'
            and os.environ.get('PIPER_FALLBACK', '1') != '0')


def _piper_model_dir():
    from paths import DATA_DIR
    return DATA_DIR / 'models' / 'vits-piper-ro_RO-mihai-medium'


def _ensure_piper_model(log=None):
    """Tải + giải nén model Piper một lần; trả thư mục model hoặc None."""
    d = _piper_model_dir()
    if (d / 'ro_RO-mihai-medium.onnx').is_file() and (d / 'tokens.txt').is_file():
        return d
    import tarfile, urllib.request
    d.parent.mkdir(parents=True, exist_ok=True)
    tmp = d.parent / 'vits-piper-ro_RO-mihai-medium.tar.bz2.part'
    if log:
        log('Đang tải giọng Piper Mihai offline (~63 MB, chỉ lần đầu)...')
    req = urllib.request.Request(PIPER_MODEL_URL,
                                 headers={'User-Agent': 'VideoDubTool'})
    with urllib.request.urlopen(req, timeout=120) as r, open(tmp, 'wb') as f:
        while True:
            block = r.read(1 << 20)
            if not block:
                break
            f.write(block)
    with tarfile.open(tmp, 'r:bz2') as tf:
        for m in tf.getmembers():  # chặn path traversal trong archive
            dest = (d.parent / m.name).resolve()
            if not str(dest).startswith(str(d.parent.resolve())):
                raise RuntimeError('Archive model Piper chứa đường dẫn không an toàn')
        tf.extractall(d.parent)
    tmp.unlink(missing_ok=True)
    if not (d / 'ro_RO-mihai-medium.onnx').is_file():
        raise RuntimeError('Model Piper tải về không đầy đủ')
    return d


def _piper_tts(log=None):
    global _PIPER_TTS
    with _PIPER_LOCK:
        if _PIPER_TTS is None:
            import sherpa_onnx
            d = _ensure_piper_model(log)
            cfg = sherpa_onnx.OfflineTtsConfig(
                model=sherpa_onnx.OfflineTtsModelConfig(
                    vits=sherpa_onnx.OfflineTtsVitsModelConfig(
                        model=str(d / 'ro_RO-mihai-medium.onnx'),
                        tokens=str(d / 'tokens.txt'),
                        data_dir=str(d / 'espeak-ng-data')),
                    num_threads=max(1, min(2, _cpu_budget())),
                    provider='cpu'))
            _PIPER_TTS = sherpa_onnx.OfflineTts(cfg)
        return _PIPER_TTS


def _piper_chunk(text, lang, out, log, label, state=None, gender='male'):
    """Sinh giọng Piper offline; trả marker hoặc None nếu không dùng được."""
    if not _piper_applicable(lang, gender):
        return None
    try:
        tts = _piper_tts(log)
        audio = tts.generate(text, sid=0, speed=1.0)
        samples = getattr(audio, 'samples', None)
        rate = int(getattr(audio, 'sample_rate', 22050) or 22050)
        if not samples:
            raise RuntimeError('Piper không trả về mẫu âm thanh')
        import numpy as np
        pcm = (np.clip(np.asarray(samples, dtype=np.float32), -1, 1)
               * 32767).astype('<i2')
        wav = out.with_name(f'{out.name}.piper-{os.getpid()}.part.wav')
        try:
            with wave.open(str(wav), 'wb') as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
                w.writeframes(pcm.tobytes())
            tmp = out.with_name(f'{out.name}.piper.part.mp3')
            run(['ffmpeg', '-v', 'error', '-y', '-i', str(wav),
                 '-codec:a', 'libmp3lame', '-q:a', '4', str(tmp)])
            if not _valid_audio(tmp):
                raise RuntimeError('Piper không tạo được âm thanh hợp lệ')
            tmp.replace(out)
        finally:
            wav.unlink(missing_ok=True)
        if state is not None:
            state['prefer_piper'] = True
            _lock = state.get('_lock'); _should = False
            if _lock:
                with _lock:
                    if log and not state.get('fallback_logged'):
                        state['fallback_logged'] = True; _should = True
            elif log and not state.get('fallback_logged'):
                state['fallback_logged'] = True; _should = True
            if _should:
                log(f'CẢNH BÁO GIỌNG: Edge TTS giọng nam không dùng được; đã chuyển '
                    f'sang Piper Mihai offline cho các câu còn lại. Giọng thực tế: {PIPER_MARKER}.')
        return PIPER_MARKER
    except Exception as e:
        if log:
            log(f'{label}: Piper Mihai offline không dùng được: '
                f'{re.sub(chr(92)+"s+", " ", str(e)).strip()[:200]}')
        return None



def _synth_chunk(text, voices, out, tries, log, label, lang=None, prefer_gtts=False, tuning=None, gender=None):
    """Thử lần lượt các giọng với thời gian chờ nhân đôi + nhiễu ngẫu nhiên."""
    attempts = int(_env_float('EDGE_TTS_MAX_ATTEMPTS', min(max(tries, 4), 4), 1, 8))  # backend decision is once per job: retry Edge properly before gTTS locks the whole batch
    base = _env_float('EDGE_TTS_BASE_DELAY', TTS_BASE_DELAY, 0.5, 15.0)
    lang = lang or _lang_for_voices(voices)
    gender = gender or _voice_gender(lang, voices[0] if voices else None) or 'female'
    # Chặn cứng mọi caller cũ truyền lẫn giọng khác giới.
    voices = [v for v in voices if _voice_gender(lang, v) == gender] or _voice_candidates(lang, gender)
    state = _tts_job_state(prefer_gtts)
    if _piper_applicable(lang, gender) and (
            state.get('prefer_piper') or os.environ.get('PIPER_PREFER') == '1'):
        used = _piper_chunk(text, lang, out, log, label, state=state, gender=gender)
        if used:
            return used
        state['prefer_piper'] = False  # Piper hỏng: rơi xuống Edge/gTTS, không kẹt
    if state['prefer_gtts'] and lang:  # Edge đã hỏng ở câu trước: bám gTTS cả job
        used = _gtts_chunk(text, lang, out, log, label, state=state, gender=gender)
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
    if lang:  # Edge failed: Piper offline (ro/nam) trước, rồi mới gTTS
        used = _piper_chunk(text, lang, out, log, label, state=state, gender=gender)
        if used:
            return used
        used = _gtts_chunk(text, lang, out, log, label, state=state, gender=gender)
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


def _subwindow_coverage(window_rms, start, end, threshold=0.008,
                        sub_seconds=0.2):
    """Audible coverage of [start, end] in fixed sub-windows.

    window_rms(a, b) returns RMS over seconds a..b. Returns
    (audible_fraction, longest_interior_silent_run_s, subwindow_count).
    Whole-window RMS alone let a 0.2s loud blip (or loud background)
    pass a multi-second line whose speech was mostly missing; coverage
    requires sound spread across the line, and the interior-run term
    catches a missing clause replaced by silence inside a loud clip.
    Leading/trailing silence is not an interior run (TTS pads clips).
    """
    start, end = float(start), float(end)
    if end <= start:
        return 0.0, 0.0, 0
    count = max(1, int(round((end - start) / sub_seconds)))
    flags = []
    for k in range(count):
        a = start + (end - start) * k / count
        b = start + (end - start) * (k + 1) / count
        flags.append(window_rms(a, b) > threshold)
    audible = [k for k, f in enumerate(flags) if f]
    if not audible:
        return 0.0, end - start, count
    run = longest = 0
    for k in range(audible[0], audible[-1] + 1):
        run = 0 if flags[k] else run + 1
        longest = max(longest, run)
    return (len(audible) / count,
            longest * (end - start) / count, count)


def _coverage_ok(fraction, interior_run, count, span):
    """Conservative coverage verdict shared by clip/voice/output gates.

    Real TTS is near-continuous (clause pauses 180-240ms), so >=60%
    audible 0.2s sub-windows is a low bar; short lines get 50% because
    clip padding dominates them. A >=1.0s measured interior silence
    (edge sub-windows understate the real gap) in a line
    of >=2s means a clause is missing, not a natural pause.
    """
    if count == 0 or fraction <= 0:
        return False
    floor = 0.6 if count >= 5 else 0.5
    if fraction < floor:
        return False
    if span >= 2.0 and interior_run >= 1.0:
        return False
    return True


def _evict_tts_cache(path):
    """Remove a bad clip and every derived piece a retry could reuse.

    Evicting only the concatenated clip left its clause/part files in
    place, so the retry re-concatenated the same bad audio and failed
    (or completed) identically forever.
    """
    path = Path(path)
    try:
        path.unlink(missing_ok=True)
        Path(str(path) + '.voice').unlink(missing_ok=True)
        for pattern in (path.stem + '.clause*.mp3*',
                        path.stem + '.part*.mp3*',
                        path.stem + '.silence*.mp3*'):
            for part in path.parent.glob(pattern):
                part.unlink(missing_ok=True)
    except Exception:
        pass


def _rfft_mags_stdlib(frame):
    """Magnitude spectrum (rfft bins) via iterative Cooley-Tukey FFT.

    Only used when numpy is absent (ci_check runs before dependencies
    are installed); frame length must be a power of two.
    """
    import math
    n = len(frame)
    a = [complex(v, 0.0) for v in frame]
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j |= bit
        if i < j:
            a[i], a[j] = a[j], a[i]
    length = 2
    while length <= n:
        ang = -2.0 * math.pi / length
        wlen = complex(math.cos(ang), math.sin(ang))
        for i in range(0, n, length):
            w = 1.0 + 0.0j
            half = length // 2
            for k in range(half):
                u = a[i + k]
                v = a[i + k + half] * w
                a[i + k] = u + v
                a[i + k + half] = u - v
                w *= wlen
        length <<= 1
    return [abs(v) for v in a[:n // 2 + 1]]


def _tts_speech_likeness_problem_stdlib(audio):
    """Stdlib twin of _tts_speech_likeness_problem, same thresholds.

    ci_check/qa_check run before pip install (build #85 failed here:
    _validate_tts_clip hard-required numpy, so a valid clip was
    rejected as 'hỏng' in clean CI). Skipping the speech-likeness
    gate pre-dependency would leave the fail-closed contract
    untested there, so replicate it with array/math + a pure-Python
    FFT instead of lowering the bar.
    """
    import math
    a = [float(v) for v in audio]
    if len(a) < SR // 2:
        return None
    peak = max((abs(v) for v in a), default=0.0)
    if peak <= 0:
        return None
    mean = sum(a) / len(a)
    std = math.sqrt(sum((v - mean) ** 2 for v in a) / len(a))
    if abs(mean) > 0.3 * peak and std < 0.1 * peak:
        return 'không phải tiếng nói (âm thanh hằng/DC)'
    dur = len(a) / SR
    if dur < 0.8:
        return None
    win = SR // 10
    env = []
    for i in range(0, len(a) - win + 1, win):
        seg = a[i:i + win]
        rms = math.sqrt(sum(v * v for v in seg) / len(seg))
        if rms > 0.01:
            env.append(rms)
    if len(env) < 4:
        return None
    env_mean = sum(env) / len(env)
    env_cv = (math.sqrt(sum((v - env_mean) ** 2 for v in env) / len(env))
              / max(1e-9, env_mean))
    n, hop = 2048, 1024
    window = [0.5 - 0.5 * math.cos(2.0 * math.pi * i / (n - 1))
              for i in range(n)]  # np.hanning
    flats, cents, zcrs = [], [], []
    for start in range(0, len(a) - n + 1, hop):
        frame = a[start:start + n]
        if math.sqrt(sum(v * v for v in frame) / n) < 0.01:
            continue
        mag = [m + 1e-12 for m in _rfft_mags_stdlib(
            [frame[i] * window[i] for i in range(n)])]
        band = [(k * SR / n, mag[k]) for k in range(len(mag))
                if 80 <= k * SR / n <= 8000]
        mvals = [m for _f, m in band]
        flats.append(math.exp(sum(math.log(m) for m in mvals) / len(mvals))
                     / (sum(mvals) / len(mvals)))
        cents.append(sum(f * m for f, m in band) / sum(mvals))
        def _sign(v):
            return 1 if v > 0 else (-1 if v < 0 else 0)
        zcrs.append(sum(1 for i in range(1, n)
                        if _sign(frame[i]) != _sign(frame[i - 1])) / (n - 1))
    if len(flats) < 8:
        return None
    cent_mean = sum(cents) / len(cents)
    cent_cv = (math.sqrt(sum((v - cent_mean) ** 2 for v in cents)
                         / len(cents)) / max(1.0, cent_mean))
    flats_sorted = sorted(flats)
    flat_p90 = flats_sorted[min(len(flats_sorted) - 1,
                                int(0.90 * len(flats_sorted)))]
    zcr_med = sorted(zcrs)[len(zcrs) // 2]
    if zcr_med > 0.40:
        return 'không phải tiếng nói (nhiễu trắng/xì)'
    if env_cv < 0.06 and cent_cv < 0.06:
        return 'không phải tiếng nói (âm đơn điệu/nhiễu hằng)'
    if env_cv < 0.06 and flat_p90 < 0.002:
        return 'không phải tiếng nói (âm đơn tần)'
    return None


def _tts_speech_likeness_problem(audio):
    """Reject non-speech audio passing as a voice clip, or None.

    Coverage/duration alone let a pure 440Hz tone (or chirp, white
    noise, DC offset) complete as "voiceover" for any text -- the same
    clip validated for two different lines. Word-level proof needs ASR
    back-transcription (model cost per clip; not claimed here), but
    speech has syllabic envelope variation and a moving spectral
    centroid that tones/noise lack. Thresholds are extreme-only
    (envelope CV and centroid CV both <0.06 over >=0.8s; spectral
    flatness p90 <0.002 with a flat envelope; median ZCR >0.40) so a
    real Edge/gTTS read -- even monotone -- is never the casualty:
    failing here evicts the cache and a retry would regenerate the
    same legit clip into the same wall.
    """
    try:
        import numpy as np
    except ImportError:
        return _tts_speech_likeness_problem_stdlib(audio)
    a = np.asarray(audio, dtype=np.float64)
    if len(a) < SR // 2:
        return None
    peak = float(np.abs(a).max()) if len(a) else 0.0
    if peak <= 0:
        return None  # silence is the caller's gate
    # DC / constant offset: audible RMS, no waveform at all.
    if abs(float(a.mean())) > 0.3 * peak and float(a.std()) < 0.1 * peak:
        return 'không phải tiếng nói (âm thanh hằng/DC)'
    dur = len(a) / SR
    if dur < 0.8:
        return None  # one short word can be a near-steady vowel
    # Syllabic envelope: 0.1s RMS windows over the audible span.
    win = SR // 10
    env = np.array([np.sqrt(np.mean(a[i:i + win] ** 2))
                    for i in range(0, len(a) - win + 1, win)])
    env = env[env > 0.01]
    if len(env) < 4:
        return None
    env_cv = float(env.std() / max(1e-9, env.mean()))
    # Spectral shape per 46ms frame (audible frames only).
    n, hop = 2048, 1024
    window = np.hanning(n)
    freqs = np.fft.rfftfreq(n, 1.0 / SR)
    band = (freqs >= 80) & (freqs <= 8000)
    flats, cents, zcrs = [], [], []
    for start in range(0, len(a) - n + 1, hop):
        frame = a[start:start + n]
        if np.sqrt(np.mean(frame ** 2)) < 0.01:
            continue
        mag = np.abs(np.fft.rfft(frame * window)) + 1e-12
        m, fr = mag[band], freqs[band]
        flats.append(float(np.exp(np.mean(np.log(m))) / np.mean(m)))
        cents.append(float((fr * m).sum() / m.sum()))
        zcrs.append(float(np.mean(np.abs(np.diff(np.sign(frame))) > 0)))
    if len(flats) < 8:
        return None
    cents = np.array(cents)
    cent_cv = float(cents.std() / max(1.0, cents.mean()))
    flat_p90 = float(np.percentile(flats, 90))
    zcr_med = float(np.median(zcrs))
    if zcr_med > 0.40:
        return 'không phải tiếng nói (nhiễu trắng/xì)'
    if env_cv < 0.06 and cent_cv < 0.06:
        return 'không phải tiếng nói (âm đơn điệu/nhiễu hằng)'
    if env_cv < 0.06 and flat_p90 < 0.002:
        return 'không phải tiếng nói (âm đơn tần)'
    return None


def _validate_tts_clip(path, text, label='Giọng đọc', audio=None):
    """Fail closed on a silent/truncated/overlong TTS clip; evict cache.

    _valid_audio() is size-only, so a silent MP3, a 0.3s beep for a
    120-char line, one silent clause inside a loud concatenation, or a
    stale overlong clip for a short line all used to complete. The
    duration floor/cap are deliberately conservative (alnum/35 floor;
    alnum/3+2s cap -- real TTS at -50% rate still reads ~5-7 alnum/s)
    so they only catch gross truncation/wrong audio, never a legit
    fast/slow read. Sub-window coverage catches a missing clause kept
    at full duration by silence. Eviction matters: without it every
    retry reuses the same bad cached clip and fails identically.
    """
    path = Path(path)
    if audio is None:
        try:
            audio = decode(path)
        except Exception as exc:
            _evict_tts_cache(path)
            raise QualityGateError(
                f'{label} hỏng, đã xóa cache; bấm Thử lại để tạo lại giọng.') from exc
    # ci_check runs before dependencies are installed (build #85):
    # this gate must not hard-require numpy, same rule as
    # validate_voice_wav. Stdlib stats, exact same thresholds.
    try:
        import numpy as np
    except ImportError:
        np = None
    if np is not None:
        peak = float(np.abs(audio).max()) if len(audio) else 0.0
    else:
        peak = max((abs(float(v)) for v in audio), default=0.0)
    dur = len(audio) / SR
    alnum = sum(ch.isalnum() for ch in str(text or ''))

    def _rms(a, b):
        window = audio[int(a * SR):max(int(b * SR), int(a * SR) + 1)]
        if not len(window):
            return 0.0
        if np is not None:
            return float(np.sqrt(np.mean(np.square(window))))
        import math as _math
        return _math.sqrt(sum(float(v) * float(v) for v in window)
                          / len(window))

    fraction, interior_run, count = _subwindow_coverage(
        _rms, 0.0, dur, threshold=0.005)
    # Padding: >1s of silence before/after the speech means the clip is
    # mostly not this line (stale/wrong audio), even at a legal length.
    first = last = None
    for k in range(count):
        a, b = dur * k / count, dur * (k + 1) / count
        if _rms(a, b) > 0.005:
            if first is None:
                first = a
            last = b
    lead = first if first is not None else dur
    trail = dur - last if last is not None else dur
    problem = None
    if peak < 0.005:
        problem = 'im lặng'
    elif dur < alnum / 35.0:
        problem = 'bị cắt cụt'
    elif dur > max(4.0, alnum / 3.0 + 2.0):
        problem = 'dài bất thường so với nội dung (có thể là audio cũ/sai câu)'
    elif not _coverage_ok(fraction, interior_run, count, dur):
        problem = (f'thiếu tiếng ở phần lớn câu '
                   f'(độ phủ {fraction:.0%}, khoảng lặng giữa câu '
                   f'{interior_run:.1f}s)')
    elif lead > 1.0 or trail > 1.5:
        problem = 'lặng đầu/cuối quá dài (có thể là audio cũ/sai câu)'
    else:
        # Content proof, speech-likeness tier: a tone/chirp/noise clip
        # at legal duration+coverage is not a voice reading this line.
        problem = _tts_speech_likeness_problem(audio)
    if problem:
        _evict_tts_cache(path)
        raise QualityGateError(
            f'{label} {problem} '
            f'({dur:.2f}s cho {alnum} ký tự đọc), đã xóa cache; '
            'không xuất video thiếu giọng. Bấm Thử lại để tạo lại giọng.')
    return dur


def synth(text, voice, out, tries=5, voices=None, log=None, label='Giọng đọc', lang=None, prefer_gtts=False, tuning=None, cached_voice=None, gender=None, force_voice=None):
    """Tạo giọng đọc cho một câu; dùng lại cache, chia đoạn dài, đổi giọng khi lỗi.

    Trả về SET mọi giọng thực tế đã dùng trong clip (một câu dài chia
    đoạn có thể lẫn giọng Edge dự phòng/gTTS giữa các đoạn; trả chỉ
    giọng đoạn cuối từng khiến gate nhất quán của build_dub không thấy
    phần lẫn -- P0-4). File `out` hợp lệ sẵn có được dùng lại nguyên
    vẹn, nên bấm Thử lại sẽ chạy tiếp từ câu chưa xong.

    force_voice: redo cả câu trong đúng một giọng đã khóa (giọng Edge
    hoặc marker gTTS). Cache toàn câu/từng đoạn chỉ được dùng lại khi
    set giọng đã ghi đúng bằng {force_voice}; đoạn cache lẫn giọng
    khác bị xóa và tạo lại, không nối tiếp audio lẫn giọng.
    """
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    cand = list(dict.fromkeys(voices)) if voices else _candidates_for_voice(voice)
    lang = lang or _lang_for_voices(cand or [voice])
    gender = gender or _voice_gender(lang, voice) or _voice_gender(lang, cand[0] if cand else None) or 'female'
    if lang:
        if lang not in VOICES: raise ValueError(f'Ngôn ngữ giọng đọc không hỗ trợ: {lang}')
        cand=[v for v in cand if v.startswith(VOICE_LOCALES[lang]+'-') and _voice_gender(lang, v) == gender]
        if not cand: cand = _voice_candidates(lang, gender)
    state = _tts_job_state(prefer_gtts)
    marker = _gtts_marker(lang, gender) if lang else None
    extra_markers = {marker} | ({PIPER_MARKER} if _piper_applicable(lang, gender) else set())
    if force_voice:
        if force_voice == PIPER_MARKER:
            if not _piper_applicable(lang, gender):
                raise ValueError(f'Giọng Piper ép buộc không khớp ngôn ngữ/giới: {force_voice}')
            state['prefer_piper'] = True
        elif str(force_voice).startswith('gtts-'):
            if force_voice != marker:
                raise ValueError(f'Giọng gTTS ép buộc không khớp ngôn ngữ/giới: {force_voice}')
            state['prefer_gtts'] = True
        elif force_voice in cand:
            cand = [force_voice]
        else:
            # Fail closed: never silently redo in a different voice
            # than the one the consistency gate locked.
            raise ValueError(f'Giọng ép buộc không thuộc ứng viên cùng giới: {force_voice}')
    cached_voices = _voice_set(cached_voice)
    if _valid_audio(out) and cached_voices and (
            (force_voice and cached_voices != {force_voice})
            or any(v not in cand and v not in extra_markers for v in cached_voices)):
        # Cache cũ có thể chứa giọng khác giới/lẫn giọng do lỗi dự
        # phòng trước đây; xóa cả đoạn con để retry không nối lại.
        _evict_tts_cache(out)
        cached_voices = set()
    if _valid_audio(out) and not cached_voices:
        # A cached clip with no recorded voice must never be reused on a
        # guessed voice: it may be the other gender/backend from an old
        # run (clause parts whose .voice file was lost hit exactly this).
        # Evict and regenerate so the voice is known and consistent.
        _evict_tts_cache(out)
    if _valid_audio(out):
        # A cached clip is only size-checked; decode-verify it is neither
        # silent nor grossly truncated for this text before trusting it
        # (one silent clause used to hide inside a loud concatenation).
        _validate_tts_clip(out, text, label)
        # Cache không tự cho biết giọng đã tạo; caller có file .voice thì
        # truyền vào để không ghi đè dấu gTTS bằng giọng Edge đầu danh sách.
        if cached_voices:
            if any(v.startswith('gtts-') for v in cached_voices):
                state['prefer_gtts'] = True
            if PIPER_MARKER in cached_voices:
                state['prefer_piper'] = True
            return set(cached_voices)
        return ({PIPER_MARKER} if state.get('prefer_piper') else
                {marker} if state['prefer_gtts'] and marker else {cand[0]})
    chunks = _tts_chunks(text)
    if not chunks or not re.search(r'[^\W_]', text, re.UNICODE):
        raise RuntimeError(f'{label} không có nội dung đọc được (chỉ có dấu câu/ký tự đặc biệt).')
    if len(chunks) == 1:
        used = _synth_chunk(chunks[0], cand, out, tries, log, label, lang=lang, prefer_gtts=state, tuning=tuning, gender=gender)
        _validate_tts_clip(out, chunks[0], label)
        _tts_pause()
        return _voice_set(used)
    parts = []
    used_voices = set()
    last_voice = (PIPER_MARKER if state.get('prefer_piper')
                  else marker if state['prefer_gtts'] and marker else cand[0])
    for idx, chunk in enumerate(chunks):
        digest = hashlib.sha256(chunk.encode('utf-8')).hexdigest()[:12]
        part = out.with_name(f'{out.stem}.part{idx + 1}-{digest}.mp3')
        part_voice = part.with_name(part.name + '.voice')
        saved_part_voices = _read_voice_file(part_voice) \
            if part_voice.is_file() else set()
        if saved_part_voices and (
                (force_voice and saved_part_voices != {force_voice})
                or any(v not in cand and v != marker
                       for v in saved_part_voices)):
            part.unlink(missing_ok=True); part_voice.unlink(missing_ok=True)
            saved_part_voices = set()
        if _valid_audio(part) and not saved_part_voices:
            # Cached part with no recorded voice: unknown backend/
            # gender, never reuse it on a guessed voice.
            part.unlink(missing_ok=True); part_voice.unlink(missing_ok=True)
        if _valid_audio(part):
            used_voices |= saved_part_voices
            if any(v.startswith('gtts-') for v in saved_part_voices):
                state['prefer_gtts'] = True
            if PIPER_MARKER in saved_part_voices:
                state['prefer_piper'] = True
            if len(saved_part_voices) == 1:
                last_voice = next(iter(saved_part_voices))
        else:  # đoạn đã xong từ lần chạy trước được giữ lại ở trên
            rotated = cand[cand.index(last_voice):] + cand[:cand.index(last_voice)] if last_voice in cand else cand
            used = _synth_chunk(chunk, rotated, part, tries, log,
                                 f'{label} (đoạn {idx + 1}/{len(chunks)})',
                                 lang=lang, prefer_gtts=state, tuning=tuning, gender=gender)
            used_voices |= _voice_set(used)
            last_voice = used
            _write_voice_file(part_voice, used)
            _tts_pause()
        _validate_tts_clip(part, chunk, f'{label} (đoạn {idx + 1}/{len(chunks)})')
        parts.append(part)
    _concat_mp3(parts, out)
    return used_voices

def decode(path, tempo=1.0, cwd=None, stream_index=None):
    cmd = ['ffmpeg', '-v', 'error', '-i', str(path)]
    if stream_index is not None:
        # Same audio stream the render/admission picked (first audio),
        # not ffmpeg's default-best, which can differ on multi-track
        # sources and put a different track under the dub.
        cmd += ['-map', f'0:{int(stream_index)}']
    if abs(tempo - 1) > 0.01:
        cmd += ['-filter:a', f'atempo={tempo:.3f}']
    cmd += ['-f', 's16le', '-ar', str(SR), '-ac', '1', '-']
    raw = run(cmd, cwd, timeout=300)
    try:
        import numpy as np
    except ImportError:
        # Pre-dependency CI only (build #85): return stdlib samples;
        # _validate_tts_clip handles both. Production bundle always
        # ships numpy, so render-path callers keep the ndarray.
        import array as _array
        samples = _array.array('h')
        samples.frombytes(raw[:len(raw) - (len(raw) % 2)])
        if _array.array('h', [1]).tobytes() != b'\x01\x00':
            samples.byteswap()  # ffmpeg s16le is little-endian
        return _array.array('f', (v / 32768.0 for v in samples))
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def duration(path):
    out = run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', str(path)])
    return float(out.decode().strip())



def build_dub(source, segs, lang, gender, bg_volume, work, out_wav, log, tick=lambda *args: None, voice_profile='natural', voice_rate=None, voice_pitch=None, voice_volume=None, locked_voice=None, checkpoint=None):
    """Tạo wav lồng tiếng; TTS song song có giới hạn, trộn theo thứ tự gốc."""
    segs = normalize_segments(segs, resplit=False)
    if not _speech_segments(segs):
        # Dub requested but nothing speakable: previously this produced a
        # background-only WAV and the job completed without voiceover.
        raise QualityGateError('Lồng tiếng đã bật nhưng không có câu thoại nào '
                               'để đọc; kiểm tra nhận lời/dịch rồi thử lại.')
    work = Path(work)
    total = duration(source)
    # ci_check runs before dependencies are installed (build #85):
    # qa gates call build_dub expecting QualityGateError on bad
    # clips, so mixing must not crash on missing numpy there.
    # Stdlib array mixing below mirrors the numpy path; the
    # production bundle always ships numpy and keeps the fast path.
    try:
        import numpy as np
    except ImportError:
        np = None
    from concurrent.futures import ThreadPoolExecutor, as_completed
    if np is not None:
        mix = np.zeros(int(total * SR) + SR, dtype=np.float32)
    else:
        import array as _array
        mix = _array.array('f', bytes(4 * (int(total * SR) + SR)))
    try:
        bg_volume = float(bg_volume)
    except (TypeError, ValueError):
        bg_volume = -1.0
    if not 0.0 <= bg_volume <= 1.0:
        raise QualityGateError(
            f'Âm lượng nền gốc không hợp lệ ({bg_volume}); '
            'không xuất video sai âm lượng đã chọn.')
    # Decode background audio while network TTS is in flight. Only
    # when background was actually requested: bg_volume=0 used to
    # decode anyway, and a decode failure was logged as "no original
    # audio" and the job completed without the requested background
    # bed (corrupt audio track / decode timeout looked identical).
    bg_pool = ThreadPoolExecutor(max_workers=1)
    _bg_probe = probe_media(source)
    _bg_index = _bg_probe.get('aindex')
    if bg_volume > 0 and _bg_probe.get('has_video') and _bg_index is None:
        bg_pool.shutdown(wait=False)
        raise QualityGateError(
            'Đã chọn giữ âm thanh gốc làm nền nhưng video không có '
            'luồng âm thanh; không xuất video thiếu nền. '
            'Đặt âm lượng nền về 0 nếu video thật sự không có tiếng.')
    if bg_volume > 0 and _bg_index is not None:
        bg_future = bg_pool.submit(decode, source, stream_index=_bg_index)
    elif bg_volume > 0:
        bg_future = bg_pool.submit(decode, source)
    else:
        bg_future = None
    tuning = voice_tuning(voice_profile, voice_rate, voice_pitch, voice_volume)
    gender = 'male' if gender == 'male' else 'female'
    # Locked voice first, then the remaining same-gender candidates
    # (P1-10): locking to [locked_voice] alone made the en same-gender
    # fallbacks unreachable, so one overloaded voice downgraded the
    # whole video to gTTS instead of rotating. The consistency gate
    # below still unifies any mid-video switch to one voice.
    if locked_voice and _voice_gender(lang, locked_voice) == gender:
        candidates = [locked_voice] + [
            v for v in _voice_candidates(lang, gender, profile=voice_profile)
            if v != locked_voice]
    else:
        candidates = _voice_candidates(lang, gender, profile=voice_profile)
    log(f"Giọng đã chọn: {'nam' if gender == 'male' else 'nữ'} ({lang}); giọng Edge chính: {candidates[0]}. Dự phòng cùng giới: {', '.join(candidates[1:]) or 'không có (chỉ một giọng)'}."
)
    tts_state = _tts_job_state()
    shared = os.environ.get('VDT_TTS_CACHE')
    cache_dir = Path(shared) if shared else work / 'tts_cache'
    cache_dir.mkdir(parents=True, exist_ok=True)
    items = []
    for i, seg in enumerate(segs):
        text = re.sub(r'\s+', ' ', str(seg['text'] or '')).strip()
        if not re.search(r'[^\W_]', text, re.UNICODE):
            items.append((i, seg, text, None, set(), False, None))
            continue
        plan = prosody_plan(text, voice_profile, i, len(segs), tuning)
        digest = hashlib.sha256(
            f"tts-v5-prosody|{lang}|{gender}|{candidates[0]}|{voice_profile}|{plan}|{text}".encode('utf-8')
        ).hexdigest()[:20]
        # No sentence index in the name: identical text/voice is reusable
        # across jobs through the shared cache.
        clip = cache_dir / f'tts_{lang}_{digest}.mp3'
        was_cached = _valid_audio(clip)
        voice_file = clip.with_name(clip.name + '.voice')
        saved_voices = set()
        if was_cached and not voice_file.is_file():
            # Never guess the voice of a cached clip: regenerate it.
            clip.unlink(missing_ok=True); was_cached = False
        if was_cached and voice_file.is_file():
            # .voice may encode a SET (mixed-voice line); any foreign
            # voice in the set poisons the whole cached clip.
            saved_voices = _read_voice_file(voice_file)
            if saved_voices and any(
                    v not in candidates and v != _gtts_marker(lang, gender)
                    and v != PIPER_MARKER
                    for v in saved_voices):
                clip.unlink(missing_ok=True); voice_file.unlink(missing_ok=True)
                was_cached = False; saved_voices = set()
            if any(v.startswith('gtts-') for v in saved_voices):
                tts_state['prefer_gtts'] = True
            if PIPER_MARKER in saved_voices:
                tts_state['prefer_piper'] = True
        if was_cached:
            # LRU touch: cache eviction (paths.evict_caches) orders by
            # mtime, so a hit must refresh it or a clip reused by every
            # batch looks ancient and is evicted first.
            for _f in (clip, voice_file):
                try:
                    os.utime(_f)
                except Exception:
                    pass
        items.append((i, seg, text, clip, saved_voices, was_cached, plan))

    if tts_state.get('prefer_gtts'):
        unified = []
        for (i, seg, text, clip, saved_voices, was_cached, plan) in items:
            if clip is not None and was_cached and saved_voices and not all(
                    v.startswith('gtts-') for v in saved_voices):
                # Keep the shared Edge clip for other jobs; synth this
                # job's gTTS variant under its own cache name.
                gclip = clip.with_name(clip.stem + '-gtts.mp3')
                gfile = gclip.with_name(gclip.name + '.voice')
                gvoices = _read_voice_file(gfile) if gfile.is_file() else set()
                gcached = _valid_audio(gclip) and \
                    gvoices == {_gtts_marker(lang, gender)}
                if gcached:
                    for _f in (gclip, gfile):
                        try:
                            os.utime(_f)
                        except Exception:
                            pass
                unified.append((i, seg, text, gclip,
                                gvoices if gcached else set(), gcached, plan))
            else:
                unified.append((i, seg, text, clip, saved_voices, was_cached, plan))
        items = unified

    def synth_item(item, clip_override=None, voices_override=None, force_voice=None):
        """Synthesize one line; return (i, clip, used_voice_SET, was_cached).

        The set is the union over every clause/part of the line, so a
        line that mixes voices internally is visible to the gate below
        instead of reporting only its last clause's voice (P0-4).
        force_voice redoes the WHOLE line in the locked voice: cached
        whole/clause/part audio is reused only when its recorded voice
        set is exactly {force_voice}.
        """
        i, seg, text, clip, saved_voices, was_cached, plan = item
        saved_voices = _voice_set(saved_voices)
        marker = _gtts_marker(lang, gender)
        # Start from the voice already locked for this video, not from
        # candidate[0] again: per-line fallback rotation (en has 3
        # same-gender voices) otherwise mixes Edge voices line to line.
        if force_voice and not str(force_voice).startswith('gtts-') and force_voice != PIPER_MARKER:
            cand_local = [force_voice]
        elif voices_override:
            cand_local = list(voices_override)
        else:
            cand_local = list(candidates)
        if force_voice and str(force_voice).startswith('gtts-'):
            tts_state['prefer_gtts'] = True
        if force_voice == PIPER_MARKER:
            tts_state['prefer_piper'] = True
        _actual = tts_state.get('actual_voice')
        if not voices_override and not force_voice and _actual in cand_local:
            cand_local = cand_local[cand_local.index(_actual):] + \
                cand_local[:cand_local.index(_actual)]
        if was_cached and saved_voices and (
                (force_voice and saved_voices != {force_voice})
                or (voices_override
                    and not saved_voices <= set(cand_local))):
            was_cached, saved_voices = False, set()
        if clip_override is not None:  # voice-unify redo: same clauses/pauses
            clip, was_cached, saved_voices = clip_override, False, set()
            _vf = clip.with_name(clip.name + '.voice')
            if _valid_audio(clip):
                _sv = _read_voice_file(_vf) if _vf.is_file() else set()
                if force_voice:
                    _accept = _sv == {force_voice}
                else:
                    _accept = bool(_sv) and all(
                        v in cand_local or v == marker for v in _sv)
                if _accept:
                    was_cached, saved_voices = True, _sv
                else:
                    # Cached redo clip is mixed/unknown/wrong-voice:
                    # evict it WITH its clause/part files so the redo
                    # regenerates the whole line instead of rejoining
                    # the same mixed parts on every retry.
                    _evict_tts_cache(clip)
        if clip is None:
            return i, None, None, was_cached
        if was_cached and saved_voices:
            used = set(saved_voices)
        elif plan and len(plan['clauses']) > 1:
            parts, used = [], set()
            for ci, clause in enumerate(plan['clauses']):
                part = clip.with_name(f'{clip.stem}.clause{ci}.mp3')
                part_voice_file = part.with_name(part.name + '.voice')
                part_cached_voices = (_read_voice_file(part_voice_file)
                                      if part_voice_file.is_file() else set())
                if part_cached_voices and (
                        (force_voice and part_cached_voices != {force_voice})
                        or any(v not in cand_local and v != marker
                               for v in part_cached_voices)):
                    part.unlink(missing_ok=True)
                    part_voice_file.unlink(missing_ok=True)
                    part_cached_voices = set()
                if _valid_audio(part) and not part_cached_voices:
                    # Clause part with no recorded voice: never reuse.
                    part.unlink(missing_ok=True)
                    part_voice_file.unlink(missing_ok=True)
                clause_used = synth(clause, cand_local[0], part, voices=cand_local, log=log,
                             label=f'Lồng tiếng câu {i + 1} đoạn {ci + 1}', lang=lang,
                             prefer_gtts=tts_state, tuning=(plan.get('clause_tunings') or [plan['tuning']])[ci],
                             cached_voice=part_cached_voices or None,
                             gender=gender, force_voice=force_voice)
                used |= _voice_set(clause_used)
                _write_voice_file(part_voice_file, clause_used)
                parts.append(part)
                if ci < len(plan['clauses']) - 1:
                    silence = clip.with_name(f"{clip.stem}.silence{ci}-{plan['clause_pause_ms']}.mp3")
                    if not _valid_audio(silence):
                        run(['ffmpeg','-y','-v','error','-f','lavfi','-i','anullsrc=r=44100:cl=mono','-t',str(plan['clause_pause_ms']/1000),'-codec:a','libmp3lame','-q:a','4',str(silence)])
                    parts.append(silence)
            _concat_mp3(parts, clip)
        else:
            used = _voice_set(synth(text, cand_local[0], clip, voices=cand_local, log=log,
                         label=f'Lồng tiếng câu {i + 1}/{len(segs)}', lang=lang,
                         prefer_gtts=tts_state, tuning=(plan or {}).get('tuning', tuning),
                         cached_voice=saved_voices or None, gender=gender,
                         force_voice=force_voice))
        if not (was_cached and saved_voices):
            _write_voice_file(clip.with_name(clip.name + '.voice'), used)
        return i, clip, used, was_cached

    workers = int(_env_float('VDT_TTS_WORKERS', 3, 1, 4))
    results = {}
    # Backend lock: synthesize the first uncached line alone so the
    # Edge-vs-gTTS decision is made once, before parallel workers race and
    # mix two voices inside one video/batch.
    _probe = next((it for it in items if it[3] is not None and not (it[5] and it[4])), None)
    _probe_done = set()
    if checkpoint:
        checkpoint()  # cancel before spending TTS calls, not after line 1
    if _probe is not None:
        _pi, _pclip, _pused, _pw = synth_item(_probe)
        _pused = _voice_set(_pused)
        results[_pi] = (_pclip, _pused); _probe_done.add(_pi)
        if len(_pused) == 1:
            tts_state['actual_voice'] = next(iter(_pused))
            log(f"Giọng thực tế đã khóa cho cả video/lô: {tts_state['actual_voice']}.")
        elif _pused:
            # Mixed inside the probe line itself: no single voice to
            # lock; the union gate below redoes the whole line.
            log(f"Câu đầu lẫn giọng {sorted(_pused)}; sẽ tạo lại cả câu "
                'trong một giọng ở bước thống nhất.')
    completed = len(_probe_done)
    reused = 0
    # Dedupe identical clip paths before parallel synth (same line repeated
    # in one video must not race workers on one shared-cache file).
    _probe_clips = {str(items[i][3]) for i in _probe_done if items[i][3] is not None}
    for _it in items:
        if _it[0] not in _probe_done and _it[3] is not None and str(_it[3]) in _probe_clips:
            results[_it[0]] = results[next(iter(_probe_done))]
            _probe_done.add(_it[0])
    completed = len(_probe_done)
    _by_clip = {}
    for _it in items:
        if _it[0] in _probe_done:
            continue
        _key = str(_it[3]) if _it[3] is not None else f'none-{_it[0]}'
        _by_clip.setdefault(_key, []).append(_it)
    _unique = [group[0] for group in _by_clip.values()]
    _synth_exc = None
    try:
        with ThreadPoolExecutor(max_workers=min(workers, max(1, len(_unique)))) as pool:
            futures = {pool.submit(synth_item, item): item for item in _unique}
            for fut in as_completed(futures):
                i, clip, used, was_cached = fut.result()
                used = _voice_set(used)
                group = _by_clip[str(clip) if clip is not None else f'none-{i}']
                for _dup in group:
                    results[_dup[0]] = (clip, used)
                completed += len(group)
                reused += len(group) if was_cached else 0
                if len(used) == 1 and \
                        tts_state.get('actual_voice') != next(iter(used)):
                    tts_state['actual_voice'] = next(iter(used))
                    log(f"Giọng thực tế đang dùng: {tts_state['actual_voice']} ({'nam' if gender == 'male' else 'nữ'} đã chọn).")
                elif len(used) > 1:
                    log(f"Câu {i + 1} lẫn giọng {sorted(used)} trong cùng "
                        'câu; sẽ tạo lại cả câu ở bước thống nhất.')
                log(f'Lồng tiếng {completed}/{len(segs)} câu'
                    + (' (dùng lại bản đã tạo trước đó)' if was_cached else ''))
                tick(completed, len(segs))
    except BaseException as _exc:  # re-raised after bg handling below
        _synth_exc = _exc
    if bg_future is not None:
        try:
            bg = bg_future.result()
        except Exception as _bg_exc:
            bg_pool.shutdown(wait=False)
            if _synth_exc is None:
                raise QualityGateError(
                    'Không đọc được âm thanh gốc để làm nền '
                    f'({type(_bg_exc).__name__}); không xuất video '
                    'thiếu nền đã chọn. Bấm Thử lại, hoặc đặt âm '
                    'lượng nền về 0.') from _bg_exc
            bg = None
        if bg is not None:
            if not len(bg):
                bg_pool.shutdown(wait=False)
                if _synth_exc is None:
                    raise QualityGateError(
                        'Âm thanh gốc làm nền trống; không xuất video '
                        'thiếu nền đã chọn. Đặt âm lượng nền về 0 nếu '
                        'video thật sự không có tiếng.')
            elif np is not None:
                bg = bg * bg_volume
                mix[:min(len(bg), len(mix))] += bg[:len(mix)]
            else:
                for _i in range(min(len(bg), len(mix))):
                    mix[_i] += bg[_i] * bg_volume
    bg_pool.shutdown(wait=False)
    if _synth_exc is not None:
        raise _synth_exc
    # Voice-consistency gate on the UNION of per-line voice sets.
    # Each line reports every voice inside it (parts/clauses), so
    # mixing within one line is gated exactly like mixing across
    # lines (P0-4). Edge can fail mid-video/mid-line after early
    # parts succeeded, leaving Edge + gTTS -- Luis's 2026-12-22
    # report. A mixed/off-voice line is redone WHOLE in the locked
    # voice (force_voice), never patched part by part.
    def _used_union():
        union = set()
        for _c, _u in results.values():
            union |= _voice_set(_u)
        return union

    for _i, (_c, _u) in results.items():
        if _c is not None and not _voice_set(_u):
            raise QualityGateError(
                f'Không xác định được giọng của câu {_i + 1}; không '
                'xuất video có thể lẫn giọng. Bấm Thử lại.')
    _marker = (PIPER_MARKER if PIPER_MARKER in _used_union()
               else _gtts_marker(lang, gender))
    _used_voices = _used_union()
    if (PIPER_MARKER in _used_voices
            or any(v.startswith('gtts-') for v in _used_voices)) and \
            len(_used_voices) > 1:
        log('Phát hiện lẫn giọng Edge/gTTS/Piper trong cùng video; tạo lại các '
            'câu chưa thuần gTTS bằng gTTS để thống nhất một giọng từ '
            'đầu tới cuối.')
        if _marker == PIPER_MARKER:
            tts_state['prefer_piper'] = True
        else:
            tts_state['prefer_gtts'] = True
        _redo = {}
        for item in items:
            i, seg, text, clip, saved_voices, was_cached, plan = item
            clip_now, used_now = results.get(i, (None, None))
            used_now = _voice_set(used_now)
            if clip_now is None or used_now == {_marker}:
                continue
            key = str(clip_now)
            if key not in _redo:
                gclip = clip_now.with_name(clip_now.stem + ('-piper.mp3' if _marker == PIPER_MARKER else '-gtts.mp3'))
                # Redo through synth_item so multi-clause lines keep their
                # clause pauses/prosody instead of one flat gTTS read.
                _gi, _gclip, used_g, _gw = synth_item(
                    item, clip_override=gclip, force_voice=_marker)
                used_g = _voice_set(used_g)
                # Re-check the redo itself: with GTTS_FALLBACK=0 (or a
                # stale Edge clause part) the redo can come back Edge
                # or still mixed; that must fail closed, not ship the
                # mix the gate was trying to remove.
                if used_g != {_marker}:
                    _evict_tts_cache(gclip)
                    raise QualityGateError(
                        'Không thống nhất được một giọng dự phòng gTTS/Piper cho cả '
                        f'video (câu {i + 1} tạo lại vẫn dùng '
                        f'{sorted(used_g)}); không xuất video lẫn giọng. '
                        'Bấm Thử lại.')
                _write_voice_file(
                    gclip.with_name(gclip.name + '.voice'), used_g)
                _redo[key] = (gclip, used_g)
            results[i] = _redo[key]
        _used_voices = _used_union()
        if _used_voices != {_marker}:
            raise QualityGateError(
                'Sau khi tạo lại giọng dự phòng video vẫn lẫn giọng '
                f'{sorted(_used_voices)}; không xuất video lẫn giọng. '
                'Bấm Thử lại.')
    # Same consistency rule within Edge: cached/fallback lines (or a
    # line mixed internally) in a different same-gender Edge voice
    # (en) must be redone whole in the locked voice -- the locked/
    # profile voice when it is tied for most-used, otherwise the
    # majority voice the video actually settled on -- never mixed.
    from collections import Counter as _Counter
    _edge_counts = _Counter()
    for _c, _u in results.values():
        for _v in _voice_set(_u):
            if not _v.startswith('gtts-') and _v != PIPER_MARKER:
                _edge_counts[_v] += 1
    if len(_edge_counts) > 1:
        _top = max(_edge_counts.values())
        _tied = [v for v, c in _edge_counts.items() if c == _top]
        _majority = candidates[0] if candidates[0] in _tied else min(
            _tied, key=lambda v: candidates.index(v)
            if v in candidates else len(candidates))
        log(f'Phát hiện lẫn giọng Edge {sorted(_edge_counts)} trong '
            f'cùng video; tạo lại các câu lệch/lẫn bằng {_majority} để '
            'thống nhất một giọng từ đầu tới cuối.')
        _redo_edge = {}
        for item in items:
            i, seg, text, clip, saved_voices, was_cached, plan = item
            clip_now, used_now = results.get(i, (None, None))
            used_now = _voice_set(used_now)
            if clip_now is None or used_now == {_majority}:
                continue
            key = str(clip_now)
            if key not in _redo_edge:
                uclip = clip_now.with_name(
                    clip_now.stem + f'-unify-{_majority}.mp3')
                _ui, _uclip, used_u, _uw = synth_item(
                    item, clip_override=uclip, force_voice=_majority)
                used_u = _voice_set(used_u)
                if used_u != {_majority}:
                    _evict_tts_cache(uclip)
                    raise QualityGateError(
                        'Không thống nhất được một giọng đọc cho cả video '
                        f'(câu {i + 1} dùng {sorted(used_u)}); không xuất '
                        'video lẫn giọng. Bấm Thử lại.')
                _redo_edge[key] = (uclip, used_u)
            results[i] = _redo_edge[key]
        _used_voices = _used_union()
        if len(_used_voices) > 1:
            raise QualityGateError(
                'Sau khi thống nhất giọng Edge video vẫn lẫn giọng '
                f'{sorted(_used_voices)}; không xuất video lẫn giọng. '
                'Bấm Thử lại.')
    # Final fail-closed check whatever path was taken above.
    _used_voices = _used_union()
    if len(_used_voices) > 1:
        raise QualityGateError(
            f'Video vẫn lẫn giọng {sorted(_used_voices)}; không xuất '
            'video lẫn giọng. Bấm Thử lại.')
    if reused:
        log(f'Đã dùng lại {reused}/{len(segs)} câu giọng đọc từ cache.')
    # Sequential mix keeps memory bounded and timing deterministic.
    timed = []
    _clip_audio_seen = {}  # decoded-audio hash -> (text, clip)
    for i, seg in enumerate(segs):
        if checkpoint:
            checkpoint()  # pause/cancel between lines, not only at tick
        clip, _used = results.get(i, (None, None))
        if clip is None:
            if re.search(r'[^\W_]', str(seg.get('text') or ''), re.UNICODE):
                raise QualityGateError(
                    f'Lồng tiếng thiếu clip giọng cho câu {i + 1}; '
                    'không xuất video thiếu giọng.')
            timed.append({**seg, 'voice_end': seg['end']})
            continue
        try:
            a = decode(clip)
        except Exception as exc:
            # Corrupt cached clip (size-only cache check passed it):
            # evict so retry regenerates instead of failing forever.
            _evict_tts_cache(clip)
            raise QualityGateError(
                f'Clip giọng câu {i + 1} hỏng, đã xóa cache; '
                'bấm Thử lại để tạo lại giọng.') from exc
        # Every clip that reaches the mix is re-validated on the decoded
        # audio (silent/truncated/overlong/missing-clause coverage), not
        # just fresh synth output: cached and voice-unify-redo clips
        # bypass synth(), and a bad one is evicted with its clause parts
        # so a retry regenerates instead of reusing it forever.
        _validate_tts_clip(clip, seg.get('text') or '',
                           f'Clip giọng câu {i + 1}', audio=a)
        # Identical decoded audio for two different lines is a stale/
        # collided cache clip speaking the wrong sentence: real TTS of
        # different text is never bit-identical. Identical repeated
        # lines legitimately share one clip and are exempt.
        _norm_text = re.sub(r'\s+', ' ',
                            str(seg.get('text') or '')).strip().casefold()
        if len(_norm_text) >= 8:
            if np is not None:
                _pcm = (np.clip(a, -1, 1) * 32767).astype(np.int16).tobytes()
            else:
                import array as _array
                _pcm = _array.array('h', (
                    int(max(-1.0, min(1.0, float(v))) * 32767)
                    for v in a)).tobytes()
            _audio_hash = hashlib.sha256(_pcm).hexdigest()
            _seen = _clip_audio_seen.get(_audio_hash)
            if _seen and _seen[0] != _norm_text:
                _evict_tts_cache(clip)
                _evict_tts_cache(_seen[1])
                raise QualityGateError(
                    f'Clip giọng câu {i + 1} trùng hệt audio của một câu '
                    'khác (cache cũ/sai câu); đã xóa cache, không xuất '
                    'giọng đọc sai nội dung. Bấm Thử lại để tạo lại giọng.')
            _clip_audio_seen[_audio_hash] = (_norm_text, clip)
        # A cached multi-clause clip bypasses synth_item, so one silent
        # clause inside an otherwise loud concatenation was never checked.
        _plan = items[i][6] if i < len(items) else None
        if items[i][5] and _plan and len(_plan.get('clauses') or []) > 1:
            for _ci, _clause in enumerate(_plan['clauses']):
                _part = Path(clip).with_name(
                    f'{Path(clip).stem}.clause{_ci}.mp3')
                if _part.is_file():
                    try:
                        _validate_tts_clip(
                            _part, _clause, f'Clip giọng câu {i + 1} đoạn {_ci + 1}')
                    except QualityGateError:
                        Path(clip).unlink(missing_ok=True)
                        Path(str(clip) + '.voice').unlink(missing_ok=True)
                        raise
        nxt = segs[i + 1]['start'] if i + 1 < len(segs) else total
        # Use the free gap before speeding up: only compress when the next
        # turn actually forces it. Cap atempo at 1.3 for naturalness.
        dur = len(a) / SR
        slot = max(0.5, min(nxt - 0.05, max(float(seg['end']) + 0.4, seg['start'] + dur)) - seg['start'])
        if dur > slot:
            a = decode(clip, min(dur / slot, 1.5))  # avoid cutting words off
        # Per-clip loudness normalize so Edge/gTTS clips match in level.
        if np is not None:
            rms = float(np.sqrt(np.mean(np.square(a)))) if len(a) else 0.0
        else:
            import math as _math
            rms = (_math.sqrt(sum(float(v) * float(v) for v in a) / len(a))
                   if len(a) else 0.0)
        if rms > 1e-4:
            _gain = min(2.5, max(0.4, 0.16 / rms))
            if np is not None:
                a = a * _gain
            else:
                import array as _array
                a = _array.array('f', (float(v) * _gain for v in a))
        # Hard no-overlap guard: a still-too-long clip fades out before the
        # next line instead of stacking voices/subtitles out of sync.
        hard = max(0.3, nxt - seg['start'] - 0.03)
        if len(a) / SR > hard + 0.25:
            # Discarding >0.25s of speech is a missing-voice failure,
            # not a sync adjustment. Fail instead of completing with
            # cut-off words.
            raise QualityGateError(
                f'Giọng câu {i + 1} dài hơn khung thoại '
                f'({len(a) / SR:.1f}s > {hard:.1f}s) và sẽ bị cắt cụt; '
                'không xuất video mất lời. Rút gọn bản dịch/thử lại.')
        if len(a) / SR > hard:
            a = a[:int(hard * SR)].copy()
            fade = min(len(a), int(0.08 * SR))
            if fade and np is not None:
                a[-fade:] *= np.linspace(1.0, 0.0, fade, dtype=np.float32)
            elif fade:
                for _i in range(fade):
                    a[len(a) - fade + _i] *= (
                        1.0 - _i / max(1, fade - 1) if fade > 1 else 0.0)
        st = int(seg['start'] * SR)
        end = min(st + len(a), len(mix))
        if st >= len(mix):
            raise QualityGateError(
                f'Câu {i + 1} nằm ngoài thời lượng video; '
                'không xuất video thiếu giọng/phụ đề câu này.')
        if end > st:
            if np is not None:
                mix[st:end] += a[:end - st]
            else:
                for _i in range(end - st):
                    mix[st + _i] += a[_i]
            timed.append({**seg, 'voice_end': round(end / SR, 3)})
        else:
            timed.append({**seg, 'voice_end': seg['start']})
    if np is not None:
        peak = float(np.abs(mix).max()) if len(mix) else 0.0
    else:
        peak = max((abs(float(v)) for v in mix), default=0.0)
    if peak < 0.01:
        raise QualityGateError('Bản trộn lồng tiếng gần như im lặng; '
                               'không đánh dấu hoàn thành.')
    if peak > 0.98:
        if np is not None:
            mix *= 0.98 / peak
        else:
            import array as _array
            mix = _array.array('f', (float(v) * 0.98 / peak for v in mix))
    with wave.open(str(out_wav), 'wb') as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(SR)
        if np is not None:
            w.writeframes((mix * 32767).astype(np.int16).tobytes())
        else:
            import array as _array
            w.writeframes(_array.array('h', (
                int(max(-1.0, min(1.0, float(v))) * 32767)
                for v in mix)).tobytes())
    return timed


# ---------- 6. Render ----------
# Tùy chọn phụ đề + che chữ gốc. Mọi giá trị đều qua danh sách trắng/kẹp khoảng
# ở normalize_render_options() nên không chèn được filter FFmpeg tùy ý.
# Font phổ biến trên Windows, đều có dấu Romania (ă â î ș ț) + tiếng Việt.
# Danh sách này là gợi ý an toàn khi không dò được font hệ thống; font thật
# trên máy người dùng được bổ sung bởi available_subtitle_fonts().
SUB_FONTS = (
    'Arial Narrow', 'Bahnschrift SemiCondensed', 'Roboto Condensed', 'Arial', 'Segoe UI', 'Tahoma', 'Verdana', 'Calibri', 'Cambria',
    'Candara', 'Constantia', 'Corbel', 'Georgia', 'Trebuchet MS',
    'Times New Roman', 'Courier New', 'Consolas', 'Comic Sans MS',
    'Franklin Gothic Medium', 'Lucida Sans Unicode', 'Microsoft Sans Serif',
    'Palatino Linotype', 'Book Antiqua', 'Century Gothic', 'Garamond',
    'Impact', 'Arial Black', 'Bahnschrift', 'Ebrima', 'Leelawadee UI',
    'Segoe UI Semibold', 'Segoe UI Light', 'Calibri Light', 'Cambria Math',
    'DejaVu Sans', 'DejaVu Serif', 'Noto Sans', 'Roboto', 'Open Sans',
    'Montserrat', 'Inter', 'Lato', 'Poppins', 'Source Sans Pro',
)
# Font ký hiệu/icon không đọc được phụ đề: không bao giờ đưa vào danh sách.
_FONT_DENY = ('wingdings', 'webdings', 'marlett', 'symbol', 'ms outlook',
              'ms reference specialty', 'bookshelf symbol', 'mt extra',
              'holomdl2 assets', 'segoe mdl2 assets', 'segoe fluent icons')
_FONT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .&'_-]{0,63}$")
_FONT_STYLE_SUFFIX = re.compile(
    r'\s+(bold italic|bold|italic|oblique|regular|medium|semibold|demi|'
    r'light|thin|black|heavy|condensed|narrow|book|roman)$', re.I)


def _font_family_from_name(raw):
    """'Arial Bold (TrueType)' / 'segoeuib.ttf' -> 'Arial' / None nếu không an toàn."""
    name = re.sub(r'\s*\((?:true|open)type\)\s*$', '', str(raw or '').strip(), flags=re.I)
    name = re.sub(r'\.(ttf|otf|ttc)$', '', name, flags=re.I)
    # Tên file kiểu Arial-Bold / SegoeUI-Semibold: tách hậu tố kiểu chữ.
    if ' ' not in name and '-' in name:
        name = name.replace('-', ' ')
    prev = None
    while prev != name:
        prev = name
        name = _FONT_STYLE_SUFFIX.sub('', name).strip()
    name = re.sub(r'\s+', ' ', name)
    if not _FONT_NAME_RE.fullmatch(name):
        return None
    if any(d in name.lower() for d in _FONT_DENY):
        return None
    return name


def _discover_system_fonts():
    found = set()
    if os.name == 'nt':
        try:
            import winreg
            for hive, key in ((winreg.HKEY_LOCAL_MACHINE,
                               r'SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts'),
                              (winreg.HKEY_CURRENT_USER,
                               r'SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts')):
                try:
                    with winreg.OpenKey(hive, key) as k:
                        for i in range(winreg.QueryInfoKey(k)[1]):
                            fam = _font_family_from_name(winreg.EnumValue(k, i)[0])
                            if fam:
                                found.add(fam)
                except OSError:
                    pass
        except Exception:
            pass
        dirs = [Path(os.environ.get('WINDIR', r'C:\Windows')) / 'Fonts',
                Path(os.environ.get('LOCALAPPDATA', '')) / 'Microsoft' / 'Windows' / 'Fonts']
    else:
        dirs = [Path('/usr/share/fonts'), Path('/usr/local/share/fonts'),
                Path.home() / '.fonts', Path.home() / '.local/share/fonts']
    for d in dirs:
        try:
            for f in d.rglob('*'):
                if f.suffix.lower() in ('.ttf', '.otf', '.ttc'):
                    fam = _font_family_from_name(f.stem)
                    if fam:
                        found.add(fam)
        except OSError:
            pass
    return found


def available_subtitle_fonts():
    """Font gợi ý (đã kiểm dấu Romania/Việt) + font thật trên máy, đã lọc an toàn.

    Trả [{'name':..., 'source':'curated'|'system'}]; font gợi ý đứng trước.
    Tên font luôn qua regex trắng nên không chèn được filter FFmpeg.
    """
    system = _discover_system_fonts()
    out = [{'name': f, 'source': 'curated'} for f in SUB_FONTS]
    seen = {f.lower() for f in SUB_FONTS}
    for fam in sorted(system, key=str.lower):
        if fam.lower() not in seen:
            seen.add(fam.lower())
            out.append({'name': fam, 'source': 'system'})
    return out[:600]


def _sanitize_font(value):
    name = re.sub(r'\s+', ' ', str(value or '').strip())
    return name if _FONT_NAME_RE.fullmatch(name) else 'Arial'
# Mặc định theo frame mẫu: trắng, đậm, hẹp, nghiêng; viền đen dày ôm sát
# từng glyph (BorderStyle=1) tạo nền đen bo tròn tự nhiên, không phải hộp chữ nhật.
RENDER_DEFAULTS = {
    'sub_font': 'Arial Narrow', 'sub_size': 19, 'sub_color': '#FFFFFF',
    'sub_outline_color': '#000000', 'sub_outline': 2, 'sub_bold': True,
    'sub_italic': True, 'sub_underline': False, 'sub_weight': 900,
    'sub_shadow': 0, 'sub_shadow_color': '#000000',
    'sub_letter_spacing': 0, 'sub_line_spacing': 1.05, 'sub_scale_x': 90,
    'sub_box': False, 'sub_box_opacity': 1.0,
    'sub_position': 'bottom', 'sub_margin_v': 14,
    'cover_mode': 'ocr_bbox', 'cover_region': 'bottom',
    'cover_x': 0, 'cover_y': 82, 'cover_width': 100, 'cover_height': 15,
    'cover_opacity': 1.0, 'cover_blur': 20,
    'cover_strength': 60, 'cover_sensitivity': 50, 'cover_padding': 100,
    # Explicit OCR eligibility overrides, normalized [x,y,w,h] regions.
    # Empty defaults preserve the existing cover workflow exactly.
    'ocr_include_regions': [], 'ocr_exclude_regions': [],
    'ocr_diagnostics': False,
    'music_enabled': False, 'music_volume': 0.15, 'music_fade_in': 2.0,
    'music_fade_out': 3.0, 'music_ducking': True, 'music_file': '',
    'export_speed': 'balanced', 'export_encoder': 'auto',
    'aspect_ratio': 'original', 'aspect_mode': 'blur_pad',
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



def aspect_bar_fraction(source_size, options=None):
    """Fraction of output canvas occupied by fit bars (0 for fill/original)."""
    o = normalize_render_options(options)
    size = aspect_output_size(source_size, o)
    if not size or o['aspect_mode'] == 'fill':
        return 0.0
    sw, sh = float(source_size[0]), float(source_size[1])
    w, h = size
    scale = min(w / sw, h / sh)
    return max(0.0, 1.0 - (sw * scale * sh * scale) / (w * h))


def aspect_fit_warning(source_size, options=None):
    o = normalize_render_options(options)
    bars = aspect_bar_fraction(source_size, o)
    if o['aspect_mode'] == 'fit' and bars > 0.35:
        return (f"Cảnh báo: Vừa khung tạo {bars:.0%} viền đen. "
                "Nên chọn Lấp đầy/cắt hoặc Nền mờ để hình lớn hơn.")
    return ''


def normalize_render_options(opts=None):
    o = {**RENDER_DEFAULTS, **(opts or {})}
    o['sub_font'] = _sanitize_font(o.get('sub_font'))
    o['sub_size'] = _clamp(o['sub_size'], 8, 24, 19)
    o['sub_color'] = _hex_color(o['sub_color'], '#FFFFFF')
    o['sub_outline_color'] = _hex_color(o['sub_outline_color'], '#000000')
    o['sub_outline'] = _clamp(o['sub_outline'], 0, 4, 2)
    o['sub_bold'] = bool(o['sub_bold']); o['sub_box'] = bool(o['sub_box'])
    o['sub_italic'] = bool(o.get('sub_italic'))
    o['sub_underline'] = bool(o.get('sub_underline'))
    o['sub_weight'] = int(round(_clamp(o.get('sub_weight', 900), 100, 900, 900) / 100.0)) * 100
    # Nếu caller chỉ gửi weight, weight thắng mặc định Bold=True của preset mới.
    if opts and 'sub_weight' in opts and 'sub_bold' not in opts:
        o['sub_bold'] = o['sub_weight'] >= 600
    # Nút Đậm và thanh độ đậm là hai mặt của một giá trị: giữ chúng khớp nhau.
    if o['sub_bold'] and o['sub_weight'] < 600:
        o['sub_weight'] = 700
    o['sub_bold'] = o['sub_weight'] >= 600
    o['sub_shadow'] = _clamp(o.get('sub_shadow', 0), 0, 8, 0)
    o['sub_shadow_color'] = _hex_color(o.get('sub_shadow_color'), '#000000')
    o['sub_letter_spacing'] = _clamp(o.get('sub_letter_spacing', 0), -2, 10, 0)
    o['sub_line_spacing'] = _clamp(o.get('sub_line_spacing', 1.05), 0.9, 2.0, 1.05)
    o['sub_scale_x'] = _clamp(o.get('sub_scale_x', 90), 50, 120, 90)
    o['sub_box_opacity'] = _clamp(o['sub_box_opacity'], 0.0, 1.0, 1.0)
    o['sub_position'] = o['sub_position'] if o['sub_position'] in ('bottom', 'top') else 'bottom'
    o['sub_margin_v'] = _clamp(o['sub_margin_v'], 0, 80, 14)
    # Migrate removed modes: black/noise -> manual blur; keep OCR premium.
    if o['cover_mode'] in ('black','noise_inpaint','noise'): o['cover_mode']='blur'
    if o['cover_mode'] in ('ocr','smart','smart_cover','auto','auto_ocr'): o['cover_mode']='ocr_bbox'
    o['cover_mode'] = o['cover_mode'] if o['cover_mode'] in ('none', 'blur', 'ocr_bbox') else 'none'
    o['cover_region'] = o['cover_region'] if o['cover_region'] in ('bottom', 'top', 'custom') else 'bottom'
    o['cover_x'] = _clamp(o.get('cover_x', 0), 0, 96, 0.0)
    o['cover_y'] = _clamp(o['cover_y'], 0, 96, 82.0)
    o['cover_width'] = _clamp(o.get('cover_width', 100), 4, 100, 100.0)
    o['cover_height'] = _clamp(o['cover_height'], 4, 60, 15.0)
    o['cover_opacity'] = _clamp(o['cover_opacity'], 0.0, 1.0, 1.0)
    o['cover_blur'] = _clamp(o['cover_blur'], 1, 50, 20)
    o['cover_strength'] = _clamp(o['cover_strength'], 0, 100, 60)
    o['cover_sensitivity'] = _clamp(o['cover_sensitivity'], 0, 100, 50)
    o['cover_padding'] = _clamp(o.get('cover_padding', 100), 0, 200, 100)
    def _ocr_regions(value):
        regions = []
        for item in value if isinstance(value, (list, tuple)) else []:
            try:
                x, y, w, h = [float(v) for v in item[:4]]
            except Exception:
                continue
            x, y = max(0.0, min(1.0, x)), max(0.0, min(1.0, y))
            w, h = max(0.0, min(1.0 - x, w)), max(0.0, min(1.0 - y, h))
            if w > 0 and h > 0:
                regions.append([round(x, 6), round(y, 6),
                                round(w, 6), round(h, 6)])
            if len(regions) >= 32:
                break
        return regions
    o['ocr_include_regions'] = _ocr_regions(o.get('ocr_include_regions'))
    o['ocr_exclude_regions'] = _ocr_regions(o.get('ocr_exclude_regions'))
    o['ocr_diagnostics'] = bool(o.get('ocr_diagnostics')) or \
        os.environ.get('VDT_OCR_DIAGNOSTICS') == '1'
    if o['cover_region'] == 'bottom':
        o['cover_x'], o['cover_y'], o['cover_width'], o['cover_height'] = 0, 82, 100, 18
    elif o['cover_region'] == 'top':
        o['cover_x'], o['cover_y'], o['cover_width'], o['cover_height'] = 0, 0, 100, 15
    o['cover_width'] = min(o['cover_width'], 100 - o['cover_x'])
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
    mode = str(o.get('aspect_mode') or 'blur_pad').strip().lower()
    mode = {'crop':'fill','fill_crop':'fill','pad':'fit','blur':'blur_pad','blurred':'blur_pad','blurred_pad':'blur_pad'}.get(mode, mode)
    o['aspect_mode'] = mode if mode in ('fit','fill','blur_pad') else 'blur_pad'
    o['aspect_offset_x'] = _clamp(o.get('aspect_offset_x', 0), -50, 50, 0)
    o['aspect_offset_y'] = _clamp(o.get('aspect_offset_y', 0), -50, 50, 0)
    return o


def _ass_color(hex_color, opacity=1.0):
    # ASS dùng &HAABBGGRR, alpha 00 = đục, FF = trong suốt.
    r, g, b = hex_color[1:3], hex_color[3:5], hex_color[5:7]
    alpha = round((1 - opacity) * 255)
    return f'&H{alpha:02X}{b}{g}{r}&'


def subtitle_style(opts=None, output_size=None):
    o = normalize_render_options(opts)
    border = 3 if o['sub_box'] else 1
    # ASS defaults to a 384px-wide script canvas. Scale the user's size to
    # the real output width and reserve 4% on each side, so libass wraps
    # every line inside the central 92% instead of clipping at the edges.
    width = int(output_size[0]) if output_size else 384
    height = int(output_size[1]) if output_size else 288
    # Scale theo cạnh ngắn để cùng preset không phình chữ ở video ngang 16:9
    # nhưng vẫn đủ lớn ở 9:16/1:1 như frame mẫu.
    # sub_size is in points on a 288px geometric-mean reference canvas,
    # the same unit the UI preview uses: 15 -> 40px at 768x768, 75px at
    # 1080x1920. (Previously render divided by 768 while preview divided
    # by 288, so size 15 previewed ~2.7x larger than it rendered.)
    scale = max(0.5, (width * height) ** 0.5 / 288.0)
    font_size = max(10, round(o['sub_size'] * scale))
    margin_x = max(8, round(width * 0.04))
    margin_v = max(0, round(o['sub_margin_v'] * height / 288.0))
    outline = max(0, round(o['sub_outline'] * scale))
    shadow = max(0, round(o['sub_shadow'] * scale))
    spacing = round(o['sub_letter_spacing'] * scale, 1)
    # BorderStyle=3: BackColour là nền hộp. BorderStyle=1: BackColour là màu bóng.
    back = (_ass_color('#000000', o['sub_box_opacity']) if o['sub_box']
            else _ass_color(o['sub_shadow_color'], 0.65 if shadow else 0))
    return (f"PlayResX={width},PlayResY={height},FontName={o['sub_font']},FontSize={font_size},"
            f"PrimaryColour={_ass_color(o['sub_color'])},"
            f"OutlineColour={_ass_color(o['sub_outline_color'])},"
            f"BackColour={back},"
            f"Bold={-1 if o['sub_bold'] else 0},Italic={-1 if o['sub_italic'] else 0},"
            f"Underline={-1 if o['sub_underline'] else 0},ScaleX={o['sub_scale_x']},ScaleY=100,Spacing={spacing},"
            f"BorderStyle={border},Outline={outline},Shadow={shadow},WrapStyle=0,"
            f"Alignment={8 if o['sub_position'] == 'top' else 2},"
            f"MarginL={margin_x},MarginR={margin_x},MarginV={margin_v}")


STYLE = subtitle_style()


def _ass_time(t):
    cs = int(round(max(0.0, float(t)) * 100))
    return f'{cs // 360000}:{cs // 6000 % 60:02}:{cs // 100 % 60:02}.{cs % 100:02}'


def _parse_srt(text):
    segs = []
    for block in re.split(r'\n\s*\n', str(text or '').replace('\r\n', '\n')):
        m = re.search(r'(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)', block)
        if not m:
            continue
        g = [int(x) for x in m.groups()]
        start = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000
        end = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000
        body = block[m.end():].strip()
        body = re.sub(r'<[^>]+>', '', body).strip()
        if body:
            segs.append({'start': start, 'end': max(end, start + 0.3), 'text': body})
    return segs


def _ass_escape(text):
    return (str(text).replace('\\', '\\\\').replace('{', '\\{')
            .replace('}', '\\}').replace('\n', '\\N'))


def _wrap_subtitle_lines(text, max_chars):
    lines = []
    for para in str(text).split('\n'):
        words, cur = para.split(), ''
        for w in words:
            if cur and len(cur) + 1 + len(w) > max_chars:
                lines.append(cur); cur = w
            else:
                cur = f'{cur} {w}'.strip()
        if cur:
            lines.append(cur)
    return lines or ['']


def ass_from_srt(srt_path, ass_path, opts=None, output_size=None):
    """SRT -> ASS để áp độ đậm 100-900 (\\b<weight>) và giãn dòng thật.

    ASS/libass không có trường giãn dòng: khi giãn dòng khác mặc định, mỗi
    dòng được đặt vị trí riêng (\\pos) với chiều cao dòng = cỡ chữ x hệ số.
    """
    o = normalize_render_options(opts)
    width = int(output_size[0]) if output_size else 384
    height = int(output_size[1]) if output_size else 288
    scale = max(0.5, (width * height) ** 0.5 / 288.0)
    font_size = max(10, round(o['sub_size'] * scale))
    margin_x = max(8, round(width * 0.04))
    margin_v = max(0, round(o['sub_margin_v'] * height / 288.0))
    style = subtitle_style(o, (width, height))
    # force_style dùng khóa PlayResX=..; file ASS dùng hàng Style theo Format.
    kv = dict(part.split('=', 1) for part in style.split(',') if '=' in part)
    style_row = ','.join([
        'Default', kv['FontName'], kv['FontSize'], kv['PrimaryColour'],
        kv['PrimaryColour'], kv['OutlineColour'], kv['BackColour'], kv['Bold'],
        kv['Italic'], kv['Underline'], '0', kv['ScaleX'], kv['ScaleY'], kv['Spacing'], '0',
        kv['BorderStyle'], kv['Outline'], kv['Shadow'], kv['Alignment'],
        kv['MarginL'], kv['MarginR'], kv['MarginV'], '1'])
    segs = _parse_srt(Path(srt_path).read_text(encoding='utf-8', errors='replace'))
    if not segs:
        return False
    override = '{\\b%d}' % o['sub_weight']
    custom_spacing = abs(o['sub_line_spacing'] - 1.15) > 0.01
    max_chars = max(12, int((width * 0.88) / max(1.0, font_size * 0.52 * o['sub_scale_x'] / 100.0)))
    events = []
    for seg in segs:
        # Max 2 lines per page; longer text pages within its voice slot
        # instead of stacking 3-5 lines over the picture.
        lines = _wrap_subtitle_lines(seg['text'], max_chars)
        pages = [lines[k:k + 2] for k in range(0, len(lines), 2)] or [['']]
        span = max(0.3, seg['end'] - seg['start'])
        weights = [max(1, sum(len(x) for x in pg)) for pg in pages]
        total_w = sum(weights); cursor = seg['start']
        for pi, page in enumerate(pages):
            page_span = span * weights[pi] / total_w
            a, b = cursor, (seg['end'] if pi == len(pages) - 1 else cursor + page_span)
            cursor = b
            if not custom_spacing:
                events.append((a, b, override + '\\N'.join(_ass_escape(x) for x in page)))
                continue
            line_h = font_size * o['sub_line_spacing']
            for i, line in enumerate(page):
                if o['sub_position'] == 'top':
                    y = margin_v + i * line_h
                    pos = '{\\an8\\pos(%d,%d)}' % (width // 2, round(y))
                else:
                    y = height - margin_v - (len(page) - 1 - i) * line_h
                    pos = '{\\an2\\pos(%d,%d)}' % (width // 2, round(y))
                events.append((a, b, pos + override + _ass_escape(line)))
    head = ('[Script Info]\nScriptType: v4.00+\n'
            f'PlayResX: {width}\nPlayResY: {height}\nWrapStyle: 0\n'
            'ScaledBorderAndShadow: yes\n\n[V4+ Styles]\n'
            'Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, '
            'OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, '
            'ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, '
            'Alignment, MarginL, MarginR, MarginV, Encoding\n'
            f'Style: {style_row}\n\n[Events]\n'
            'Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n')
    body = ''.join(f'Dialogue: 0,{_ass_time(a)},{_ass_time(b)},Default,,0,0,0,,{t}\n'
                   for a, b, t in events)
    Path(ass_path).write_text(head + body, encoding='utf-8')
    return True


def _even_at_least(value, minimum=2):
    return max(minimum, int(round(float(value) / 2)) * 2)


def _numeric_box(box, size):
    """Fraction box -> even pixel box clamped inside the probed source frame."""
    x, y, w, h = [float(v) for v in box]
    sw, sh = int(size[0]), int(size[1])
    px = min(max(0, int((x * sw + 1e-6) / 2) * 2), max(0, sw - 4))
    py = min(max(0, int((y * sh + 1e-6) / 2) * 2), max(0, sh - 4))
    pw = min(_even_at_least(w * sw, 4), sw - px)
    ph = min(_even_at_least(h * sh, 4), sh - py)
    if pw % 2: pw -= 1
    if ph % 2: ph -= 1
    return px, py, max(2, pw), max(2, ph)


OCR_MAX_WIDTH = 0.995  # full-width subtitle lines must be coverable
OCR_MAX_HEIGHT = 0.11
# A burned-in caption can legitimately occupy more than 11% of a short
# frame's height (the packaged selftest sample is 30px on a 240px frame =
# 12.5%).  The detector found that line, but the old flat height cap then
# discarded it, so OCR looked broken.  Allow a taller line only with
# caption geometry: top/bottom zone, not near-full-width, clearly
# line-shaped, and high detector evidence when a score is present.
OCR_MAX_CAPTION_HEIGHT = 0.16
OCR_MAX_CAPTION_AREA = 0.14
OCR_MAX_AREA = 0.09
OCR_MAX_SIMULTANEOUS_AREA = 0.18
OCR_MIN_WIDTH = 0.018
OCR_MIN_HEIGHT = 0.010


def _ocr_confidence_threshold(sensitivity=50):
    """Higher sensitivity may admit weaker text, but never face-like guesses."""
    try:
        sensitivity = float(sensitivity)
    except (TypeError, ValueError):
        sensitivity = 50
    sensitivity = max(0.0, min(100.0, sensitivity))
    # Cap below the detector-only fake score (0.91): at sensitivity
    # <~3 the old 0.92 cap rejected every mid-frame/tall detector
    # line (bottom small lines survived via the -0.08 allowance), so
    # a low slider silently shipped those lines uncovered.
    return max(0.58, min(0.905, 0.92 - sensitivity * 0.0034))


def _is_tall_caption_box(x, y, w, h, score=None):
    """Geometry exception for a large caption line on a short frame.

    ``score=None`` is the already-sanitized/clustered path (merge and
    simplify re-sanitize boxes without their detector score); the strict
    caption geometry still applies there.  Mid-frame and near-full-width
    tall bands remain rejected, so this does not reopen the face/torso
    blur-band failure.
    """
    try:
        x, y, w, h = float(x), float(y), float(w), float(h)
        if score is not None and float(score) < 0.90:
            return False
    except (TypeError, ValueError):
        return False
    cy = y + h / 2
    return (OCR_MAX_HEIGHT < h <= OCR_MAX_CAPTION_HEIGHT
            and w <= 0.86 and w * h <= OCR_MAX_CAPTION_AREA
            and w / max(h, 1e-9) >= 3.0
            and (cy <= 0.22 or cy >= 0.58))


def _meaningful_ocr_text(text):
    text = str(text or '').strip()
    chars = [c for c in text if c.isalnum()]
    return len(chars) >= 2 and len(chars) / max(1, len(text)) >= 0.35


def _coalesce_intervals(intervals, gap=0.45, max_intervals=200):
    vals = []
    for item in intervals or []:
        try:
            a, b = float(item[0]), float(item[1])
        except Exception:
            continue
        if b >= a:
            vals.append((max(0.0, a), max(0.0, b)))
    vals.sort()
    merged = []
    for a, b in vals:
        if merged and a <= merged[-1][1] + gap:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    while len(merged) > max_intervals:
        gaps = [(merged[i + 1][0] - merged[i][1], i) for i in range(len(merged) - 1)]
        i = min(gaps)[1]
        merged[i] = (merged[i][0], merged[i + 1][1])
        del merged[i + 1]
    return tuple(merged)


def _box_intervals(box):
    if len(box) > 6 and box[6]:
        return _coalesce_intervals(box[6])
    return _coalesce_intervals([(box[0], box[1])])


def _ocr_box_metadata(box):
    """Metadata attached to clustered boxes (index 7), if present.

    Raw detections keep score/text/polygon/source at indexes 7..10; only a
    dict at index 7 is clustered-track metadata.  Keeping this in the
    existing tuple/list shape avoids a data-model rewrite and remains
    JSON-cache compatible.
    """
    if len(box or []) > 7 and isinstance(box[7], dict):
        return dict(box[7])
    return {}


def _region_overlap_fraction(box, region):
    x0, y0 = max(float(box[2]), float(region[0])), max(float(box[3]), float(region[1]))
    x1 = min(float(box[2]) + float(box[4]), float(region[0]) + float(region[2]))
    y1 = min(float(box[3]) + float(box[5]), float(region[1]) + float(region[3]))
    inter = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    return inter / max(1e-12, float(box[4]) * float(box[5]))


def _classify_ocr_region(box, observations=0, duration=0, options=None):
    """Separate detection from removal eligibility.

    The user selecting OCR cover is the explicit removal rule for target
    and subtitle text.  Persistent corner overlays and weakly supported
    mid-frame regions are flagged for preview review instead of being
    silently treated as certain subtitles.  Explicit exclude regions win;
    explicit include regions override heuristics.
    """
    o = normalize_render_options(options)
    x, y, w, h = [float(v) for v in box[2:6]]
    cy = y + h / 2
    if any(_region_overlap_fraction(box, r) >= 0.5
           for r in o['ocr_exclude_regions']):
        return {'category': 'false_positive', 'eligible': False,
                'review': False, 'reason': 'explicit_exclude_region'}
    if any(_region_overlap_fraction(box, r) >= 0.5
           for r in o['ocr_include_regions']):
        return {'category': 'target_text', 'eligible': True,
                'review': False, 'reason': 'explicit_include_region'}
    span = sum(b - a for a, b in _box_intervals(box))
    corner = (x < 0.08 or x + w > 0.92) and (y < 0.18 or y + h > 0.82)
    persistent = observations >= 3 or (duration and span >= 0.5 * duration)
    if corner and persistent and w <= 0.30 and h <= 0.08:
        return {'category': 'ui_logo_watermark', 'eligible': True,
                'review': True, 'reason': 'persistent_corner_overlay'}
    if cy <= 0.22 or cy >= 0.62:
        return {'category': 'subtitle_text', 'eligible': True,
                'review': observations < 2,
                'reason': 'caption_zone'}
    if observations >= 2:
        return {'category': 'target_text', 'eligible': True,
                'review': False, 'reason': 'persistent_mid_frame'}
    return {'category': 'uncertain', 'eligible': True,
            'review': True, 'reason': 'weak_temporal_evidence'}


def _sanitize_ocr_box(box, score=None, text=None, sensitivity=50, pad=True):
    """Return a text-like OCR box or None.

    This is deliberately stricter than RapidOCR itself: a face/body or a
    whole-frame union is not a subtitle line.  Caps are applied before any
    merging and again in the FFmpeg chain, so one bad detection can never
    blur most of the picture.
    """
    try:
        t0, t1, x, y, w, h = [float(v) for v in box[:6]]
    except Exception:
        return None
    if not all(v == v and abs(v) != float('inf') for v in (t0, t1, x, y, w, h)):
        return None
    if score is not None:
        try:
            threshold = _ocr_confidence_threshold(sensitivity)
            cy = float(box[3]) + float(box[5]) / 2
            # Original subtitles live in the top/bottom bands; small text
            # there gets a modest confidence allowance so it is not left
            # visible, while mid-frame face/torso guesses get none.
            if (cy >= 0.58 or cy <= 0.20) and float(box[5]) <= 0.075:
                threshold -= 0.08
            if float(score) < threshold:
                return None
        except (TypeError, ValueError):
            return None
    if text is not None and not _meaningful_ocr_text(text):
        return None
    # A tall rectangle needs much stronger evidence than a normal text line;
    # this rejects gray subtitle-band/face false positives at ordinary scores.
    if score is not None and float(box[5]) > 0.085 and float(score) < 0.90:
        return None
    # Clip a partly off-frame line, but do not shrink an oversized detection
    # into acceptance: its original size is the evidence it is not one line.
    if w < OCR_MIN_WIDTH or h < OCR_MIN_HEIGHT:
        return None
    tall_caption = _is_tall_caption_box(x, y, w, h, score=score)
    max_height = OCR_MAX_CAPTION_HEIGHT if tall_caption else OCR_MAX_HEIGHT
    max_area = OCR_MAX_CAPTION_AREA if tall_caption else OCR_MAX_AREA
    _cy0 = y + h / 2
    if (_cy0 >= 0.62 or _cy0 <= 0.20) and w / max(h, 1e-9) >= 5.0:
        # Full-width line in the subtitle zone (w=.95,h=.09): a real
        # caption, not a face band. Mid-frame wide bands stay rejected.
        max_area = max(max_area, OCR_MAX_CAPTION_AREA)
    if w > OCR_MAX_WIDTH or h > max_height or w * h > max_area:
        return None
    if w / h < 0.8 or w / h > 45:
        return None
    cy = y + h / 2
    # A wide band across the face/torso is not a subtitle line.  Rendered
    # evaluation showed such bands persisting over faces while the real
    # (small, bottom-zone) original subtitles stayed visible.
    if 0.22 < cy < 0.62 and w > 0.55 and not (score is not None and float(score) >= 0.91 and h <= 0.055 and w / max(h, 1e-9) >= 8.0):
        return None
    if w > 0.86 and h > 0.085 and not (
            (cy >= 0.62 or cy <= 0.20) and h <= OCR_MAX_HEIGHT
            and w / max(h, 1e-9) >= 5.0):
        return None
    if x < 0:
        w += x; x = 0.0
    if y < 0:
        h += y; y = 0.0
    w = min(w, 1.0 - x); h = min(h, 1.0 - y)
    if x >= 1 or y >= 1 or w < OCR_MIN_WIDTH or h < OCR_MIN_HEIGHT:
        return None
    if pad:
        x = max(0.0, x - 0.004); y = max(0.0, y - 0.003)
        w = min(OCR_MAX_WIDTH, 1.0 - x, w + 0.008)
        h = min(max_height, 1.0 - y, h + 0.006)
    intervals = _box_intervals(box) if len(box) > 6 else _coalesce_intervals([(t0, t1)])
    if not intervals:
        intervals = ((max(0.0, t0), max(0.0, t1)),)
    out = [intervals[0][0], intervals[-1][1], x, y, w, h, intervals]
    metadata = _ocr_box_metadata(box)
    if metadata:
        out.append(metadata)
    return out


def _sanitize_ocr_boxes(segs, sensitivity=50):
    out = []
    for seg in segs or []:
        if len(seg) < 6:
            continue
        box = _sanitize_ocr_box(seg, sensitivity=sensitivity, pad=False)
        if box:
            out.append(box)
    return out


def _box_union(a, b):
    x0, y0 = min(a[2], b[2]), min(a[3], b[3])
    x1 = max(a[2] + a[4], b[2] + b[4]); y1 = max(a[3] + a[5], b[3] + b[5])
    intervals = _coalesce_intervals(list(_box_intervals(a)) + list(_box_intervals(b)))
    out = [intervals[0][0], intervals[-1][1], x0, y0, x1 - x0, y1 - y0, intervals]
    ma, mb = _ocr_box_metadata(a), _ocr_box_metadata(b)
    if ma or mb:
        metadata = {**ma, **mb}
        metadata['observations'] = int(ma.get('observations') or 0) + \
            int(mb.get('observations') or 0)
        metadata['score'] = max(float(ma.get('score') or 0),
                                float(mb.get('score') or 0))
        metadata['source_regions'] = sorted(set(
            list(ma.get('source_regions') or []) +
            list(mb.get('source_regions') or [])))
        metadata['review'] = bool(ma.get('review') or mb.get('review'))
        # A union no longer has one exact source polygon.
        metadata.pop('polygon', None)
        out.append(metadata)
    return out


def _box_iou(a, b):
    x0, y0 = max(a[2], b[2]), max(a[3], b[3])
    x1, y1 = min(a[2] + a[4], b[2] + b[4]), min(a[3] + a[5], b[3] + b[5])
    inter = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    union = a[4] * a[5] + b[4] * b[5] - inter
    return inter / union if union else 0.0


def _can_merge_ocr_boxes(a, b):
    """Only fragments of the same line at the same time may union.

    Successive subtitle lines share a baseline but have different lengths;
    merging across time would apply the longest line's width to short lines
    (over-cover) or a median width to long lines (leaking edge letters).
    """
    if bool(_ocr_box_metadata(a).get('synthetic')) != bool(_ocr_box_metadata(b).get('synthetic')):
        return False  # sweep box must never swallow real tracked lines
    overlap = max((min(x[1], y[1]) - max(x[0], y[0])
                   for x in _box_intervals(a) for y in _box_intervals(b)),
                  default=0.0)
    if overlap <= 0.05:
        return False
    vertical_overlap = min(a[3] + a[5], b[3] + b[5]) - max(a[3], b[3])
    if vertical_overlap < 0.6 * min(a[5], b[5]):
        return False
    baseline_diff = abs((a[3] + a[5]) - (b[3] + b[5]))
    if baseline_diff > 0.4 * min(a[5], b[5]):
        return False
    if not 0.55 <= a[5] / max(b[5], 1e-9) <= 1.8:
        return False
    horizontal_gap = max(b[2] - (a[2] + a[4]), a[2] - (b[2] + b[4]), 0.0)
    if horizontal_gap > max(0.07, 2.4 * min(a[5], b[5])):
        return False
    union = _box_union(a, b)
    tall_caption = _is_tall_caption_box(union[2], union[3], union[4], union[5])
    max_height = OCR_MAX_CAPTION_HEIGHT if tall_caption else OCR_MAX_HEIGHT
    max_area = OCR_MAX_CAPTION_AREA if tall_caption else OCR_MAX_AREA
    if union[4] > OCR_MAX_WIDTH or union[5] > max_height or union[4] * union[5] > max_area:
        return False
    return union[4] * union[5] <= 2.2 * (a[4] * a[5] + b[4] * b[5]) + 0.006


def _expand_ocr_line_box(box, padding=100):
    """Pad one detected line so feather/edge glyphs cannot leak.

    Padding is proportional to that line's own height and applied per
    line/time segment -- never a shared max-width band across lines.
    """
    try:
        scale = max(0.0, min(200.0, float(padding))) / 100.0
    except (TypeError, ValueError):
        scale = 1.0
    out = list(box)
    x, y, w, h = [float(v) for v in out[2:6]]
    # Exact-zone: detector boxes already carry padding; expanding by
    # half the line height recreated a visible band (acceptance frames).
    pad_x = (0.004 + 0.22 * h) * scale
    pad_y = (0.003 + 0.14 * h) * scale
    x0, y0 = max(0.0, x - pad_x), max(0.0, y - pad_y)
    x1, y1 = min(1.0, x + w + pad_x), min(1.0, y + h + pad_y)
    # Quality guard: padding must never recreate a face/torso band.
    if x1 - x0 > 0.995:
        excess = (x1 - x0 - 0.995) / 2; x0 += excess; x1 -= excess
    # A tall caption must not be truncated back below its glyph height.
    max_expanded_h = max(0.13, min(0.19, h * 1.18))
    if y1 - y0 > max_expanded_h:
        excess = (y1 - y0 - max_expanded_h) / 2; y0 += excess; y1 -= excess
    out[2:6] = [x0, y0, x1 - x0, y1 - y0]
    return tuple(out)


def _ocr_box_priority(box):
    covered = sum(b - a for a, b in _box_intervals(box))
    return covered * (0.35 + min(0.15, box[4] * box[5]))


def _limit_ocr_boxes(boxes, max_boxes):
    boxes = list(boxes)
    if len(boxes) > max_boxes:
        boxes = sorted(boxes, key=_ocr_box_priority, reverse=True)[:max_boxes]
    # Defence in depth: many individually-small false positives must not add
    # up to a mostly blurred frame at any one moment.
    while len(boxes) > 1:
        worst_time, worst_coverage = None, 0.0
        for box in boxes:
            for start, _end in _box_intervals(box):
                coverage = sum(b[4] * b[5] for b in boxes
                               if any(a <= start <= z for a, z in _box_intervals(b)))
                if coverage > worst_coverage:
                    worst_time, worst_coverage = start, coverage
        if worst_coverage <= OCR_MAX_SIMULTANEOUS_AREA:
            break
        active = [b for b in boxes if any(a <= worst_time <= z for a, z in _box_intervals(b))]
        boxes.remove(min(active, key=_ocr_box_priority))
    return sorted(boxes, key=lambda b: (b[0], b[3], b[2]))


def _ocr_max_boxes(duration_seconds=0):
    """Tracked line capacity scaled by duration.

    A 75-second drama clip changes burned-in subtitle roughly every
    1.5-2.5 seconds, i.e. 30-50 distinct line geometries.  The old flat
    cap of 24 silently dropped the rest, leaving original text visible
    for half the video -- the exact failure in Luis's 2026-12-21 render.
    Simultaneous-area guards still prevent a broad blur at any moment.
    """
    try:
        dur=float(duration_seconds or 0)
    except (TypeError,ValueError):
        dur=0
    return max(96, min(1024, int(dur/0.9)+64))


def _merge_ocr_boxes(segs, max_boxes=256, sensitivity=50):
    """Merge same-line fragments only; excess boxes are dropped, not unioned."""
    boxes = _sanitize_ocr_boxes(segs, sensitivity=sensitivity)
    changed = True
    while changed:
        changed = False
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                if _can_merge_ocr_boxes(boxes[i], boxes[j]):
                    boxes[i] = _box_union(boxes[i], boxes[j]); del boxes[j]
                    changed = True; break
            if changed:
                break
    return [tuple(b) for b in _limit_ocr_boxes(boxes, max_boxes)]


def _simplify_ocr_boxes(segs, max_boxes=32, sensitivity=50):
    """Stall fallback: fewer timed text boxes, never always-on union bands."""
    return _merge_ocr_boxes(segs, max_boxes=max_boxes, sensitivity=sensitivity)


def _ocr_detection_box(points, frame_w, frame_h, score, text, sensitivity=50,
                       t0=0.0, t1=0.0):
    """Validate a RapidOCR quadrilateral and convert it to an axis box."""
    try:
        pts = [(float(p[0]), float(p[1])) for p in points]
        fw, fh = float(frame_w), float(frame_h)
    except Exception:
        return None
    if len(pts) != 4 or fw <= 0 or fh <= 0:
        return None
    if any(x < -0.05 * fw or x > 1.05 * fw or y < -0.05 * fh or y > 1.05 * fh
           for x, y in pts):
        return None
    def dist(a, b):
        return ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) ** 0.5
    top, right, bottom, left = (dist(pts[0], pts[1]), dist(pts[1], pts[2]),
                                dist(pts[2], pts[3]), dist(pts[3], pts[0]))
    if min(top, bottom) <= 0 or min(left, right) <= 0:
        return None
    if min(top, bottom) / max(top, bottom) < 0.55:
        return None
    if min(left, right) / max(left, right) < 0.55:
        return None
    # Reject a strongly skewed quad; its axis-aligned bounds would cover a
    # large non-text triangle/rectangle around the actual detection.
    import math
    angle = abs(math.degrees(math.atan2(pts[1][1] - pts[0][1], pts[1][0] - pts[0][0])))
    if min(angle, abs(180 - angle)) > 25:
        return None
    polygon_area = abs(sum(pts[i][0] * pts[(i + 1) % 4][1] -
                           pts[(i + 1) % 4][0] * pts[i][1] for i in range(4))) / 2
    bbox_w = max(p[0] for p in pts) - min(p[0] for p in pts)
    bbox_h = max(p[1] for p in pts) - min(p[1] for p in pts)
    if bbox_w <= 0 or bbox_h <= 0 or polygon_area / (bbox_w * bbox_h) < 0.55:
        return None
    # Use edge lengths, not the inflated axis bounds of a slightly rotated box.
    w = ((top + bottom) / 2) / fw
    h = ((left + right) / 2) / fh
    cx = sum(p[0] for p in pts) / 4 / fw
    cy = sum(p[1] for p in pts) / 4 / fh
    return _sanitize_ocr_box([t0, t1, cx - w / 2, cy - h / 2, w, h],
                             score=score, text=text, sensitivity=sensitivity)


# Detector-only OCR: the cover pipeline needs box geometry, never the text
# content, so cls+rec are skipped (measured 2x faster, identical boxes).
# Det boxes carry no score; 0.91 keeps geometry/sanitize/persistence rules
# behaving as before while glyph-mask verification at inpaint time rejects
# false positives that contain no text strokes.
OCR_DET_ONLY_SCORE = 0.91


def _ocr_engine_call(engine, image):
    try:
        return engine(image, use_cls=False, use_rec=False)
    except TypeError:
        return engine(image)  # older RapidOCR without det-only switches


def _make_ocr_engine(intra_threads=None):
    if intra_threads is None:
        intra_threads = _thread_alloc()['ocr_intra']
    from rapidocr_onnxruntime import RapidOCR
    # RapidOCR defaults det_limit_type='min', limit 736: a 960x540 frame
    # is upscaled to 1308x736 and a 960x242 caption crop to ~2920x736,
    # which is why full-frame cost ~0.55s and each zone pass 1.5-5s on
    # the real 383s video (deadline ate the scan, cover stopped early).
    # 'max'/960 keeps native geometry: measured same bottom-subtitle
    # hits (26/48 sampled frames) at 0.30s/frame full-frame and
    # 0.10s/frame for the caption crop, with fewer false positives.
    kwargs = {'det_limit_type': 'max', 'det_limit_side_len': 960}
    if intra_threads:
        kwargs.update(det_intra_op_num_threads=intra_threads,
                      det_inter_op_num_threads=1)
    try:
        return RapidOCR(**kwargs)
    except Exception:
        pass
    if intra_threads:
        try:
            return RapidOCR(det_intra_op_num_threads=intra_threads,
                            det_inter_op_num_threads=1)
        except Exception:
            pass
    return RapidOCR()


_OCR_PREVIEW_ENGINE = None
_OCR_PREVIEW_LOCK = threading.Lock()


def _onnx_provider_diagnostics(engine=None):
    """Actual provider evidence, without assuming CUDA is active.

    RapidOCR owns its sessions and the bundled constructor exposes no
    provider argument in the versions this app supports, so report that
    honestly unless a session object can be probed.  LaMa is created by
    this module with an explicit CPU provider.
    """
    providers = []
    seen = set()
    stack = [engine] if engine is not None else []
    while stack and len(seen) < 40:
        obj = stack.pop()
        if id(obj) in seen:
            continue
        seen.add(id(obj))
        get_providers = getattr(obj, 'get_providers', None)
        if callable(get_providers):
            try:
                providers.extend(str(p) for p in get_providers())
            except Exception:
                pass
        for value in vars(obj).values() if hasattr(obj, '__dict__') else []:
            if hasattr(value, 'get_providers') or hasattr(value, '__dict__'):
                stack.append(value)
    available = []
    try:
        import onnxruntime as ort
        available = [str(p) for p in ort.get_available_providers()]
    except Exception:
        pass
    return {
        'rapidocr': sorted(set(providers)) or ['package_default_unprobed'],
        'lama': ['CPUExecutionProvider'],
        'onnxruntime_available': available,
    }


def _ocr_detections_from_result(result, frame_w, frame_h, sensitivity=50,
                                t0=0.0, t1=0.0, source_region='full_frame'):
    out = []
    for item in result or []:
        try:
            # Full OCR item: [quad, text, score]. Detector-only item: quad.
            if item and isinstance(item[0], (list, tuple)) and item[0] and \
                    isinstance(item[0][0], (int, float)):
                points, text, score = item, None, OCR_DET_ONLY_SCORE
            else:
                points, text, score = item[0], item[1], float(item[2])
        except Exception:
            continue
        box = _ocr_detection_box(points, frame_w, frame_h, score, text,
                                 sensitivity=sensitivity, t0=t0, t1=t1)
        if box:
            polygon = [[round(max(0.0, min(1.0, float(p[0]) / frame_w)), 6),
                        round(max(0.0, min(1.0, float(p[1]) / frame_h)), 6)]
                       for p in points]
            out.append(box + [score, str(text or ''), polygon, source_region])
    return out



# --- OCR engine abstraction -------------------------------------------------
# Local default stays RapidOCR (PP-OCR weights on ONNX Runtime, ~tens of MB,
# CPU-friendly on 8 GB RAM). PaddleOCR's own runtime, EasyOCR (PyTorch) and
# Surya (~0.65B VLM, GPU-leaning, restricted weights) would bloat the
# installer by hundreds of MB to GBs for little gain on burned-in subtitles,
# so they are deliberately not bundled. Accuracy is improved instead by
# multi-pass local detection (full frame + upscaled subtitle zones) and an
# Local OCR only by product decision: no frame is sent to an AI API.
OCR_ENGINES = {
    'rapidocr': {'label': 'RapidOCR (PP-OCR/ONNX, trên máy)', 'local': True},
}


def _dedupe_detections(dets, iou_min=0.6):
    """IoU/containment dedupe without merging adjacent distinct lines.

    Detector-only scores are identical, so provenance breaks ties: a
    full-frame detection wins over an upscaled-zone duplicate.  A smaller
    box almost entirely inside a larger same-line box is also a duplicate
    even when IoU is below the threshold.
    """
    def rank(det):
        source = det[10] if len(det) > 10 else 'full_frame'
        return (-float(det[7]), 0 if source == 'full_frame' else 1,
                -float(det[4]) * float(det[5]))
    kept = []
    for det in sorted(dets or [], key=rank):
        dup = False
        for other in kept:
            if abs(float(det[0]) - float(other[0])) > 0.01:
                continue
            ix = max(0.0, min(det[2] + det[4], other[2] + other[4]) - max(det[2], other[2]))
            iy = max(0.0, min(det[3] + det[5], other[3] + other[5]) - max(det[3], other[3]))
            inter = ix * iy
            union = det[4] * det[5] + other[4] * other[5] - inter
            containment = inter / max(1e-12, min(det[4] * det[5],
                                                 other[4] * other[5]))
            if union > 0 and (inter / union >= iou_min or containment >= 0.88):
                dup = True; break
        if not dup:
            kept.append(det)
    return kept


def _rapidocr_detect_frame(engine, frame, sensitivity=50, t0=0.0, t1=0.0,
                           zones=('top', 'bottom'), crop_only=None):
    """Detector-only OCR: full frame + caption zones when needed.

    ``crop_only='bottom'|'top'`` runs only that caption-zone crop
    (exact per-frame boxes, ~0.10s vs ~0.30s full-frame measured on the
    real 383s video, same subtitle hits 26/48 sampled frames).  The
    caller enables it only after probe frames prove subtitles live in
    one zone, and still full-scans periodically for zone changes.
    """
    from PIL import Image
    with Image.open(frame) as image:
        fw, fh = image.size
        rgb = image.convert('RGB')
    if crop_only in ('top', 'bottom'):
        dets, zones = [], (crop_only,)
    else:
        result, _ = _ocr_engine_call(engine, str(frame))
        dets = _ocr_detections_from_result(result, fw, fh, sensitivity=sensitivity, t0=t0, t1=t1)
    # Bilingual burned-in subtitles (large Chinese + smaller English, or
    # vice versa) are two distinct baselines in the same zone.  The old
    # early return on ONE confident line skipped the upscaled zone pass
    # that finds the smaller second line, leaving it visible intermittently.
    # Only skip a zone when full-frame already found >=2 distinct baselines
    # there; otherwise still run that zone pass and dedupe.
    def _baselines(lo, hi):
        ys = sorted(d[3] + d[5] / 2 for d in dets
                    if float(d[7]) >= 0.90 and lo <= d[3] + d[5] / 2 < hi)
        groups = []
        for y in ys:
            if not groups or y - groups[-1] > 0.035:
                groups.append(y)
        return len(groups)
    zones = tuple(z for z in zones
                  if _baselines(0.0, 0.28) < 2 if z == 'top') + tuple(
                  z for z in zones
                  if _baselines(0.58, 1.01) < 2 if z == 'bottom')
    if not zones:
        return _dedupe_detections(dets)
    zone_ranges = {'top': (0.0, 0.28), 'bottom': (0.58, 1.0)}
    try:
        import numpy as np
        for zone in zones:
            y0f, y1f = zone_ranges[zone]
            y0, y1 = int(fh * y0f), int(fh * y1f)
            crop = rgb.crop((0, y0, fw, y1))
            # Wide frames: crop alone enlarges text relative to the
            # detector input, so run the zone pass even at scale <= 1.
            # Skipping it left the small second bilingual line
            # undetected on landscape video.  Cap at the detector's
            # 960 max side: upscaling beyond it only gets downscaled
            # back inside RapidOCR and burns the deadline.
            scale = min(1.5, 960 / max(fw, 1))
            # RapidOCR get_preprocess ignores det_limit_side_len for
            # limit_type='max' (hardcoded 960/1500/2000), so the only
            # way to shrink detector input is to downscale ourselves.
            # 640-wide crop: same hits, IoU 0.905 vs 960 on Luis video.
            if crop_only in ('top', 'bottom') and fw * scale > 640:
                # Steady-state single-zone only: probe proved one caption
                # zone.  Full/both-zone passes keep 960 so a small
                # bilingual second line is not downscaled away.
                scale = 640 / max(fw, 1)
            from PIL import Image as _Im
            crop = crop.resize((int(fw * scale), int((y1 - y0) * scale)), _Im.BILINEAR)
            _det = getattr(engine, 'text_det', None)
            if _det is not None:
                _dt, _ = _det(np.asarray(crop))
                zresult = _dt.tolist() if _dt is not None else []
            else:
                zresult, _ = _ocr_engine_call(engine, np.asarray(crop))
            for item in zresult or []:
                try:
                    if item and isinstance(item[0], (list, tuple)) and item[0] and \
                            isinstance(item[0][0], (int, float)):
                        quad, text, score = item, None, OCR_DET_ONLY_SCORE
                    else:
                        quad, text, score = item[0], item[1], float(item[2])
                    pts = [[pt[0] / scale, y0 + pt[1] / scale] for pt in quad]
                    box = _ocr_detection_box(pts, fw, fh, score, text,
                                             sensitivity=sensitivity, t0=t0, t1=t1)
                except Exception:
                    continue
                if box:
                    polygon = [[round(max(0.0, min(1.0, p[0] / fw)), 6),
                                round(max(0.0, min(1.0, p[1] / fh)), 6)]
                               for p in pts]
                    dets.append(box + [score, str(text or ''), polygon,
                                       f'{zone}_zone'])
    except Exception:
        if crop_only in ('top', 'bottom') or not dets:
            # Zone pass is the only evidence here: swallowing the error
            # returned [] for every frame and exported original text.
            raise
        # else best-effort: full-frame result already collected
    return _dedupe_detections(dets)


def _ocr_confidence_stats(raw, frame_count):
    scores = [float(d[7]) for d in (raw or [])]
    frames_hit = len({round(float(d[0]), 3) for d in (raw or [])})
    return {'detections': len(scores),
            'mean_score': sum(scores) / len(scores) if scores else 0.0,
            'frame_coverage': frames_hit / max(1, frame_count)}


def _cluster_ocr_detections(raw, interval, duration, max_boxes=None,
                            scene_cuts=(), options=None):
    """Keep persistent text, but one exact-width box per line/time segment.

    Lines at the same baseline with uneven lengths must not collapse into a
    single median/max-width box: that leaks the ends of long lines and
    over-covers short ones.  Persistence evidence is shared per baseline,
    geometry and time intervals are kept per width subgroup.
    """
    import statistics
    def quantile(vals, q):
        vals = sorted(vals)
        if len(vals) == 1:
            return vals[0]
        pos = q * (len(vals) - 1)
        lo = int(pos)
        hi = min(lo + 1, len(vals) - 1)
        return vals[lo] + (vals[hi] - vals[lo]) * (pos - lo)
    cuts_all = sorted(float(c) for c in (scene_cuts or ())
                      if 0 < float(c) < (duration or 1e18))
    def scene_id(det):
        return sum(float(det[0]) >= cut for cut in cuts_all)
    # Stage 1: group by baseline (y/height) within one scene.  Pooling
    # evidence across a cut made identical geometry in unrelated scenes
    # confirm each other and could carry a stale mask over the transition.
    baselines = []
    for det in sorted(raw or [], key=lambda d: (d[0], d[3], d[2])):
        best = None
        for group in baselines:
            if group['scene_id'] != scene_id(det):
                continue
            rep = group['rep']
            v_overlap = min(det[3] + det[5], rep[3] + rep[5]) - max(det[3], rep[3])
            if (v_overlap >= 0.55 * min(det[5], rep[5])
                    and abs((det[3] + det[5]) - (rep[3] + rep[5])) <= 0.45 * min(det[5], rep[5])
                    and 0.55 <= det[5] / max(rep[5], 1e-9) <= 1.8):
                best = group
                break
        if best is None:
            baselines.append({'rep': list(det[:7]), 'items': [det],
                              'scene_id': scene_id(det)})
        else:
            best['items'].append(det)
            items = best['items']
            best['rep'] = [items[0][0], items[-1][1], 0.0,
                           statistics.median([d[3] for d in items]), 1.0,
                           statistics.median([d[5] for d in items]), ()]
    boxes = []
    for group in baselines:
        items = group['items']
        group_times = {round(float(d[0]), 3) for d in items}
        group_score = max(float(d[7]) for d in items)
        persistent = len(group_times) >= 2 or group_score >= 0.86
        if not persistent:
            continue
        # Stage 2: subgroup by exact extent (left/right edges + width).
        subgroups = []
        for det in items:
            placed = None
            for sub in subgroups:
                rep = sub['rep']
                edge_tol = max(0.018, 0.45 * max(det[5], rep[5]))
                if (abs(det[2] - rep[2]) <= edge_tol
                        and abs((det[2] + det[4]) - (rep[2] + rep[4])) <= edge_tol
                        and 0.72 <= det[4] / max(rep[4], 1e-9) <= 1.39):
                    placed = sub
                    break
            if placed is None:
                subgroups.append({'rep': list(det[:7]), 'items': [det]})
            else:
                placed['items'].append(det)
                sub_items = placed['items']
                placed['rep'] = [sub_items[0][0], sub_items[-1][1]] + [
                    statistics.median([d[i] for d in sub_items]) for i in range(2, 6)] + [()]
        for sub in subgroups:
            sub_items = sub['items']
            distinct_times = {round(float(d[0]), 3) for d in sub_items}
            max_score = max(float(d[7]) for d in sub_items)
            # Each exact line needs its own evidence; baseline persistence
            # alone let one-off wide guesses ride along for the whole video.
            if len(distinct_times) < 2 and max_score < 0.90:
                continue
            # Robust extent of THIS line length only (not the baseline max).
            x0 = max(0.0, min(d[2] for d in sub_items) - 0.006)
            x1 = min(1.0, max(d[2] + d[4] for d in sub_items) + 0.006)
            y0 = max(0.0, min(d[3] for d in sub_items) - 0.004)
            y1 = min(1.0, max(d[3] + d[5] for d in sub_items) + 0.004)
            if x1 - x0 > OCR_MAX_WIDTH:
                # Expansion of a detected full-width line (w=.995) made
                # w=1.0 and sanitize deleted the whole line.  Clamp the
                # evidence box symmetrically; glyphs at the extreme edge
                # are still inside the padded ROI/mask band.
                _excess = (x1 - x0 - OCR_MAX_WIDTH + 1e-9) / 2
                x0 += _excess; x1 -= _excess
            geometry = [x0, y0, x1 - x0, y1 - y0]
            tall_caption = _is_tall_caption_box(
                geometry[0], geometry[1], geometry[2], geometry[3],
                score=max_score)
            if (geometry[3] > OCR_MAX_HEIGHT and not tall_caption
                    and geometry[3] <= 0.15 and geometry[2] <= 0.86
                    and (geometry[1] + geometry[3] / 2 <= 0.22
                         or geometry[1] + geometry[3] / 2 >= 0.62)):
                # Crop-only steady state (probe- or re-learned zone)
                # returns taller detector boxes (h~0.10 at 640-wide
                # crop vs ~0.09 full-frame) and per-frame y jitter
                # inflates the min/max extent to h~0.117.  A short
                # caption line (w~0.20, aspect <3) then fails the
                # tall-caption exception and sanitize deleted the
                # whole tracked line (Luis 383s: 103-109s, 268-279s,
                # 310-313s lines lost, sweep-only cover).  Clamp the
                # evidence height symmetrically around the median
                # centre, like the width clamp above; detector boxes
                # carry padding and the inpaint ROI pads back out, so
                # glyphs stay inside.  Mid-frame tall boxes are not
                # clamped and still fail sanitize (no blur band).
                _cy = statistics.median(
                    [d[3] + d[5] / 2 for d in sub_items])
                geometry[1] = max(0.0, min(1.0 - OCR_MAX_HEIGHT,
                                           _cy - OCR_MAX_HEIGHT / 2))
                geometry[3] = OCR_MAX_HEIGHT
            # Short CJK lines (河南的: w0.14 h0.089, aspect <3 so not a
            # "tall caption") were dropped here: detector-only score is
            # a fixed 0.91, never >=0.92, and a 1-second line has <3
            # observations.  That left the original text fully visible.
            if geometry[3] > 0.085 and not tall_caption and not (
                    (len(distinct_times) >= 2 and max_score >= 0.82)
                    or max_score >= 0.90):
                continue
            # Never persist across a scene cut or a detection gap: a box
            # only lives where this exact line was actually seen.
            cuts = sorted(float(c) for c in (scene_cuts or ()) if 0 < float(c) < (duration or 1e18))
            raw_intervals = []
            for d in sub_items:
                a, b = float(d[0]), float(d[1])
                points = [a] + [c for c in cuts if a < c < b] + [b]
                raw_intervals.extend(zip(points, points[1:]))
            intervals = _coalesce_intervals(
                raw_intervals, gap=max(0.9, float(interval) * 1.8))
            # Re-split any interval the coalesce step bridged over a cut.
            split = []
            for a, b in intervals:
                points = [a] + [c for c in cuts if a < c < b] + [b]
                split.extend(zip(points, points[1:]))
            intervals = tuple(split)
            covered = sum(b - a for a, b in intervals)
            box = _sanitize_ocr_box([intervals[0][0], intervals[-1][1]] + geometry + [intervals],
                                    pad=False)
            if box:
                polygons = [d[9] for d in sub_items
                            if len(d) > 9 and isinstance(d[9], (list, tuple))
                            and len(d[9]) == 4]
                polygon = None
                if polygons:
                    polygon = [[round(statistics.median(
                        [float(p[i][j]) for p in polygons]), 6)
                        for j in range(2)] for i in range(4)]
                metadata = {
                    'observations': len(distinct_times),
                    'score': round(max_score, 4),
                    # Detector-only RapidOCR has no calibrated score; do
                    # not present the internal 0.91 gate value as one.
                    'score_calibrated': any(
                        len(d) > 8 and str(d[8] or '') for d in sub_items),
                    'source_regions': sorted({
                        str(d[10]) for d in sub_items if len(d) > 10}),
                    'scene_id': group['scene_id'],
                    'state': ('confirmed' if len(distinct_times) >= 2
                              else 'tentative'),
                }
                if polygon:
                    metadata['polygon'] = polygon
                metadata.update(_classify_ocr_region(
                    box, observations=len(distinct_times),
                    duration=duration, options=options))
                if metadata['state'] == 'tentative':
                    metadata['review'] = True
                box.append(metadata)
                boxes.append((covered * (0.5 + max_score), box))
    boxes.sort(key=lambda item: item[0], reverse=True)
    max_boxes = max_boxes or _ocr_max_boxes(duration)
    merged = _merge_ocr_boxes([box for _priority, box in boxes[:max_boxes]],
                              max_boxes=max_boxes)
    # Pad intervals by half the sampling interval AFTER merging, so lines
    # of uneven length never union into one wide box, while coarser
    # sampling still covers line start/end boundaries.
    pad = float(interval) * 1.0
    out = []
    for index, box in enumerate(merged):
        padded = []
        for a, b in _box_intervals(box):
            start, end = max(0.0, a - pad), min(float(duration or b + pad), b + pad)
            # Split at scene cuts instead of truncating at the first
            # one: a merged interval spanning a (often false) cut at
            # 239.72 lost its whole 240-242.5s tail, leaving that
            # subtitle line uncovered.  Padding still must not bridge
            # a cut, so each piece is clamped to its own scene.
            points = [start] + [c for c in cuts_all if start < c < end] + [end]
            for seg_a, seg_b in zip(points, points[1:]):
                # Keep only pieces overlapping the observed interval;
                # pure-pad pieces across a cut are dropped.
                if seg_b > a and seg_a < b and seg_b > seg_a:
                    padded.append((seg_a, seg_b))
        intervals = tuple(padded or _box_intervals(box))
        metadata = _ocr_box_metadata(box)
        metadata.setdefault('observations', 0)
        metadata.setdefault('category', 'uncertain')
        metadata.setdefault('eligible', True)
        metadata.setdefault('review', metadata['observations'] < 2)
        metadata['track_id'] = f'ocr-{index + 1}'
        gaps = [intervals[i + 1][0] - intervals[i][1]
                for i in range(len(intervals) - 1)]
        if metadata['observations'] < 2:
            metadata['state'] = 'tentative'
        elif gaps and max(gaps) <= max(1.0, float(interval) * 2):
            metadata['state'] = 'temporarily_missing'
        elif intervals[-1][1] < float(duration or intervals[-1][1]) - pad:
            metadata['state'] = 'terminated'
        else:
            metadata['state'] = 'confirmed'
        if not metadata.get('eligible', True):
            continue
        out.append([intervals[0][0], intervals[-1][1]] + list(box[2:6]) +
                   [intervals, metadata])
    # Detector-blind lines: white glyphs on a white shirt are missed by
    # RapidOCR entirely (Luis 383s at 225s/230s: full line left).  A
    # learned-baseline sweep box lets the inpaint presence gate +
    # glyph mask catch those lines frame by frame; it never blurs a
    # band and is excluded from plates/blur fallback/preview counts.
    bottom = [b for b in out if b[3] > 0.58 and b[5] <= 0.16]
    if len(bottom) >= 5 and duration:
        import statistics as _st
        y = _st.median([b[3] for b in bottom])
        h = _st.median([b[5] for b in bottom])
        x0 = max(0.05, min(b[2] for b in bottom) - 0.04)
        x1 = min(0.95, max(b[2] + b[4] for b in bottom) + 0.04)
        out.append([0.0, float(duration), x0, y, x1 - x0, h,
                    [(0.0, float(duration))],
                    {'observations': 0, 'score': 0.0, 'synthetic': True,
                     'category': 'subtitle_text', 'eligible': True,
                     'state': 'sweep', 'track_id': 'ocr-sweep'}])
    return out


def ocr_cover_quality(boxes):
    """Max simultaneous blur width/area + warnings (preview + guard)."""
    boxes = [b for b in (boxes or []) if len(b) >= 6]
    max_width = max((float(b[4]) for b in boxes), default=0.0)
    max_area = 0.0
    for box in boxes:
        for start, _end in _box_intervals(box):
            area = sum(float(b[4]) * float(b[5]) for b in boxes
                       if any(a <= start <= z for a, z in _box_intervals(b)))
            max_area = max(max_area, area)
    warnings = []
    if max_width > 0.86:
        warnings.append('Vùng che OCR rất rộng; kiểm tra xem có che mặt/thân người không.')
    if max_area > OCR_MAX_SIMULTANEOUS_AREA:
        warnings.append('Tổng diện tích che OCR cùng lúc quá lớn; app sẽ bỏ bớt vùng kém tin cậy.')
    return {'max_width': round(max_width, 4), 'max_area': round(max_area, 4),
            'warnings': warnings}


def _scene_cut_times(job_dir, source_name, timeout=600):
    """Scene-cut timestamps via FFmpeg scene detection (best effort)."""
    try:
        _src_path = Path(job_dir) / source_name
        proc = subprocess.run(
            ['ffmpeg', '-v', 'info', '-threads',
             str(_thread_alloc()['decode']), '-i', source_name,
             '-map', _video_stream_map(
                 _src_path if _src_path.is_file() else source_name),
             '-vf', "select='gt(scene,0.35)',showinfo",
             '-an', '-f', 'null', '-'],
            cwd=job_dir, capture_output=True, timeout=max(5.0, float(timeout)),
            **hidden_subprocess_kwargs())
        text = proc.stderr.decode('utf-8', 'replace')
    except Exception:
        return ()
    cuts = []
    for match in re.finditer(r'pts_time:([0-9.]+)', text):
        value = float(match.group(1))
        if value > 0.2 and (not cuts or value - cuts[-1] > 0.4):
            cuts.append(value)
    return tuple(cuts)


def ocr_preview_image(path, sensitivity=50, padding=100):
    """OCR one preview frame; return only sanitized text-line boxes."""
    try:
        from rapidocr_onnxruntime import RapidOCR
        from PIL import Image
    except Exception as e:
        raise RuntimeError('OCR chưa sẵn sàng trong bản cài đặt này.') from e
    with Image.open(path) as image:
        fw, fh = image.size
    global _OCR_PREVIEW_ENGINE
    with _OCR_PREVIEW_LOCK:
        if _OCR_PREVIEW_ENGINE is None:
            _OCR_PREVIEW_ENGINE = _make_ocr_engine()
        engine = _OCR_PREVIEW_ENGINE
        # A single frame has no persistence evidence, so keep a floor.
        detections = _rapidocr_detect_frame(
            engine, path, sensitivity=min(float(sensitivity), 70))
    # Merge fragments of one line (same baseline/time), keep separate lines
    # at their own exact widths, then pad each line for the feather zone.
    merged = _merge_ocr_boxes(detections, max_boxes=12,
                              sensitivity=min(float(sensitivity), 70))
    kept = [_expand_ocr_line_box(b, padding) for b in merged]
    quality = ocr_cover_quality(kept)
    out = []
    for d in sorted(kept, key=lambda d: (d[3], d[2])):
        classification = _classify_ocr_region(d, observations=1)
        out.append({
            'x': round(d[2], 4), 'y': round(d[3], 4),
            'w': round(d[4], 4), 'h': round(d[5], 4),
            'score': None, 'state': 'tentative',
            'category': classification['category'],
            'eligible': classification['eligible'],
            'review': True,
            'warning': bool(d[4] > 0.86 or d[4] * d[5] > 0.055),
            'quality_warnings': quality['warnings']})
    return out


def transform_ocr_box_to_output(box, source_size, options=None):
    """Map a source-normalized box to the aspect canvas; clip crop overflow.

    Returns (clipped_box, visible_fraction), or None when fill/crop removes
    the box.  Render still blurs in source coordinates before aspect, which
    also covers the blurred-pad background; this transform is used to drop
    boxes that cannot be seen and to keep preview geometry honest.
    """
    o = normalize_render_options(options)
    out_size = aspect_output_size(source_size, o)
    if not out_size:
        return tuple(box), 1.0
    sw, sh = float(source_size[0]), float(source_size[1])
    ow, oh = float(out_size[0]), float(out_size[1])
    if o['aspect_mode'] == 'fill':
        scale = max(ow / sw, oh / sh)
    else:
        scale = min(ow / sw, oh / sh)
    scaled_w, scaled_h = sw * scale, sh * scale
    fx = 0.5 + o['aspect_offset_x'] / 100
    fy = 0.5 + o['aspect_offset_y'] / 100
    origin_x = (ow - scaled_w) * fx
    origin_y = (oh - scaled_h) * fy
    x = (origin_x + float(box[2]) * scaled_w) / ow
    y = (origin_y + float(box[3]) * scaled_h) / oh
    w = float(box[4]) * scaled_w / ow
    h = float(box[5]) * scaled_h / oh
    x0, y0 = max(0.0, x), max(0.0, y)
    x1, y1 = min(1.0, x + w), min(1.0, y + h)
    if x1 <= x0 or y1 <= y0:
        return None
    clipped = list(box)
    clipped[2:6] = [x0, y0, x1 - x0, y1 - y0]
    return tuple(clipped), ((x1 - x0) * (y1 - y0)) / max(w * h, 1e-12)


def _prepare_ocr_cover_boxes(boxes, sensitivity=50):
    """Sanitize cover boxes without re-merging tracked lines.

    Clustered boxes already carry exact per-line geometry/intervals;
    running _merge_ocr_boxes again unioned successive lines whose
    padded intervals overlap (82 tracked boxes collapsed to 64, widths
    up to 0.61 of frame), recreating over-wide ROIs, background mask
    collateral and cost.  Raw fragment inputs (no track metadata)
    still merge same-line fragments as before.
    """
    boxes = list(boxes or [])
    if any(_ocr_box_metadata(b).get('track_id') for b in boxes):
        out = []
        for box in boxes:
            clean = _sanitize_ocr_box(box, sensitivity=sensitivity,
                                      pad=False)
            if clean:
                out.append(tuple(clean))
        return out
    return _merge_ocr_boxes(boxes, max_boxes=1024,
                            sensitivity=sensitivity)


def _blurred_cover_chain(src, dst, boxes, o, size, tag='c', use_enable=True, ocr=False):
    """One low-res blurred branch, numeric crops/overlays for every box.

    OCR boxes are re-sanitized here as defence in depth and each patch has a
    feathered alpha edge.  Manual blur is the only path allowed to cover a
    user-selected full band.

    Performance: the blurred branch stays at thumbnail size (never scaled
    back to full frame and split per box), each patch is cropped from that
    thumbnail and scaled only to its own box, and the feather is an
    alphaextract/crop/pad/boxblur mask instead of a per-pixel geq.  The old
    full-res split + geq graph ran ~0.37x on a 1080p/14-box job even with
    NVENC encoding; this graph benchmarks >2.5x for the filter stage alone.
    """
    if ocr:
        boxes = [b for b in boxes
                 if not (len(b) > 7 and isinstance(b[7], dict)
                         and b[7].get('synthetic'))]
        boxes = [_expand_ocr_line_box(b, o.get('cover_padding', 100))
                 for b in _prepare_ocr_cover_boxes(
                     boxes, sensitivity=o.get('cover_sensitivity', 50))]
    else:
        boxes = [tuple(map(float, b[:6])) for b in boxes if len(b) >= 6]
    if not boxes or not size:
        return f'[{src}]null[{dst}]'
    sw, sh = _even_at_least(size[0]), _even_at_least(size[1])
    strength = (o['cover_strength'] if ocr else o.get('cover_blur', 20) * 2) / 100
    shrink = max(8, round(10 + strength * 30))
    small_w = min(sw, _even_at_least(sw / shrink, 8))
    small_h = min(sh, _even_at_least(sh / shrink, 8))
    parts = [f'[{src}]split[cmain{tag}][csrc{tag}]',
             f'[csrc{tag}]scale={small_w}:{small_h}:flags=bilinear,'
             f'boxblur=luma_radius=2:luma_power=1:chroma_radius=1:chroma_power=1[cblur{tag}]']
    if len(boxes) == 1:
        blurred = [f'cblur{tag}']
    else:
        blurred = [f'cb{tag}_{i}' for i in range(len(boxes))]
        parts.append(f"[cblur{tag}]split={len(boxes)}" + ''.join(f'[{b}]' for b in blurred))
    current = f'cmain{tag}'
    for i, box in enumerate(boxes):
        x, y, w, h = _numeric_box(box[2:6], (sw, sh))
        # Crop the patch from the low-res blurred branch at scaled
        # coordinates, then scale only the patch up to the box size.
        cx = min(small_w - 2, max(0, round(x * small_w / sw)))
        cy = min(small_h - 2, max(0, round(y * small_h / sh)))
        cw = min(small_w - cx, max(2, round(w * small_w / sw)))
        ch = min(small_h - cy, max(2, round(h * small_h / sh)))
        patch = f'cp{tag}_{i}'
        base = (f'[{blurred[i]}]crop=w={cw}:h={ch}:x={cx}:y={cy},'
                f'scale={w}:{h}:flags=bilinear,format=rgba'
                + ('' if ocr else f",colorchannelmixer=aa={o.get('cover_opacity', 1):.3f}"))
        feather = max(2, min(6, w // 6, h // 6))
        if w - 2 * feather >= 2 and h - 2 * feather >= 2:
            # Feathered alpha without geq: inset the opaque alpha, pad a
            # transparent border, blur the mask (SIMD boxblur, patch-size).
            parts.append(base + f',split[{patch}][ca{tag}_{i}]')
            parts.append(
                f'[ca{tag}_{i}]alphaextract,'
                f'crop=w={w - 2 * feather}:h={h - 2 * feather}'
                f':x={feather}:y={feather},'
                f'pad={w}:{h}:{feather}:{feather}:black,'
                f'boxblur=luma_radius={feather}:luma_power=1[cmask{tag}_{i}]')
            parts.append(f'[{patch}][cmask{tag}_{i}]alphamerge[cpatch{tag}_{i}]')
            patch = f'cpatch{tag}_{i}'
        else:
            parts.append(base + f'[{patch}]')
        out = dst if i == len(boxes) - 1 else f'cm{tag}_{i}'
        enable = ''
        if use_enable:
            intervals = _coalesce_intervals(_box_intervals(box), max_intervals=40)
            expr = '+'.join(f'between(t,{a:.2f},{max(a,b):.2f})' for a, b in intervals)
            enable = f":enable='{expr}'" if expr else ''
        parts.append(f'[{current}][{patch}]overlay=x={x}:y={y}{enable}[{out}]')
        current = out
    return ';'.join(parts)


def _blur_chain(src, dst, x, y, w, h, o, tag, enable=None, size=(1280, 720)):
    """Compatibility wrapper for one manual region."""
    t0, t1 = enable if enable else (0.0, 0.0)
    return _blurred_cover_chain(src, dst, [(t0, t1, x, y, w, h)], o, size,
                                tag=tag, use_enable=bool(enable))


# ---------- Natural OCR cover: glyph-mask Telea inpainting ----------
# Blur bands were the visible failure in rendered tests: a feathered
# rectangle still reads as a smear across faces/torsos.  Instead, segment
# only the glyph strokes inside each sanitized OCR line box (colour distance
# from a local-background estimate), dilate a few pixels to swallow the
# outline, and reconstruct just those pixels with OpenCV Telea inpainting at
# half ROI resolution.  Synthetic benchmark (1920x1080, 1200x90 line):
# blur band PSNR 16.0, ffmpeg delogo rectangle 17.0, full-res glyph Telea
# 28.4 at ~45 ms/frame, half-res glyph Telea 24.6 at ~9-14 ms/frame on a
# weak 1.5-CPU VM.  Half-res is the shipped trade-off; every failure path
# (no cv2, mask too broad, predicted/actual time over budget, pipe error)
# falls back to the existing feathered blur chain, never to a broad band.
INPAINT_MAX_MASK_COVERAGE = 0.62
INPAINT_MIN_MASK_COVERAGE = 0.004

# LaMa (big-lama) ONNX, Apache-2.0, 208 MB fp32, fixed 512x512 input.
# Downloaded once on first OCR-cover use into the app-data cache (never
# bundled: it would grow the 569 MB installer by ~200 MB, and never sent
# to an API: inference is local ONNX Runtime CPU).  CPU inference is
# ~1.6 s per 512x512 crop on a modern laptop CPU, so LaMa is used for
# one clean plate per tracked subtitle segment -- not per frame, which
# could never meet the 5-minute budget -- and Telea/blur handle frames
# whose background moved away from the plate.
LAMA_MODEL_URL = 'https://huggingface.co/Carve/LaMa-ONNX/resolve/main/lama_fp32.onnx'
LAMA_MODEL_BYTES = 208044816
LAMA_MODEL_SHA256 = '1faef5301d78db7dda502fe59966957ec4b79dd64e16f03ed96913c7a4eb68d6'
# Measured 9.5s/plate on the weak VM, ~2-4s expected on Luis's i7;
# the old 1.8s estimate let plates eat 57s of a 155s inpaint budget
# for only 6 segments.  Plate share is capped below as well.
LAMA_SECONDS_PER_PLATE = 3.5
_LAMA_SESSION = None
_LAMA_SESSION_THREADS = None
_LAMA_SESSION_TRIED = False
_LAMA_DOWNLOAD_THREAD = None


def _glyph_components(cv2, np, cand, h, w, strict=False):
    """Glyph-like connected components of a candidate mask.

    Returns (seed_mask, score, components).  Components touching the ROI
    side edges or much wider than tall are background (suit, car, wall),
    not glyphs, and are down-weighted; this polarity scoring is what
    separates white subtitle cores from a dark suit filling the box.
    """
    count, labels, stats, _ = cv2.connectedComponentsWithStats(
        cand if cand.dtype == np.uint8 else (cand > 0).astype(np.uint8), 8)
    if count <= 1:
        return np.zeros((h, w), np.uint8), 0.0, []
    # Vectorized form of the per-component loop (identical seed/comps;
    # the Python loop over hundreds of background components cost
    # ~0.17ms/call on real ROIs, ~6600 calls per 60s of video).
    # Strict geometry keeps only glyph cores: real subtitle glyphs sit
    # on a baseline inside the padded ROI; bright/dark background
    # masses touching the ROI top or spanning its full height are
    # clothing/walls, and including them made the mask cover ~59% of
    # the ROI -- Telea then painted a flat rectangular smear.
    _s = stats[1:].astype(np.float64)
    _x, _y, _cw, _ch, _area = (_s[:, 0], _s[:, 1], _s[:, 2],
                               _s[:, 3], _s[:, 4])
    keep = (((0.10 * h if strict else 0.20 * h) <= _ch) & (_ch <= 1.08 * h)
            & (_cw <= max(2.8 * h, 24))
            & (_area >= max(4, 0.0012 * w * h)) & (_area <= 0.18 * w * h)
            & (_area / np.maximum(1, _cw * _ch) <= 0.92))
    if strict:
        keep &= ((_y >= 0.08 * h) & (_y + _ch <= 0.96 * h)
                 & (_ch <= 0.82 * h) & (_cw <= 1.15 * h))
    _kept = stats[1:][keep]
    comps = [(int(a), int(b), int(c), int(d), int(e))
             for a, b, c, d, e in _kept]
    _weight = np.ones(len(_kept))
    _weight[(_kept[:, 0] <= 1)
            | (_kept[:, 0] + _kept[:, 2] >= w - 1)] *= 0.35
    _weight[_kept[:, 2] > 1.8 * h] *= 0.5
    score = float((_kept[:, 4] * _weight).sum())
    _lut = np.zeros(count, np.uint8); _lut[1:][keep] = 255
    seed = _lut[labels]
    return seed, score * (1.0 + min(len(comps), 14) / 14.0), comps


def _validate_inpaint_mask(mask, roi_shape, max_coverage=0.95):
    """Binary-mask contract shared by LaMa and Telea."""
    if mask is None or len(roi_shape) < 2:
        return False
    if tuple(mask.shape[:2]) != tuple(roi_shape[:2]):
        return False
    values = set(int(v) for v in __import__('numpy').unique(mask))
    if not values or not values.issubset({0, 255}):
        return False
    coverage = float((mask > 0).mean())
    return INPAINT_MIN_MASK_COVERAGE <= coverage <= max_coverage


def _inpaint_backend_policy(mask_coverage, roi_shape, lama_available=False):
    """Deterministic backend choice; residual gate may still escalate."""
    h, w = [int(v) for v in roi_shape[:2]]
    if lama_available and mask_coverage >= 0.15:
        return 'lama_plate'
    # Fill from 0.20 (was 0.55): with the radius-2 half-res Telea,
    # glyph-stroke masks at coverage >=0.20 reconstruct white glyph
    # cores as visible blobs (t2/t370), while filled glyph-cell
    # masks pass residual+naturalness 39/56 vs glyph 29/56 on 74
    # sampled present frames of Luis's video; sparse (<0.20) lines
    # tie and keep the lower-collateral glyph mask.  The old 0.55
    # threshold dated from fill+quarter-res/radius-4 = blur band.
    if mask_coverage >= 0.20 or w * h > 1_200_000:
        return 'telea_fill'
    return 'telea_glyph'


def _polygon_mask(cv2, np, box, rect, size, dilate=9):
    """Rasterize a normalized OCR polygon inside its ROI, if present."""
    polygon = _ocr_box_metadata(box).get('polygon')
    if not polygon or len(polygon) != 4:
        return None
    x0, y0, x1, y1 = rect
    points = np.array([[float(p[0]) * size[0] - x0,
                        float(p[1]) * size[1] - y0] for p in polygon],
                      dtype=np.int32)
    mask = np.zeros((y1 - y0, x1 - x0), np.uint8)
    cv2.fillPoly(mask, [points], 255)
    if dilate:
        mask = cv2.dilate(mask, np.ones((dilate, dilate), np.uint8))
    return mask


def _aligned_glyph_cluster(comps, roi_h, roi_w, strict=False):
    """Dominant baseline-aligned glyph cluster among components, or None.

    Real subtitle glyphs share one baseline, near-equal heights, hollow
    stroke fill and roughly glyph-square widths.  Background motifs
    (paisley shirt, shoes, skin patch in a dark dress) scatter in
    bottom/height or are solid blobs.  Raw component area alone chose
    the paisley cluster over a real 2-glyph line at 366s on Luis's
    video (dark paisley area 1495 vs bright glyphs 674), so the mask
    inpainted the shirt and left the line readable; cluster geometry
    is the discriminator area is not.  ``strict`` is the sweep/presence
    bar (no OCR box evidence behind it); the loose bar only ranks
    clusters inside an already-confirmed OCR line ROI.
    """
    import statistics as _st
    comps = [c for c in (comps or []) if c[3] >= 6]
    if len(comps) < 2:
        return None
    clusters = []
    for comp in sorted(comps, key=lambda c: c[1] + c[3]):
        placed = False
        for cluster in clusters:
            med_b = _st.median([c[1] + c[3] for c in cluster])
            med_h = _st.median([c[3] for c in cluster])
            if (abs((comp[1] + comp[3]) - med_b) <= max(4.0, 0.18 * med_h)
                    and 0.55 <= comp[3] / max(med_h, 1) <= 1.8):
                cluster.append(comp); placed = True; break
        if not placed:
            clusters.append([comp])
    best = None
    for cluster in clusters:
        if len(cluster) < 2:
            continue
        heights = [c[3] for c in cluster]
        bottoms = [c[1] + c[3] for c in cluster]
        med_h = float(_st.median(heights))
        med_w = float(_st.median([c[2] for c in cluster]))
        med_fill = float(_st.median(
            [c[4] / max(1, c[2] * c[3]) for c in cluster]))
        bottom_med = float(_st.median(bottoms))
        bottom_std = float((sum((b - sum(bottoms) / len(bottoms)) ** 2
                                 for b in bottoms) / len(bottoms)) ** 0.5)
        if strict:
            if not (0.26 * roi_h <= med_h <= 0.56 * roi_h
                    and 0.42 * roi_h <= bottom_med <= 0.84 * roi_h
                    and bottom_std <= max(3.0, 0.14 * med_h)
                    and med_fill <= 0.50 and med_w <= 1.35 * med_h):
                continue
        elif not (0.18 * roi_h <= med_h <= 0.72 * roi_h
                  and bottom_std <= max(4.0, 0.20 * med_h)
                  and med_fill <= 0.68 and med_w <= 1.8 * med_h):
            continue
        area = sum(c[4] for c in cluster)
        score = area * (1.0 + min(len(cluster), 14) / 14.0)
        # Solid blobs, low baselines (shoes/floor motifs) and wide
        # masses are background even when their area wins.
        if med_fill > 0.45:
            score *= 0.45
        if bottom_med > 0.80 * roi_h:
            score *= 0.5
        if med_w > 1.15 * med_h:
            score *= 0.6
        centre = (min(c[0] for c in cluster)
                  + max(c[0] + c[2] for c in cluster)) / 2.0
        score *= 1.0 - 0.35 * abs(centre / max(roi_w, 1) - 0.5) * 2
        if best is None or score > best['score']:
            best = {'comps': cluster, 'score': score, 'med_h': med_h,
                    'med_w': med_w, 'med_fill': med_fill,
                    'bottom': bottom_med, 'bottom_std': bottom_std}
    return best


def _missing_glyph_cells(cluster, roi_w):
    """Rectangles for glyph cells missing from a regular-pitch line.

    A glyph over a mid-grey vest merges into the background component
    and is strict-rejected (感兴 at 110s, 终/恋 at 2s shipped readable
    or as fragments), while its neighbours sit on a uniform CJK grid.
    Fit that grid (pitch ~1.15x glyph height, origin by median
    residual) and fill unoccupied indices between the first and last
    glyph.  Only a grid most components actually sit on may infer a
    missing cell; variable-width Latin text never triggers this.
    """
    if not cluster or len(cluster['comps']) < 5:
        return []
    import statistics as _st
    if cluster['med_w'] < 0.45 * cluster['med_h']:
        return []
    centres = sorted(c[0] + c[2] / 2.0 for c in cluster['comps'])
    pitch = 1.15 * cluster['med_h']
    origin = centres[0]
    for _ in range(2):
        residuals = [c - round((c - origin) / pitch) * pitch
                     for c in centres]
        origin = float(_st.median(residuals))
    occupied = {}
    on_grid = 0
    for centre in centres:
        index = round((centre - origin) / pitch)
        if abs(centre - (origin + index * pitch)) <= 0.38 * pitch:
            occupied[index] = True
            on_grid += 1
    if not occupied or on_grid < 0.65 * len(centres):
        return []
    lo, hi = min(occupied), max(occupied)
    if hi - lo + 1 < 5 or len(occupied) < 0.55 * (hi - lo + 1):
        return []
    out = []
    med_w = max(8.0, cluster['med_w'])
    top = cluster['bottom'] - cluster['med_h']
    for index in range(lo, hi + 1):
        if index in occupied:
            continue
        centre = origin + index * pitch
        out.append((max(0, int(centre - med_w / 2)), max(0, int(top)),
                    min(roi_w - 1, int(centre + med_w / 2)),
                    int(cluster['bottom'])))
    return out


def _glyph_position_score(comps, roi_h, roi_w):
    """Area of components where subtitle glyphs can actually sit.

    Raw component area let a wide dark clothing mass at the ROI top
    (73,8,71x20, area 958) beat the single bright glyph of a
    1-character line (201,26,38x38, area 557) at 157.36s, so the
    mask inpainted clothing and the glyph shipped readable for
    3 frames.  Glyphs in a padded OCR ROI share a baseline in the
    lower-middle band, are roughly glyph-square and do not touch
    the ROI side edges; weight area by that geometry instead.
    """
    total = 0.0
    for (x, y, cw, ch, area) in comps or []:
        weight = 1.0
        bottom = y + ch
        if bottom < 0.42 * roi_h or y > 0.78 * roi_h:
            weight *= 0.12
        if cw > 1.8 * max(ch, 1):
            weight *= 0.3
        if ch < 0.14 * roi_h or ch > 0.85 * roi_h:
            weight *= 0.4
        if x <= 1 or x + cw >= roi_w - 1:
            weight *= 0.35
        total += area * weight
    return total


def _text_glyph_mask(cv2, np, roi, fill_boxes=False):
    """Glyph mask inside one OCR line ROI, or None.

    Burned-in subtitles are usually a bright core with a dark outline
    (or the reverse).  The old mask unioned near-white AND near-black
    pixels, so on a dark suit / car background the mask merged into the
    background, exceeded the coverage cap, and was rejected -- leaving
    the original text untouched.  Now each polarity is scored by its
    glyph-like components and only the winning polarity seeds the mask;
    dilation swallows the outline.  ``fill_boxes`` fills each glyph's
    bounding box instead of just strokes: LaMa reconstructs far better
    from a complete glyph mask than from a stroke skeleton.
    """
    h, w = roi.shape[:2]
    if h < 8 or w < 16:
        return None
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    candidates = [cv2.inRange(gray, t, 255) for t in (140, 165, 195)]
    candidates += [cv2.inRange(gray, 0, t) for t in (45, 70, 95)]
    # Saturation group: red/green glyph cores at mid luma seed no
    # luma candidate (dark outline components merge, cluster None,
    # mask covered 7% and the red line shipped readable).  Ranked by
    # the same aligned-cluster score, so white text on saturated
    # background still wins through its bright cluster.
    _hsv_mask = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    candidates.append(cv2.inRange(_hsv_mask[:, :, 1], 100, 255))
    scored = [_glyph_components(cv2, np, c, h, w, strict=True)
              for c in candidates]
    # Rank candidates by their baseline-aligned glyph cluster, not raw
    # component area: area chose dark paisley over the real bright
    # 2-glyph line at 366s and the mask erased the shirt instead.
    # Union only within the winning polarity (bright cores vs dark
    # cores); unioning both pulled in clothing/walls behind the line.
    clusters = [_aligned_glyph_cluster(item[2], h, w) for item in scored]
    # Secondary rank is position-weighted area, not raw area: with no
    # aligned cluster (single-glyph line) raw area chose clothing.
    # A 2-component cluster is weak evidence: red glyphs merge into
    # two saturation blobs at the line's right end, and letting that
    # cluster outrank the dark-outline seed (position score 1817 vs
    # 893) restricted the mask to those blobs and shipped the line.
    rank = [(clusters[i]['score']
             if clusters[i] and len(clusters[i]['comps']) >= 3 else 0.0,
             _glyph_position_score(item[2], h, w))
            for i, item in enumerate(scored)]
    groups = ((0, 1, 2), (3, 4, 5), (6,))
    group = max(groups, key=lambda g: max(rank[i] for i in g))
    best_i = max(group, key=lambda i: rank[i])
    seed, score, comps = scored[best_i]
    cluster = clusters[best_i]
    for i in group:
        if i != best_i and scored[i][1] > 0.25 * score:
            seed = cv2.bitwise_or(seed, scored[i][0])
            comps = comps + scored[i][2]
    if cluster is not None:
        # Restrict the seed to the aligned cluster's extent (+2px):
        # background components elsewhere in the ROI are collateral
        # smudge, not glyphs.  Missing pitch cells (a glyph merged
        # into the background) are added back as rectangles below.
        # Band, not per-component rectangles: a glyph whose component
        # only appears at another threshold (or merged into a neighbour
        # at the winning threshold) was cut out by per-comp keep boxes
        # and shipped readable (终 at 2s, 感兴 at 110s, 来 at 330s).
        # The band still excludes background motifs outside the line
        # extent (paisley left of the 366s glyphs).
        keep = np.zeros((h, w), np.uint8)
        pad_x = int(0.35 * cluster['med_h'])
        kx0 = max(0, min(c[0] for c in cluster['comps']) - pad_x)
        kx1 = min(w - 1, max(c[0] + c[2] for c in cluster['comps']) + pad_x)
        # Edge glyph merged into the background (187s: white core on
        # white shirt, only outline fragments at the cluster baseline
        # beyond the extent) was cut by the band and shipped readable.
        # Extend the band to baseline-aligned fragments within ~1.6
        # glyph pitches of either end; background motifs off-baseline
        # or farther away stay excluded.
        _pitch = 1.15 * cluster['med_h']
        for _item in scored:
            for _c in _item[2]:
                if _c[3] < 0.3 * cluster['med_h']:
                    continue
                if abs((_c[1] + _c[3]) - cluster['bottom']) > \
                        max(0.35 * cluster['med_h'], 0.22 * h):
                    continue
                if kx1 < _c[0] + _c[2] and _c[0] <= kx1 + 1.6 * _pitch:
                    kx1 = min(w - 1, _c[0] + _c[2] + pad_x)
                elif _c[0] < kx0 and _c[0] + _c[2] >= kx0 - 1.6 * _pitch:
                    kx0 = max(0, _c[0] - pad_x)
        ky0 = max(0, int(cluster['bottom'] - cluster['med_h'] * 1.25))
        # Bottom margin must clear the outline below the core
        # components: stroke-half components put the cluster bottom
        # ~12px above the true glyph bottom at 257.3s (med_h 20.5
        # vs glyph height 38) and the old +0.25*med_h band cut the
        # bottom strokes, shipping them as readable fragments.
        ky1 = min(h - 1, int(cluster['bottom']
                             + max(cluster['med_h'] * 0.45, 8)))
        cv2.rectangle(keep, (kx0, ky0), (kx1, ky1), 255, -1)
        seed = cv2.bitwise_and(seed, keep)
        comps = [c for c in comps
                 if kx0 - 2 <= c[0] and c[0] + c[2] <= kx1 + 2
                 and ky0 - 2 <= c[1] and c[1] + c[3] <= ky1 + 2] \
            or cluster['comps']
    elif comps:
        # No aligned cluster (single-glyph / transition line): keep
        # only components where glyphs can sit, so a clothing mass
        # unioned from another threshold cannot widen the mask onto
        # background while the real glyph sits elsewhere (157.36s).
        _plausible = [c for c in comps
                      if _glyph_position_score([c], h, w) >= 0.5 * c[4]]
        if _plausible and len(_plausible) < len(comps):
            _keep = np.zeros((h, w), np.uint8)
            for (cx, cy, cw, ch, _a) in _plausible:
                cv2.rectangle(_keep, (max(0, cx - 2), max(0, cy - 2)),
                              (min(w - 1, cx + cw + 2),
                               min(h - 1, cy + ch + 2)), 255, -1)
            seed = cv2.bitwise_and(seed, _keep)
            comps = _plausible
    # An aligned cluster is glyph evidence even at low ROI coverage:
    # a short line in the wide sweep ROI covers <1% and the old 2%
    # floor discarded the correct seed for a local-contrast mask that
    # erased clothing (366s) / skin and shoes (74s/126s false cover).
    # A single plausible glyph in a wide ROI is <2% seed yet real
    # evidence (190.64s: one 8x42 stroke, area 232); discarding it
    # for the local-contrast fallback returned None and the segment
    # fell to a blur band for 13 frames.  Only weak-position seeds
    # take the fallback.
    if score <= 0 or not comps or (cluster is None
                                   and float(np.mean(seed > 0)) < 0.02
                                   and _glyph_position_score(comps, h, w)
                                   < 120):
        # Coloured text on a busy background: local-contrast fallback,
        # at half resolution (the full-res medianBlur was ~11ms/call
        # and fired on a third of mask builds).
        small = cv2.resize(roi, (max(16, w // 2), max(8, h // 2)),
                           interpolation=cv2.INTER_AREA)
        k = max(5, min(25, (small.shape[0] // 2) | 1))
        dist = cv2.absdiff(small, cv2.medianBlur(small, k)).max(axis=2)
        dist = cv2.resize(dist, (w, h), interpolation=cv2.INTER_NEAREST)
        seed, score, comps = _glyph_components(
            cv2, np, (dist > 52).astype(np.uint8) * 255, h, w)
        cluster = _aligned_glyph_cluster(comps, h, w)
        if score <= 0 or not comps:
            return None
    missing = _missing_glyph_cells(cluster, w)
    if fill_boxes:
        # LaMa is a large-mask model: mask the whole glyph band of the
        # OCR line.  Component masks miss shaded glyph interiors (the
        # 2026-12-21 render left grey CJK strokes over a white dress);
        # the OCR box geometry is more reliable than stroke colour.
        mask = np.zeros((h, w), np.uint8)
        if comps:
            pad = max(2, round(h * 0.10))
            # Vertical pad larger: core components end above the
            # outline's bottom stroke (257.3s fragments below mask).
            pad_y = max(pad, round(h * 0.16))
            for (cx, cy, cw, ch, _a) in comps:
                cv2.rectangle(mask, (max(0, cx - pad), max(0, cy - pad_y)),
                              (min(w - 1, cx + cw + pad),
                               min(h - 1, cy + ch + pad_y)), 255, -1)
            # No full-line bridge rectangle: it turned the whole line
            # into one flat block.  A small horizontal dilation covers
            # inter-glyph outline fragments while keeping background
            # texture between glyphs.
            mask = cv2.dilate(mask, np.ones((3, 7), np.uint8))
            # Component extent far narrower than the OCR line ROI:
            # merged coloured glyphs seed only part of the line
            # (red line mask covered x375-759 of an 822px ROI and
            # shipped the left half readable).  The OCR box already
            # bounds the line, so fill its band at the components'
            # vertical extent instead of trusting partial seeds.
            _fx0 = min(c[0] for c in comps)
            _fx1 = max(c[0] + c[2] for c in comps)
            if _fx1 - _fx0 < 0.6 * w:
                _fy0 = max(0, min(c[1] for c in comps) - pad_y)
                _fy1 = min(h - 1, max(c[1] + c[3] for c in comps) + pad_y)
                cv2.rectangle(mask, (int(0.04 * w), _fy0),
                              (int(0.96 * w), _fy1), 255, -1)
        else:
            inset_y = max(1, round(h * 0.06))
            cv2.rectangle(mask, (0, inset_y), (w - 1, h - 1 - inset_y), 255, -1)
        for (mx0, my0, mx1, my1) in missing:
            cv2.rectangle(mask, (mx0, my0), (mx1, my1), 255, -1)
        cap = 0.95
    else:
        # Dilation must swallow the dark outline + antialiasing around
        # the bright core.  Shrinking it to keep coverage <=0.30 left
        # the outline as a readable embossed ghost (330s/370s: whole
        # line still OCR-readable after cover).  Keep the full kernel
        # and only shrink if coverage would breach the mask cap.
        dil = max(5, min(13, round(h * 0.18))) | 1  # odd kernel: even dilate anchors off-centre
        mask = cv2.dilate(seed, np.ones((dil, dil), np.uint8))
        for (mx0, my0, mx1, my1) in missing:
            cv2.rectangle(mask, (mx0, my0), (mx1, my1), 255, -1)
        while dil > 5 and float(np.mean(mask > 0)) > 0.55:
            dil -= 2
            mask = cv2.dilate(seed, np.ones((dil, dil), np.uint8))
            for (mx0, my0, mx1, my1) in missing:
                cv2.rectangle(mask, (mx0, my0), (mx1, my1), 255, -1)
        cap = INPAINT_MAX_MASK_COVERAGE
    # Karaoke highlight: a saturated solid rectangle behind one word
    # of the line is not a glyph component in any luma candidate, so
    # the mask covered the plain words and shipped the highlighted
    # word fully readable (diverse karaoke case, 12/12 gate fails).
    # A wide solid saturated rectangle overlapping the mask band and
    # adjacent to the mask extent is highlight, not background: mask
    # its whole box.  Scattered saturated texture fails the solid/
    # wide/adjacent geometry.
    _mys, _mxs = np.where(mask > 0)
    if len(_mys):
        # Coloured glyph cores (red/cyan at mid luma) are not in any
        # luma seed; a hue-consistent aligned saturation cluster in
        # the mask band is the coloured line itself -- mask its
        # strokes too, or cyan fragments ship (diverse colored case).
        _hsv0 = _hsv_mask
        _sseed0, _ss0, _scomps0 = _glyph_components(
            cv2, np, cv2.inRange(_hsv0[:, :, 1], 100, 255), h, w,
            strict=True)
        _hues0 = []
        for _cx, _cy, _cw, _ch, _ca in _scomps0:
            _m0 = _sseed0[_cy:_cy + _ch, _cx:_cx + _cw] > 0
            _hues0.append(float(np.median(
                _hsv0[_cy:_cy + _ch, _cx:_cx + _cw, 0][_m0]))
                if _m0.any() else -1.0)
        _subset0 = []
        for _hv in _hues0:
            if _hv < 0:
                continue
            _cand0 = [_scomps0[_j] for _j, _hv2 in enumerate(_hues0)
                      if _hv2 >= 0 and min(abs(_hv2 - _hv),
                                           180 - abs(_hv2 - _hv)) <= 12]
            if len(_cand0) > len(_subset0):
                _subset0 = _cand0
        _cl0 = _aligned_glyph_cluster(_subset0, h, w) \
            if len(_subset0) >= 3 else None
        if _cl0 and len(_cl0['comps']) >= 3:
            _band0 = np.zeros((h, w), np.uint8)
            for _cx, _cy, _cw, _ch, _ca in _cl0['comps']:
                cv2.rectangle(_band0, (_cx, _cy),
                              (min(w - 1, _cx + _cw),
                               min(h - 1, _cy + _ch)), 255, -1)
            _add0 = cv2.bitwise_and(_sseed0, _band0)
            mask = cv2.bitwise_or(
                mask, cv2.dilate(_add0, np.ones((7, 7), np.uint8)))
            _mys, _mxs = np.where(mask > 0)
        # Raw components, not glyph geometry: the rectangle is wider
        # than any glyph cap and merges with saturated background.
        _hsv = _hsv_mask
        _n, _lab, _stats, _cen = cv2.connectedComponentsWithStats(
            cv2.inRange(_hsv[:, :, 1], 160, 255), 8)
        for _li in range(1, _n):
            _cx, _cy, _cw, _ch, _ca = [int(v) for v in _stats[_li]]
            if (_cw < 2.2 * _ch or _ca < 0.70 * _cw * _ch
                    or not (0.25 * h <= _ch <= 0.95 * h)):
                continue
            _voverlap = min(_cy + _ch, int(_mys.max()) + 1) \
                - max(_cy, int(_mys.min()))
            _hgap = max(int(_mxs.min()) - (_cx + _cw),
                        _cx - (int(_mxs.max()) + 1), 0)
            if _voverlap < 0.5 * _ch or _hgap > 1.5 * _ch:
                continue
            _comp = _lab[_cy:_cy + _ch, _cx:_cx + _cw] == _li
            _hues = _hsv[_cy:_cy + _ch, _cx:_cx + _cw, 0][_comp]
            _med = float(np.median(_hues))
            _hue_frac = float(np.mean(
                np.minimum(np.abs(_hues.astype(np.float32) - _med),
                           180 - np.abs(_hues.astype(np.float32) - _med))
                <= 12))
            if _hue_frac >= 0.55:
                cv2.rectangle(mask, (_cx, _cy),
                              (min(w - 1, _cx + _cw),
                               min(h - 1, _cy + _ch)), 255, -1)
    if not _validate_inpaint_mask(mask, roi.shape, max_coverage=cap):
        return None
    return mask


def _subtitle_presence(cv2, np, roi, confirm=True, ocr_evidence=False):
    """True when the ROI really contains outlined subtitle glyphs.

    Tracked OCR intervals over-merge successive lines/scenes: on Luis's
    383s video ~1/3 of active box-seconds had no subtitle at all, yet
    the mask erased clothing patterns (palm-tree shorts, paisley) and
    the residual gate counted that background as leftover glyphs.
    Burned-in subtitles are a bright core with a dark outline (or the
    reverse); require glyph-like strict components whose surrounding
    ring is mostly the opposite polarity.  Half-resolution keeps the
    check ~1ms so absent segments can recheck every frame and catch a
    line that starts mid-second.  An absent verdict is never trusted at
    half resolution alone: it is confirmed at full resolution first
    (see below), because the absent-skip path bypasses both cover and
    the residual quality gate.
    """
    if roi.shape[0] < 12 or roi.shape[1] < 24:
        return True  # too small to judge: never skip cover
    small = cv2.resize(roi, (max(32, roi.shape[1] // 2),
                             max(16, roi.shape[0] // 2)),
                       interpolation=cv2.INTER_AREA)
    if _presence_at_scale(cv2, np, small):
        return True
    if not confirm:
        # Absent-segment recheck throttle: full/cluster confirmation
        # costs ~8 component labelings and absent frames are the
        # majority in gaps.  Half-res catches most onsets the same
        # frame; the caller confirms fully every few rechecks, so a
        # half-blind line is delayed at most a few frames, not missed.
        return False
    # Strict aligned-cluster evidence: a short line in a wide ROI
    # (2 glyphs at 366s, seed fraction <0.8%) fails every fraction
    # threshold above, yet its components share baseline/height/fill
    # exactly like a long line.  Solid low-baseline motifs (shoes,
    # skin) fail the strict cluster bar, so this also gates the sweep.
    _h, _w = roi.shape[:2]
    _gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    _precomp = {}
    for _lo, _hi in ((165, 255), (0, 70), (0, 140)):
        _seed, _score, _comps = _glyph_components(
            cv2, np, cv2.inRange(_gray, _lo, _hi), _h, _w, strict=True)
        if _lo == 0:
            # The full-res confirm below re-labels these exact two
            # candidates on the same ROI; hand it the results instead
            # of paying two more connected-components passes.
            _precomp[(_lo, _hi)] = (_seed, _comps)
        if _aligned_glyph_cluster(_comps, _h, _w, strict=True):
            return True
    if ocr_evidence:
        # OCR already found this line; presence must not veto coloured /
        # mid-luma glyphs just because they lack a bright/dark luma core
        # (red/cyan/gray-140 text shipped 100% visible while the glyph
        # mask itself worked).  Saturation + local contrast candidates,
        # loose aligned cluster (bold Latin fails strict fill<=0.50).
        # Synthetic sweep keeps the strict bar above: no OCR evidence.
        _hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        _small = cv2.resize(roi, (max(16, _w // 2), max(8, _h // 2)),
                            interpolation=cv2.INTER_AREA)
        _k = max(5, min(25, (_small.shape[0] // 2) | 1))
        _dist = cv2.resize(
            cv2.absdiff(_small, cv2.medianBlur(_small, _k)).max(axis=2),
            (_w, _h), interpolation=cv2.INTER_NEAREST)
        for _cand in (cv2.inRange(_gray, 140, 255),
                      cv2.inRange(_hsv[:, :, 1], 100, 255),
                      (_dist > 52).astype(np.uint8) * 255):
            _seed, _score, _comps = _glyph_components(
                cv2, np, _cand, _h, _w, strict=True)
            if len(_comps) >= 4 and float(np.mean(_seed > 0)) >= 0.01 \
                    and _aligned_glyph_cluster(_comps, _h, _w):
                return True
    # Half-res absent is blind to short bright-background lines: the
    # mid-grey outline dilutes below the component thresholds and a
    # 2-glyph line (e.g. white robe/bedding frames at 328s/331s/341s/
    # 354s/361s) yields <4 components, so whole readable lines were
    # absent-skipped and the quality gate -- which only counts covered
    # frames -- still reported 13/13 and 21/21 on the 200-240s and
    # 320-370s segments.  Full-res confirmation (~2.3ms/ROI, absent
    # verdicts only) flagged 10/10 such sampled lines with no false
    # positive on the other 100 absent samples (palm shorts, door
    # handles, brick, monitors) from those segments.
    return _presence_at_scale(cv2, np, roi, _gray=_gray, _precomp=_precomp)


def _presence_at_scale(cv2, np, small, _gray=None, _precomp=None):
    h, w = small.shape[:2]
    gray = _gray if _gray is not None else cv2.cvtColor(
        small, cv2.COLOR_BGR2GRAY)
    for (lo, hi), bright in (((195, 255), True), ((0, 70), False)):
        if _precomp and (lo, hi) in _precomp:
            # Identical candidate/strict geometry already labelled by
            # the caller; the raw-fraction skip below is subsumed by
            # the seed-fraction skip (seed is a subset of raw).
            seed, comps = _precomp[(lo, hi)]
        else:
            cand = cv2.inRange(gray, lo, hi)
            if float(np.mean(cand > 0)) < 0.006:
                continue  # seed fraction <= raw fraction: floor unreachable
            seed, _score, comps = _glyph_components(cv2, np, cand, h, w,
                                                    strict=True)
        if not comps:
            continue
        frac = float(np.mean(seed > 0))
        if frac < 0.006:
            continue
        ring = (cv2.dilate(seed, np.ones((5, 5), np.uint8)) > 0) & (seed == 0)
        if int(ring.sum()) < 20:
            continue
        ring_frac = float(np.mean(gray[ring] < 90)) if bright else \
            float(np.mean(gray[ring] > 180))
        if (frac >= 0.008 and ring_frac >= 0.08) or \
                (frac >= 0.03 and ring_frac >= 0.03):
            return True
        # Thin-outline text: half-res dilutes the outline ring to
        # background grey, but glyph bottoms still share one baseline
        # (background motifs scatter: bottom std 0.4-1.3x glyph height
        # vs <=0.2x for real lines on Luis's video).
        if frac >= 0.015 and len(comps) >= 4:
            bottoms = np.array([y + ch for _x, y, _w, ch, _a in comps],
                               dtype=np.float64)
            heights = np.array([ch for _x, _y, _w, ch, _a in comps],
                               dtype=np.float64)
            if float(bottoms.std()) <= max(2.0, 0.22 * float(np.median(heights))):
                return True
    # White subtitle on a bright background (white shirt/bedding on
    # Luis's 383s video, e.g. 203s/232s/326s/363s): the white core is
    # indistinguishable from the background and the outline is mid-grey
    # (~120-140), so neither polarity above fires and whole lines
    # shipped readable.  The grey outline still forms glyph-like
    # components sharing one baseline.  On 62 labelled present / 24
    # absent grid frames from that video this lifts presence recall
    # 56/62 -> 61/62 with no new absent false positives.
    if _precomp and (0, 140) in _precomp:
        seed, comps = _precomp[(0, 140)]
    else:
        _cand140 = cv2.inRange(gray, 0, 140)
        if float(np.mean(_cand140 > 0)) < 0.01:
            return False
        seed, _score, comps = _glyph_components(
            cv2, np, _cand140, h, w, strict=True)
    if len(comps) >= 4 and float(np.mean(seed > 0)) >= 0.01:
        bottoms = np.array([y + ch for _x, y, _w, ch, _a in comps],
                           dtype=np.float64)
        heights = np.array([ch for _x, _y, _w, ch, _a in comps],
                           dtype=np.float64)
        # Outline components are hollow strokes (median fill ~0.3);
        # filled clothing motifs on one baseline are solid (~0.75).
        fills = np.array([a / max(1, cw * ch)
                          for _x, _y, cw, ch, a in comps], dtype=np.float64)
        if float(bottoms.std()) <= 0.65 * float(np.median(heights)) \
                and float(np.median(fills)) <= 0.5:
            return True
    return False


def _mass_like_comp(comp, h, w, loose=False):
    """Background-mass geometry: too tall/solid/wide to be a glyph.

    Subtitle glyphs in a padded line ROI are ~0.26-0.56 of ROI height
    (strict cluster bar), hollow-stroke fill and roughly square.  The
    17 residual gate failures left on Luis's 383.5s video at v46 were
    1-2 such masses each (arm/shirt/table/robe/silhouette, height
    38-69px in a 90px ROI, subtitle already gone, independent OCR
    clean); counting them made escalation re-inpaint 4x chasing
    background it must not erase.  ``loose`` is only for matching an
    unchanged background object against the original ROI.
    """
    x, _y, cw, ch, area = comp
    fill = area / max(1, cw * ch)
    if loose:
        return (ch > 0.42 * h or fill > 0.62 or cw > 1.6 * ch
                or ((x <= 1 or x + cw >= w - 1) and ch > 0.40 * h))
    return ch > 0.60 * h or fill > 0.78 or cw > 2.0 * ch


def _comp_iou(a, b):
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1 = min(a[0] + a[2], b[0] + b[2])
    y1 = min(a[1] + a[3], b[1] + b[3])
    if x1 <= x0 or y1 <= y0:
        return 0.0
    inter = (x1 - x0) * (y1 - y0)
    return inter / max(1, a[2] * a[3] + b[2] * b[3] - inter)


def _residual_kept_comps(cv2, np, roi, cand, zone, orig, orig_cand):
    """Glyph-like components of one polarity candidate that are not
    background mass and not an unchanged background object.

    A component matching a loose-mass component in the original ROI
    at the same place with (near-)identical pixels is scene content
    the cover correctly left alone (robe fold, palm print, glass-door
    silhouette).  A leftover glyph the cover touched has changed
    pixels; a reconstruction blob matches nothing in the original.
    Both still count -- this must never hide readable text.
    """
    h, w = roi.shape[:2]
    seed, _score, comps = _glyph_components(cv2, np, cand, h, w,
                                            strict=True)
    if not comps:
        return seed, []
    allowed = None
    if zone is not None and zone.shape[:2] == (h, w):
        allowed = cv2.dilate(zone, np.ones((15, 15), np.uint8)) > 0

    def _in_zone(c):
        return allowed is None or allowed[min(h - 1, c[1] + c[3] // 2),
                                           min(w - 1, c[0] + c[2] // 2)]

    # Cluster rescue: a baseline-aligned cluster of >=3 similar
    # components is a text line even in a tight ROI where each glyph
    # is >0.60 of ROI height (bold Latin / karaoke); mass exclusion
    # must never hide it.  Background masses are 1-2 lone components.
    _cluster = _aligned_glyph_cluster(comps, h, w)
    _cluster_comps = set()
    if _cluster and len(_cluster['comps']) >= 3:
        _cluster_comps = {tuple(c) for c in _cluster['comps']}
    orig_mass = []
    if orig is not None and orig_cand is not None \
            and orig.shape[:2] == (h, w):
        # The gate re-judges the same original ROI for before/after/
        # every escalation candidate; cache its components per
        # candidate polarity (checksum guards id reuse).
        _cache = getattr(_residual_kept_comps, '_orig_cache', None)
        if _cache is None:
            _cache = _residual_kept_comps._orig_cache = {}
        _key = (id(orig), h, w,
                hash(orig[::4, ::4].tobytes()),
                hash(orig_cand[::2, ::2].tobytes()))
        _hit = _cache.get(_key)
        if _hit is None:
            _os, _osc, ocomps = _glyph_components(
                cv2, np, orig_cand, h, w, strict=True)
            _ocluster = _aligned_glyph_cluster(ocomps, h, w)
            _ocluster_comps = ({tuple(c) for c in _ocluster['comps']}
                               if _ocluster
                               and len(_ocluster['comps']) >= 3 else set())
            _hit = [c for c in ocomps
                    if _mass_like_comp(c, h, w, loose=True)
                    and tuple(c) not in _ocluster_comps]
            if len(_cache) > 64:
                _cache.clear()
            _cache[_key] = _hit
        orig_mass = [c for c in _hit if _in_zone(c)]
    kept = []
    for c in comps:
        if not _in_zone(c):
            continue
        if tuple(c) in _cluster_comps:
            kept.append(c)
            continue
        if _mass_like_comp(c, h, w):
            continue
        if orig_mass and any(_comp_iou(c, m) >= 0.45 for m in orig_mass):
            x, y, cw, ch, _a = c
            sub_seed = seed[y:y + ch, x:x + cw] > 0
            if sub_seed.any():
                diff = np.abs(roi[y:y + ch, x:x + cw].astype(np.int16)
                              - orig[y:y + ch, x:x + cw].astype(np.int16)
                              ).max(axis=2)[sub_seed]
                # Mostly-unchanged: a mass whose edge the mask grazed
                # (t278 shirt) is still background; a leftover glyph
                # the cover worked on changed across its strokes.
                if float(np.median(diff)) <= 6.0 and \
                        float(np.mean(diff > 25)) <= 0.35:
                    continue  # unchanged background object
        kept.append(c)
    return seed, kept


def _glyph_residual(cv2, np, roi, zone=None, orig=None):
    """Fraction of ROI still covered by glyph-like seed components.

    With ``zone`` (the segment mask) only residual inside its dilation
    counts: striped walls / packaging print elsewhere in the ROI are
    background, and counting them made the gate escalate segments
    whose glyphs were already gone (identical residual for every
    strategy at 36s/134s on Luis's video).  Background-mass
    components and unchanged background objects (see
    _residual_kept_comps) never count; leftover glyphs and
    reconstruction blobs still do.
    """
    h, w = roi.shape[:2]
    if h < 8 or w < 16:
        return 0.0
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    ogray = cv2.cvtColor(orig, cv2.COLOR_BGR2GRAY) \
        if orig is not None and orig.shape[:2] == (h, w) else None
    allowed = None
    if zone is not None and zone.shape[:2] == (h, w):
        allowed = cv2.dilate(zone, np.ones((15, 15), np.uint8)) > 0
    # Saturation candidate: red/cyan/green glyphs sit at mid luma
    # (~110-165) and were invisible to every luma candidate, so a
    # readable coloured line passed the gate at residual 0.0.
    _cands = [(cv2.inRange(gray, lo, hi),
               cv2.inRange(ogray, lo, hi) if ogray is not None else None)
              for lo, hi in ((180, 255), (210, 255), (0, 55), (0, 85))]
    _hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    _sat = _hsv[:, :, 1]
    _osat = cv2.cvtColor(orig, cv2.COLOR_BGR2HSV)[:, :, 1] \
        if orig is not None and orig.shape[:2] == (h, w) else None
    _cands.append((cv2.inRange(_sat, 100, 255),
                   cv2.inRange(_osat, 100, 255)
                   if _osat is not None else None))
    # Mid-luma candidate: semi-transparent white (alpha ~0.35-0.55
    # over a dark scene) and flat grey glyphs land at luma 125-205,
    # between every bright/dark candidate, and shipped readable at
    # residual 0.0.  Like saturation it counts only as a baseline-
    # aligned cluster: skin/gradient/foliage mid-luma masses form
    # no cluster (0.0 on 60 real clean ROIs + synthetic clean).
    _cands.append((cv2.inRange(gray, 125, 205),
                   cv2.inRange(ogray, 125, 205)
                   if ogray is not None else None))
    best = 0.0
    for _ci, (_cand, _ocand) in enumerate(_cands):
        seed, kept = _residual_kept_comps(
            cv2, np, roi, _cand, zone, orig, _ocand)
        if _ci == len(_cands) - 1:
            # Mid-luma only counts as an aligned glyph cluster.
            _cl = _aligned_glyph_cluster(kept, h, w)
            kept = _cl['comps'] if _cl and len(_cl['comps']) >= 3 \
                else []
        if _ci == len(_cands) - 2:
            # Saturation only counts as a hue-consistent aligned
            # glyph cluster: saturated background texture (foliage,
            # clothing, synthetic noise bg) forms scattered multi-hue
            # components whose raw area false-failed every 1080p gate
            # frame, while a coloured line's glyphs share one hue
            # (exact in synthetic red/cyan) and one baseline.
            _hue = _hsv[:, :, 0]  # reuse saturation conversion
            _comp_hue = []
            for _x, _y, _cw, _ch, _a in kept:
                _m = seed[_y:_y + _ch, _x:_x + _cw] > 0
                _comp_hue.append(float(np.median(
                    _hue[_y:_y + _ch, _x:_x + _cw][_m])) if _m.any()
                    else -1.0)
            _best_subset = []
            for _i, _hv in enumerate(_comp_hue):
                if _hv < 0:
                    continue
                _subset = [kept[_j] for _j, _hv2 in enumerate(_comp_hue)
                           if _hv2 >= 0 and min(abs(_hv2 - _hv),
                                                180 - abs(_hv2 - _hv)) <= 12]
                if len(_subset) > len(_best_subset):
                    _best_subset = _subset
            _cl = _aligned_glyph_cluster(_best_subset, h, w) \
                if len(_best_subset) >= 2 else None
            # Red glyphs merge into 2 saturation blobs (area ~2.8%
            # of ROI); a 2-comp hue-consistent cluster that large is
            # text, not texture.  Small 2-comp subsets stay excluded.
            kept = _cl['comps'] if _cl and (
                len(_cl['comps']) >= 3
                or sum(c[4] for c in _cl['comps']) >= 0.008 * h * w) \
                else []
        area = 0
        for x, y, cw, ch, _a in kept:
            sub = seed[y:y + ch, x:x + cw]
            if allowed is not None:
                sub = np.where(allowed[y:y + ch, x:x + cw], sub, 0)
            area += int(np.count_nonzero(sub))
        best = max(best, area / (h * w))
    return best


def _band_zone(np, mask):
    """Glyph band around a mask, expanded ~1.5 glyphs horizontally.

    Full-ROI-width bands counted in-scene text/texture elsewhere in
    the band (milk carton print, palm shorts) as residual failures;
    mask-only zones missed edge glyphs outside the mask (187s).
    """
    if mask is None:
        return None
    ys, xs = np.where(mask > 0)
    if len(ys) == 0:
        return mask
    zone = np.zeros_like(mask)
    y0 = max(0, int(ys.min()) - 4)
    y1 = min(mask.shape[0], int(ys.max()) + 5)
    expand = max(24, int((ys.max() - ys.min()) * 1.4))
    x0 = max(0, int(xs.min()) - expand)
    x1 = min(mask.shape[1], int(xs.max()) + expand + 1)
    zone[y0:y1, x0:x1] = 255
    return zone


def _outline_residual(cv2, np, roi, zone=None, orig=None):
    """Aligned-cluster residual: catches the embossed outline ghost.

    _glyph_residual counts strict seed components; the dark outline
    left after core removal forms no strict seed, so the gate reported
    256/259 while whole lines stayed OCR-readable (330s/370s).  The
    outline does form a baseline-aligned cluster, like the glyphs it
    came from.  Returns cluster area fraction of the ROI.  Same
    background-mass / unchanged-object exclusion as _glyph_residual:
    at t278 the outline residual was two shirt masses, not a ghost.
    """
    h, w = roi.shape[:2]
    if h < 8 or w < 16:
        return 0.0
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    ogray = cv2.cvtColor(orig, cv2.COLOR_BGR2GRAY) \
        if orig is not None and orig.shape[:2] == (h, w) else None
    best = 0.0
    for lo, hi in ((180, 255), (0, 85), (0, 140)):
        _seed, kept = _residual_kept_comps(
            cv2, np, roi, cv2.inRange(gray, lo, hi), zone, orig,
            cv2.inRange(ogray, lo, hi) if ogray is not None else None)
        cluster = _aligned_glyph_cluster(kept, h, w, strict=True)
        if cluster:
            best = max(best, sum(c[4] for c in cluster['comps']) / (h * w))
    return best


def _cover_naturalness(cv2, np, fixed, mask):
    """Measurable cover naturalness for one sampled covered ROI.

    Returns (ok, tex_ratio, boundary) or None when unmeasurable
    (mask/ring too small -- excluded from the denominator, never
    counted as a pass).  Denominator definition (2026-12-24): gate-
    sampled (1 fps) frames where a subtitle was present and a cover
    was actually applied; absent frames are counted separately and
    never dilute this rate.  A sample is natural only when BOTH:
    - texture: Laplacian energy of the Gaussian-blurred (sigma 1.5)
      result inside the mask is 0.35-2.2x the surrounding 15px ring.
      Blurring first makes the detail-blend fine grain unable to
      fake texture over a flat smudge blob (raw Laplacian read ~0.9
      on blobs whose blurred ratio was 0.25-0.34).
    - boundary: mean colour of the inner mask edge vs the outer
      edge differs by <=3.0 (the pale rectangular seam read 6-15).
    Readability (glyph/outline residual) is judged separately; a
    frame must pass residual AND naturalness to count toward the
    ~95% natural-cover goal.  Calibrated on 19 present frames of
    Luis's 383.5s video incl. t366/t370 (see FAILURE_REPORT_AUDIT
    section 10).
    """
    if mask is None or fixed is None or mask.shape[:2] != fixed.shape[:2]:
        return None
    inside = mask > 0
    ring = (cv2.dilate(mask, np.ones((15, 15), np.uint8)) > 0) & ~inside
    if int(inside.sum()) < 50 or int(ring.sum()) < 50:
        return None
    gray = cv2.cvtColor(fixed, cv2.COLOR_BGR2GRAY).astype(np.float32)
    lap = np.abs(cv2.Laplacian(cv2.GaussianBlur(gray, (0, 0), 1.5),
                               cv2.CV_32F, ksize=3))
    ring_tex = float(lap[ring].mean())
    inside_tex = float(lap[inside].mean())
    if ring_tex < 0.8:  # flat background: ratio is noise, seam decides
        tex = 1.0 if inside_tex < 2.0 else inside_tex / 0.8
    else:
        tex = inside_tex / ring_tex
    inner_edge = inside & ~(cv2.erode(mask, np.ones((3, 3), np.uint8)) > 0)
    outer_edge = (cv2.dilate(mask, np.ones((3, 3), np.uint8)) > 0) & ~inside
    if int(inner_edge.sum()) < 20 or int(outer_edge.sum()) < 20:
        return None
    boundary = float(abs(fixed[inner_edge].astype(np.float32).mean(0)
                         - fixed[outer_edge].astype(np.float32).mean(0)).mean())
    return (0.35 <= tex <= 2.2 and boundary <= 3.0), tex, boundary


def _lama_model_path():
    local = os.environ.get('LOCALAPPDATA')
    base = Path(local) / 'VideoDubTool' if local else \
        Path.home() / '.cache' / 'video-dub-tool'
    return base / 'models' / 'lama_fp32.onnx'


def _ensure_lama_model(log=None, allow_download=True):
    """Return verified local LaMa model path or None (Telea fallback)."""
    path = _lama_model_path()
    try:
        if path.is_file() and path.stat().st_size == LAMA_MODEL_BYTES:
            if getattr(_ensure_lama_model, '_verified', None) == str(path):
                return path
            digest = hashlib.sha256()
            with path.open('rb') as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b''):
                    digest.update(chunk)
            if digest.hexdigest() == LAMA_MODEL_SHA256:
                _ensure_lama_model._verified = str(path)
                return path
            path.unlink(missing_ok=True)  # corrupt model: re-download
    except OSError:
        pass
    if not allow_download or os.environ.get('VDT_NO_LAMA_DOWNLOAD') == '1':
        return None
    import urllib.request
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix('.onnx.tmp')
        if log:
            log('Tải mô hình LaMa che text tự nhiên một lần duy nhất '
                '(208 MB, Apache-2.0, chạy hoàn toàn trên máy; '
                'không gửi khung hình tới API).')
        digest = hashlib.sha256()
        got = 0
        with urllib.request.urlopen(LAMA_MODEL_URL, timeout=120) as resp, \
                open(tmp, 'wb') as fh:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                fh.write(chunk); digest.update(chunk); got += len(chunk)
        if got != LAMA_MODEL_BYTES or digest.hexdigest() != LAMA_MODEL_SHA256:
            tmp.unlink(missing_ok=True)
            if log:
                log('Mô hình LaMa tải về không khớp kiểm tra toàn vẹn; '
                    'dùng che text Telea dự phòng.')
            return None
        tmp.replace(path)
        return path
    except Exception:
        try:
            path.with_suffix('.onnx.tmp').unlink(missing_ok=True)
        except Exception:
            pass
        if log:
            log('Chưa tải được mô hình LaMa; dùng che text Telea dự phòng.')
        return None


def _lama_session(log=None, allow_download=True):
    global _LAMA_SESSION, _LAMA_SESSION_TRIED, _LAMA_DOWNLOAD_THREAD
    global _LAMA_SESSION_THREADS
    if _LAMA_SESSION is not None:
        if _LAMA_SESSION_THREADS == _thread_alloc()['lama_intra']:
            return _LAMA_SESSION
        _LAMA_SESSION = None  # budget changed: rebuild with new cap
    # Never block a job on the 208 MB first download: it once pushed OCR
    # background to 5m17 and the whole job to 9m01. Download in a daemon
    # thread; this job uses Telea+quality-gate blur, the next gets LaMa.
    _path = _lama_model_path()
    if allow_download and not (_path.is_file() and _path.stat().st_size == LAMA_MODEL_BYTES):
        if _LAMA_DOWNLOAD_THREAD is None or not _LAMA_DOWNLOAD_THREAD.is_alive():
            import threading
            _LAMA_DOWNLOAD_THREAD = threading.Thread(
                target=lambda: _ensure_lama_model(log=log, allow_download=True),
                daemon=True, name='vdt-lama-download')
            _LAMA_DOWNLOAD_THREAD.start()
            if log:
                log('LaMa chưa có trên máy: tải nền 208 MB cho lần chạy sau; '
                    'lần này che text bằng Telea để giữ mục tiêu 5 phút.')
        return None
    model = _ensure_lama_model(log=log, allow_download=False)
    _LAMA_SESSION_TRIED = True
    if model is None:
        return None
    try:
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = _thread_alloc()['lama_intra']  # plates overlap the frame loop; intra>alloc starves it
        opts.inter_op_num_threads = 1
        _LAMA_SESSION = ort.InferenceSession(
            str(model), sess_options=opts,
            providers=['CPUExecutionProvider'])
        _LAMA_SESSION_THREADS = opts.intra_op_num_threads
        return _LAMA_SESSION
    except Exception:
        if log:
            log('Không khởi tạo được LaMa trên máy này; dùng Telea dự phòng.')
        return None


def prewarm_lama(log=None):
    """Create the LaMa session in background at job start.

    Session creation measured ~15s on the weak VM; doing it lazily inside
    the plate phase ate the whole inpaint budget and produced a partial
    cover. Prewarming overlaps it with download/ASR instead.
    """
    if _LAMA_SESSION is not None:
        return
    import threading
    threading.Thread(target=lambda: _lama_session(log=log),
                     daemon=True, name='vdt-lama-prewarm').start()


def _composite_mask(cv2, np, dst, src, mask, dilate=0):
    """Binary composite inside (optionally dilated) mask.

    cv2.copyTo with a Gaussian-blurred mask is NOT alpha blending: it
    copies wherever the blurred mask is non-zero, including the ring
    outside the glyph mask where src still contains outline fragments --
    that ring is exactly the leftover glyph bits seen on real renders.
    """
    m = mask
    if dilate:
        m = cv2.dilate(m, np.ones((dilate, dilate), np.uint8))
    out = dst.copy()
    cv2.copyTo(src, m, out)
    return out


def _alpha_blend_mask(cv2, np, dst, src, mask):
    """True alpha feather; only for src with no glyphs (blurred ROI)."""
    alpha = cv2.GaussianBlur(mask, (0, 0), 1.5).astype(np.float32) / 255.0
    # Full strength only in the eroded core; the outer ~2px feather
    # into the original frame so the patch edge does not read as a
    # rectangle outline.  (src has no glyphs, so feathering is safe.)
    core = cv2.erode(mask, np.ones((5, 5), np.uint8)) > 0
    alpha = np.maximum(alpha, core.astype(np.float32))
    return (src.astype(np.float32) * alpha[:, :, None]
            + dst.astype(np.float32) * (1.0 - alpha[:, :, None])).astype(np.uint8)


def _lama_prepare(cv2, np, roi, mask):
    h, w = roi.shape[:2]
    ys, xs = np.where(mask > 0)
    if len(xs) == 0:
        return None
    cx, cy = (xs.min() + xs.max()) / 2, (ys.min() + ys.max()) / 2
    side = int(max(xs.max() - xs.min(), ys.max() - ys.min()) * 1.9)
    side = max(side, h * 3, 96)
    x0 = int(max(0, min(w - 1, cx - side / 2)))
    y0 = int(max(0, min(h - 1, cy - side / 2)))
    x1, y1 = min(w, x0 + side), min(h, y0 + side)
    crop = roi[y0:y1, x0:x1]
    cmask = mask[y0:y1, x0:x1]
    ch, cw = crop.shape[:2]
    scale = 512.0 / max(cw, ch)
    nw, nh = max(8, round(cw * scale)), max(8, round(ch * scale))
    ox, oy = (512 - nw) // 2, (512 - nh) // 2
    # BORDER_REPLICATE, never REFLECT: a wide short subtitle ROI
    # letterboxed to 512x512 reflect-tiles the glyph line above and
    # below the masked centre copy, and LaMa then reconstructs the
    # text from its own reflections (275.8s/370s shipped readable
    # through plates; replicate padding resid 0.037->0.024 and
    # 0.062->0.010 on those frames, naturalness restored).
    image = cv2.copyMakeBorder(
        cv2.resize(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB), (nw, nh),
                   interpolation=cv2.INTER_LINEAR),
        oy, 512 - nh - oy, ox, 512 - nw - ox, cv2.BORDER_REPLICATE)
    m512 = cv2.copyMakeBorder(
        cv2.resize(cmask, (nw, nh), interpolation=cv2.INTER_NEAREST),
        oy, 512 - nh - oy, ox, 512 - nw - ox, cv2.BORDER_CONSTANT, value=0)
    return {'roi': roi, 'crop': crop, 'cmask': cmask, 'x0': x0, 'y0': y0,
            'x1': x1, 'y1': y1, 'cw': cw, 'ch': ch, 'nw': nw, 'nh': nh,
            'ox': ox, 'oy': oy, 'image': image, 'm512': m512}


def _lama_finish(cv2, np, prep, out):
    out = out.transpose(1, 2, 0).astype(np.float32)
    if out.size and float(out.max()) <= 1.5:
        out = (out - float(out.min())) / max(
            1e-6, float(out.max() - out.min())) * 255.0
    ox, oy, nw, nh = prep['ox'], prep['oy'], prep['nw'], prep['nh']
    filled = cv2.cvtColor(
        cv2.resize(np.clip(out[oy:oy + nh, ox:ox + nw], 0, 255).astype(np.uint8),
                   (prep['cw'], prep['ch']), interpolation=cv2.INTER_LINEAR),
        cv2.COLOR_RGB2BGR)
    result = prep['roi'].copy()
    # Binary composite inside the dilated mask: alpha feathering
    # blended the original dark outline back in around the mask
    # edge, leaving the faint readable ghost on plate frames
    # (172.2s/175.9s).  LaMa's output just outside the mask is its
    # reconstruction of unmasked background, so the hard edge at
    # +2px does not draw the rectangle seam the feather avoided.
    result[prep['y0']:prep['y1'], prep['x0']:prep['x1']] = _composite_mask(
        cv2, np, prep['crop'], filled, prep['cmask'], dilate=5)
    return result


def _lama_feeds(session, np, preps):
    feeds = {}
    for inp in session.get_inputs():
        if 'mask' in inp.name.lower():
            feeds[inp.name] = np.stack(
                [p['m512'][None].astype(np.float32) / 255.0 for p in preps])
        else:
            feeds[inp.name] = np.stack(
                [p['image'].transpose(2, 0, 1).astype(np.float32) / 255.0
                 for p in preps])
    return feeds


def _lama_inpaint_roi(session, cv2, np, roi, mask):
    """LaMa reconstruct one ROI; composite only inside the mask."""
    prep = _lama_prepare(cv2, np, roi, mask)
    if prep is None:
        return roi
    out = session.run(None, _lama_feeds(session, np, [prep]))[0][0]
    return _lama_finish(cv2, np, prep, out)


def _lama_inpaint_rois(session, cv2, np, items):
    """Batched LaMa: identical per-plate output (measured max abs diff
    0.0 vs singles), ~40% less wall per plate at batch 4 on the VM.
    Falls back to singles if the graph rejects a batch."""
    preps = [_lama_prepare(cv2, np, roi, mask) for roi, mask in items]
    results = [roi for roi, _mask in items]
    live = [(i, p) for i, p in enumerate(preps) if p is not None]
    if not live:
        return results
    try:
        outs = session.run(None, _lama_feeds(
            session, np, [p for _i, p in live]))[0]
        if len(outs) != len(live):
            raise RuntimeError('lama batch size mismatch')
    except Exception:
        return [_lama_inpaint_roi(session, cv2, np, roi, mask)
                for roi, mask in items]
    for (i, prep), out in zip(live, outs):
        results[i] = _lama_finish(cv2, np, prep, out)
    return results


_DETAIL_CACHE = {}


def _blurred_lap(cv2, np, img):
    """Laplacian energy after sigma-1.5 blur (naturalness texture)."""
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32)
    return np.abs(cv2.Laplacian(cv2.GaussianBlur(gray, (0, 0), 1.5),
                                cv2.CV_32F, ksize=3))


def _detail_blend(cv2, np, roi, fixed, mask):
    """Feather-inside + measured detail restore for Telea output.

    Root-cause round 2026-12-24 (full 383.5s, natural 266/284):
    the 18 natural failures split into low-texture fill smudge
    (tex 0.25-0.32 over brick/paisley/carton/glass), high-texture
    glyph overshoot (tex 2.4-3.7 over smooth skin/wall -- the
    unconditional 2x unsharp + fine grain), seam (inner/outer edge
    colour diff 3.8-4.2) and blur-band frames.  Fixes, all measured
    against the same blurred-Laplacian texture the naturalness
    gate uses (fine grain cannot fake it, metric unchanged):
    - unsharp strength adapts to the reconstruction's measured
      texture ratio (1.0 flat -> 0 already over-textured, plus a
      mask-local smoothing blend when tex > 1.5);
    - low texture (<0.55x ring) gets mid-frequency (sigma-1.1)
      luma noise whose amplitude map is the ring texture
      extrapolated into the mask (half-res Telea on the texture
      map), so grain lands on brick/glass parts of the mask, not
      on a flat shirt/skin part; amp = 0.55 x local deficit,
      capped 7, interior-gated;
    - seam harmonisation: per-channel edge colour delta (outer
      edge of the original vs inner edge of the blend, capped
      +-12) decayed exp(-dist/3) inside the mask -- Poisson-style
      boundary matching without feathering glyph outline back.
    Outside-mask pixels stay exact.  Alpha reaches 1 within ~1px
    of the mask edge (dist/1.2): slower ramps blended the dark
    outline back and embossed it into a readable ghost.
    """
    _dc = _DETAIL_CACHE.get(id(mask))
    if _dc is None or _dc[0] is not mask:
        dist = cv2.distanceTransform(mask, cv2.DIST_L2, 5)
        _alpha = np.clip(dist / 1.2, 0, 1).astype(np.float32)
        _inside = mask > 0
        _ring = (cv2.dilate(mask, np.ones((15, 15), np.uint8)) > 0) & ~_inside
        _gate = np.clip(dist / 3.0, 0, 1).astype(np.float32)
        _inner_edge = (_inside
                       & ~(cv2.erode(mask, np.ones((3, 3), np.uint8)) > 0))
        _outer_edge = ((cv2.dilate(mask, np.ones((3, 3), np.uint8)) > 0)
                       & ~_inside)
        if len(_DETAIL_CACHE) > 4: _DETAIL_CACHE.clear()
        _DETAIL_CACHE[id(mask)] = (
            mask, dist, _alpha, _inside, _ring, _gate, 1.0 - _alpha,
            int(_inside.sum()), int(_ring.sum()),
            (_inner_edge.astype(np.uint8) * 255),
            (_outer_edge.astype(np.uint8) * 255),
            int(_inner_edge.sum()), int(_outer_edge.sum()),
            np.exp(-dist / 3.0).astype(np.float32) * _inside)
        _dc = _DETAIL_CACHE[id(mask)]
    (_, dist, _alpha_c, _inside_c, _ring_c, _gate_c, _inv_alpha_c,
     _inside_n, _ring_n, _inner_m, _outer_m, _inner_n, _outer_n,
     _seam_w) = _dc
    measurable = _inside_n >= 50 and _ring_n >= 50
    tex = 1.0
    ring_tex = 0.0
    lap_roi = None
    if measurable:
        lap_roi = _blurred_lap(cv2, np, roi)
        ring_tex = float(lap_roi[_ring_c].mean())
        in_tex = float(_blurred_lap(cv2, np, fixed)[_inside_c].mean())
        tex = in_tex / max(ring_tex, 0.8)
    strength = (1.0 if tex < 0.5 else 0.7 if tex < 1.1
                else 0.3 if tex < 1.8 else 0.0)
    if strength > 0:
        sharp = cv2.addWeighted(fixed, 1.0 + strength,
                                cv2.GaussianBlur(fixed, (0, 0), 2),
                                -strength, 0)
    else:
        sharp = fixed
    out = cv2.blendLinear(roi, sharp, _inv_alpha_c, _alpha_c)
    out_f = out.astype(np.float32)
    if measurable and tex > 1.5:
        # Over-textured reconstruction over a smooth background:
        # pull the mask interior toward its own blur, gated by
        # distance so the edge stays matched to the original.
        blur = cv2.GaussianBlur(out, (0, 0), 1.5).astype(np.float32)
        w = np.clip((tex - 1.5) * 0.45, 0, 0.55) * _gate_c
        out_f = out_f * (1.0 - w[:, :, None]) + blur * w[:, :, None]
    if measurable and ring_tex > 1.2:
        lap_out = _blurred_lap(
            cv2, np, np.clip(out_f, 0, 255).astype(np.uint8))
        tex_out = float(lap_out[_inside_c].mean()) / ring_tex
        if tex_out < 0.55:
            # Expected-texture map: extrapolate the original ring
            # texture into the mask (half-res Telea on the scaled
            # texture map); amplitude follows the local deficit.
            scale = 255.0 / max(30.0, float(np.percentile(lap_roi, 99)))
            texmap = np.clip(lap_roi * scale, 0, 255).astype(np.uint8)
            hw = (max(8, mask.shape[1] // 2), max(4, mask.shape[0] // 2))
            small = cv2.resize(texmap, hw, interpolation=cv2.INTER_AREA)
            smask = cv2.resize(mask, hw, interpolation=cv2.INTER_NEAREST)
            expected = cv2.resize(
                cv2.inpaint(small, smask, 3, cv2.INPAINT_TELEA),
                (mask.shape[1], mask.shape[0]),
                interpolation=cv2.INTER_LINEAR).astype(np.float32) / scale
            deficit = np.clip(expected - lap_out, 0, None)
            # Seeded from ROI content: varies per frame like film
            # grain instead of a fixed dirt pattern.
            seed = int(abs(float(roi.mean())) * 997) % 100000
            cv2.setRNGSeed(seed)
            noise = cv2.GaussianBlur(
                cv2.randn(np.empty(out.shape[:2], np.float32), 0.0, 1.0),
                (0, 0), 1.1)
            noise /= max(1e-6, float(noise.std()))
            amp = np.clip(deficit * 0.55, 0, 7.0) * _gate_c
            out_f += noise[:, :, None] * amp[:, :, None]
    if _inner_n >= 20 and _outer_n >= 20:
        delta = (np.array(cv2.mean(roi, mask=_outer_m)[:3], np.float32)
                 - np.array(cv2.mean(np.clip(out_f, 0, 255).astype(np.uint8),
                                     mask=_inner_m)[:3], np.float32))
        if float(np.abs(delta).mean()) > 1.5:
            delta = np.clip(delta, -12, 12)
            out_f += delta[None, None, :] * _seam_w[:, :, None]
    return np.clip(out_f, 0, 255).astype(np.uint8)


_BBOX_CACHE = {}
_SMASK_CACHE = {}


def _inpaint_roi(cv2, np, roi, mask, full=False):
    """Telea on the glyph mask, feather-blended back.

    Works on the mask bounding box (+context margin) instead of the
    whole padded ROI.  Half-resolution, radius 2, NO extra dilation
    of the downscaled mask (2026-12-24, 19 present frames of Luis's
    383.5s video): the old quarter/0.4-res + radius-4-at-small-scale
    (=10-16px full-res) + 3x3 small-mask dilation was the smudge
    itself -- blurred texture ratio median 0.34, boundary seam
    median 2.7/p90 6.4, natural 6/19, at 7.5ms/ROI.  Half-res
    radius-2 no-dilate: texture 0.66, seam 0.5/1.1, natural 16/19,
    residual p90 0.0106 (gate 0.012), 4.7ms/ROI -- faster AND more
    natural.  ``full=True`` is full-resolution radius-2 (natural
    18/19, texture 0.88, residual p90 0.0092, ~12ms/ROI): the gate
    escalates smudge/residual-failing segments to it instead of
    paying full-res on every frame.  Radius 4+ at any scale and
    small-mask dilation both measurably re-created the flat blob
    (t370 seam 0.8 -> 6.8 with dilation alone).
    """
    h, w = roi.shape[:2]
    _bc = _BBOX_CACHE.get(id(mask))
    if _bc is None or _bc[0] is not mask:
        ys, xs = np.where(mask > 0)
        if len(xs) == 0:
            return roi
        _bc = (mask, int(xs.min()), int(xs.max()), int(ys.min()), int(ys.max()))
        if len(_BBOX_CACHE) > 8: _BBOX_CACHE.clear()
        _BBOX_CACHE[id(mask)] = _bc
    mx, my = 16, 10
    x0, x1 = max(0, _bc[1] - mx), min(w, _bc[2] + mx + 1)
    y0, y1 = max(0, _bc[3] - my), min(h, _bc[4] + my + 1)
    crop, cmask = roi[y0:y1, x0:x1], mask[y0:y1, x0:x1]
    ch, cw = crop.shape[:2]
    scale = 1.0 if (full or cw < 80) else 0.5
    if scale < 1.0:
        small = cv2.resize(crop, (max(8, int(cw * scale)), max(4, int(ch * scale))),
                           interpolation=cv2.INTER_AREA)
        # Segment mask is static for ~0.5s; its downscaled form is
        # identical every frame, so resize it once per mask object.
        _sc = _SMASK_CACHE.get(id(mask))
        if (_sc is None or _sc[0] is not mask
                or _sc[1] != (x0, x1, y0, y1, small.shape[1], small.shape[0])):
            smask = cv2.resize(cmask, (small.shape[1], small.shape[0]),
                               interpolation=cv2.INTER_NEAREST)
            if len(_SMASK_CACHE) > 8: _SMASK_CACHE.clear()
            _SMASK_CACHE[id(mask)] = (
                mask, (x0, x1, y0, y1, small.shape[1], small.shape[0]),
                smask)
        else:
            smask = _sc[2]
        fixed = cv2.resize(cv2.inpaint(small, smask, 2, cv2.INPAINT_TELEA),
                           (cw, ch), interpolation=cv2.INTER_LINEAR)
    else:
        fixed = cv2.inpaint(crop, cmask, 2, cv2.INPAINT_TELEA)
    out = roi.copy()
    # Feather-inside + detail restore at every scale: the hard binary
    # composite (old full-res path, dilate=3) drew its own seam.
    out[y0:y1, x0:x1] = _detail_blend(cv2, np, crop, fixed, cmask)
    return out


def _inpaint_roi_ns(cv2, np, roi, mask):
    """Navier-Stokes variant: better on structured/edge backgrounds."""
    h, w = roi.shape[:2]
    mask = cv2.dilate(mask, np.ones((5, 5), np.uint8))
    scale = 0.5 if w >= 480 else 1.0
    if scale < 1.0:
        small = cv2.resize(roi, (max(8, w // 2), max(4, h // 2)), interpolation=cv2.INTER_AREA)
        smask = cv2.dilate(cv2.resize(mask, (small.shape[1], small.shape[0]),
                           interpolation=cv2.INTER_NEAREST), np.ones((3, 3), np.uint8))
        fixed = cv2.resize(cv2.inpaint(small, smask, max(2, min(7, round(h / 12))), cv2.INPAINT_NS),
                           (w, h), interpolation=cv2.INTER_LINEAR)
    else:
        fixed = cv2.inpaint(roi, mask, max(2, min(9, round(h / 10))), cv2.INPAINT_NS)
    return _alpha_blend_mask(cv2, np, roi, fixed, mask)


def _edge_fill_roi(cv2, np, roi, mask):
    """Continue background horizontally into the mask (nearest valid
    pixel per row): preserves vertical stripes/edges Telea smears."""
    out = roi.copy()
    valid = mask == 0
    h, w = mask.shape
    for y in range(h):
        row_valid = np.flatnonzero(valid[y])
        if len(row_valid) == 0:
            continue
        xs = np.arange(w)
        nearest = row_valid[np.searchsorted(row_valid, xs).clip(0, len(row_valid) - 1)]
        left = row_valid[(np.searchsorted(row_valid, xs) - 1).clip(0, len(row_valid) - 1)]
        pick = np.where(xs - left <= nearest - xs, left, nearest)
        out[y, ~valid[y]] = roi[y, pick[~valid[y]]]
    return _composite_mask(cv2, np, roi, cv2.GaussianBlur(out, (3, 3), 0), mask, dilate=5)


def _boundary_score(cv2, np, roi, mask):
    """Lower = smoother continuation across mask boundary."""
    edge = cv2.dilate(mask, np.ones((5, 5), np.uint8)) > 0
    inner = mask > 0
    ring = edge & ~inner
    if ring.sum() < 20 or inner.sum() < 20:
        return 1e9
    return float(np.abs(roi[ring].astype(np.int16).mean(0) -
                        roi[inner].astype(np.int16).mean(0)).mean())


def _fragment_cleanup(cv2, np, roi, zone=None):
    """Remove small outline fragments left after glyph inpaint.

    Dense CJK lines (370s frame) left tiny white outline shards the
    strict glyph seed missed; dilating the whole mask turned the line
    into a thick band.  Only small components are re-inpainted, and
    when the segment mask is known (``zone``) only inside its dilation:
    bright clothing texture elsewhere in the ROI is background,
    not a glyph shard, and erasing it was collateral smear.
    """
    # Crop to the zone bbox: full-ROI component labelling with a 15px
    # zone dilation measured 5.7ms/frame (46s over a long video).
    ox = oy = 0
    work, work_zone = roi, zone
    if isinstance(zone, tuple):  # cached (allowed, bbox) from the segment
        allowed_full, (ox, oy, x1, y1) = zone
        work = roi[oy:y1, ox:x1]
        work_zone = allowed_full[oy:y1, ox:x1]
    elif zone is not None:
        ys, xs = np.where(zone > 0)
        if len(xs) == 0:
            return roi
        ox, oy = max(0, int(xs.min()) - 10), max(0, int(ys.min()) - 10)
        x1 = min(roi.shape[1], int(xs.max()) + 11)
        y1 = min(roi.shape[0], int(ys.max()) + 11)
        work, work_zone = roi[oy:y1, ox:x1], zone[oy:y1, ox:x1]
    gray = cv2.cvtColor(work, cv2.COLOR_BGR2GRAY)
    # 185, not 200: Telea ghost streaks / bottom-stroke slivers sit
    # at grey 185-210 after inpaint and the 200 floor left them
    # OCR-readable (172.2s/257.3s).  Zone restriction below keeps
    # bright background texture outside the line out of the mask.
    # Bright shards (185+) and dark outline shards (<=85): dark
    # cleanup was removed pre-zone-restriction as no-win; with the
    # zone restriction it clears glass/door dark-text remnants
    # (t228 resid 0.034->0.007, t266 0.057->0.005 on Luis's video)
    # without erasing dark clothing outside the line.
    mask = np.zeros(gray.shape, np.uint8)
    for seed in (cv2.inRange(gray, 185, 255), cv2.inRange(gray, 0, 85)):
        if cv2.countNonZero(seed) <= 20:
            continue
        count, labels, stats, _cent = \
            cv2.connectedComponentsWithStats(seed, 8)
        if count <= 1:
            continue
        s = stats[1:]
        # Ghost streaks are larger than outline shards: a bottom
        # stroke sliver is ~30x12 and a Telea core streak ~20x30.
        # The old 80px/24x16 cap kept exactly those (257.3s).
        keep = np.zeros(count, bool)
        keep[1:] = (s[:, cv2.CC_STAT_AREA] <= 400) & \
            (s[:, cv2.CC_STAT_WIDTH] <= 44) & \
            (s[:, cv2.CC_STAT_HEIGHT] <= 36)
        _lut = np.zeros(count, np.uint8); _lut[keep] = 255
        mask = cv2.bitwise_or(mask, _lut[labels])
    if work_zone is not None:
        # Tuple zone arrives pre-dilated; raw mask zone dilates here.
        allowed = work_zone if isinstance(zone, tuple) else \
            cv2.dilate(work_zone, np.ones((15, 15), np.uint8))
        mask = cv2.bitwise_and(mask, allowed)
    if int((mask > 0).sum()) <= 20:
        return roi
    mask = cv2.dilate(mask, np.ones((5, 5), np.uint8))
    fixed = _inpaint_roi(cv2, np, work, mask)
    if ox or oy or work.shape != roi.shape:
        out = roi.copy()
        out[oy:oy + work.shape[0], ox:ox + work.shape[1]] = fixed
        return out
    return fixed


def _frag_zone(cv2, np, seg):
    """Cached (dilated zone, bbox) for a segment's fragment cleanup."""
    if not seg or seg.get('mask') is None:
        return None
    cached = seg.get('_frag_zone')
    if cached is not None and cached[2] is seg['mask']:
        return cached[:2]
    mask = seg['mask']
    ys, xs = np.where(mask > 0)
    if len(xs) == 0:
        return None
    bbox = (max(0, int(xs.min()) - 10), max(0, int(ys.min()) - 10),
            min(mask.shape[1], int(xs.max()) + 11),
            min(mask.shape[0], int(ys.max()) + 11))
    allowed = cv2.dilate(mask, np.ones((15, 15), np.uint8))
    seg['_frag_zone'] = (allowed, bbox, mask)
    return allowed, bbox


def _blur_roi(cv2, np, roi, mask=None):
    """Last-resort exact-box blur: text must not survive a failed mask."""
    # The 1/16 downscale already destroys glyphs; a 71px Gaussian on
    # top cost ~2.3ms/frame for no extra illegibility.
    k = max(15, min(31, (roi.shape[0] * 3 // 8) | 1))
    small = cv2.resize(roi, (max(4, roi.shape[1] // 16), max(4, roi.shape[0] // 8)), interpolation=cv2.INTER_AREA)
    blurred = cv2.resize(small, (roi.shape[1], roi.shape[0]), interpolation=cv2.INTER_LINEAR)
    blurred = cv2.GaussianBlur(blurred, (k, k), 0)
    if mask is None:
        # Exact subtitle-zone band only: the ROI carries margins around the
        # OCR line, so blur the central glyph band, never the whole ROI --
        # whole-ROI blur is the broad smear across faces/bodies Luis
        # rejected.  Glyphs live in the middle ~70% of the padded ROI.
        mask = np.zeros(roi.shape[:2], np.uint8)
        hh, ww = roi.shape[:2]
        y0, y1 = int(hh * 0.14), max(int(hh * 0.86), int(hh * 0.14) + 2)
        x0, x1 = 2, max(ww - 2, 4)
        mask[y0:y1, x0:x1] = 255
    else:
        # Dilate the filled glyph band so outline fragments just outside
        # the mask are blurred too, not left as readable remnants.
        mask = cv2.dilate(mask, np.ones((9, 9), np.uint8))
    return _alpha_blend_mask(cv2, np, roi, blurred, mask)


def _plate_key(box):
    return (tuple(round(float(v), 3) for v in box[2:6]),
            tuple((round(a, 2), round(b, 2)) for a, b in _box_intervals(box)))


def _dedupe_active_boxes(active):
    """Drop contained duplicates; synthetic sweep never swallows real lines.

    The sweep box spans the whole subtitle zone for the whole video, so
    largest-first containment dedupe kept only it and dropped every real
    tracked line inside it: LaMa plates (keyed to real boxes) then never
    composited (lama=0) and glyphs survived via the sweep-only path.
    Real lines win; sweep runs only in OCR gaps, as designed.
    """
    if any(not _ocr_box_metadata(b).get('synthetic') for b in active):
        active = [b for b in active
                  if not _ocr_box_metadata(b).get('synthetic')]
    kept = []
    for box in sorted(active, key=lambda b: -b[4] * b[5]):
        contained = False
        for other in kept:
            ix = max(0.0, min(box[2] + box[4], other[2] + other[4])
                     - max(box[2], other[2]))
            iy = max(0.0, min(box[3] + box[5], other[3] + other[5])
                     - max(box[3], other[3]))
            if ix * iy >= 0.85 * box[4] * box[5]:
                contained = True
                break
        if not contained:
            kept.append(box)
    return kept


def _stride_sample_chunks(chunks, limit=72):
    """Evenly sample plate candidates across the whole timeline.

    Chunks used to be sorted by span only, so with most chunks at the
    2.0s cap ``chunks[:72]`` was effectively the first 72 in box order:
    on Luis's 383.5s video candidates spanned 0-187.6s and the entire
    second half could never be plated, whatever the plate cap.  Bucket
    the timeline into ``limit`` equal slots and keep the longest chunk
    starting in each slot (span preference preserved, time coverage
    guaranteed); empty slots are filled by the longest remaining
    chunks.  Same scoring cost, plates can now go to the most complex
    chunks video-wide.
    """
    if limit <= 0 or not chunks:
        return []
    ordered = sorted(chunks, key=lambda item: (item[1], item[2]))
    if len(ordered) <= limit:
        return ordered
    lo = min(item[1] for item in ordered)
    hi = max(item[2] for item in ordered)
    width = max(1e-9, (hi - lo) / limit)
    best = {}
    for idx, item in enumerate(ordered):
        bucket = min(limit - 1, int((item[1] - lo) / width))
        cur = best.get(bucket)
        if cur is None or (item[0], -item[1]) > (ordered[cur][0],
                                                  -ordered[cur][1]):
            best[bucket] = idx
    chosen = set(best.values())
    if len(chosen) < limit:
        for idx in sorted(range(len(ordered)),
                          key=lambda i: (-ordered[i][0], ordered[i][1])):
            if len(chosen) >= limit:
                break
            chosen.add(idx)
    return [ordered[idx] for idx in sorted(chosen)]


class _PlateStore:
    """LaMa plates published by a worker thread while the loop runs.

    The plan (which chunks will be plated) is fixed before the loop
    starts, selected by complexity score and ordered by chunk start so
    the earliest-needed plates are built first.  Publication replaces
    the per-key tuple under a lock, so the frame loop always iterates
    an immutable snapshot -- appending to a shared list was not safe.
    A plate dict is never touched by the worker after publication
    (the loop's ``_outside`` cache entry is loop-only state).

    The loop waits only when the current frame falls in a planned
    chunk that is not ready yet, and only until a caller-supplied
    deadline that leaves room for the remaining loop; on timeout it
    falls through to the Telea path for that chunk (cover preserved,
    logged in stats) instead of stalling the whole render.  Every
    planned item is eventually published or failed -- ``finish()``
    runs in the worker's ``finally`` -- so a wait can never deadlock
    on a dead worker, and the hard deadline bounds it regardless.
    """

    def __init__(self, plan, hard_deadline=None):
        self.plan = list(plan)
        self.hard_deadline = hard_deadline
        self._lock = threading.Lock()
        self._plates = {}
        self._ready = set()
        self._failed = set()
        self._timed_out = set()
        self._events = {item: threading.Event() for item in self.plan}
        self._plan_by_key = {}
        for item in self.plan:
            self._plan_by_key.setdefault(item[0], []).append(item)
        self.cancel_event = threading.Event()
        self.thread = None
        self.loop_t = None
        self.scoring_seconds = 0.0
        self.seek_seconds = 0.0
        self.batch_seconds = None
        self.plan_info = {}
        self.error = None
        self.stats = {'planned': len(self.plan), 'published': 0,
                      'failed': 0, 'dropped_passed': 0, 'cancelled': 0,
                      'deadline': 0, 'waits': 0, 'wait_seconds': 0.0,
                      'timeouts': 0}

    def get(self, key, default=None):
        with self._lock:
            return self._plates.get(
                key, default if default is not None else ())

    def publish(self, item, plate):
        with self._lock:
            key = item[0]
            self._plates[key] = self._plates.get(key, ()) + (plate,)
            self._ready.add(item)
            self.stats['published'] += 1
        self._events[item].set()

    def fail(self, item, reason='failed'):
        with self._lock:
            if item in self._ready or item in self._failed:
                return
            self._failed.add(item)
            self.stats[reason if reason in self.stats else 'failed'] += 1
        self._events[item].set()

    def finish(self):
        with self._lock:
            pending = [item for item in self.plan
                       if item not in self._ready
                       and item not in self._failed]
        for item in pending:
            self.fail(item)

    def note_loop_t(self, t):
        self.loop_t = t

    def passed(self, item):
        # The loop is monotonic in t: a chunk ending before the
        # current frame can never composite again, so building it
        # would only steal CPU from the loop.  Dropping it cannot
        # change output -- those frames are already written.
        return self.loop_t is not None and item[2] < self.loop_t - 0.1

    def wait_for(self, pkey, t, deadline=None):
        """Wait (bounded) for planned plates covering time ``t``."""
        self.note_loop_t(t)
        with self._lock:
            pending = [item for item in self._plan_by_key.get(pkey, ())
                       if item[1] - 0.1 <= t <= item[2] + 0.1
                       and item not in self._ready
                       and item not in self._failed]
        if not pending:
            return True
        limit = deadline if deadline is not None else self.hard_deadline
        started = time.monotonic()
        for item in pending:
            timeout = (None if limit is None
                       else max(0.0, limit - time.monotonic()))
            if timeout == 0.0 or not self._events[item].wait(timeout):
                with self._lock:
                    if item not in self._timed_out \
                            and item not in self._ready:
                        self._timed_out.add(item)
                        self.stats['timeouts'] += 1
        elapsed = time.monotonic() - started
        if elapsed > 0.01:
            with self._lock:
                self.stats['waits'] += 1
                self.stats['wait_seconds'] += elapsed
        with self._lock:
            return all(item in self._ready for item in pending)


def _plan_lama_plates(job_dir, source_name, boxes, size, budget, log=None,
                      deadline=None, predicted=None, overlap=False,
                      budget_end=None):
    """Score plate candidates and fix the plate plan (synchronous).

    Scoring (72 seeks + presence + glyph mask) measured 11.3s on
    Luis's 383.5s video, so it stays before the frame loop: moving it
    into the worker would leave the loop unable to know whether an
    early chunk will be plated, trading early plates for Telea.
    Only the batch inference -- the bulk of plate time -- overlaps.
    Selection is deterministic: top-N by complexity score fitting the
    plate window at a measured per-plate rate, then ordered by chunk
    start for building.  The old adaptive fit check made the plate
    count depend on elapsed wall time, which under overlap would
    make output timing-dependent.
    """
    boxes = [b for b in boxes
             if not (len(b) > 7 and isinstance(b[7], dict)
                     and b[7].get('synthetic'))]
    # Plates are a luxury bought only with true slack.  The old
    # allocation filled 40-75% of the inpaint budget with plates at a
    # per-plate rate 2x too optimistic (5.7s planned vs 11.1s measured
    # wall/plate on the 1.5-CPU VM, batch 66.8s for 6 plates while the
    # loop starved): real90 inpaint wall 95.2s with plates vs 40.4s
    # Telea-only at the same residual (57/61) and natural (58-59/61).
    # Reserve the predicted frame loop (the cover itself) plus plate
    # scoring first; whatever wall remains is the plate window, in
    # both overlap and sequential modes.  No slack -> no plates, no
    # scoring seeks, Telea completes inside budget instead of a
    # partial tail failing closed.
    # Predicted already runs 8-17% over measured loop wall (real90
    # 38.7 vs 35.7s, full 171 vs 146.5s), so reserve it at 1.05, not
    # 1.25 -- the double margin starved plates entirely and Telea-only
    # natural fell to 266/284 (93.7%) on the full video while 84s of
    # budget went unused.  Overlapped plates are bought with CPU
    # slack: (wall slack x CPU budget x 0.65 safety) / ~9 CPU-s per
    # plate.  Sequential plates add wall directly, no CPU multiplier.
    reserve = predicted * 1.05 if predicted else budget * 0.55
    scoring_reserve = min(10.0, max(4.0, budget * 0.04))
    _alloc = _thread_alloc()
    per_plate_cpu = 9.0
    # Wall rate from the CPU share plates may take beside the loop
    # (lama_intra caps their threads).
    per_plate = per_plate_cpu / max(
        0.6, min(_alloc['budget'] * 0.55, _alloc['lama_intra'] * 0.8))
    slack = budget - reserve - scoring_reserve
    if deadline is not None:
        slack = min(slack, deadline - time.monotonic() - reserve
                    - scoring_reserve)
    if overlap:
        plate_count = int(max(0.0, slack) * _alloc['budget'] * 0.65
                          / per_plate_cpu)
    else:
        plate_count = int(max(0.0, slack) / per_plate)
    plate_count = max(0, min(20, plate_count))
    plate_window = min(90.0, plate_count * per_plate)
    if predicted:
        plate_window = min(plate_window, predicted)
    if plate_count < 1 or plate_window < per_plate:
        if log:
            log(f'Không đủ slack cho plate LaMa (slack '
                f'{max(0.0, slack):.0f} giây, cần '
                f'{per_plate_cpu:.0f} CPU-giây/plate); che bằng '
                f'Telea để hoàn thành trong ngân sách.')
        return None
    # Allocation first: no slack must not pay session creation or
    # scoring seeks before falling back to Telea.
    session = _lama_session(log=log, allow_download=True)
    if session is None:
        return None
    try:
        import cv2
        import numpy as np
    except Exception:
        return None
    chunks = []
    for box in boxes:
        for a, b in _box_intervals(box):
            start = a
            while b - start >= 0.4:
                end = min(b, start + 2.0)  # 3s plates rejected/stale (diff 40.7 t370); 1.5s halved plate coverage in full test
                chunks.append((end - start, start, end, box))
                start = end
    if not chunks:
        return None
    # Score only enough candidates to choose the planned plates:
    # scoring 55 candidates cost 11.9s of seeks to pick 6 plates.
    _score_limit = min(72, max(16, int(plate_window / per_plate) * 6))
    sampled = _stride_sample_chunks(chunks, _score_limit)
    _probe = probe_media(Path(job_dir) / source_name)
    if (_probe.get('vindex') is not None
            and _probe.get('first_vindex') is not None
            and _probe['vindex'] != _probe['first_vindex']):
        # cv2.VideoCapture cannot select a stream: it reads the FIRST
        # video stream, so plates would composite pixels from a
        # different picture into the cleaned largest-stream export.
        # Skip LaMa plates (Telea still covers); never plate wrong.
        if log:
            log('Nguồn nhiều luồng hình: bỏ plate LaMa (cv2 chỉ đọc '
                'luồng đầu), che text bằng Telea trên luồng chính.')
        return None
    cap = cv2.VideoCapture(str(Path(job_dir) / source_name))
    started = time.monotonic()
    seek_seconds = 0.0
    candidates = []
    # Scoring is synchronous before the frame loop and its seeks are
    # not in the plate window/reserve arithmetic: 63 candidates took
    # 25.2s (24.4s seeks) of a 99s budget on Luis's 90s slice under
    # VM contention, delaying the loop into a partial cover.  Score
    # in bit-reversal order (any prefix spans the whole timeline, as
    # in OCR detection) and stop once scoring exceeds its cap;
    # plates then go to the most complex chunks among those scored.
    # Clean-machine scoring (~11s on the 383s video) is under the
    # cap and unchanged.
    _score_cap = scoring_reserve
    _bits = max(1, max(1, len(sampled) - 1).bit_length())
    _score_order = sorted(
        range(len(sampled)),
        key=lambda i: int(format(i, f'0{_bits}b')[::-1], 2))
    try:
        # Score a bounded candidate set by background complexity.
        for _scored, _si in enumerate(_score_order):
            if _scored >= 12 and time.monotonic() - started > _score_cap:
                break
            span, a, b, box = sampled[_si]
            seek_started = time.monotonic()
            cap.set(cv2.CAP_PROP_POS_MSEC, (a + b) / 2 * 1000)
            ok, frame = cap.read()
            seek_seconds += time.monotonic() - seek_started
            if not ok or frame is None:
                continue
            if frame.shape[1] != size[0] or frame.shape[0] != size[1]:
                frame = cv2.resize(frame, size)
            x0, y0, x1, y1 = _roi_rect(box, size)
            roi = frame[y0:y1, x0:x1]
            if not _subtitle_presence(cv2, np, roi):
                continue
            mask = _text_glyph_mask(cv2, np, roi, fill_boxes=True)
            if mask is None:
                continue
            gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
            grad = float(cv2.Laplacian(gray, cv2.CV_32F).var()) ** 0.5
            coverage = float(np.mean(mask > 0))
            score = (span ** 0.5) * (0.5 + min(1.5, grad / 60.0) + coverage)  # grad/25 saturated; span alone starved short smudge chunks
            candidates.append((score, a, b, box, frame, (x0, y0, x1, y1),
                               roi, mask))
    finally:
        cap.release()
    scoring_seconds = time.monotonic() - started
    if not candidates:
        return None
    candidates.sort(key=lambda item: (-item[0], item[1]))
    _avail_gb = 16.0
    try:
        for _line in open('/proc/meminfo'):
            if _line.startswith('MemAvailable:'):
                _avail_gb = int(_line.split()[1]) / 1e6
                break
    except Exception:
        try:
            import psutil
            _avail_gb = psutil.virtual_memory().available / 1e9
        except Exception:
            pass
    # Batch4 peaked ~1.8GB process total; only when headroom exists
    # (Luis 8GB with ASR resident may fall back to batch2).  Small CPU
    # budgets stay at batch2: batch4's activation memory and thread
    # burst contend with the frame loop for no wall gain there.
    batch_size = 4 if (_avail_gb >= 2.5
                       and _alloc['budget'] >= 8) else 2
    if batch_size == 4:
        per_plate *= 0.85  # batch amortisation at batch4
    count = max(1, min(len(candidates),
                       int(plate_window // max(0.1, per_plate))))
    # Build earliest-needed first; score order would leave the loop
    # waiting on an early chunk whose plate sits in the last batch.
    selected = sorted(candidates[:count], key=lambda item: item[1])
    plan_items = [(_plate_key(cand[3]), cand[1], cand[2], idx)
                  for idx, cand in enumerate(selected)]
    return {'session': session, 'cv2': cv2, 'np': np, 'size': size,
            'selected': selected, 'plan': plan_items,
            'plate_window': plate_window, 'per_plate': per_plate,
            'batch_size': batch_size, 'reserve': reserve,
            'deadline': deadline, 'budget_end': budget_end,
            'overlap': overlap, 'started': started,
            'scoring_seconds': scoring_seconds,
            'seek_seconds': seek_seconds,
            'chunk_count': len(chunks), 'sampled_count': len(sampled),
            'sampled_span': (min(c[1] for c in sampled),
                             max(c[2] for c in sampled)),
            'candidate_count': len(candidates)}


def _run_lama_plate_batches(plan, store=None):
    """Build planned plates in chunk-start order.

    With ``store`` the plates publish as each batch lands and the
    frame loop may already be running; without it this is the old
    sequential build returning a plain dict.  Either way the same
    plan, batch grouping and per-plate inputs are used, so plate
    pixels do not depend on which mode ran -- only on whether a
    plate was ready before the loop passed its chunk.
    """
    cv2, np = plan['cv2'], plan['np']
    size = plan['size']
    selected, items = plan['selected'], plan['plan']
    plates = {}
    built = 0
    error = None
    batches_started = time.monotonic()
    idx = 0
    try:
        while idx < len(selected):
            group, group_items = [], []
            while idx < len(selected) \
                    and len(group) < plan['batch_size']:
                cand, item = selected[idx], items[idx]
                idx += 1
                if store is not None and store.passed(item):
                    store.fail(item, 'dropped_passed')
                    continue
                group.append(cand)
                group_items.append(item)
            if not group:
                continue
            now = time.monotonic()
            stop = None
            if store is not None and store.cancel_event.is_set():
                stop = 'cancelled'
            elif plan['budget_end'] is not None \
                    and now > plan['budget_end']:
                stop = 'deadline'
            elif plan['deadline'] is not None and now > plan['deadline']:
                stop = 'deadline'
            elif not plan['overlap'] and plan['deadline'] is not None \
                    and now > plan['deadline'] - plan['reserve']:
                # Sequential: protect the frame loop's reserve.
                stop = 'deadline'
            elif not plan['overlap'] and now - plan['started'] \
                    > plan['plate_window'] \
                    + plan['per_plate'] * plan['batch_size']:
                stop = 'deadline'
            if stop is None and plan['budget_end'] is not None:
                # Do not start a batch that cannot finish inside the
                # budget: it only contends with the frame loop (the
                # cover) for plates that arrive after the deadline,
                # when the loop no longer waits for them.  Rate is
                # measured from batches already built, falling back
                # to the plan estimate for the first batch.
                _rate = ((now - batches_started) / built if built
                         else plan['per_plate'])
                if now + _rate * len(group) > plan['budget_end']:
                    stop = 'deadline'
            if stop:
                if store is not None:
                    for item in group_items + items[idx:]:
                        store.fail(item, stop)
                break
            squares = []
            try:
                for _score, a, b, box, frame, (x0, y0, x1, y1), roi, mask in group:
                    cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
                    side = int(max(x1 - x0, (y1 - y0) * 3) * 1.4)
                    sx0 = max(0, min(size[0] - 1, cx - side // 2))
                    sy0 = max(0, min(size[1] - 1, cy - side // 2))
                    sx1 = min(size[0], sx0 + side); sy1 = min(size[1], sy0 + side)
                    square = frame[sy0:sy1, sx0:sx1]
                    smask = np.zeros(square.shape[:2], np.uint8)
                    smask[y0 - sy0:y1 - sy0, x0 - sx0:x1 - sx0] = mask
                    squares.append((square, smask, sx0, sy0))
                cleans = _lama_inpaint_rois(
                    plan['session'], cv2, np,
                    [(sq, sm) for sq, sm, _x, _y in squares])
            except Exception as exc:  # noqa: BLE001
                error = f'{type(exc).__name__}: {exc}'
                if store is not None:
                    store.error = error
                    for item in group_items + items[idx:]:
                        store.fail(item)
                break
            for cand, item, clean_sq, (_sq, _sm, sx0, sy0) in zip(
                    group, group_items, cleans, squares):
                _score, a, b, box, frame, (x0, y0, x1, y1), roi, mask = cand
                clean = clean_sq[y0 - sy0:y1 - sy0, x0 - sx0:x1 - sx0]
                plate = {'a': a, 'b': b, 'rect': (x0, y0, x1, y1),
                         'clean': clean, 'mask': mask,
                         'ref': roi.copy()}
                if store is not None:
                    store.publish(item, plate)
                else:
                    plates.setdefault(_plate_key(box), []).append(plate)
            built += len(group)
    finally:
        plan['built'] = built
        plan['batch_seconds'] = time.monotonic() - batches_started
        plan['error'] = error
        if store is not None:
            store.batch_seconds = plan['batch_seconds']
            store.finish()
    return plates if store is None else built


def _build_lama_plates(job_dir, source_name, boxes, size, budget, log=None,
                       deadline=None, predicted=None, budget_end=None):
    """LaMa clean plates for complex-background chunks, within budget.

    Telea smears exactly where the background is textured (brick,
    paisley, robe folds); LaMa reconstructs texture but costs seconds
    per plate, so plates go to the chunks where they matter: intervals
    split to <=5s (one plate cannot match a 19s merged interval across
    scenes), scored by duration x background complexity.  The plate
    window is the budget slack after a conservative inpaint estimate,
    not a fixed 12s that bought only 1-3 plates per long video.
    Sequential form; ``_start_lama_plates`` overlaps the same plan
    with the frame loop.
    """
    plan = _plan_lama_plates(job_dir, source_name, boxes, size, budget,
                             log=log, deadline=deadline,
                             predicted=predicted, overlap=False,
                             budget_end=budget_end)
    if plan is None:
        return {}
    plates = _run_lama_plate_batches(plan)
    if log and plates:
        log(f'LaMa đã tái tạo nền sạch cho {plan["built"]} '
            f'đoạn chữ gốc (chấm điểm {plan["scoring_seconds"]:.0f} giây '
            f'trong đó tìm khung {plan["seek_seconds"]:.0f} giây, '
            f'tái tạo {plan["batch_seconds"]:.0f} giây, chạy nền).')
    return plates


def _start_lama_plates(job_dir, source_name, boxes, size, budget, log=None,
                       deadline=None, predicted=None, budget_end=None):
    """Plan plates synchronously, build them beside the frame loop.

    Returns a ``_PlateStore`` the loop reads/wait on, or ``{}`` when
    no plates are planned.  The worker is a daemon and only ever
    publishes into the store; cancelling stops it before the next
    batch (an in-flight ONNX batch cannot be interrupted).
    """
    plan = _plan_lama_plates(job_dir, source_name, boxes, size, budget,
                             log=log, deadline=deadline,
                             predicted=predicted, overlap=True,
                             budget_end=budget_end)
    if plan is None:
        return {}
    hard_deadline = budget_end if budget_end is not None else (
        time.monotonic() + plan['plate_window'] + 60.0)
    store = _PlateStore(plan['plan'], hard_deadline=hard_deadline)
    store.scoring_seconds = plan['scoring_seconds']
    store.seek_seconds = plan['seek_seconds']
    store.plan_info = {key: plan[key] for key in (
        'plate_window', 'per_plate', 'batch_size', 'chunk_count',
        'sampled_count', 'sampled_span', 'candidate_count')}

    def _target():
        try:
            _run_lama_plate_batches(plan, store=store)
        except Exception as exc:  # noqa: BLE001
            store.error = f'{type(exc).__name__}: {exc}'
            store.finish()

    # The frame loop sets cv2 to 2 threads on its first frame; do it
    # before the worker starts so the global thread pool is not
    # resized while the worker is inside cv2 calls.  Scoring above
    # already ran at the default thread count, as before.
    try:
        plan['cv2'].setNumThreads(_thread_alloc()['cv2'])
    except Exception:
        pass
    store.thread = threading.Thread(
        target=_target, daemon=True, name='vdt-lama-plates')
    store.thread.start()
    return store


def _roi_rect(box, size):
    x, y, w, h = _numeric_box(box[2:6], size)
    mx, my = min(12, w // 16), min(8, h // 4)
    return (max(0, x - mx), max(0, y - my),
            min(size[0], x + w + mx), min(size[1], y + h + my))


def inpaint_frame_boxes(frame, boxes, size, o, state=None, t=None):
    """Remove every active OCR box from one BGR frame; return (frame, used).

    Simplified core (reset to the original goal): one exact subtitle-zone
    plate per tracked segment.  The glyph mask and strategy are computed
    ONCE per segment and reused for every frame of that segment; the
    residual quality gate runs only on sampled frames and, on failure,
    switches that segment's strategy for subsequent frames instead of
    re-trying several inpaint variants on every frame.  The previous
    per-frame mask + gate + multi-candidate retry chain made the pre-pass
    miss its budget on real videos, and the fallback was a broad blur
    band -- the exact failure in Luis's renders.  LaMa clean plates, when
    present and the background still matches, composite first.
    """
    import cv2
    import numpy as np
    used = 0
    state = state if state is not None else {}
    if not state.get('_cv2_threads_set'):
        # Small-ROI Telea/components: OpenCV's default thread pool
        # made the loop slower and contends with the ffmpeg pipes;
        # 1 thread beat 2 on the 1.5-CPU VM (self CPU 30.7->22.3).
        try:
            cv2.setNumThreads(_thread_alloc()['cv2'])
        except Exception:
            pass
        state['_cv2_threads_set'] = True
    quality = state.setdefault('quality', {'checked': 0, 'failed': 0,
                                           'blurred': 0, 'lama': 0,
                                           'telea_glyph': 0, 'telea_fill': 0,
                                           'mask_coverage_total': 0.0,
                                           'mask_count': 0,
                                           'natural_checked': 0,
                                           'natural_failed': 0,
                                           'tail_checked': 0,
                                           'tail_failed': 0})
    plates = state.get('lama_plates') or {}
    # Per-box cache (intervals/plate key/synthetic flag/ROI rect):
    # boxes are static for the whole pass, but metadata dict copies
    # and _roi_rect were recomputed for every box on every frame.
    _cache = state.setdefault('_box_cache', {})

    def _box_info(b):
        info = _cache.get(id(b))
        if info is None:
            if len(_cache) > 512:
                _cache.clear()
            info = {'intervals': _box_intervals(b),
                    'pkey': _plate_key(b),
                    'synthetic': bool(
                        _ocr_box_metadata(b).get('synthetic')),
                    'rect': {}}
            _cache[id(b)] = info
        return info

    boxes = sorted(boxes, key=lambda b: _box_info(b)['synthetic'])
    if any(not _box_info(b)['synthetic'] for b in boxes):
        # Real tracked line active: sweep would double inpaint cost for
        # the whole video and blow the budget (partial cover).  Sweep
        # exists for detector-blind lines in OCR gaps.
        boxes = [b for b in boxes if not _box_info(b)['synthetic']]
    segments = state.setdefault('segments', {})
    gate = bool(state.get('gate_frame', True))
    for box in boxes:
        _info = _box_info(box)
        _synthetic = _info['synthetic']
        _rect = _info['rect'].get(size)
        if _rect is None:
            _rect = _roi_rect(box, size)
            _info['rect'][size] = _rect
        x0, y0, x1, y1 = _rect
        roi = frame[y0:y1, x0:x1]
        if roi.size == 0:
            continue
        if state.get('force_exact_blur'):
            # Deadline fallback: exact-box blur is fast and still covers
            # the text; leaving the rest of the video untouched (cover
            # only the first second) is the reported failure.
            frame[y0:y1, x0:x1] = _blur_roi(cv2, np, roi, None)
            quality['blurred'] += 1
            if gate:  # exact-box blur is unnatural by construction
                quality['natural_checked'] = int(
                    quality.get('natural_checked') or 0) + 1
                quality['natural_failed'] = int(
                    quality.get('natural_failed') or 0) + 1
            used += 1
            continue
        # Segment key first: presence gate needs it before plates.
        # Intervals/plate keys come from the per-box cache above:
        # recomputing (with interval coalescing) for every box every
        # frame cost ~0.6s per 40s segment for no new information.
        _intervals, _pkey = _info['intervals'], _info['pkey']
        _interval = next(((a, b) for a, b in _intervals
                          if t is None or a - 0.3 <= t <= b + 0.3),
                         _intervals[0] if _intervals else (0, 0))
        # One segment per tracked interval; its mask refreshes at most
        # every 0.5s (was a fresh segment every 0.25s bucket, which
        # also discarded gate escalation and frame-reuse state).
        key = (_pkey[0], round(_interval[0], 2), round(_interval[1], 2))
        seg = segments.get(key)
        _refresh = False
        if (seg is not None and seg.get('strategy') != 'absent'
                and t is not None):
            _age = t - seg.get('mask_t', -9)
            if _age >= 0.5:
                _refresh = True
            elif _age >= 0.12 and seg.get('mask') is not None \
                    and seg.get('_mask_ref') is not None:
                # A line can appear/change inside the 0.5s persistence
                # window (120.4s: segment built on the pre-line frame,
                # glyphs fully readable until the scheduled refresh;
                # 187s: longer line's edge glyph outside the old
                # mask).  Strongly changed seed-bright/dark pixels
                # outside the current mask mean new glyph material.
                _ref = seg['_mask_ref']
                _cur = roi[::2, ::2]
                if _ref.shape == _cur.shape:
                    _diff = np.abs(_cur.astype(np.int16)
                                   - _ref.astype(np.int16)).max(axis=2)
                    _gray = _cur.mean(axis=2)
                    _outside = seg.get('_outside_half')
                    if _outside is None or seg.get('_outside_src') is not seg['mask']:
                        _outside = cv2.dilate(
                            seg['mask'], np.ones((9, 9), np.uint8))[::2, ::2] == 0
                        seg['_outside_half'] = _outside
                        seg['_outside_src'] = seg['mask']
                    _new_seed = ((_diff > 40)
                                 & ((_gray > 180) | (_gray < 75))
                                 & _outside)
                    if float(np.mean(_new_seed)) > 0.004:
                        _refresh = True
        if _refresh:
            # Refresh window: re-run presence/mask below, carrying the
            # escalated strategy and reuse state into the new segment.
            seg['_refresh'] = True
            # Never carry last_fixed across a mask refresh: it is only
            # clean inside the OLD mask, and compositing it inside
            # the NEW mask copied the original glyphs back wherever
            # the masks differed (275.8s line shipped crisp on every
            # refresh frame, ~1 frame in 3-13, invisible to the
            # residual gate which forced fresh inpaint).
            _carry = {k: seg.get(k) for k in ('strategy', 'full_telea')}
            seg = None
        else:
            _carry = {}
        if seg is None or seg.get('strategy') == 'absent':
            # Over-merged intervals stay active through scenes with no
            # subtitle; inpainting then only erases background pattern.
            # Absent segments recheck every frame (~1ms) so a line
            # starting mid-second is still caught on its first frame.
            _absent_ref = seg.get('_absent_ref') if seg else None
            _diff_frac = 1.0
            if _absent_ref is not None and _absent_ref.shape == roi[::4, ::4].shape:
                _diff = np.abs(roi[::4, ::4].astype(np.int16)
                               - _absent_ref.astype(np.int16)).max(axis=2)
                _diff_frac = float(np.mean(_diff > 25))
                # Mean-diff <2.0 was blind to a newly appeared short
                # line: 2 bright-bg glyphs move the ROI mean by <1.0,
                # so the stale absent verdict shipped them for the
                # rest of the 0.25s bucket.  A glyph stroke is a
                # cluster of strongly changed pixels; require almost
                # none before reusing the verdict.
                # The diff shortcut must not starve the periodic
                # full-confirm: a static scene with a half-blind line
                # (331s white-on-white) diff-matched forever and the
                # confirm throttle counter never advanced.
                seg['_absent_skips'] = int(seg.get('_absent_skips') or 0) + 1
                if _diff_frac < 0.002 \
                        and seg['_absent_skips'] % 4 != 0:
                    quality['absent'] = int(quality.get('absent') or 0) + 1
                    if gate:
                        quality['absent_checked'] = int(
                            quality.get('absent_checked') or 0) + 1
                    continue
            # The synthetic sweep gets no presence bypass: bypassing it
            # inpainted skin/shoes/paisley in every OCR gap (74s/126s
            # false cover).  Presence now includes strict aligned-
            # cluster evidence, which is what catches detector-blind
            # short lines the sweep exists for (366s).
            _absent_calls = int(seg.get('_absent_calls') or 0) if seg else 0
            # Force full confirm on the diff-shortcut fall-through
            # frame: aligning two independent %4 throttles could delay
            # confirmation ~16 frames, longer than a short line (366s
            # 0.6s line shipped readable in the full run).
            _force_confirm = bool(seg) and (
                int(seg.get('_absent_skips') or 0) % 4 == 0
                or _diff_frac >= 0.002)
            if not _subtitle_presence(
                    cv2, np, roi,
                    confirm=(seg is None or _force_confirm
                             or _absent_calls % 4 == 0),
                    ocr_evidence=not _synthetic):
                if seg is None:
                    segments[key] = {'rect': (x0, y0, x1, y1),
                                     'mask': None, 'strategy': 'absent',
                                     '_absent_calls': 1,
                                     '_absent_ref': roi[::4, ::4].copy()}
                    if len(segments) > 48:
                        for _old in list(segments)[:-32]:
                            segments.pop(_old, None)
                if seg is not None:
                    seg['_absent_ref'] = roi[::4, ::4].copy()
                    seg['_absent_calls'] = _absent_calls + 1
                quality['absent'] = int(quality.get('absent') or 0) + 1
                if gate:
                    # Absent-skips are gate samples too: counted and
                    # reported separately (not merged into checked,
                    # which would dilute the present-frame failure
                    # rate), so a blind absent path can no longer
                    # hide behind a 100% covered-frame score.
                    quality['absent_checked'] = int(
                        quality.get('absent_checked') or 0) + 1
                continue
            if seg is not None:
                segments.pop(key, None)
                seg = None
        fixed = None
        frag_zone = None
        _wait_for = getattr(plates, 'wait_for', None)
        if _wait_for is not None and t is not None:
            # Overlapped plate worker: wait only for a planned plate
            # covering this frame, and only while the remaining loop
            # still fits the budget -- past that, Telea covers this
            # chunk and the tail keeps its quality.  Cheap-deadline
            # tail never waits.  A plain dict (sequential build) has
            # no wait_for and behaves exactly as before.
            if state.get('cheap_deadline'):
                plates.note_loop_t(t)
            else:
                _budget_end = state.get('plate_budget_end')
                _wait_deadline = None
                if _budget_end:
                    _remain = max(0.0, float(
                        state.get('plate_dur') or 0) - t)
                    _wait_deadline = _budget_end - _remain * float(
                        state.get('plate_loop_rate') or 0) * 1.15
                _wait_for(_pkey, t, _wait_deadline)
        for plate in plates.get(_pkey, []):
            if t is not None and not (plate['a'] - 0.1 <= t <= plate['b'] + 0.1):
                continue
            if plate['rect'] != (x0, y0, x1, y1):
                continue
            outside = plate.get('_outside')
            if outside is None:
                outside = cv2.dilate(
                    plate['mask'], np.ones((9, 9), np.uint8)) == 0
                plate['_outside'] = outside
            if outside.sum() >= 50:
                diff = np.abs(roi[::2, ::2].astype(np.int16)
                              - plate['ref'][::2, ::2].astype(np.int16))
                if float(diff[outside[::2, ::2]].mean()) <= 24.0:  # 40 shipped stale rectangular patches (t370)
                    # Plate mask belongs to the midpoint line; the
                    # current line may be longer/shorter.  Composite
                    # the LaMa background through the CURRENT glyph
                    # mask (union with plate mask) or edge glyphs leak.
                    # Reuse the segment mask when present; computing a
                    # fresh glyph mask every plate frame cost more
                    # than the Telea path plates replace.
                    if seg is not None and seg.get('mask') is not None:
                        cur_mask = seg['mask']
                    else:
                        _pm_cache = state.setdefault('_plate_mask_cache', {})
                        _pm_key = (key, int((t or 0) * 2))
                        cur_mask = _pm_cache.get(_pm_key)
                        if cur_mask is None:
                            cur_mask = _text_glyph_mask(
                                cv2, np, roi, fill_boxes=False)
                            if len(_pm_cache) > 64:
                                _pm_cache.clear()
                            _pm_cache[_pm_key] = cur_mask
                    # The plate is only clean inside its own mask;
                    # outside it, plate['clean'] is the midpoint
                    # frame's original pixels.  Compositing through
                    # the union mask therefore copied midpoint glyphs
                    # (or feather-blended the current outline) into
                    # areas the plate never reconstructed -- the
                    # faint readable ghost on plate frames
                    # (172.2s/175.9s).  Use the plate only when the
                    # current line fits inside its mask, composite
                    # binary inside that mask, else fall to Telea.
                    if cur_mask is not None:
                        _cur_n = int((cur_mask > 0).sum())
                        _covered = int(((cur_mask > 0)
                                        & (plate['mask'] > 0)).sum())
                        if _cur_n and _covered < 0.85 * _cur_n:
                            continue
                    use_mask = plate['mask']
                    fixed = _composite_mask(
                        cv2, np, roi, plate['clean'], use_mask, dilate=5)
                    frag_zone = use_mask
                    quality['lama'] += 1
                    break
        if fixed is not None and gate:
            if state.get('cheap_deadline'):
                quality['tail_checked'] = int(
                    quality.get('tail_checked') or 0) + 1
            # Plate composites are quality-checked on sampled frames too;
            # a plate that leaves glyph residual falls through to Telea.
            quality['checked'] += 1
            _gz = _band_zone(np, frag_zone)
            before = max(_glyph_residual(cv2, np, roi, zone=_gz, orig=roi),
                         _outline_residual(cv2, np, roi, zone=_gz, orig=roi))
            after = max(_glyph_residual(cv2, np, fixed, zone=_gz, orig=roi),
                        _outline_residual(cv2, np, fixed, zone=_gz, orig=roi))
            # Same bar as the Telea gate: 0.035 absolute never fired
            # for a short line in a wide ROI, so a stale plate from
            # the previous interval shipped the new line readable
            # (366s).
            if after > 0.012 and after > 0.25 * max(before, 1e-9):
                quality['failed'] += 1
                if state.get('cheap_deadline'):
                    quality['tail_failed'] = int(
                        quality.get('tail_failed') or 0) + 1
                fixed = None
            else:
                _nat = _cover_naturalness(cv2, np, fixed, frag_zone)
                if _nat is not None:
                    quality['natural_checked'] = int(
                        quality.get('natural_checked') or 0) + 1
                    if not _nat[0]:
                        quality['natural_failed'] = int(
                            quality.get('natural_failed') or 0) + 1
        if fixed is None:
            # Mask/strategy per tracked interval + 1s bucket: merged
            # boxes span successive lines/scenes, and reusing an old
            # line's mask left glyphs uncovered / escalated to blur.
            if seg is None or seg['rect'] != (x0, y0, x1, y1):
                # First frame of this segment: decide mask + strategy once.
                # No polygon constraint: the median detector polygon is
                # narrower than the line on some frames and cut the
                # edge glyphs in half (154s fragments).  The aligned-
                # cluster mask already restricts damage to glyphs.
                mask = _text_glyph_mask(
                    cv2, np, roi,
                    fill_boxes=(_carry.get('strategy') == 'fill'))
                if _carry.get('strategy') == 'fill' and mask is not None:
                    seg = {'rect': (x0, y0, x1, y1), 'mask': mask,
                           'strategy': 'fill'}
                    mask = None  # handled below via seg preset
                    _preset_seg = seg
                elif _carry.get('strategy') == 'glyph_dil' \
                        and mask is not None:
                    seg = {'rect': (x0, y0, x1, y1),
                           'mask': cv2.dilate(
                               mask, np.ones((9, 9), np.uint8)),
                           'strategy': 'glyph_dil', 'glyph_mask': mask}
                    mask = None
                    _preset_seg = seg
                else:
                    _preset_seg = None
                if mask is not None:
                    quality['mask_coverage_total'] += float(np.mean(mask > 0))
                    quality['mask_count'] += 1
                if _preset_seg is not None:
                    seg = _preset_seg
                    quality['mask_coverage_total'] += float(
                        np.mean(seg['mask'] > 0))
                    quality['mask_count'] += 1
                elif mask is None:
                    # Glyph mask rejected (too dense / no seed) must not
                    # drop straight to a blur band: the filled glyph
                    # boxes have a far higher coverage cap and inpaint
                    # reconstructs background instead of smearing it.
                    fill = _text_glyph_mask(cv2, np, roi, fill_boxes=True)
                    if fill is not None:
                        seg = {'rect': (x0, y0, x1, y1), 'mask': fill,
                               'strategy': 'fill'}
                    elif not _synthetic:
                        # Both masks rejected (top/mid in-scene text,
                        # glass lettering t223 / door sign t258 on
                        # Luis's video): the OCR polygon mask through
                        # Telea reconstructs naturally (tex 0.38-1.98,
                        # seam <0.7, coverage 0.21-0.33) where the
                        # blur band was unnatural by construction and
                        # accounted for the last natural failures.
                        # No polygon: central-band Telea mask, still
                        # reconstruction, never a blur rectangle.
                        # Synthetic sweep keeps band/skip: no glyph
                        # evidence must not cover the whole zone.
                        poly = _polygon_mask(cv2, np, box,
                                             (x0, y0, x1, y1), size)
                        if poly is None or not (0.004
                                                <= float(np.mean(poly > 0))
                                                <= 0.85):
                            poly = np.zeros(roi.shape[:2], np.uint8)
                            _hh, _ww = roi.shape[:2]
                            poly[int(_hh * 0.14):max(int(_hh * 0.86),
                                                     int(_hh * 0.14) + 2),
                                 2:max(_ww - 2, 4)] = 255
                        seg = {'rect': (x0, y0, x1, y1), 'mask': poly,
                               'strategy': 'fill'}
                    else:
                        seg = {'rect': (x0, y0, x1, y1), 'mask': None,
                               'strategy': 'band'}
                elif _inpaint_backend_policy(
                        float(np.mean(mask > 0)), roi.shape,
                        lama_available=False) in ('lama_plate', 'telea_fill'):
                    # Dense CJK line: filled glyph band reconstructs
                    # deterministically; stroke Telea drags white cores.
                    fill = _text_glyph_mask(cv2, np, roi, fill_boxes=True)
                    # Fill mask rejected (band too dense) must not
                    # degrade a valid glyph mask into a blur rectangle.
                    seg = {'rect': (x0, y0, x1, y1),
                           'mask': fill if fill is not None else mask,
                           'strategy': 'fill' if fill is not None else 'glyph',
                           'glyph_mask': mask}
                else:
                    seg = {'rect': (x0, y0, x1, y1), 'mask': mask,
                           'strategy': 'glyph', 'glyph_mask': mask}
                seg['mask_t'] = t if t is not None else 0.0
                if seg['strategy'] == 'band' and t is not None:
                    # Blur band is the last resort, not a segment
                    # strategy to persist: retry the glyph mask in
                    # ~0.1s instead of blurring for the full 0.5s
                    # refresh window (190.64s: 13 blurred frames).
                    seg['mask_t'] = t - 0.4
                seg['_mask_ref'] = roi[::2, ::2].copy()
                if _carry.get('full_telea'):
                    seg['full_telea'] = True
                segments[key] = seg
                if len(segments) > 48:  # prune stale masks/copies (RAM)
                    for _old in list(segments)[:-32]:
                        segments.pop(_old, None)
            if _synthetic and (
                    seg.get('mask') is None
                    or float(np.mean(seg['mask'] > 0)) < 0.015):
                continue  # sweep: no glyph evidence, leave frame alone
            if seg['strategy'] == 'band' or seg['mask'] is None:
                if _synthetic:
                    continue  # sweep box: glyph inpaint only, no band
                fixed = _blur_roi(cv2, np, roi, seg['mask'])
                quality['blurred'] += 1
            elif (t is not None and seg.get('last_fixed') is not None
                    and seg.get('_last_mask') is seg['mask']
                    and 0 < t - seg.get('last_t', -9) <= (0.21 if state.get('cheap_deadline') else 0.09)
                    and seg['last_fixed'].shape == roi.shape):
                # Alternate-frame reuse: subtitle glyphs are static and
                # the background inside the mask barely moves in 40 ms.
                # Reuse only when the visible background outside the
                # mask is near-identical; motion/scene change forces a
                # fresh inpaint.  Halves Telea cost on long videos.
                # Gate frames reuse too, so the residual gate judges
                # the frame that actually ships (it previously forced
                # fresh inpaint and never saw reuse-frame failures);
                # a failing reuse frame escalates below like any other.
                # _last_mask identity: last_fixed is clean only inside
                # the mask it was computed with.
                outside = seg.get('_reuse_outside')
                if outside is None or seg.get('_reuse_src') is not seg['mask']:
                    outside = seg['mask'][::2, ::2] == 0
                    seg['_reuse_outside'] = outside
                    seg['_reuse_src'] = seg['mask']
                diff = np.abs(roi[::2, ::2].astype(np.int16)
                              - seg['last_ref'][::2, ::2].astype(np.int16))
                if float(diff[outside].mean()) <= (15.0 if state.get('cheap_deadline') else 3.0):  # 8.0 reused stale robe -> 370s band
                    fixed = _composite_mask(cv2, np, roi, seg['last_fixed'],
                                            seg['mask'], dilate=3)
                    seg['_reused'] = True
                    quality['telea_fill' if seg['strategy'] == 'fill'
                            else 'telea_glyph'] += 1
                else:
                    fixed = (_edge_fill_roi(cv2, np, roi, seg['mask']) if seg['strategy'] == 'edge' else _inpaint_roi_ns(cv2, np, roi, seg['mask']) if seg['strategy'] == 'ns' else _inpaint_roi(cv2, np, roi, seg['mask'], full=bool(seg.get('full_telea')) and seg['strategy'] != 'glyph_dil'))
                    quality['telea_fill' if seg['strategy'] == 'fill'
                            else 'telea_glyph'] += 1
            else:
                fixed = (_edge_fill_roi(cv2, np, roi, seg['mask']) if seg['strategy'] == 'edge' else _inpaint_roi_ns(cv2, np, roi, seg['mask']) if seg['strategy'] == 'ns' else _inpaint_roi(cv2, np, roi, seg['mask'], full=bool(seg.get('full_telea')) and seg['strategy'] != 'glyph_dil'))
                quality['telea_fill' if seg['strategy'] == 'fill'
                        else 'telea_glyph'] += 1
            if gate:
                quality['checked'] += 1
                if state.get('cheap_deadline'):
                    quality['tail_checked'] = int(
                        quality.get('tail_checked') or 0) + 1
                _gz = _band_zone(np, seg.get('mask'))
                before = max(_glyph_residual(cv2, np, roi, zone=_gz, orig=roi),
                             _outline_residual(cv2, np, roi, zone=_gz, orig=roi))
                # Judge the frame that actually ships: fragment cleanup
                # runs after this gate, and escalation below redoes the
                # same frame.  Counting the pre-escalation residual as
                # failed understated real cover (82.7% reported vs
                # 91.6% final-residual on Luis's 383s video).
                fixed = _fragment_cleanup(cv2, np, fixed, _frag_zone(cv2, np, seg))
                state['_frag_done'] = True
                after = max(_glyph_residual(cv2, np, fixed, zone=_gz, orig=roi),
                            _outline_residual(cv2, np, fixed, zone=_gz, orig=roi))
                attempts = 0
                # 4 attempts so glyph->fill->full->wide->glyph_dil is
                # reachable; a rejected candidate restores the prior
                # mask/strategy (wide/fill masks used to persist on
                # reject, so later frames shipped the worse cover),
                # with tried-flags keeping the sequence progressing.
                while (after > 0.012 and after > 0.25 * max(before, 1e-9)
                       and attempts < 4):
                    attempts += 1
                    seg['_prev_mask_strategy'] = (
                        seg['mask'], seg['strategy'])
                    if seg['strategy'] == 'glyph' \
                            and not seg.get('_fill_tried'):
                        seg['_fill_tried'] = True
                        fill = _text_glyph_mask(cv2, np, roi, fill_boxes=True)
                        if fill is None:
                            break
                        seg['glyph_mask'] = seg['mask']
                        seg['mask'], seg['strategy'] = fill, 'fill'
                        cand = _inpaint_roi(cv2, np, roi, fill,
                                            full=bool(seg.get('full_telea')))
                        quality['telea_fill'] += 1
                    elif seg['strategy'] == 'fill' \
                            and not seg.get('full_telea') \
                            and not seg.get('_full_tried'):
                        seg['_full_tried'] = True
                        # Full-res radius-2 before wider dilation:
                        # sharper reconstruction removes the outline
                        # ghost the half-res pass left (t370 residual
                        # 0.017 -> 0.010, seam 0.8 -> 0.1) without
                        # widening the smudge.  Wider fill is next.
                        cand = _inpaint_roi(cv2, np, roi, seg['mask'],
                                            full=True)
                        seg['_try_full'] = True
                        quality['telea_fill'] += 1
                    elif seg['strategy'] == 'fill' \
                            and not seg.get('_wide_tried'):
                        # Wider fill dilation for edge fragments the
                        # fill mask clipped (354s glyph remnant).
                        # Edge-fill residual is ~0 but creates the
                        # two-tone horizontal streak Luis reported;
                        # residual-only gate must not escalate to it.
                        seg['_wide_tried'] = True
                        wide = cv2.dilate(
                            seg['mask'], np.ones((9, 25), np.uint8))
                        seg['mask'] = wide
                        cand = _inpaint_roi(cv2, np, roi, wide,
                                            full=bool(seg.get('full_telea')))
                        quality['telea_fill'] += 1
                    elif seg['strategy'] == 'fill' \
                            and not seg.get('_gdil_tried'):
                        seg['_gdil_tried'] = True
                        if seg.get('glyph_mask') is None:
                            # Segments created directly as fill (glyph
                            # mask rejected / carried fill) never
                            # stored a glyph mask, so this escalation
                            # was unreachable exactly where fill
                            # interiors streak (t379 resid 0.089 fill
                            # vs 0.003 glyph on Luis's video).
                            seg['glyph_mask'] = _text_glyph_mask(
                                cv2, np, roi, fill_boxes=False)
                        if seg.get('glyph_mask') is None:
                            break
                        # Filled rectangles are too thick for Telea
                        # radius-2: interiors reconstruct as vertical
                        # core streaks (257.3s fragments, resid
                        # 0.019 fill-full vs 0.000 glyph-dilated
                        # half-res).  A dilated stroke mask is thin
                        # enough to fill from nearby background.
                        seg['_prev_mask_strategy'] = (
                            seg['mask'], seg['strategy'])
                        seg['mask'] = cv2.dilate(
                            seg['glyph_mask'], np.ones((9, 9), np.uint8))
                        seg['strategy'] = 'glyph_dil'
                        cand = _inpaint_roi(cv2, np, roi, seg['mask'],
                                            full=False)
                        quality['telea_glyph'] += 1
                    else:
                        break
                    cand = _fragment_cleanup(cv2, np, cand, _frag_zone(cv2, np, seg))
                    _gz = _band_zone(np, seg.get('mask'))
                    cand_after = max(_glyph_residual(cv2, np, cand, zone=_gz, orig=roi),
                                     _outline_residual(cv2, np, cand, zone=_gz, orig=roi))
                    _cand_nat = _cover_naturalness(cv2, np, cand,
                                                   seg.get('mask'))
                    if cand_after < after or (
                            _cand_nat is not None and _cand_nat[0]
                            and cand_after <= max(after, 0.012) + 0.002):
                        fixed, after = cand, cand_after
                        seg.pop('_prev_mask_strategy', None)
                        if seg.pop('_try_full', False):
                            seg['full_telea'] = True
                    else:
                        seg.pop('_try_full', None)
                        _prev = seg.pop('_prev_mask_strategy', None)
                        if _prev is not None:
                            seg['mask'], seg['strategy'] = _prev
                # Naturalness escalation: readable-clean but smudgy
                # (flat texture / seam) segments -- including sweep-
                # only lines LaMa plates never cover (t366 class) --
                # redo at full-res radius-2 and keep that strategy
                # for the segment.  Accept only if naturalness
                # passes without giving readability back.
                _nat_cands_tried = False
                _nat = _cover_naturalness(cv2, np, fixed, seg.get('mask'))
                if (_nat is not None and not _nat[0]
                        and seg['strategy'] in ('glyph', 'fill',
                                                'glyph_dil')):
                    # Full-res first, then the alternate mask strategy:
                    # segments already at full-res (or whose full-res
                    # candidate still smudges) previously had no
                    # naturalness escalation left and failed every
                    # gate frame of the segment.  Accept only a
                    # natural pass that gives no readability back;
                    # rejected candidates restore mask/strategy.
                    _nat_cands = []
                    _nat_cands_tried = True
                    if not seg.get('full_telea') \
                            and seg['strategy'] != 'glyph_dil':
                        _nat_cands.append(('full', seg['mask'],
                                           seg['strategy'], True))
                    if seg['strategy'] == 'fill' \
                            and not seg.get('_nat_gdil_tried'):
                        seg['_nat_gdil_tried'] = True
                        _gm = seg.get('glyph_mask')
                        if _gm is None:
                            _gm = _text_glyph_mask(
                                cv2, np, roi, fill_boxes=False)
                        if _gm is not None:
                            seg['glyph_mask'] = _gm
                            _nat_cands.append((
                                'glyph_dil',
                                cv2.dilate(_gm, np.ones((9, 9), np.uint8)),
                                'glyph_dil', False))
                    elif seg['strategy'] in ('glyph', 'glyph_dil') \
                            and not seg.get('_nat_fill_tried'):
                        seg['_nat_fill_tried'] = True
                        _fm = _text_glyph_mask(cv2, np, roi,
                                               fill_boxes=True)
                        if _fm is not None:
                            _nat_cands.append((
                                'fill', _fm, 'fill',
                                bool(seg.get('full_telea'))))
                    for _cname, _cmask, _cstrat, _cfull in _nat_cands:
                        _prev = (seg['mask'], seg['strategy'])
                        seg['mask'], seg['strategy'] = _cmask, _cstrat
                        cand = _fragment_cleanup(
                            cv2, np,
                            _inpaint_roi(cv2, np, roi, _cmask, full=_cfull),
                            _frag_zone(cv2, np, seg))
                        _gz = _band_zone(np, _cmask)
                        cand_after = max(
                            _glyph_residual(cv2, np, cand, zone=_gz, orig=roi),
                            _outline_residual(cv2, np, cand, zone=_gz, orig=roi))
                        _cand_nat = _cover_naturalness(
                            cv2, np, cand, _cmask)
                        if (_cand_nat is not None and _cand_nat[0]
                                and cand_after
                                <= max(after, 0.012) + 0.002):
                            fixed, after, _nat = cand, cand_after, _cand_nat
                            if _cname == 'full':
                                seg['full_telea'] = True
                            quality['telea_fill' if _cstrat == 'fill'
                                    else 'telea_glyph'] += 1
                            break
                        seg['mask'], seg['strategy'] = _prev
                if attempts or _nat_cands_tried:
                    # Escalation judged candidates under their own
                    # mask zones; a rejected candidate restored the
                    # prior mask but left _gz/after from its zone, so
                    # the shipped frame could fail on a zone it does
                    # not ship with (t278 shirt masses).  Re-judge
                    # before/after under the shipped mask's zone.
                    _gz = _band_zone(np, seg.get('mask'))
                    before = max(
                        _glyph_residual(cv2, np, roi, zone=_gz, orig=roi),
                        _outline_residual(cv2, np, roi, zone=_gz,
                                          orig=roi))
                    after = max(
                        _glyph_residual(cv2, np, fixed, zone=_gz, orig=roi),
                        _outline_residual(cv2, np, fixed, zone=_gz,
                                          orig=roi))
                if _nat is not None:
                    quality['natural_checked'] = int(
                        quality.get('natural_checked') or 0) + 1
                    if not _nat[0]:
                        quality['natural_failed'] = int(
                            quality.get('natural_failed') or 0) + 1
                elif seg['strategy'] == 'band':
                    # Blur band shipped: unnatural by construction,
                    # counted even though it has no glyph mask.
                    quality['natural_checked'] = int(
                        quality.get('natural_checked') or 0) + 1
                    quality['natural_failed'] = int(
                        quality.get('natural_failed') or 0) + 1
                if after > 0.012 and after > 0.25 * max(before, 1e-9):
                    quality['failed'] += 1
                    if state.get('cheap_deadline'):
                        quality['tail_failed'] = int(
                            quality.get('tail_failed') or 0) + 1
            if t is not None and seg.get('mask') is not None \
                    and not seg.pop('_reused', False):
                seg['last_fixed'], seg['last_ref'], seg['last_t'] = \
                    fixed.copy(), roi.copy(), t
                seg['_last_mask'] = seg['mask']
        if seg is not None and seg.get('mask') is not None:
            frag_zone = _frag_zone(cv2, np, seg)
        # Gate frames already fragment-cleaned `fixed` above; running
        # cleanup again on the same pixels was pure cost (~2-6ms/frame).
        frame[y0:y1, x0:x1] = fixed if state.get('_frag_done') else \
            _fragment_cleanup(cv2, np, fixed, frag_zone)
        state['_frag_done'] = False
        used += 1
    return frame, used

def _inpaint_budget_seconds(dur):
    """Pre-pass ceiling; it overlaps ASR/translation/TTS in background,
    so the budget is the overlap window, not the export stage alone."""
    # Floor covers one-time LaMa session creation on first job; the
    # caller's OCR deadline still caps the total background window.
    return max(60.0, min(330.0, float(dur or 0) * 1.1))


def _inpaint_predicted_seconds(dur, fps, size, boxes):
    """Conservative cost model from the synthetic benchmark, CPU-scaled."""
    frames = max(1.0, float(dur or 0) * max(1.0, float(fps or 30)))
    active_area = 0.0
    for box in boxes or []:
        span = sum(max(0.0, b - a) for a, b in _box_intervals(box))
        active_area += min(1.0, span / max(1.0, float(dur or 1))) * \
            float(box[4]) * size[0] * float(box[5]) * size[1] / 1e6
    # Calibrated at the 1.5-CPU quota: real90 loop wall 32.9s vs the
    # raw model's 26.4s.  Floor 0.95 keeps many-core estimates honest
    # (the loop is mostly single-thread Python; caps bound the rest).
    cpu_factor = max(0.95, min(1.6, 1.9 / _cpu_budget()))
    frame_mp = size[0] * size[1] / 1e6
    # Recalibrated 2026-12-23 after the cluster-mask/segment-persistence
    # rework: the x2.4 coefficients predicted 388s for Luis's 383s
    # video while the loop actually ran 247.8s, so the plate reserve
    # (predicted*1.15 > budget) silently disabled LaMa entirely.
    # Measured now on the VM: inpaint compute ~6.7ms/frame on the
    # 320-360s segment (1024x576, active ROI ~0.095MP) plus decode/
    # pipe/ultrafast-encode wall share ~5ms/frame.  Coefficients below
    # give ~15ms/frame for that geometry (full loop measured
    # ~150s incl. encode contention); the plate reserve adds its
    # own 1.25 margin on top of this estimate.
    ms = (12.0 * frame_mp + 80.0 * active_area) * cpu_factor
    return frames * ms / 1000.0


def _inpaint_cache_name(job_dir, source_name, boxes, o):
    # Content fingerprint, not name/size/mtime: a stale cleaned file for
    # another video must never be reused as this video's OCR cover.
    fingerprint = _content_fingerprint(Path(job_dir) / source_name)
    payload = {'source': fingerprint,
               'boxes': [[round(float(v), 4) for v in b[:6]] +
                         [[[round(a, 3), round(z, 3)]
                           for a, z in _box_intervals(b)]] for b in boxes],
               'padding': o.get('cover_padding'),
               'lama': _lama_model_path().is_file()
                       and _lama_model_path().stat().st_size == LAMA_MODEL_BYTES,
               # v41: stride-sampled candidates + overlapped plates
               # change which chunks are plated, so a v40 cached
               # clean must not be reused as if it had them.
               'version': 'segment-plate-v40-replicate-reuse-mask-v41-stride-overlap-v42-streamselect-v43-vfr-cfr-v44-randn-grain-v45-cpu-alloc-v46-detail-tex-seam-v47-residual-mass-v48-sat-mask-v49-fill-band-v50-mid-residual'}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True)
                            .encode('utf-8')).hexdigest()[:16]
    return f'source-inpaint-{digest}.mp4'


def _partial_tail_failed(quality):
    """Cheap-tail cover gate: True when the deadline tail must fail.

    The overall residual gate (>15% of all sampled frames) dilutes
    a bad tail with a good prefix: real90 production budgets on the
    VM hit the deadline at 31/90s, sampled 56/61 passed overall,
    and the job would have completed with a readable original line
    at t61.2 (independent RapidOCR). The cheap tail reuses masks
    with looser diff/window thresholds, so its sampled residual
    failures are judged on their own denominator at a stricter bar:
    >5% of tail samples (at least 5 sampled) fails the job closed
    instead of shipping readable text; retrying with more budget /
    a faster machine redoes the cover properly.
    """
    checked = int((quality or {}).get('tail_checked') or 0)
    failed = int((quality or {}).get('tail_failed') or 0)
    return checked >= 5 and failed > 0.05 * checked


def inpaint_ocr_source(job_dir, source_name, boxes, options=None,
                       log=None, progress=None, deadline=None):
    """Pre-pass: reconstruct glyph pixels, return cleaned file name or None.

    Streams decode -> glyph inpaint -> fast intermediate encode (NVENC when
    available, near-lossless CQ/CRF 18) with original audio copied, so the
    existing final render (aspect, subtitles, dub/music, encoder fallback)
    runs unchanged on the cleaned source.  Cached by source+boxes hash.
    This is the ONLY OCR cover path: there is no broad blur-band
    fallback.  Timeout keeps the covered prefix and copies the rest
    through untouched; a failed quality gate keeps the inpainted
    result (still cleaner than any band) and logs a warning.
    """
    o = normalize_render_options(options)
    boxes = [_expand_ocr_line_box(b, o.get('cover_padding', 100))
             for b in _prepare_ocr_cover_boxes(
                 boxes, sensitivity=o.get('cover_sensitivity', 50))]
    if not boxes:
        return None
    try:
        import cv2  # noqa: F401  (bundled via RapidOCR; headless pinned)
        import numpy as np
    except Exception:
        if log:
            log('Che text tự nhiên (inpaint) chưa sẵn sàng; không che bằng dải mờ.')
        return None
    job = Path(job_dir)
    size = _video_size(job / source_name)
    meta = probe_video_metadata(job / source_name) if size else {}
    dur = max(0.5, float(meta.get('duration') or duration(job / source_name)))
    fps = float(meta.get('fps') or 30.0)
    if not size or fps <= 0 or fps > 120:
        return None
    entry_started = time.monotonic()
    budget = _inpaint_budget_seconds(dur)
    if deadline is not None:
        # Hard wall-clock cap for OCR+inpaint combined, counted from job
        # start by the caller -- plates/download included, not after them.
        budget = min(budget, max(0.0, deadline - entry_started))
    force_blur_from_start = budget < 20
    if force_blur_from_start and log:
        log('Ngân sách che text còn ít; dùng inpaint glyph-mask tái dùng khung '
            'cho toàn bộ video thay vì bỏ che hoặc vệt mờ chữ nhật.')
    predicted = _inpaint_predicted_seconds(dur, fps, size, boxes)
    if predicted > budget and log:
        # Never pre-reject into a blur band on a cost estimate: run with
        # the hard deadline and keep whatever prefix gets covered.
        log(f'Che text tự nhiên dự kiến {predicted:.0f} giây, ngân sách '
            f'{budget:.0f} giây; vẫn chạy inpaint tới hạn chót và giữ phần đã che.')
    out_name = _inpaint_cache_name(job_dir, source_name, boxes, o)
    out_path = job / out_name
    shared = _shared_cache_dir() / out_name
    if not out_path.is_file() and shared.is_file() and shared.stat().st_size > 0:
        try:
            import shutil as _sh; _sh.copy2(shared, out_path)
            os.utime(shared)  # LRU touch for cache eviction ordering
        except Exception:
            pass
    if out_path.is_file() and out_path.stat().st_size > 0:
        try:
            cached_dur = duration(out_path)
        except Exception:
            cached_dur = 0
        _cmeta = probe_video_metadata(out_path) if cached_dur else {}
        if (abs(cached_dur - dur) <= 1.0
                and _video_size(out_path) == size
                and abs(float(_cmeta.get('fps') or 0) - fps) <= 1.0):
            if log:
                log('Dùng lại video đã che text tự nhiên (inpaint) từ lần chạy trước.')
            return out_name
        if log:
            log('Cache video đã che không khớp thời lượng nguồn; tạo lại.')
        out_path.unlink(missing_ok=True)
    w, h = _even_at_least(size[0]), _even_at_least(size[1])
    plates = {}
    plate_store = None
    # Overlap LaMa batch inference with the frame loop (scoring stays
    # synchronous, see _plan_lama_plates).  VDT_LAMA_OVERLAP=0 is the
    # kill switch back to the sequential build with the same plan.
    _overlap = os.environ.get('VDT_LAMA_OVERLAP', '1') != '0'
    try:
        if not force_blur_from_start:
            _plate_fn = _start_lama_plates if _overlap \
                else _build_lama_plates
            plates = _plate_fn(
                job_dir, source_name, boxes, (w, h), budget, log=log,
                deadline=deadline, predicted=predicted,
                budget_end=entry_started + budget)
            if isinstance(plates, _PlateStore):
                plate_store = plates
    except Exception:
        plates = {}
        plate_store = None
    encoder = choose_video_encoder(o)
    # -threads 0 let x264 spawn ~1.5x visible cores against a 1.5-CPU
    # quota; capped threads measured equal wall/CPU on real90 (x1/x2)
    # and keep the loop's CPU share.  Intermediate encode only: the
    # final render re-encodes, so thread-count frame diffs do not ship.
    _alloc = _thread_alloc()
    if log:
        log(f"Ngân sách CPU {_alloc['budget']:.1f}: OCR "
            f"{_alloc['ocr_workers']}x{_alloc['ocr_intra']} luồng, LaMa "
            f"{_alloc['lama_intra']}, cv2 {_alloc['cv2']}, x264 "
            f"{_alloc['x264']}, decode {_alloc['decode']}.")
    codec = (['-c:v', 'h264_nvenc', '-preset', 'p1', '-rc', 'vbr', '-cq', '23',
              '-b:v', '0', '-pix_fmt', 'nv12'] if encoder == 'h264_nvenc'
             else ['-c:v', 'libx264', '-preset', 'ultrafast', '-tune', 'zerolatency',
                   '-crf', '23', '-threads', str(_alloc['x264']),
                   '-pix_fmt', 'yuv420p'])
    w, h = _even_at_least(size[0]), _even_at_least(size[1])
    _src_probe = probe_media(job / source_name)
    # VFR source: resample by timestamps to CFR at avg fps so
    # t=done/fps aligns with box intervals and the raw stream spans
    # the audio duration (frame-counted VFR overran -shortest and
    # died on a broken pipe; boxes also landed at wrong times).
    _vfr = float(_src_probe.get('rfps') or 0) > fps * 1.4
    _decode_vf = (f'fps={fps:.3f},' if _vfr else '') + (
        f'scale={w}:{h}:flags=bilinear,setsar=1'
        if size != (w, h) else 'setsar=1')
    decode = subprocess.Popen(
        ['ffmpeg', '-v', 'error', '-threads', str(_alloc['decode']),
         '-i', source_name,
         '-map', (f"0:{_src_probe['vindex']}"
                  if _src_probe.get('vindex') is not None else '0:v:0'),
         '-vf', _decode_vf,
         '-f', 'rawvideo', '-pix_fmt', 'bgr24', '-'],
        cwd=job_dir, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        **hidden_subprocess_kwargs())
    # Audio copy follows the export allowlist too: a DTS/TrueHD source
    # copied into the cleaned MP4 would poison every later stage that
    # copies audio again (subs-only export).
    _inpaint_acodec = (['-c:a', 'copy'] if _audio_copy_allowed(
        probe_media(job / source_name).get('acodec'))
        else ['-c:a', 'aac', '-b:a', '160k'])
    encode = subprocess.Popen(
        ['ffmpeg', '-y', '-v', 'error',
         '-f', 'rawvideo', '-pix_fmt', 'bgr24', '-s', f'{w}x{h}',
         '-r', f'{fps:.3f}', '-i', '-', '-i', source_name,
         '-map', '0:v:0', '-map', (f"1:{_src_probe['aindex']}"
         if _src_probe.get('aindex') is not None else '1:a?'),
         '-shortest'] + codec +
        _inpaint_acodec + [out_name + '.tmp.mp4'],
        cwd=job_dir, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL,
        **hidden_subprocess_kwargs())
    frame_bytes = w * h * 3
    _active_index = [(b, _box_intervals(b)) for b in boxes]
    _dedupe_cache = {}
    total_frames = max(1, int(dur * fps))
    state = {'lama_plates': {} if force_blur_from_start else plates,
             'cheap_deadline': force_blur_from_start,
             # Bounds for waiting on an overlapped plate: never wait
             # so long that the remaining loop cannot finish inside
             # the budget (see inpaint_frame_boxes).
             'plate_budget_end': entry_started + budget,
             'plate_dur': dur,
             'plate_loop_rate': predicted / max(1.0, dur)}
    done, inpainted, started = 0, 0, entry_started  # budget counts plates too
    partial_until = None  # set when the deadline stops inpainting
    # Reader/writer threads: single-threaded decode->inpaint->encode
    # left ffmpeg idle during Telea and Python idle during pipe I/O;
    # bounded queues overlap all three without unbounded RAM.
    import queue as _queue
    import threading as _threading
    _in_q, _out_q = _queue.Queue(maxsize=8), _queue.Queue(maxsize=8)
    _io_error = []
    def _reader():
        try:
            while True:
                raw = decode.stdout.read(frame_bytes)
                if len(raw) < frame_bytes:
                    break
                _in_q.put(raw)
        except Exception as exc:  # noqa: BLE001
            _io_error.append(exc)
        finally:
            _in_q.put(None)
    def _writer():
        try:
            while True:
                raw = _out_q.get()
                if raw is None:
                    break
                encode.stdin.write(raw)
        except Exception as exc:  # noqa: BLE001
            _io_error.append(exc)
            # Encoder died (e.g. disk full): drain the queue so the
            # main loop never deadlocks on a full _out_q.put().
            while True:
                if _out_q.get() is None:
                    break
    _rt = _threading.Thread(target=_reader, daemon=True, name='vdt-reader')
    _wt = _threading.Thread(target=_writer, daemon=True, name='vdt-writer')
    _rt.start(); _wt.start()
    try:
        while True:
            # Bounded waits: a hung decode (no frames, no EOF) or a hung
            # encoder (writer blocked, queue full) previously blocked this
            # loop forever -- the budget check only runs per frame.
            try:
                raw = _in_q.get(timeout=60)
            except _queue.Empty:
                raise RuntimeError('decode che text đứng khung hình quá 60 giây')
            if raw is None:
                break
            if partial_until is None and time.monotonic() - started > budget:
                partial_until = done / fps
                if log:
                    log(f'Che text tự nhiên chạm hạn chót tại {partial_until:.0f} giây; '
                        'phần còn lại chuyển sang inpaint glyph-mask tái dùng khung (không bỏ che, không vệt mờ chữ nhật).')
            t = done / fps
            # Boxes are static for the whole pass; re-coalescing every
            # box's intervals per frame was ~0.1ms/frame of pure waste.
            active = [b for b, _iv in _active_index
                      if any(a - 0.25 <= t <= z + 0.25 for a, z in _iv)]
            if len(active) > 1:
                # The active set changes only at interval boundaries;
                # dedupe (sort + containment) on the identical set
                # every frame was pure repeat work.  Cached lists are
                # never mutated downstream (inpaint_frame_boxes
                # re-sorts into a new list).
                _akey = tuple(id(b) for b in active)
                _deduped = _dedupe_cache.get(_akey)
                if _deduped is None:
                    if len(_dedupe_cache) > 512:
                        _dedupe_cache.clear()
                    _deduped = _dedupe_active_boxes(active)
                    _dedupe_cache[_akey] = _deduped
                active = _deduped
            state['cheap_deadline'] = force_blur_from_start or partial_until is not None
            if active:
                buf = bytearray(raw)
                frame = np.frombuffer(buf, np.uint8).reshape(h, w, 3)
                # Residual gate costs ~13ms/checked frame on the VM;
                # 1 check/second still escalates a bad segment quickly
                # without eating the inpaint budget (was 4/second).
                # Keep sampling after the deadline too: cheap-mode tail
                # cover was previously never quality-checked at all.
                state['gate_frame'] = (done % max(1, int(fps)) == 0)
                frame, used = inpaint_frame_boxes(frame, active, (w, h), o, state, t=t)
                inpainted += used
                raw = buf
            if _io_error:
                raise RuntimeError(f'pipe che text lỗi: {_io_error[0]}')
            try:
                _out_q.put(raw, timeout=60)
            except _queue.Full:
                raise RuntimeError('encode che text đứng quá 60 giây')
            done += 1
            if progress and done % max(1, int(fps)) == 0:
                progress(min(0.98, done / total_frames))
    except Exception as e:
        for proc in (decode, encode):
            try:
                proc.kill()
            except Exception:
                pass
        if plate_store is not None and plate_store.thread is not None:
            # Failure path: do not leave the worker holding the ONNX
            # session into the next job.  One in-flight batch cannot
            # be interrupted, hence the bounded join.
            plate_store.cancel_event.set()
            plate_store.thread.join(timeout=30)
        try:
            (job / (out_name + '.tmp.mp4')).unlink(missing_ok=True)
        except Exception:
            pass
        if log:
            log(f'Che text tự nhiên gặp lỗi {type(e).__name__}: {e}; không thay bằng dải mờ.')
        return None
    finally:
        if plate_store is not None:
            # Loop done (or failed): remaining plates can no longer
            # composite.  Cancel before the next batch; the success
            # path joins briefly when logging plate stats.
            plate_store.cancel_event.set()
        try:
            _out_q.put(None, timeout=10)
        except Exception:
            pass
        _wt.join(timeout=120)
        try:
            decode.stdout.close()
        except Exception:
            pass
    # wait() timeouts must kill + fail closed, not raise TimeoutExpired
    # past the caller leaving the other ffmpeg orphaned.
    try:
        decode.wait(timeout=30)
    except Exception:
        decode.kill()
    try:
        encode.stdin.close()
    except Exception:
        pass
    try:
        encode.wait(timeout=120)
    except Exception:
        encode.kill()
        try:
            encode.wait(timeout=10)
        except Exception:
            pass
        (job / (out_name + '.tmp.mp4')).unlink(missing_ok=True)
        if log:
            log('Che text tự nhiên: encode không kết thúc, đã dừng; không thay bằng dải mờ.')
        return None
    if _io_error and log:
        log(f'Che text tự nhiên lỗi pipe: {_io_error[0]}')
    tmp = job / (out_name + '.tmp.mp4')
    _cleaned_ok = True
    if tmp.is_file() and tmp.stat().st_size > 0:
        try:
            _cleaned_ok = duration(tmp) >= max(0.5, dur - 1.0)
        except Exception:
            _cleaned_ok = False
    if encode.returncode or not tmp.is_file() or tmp.stat().st_size == 0 or not inpainted or not _cleaned_ok:
        tmp.unlink(missing_ok=True)
        if log:
            log('Che text tự nhiên không tái tạo được vùng chữ nào.')
        return None
    quality = state.get('quality') or {}
    checked = int(quality.get('checked') or 0)
    failed = int(quality.get('failed') or 0)
    if failed >= 1 and failed > 0.15 * checked:  # 1/1 failed used to pass
        # Release gate: >15% sampled frames still show original text.
        # Returning this as "cleaned" completed jobs with readable
        # original text; fail closed instead (render gate then stops
        # the job rather than exporting uncovered/partial cover).
        tmp.unlink(missing_ok=True)
        if log:
            log(f'Che text chưa đạt: {failed}/{checked} khung mẫu còn sót '
                'chữ gốc (>15%); không xuất bản che lỗi.')
        return None
    if partial_until is not None and _partial_tail_failed(quality):
        tmp.unlink(missing_ok=True)
        if log:
            log(f'Che text chạm hạn chót tại {partial_until:.0f} giây và '
                f'phần đuôi còn sót chữ gốc '
                f"({int(quality.get('tail_failed') or 0)}/"
                f"{int(quality.get('tail_checked') or 0)} khung mẫu đuôi "
                '>5%); không xuất video còn chữ gốc đọc được. '
                'Bấm Thử lại để che lại.')
        return None
    tmp.replace(out_path)
    if partial_until is not None:
        # Partial cover must never enter the shared/job cache as if it
        # were complete; a retry with more budget redoes it properly.
        partial_path = job / out_name.replace('.mp4', '-partial.mp4')
        out_path.replace(partial_path)
        out_path, out_name = partial_path, partial_path.name
    else:
        try:
            import shutil as _sh; _sh.copy2(out_path, _shared_cache_dir() / out_name)
        except Exception:
            pass
    if plate_store is not None:
        if plate_store.thread is not None:
            plate_store.thread.join(timeout=2)
        if log:
            _ps = plate_store.stats
            _pi = plate_store.plan_info
            log(f'LaMa song song: {_ps["published"]}/{_ps["planned"]} '
                f'plate sẵn sàng, {_ps["dropped_passed"]} bỏ vì vòng '
                f'lặp đã qua, {_ps["timeouts"]} hết hạn chờ (dùng '
                f'Telea), chờ {_ps["wait_seconds"]:.1f} giây/'
                f'{_ps["waits"]} lần; chấm điểm '
                f'{plate_store.scoring_seconds:.1f} giây (tìm khung '
                f'{plate_store.seek_seconds:.1f}), tái tạo '
                f'{(plate_store.batch_seconds or 0):.1f} giây, '
                f'cửa sổ {_pi.get("plate_window", 0):.0f} giây, '
                f'batch {_pi.get("batch_size")}, ứng viên '
                f'{_pi.get("sampled_count")}/{_pi.get("chunk_count")} '
                f'đoạn trải {_pi.get("sampled_span", (0, 0))[0]:.0f}-'
                f'{_pi.get("sampled_span", (0, 0))[1]:.0f} giây'
                + (f'; lỗi plate: {plate_store.error}'
                   if plate_store.error else '') + '.')
    if log:
        log(f'Đã che text tự nhiên bằng tái tạo nền (inpaint {inpainted} lượt vùng chữ, '
            f'LaMa {int(quality.get("lama") or 0)} lượt, kiểm tra chất lượng '
            f'{checked - failed}/{checked} khung mẫu đạt, '
            f'{int(quality.get("absent_checked") or 0)} khung mẫu vắng chữ '
            f'đã xác nhận toàn độ phân giải, '
            f'tự nhiên {int(quality.get("natural_checked") or 0) - int(quality.get("natural_failed") or 0)}/'
            f'{int(quality.get("natural_checked") or 0)} khung mẫu có chữ '
            f'(kết cấu+viền, không tính khung vắng chữ), '
            f'đuôi hạn chót {int(quality.get("tail_checked") or 0) - int(quality.get("tail_failed") or 0)}/'
            f'{int(quality.get("tail_checked") or 0)} khung mẫu đạt, '
            f'{time.monotonic() - started:.1f} giây); không dùng dải mờ.')
    return out_name


def _inpaint_unit_check():
    """Glyph mask guards + budget model, without needing cv2 in CI."""
    assert _inpaint_budget_seconds(60) == 66.0
    assert _inpaint_budget_seconds(300) == 330.0
    # CPU allocation: every stage capped by the real budget, never 0
    # threads, hostile env values clamped/fall back instead of
    # crashing or oversubscribing.
    global _CPU_BUDGET_CACHE
    _saved_budget, _saved_env = _CPU_BUDGET_CACHE, os.environ.get(
        'VDT_CPU_BUDGET')
    try:
        for raw, lo, hi in [('1.5', 1.5, 1.5), ('0', 0.5, 64.0),
                            ('-5', 0.5, 64.0), ('abc', 0.5, 64.0),
                            ('1e9', 0.5, 64.0), ('', 0.5, 64.0)]:
            os.environ['VDT_CPU_BUDGET'] = raw
            _CPU_BUDGET_CACHE = None
            assert lo <= _cpu_budget() <= hi, (raw, _cpu_budget())
            alloc = _thread_alloc()
            assert all(alloc[k] >= 1 for k in
                       ('ocr_workers', 'ocr_intra', 'lama_intra', 'cv2',
                        'x264', 'decode', 'export', 'asr')), alloc
        os.environ['VDT_CPU_BUDGET'] = '1.5'
        _CPU_BUDGET_CACHE = None
        alloc = _thread_alloc()
        assert alloc == {'budget': 1.5, 'ocr_workers': 1, 'ocr_intra': 1,
                         'lama_intra': 1, 'cv2': 1, 'x264': 1,
                         'decode': 1, 'export': 1, 'asr': 1}, alloc
        assert _ocr_worker_count() == 1
        os.environ['VDT_OCR_WORKERS'] = '4'  # forced oversubscribe
        assert _ocr_worker_count() == 1
        del os.environ['VDT_OCR_WORKERS']
        assert video_codec_args('libx264', 'balanced')[
            video_codec_args('libx264', 'balanced').index('-threads')
            + 1] == '1'
        # Predicted loop cost grows as budget shrinks (reserve honesty).
        _b = [(0, 90, .2, .82, .6, .05, ((0, 90),))]
        _pred_small = _inpaint_predicted_seconds(90, 25, (1024, 576), _b)
        os.environ['VDT_CPU_BUDGET'] = '16'
        _CPU_BUDGET_CACHE = None
        # Env may not exceed the affinity mask (VM shows 4): simulate
        # the 16-thread laptop mask to check the many-core table.
        _saved_affinity = getattr(os, 'sched_getaffinity', None)
        try:
            os.sched_getaffinity = lambda pid: set(range(16))
            _CPU_BUDGET_CACHE = None
            assert _cpu_budget() == 16.0
            assert _thread_alloc()['ocr_workers'] == 2
            assert _thread_alloc()['lama_intra'] == 4
            assert _inpaint_predicted_seconds(
                90, 25, (1024, 576), _b) < _pred_small
        finally:
            if _saved_affinity is not None:
                os.sched_getaffinity = _saved_affinity
    finally:
        if _saved_env is None:
            os.environ.pop('VDT_CPU_BUDGET', None)
        else:
            os.environ['VDT_CPU_BUDGET'] = _saved_env
        os.environ.pop('VDT_OCR_WORKERS', None)
        _CPU_BUDGET_CACHE = _saved_budget
    boxes = [(0, 90, .2, .82, .6, .05, ((0, 90),))]
    pred = _inpaint_predicted_seconds(90, 30, (1920, 1080), boxes)
    assert 0 < pred < _inpaint_budget_seconds(90) * 3, pred
    name = _inpaint_cache_name('/tmp', 'in.mp4', boxes, {})
    assert name.startswith('source-inpaint-') and name.endswith('.mp4')
    assert name != _inpaint_cache_name(
        '/tmp', 'in.mp4', [(0, 90, .2, .82, .5, .05, ((0, 90),))], {})
    # Stride sampling must reach the second half of the timeline:
    # span-sorted chunks[:72] never did on the real 383.5s video.
    _chunks = [(2.0, float(i * 2), float(i * 2 + 2), None)
               for i in range(200)]
    _sampled = _stride_sample_chunks(_chunks, 72)
    assert len(_sampled) == 72 and _sampled[0][1] == 0.0
    assert _sampled[-1][2] >= 390.0, _sampled[-1]
    assert _stride_sample_chunks(_chunks[:10], 72) == _chunks[:10]
    # Plate store: bounded wait times out once, publish unblocks,
    # snapshots are immutable tuples.
    _item = (('k',), 0.0, 2.0, 0)
    _store = _PlateStore([_item],
                         hard_deadline=time.monotonic() + 5)
    assert _store.wait_for(('k',), 1.0,
                           time.monotonic() - 1) is False
    assert _store.stats['timeouts'] == 1
    assert _store.wait_for(('k',), 1.0,
                           time.monotonic() - 1) is False
    assert _store.stats['timeouts'] == 1  # counted once per chunk
    _store.publish(_item, {'a': 0.0, 'b': 2.0})
    assert _store.wait_for(('k',), 1.0) is True
    assert isinstance(_store.get(('k',)), tuple)
    assert len(_store.get(('k',))) == 1
    _store.note_loop_t(10.0)
    assert _store.passed((('k',), 0.0, 2.0, 1))
    try:
        import cv2
        import numpy as np
    except Exception:
        return  # CI before dependencies: mask checks run in regression
    frame = np.zeros((720, 1280, 3), np.uint8)
    frame[:] = (90, 120, 160)
    cv2.putText(frame, 'HELLO WORLD', (390, 640),
                cv2.FONT_HERSHEY_SIMPLEX, 1.4, (0, 0, 0), 8, cv2.LINE_AA)
    cv2.putText(frame, 'HELLO WORLD', (390, 640),
                cv2.FONT_HERSHEY_SIMPLEX, 1.4, (255, 255, 255), 3, cv2.LINE_AA)
    roi = frame[580:670, 360:920]
    mask = _text_glyph_mask(cv2, np, roi)
    assert mask is not None and 0.01 < float(np.mean(mask > 0)) <= INPAINT_MAX_MASK_COVERAGE
    fixed, used = inpaint_frame_boxes(
        frame.copy(), [(0, 2, .28, .80, .44, .13)], (1280, 720), {})
    assert used == 1
    # White glyph cores must be gone after reconstruction.
    assert float(np.mean(cv2.cvtColor(fixed[580:670, 360:920],
                                      cv2.COLOR_BGR2GRAY) > 222)) < 0.01
    # A solid block filling the box is not glyphs: mask rejected.
    block = np.full((90, 560, 3), (240, 240, 240), np.uint8)
    assert _text_glyph_mask(cv2, np, block) is None
    # Presence gate: outlined subtitle present, plain/patterned
    # background absent (over-merged intervals must not erase it).
    assert _subtitle_presence(cv2, np, roi)
    assert not _subtitle_presence(cv2, np, block)
    pattern = np.full((90, 560, 3), (235, 235, 230), np.uint8)
    for px in range(30, 560, 70):  # palm-tree-like dark motifs, no outline pair
        cv2.circle(pattern, (px, 45), 16, (40, 110, 70), -1)
    assert not _subtitle_presence(cv2, np, pattern)
    dark_text = np.full((90, 560, 3), (230, 230, 225), np.uint8)
    cv2.putText(dark_text, 'HELLO', (180, 60),
                cv2.FONT_HERSHEY_SIMPLEX, 1.4, (255, 255, 255), 8, cv2.LINE_AA)
    cv2.putText(dark_text, 'HELLO', (180, 60),
                cv2.FONT_HERSHEY_SIMPLEX, 1.4, (10, 10, 10), 3, cv2.LINE_AA)
    assert _subtitle_presence(cv2, np, dark_text)
    # White subtitle on bright background: white core merges with the
    # background, only the mid-grey outline is visible (Luis's video
    # 203s/232s/326s/363s shipped whole readable lines).  Presence must
    # still fire from the baseline-aligned grey outline components.
    bright_bg = np.full((90, 560, 3), 238, np.uint8)
    for i in range(8):
        gx = 40 + i * 62
        cv2.rectangle(bright_bg, (gx, 25), (gx + 40, 65), (125, 125, 125), 4)
        cv2.line(bright_bg, (gx + 6, 38), (gx + 34, 38), (125, 125, 125), 4)
        cv2.line(bright_bg, (gx + 20, 30), (gx + 20, 60), (125, 125, 125), 4)
        cv2.line(bright_bg, (gx + 8, 52), (gx + 32, 52), (125, 125, 125), 3)
    assert _subtitle_presence(cv2, np, bright_bg)
    # Regression (2026-12-21 render): white CJK-style glyphs with black
    # outline over a dark suit background.  The old white+black union
    # mask merged into the suit and was rejected, leaving text visible.
    suit = np.zeros((64, 620, 3), np.uint8); suit[:] = (38, 32, 28)
    for i in range(9):
        gx = 40 + i * 62
        cv2.rectangle(suit, (gx, 12), (gx + 40, 52), (0, 0, 0), 5)
        cv2.line(suit, (gx + 6, 20), (gx + 34, 20), (255, 255, 255), 5)
        cv2.line(suit, (gx + 20, 14), (gx + 20, 50), (255, 255, 255), 5)
        cv2.line(suit, (gx + 8, 38), (gx + 32, 38), (255, 255, 255), 4)
    smask = _text_glyph_mask(cv2, np, suit)
    assert smask is not None and float(np.mean(smask > 0)) <= INPAINT_MAX_MASK_COVERAGE
    fill = _text_glyph_mask(cv2, np, suit, fill_boxes=True)
    assert fill is not None and float(np.mean(fill > 0)) > float(np.mean(smask > 0))
    cleaned, used2 = inpaint_frame_boxes(
        suit.copy(), [(0, 2, 0.0, 0.0, 1.0, 1.0)], (620, 64), {},
        {'gate_frame': True}, t=1.0)
    assert used2 == 1
    assert _glyph_residual(cv2, np, cleaned) < _glyph_residual(cv2, np, suit)
    # Detail blend: outside-mask pixels preserved exactly, interior
    # texture restored (downscaled Telea flatness = bottom streak).
    _rng = np.random.default_rng(3)
    _tex = _rng.integers(0, 255, (60, 400, 3), dtype=np.uint8)
    _flat = cv2.GaussianBlur(_tex, (0, 0), 6)
    _m = np.zeros((60, 400), np.uint8); _m[15:45, 60:340] = 255
    _blended = _detail_blend(cv2, np, _tex, _flat, _m)
    assert np.array_equal(_blended[_m == 0], _tex[_m == 0])
    _lap = lambda a: float(np.abs(cv2.Laplacian(
        cv2.cvtColor(a, cv2.COLOR_BGR2GRAY).astype(np.float32),
        cv2.CV_32F, ksize=3))[_m > 0].mean())
    assert _lap(_blended) > _lap(_flat)
    # Naturalness denominator guard: a flat smudge blob inside the
    # mask must FAIL _cover_naturalness even though no glyph survives
    # (readability-only gate shipped exactly this), while the
    # textured reconstruction passes; unmeasurable masks return None
    # (excluded from denominator, never a free pass).
    _yy, _xx = np.mgrid[0:60, 0:400]
    _pat = np.stack([100 + 40 * np.sin(_xx / 6.0) + _yy,
                     110 + 35 * np.cos(_xx / 8.0),
                     90 + 30 * np.sin((_xx + _yy) / 7.0)], -1)
    _pat = np.clip(_pat, 0, 255).astype(np.uint8)
    _blob = _pat.copy(); _blob[_m > 0] = (110, 110, 110)
    _nat_flat = _cover_naturalness(cv2, np, _blob, _m)
    assert _nat_flat is not None and not _nat_flat[0], _nat_flat
    _nat_tex = _cover_naturalness(cv2, np, _pat, _m)
    assert _nat_tex is not None and _nat_tex[0], _nat_tex
    assert _cover_naturalness(cv2, np, _tex,
                              np.zeros((60, 400), np.uint8)) is None
    assert _cover_naturalness(cv2, np, _tex, None) is None
    # Detail-blend v46: a flat Telea interior over textured
    # surroundings must come back natural (mid-frequency texture
    # restore + seam harmonisation), outside-mask pixels exact,
    # and an over-textured interior over a smooth background must
    # be pulled down instead of sharpened further.
    _pat2 = np.clip(np.stack(
        [110 + 20 * np.sin(_xx / 6.0) + _yy * 0.3,
         115 + 20 * np.cos(_xx / 7.0),
         105 + 20 * np.sin((_xx + _yy) / 8.0)], -1), 0, 255).astype(np.uint8)
    _flat_in = _pat2.copy(); _flat_in[_m > 0] = (112, 112, 112)
    assert not _cover_naturalness(cv2, np, _flat_in, _m)[0]
    _restored = _detail_blend(cv2, np, _pat2, _flat_in, _m)
    assert np.array_equal(_restored[_m == 0], _pat2[_m == 0])
    _nat_restored = _cover_naturalness(cv2, np, _restored, _m)
    assert _nat_restored is not None and _nat_restored[0], _nat_restored
    _noisy_in = _pat2.copy()
    _noise = cv2.GaussianBlur(
        _rng.standard_normal((60, 400)).astype(np.float32), (0, 0), 1.0)
    _noise /= max(1e-6, float(_noise.std()))
    _noisy_in[_m > 0] = np.clip(
        _pat2[_m > 0].astype(np.float32)
        + 15 * _noise[_m > 0][:, None], 0, 255).astype(np.uint8)
    _tex_before = _cover_naturalness(cv2, np, _noisy_in, _m)[1]
    _calmed = _detail_blend(cv2, np, _pat2, _noisy_in, _m)
    assert np.array_equal(_calmed[_m == 0], _pat2[_m == 0])
    _nat_calmed = _cover_naturalness(cv2, np, _calmed, _m)
    assert _nat_calmed is not None \
        and _nat_calmed[1] < _tex_before, (_nat_calmed, _tex_before)
    # Dark fragment cleanup: small dark outline shards inside the
    # zone are re-inpainted, dark background outside stays exact.
    _shard = np.full((60, 400, 3), 200, np.uint8)
    for _gx in range(80, 340, 42):
        cv2.rectangle(_shard, (_gx, 22), (_gx + 18, 40), (20, 20, 20), 3)
    _shard_out = _fragment_cleanup(cv2, np, _shard, _m)
    assert _glyph_residual(cv2, np, _shard_out) \
        < _glyph_residual(cv2, np, _shard)
    # LaMa contract constants (download-on-demand, verified, local only).
    assert LAMA_MODEL_BYTES == 208044816 and len(LAMA_MODEL_SHA256) == 64
    assert _ocr_max_boxes(75) >= 64 and _ocr_max_boxes(300) >= 128
    # Cluster mask guards (2026-12-23 QA): a short line in a wide ROI
    # is presence-positive via strict aligned cluster, solid low
    # motifs are not, and a missing grid cell is inferred.
    short = np.zeros((90, 970, 3), np.uint8); short[:] = (30, 30, 30)
    for gx in (460, 502):
        cv2.rectangle(short, (gx, 26), (gx + 32, 63), (0, 0, 0), 5)
        cv2.line(short, (gx + 5, 36), (gx + 27, 36), (255, 255, 255), 5)
        cv2.line(short, (gx + 16, 28), (gx + 16, 61), (255, 255, 255), 5)
        cv2.line(short, (gx + 7, 52), (gx + 25, 52), (255, 255, 255), 4)
    assert _subtitle_presence(cv2, np, short)
    short_mask = _text_glyph_mask(cv2, np, short)
    assert short_mask is not None
    assert short_mask[:, 440:560].mean() > 20  # glyphs covered
    assert short_mask[:, :300].mean() == 0  # no background collateral
    shoes = np.full((90, 970, 3), (120, 120, 120), np.uint8)
    for gx in (300, 460):
        cv2.rectangle(shoes, (gx, 52), (gx + 44, 74), (245, 245, 245), -1)
    assert not _subtitle_presence(cv2, np, shoes)
    # Coloured/mid-luma text with OCR evidence: presence must not veto
    # glyphs the mask can cover (red/cyan/gray shipped 100% visible).
    for _col in ((0, 0, 255), (255, 255, 0), (140, 140, 140)):
        _cimg = np.full((90, 1000, 3), 120, np.uint8)
        cv2.putText(_cimg, 'HELLO WORLD TEST', (100, 62),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.6, _col, 5, cv2.LINE_AA)
        assert _subtitle_presence(cv2, np, _cimg, ocr_evidence=True), _col
    # Full-width detected line survives clustering (expansion clamp).
    def _fw(t):
        return [t, t + 1, .002, .82, .995, .045, ((t, t + 1),), .91, 'line']
    assert len(_cluster_ocr_detections([_fw(0), _fw(1)], 1, 2)) == 1
    # Mid-frame karaoke line at detector-only score is coverable.
    assert _sanitize_ocr_box((0, 1, .2, .45, .56, .05), score=.91,
                             pad=False) is not None
    _comps = [(40 + i * 42, 26, 34, 38, 420) for i in range(8) if i != 3]
    _cluster = _aligned_glyph_cluster(_comps, 90, 560)
    assert _cluster is not None
    _missing = _missing_glyph_cells(_cluster, 560)
    assert len(_missing) == 1 and 150 < _missing[0][0] < 190, _missing
    # Outline ghost: residual metric sees the aligned outline cluster
    # the strict seed residual misses, and drops after cover.
    _suit90 = np.zeros((90, 620, 3), np.uint8)
    _suit90[:] = (38, 32, 28); _suit90[13:77] = suit
    assert _outline_residual(cv2, np, _suit90) > 0.01
    _clean90 = np.zeros((90, 620, 3), np.uint8)
    _clean90[:] = (38, 32, 28); _clean90[13:77] = cleaned
    assert _outline_residual(cv2, np, _clean90) < \
        _outline_residual(cv2, np, _suit90)
    # Residual v47: background mass (tall solid robe/arm component in
    # the band zone, subtitle already gone) must not count as leftover
    # text, while real leftover glyphs and a reconstruction blob do.
    _mass = np.full((90, 620, 3), 90, np.uint8)
    cv2.rectangle(_mass, (480, 12), (540, 78), (245, 245, 245), -1)
    _zone = np.zeros((90, 620), np.uint8); _zone[20:75, 60:560] = 255
    assert _glyph_residual(cv2, np, _mass, zone=_zone, orig=_mass) < 0.012
    _left = _mass.copy()
    for _gx in range(120, 480, 62):
        cv2.rectangle(_left, (_gx, 26), (_gx + 40, 64), (0, 0, 0), 5)
        cv2.line(_left, (_gx + 6, 38), (_gx + 34, 38), (255, 255, 255), 5)
        cv2.line(_left, (_gx + 20, 28), (_gx + 20, 62), (255, 255, 255), 5)
    assert _glyph_residual(cv2, np, _left, zone=_zone, orig=_left) > 0.012
    _blob2 = _mass.copy()
    cv2.rectangle(_blob2, (300, 30), (340, 68), (250, 250, 250), -1)
    cv2.rectangle(_blob2, (306, 36), (334, 62), (235, 235, 235), -1)
    assert _glyph_residual(cv2, np, _blob2, zone=_zone,
                           orig=_mass) > 0.012 or \
        _glyph_residual(cv2, np, _left, zone=_zone, orig=_mass) > 0.012
    # Coloured glyphs (red/cyan, mid luma) must count as residual:
    # luma-only candidates read 0.0 on a readable coloured line.
    for _col in ((50, 50, 255), (255, 230, 0)):  # BGR red, cyan
        _cimg2 = np.full((90, 620, 3), 90, np.uint8)
        cv2.putText(_cimg2, 'COLOURED TEXT LINE', (60, 62),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.4, _col, 5, cv2.LINE_AA)
        assert _glyph_residual(cv2, np, _cimg2, zone=_zone,
                               orig=_cimg2) > 0.012, _col
    # Plate composite gate: clean plate ships, dirty plate falls
    # through to Telea; neither crashes (recompute-block regression).
    _pbox = (0, 4, 0.05, 0.15, 0.9, 0.7)
    _prect = _roi_rect(_pbox, (620, 90))
    _proi = _left[_prect[1]:_prect[3], _prect[0]:_prect[2]]
    _pmask = _text_glyph_mask(cv2, np, _proi)
    for _pclean in (cv2.GaussianBlur(_proi, (0, 0), 9), _proi.copy()):
        _pstate = {'gate_frame': True, 'lama_plates': {
            _plate_key(_pbox): [{'a': 0, 'b': 4, 'rect': _prect,
                                 'mask': _pmask, 'ref': _proi.copy(),
                                 'clean': _pclean}]}}
        _pout, _pused = inpaint_frame_boxes(
            _left.copy(), [_pbox], (620, 90), {}, _pstate, t=1.0)
        assert _pused == 1 and _pstate['quality']['checked'] >= 1
    # Tracked boxes are not re-merged into wider union boxes.
    _tracked = [
        [0, 3, .30, .86, .40, .09, [(0, 3)], {'track_id': 'ocr-1'}],
        [2, 5, .20, .86, .60, .09, [(2, 5)], {'track_id': 'ocr-2'}]]
    _prepared = _prepare_ocr_cover_boxes(_tracked)
    assert len(_prepared) == 2
    assert max(b[4] for b in _prepared) <= 0.61
    # Residual-class guards (2026-12-24 rerun: 157/172/175/257/275s).
    # 1. Single glyph vs wide dark clothing mass at ROI top: mask
    # must cover the glyph, not the mass (raw-area ranking bug).
    _single = np.full((90, 438, 3), 150, np.uint8)
    cv2.rectangle(_single, (73, 8), (144, 28), (20, 20, 20), -1)
    cv2.rectangle(_single, (201, 26), (239, 64), (0, 0, 0), 5)
    cv2.line(_single, (206, 38), (234, 38), (255, 255, 255), 5)
    cv2.line(_single, (220, 28), (220, 62), (255, 255, 255), 5)
    cv2.line(_single, (208, 52), (232, 52), (255, 255, 255), 4)
    _sm = _text_glyph_mask(cv2, np, _single)
    assert _sm is not None and _sm[26:64, 201:239].mean() > 60, \
        'single glyph not masked'
    assert _sm[8:28, 73:144].mean() < 60, 'clothing mass masked'
    # 2. LaMa letterbox padding must not reflect-tile the subtitle
    # into the 512x512 input (model reconstructed text from copies).
    _prep = _lama_prepare(cv2, np, _single, _sm)
    assert _prep is not None
    _oy = _prep['oy']
    if _oy > 2:
        assert np.array_equal(_prep['image'][0], _prep['image'][_oy]), \
            'LaMa pad is not replicate'
    # 3. Reuse must not survive a mask refresh: line moves right and
    # lengthens; the refresh frame must inpaint the new glyphs, not
    # composite the previous fixed ROI inside the new mask.
    def _line_frame(x0, n):
        _f = np.full((576, 1024, 3), 40, np.uint8)
        for _i in range(n):
            _gx = x0 + _i * 52
            cv2.rectangle(_f, (_gx, 512), (_gx + 40, 552), (0, 0, 0), 5)
            cv2.line(_f, (_gx + 5, 524), (_gx + 35, 524),
                     (255, 255, 255), 5)
            cv2.line(_f, (_gx + 20, 514), (_gx + 20, 550),
                     (255, 255, 255), 5)
            cv2.line(_f, (_gx + 8, 540), (_gx + 32, 540),
                     (255, 255, 255), 4)
        return _f
    _box = [(0, 10, .30, .86, .40, .13, ((0, 10),))]
    _state = {'gate_frame': False}
    inpaint_frame_boxes(_line_frame(420, 3), _box, (1024, 576), {},
                        _state, t=1.0)
    inpaint_frame_boxes(_line_frame(420, 3), _box, (1024, 576), {},
                        _state, t=1.04)
    _moved, _used3 = inpaint_frame_boxes(
        _line_frame(470, 5), _box, (1024, 576), {}, _state, t=1.64)
    assert _used3 == 1
    _white = float(np.mean(cv2.cvtColor(
        _moved[500:565, 460:740], cv2.COLOR_BGR2GRAY) > 222))
    assert _white < 0.01, f'refresh frame kept glyph cores {_white}'
    # 4. Fragment cleanup removes a bottom-stroke sliver larger than
    # the old 80px cap, inside the segment zone.
    _frag = np.full((90, 272, 3), 30, np.uint8)
    cv2.rectangle(_frag, (60, 54), (88, 64), (225, 225, 225), -1)
    _zone = np.zeros((90, 272), np.uint8); _zone[20:70, 40:220] = 255
    _frag_fixed = _fragment_cleanup(cv2, np, _frag, _zone)
    assert float(np.mean(cv2.cvtColor(
        _frag_fixed, cv2.COLOR_BGR2GRAY) > 200)) < 0.002



def _ocr_sample_interval(duration_seconds):
    """Adaptive sampling: short videos do not need one OCR frame/second."""
    dur = max(1.0, float(duration_seconds or 1.0))
    if dur <= 300:
        return 0.8
    if dur <= 900:
        # 383s real video: 1.25s sampling left whole lines uncovered
        # (frame at 5s and 240s still showed the original subtitle).
        # With the det max-960 engine + learned-zone crop (~0.10s/
        # frame) 0.8s sampling fits the detect deadline again.
        return 0.8
    return min(1.25, max(0.8, dur / 720.0))


def _shared_cache_dir():
    local = os.environ.get('LOCALAPPDATA')
    base = Path(local) / 'VideoDubTool' if local else Path.home() / '.cache' / 'video-dub-tool'
    path = base / 'cache' / 'inpaint'
    try:
        path.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return path


_FINGERPRINT_CACHE = {}


def _content_fingerprint(path):
    # Full streaming hash: sampled head/mid/tail collided for two files
    # differing outside the samples, reusing another video's OCR/inpaint
    # cache. Hashing is seconds vs minutes of OCR/render.  The same
    # source is hashed for the transcript, OCR and inpaint caches in
    # one job (jobs._source_fingerprint delegates here), so memoize
    # per (path, size, mtime): identical digest, one read of a file
    # that can be hundreds of MB.
    try:
        stat = Path(path).stat()
        key = (str(Path(path).resolve()), stat.st_size, stat.st_mtime_ns)
    except Exception:
        key = None
    if key is not None and key in _FINGERPRINT_CACHE:
        return _FINGERPRINT_CACHE[key]
    try:
        digest = hashlib.sha256()
        with open(path, 'rb') as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b''):
                digest.update(chunk)
        result = digest.hexdigest()
    except Exception:
        return str(path)
    if key is not None:
        if len(_FINGERPRINT_CACHE) > 16:
            _FINGERPRINT_CACHE.clear()
        _FINGERPRINT_CACHE[key] = result
    return result


def _ocr_cache_key(job_dir, source_name, o):
    # Content fingerprint (not name/mtime) so reruns and duplicate jobs
    # reuse OCR instead of rescanning for minutes.
    fingerprint = _content_fingerprint(Path(job_dir) / source_name)
    relevant = {k: o.get(k) for k in (
        'cover_sensitivity', 'cover_padding',
        'ocr_include_regions', 'ocr_exclude_regions')}
    return hashlib.sha256(json.dumps(
        {'source': fingerprint, 'options': relevant, 'version': 'ocr-cache-v20-otherzone-rescan-senscap'},
        sort_keys=True).encode('utf-8')).hexdigest()


def ocr_segments_cached(job_dir, source_name, options=None, log=None, deadline=None):
    """OCR boxes with a per-job cache; safe to run in a background thread."""
    o = normalize_render_options(options)
    cache = Path(job_dir) / 'ocr-cache.json'
    key = _ocr_cache_key(job_dir, source_name, o)
    try:
        data = json.loads(cache.read_text('utf-8'))
        if data.get('key') == key and isinstance(data.get('boxes'), list):
            if log:
                log(f"Dùng lại {len(data['boxes'])} vùng che OCR đã quét trước đó.")
            return [tuple(box) for box in data['boxes']]
    except Exception:
        pass
    boxes = _ocr_segments(job_dir, source_name, o, log=log, deadline=deadline)
    if deadline is not None and time.monotonic() > deadline:
        # Deadline-truncated detection must not poison the cache: a retry
        # would reuse early-only boxes and never cover the rest.
        if log:
            log('OCR chạm hạn chót nên không lưu cache vùng che lần này.')
        return boxes
    if boxes:
        try:
            tmp = cache.with_suffix('.tmp')
            tmp.write_text(json.dumps({'key': key, 'boxes': boxes}), encoding='utf-8')
            tmp.replace(cache)
        except Exception:
            pass
    return boxes



OCR_PROBE_INTERVAL = 0.4


def _select_ocr_sample_frames(frames, probe_interval, base_interval, duration, max_frames=None):
    """Base samples + extra frames where the caption zones change.

    Short dialogue lines (<1s) fall between fixed samples.  Cheap zone
    signatures (top/bottom strips, tiny grayscale) detect subtitle
    appearance/disappearance/change; the frame right after a change is
    added for OCR.  Returns (selected_frames, times).
    """
    total = len(frames or [])
    if not total:
        return [], []
    step = max(1, round(float(base_interval) / float(probe_interval)))
    selected = set(range(0, total, step))
    selected.add(total - 1)
    try:
        from PIL import Image
        import numpy as np
        sigs = []
        for frame in frames:
            with Image.open(frame) as image:
                # draft() lets the JPEG decoder return a reduced image
                # directly instead of decoding 960px to shrink to 96.
                try:
                    image.draft('L', (192, 192))
                except Exception:
                    pass
                gray = image.convert('L').resize((96, 96))
            arr = np.asarray(gray, dtype=np.float32)
            # Caption zones only: top 25% + bottom 42% (bilingual lines
            # sit above the main line, ~0.62-0.95 of frame height).
            sigs.append(np.concatenate([arr[:24].ravel(), arr[56:].ravel()]))
        diffs = [0.0] + [float(np.mean(np.abs(sigs[i] - sigs[i - 1])))
                         for i in range(1, total)]
        positive = sorted(d for d in diffs if d > 0)
        median = positive[len(positive) // 2] if positive else 0.0
        threshold = max(0.7, median * 1.8)
        cap = max_frames or int(float(duration or total * probe_interval) / 0.5) + 16
        candidates = sorted((i for i in range(1, total)
                             if diffs[i] >= threshold),
                            key=lambda i: -diffs[i])
        for i in candidates:
            if len(selected) >= cap:
                break
            if any(abs(i - j) <= 0 for j in selected):
                continue
            selected.add(i)
    except Exception:
        pass  # base sampling still applies
    idx = sorted(selected)
    return [frames[i] for i in idx], [round(i * float(probe_interval), 3)
                                      for i in idx]


def _ocr_segments(job_dir, source_name, o, log=None, deadline=None):
    """Detect persistent text lines; return timed, sanitized OCR boxes."""
    import glob, os, shutil
    from concurrent.futures import ThreadPoolExecutor
    try:
        from rapidocr_onnxruntime import RapidOCR  # noqa: F401
        from PIL import Image  # noqa: F401
    except Exception as exc:
        # Cover was requested: OCR unavailable must fail the job, never
        # look like "no text found" and export with original text visible.
        raise QualityGateError(
            f'OCR che text gốc không khởi động được ({type(exc).__name__}); '
            'không xuất video còn chữ gốc. Bấm Thử lại.') from exc
    work = Path(job_dir) / 'ocr_frames'
    shutil.rmtree(work, ignore_errors=True); work.mkdir(exist_ok=True)
    try:
        dur = max(1.0, duration(Path(job_dir) / source_name))
        interval = _ocr_sample_interval(dur)
        # Scene-cut decoding overlaps frame extraction/OCR instead of adding
        # a second full sequential pass at the end.
        with ThreadPoolExecutor(max_workers=1) as pool:
            # Scene cuts are best-effort clustering help, but their
            # ffmpeg decode had a 600s timeout and result() waited
            # unbounded after detection: a slow cut scan could eat
            # the whole inpaint reserve (or blow the background
            # deadline) after OCR itself finished in budget.  Bound
            # it by the detect deadline; on expiry _scene_cut_times
            # returns () and clustering proceeds without cuts, the
            # existing degraded path.  Unchanged when cuts finish
            # inside the window (12s vs 161s detect, 90s slice).
            _cuts_timeout = (max(5.0, deadline - time.monotonic())
                             if deadline is not None else 600)
            cuts_future = pool.submit(_scene_cut_times, job_dir,
                                      source_name, timeout=_cuts_timeout)
            # Frame extraction previously ignored the OCR deadline (and
            # had no timeout): bound it by the remaining detect budget.
            _extract_timeout = (max(10.0, deadline - time.monotonic())
                                if deadline is not None
                                else max(180.0, dur * 2))
            # Fit inside 960x960 (detector max side): scale=960:-2
            # turned a 720x1280 vertical video into 960x1707 probe
            # frames -- 3.2x the pixels for the detector to throw
            # away, ~0.8s/frame OCR on a 24s synth.  Landscape dims
            # are unchanged (1024x576 -> 960x540).
            run(['ffmpeg', '-y', '-v', 'error', '-threads',
                 str(_thread_alloc()['decode']), '-i', source_name,
                 '-map', _video_stream_map(Path(job_dir) / source_name),
                 '-vf', f'fps=1/{OCR_PROBE_INTERVAL:.3f},scale=960:960:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1',
                 '-q:v', '4', str(work / '%05d.jpg')], cwd=job_dir,
                timeout=_extract_timeout)
            probe_frames = sorted(glob.glob(str(work / '*.jpg')))
            frames, times = _select_ocr_sample_frames(
                probe_frames, OCR_PROBE_INTERVAL, interval, dur)
            raw = _detect_ocr_raw(frames, interval, dur, o, log=log,
                                  deadline=deadline, times=times)
            cuts = cuts_future.result()
        boxes = _cluster_ocr_detections(raw, interval, dur, max_boxes=_ocr_max_boxes(dur),
                                        scene_cuts=cuts, options=o)
        if log:
            log(f'OCR: {len(frames)} khung mẫu, {len(raw)} phát hiện thô, '
                f'{len(boxes)} vùng chữ sau theo dõi, {len(cuts)} cảnh.')
        return boxes
    except QualityGateError:
        raise
    except Exception as exc:
        # Same fail-closed rule: an OCR crash is not "zero text boxes".
        # Deadline-truncated detection still returns partial boxes from
        # _detect_ocr_raw; only hard failures land here.
        if log:
            log(f'OCR lỗi: {type(exc).__name__}: {exc}')
        raise QualityGateError(
            f'Quét OCR che text gốc thất bại ({type(exc).__name__}); '
            'không xuất video còn chữ gốc. Bấm Thử lại.') from exc
    finally:
        shutil.rmtree(work, ignore_errors=True)

# ---------- OCR Auto Scan & Smart Cover (modular pipeline) ----------
# Stages shown to the user, in order. The scan never blurs a broad
# "likely text" region: masks come only from sanitized, temporally
# clustered text-line boxes (same validation as render), and preview
# thumbnails are real sampled frames with that exact blur applied.
OCR_SCAN_STAGES = (
    ('initializing', 'Initializing'),
    ('extracting', 'Extracting Frames'),
    ('detecting', 'Detecting Text'),
    ('validating', 'Validating Regions'),
    ('tracking', 'Tracking Text'),
    ('masks', 'Generating Masks'),
    ('generating_preview', 'Generating Preview'),
    ('preview_ready', 'Preview Ready'),
)


class OcrScanTimeout(TimeoutError):
    """Scan exceeded its deadline; UI offers rescan/retry."""


def _scan_deadline_check(deadline):
    if deadline is not None and time.monotonic() > deadline:
        raise OcrScanTimeout('Quét OCR quá thời gian cho phép. Hãy bấm Quét lại; video dài có thể cần vài phút.')


def probe_video_metadata(path):
    """Video Ingestion metadata: size, fps, duration, aspect, rotation.

    Measured on the largest real video stream (probe_media), not
    v:0: a small first stream sized OCR/inpaint budgets and geometry
    for the wrong picture while render exported the large stream.
    Width/height are display-oriented (rotation already applied).
    """
    info = probe_media(path)
    w = int(info.get('display_width') or info.get('width') or 0)
    h = int(info.get('display_height') or info.get('height') or 0)
    dur = float(info.get('duration') or 0)
    if dur <= 0:
        dur = duration(path)
    return {'width': w, 'height': h, 'fps': float(info.get('fps') or 0),
            'duration': round(dur, 3),
            'aspect_ratio': round(w / h, 4) if h else 0,
            'rotation': int(info.get('rotation') or 0),
            'codec': info.get('vcodec') or ''}


def _ocr_worker_count():
    try:
        forced = int(os.environ.get('VDT_OCR_WORKERS') or 0)
    except ValueError:
        forced = 0
    budget = _cpu_budget()
    if forced:
        # An explicit override still may not oversubscribe a small
        # quota: 4 engines on 1.5 CPUs starve ASR and each other.
        cap = 4 if budget >= 8 else max(1, int(budget // 2))
        return max(1, min(cap, forced))
    # Two detector engines on many-core laptops (i7-11800H: 16 threads);
    # one elsewhere so ASR/TTS keep CPU headroom on small machines.
    return _thread_alloc()['ocr_workers']


def _detect_ocr_raw(frames, interval, dur, o, log=None, progress=None, deadline=None,
                    cancel_event=None, times=None):
    """Local detector-only RapidOCR; no frame leaves the machine.

    Frames are independent, so many-core machines run two engines with
    capped intra-op threads. Results keep frame order. Zone passes are
    learned: once several frames show confident lines only at the bottom
    (or only at the top), the other zone pass is skipped for the rest.
    """
    from concurrent.futures import ThreadPoolExecutor
    total = max(1, len(frames))
    workers = min(_ocr_worker_count(), total)
    engines = [_make_ocr_engine(_thread_alloc()['ocr_intra'])
               for _ in range(workers)]
    # Learn caption zone from the first frames sequentially (cheap: zone
    # passes only run when full-frame found nothing confident anyway).
    probe = min(total, 8)
    raw_by_index = {}
    zone_hits = {'top': 0, 'bottom': 0}
    _incomplete = [0]  # frames never scanned (deadline) / engine errors
    _frame_errors = [0]
    for i in range(probe):
        if cancel_event is not None and cancel_event.is_set():
            raise OcrScanTimeout('Quét OCR đã bị hủy.')
        if deadline is not None and time.monotonic() > deadline:
            _incomplete[0] += probe - i  # pool below counts the rest
            break
        t0 = float(times[i]) if times and i < len(times) else i * interval
        try:
            dets = _rapidocr_detect_frame(
                engines[0], frames[i], sensitivity=o['cover_sensitivity'],
                t0=t0, t1=min(dur, t0 + max(0.9, interval)),
                # Zone passes on the probe cost ~2x the full-frame
                # pass and bought nothing: zone learning reads the
                # full-frame detections (identical probe hits with
                # and without zone passes on Luis's video, 90s slice
                # 2026-12-24), and the steady state below re-learns
                # the zone from full scans when the probe is blind.
                zones=())
        except OcrScanTimeout:
            raise
        except Exception:
            dets = []
            _frame_errors[0] += 1
        raw_by_index[i] = dets
        for d in dets:
            if d[3] < 0.28:
                zone_hits['top'] += 1
            elif d[3] > 0.58:
                zone_hits['bottom'] += 1
        if progress:
            progress((i + 1) / total)
    zones = ('top', 'bottom')
    if zone_hits['bottom'] >= 3 and zone_hits['top'] == 0:
        zones = ('bottom',)
    elif zone_hits['top'] >= 3 and zone_hits['bottom'] == 0:
        zones = ('top',)
    if log and zones != ('top', 'bottom'):
        log(f'OCR: chữ gốc nằm ở vùng {zones[0]}, bỏ lượt quét vùng còn lại để tăng tốc.')
    # The probe covers only the first ~6s: a video whose first lines
    # start later (Luis's 90s slice: 0 probe detections, then 77
    # bottom vs 2 top over the full scan) never learned its zone and
    # paid full-frame + both zone passes (~1.14s/frame contended VM)
    # instead of the caption crop (~0.18s/frame) for every frame --
    # OCR alone blew the detect deadline and failed the job.  Keep
    # counting zone hits as frames complete and switch the remaining
    # frames to the same crop-only steady state the probe path uses
    # (periodic full scans still catch a zone change / top title).
    _zones_box = [zones]
    _zone_lock = threading.Lock()
    _learned_logged = [len(zones) == 1]
    # Zone lock-in guard: once a single zone is learned, crop-only
    # frames cannot see text that later appears in the other zone or
    # mid-frame (top title cards after bottom captions, bilingual
    # second line). Evidence comes from every full-frame scan --
    # probe, pre-learn frames and periodic full scans. The previous
    # guard kept only a boolean, set from probe/periodic frames or
    # any opposite-zone hit, and rescanned EVERY crop frame: one
    # isolated false top hit on a bottom-caption video rescanned
    # ~all frames full+both-zones (blowing the detect deadline and
    # eating the inpaint reserve), while a mid-frame line first seen
    # on a pre-learn frame (probe-blind video) set no evidence at
    # all -- zone_hits counts only y<0.28 as top -- so its crop-era
    # samples shipped uncovered and were cached as complete.
    # Record evidence indices per learned zone instead and rescan
    # only crop frames near evidence, chaining outward while the
    # rescanned edge still shows outside text (a continuous title
    # card chains across its whole span; an isolated hit stops).
    _crop_indices = []
    _outside_idx = {'bottom': set(), 'top': set()}
    def _note_evidence(i, dets):
        for d in dets or []:
            cy = float(d[3]) + float(d[5]) / 2
            if cy < 0.58:
                _outside_idx['bottom'].add(i)
            if cy >= 0.28:
                _outside_idx['top'].add(i)
    for _i, _dets in raw_by_index.items():
        _note_evidence(_i, _dets)

    def _note_zone_hits(dets):
        with _zone_lock:
            for d in dets:
                if d[3] < 0.28:
                    zone_hits['top'] += 1
                elif d[3] > 0.58:
                    zone_hits['bottom'] += 1
            if len(_zones_box[0]) != 1:
                for zone, other in (('bottom', 'top'), ('top', 'bottom')):
                    hits, others = zone_hits[zone], zone_hits[other]
                    if hits >= 8 and others <= max(1, hits // 8):
                        _zones_box[0] = (zone,)
                        break
            learned = _zones_box[0]
            announce = (len(learned) == 1 and not _learned_logged[0])
            if announce:
                _learned_logged[0] = True
        if announce and log:
            log(f'OCR: chữ gốc nằm ở vùng {learned[0]} (học giữa chừng '
                f'{zone_hits["bottom"]} dưới/{zone_hits["top"]} trên), '
                'chuyển sang quét crop vùng chữ để tăng tốc.')

    def detect(i):
        if cancel_event is not None and cancel_event.is_set():
            raise OcrScanTimeout('Quét OCR đã bị hủy.')
        if deadline is not None and time.monotonic() > deadline:
            _incomplete[0] += 1
            return i, []  # counted below: partial scan must not complete
        t0 = float(times[i]) if times and i < len(times) else i * interval
        zones = _zones_box[0]
        use_zones = zones
        if deadline is not None:
            remaining = deadline - time.monotonic()
            # Cover every frame full-frame rather than zone passes on
            # early frames and nothing at the end.
            # Measured on a real 383s video (2026-12-22): with the
            # det max-960 engine, full-frame ~0.30s and caption crop
            # ~0.10s on the weak VM (before: 0.55s and 1.5-5s, which
            # ate the deadline and left whole minutes uncovered).
            # Project at 0.55s/frame so zone passes only run when
            # every remaining frame still fits before the deadline.
            if remaining < max(5.0, (total - len(raw_by_index)) * 0.55
                               / max(1, workers)):
                use_zones = ()
        # Single learned caption zone: crop-only per frame (exact
        # boxes, ~3x faster).  Every 12th frame still full-scans so
        # a zone change / top title / mid-frame line is detected and
        # triggers the crop-frame rescan below; at 24 the evidence
        # frame could be ~19s from the text it proved existed, and
        # the crop frames in between were never revisited.
        crop_only = zones[0] if len(zones) == 1 and i % 12 else None
        if crop_only is None and len(zones) == 1:
            # Periodic full scan exists to catch a zone change; also
            # running the learned-zone crop on the same frame only
            # duplicates detections neighbouring crop frames provide.
            use_zones = ()
        try:
            dets = _rapidocr_detect_frame(
                engines[i % workers], frames[i],
                sensitivity=o['cover_sensitivity'],
                t0=t0, t1=min(dur, t0 + max(0.9, interval)),
                zones=use_zones, crop_only=crop_only)
        except OcrScanTimeout:
            raise
        except Exception:
            _frame_errors[0] += 1
            return i, []
        _note_zone_hits(dets)
        with _zone_lock:
            if crop_only:
                _crop_indices.append(i)
            else:
                _note_evidence(i, dets)
        return i, dets

    if probe < total:
        done = probe
        # Bit-reversal (van der Corput) order: any prefix of the scan
        # is spread uniformly over the whole timeline, so a deadline
        # cut leaves small even gaps instead of the periodic 20s holes
        # the old strided order left on the real 383s video.
        order = list(range(probe, total))
        span = max(1, total - probe)
        bits = max(1, span.bit_length())
        order.sort(key=lambda i: int(format(i - probe, f'0{bits}b')[::-1], 2))
        with ThreadPoolExecutor(max_workers=workers,
                                thread_name_prefix='vdt-ocr-det') as pool:
            for i, dets in pool.map(detect, order):
                raw_by_index[i] = dets
                done += 1
                if progress:
                    progress(done / total)
    _evidence = (_outside_idx[_zones_box[0][0]]
                 if len(_zones_box[0]) == 1 else set())
    if _evidence and _crop_indices and not _incomplete[0]:
        # Text exists outside the learned zone: crop-only frames near
        # the evidence may have missed whole lines there. Rescan
        # those frames full-frame + both zone passes and merge,
        # chaining: outside text found on a rescanned frame extends
        # the window around it, so a continuous outside line is
        # followed to its end while an isolated hit rescans only
        # its neighbourhood. Deadline/error accounting is the same
        # fail-closed path as the main scan.
        _crop_set = set(_crop_indices)
        _rescanned = set()
        def _targets(evidence):
            return sorted(i for i in _crop_set - _rescanned
                          if any(abs(i - e) <= 4 for e in evidence))
        def _rescan(i):
            if cancel_event is not None and cancel_event.is_set():
                raise OcrScanTimeout('Quét OCR đã bị hủy.')
            if deadline is not None and time.monotonic() > deadline:
                _incomplete[0] += 1
                return i, []
            t0 = float(times[i]) if times and i < len(times) else i * interval
            try:
                # Full frame + OTHER zone only: the learned zone was
                # already crop-scanned on this frame, and re-running
                # its 960px zone pass cost ~0.32s/frame (full+both
                # 1.03s vs full+other 0.71s, identical detections on
                # 40 real frames 2026-12-24) -- ~21s on Luis's 383s
                # video's 65 rescans, straight out of the inpaint
                # reserve. Mid-frame text is caught by the full pass.
                _other = 'top' if _zones_box[0][0] == 'bottom' else 'bottom'
                dets = _rapidocr_detect_frame(
                    engines[i % workers], frames[i],
                    sensitivity=o['cover_sensitivity'],
                    t0=t0, t1=min(dur, t0 + max(0.9, interval)),
                    zones=(_other,), crop_only=None)
            except OcrScanTimeout:
                raise
            except Exception:
                _frame_errors[0] += 1
                return i, []
            return i, dets
        _frontier = set(_evidence)
        while True:
            _batch = _targets(_frontier)
            if not _batch:
                break
            _rescanned.update(_batch)
            _frontier = set()
            with ThreadPoolExecutor(
                    max_workers=workers,
                    thread_name_prefix='vdt-ocr-rescan') as pool:
                for i, dets in pool.map(_rescan, _batch):
                    if dets:
                        raw_by_index[i] = _dedupe_detections(
                            list(raw_by_index.get(i) or []) + list(dets))
                        _before = len(_outside_idx[_zones_box[0][0]])
                        _note_evidence(i, dets)
                        if len(_outside_idx[_zones_box[0][0]]) > _before:
                            _frontier.add(i)
            if _incomplete[0]:
                break
        if log and _rescanned:
            log(f'OCR: phát hiện chữ ngoài vùng đã học '
                f'({_zones_box[0][0]}); quét lại {len(_rescanned)}/'
                f'{len(_crop_set)} khung crop quanh vị trí có chữ '
                'ngoài vùng bằng quét toàn khung để không sót chữ.')
    # Fail closed on a partial scan: deadline-truncated detection used
    # to return early-only boxes, inpaint covered those, and the job
    # completed with original text still visible on unscanned frames.
    # A few engine-error frames are tolerated (neighbouring samples
    # cover the line); a systematically failing engine is not "no text".
    if _incomplete[0]:
        raise OcrScanTimeout(
            f'Quét OCR chạm hạn chót, còn {_incomplete[0]}/{total} khung '
            'chưa quét; không xuất video che text một phần. '
            'Bấm Thử lại để quét lại che text.')
    if _frame_errors[0] > max(2, total // 10):
        raise OcrScanTimeout(
            f'OCR lỗi ở {_frame_errors[0]}/{total} khung mẫu; '
            'không coi như không có chữ gốc. Bấm Thử lại.')
    raw = []
    for i in range(total):
        raw.extend(raw_by_index.get(i) or [])
    return raw


def _active_ocr_boxes(boxes, t, tolerance=0.0):
    """Tracked masks active at time t (temporal consistency intervals)."""
    return [b for b in (boxes or [])
            if any(a - tolerance <= t <= z + tolerance
                   for a, z in _box_intervals(b))]


def _serialize_ocr_boxes(boxes):
    out = []
    for b in boxes or []:
        metadata = _ocr_box_metadata(b)
        item = {'x': round(float(b[2]), 4), 'y': round(float(b[3]), 4),
                'w': round(float(b[4]), 4), 'h': round(float(b[5]), 4),
                'intervals': [[round(a, 3), round(z, 3)]
                              for a, z in _box_intervals(b)],
                'track_id': metadata.get('track_id'),
                'state': metadata.get('state', 'confirmed'),
                'category': metadata.get('category', 'uncertain'),
                'eligible': bool(metadata.get('eligible', True)),
                'review': bool(metadata.get('review')),
                'observations': int(metadata.get('observations') or 0),
                'source_regions': list(metadata.get('source_regions') or []),
                'scene_id': metadata.get('scene_id'),
                'polygon': metadata.get('polygon'),
                # None means detector-only: no calibrated confidence.
                'score': (round(float(metadata['score']), 4)
                          if metadata.get('score_calibrated') else None)}
        out.append(item)
    return out


def _validate_ocr_scan_boxes(boxes):
    """Validation: no broad band, capped simultaneous blur area."""
    boxes = list(boxes or [])
    broad = [b for b in boxes if b[4] > OCR_MAX_WIDTH
             or (b[5] > 0.13 and not _is_tall_caption_box(b[2], b[3], b[4], b[5]))
             or (b[4] * b[5] > OCR_MAX_AREA
                 and not _is_tall_caption_box(b[2], b[3], b[4], b[5]))]
    quality = ocr_cover_quality(boxes)
    return {'ok': not broad and quality['max_area'] <= OCR_MAX_SIMULTANEOUS_AREA + 1e-9,
            'box_count': len(boxes), 'broad_boxes': len(broad),
            'max_width': quality['max_width'], 'max_area': quality['max_area'],
            'warnings': quality['warnings']}


def _select_representative_frames(candidates, max_frames=4):
    """Pick real frames spread over time, preferring frames with text."""
    cands = sorted(candidates or [], key=lambda c: c['t'])
    if not cands:
        return []
    with_text = [c for c in cands if c.get('box_count')]
    pool = with_text or cands
    if len(pool) <= max_frames:
        return pool
    picks, seen = [], set()
    for k in range(max_frames):
        idx = round(k * (len(pool) - 1) / max(1, max_frames - 1))
        if idx not in seen:
            seen.add(idx); picks.append(pool[idx])
    return picks


def _scan_preview_thumbnails(frame, boxes, o, out_before, out_after):
    """Before/After from one real sampled frame, exact inpaint cover."""
    from PIL import Image
    with Image.open(frame) as image:
        size = image.size
    before = subprocess.run(
        ['ffmpeg', '-y', '-v', 'error', '-i', str(frame),
         '-vf', 'scale=480:-2', '-frames:v', '1', '-q:v', '4', str(out_before)],
        capture_output=True, timeout=60, **hidden_subprocess_kwargs())
    if before.returncode or not Path(out_before).is_file():
        raise RuntimeError('Không tạo được thumbnail gốc từ khung đã quét.')
    if boxes:
        # Preview shows the real shipped cover: glyph inpaint first,
        # feathered blur only when inpainting is unavailable/rejected.
        try:
            import cv2
            image = cv2.imread(str(frame))
            if image is None:
                raise RuntimeError('unreadable frame')
            expanded = [_expand_ocr_line_box(b, o.get('cover_padding', 100))
                        for b in boxes]
            state = {}
            fixed, used = inpaint_frame_boxes(image, expanded, size, o, state)
            if not used:
                raise RuntimeError('no glyph mask')
            scale = 480 / size[0]
            thumb = cv2.resize(fixed, (480, max(2, round(size[1] * scale))))
            if cv2.imwrite(str(out_after), thumb):
                q = state.get('quality') or {}
                return {'backend': 'telea', 'preview_fallback': False,
                        'backend_counts': {k: int(q.get(k) or 0) for k in
                                           ('telea_glyph', 'telea_fill', 'blurred')},
                        'mask_coverage': round(q.get('mask_coverage_total', 0) /
                                               max(1, q.get('mask_count', 0)), 4)}
            raise RuntimeError('preview write failed')
        except Exception:
            pass
        # No blur-band preview: if inpainting cannot run, After = Before
        # so the preview never promises a cover the render will not do.
        graph = '[0:v]scale=480:-2[vout]'
    else:
        graph = '[0:v]scale=480:-2[vout]'
    after = subprocess.run(
        ['ffmpeg', '-y', '-v', 'error', '-i', str(frame),
         '-filter_complex', graph, '-map', '[vout]',
         '-frames:v', '1', '-q:v', '4', str(out_after)],
        capture_output=True, timeout=60, **hidden_subprocess_kwargs())
    if after.returncode or not Path(out_after).is_file():
        # Preview must not fake the result: surface the failure.
        raise RuntimeError('Không tạo được thumbnail Smart Cover từ khung đã quét.')
    return {'backend': 'none', 'preview_fallback': bool(boxes),
            'backend_counts': {}, 'mask_coverage': 0.0}


def ocr_scan_video(source, work_dir, options=None, progress=None, timeout=None,
                   cancel_event=None):
    """Full Auto Scan: ingest -> extract -> detect -> masks -> preview.

    progress(stage_id, percent, message) is called per stage; percent is
    overall 0-100. Returns metadata, tracked boxes, validation and real
    Before/After preview file names inside work_dir/previews.
    """
    import glob, shutil
    source, work = Path(source), Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)
    o = normalize_render_options({**(options or {}), 'cover_mode': 'ocr_bbox'})
    def emit(stage, pct, message):
        if progress:
            progress(stage, max(0, min(100, round(pct))), message)
    scan_started = time.monotonic()
    timings = {}
    emit('initializing', 2, 'Đang đọc thông tin video…')
    meta = probe_video_metadata(source)
    dur = max(0.1, float(meta['duration']))
    if timeout is None:
        timeout = max(180.0, min(1800.0, dur * 2 + 180))
    deadline = time.monotonic() + max(30.0, min(3600.0, float(timeout)))
    _scan_deadline_check(deadline)
    # Same sampling as render (preview must predict render), capped at
    # ~360 frames so a long scan stays bounded; never sparser than render
    # for the 1-5 minute target range.
    interval = _ocr_sample_interval(dur)
    frames_dir = work / 'frames'
    shutil.rmtree(frames_dir, ignore_errors=True); frames_dir.mkdir()
    emit('extracting', 8, 'Đang trích khung hình mẫu…')
    remaining = max(10.0, deadline - time.monotonic())
    try:
        proc = subprocess.run(
            ['ffmpeg', '-y', '-v', 'error', '-i', str(source),
             '-map', _video_stream_map(source),
             '-vf', f'fps=1/{OCR_PROBE_INTERVAL:.3f},scale=960:960:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1',
             '-q:v', '4', str(frames_dir / '%05d.jpg')],
            capture_output=True, timeout=remaining, **hidden_subprocess_kwargs())
    except subprocess.TimeoutExpired:
        raise OcrScanTimeout('Trích khung hình quá thời gian cho phép. Hãy bấm Quét lại.')
    if proc.returncode:
        raise RuntimeError('Không trích được khung hình từ video này. Hãy thử file khác.')
    probe_frames = sorted(glob.glob(str(frames_dir / '*.jpg')))
    frames, frame_times = _select_ocr_sample_frames(
        probe_frames, OCR_PROBE_INTERVAL, interval, dur, max_frames=720)
    if not frames:
        raise RuntimeError('Video không có khung hình để quét OCR.')
    timings['extracting'] = round(time.monotonic() - scan_started, 3)
    detect_started = time.monotonic()
    emit('detecting', 15, f'Đang dò chữ trên {len(frames)} khung mẫu…')
    raw = _detect_ocr_raw(
        frames, interval, dur, o,
        progress=lambda frac: emit('detecting', 15 + frac * 55,
                                   'Đang dò chữ gốc (OCR trên máy)…'),
        deadline=deadline, cancel_event=cancel_event, times=frame_times)
    _scan_deadline_check(deadline)
    if cancel_event is not None and cancel_event.is_set():
        raise OcrScanTimeout('Quét OCR đã bị hủy.')
    timings['detecting'] = round(time.monotonic() - detect_started, 3)
    emit('validating', 72, 'Đang phân loại vùng chữ và kiểm tra điều kiện che…')
    track_started = time.monotonic()
    emit('tracking', 75, 'Đang theo dõi dòng chữ theo cảnh…')
    cuts = _scene_cut_times(work, str(source),
                            timeout=max(10.0, deadline - time.monotonic()))
    boxes = _cluster_ocr_detections(raw, interval, dur, max_boxes=_ocr_max_boxes(dur),
                                    scene_cuts=cuts, options=o)
    validation = _validate_ocr_scan_boxes(boxes)
    if not validation['ok']:
        boxes = _limit_ocr_boxes(
            [b for b in boxes if b[4] <= OCR_MAX_WIDTH and b[5] <= 0.13], _ocr_max_boxes(dur))
        validation = _validate_ocr_scan_boxes(boxes)
    timings['tracking'] = round(time.monotonic() - track_started, 3)
    emit('masks', 78, 'Đang tạo vùng che chính xác theo dòng chữ…')
    candidates = []
    for i, frame in enumerate(frames):
        t = min(dur, (frame_times[i] if i < len(frame_times) else i * interval) + 0.2)
        active = _active_ocr_boxes(boxes, t, tolerance=interval / 2)
        candidates.append({'index': i, 't': round(t, 3), 'frame': frame,
                           'box_count': len(active),
                           'area': round(sum(b[4] * b[5] for b in active), 4)})
    previews_dir = work / 'previews'
    shutil.rmtree(previews_dir, ignore_errors=True); previews_dir.mkdir()
    previews = []
    for n, cand in enumerate(_select_representative_frames(candidates, 4)):
        _scan_deadline_check(deadline)
        active = _active_ocr_boxes(boxes, cand['t'], tolerance=interval / 2)
        before_name, after_name = f'preview-{n}-before.jpg', f'preview-{n}-after.jpg'
        preview_info = _scan_preview_thumbnails(
            cand['frame'], active, o, previews_dir / before_name,
            previews_dir / after_name)
        previews.append({'t': cand['t'], 'before': before_name,
                         'after': after_name, 'box_count': len(active),
                         'review_count': sum(1 for b in active
                                             if _ocr_box_metadata(b).get('review')),
                         **preview_info,
                         'boxes': _serialize_ocr_boxes(active)})
        emit('generating_preview', 82 + (n + 1) * 4,
             'Đang tạo ảnh xem trước Before/After…')
    stats = _ocr_confidence_stats(raw, len(frames))
    categories, states = {}, {}
    for box in boxes:
        metadata = _ocr_box_metadata(box)
        categories[metadata.get('category', 'uncertain')] = categories.get(
            metadata.get('category', 'uncertain'), 0) + 1
        states[metadata.get('state', 'confirmed')] = states.get(
            metadata.get('state', 'confirmed'), 0) + 1
    timings['total'] = round(time.monotonic() - scan_started, 3)
    diagnostics = {
        'providers': _onnx_provider_diagnostics(),
        'timings_seconds': timings,
        'raw_detections': len(raw),
        'tracked_boxes': len(boxes),
        'categories': categories,
        'track_states': states,
        'review_boxes': sum(1 for b in boxes
                            if _ocr_box_metadata(b).get('review')),
        'source_regions': sorted({str(d[10]) for d in raw if len(d) > 10}),
        'preview_backends': sorted({p.get('backend', 'none') for p in previews}),
        'preview_fallbacks': sum(1 for p in previews if p.get('preview_fallback')),
        'external_api': False,
    }
    result = {
        'metadata': meta,
        'stages': [{'id': sid, 'label': label} for sid, label in OCR_SCAN_STAGES],
        'frames_sampled': len(frames), 'sample_interval': round(interval, 3),
        'detections': stats['detections'],
        'mean_score': round(stats['mean_score'], 4),
        'frame_coverage': round(stats['frame_coverage'], 4),
        'scene_cuts': len(cuts),
        'boxes': _serialize_ocr_boxes(boxes),
        'validation': validation,
        'diagnostics': diagnostics,
        'previews': previews,
        'options': {k: o[k] for k in ('cover_sensitivity', 'cover_padding',
                                       'cover_strength')},
    }
    (work / 'scan-result.json').write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    emit('preview_ready', 100,
         f'Quét xong: {len(boxes)} vùng chữ được theo dõi, '
         f'{len(previews)} ảnh xem trước Before/After.')
    return result


def _ocr_scan_unit_check():
    """Auto Scan regressions: stage order, representative picks, no broad
    blur validation, temporal active boxes, deadline timeout."""
    assert [s for s, _ in OCR_SCAN_STAGES] == [
        'initializing', 'extracting', 'detecting', 'validating',
        'tracking', 'masks', 'generating_preview', 'preview_ready']
    cands = [{'index': i, 't': float(i * 10), 'box_count': 1 if i % 3 else 0,
              'area': 0.02} for i in range(13)]
    picks = _select_representative_frames(cands, 4)
    assert len(picks) == 4 and all(p['box_count'] for p in picks), picks
    assert [p['t'] for p in picks] == sorted(p['t'] for p in picks)
    assert _select_representative_frames([], 4) == []
    good = [(0, 2, .2, .8, .5, .05, ((0, 2),)), (5, 7, .25, .8, .4, .05, ((5, 7),))]
    v = _validate_ocr_scan_boxes(good)
    assert v['ok'] and v['box_count'] == 2 and v['broad_boxes'] == 0, v
    broad = [(0, 2, .02, .35, .96, .30, ((0, 2),))]
    assert not _validate_ocr_scan_boxes(broad)['ok']
    assert len(_active_ocr_boxes(good, 1.0)) == 1
    assert len(_active_ocr_boxes(good, 3.5)) == 0
    assert len(_active_ocr_boxes(good, 6.0)) == 1
    ser = _serialize_ocr_boxes(good)
    assert ser[0]['intervals'] == [[0, 2]] and ser[1]['x'] == .25
    try:
        _scan_deadline_check(time.monotonic() - 1)
        raise AssertionError('deadline must raise')
    except OcrScanTimeout:
        pass
    _scan_deadline_check(time.monotonic() + 60)


def _has_audio(path):
    try:
        out = run(['ffprobe', '-v', 'error', '-select_streams', 'a', '-show_entries',
                   'stream=index', '-of', 'csv=p=0', str(path)])
        return bool(out.decode().strip())
    except Exception:
        return False


def music_audio_filter(o, dur, main_idx, music_idx, main_stream=None):
    o=normalize_render_options(o); dur=max(0.5,float(dur))
    fi=min(o['music_fade_in'],dur/2); fo=min(o['music_fade_out'],dur/2)
    main_src=main_stream or (f'{main_idx}:a:0' if main_idx is not None else '0:a:0')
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
    cmd = ['ffmpeg','-hide_banner','-loglevel','error','-f','lavfi','-i',
           'testsrc=size=256x144:rate=10','-frames:v','3'] + video_codec_args(name) + ['-f','null','-']
    try:
        return subprocess.run(cmd,capture_output=True,timeout=10,**hidden_subprocess_kwargs()).returncode == 0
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
        preset,cq = {'fast':('p1','24'),'balanced':('p3','21'),'quality':('p6','19')}[speed]
        return ['-c:v',encoder,'-preset',preset,'-rc','vbr','-cq',cq,'-b:v','0','-surfaces','16','-rc-lookahead','0','-pix_fmt','nv12']
    if encoder == 'h264_qsv':
        preset,q = {'fast':'veryfast','balanced':'medium','quality':'slow'}[speed], {'fast':'24','balanced':'21','quality':'19'}[speed]
        return ['-c:v',encoder,'-preset',preset,'-global_quality',q,'-async_depth','1','-look_ahead','0','-pix_fmt','nv12']
    if encoder == 'h264_amf':
        quality,qp = {'fast':('speed','26'),'balanced':('balanced','23'),'quality':('quality','20')}[speed]
        return ['-c:v',encoder,'-usage','transcoding','-quality',quality,'-rc','cqp','-qp_i',qp,'-qp_p',qp,'-pix_fmt','nv12']
    preset,crf = {'fast':('ultrafast','23'),'balanced':('veryfast','20'),'quality':('medium','18')}[speed]
    return ['-c:v','libx264','-preset',preset,'-crf',crf,'-threads',str(_thread_alloc()['export']),'-x264opts','rc-lookahead=10:sync-lookahead=0','-pix_fmt','yuv420p']

def _video_size(path):
    """Display-oriented coded size (swap for 90/270-degree rotation)."""
    try:
        out = run(['ffprobe', '-v', 'error', '-select_streams', 'v',
                   '-show_entries',
                   'stream=width,height:stream_tags=rotate:'
                   'stream_side_data=rotation:stream_disposition=attached_pic',
                   '-of', 'json', str(path)])
        # An attached cover picture is a "video" stream to ffprobe;
        # taking v:0 blindly sized jobs by the album art.
        _streams = [st for st in json.loads(out.decode())['streams']
                    if not (st.get('disposition') or {}).get('attached_pic')
                    and int(st.get('width') or 0) > 0
                    and int(st.get('height') or 0) > 0]
        stream = max(_streams,
                     key=lambda st: int(st['width']) * int(st['height']))
        w, h = int(stream['width']), int(stream['height'])
        rotation = 0
        try:
            rotation = int((stream.get('tags') or {}).get('rotate') or 0)
        except Exception:
            pass
        for side in stream.get('side_data_list') or []:
            try:
                rotation = int(side.get('rotation') or rotation)
            except Exception:
                pass
        if abs(rotation) % 180 == 90:
            w, h = h, w
        return w, h
    except Exception:
        return None

def _compat_api_unit_check():
    """DeepSeek test-key/translation share one request path; mock HTTP codes.

    Regression: saved model deepseek-chat (retired) + lumped 400/401/403
    message made a good key look broken. Assert retired-name migration,
    exact URL/header/body, and distinct Vietnamese 401/402/404/429 errors.
    """
    import io, urllib.error, urllib.request
    saved_env = {k: os.environ.get(k) for k in
                 ('DEEPSEEK_API_KEY', 'DEEPSEEK_MODEL', 'TRANSLATE_PROVIDER',
                  'GEMINI_API_KEY', 'GEMINI_MODEL')}
    saved_open = urllib.request.urlopen
    seen = []
    class _Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self):
            return json.dumps({'choices': [{'message': {'content': 'ok'}}]}).encode()
    try:
        os.environ['DEEPSEEK_API_KEY'] = 'sk-test-not-real'
        os.environ['DEEPSEEK_MODEL'] = 'deepseek-chat'  # retired saved value
        os.environ['TRANSLATE_PROVIDER'] = 'deepseek'
        def fake_ok(req, timeout=None):
            seen.append(req); return _Resp()
        urllib.request.urlopen = fake_ok
        assert provider_generate('Trả lời ngắn gọn.', 'ok', max_tokens=64) == 'ok'
        req = seen[-1]
        assert req.full_url == 'https://api.deepseek.com/chat/completions', req.full_url
        assert req.get_header('Authorization') == 'Bearer sk-test-not-real'
        assert req.get_header('Content-type') == 'application/json'
        body = json.loads(req.data.decode('utf-8'))
        assert body['model'] == 'deepseek-flash', body  # retired name migrated
        assert body['messages'][1] == {'role': 'user', 'content': 'ok'}
        expect = {401: 'không đúng hoặc đã bị thu hồi', 402: 'không đủ số dư',
                  404: 'Không tìm thấy mô hình', 429: 'giới hạn tần suất',
                  400: 'tên mô hình không còn khả dụng'}
        for code, needle in expect.items():
            def fake_err(req, timeout=None, code=code):
                raise urllib.error.HTTPError(req.full_url, code, 'err', {}, io.BytesIO(b'{}'))
            urllib.request.urlopen = fake_err
            try:
                provider_generate('x', 'ok', max_tokens=64)
                raise AssertionError(f'HTTP {code} must raise')
            except RuntimeError as e:
                assert needle in str(e), (code, e)
                assert 'sk-test-not-real' not in str(e)
        # Gemini shares the same test-key endpoint: assert its URL/header/body
        # and that 400 API_KEY_INVALID is reported as a bad key, not [object].
        os.environ['GEMINI_API_KEY'] = 'AIza-test-not-real'
        os.environ['GEMINI_MODEL'] = 'gemini-2.5-flash'
        os.environ['TRANSLATE_PROVIDER'] = 'gemini'
        class _GResp(_Resp):
            def read(self):
                return json.dumps({'candidates': [{'content': {'parts': [{'text': 'ok'}]}}]}).encode()
        urllib.request.urlopen = lambda req, timeout=None: (seen.append(req), _GResp())[1]
        assert provider_generate('Trả lời ngắn gọn.', 'ok', max_tokens=64) == 'ok'
        req = seen[-1]
        assert req.full_url == ('https://generativelanguage.googleapis.com/v1beta/models/'
                                'gemini-2.5-flash:generateContent'), req.full_url
        assert req.get_header('X-goog-api-key') == 'AIza-test-not-real'
        gbody = json.loads(req.data.decode('utf-8'))
        assert gbody['contents'][0]['parts'][0]['text'] == 'ok'
        assert gbody['generationConfig']['maxOutputTokens'] == 64
        for code, payload, needle in (
                (400, b'{"error":{"message":"API key not valid","status":"INVALID_ARGUMENT"}}', 'không đúng hoặc đã bị thu hồi'),
                (404, b'{"error":{"message":"model not found"}}', 'Không tìm thấy mô hình'),
                (429, b'{}', 'giới hạn tần suất')):
            def fake_gerr(req, timeout=None, code=code, payload=payload):
                raise urllib.error.HTTPError(req.full_url, code, 'err', {}, io.BytesIO(payload))
            urllib.request.urlopen = fake_gerr
            try:
                provider_generate('x', 'ok', max_tokens=64)
                raise AssertionError(f'Gemini HTTP {code} must raise')
            except RuntimeError as e:
                assert needle in str(e), (code, e)
                assert 'AIza-test-not-real' not in str(e)
    finally:
        urllib.request.urlopen = saved_open
        for k, v in saved_env.items():
            if v is None: os.environ.pop(k, None)
            else: os.environ[k] = v


# ---------- Local preview: codec fallback + thumbnail ----------
_PREVIEW_CONTAINERS = {'.mp4', '.m4v', '.mov', '.webm'}
_PREVIEW_VCODECS = {'h264', 'vp8', 'vp9', 'av1'}
_PREVIEW_ACODECS = {'', 'aac', 'mp3', 'opus', 'vorbis'}

# Export stream-copy allowlist (P1-7): the final artifact is always an
# .mp4 that must play on Luis's players/phones/WebView2, where HEVC
# shows a black picture and DTS/TrueHD/VP9/AV1-in-MP4 may not play at
# all. Copy only codecs that are safe there; anything else (including
# an unprobeable stream) is re-encoded to H.264/AAC instead of being
# copied through and completing as an unplayable "finished" file.
_COPY_VCODECS = {'h264'}
_COPY_ACODECS = {'aac', 'mp3'}


def _video_copy_allowed(vcodec):
    return str(vcodec or '').lower() in _COPY_VCODECS


def _audio_copy_allowed(acodec):
    # '' = no audio stream: copying 0:a? is a no-op, nothing to fix.
    return not acodec or str(acodec).lower() in _COPY_ACODECS

def preview_playable(ext, vcodec, acodec=''):
    """True only when Chromium/WebView2 can be expected to show picture+sound.

    HEVC/H.265 (common in Douyin/short-drama MP4s) decodes audio+duration in
    WebView2 but leaves a black picture, so it must go through the proxy.
    """
    return (str(ext or '').lower() in _PREVIEW_CONTAINERS
            and str(vcodec or '').lower() in _PREVIEW_VCODECS
            and str(acodec or '').lower() in _PREVIEW_ACODECS)

def probe_media(path):
    """ffprobe summary: duration/size/codecs; {} when unreadable."""
    try:
        out = run(['ffprobe', '-v', 'error', '-show_entries',
                   'stream=index,codec_type,codec_name,width,height,'
                   'duration,avg_frame_rate,r_frame_rate:'
                   'stream_tags=rotate:stream_side_data=rotation:'
                   'stream_disposition=attached_pic:format=duration',
                   '-of', 'json', str(path)])
        data = json.loads(out.decode('utf-8', 'replace') if isinstance(out, bytes) else out)
    except Exception:
        return {}
    info = {'duration': 0.0, 'width': 0, 'height': 0, 'vcodec': '', 'acodec': '',
            'vduration': 0.0, 'aduration': 0.0, 'rfps': 0.0,
            'has_video': False, 'has_audio': False,
            'vindex': None, 'aindex': None, 'fps': 0.0, 'rotation': 0,
            'first_vindex': None,
            'display_width': 0, 'display_height': 0}
    try:
        info['duration'] = float((data.get('format') or {}).get('duration') or 0)
    except (TypeError, ValueError):
        pass
    for st in data.get('streams') or []:
        try:
            stream_dur = float(st.get('duration') or 0)
        except (TypeError, ValueError):
            stream_dur = 0.0
        if st.get('codec_type') == 'video' and not \
                (st.get('disposition') or {}).get('attached_pic'):
            if info['first_vindex'] is None:
                info['first_vindex'] = st.get('index')
            # Largest real video stream (ffmpeg's default choice); an
            # attached cover picture must not pose as the video.
            _w, _h = int(st.get('width') or 0), int(st.get('height') or 0)
            if _w * _h >= info['width'] * info['height']:
                info['vcodec'] = st.get('codec_name') or ''
                info['width'], info['height'] = _w, _h
                info['vduration'] = stream_dur
                info['has_video'] = bool(_w and _h and info['vcodec'])
                info['vindex'] = st.get('index')
                def _rate(_key):
                    _num, _, _den = str(st.get(_key) or '').partition('/')
                    try:
                        return float(_num) / float(_den or 1)
                    except (TypeError, ValueError):
                        return 0.0
                _fps = _rate('avg_frame_rate') or _rate('r_frame_rate')
                info['fps'] = round(_fps, 3)
                # r_frame_rate >> avg means VFR (phone/screen
                # recordings): frame counting at avg fps misaligns
                # cover boxes and overruns the audio (-shortest
                # broken pipe). Inpaint normalizes VFR to CFR.
                info['rfps'] = round(_rate('r_frame_rate'), 3)
                _rotation = 0
                try:
                    _rotation = int((st.get('tags') or {}).get('rotate') or 0)
                except Exception:
                    pass
                for _side in st.get('side_data_list') or []:
                    try:
                        _rotation = int(_side.get('rotation') or _rotation)
                    except Exception:
                        pass
                info['rotation'] = _rotation
                if abs(_rotation) % 180 == 90:
                    info['display_width'], info['display_height'] = _h, _w
                else:
                    info['display_width'], info['display_height'] = _w, _h
        elif st.get('codec_type') == 'audio' and not info['acodec']:
            info['acodec'] = st.get('codec_name') or ''
            info['aduration'] = stream_dur
            info['has_audio'] = bool(info['acodec'])
            info['aindex'] = st.get('index')
    return info


def _video_stream_map(path):
    """Explicit ffmpeg map for the largest real video stream.

    Without -map, ffmpeg's default stream selection is a bitrate/
    disposition heuristic: on a multi-stream source it picked the
    small first stream for OCR frame extraction while admission and
    render used the largest, so cover boxes/plates were computed on
    a different picture than the one exported (original text then
    shipped uncovered at full geometry). Every frame-reading path
    must select the same stream probe_media measured.
    """
    info = probe_media(path)
    idx = info.get('vindex')
    return f'0:{idx}' if idx is not None else '0:v:0'


# ---------- Quality gate (release gate) ----------
# A feature that was requested but did not actually happen must FAIL the
# job, never silently degrade to a "completed" output (2026-12-23 failure
# report: voice/subtitle/cover intermittently missing in finished videos).
class QualityGateError(RuntimeError):
    """Requested feature missing/invalid in output: job must not complete."""


# ---------- Input admission (probe before any spend) ----------
# Extension+size admission let an audio-only file named .mp4 burn
# ASR/translate/TTS spend and fail only at render, and put no bound on
# a 4 GB upload, a 3-hour download or an 8K source on an 8 GB laptop.
# Caps are generous (4 GiB / 2 h / 4K) and env-overridable; the point
# is rejecting what cannot finish here, before API money is spent.
INPUT_MAX_BYTES = 4 * 1024 * 1024 * 1024
INPUT_MAX_SECONDS = 2 * 3600.0
INPUT_MAX_PIXELS = 3840 * 2160
INPUT_MAX_DIMENSION = 4096


def input_max_bytes():
    return int(_env_float('VDT_MAX_INPUT_BYTES', INPUT_MAX_BYTES,
                          1024 * 1024, 64 * 1024 * 1024 * 1024))


def input_max_seconds():
    return _env_float('VDT_MAX_INPUT_SECONDS', INPUT_MAX_SECONDS,
                      60.0, 24 * 3600.0)


def validate_input_video(path, require_audio=True):
    """Admission probe: real video stream, sane duration/resolution/size.

    Returns the probe info (plus size_bytes).  Raises QualityGateError
    with a user-facing reason when the file cannot be a dub/subtitle
    job here: no video stream (audio-only/image renamed .mp4),
    unreadable/unknown duration, over the size/duration/resolution
    caps, or (when dub/subs need speech) no audio stream.
    """
    path = Path(path)
    if not path.is_file():
        raise QualityGateError('Không tìm thấy file video đầu vào.')
    size = path.stat().st_size
    if size < 1024:
        raise QualityGateError('File video trống hoặc quá nhỏ.')
    max_bytes = input_max_bytes()
    if size > max_bytes:
        raise QualityGateError(
            f'Video quá lớn ({size / 1024 ** 3:.2f} GB, tối đa '
            f'{max_bytes / 1024 ** 3:.0f} GB). Hãy cắt/nén video rồi thử lại '
            '(hoặc tăng VDT_MAX_INPUT_BYTES).')
    info = probe_media(path)
    if not info.get('has_video'):
        raise QualityGateError(
            'File không có luồng hình ảnh video (có thể là file âm thanh/'
            'ảnh đổi đuôi .mp4 hoặc file hỏng); không nhận lời/dịch để '
            'tránh tốn chi phí. Hãy chọn file video thật.')
    width, height = int(info['width']), int(info['height'])
    if width < 16 or height < 16:
        raise QualityGateError(
            f'Kích thước video quá nhỏ ({width}x{height}); '
            'hãy chọn file video khác.')
    if (width > INPUT_MAX_DIMENSION or height > INPUT_MAX_DIMENSION
            or width * height > INPUT_MAX_PIXELS):
        raise QualityGateError(
            f'Độ phân giải {width}x{height} vượt mức hỗ trợ tối đa 4K '
            f'({INPUT_MAX_DIMENSION}px mỗi chiều); hãy xuất bản 4K/1080p '
            'rồi thử lại để tránh hết RAM khi xử lý.')
    duration = max(float(info.get('duration') or 0),
                   float(info.get('vduration') or 0),
                   float(info.get('aduration') or 0))
    if duration <= 0:
        raise QualityGateError(
            'Không đọc được thời lượng video (file hỏng hoặc định dạng '
            'không hỗ trợ); không nhận lời/dịch để tránh tốn chi phí.')
    max_seconds = input_max_seconds()
    if duration > max_seconds:
        raise QualityGateError(
            f'Video dài {duration / 60:.0f} phút, vượt mức tối đa '
            f'{max_seconds / 60:.0f} phút mỗi job. Hãy cắt video thành '
            'đoạn ngắn hơn rồi thử lại (hoặc tăng VDT_MAX_INPUT_SECONDS).')
    if require_audio and not info.get('has_audio'):
        raise QualityGateError(
            'Video không có luồng âm thanh nên không nhận lời/lồng tiếng/'
            'phụ đề được; hãy chọn video có tiếng.')
    return {**info, 'duration': duration, 'size_bytes': size}


def _speech_segments(segs):
    """Segments that carry speakable text (not punctuation-only)."""
    out = []
    for seg in normalize_segments(segs or [], resplit=False):
        if re.search(r'[^\W_]', str(seg.get('text') or ''), re.UNICODE):
            out.append(seg)
    return out


def _parse_srt_strict(text):
    """Strict SRT parse for the quality gate (ass_from_srt stays lenient).

    The lenient _parse_srt silently skips malformed blocks, drops empty
    bodies and rewrites end<=start to start+0.3, so overlapping cues,
    stuck cues, garbage blocks and end-before-start all passed the old
    validator and completed with broken subtitles. Here every block
    must be a sequential, well-formed cue or the gate fails.
    """
    text = str(text or '').replace('\r\n', '\n').replace('\r', '\n')
    if text.startswith('\ufeff'):
        text = text[1:]
    cues = []
    stamp = re.compile(
        r'^(\d{2,}):([0-5]\d):([0-5]\d),(\d{3}) --> '
        r'(\d{2,}):([0-5]\d):([0-5]\d),(\d{3})$')
    for block in re.split(r'\n[ \t]*\n', text.strip()):
        lines = [ln.rstrip() for ln in block.split('\n') if ln.strip()]
        if not lines:
            continue
        if len(lines) < 3 or not lines[0].strip().isdigit() \
                or int(lines[0].strip()) != len(cues) + 1:
            raise QualityGateError(
                'File phụ đề có khối không hợp lệ (thiếu số thứ tự/nội '
                'dung); không xuất video phụ đề lỗi.')
        m = stamp.match(lines[1].strip())
        if not m:
            raise QualityGateError(
                'File phụ đề có mốc thời gian không đúng định dạng SRT; '
                'không xuất video phụ đề lỗi.')
        g = [int(x) for x in m.groups()]
        cue_start = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000
        cue_end = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000
        body = re.sub(r'<[^>]+>', '', '\n'.join(lines[2:])).strip()
        if not body:
            raise QualityGateError(
                'File phụ đề có câu trống; không xuất video thiếu phụ đề.')
        if cue_end <= cue_start:
            raise QualityGateError(
                'Phụ đề có câu kết thúc trước/trùng lúc bắt đầu; '
                'không xuất video phụ đề lỗi.')
        if cues and cue_start < cues[-1]['end'] - 0.001:
            raise QualityGateError(
                'Phụ đề có câu chồng lấn câu trước; '
                'không xuất video phụ đề lỗi đồng bộ.')
        if cue_end - cue_start > 30.0:
            raise QualityGateError(
                'Phụ đề có câu dính trên màn hình quá 30 giây; '
                'không xuất video phụ đề lỗi đồng bộ.')
        cues.append({'start': cue_start, 'end': cue_end, 'text': body})
    return cues


def validate_subtitle_file(path, segs=None, duration_seconds=0):
    """Verify an SRT really covers the speech timeline. Returns report dict.

    Raises QualityGateError when subtitles were requested (this is only
    called then) but the file is missing/empty/malformed, cues overlap
    or end out of range, or cue count/text/timing does not match the
    speech segments one-for-one. Count/text alone let an SRT with every
    cue stacked at 0s (or stuck to the end) complete as "subtitled".
    """
    path = Path(path)
    if not path.is_file() or path.stat().st_size == 0:
        raise QualityGateError('Phụ đề đã bật nhưng file phụ đề trống/thiếu; '
                               'không xuất video thiếu phụ đề.')
    try:
        text = path.read_text('utf-8')  # strict: broken encoding must fail
    except Exception as exc:
        raise QualityGateError(f'File phụ đề lỗi mã hóa UTF-8: {exc}')
    cues = _parse_srt_strict(text)
    if not cues:
        raise QualityGateError('Không có câu phụ đề nào đọc được: phụ đề đã bật '
                               'nhưng file phụ đề trống; không xuất video thiếu phụ đề.')
    if duration_seconds:
        dur = float(duration_seconds)
        for cue in cues:
            if cue['start'] >= dur or cue['end'] > dur + 1.0:
                raise QualityGateError(
                    'Phụ đề có câu nằm ngoài thời lượng video '
                    f"({cue['start']:.1f}-{cue['end']:.1f}s / {dur:.1f}s).")
    if segs is not None:
        # write_srt normalizes the same way and writes one cue per
        # normalized line, so count, text and start must match exactly;
        # any drift means lines vanished, duplicated or lost sync.
        expected = normalize_segments(segs, resplit=False)
        if len(cues) != len(expected):
            raise QualityGateError(
                f'Phụ đề lệch số câu: {len(cues)}/{len(expected)} câu thoại '
                'có phụ đề.')
        for i, (cue, seg) in enumerate(zip(cues, expected)):
            cue_text = re.sub(r'\s+', ' ', cue['text']).strip()
            seg_text = re.sub(r'\s+', ' ',
                              re.sub(r'<[^>]+>', '', str(seg['text']))).strip()
            if cue_text != seg_text:
                raise QualityGateError(
                    f'Phụ đề câu {i + 1} không khớp nội dung thoại '
                    f'(ví dụ: {seg_text[:60]}).')
            if abs(cue['start'] - float(seg['start'])) > 0.6:
                raise QualityGateError(
                    f"Phụ đề câu {i + 1} lệch mốc bắt đầu "
                    f"({cue['start']:.1f}s so với thoại "
                    f"{float(seg['start']):.1f}s); không xuất lệch đồng bộ.")
            voice_end = seg.get('voice_end')
            latest_end = max(float(seg['end']),
                             float(voice_end) if voice_end else 0.0) + 1.0
            if cue['end'] > latest_end:
                raise QualityGateError(
                    f"Phụ đề câu {i + 1} dính quá lâu "
                    f"(đến {cue['end']:.1f}s, thoại/giọng kết thúc "
                    f"{latest_end - 1.0:.1f}s).")
            next_start = (float(expected[i + 1]['start'])
                          if i + 1 < len(expected) else None)
            if voice_end and cue['end'] < float(voice_end) - 1.0 \
                    and (next_start is None
                         or next_start > float(voice_end)):
                raise QualityGateError(
                    f'Phụ đề câu {i + 1} biến mất khi giọng vẫn đang đọc '
                    f"({cue['end']:.1f}s < {float(voice_end):.1f}s).")
    return {'cues': len(cues), 'first': cues[0]['start'],
            'last_end': cues[-1]['end']}


def _check_speech_coverage(window_rms, speech, total_dur, label):
    """Every speech line must be audible across its own window.

    window_rms(a, b) is RMS over seconds. Whole-window RMS let a loud
    blip/background burst pass a line whose voice was mostly missing,
    and the old +0.4s window tail let the next line mask a silent one.
    Now: exact voice window (no tail), 0.25s sub-window coverage, no
    >=1.25s interior silence, no voice window crossing the next line,
    and a duration cap tying the window to the line's text length.
    Returns (audible_count, min_coverage_fraction).
    """
    failures = []
    min_fraction = 1.0
    for i, seg in enumerate(speech):
        start = float(seg['start'])
        alnum = sum(ch.isalnum() for ch in str(seg.get('text') or ''))
        voice_end = seg.get('voice_end')
        next_start = (float(speech[i + 1]['start'])
                      if i + 1 < len(speech) else None)
        if voice_end:
            end = float(voice_end)
            if next_start is not None and end > next_start + 0.1:
                failures.append(i + 1)
                continue
            if end - start > max(8.0, alnum / 3.0 + 2.5):
                failures.append(i + 1)
                continue
        else:
            # No placed-voice timing: estimate the read length instead of
            # trusting an absurd ASR span, and never borrow the next line.
            end = min(float(seg['end']),
                      start + max(1.0, alnum / 5.5 + 1.0))
            if next_start is not None:
                end = min(end, next_start)
        if end <= start or start < 0 or (total_dur and start >= total_dur) \
                or (total_dur and end > total_dur + 0.5):
            failures.append(i + 1)
            continue
        end = min(end, total_dur) if total_dur else end
        fraction, interior_run, count = _subwindow_coverage(
            window_rms, start, end, threshold=0.008)
        min_fraction = min(min_fraction, fraction)
        if window_rms(start, end) <= 0.003 or not _coverage_ok(
                fraction, interior_run, count, end - start):
            failures.append(i + 1)
    if failures:
        raise QualityGateError(
            f'{label} thiếu tiếng ở {len(failures)}/{len(speech)} câu '
            f'(câu {failures[0]}); không xuất video lồng tiếng không đầy đủ.')
    return len(speech), (min_fraction if speech else 1.0)


def validate_voice_wav(path, segs=None, duration_seconds=0):
    """Verify the dub WAV contains real, placed voice. Returns report dict.

    Catches: missing/empty file, wrong duration, all-silence mix, and
    speech segments without audible coverage across their sub-windows
    (a loud blip in an otherwise silent line must not pass). 100% of
    speech lines must be covered.
    """
    path = Path(path)
    if not path.is_file() or path.stat().st_size < 1024:
        raise QualityGateError('Lồng tiếng đã bật nhưng file giọng đọc '
                               'thiếu/trống; không xuất video thiếu giọng.')
    try:
        import wave as _wave
        with _wave.open(str(path), 'rb') as w:
            channels, width, rate, frames = (w.getnchannels(), w.getsampwidth(),
                                             w.getframerate(), w.getnframes())
            raw = w.readframes(frames)
    except Exception as exc:
        raise QualityGateError(f'File giọng đọc không đọc được: {exc}')
    if rate <= 0 or frames <= 0 or width != 2:
        raise QualityGateError('File giọng đọc không có dữ liệu âm thanh hợp lệ.')
    # ci_check/qa_check run before dependencies are installed, so this
    # gate must not hard-require numpy: use it when present (fast path
    # on long dubs), otherwise fall back to stdlib PCM stats with the
    # exact same thresholds. Skipping the voice gate in pre-dependency
    # CI would leave the fail-closed contract untested there.
    try:
        import numpy as np
    except ImportError:
        np = None
    if np is not None:
        audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        if channels > 1:
            audio = audio.reshape(-1, channels).mean(axis=1)
        wav_dur = len(audio) / float(rate)
        peak = float(np.abs(audio).max()) if len(audio) else 0.0
        rms = float(np.sqrt(np.mean(np.square(audio)))) if len(audio) else 0.0
        def _window_rms(a, b):
            window = audio[a:max(b, a + 1)]
            return (float(np.sqrt(np.mean(np.square(window))))
                    if len(window) else 0.0)
    else:
        import array as _array
        import math as _math
        samples = _array.array('h')
        samples.frombytes(raw[:len(raw) - (len(raw) % 2)])
        if _array.array('h', [1]).tobytes() != b'\x01\x00':
            samples.byteswap()  # WAV PCM is little-endian
        if channels > 1:
            frames_n = len(samples) // channels
            audio = [sum(samples[i * channels:(i + 1) * channels])
                     / (channels * 32768.0) for i in range(frames_n)]
        else:
            audio = [v / 32768.0 for v in samples]
        wav_dur = len(audio) / float(rate)
        peak = max((abs(v) for v in audio), default=0.0)
        rms = (_math.sqrt(sum(v * v for v in audio) / len(audio))
               if audio else 0.0)
        def _window_rms(a, b):
            window = audio[a:max(b, a + 1)]
            return (_math.sqrt(sum(v * v for v in window) / len(window))
                    if window else 0.0)
    if duration_seconds:
        # Capped tolerance: 5% of a 383s video is 19s of missing dub.
        # build_dub writes video+1.0s of mix, so 1.25-2.0s is generous.
        allowed = max(1.25, min(2.0, 0.01 * float(duration_seconds)))
        if abs(wav_dur - float(duration_seconds)) > allowed:
            raise QualityGateError(
                f'Thời lượng giọng đọc ({wav_dur:.1f}s) lệch video '
                f'({float(duration_seconds):.1f}s); không xuất lệch đồng bộ.')
    if peak < 0.01 or rms < 0.0005:
        raise QualityGateError('Giọng đọc gần như im lặng (không có tiếng thật); '
                               'không đánh dấu hoàn thành.')
    speech = _speech_segments(segs) if segs is not None else []
    if segs is not None and not speech:
        # Caller asked for a dub of these segments; punctuation-only /
        # empty segments with a loud background WAV passed as "voice".
        raise QualityGateError(
            'Lồng tiếng đã bật nhưng không có câu thoại nào để đọc; '
            'không xuất video thiếu giọng.')
    audible, min_coverage = _check_speech_coverage(
        lambda a, b: _window_rms(int(a * rate), int(b * rate)),
        speech, wav_dur, 'Giọng đọc')
    return {'duration': round(wav_dur, 2), 'peak': round(peak, 3),
            'rms': round(rms, 4), 'audible': audible, 'speech': len(speech),
            'min_coverage': round(min_coverage, 3)}


def validate_output_media(path, expected_duration=0, require_audio=False,
                          segs=None, expected_size=None, expected_fps=0,
                          audible_audio=None):
    """Final-output gate: playable container, video stream, duration, audio.

    Audio loudness is measured with volumedetect (decodes the audio track)
    so a present-but-silent audio stream cannot pass as a dubbed video.
    Max volume alone let one loud blip pass an otherwise silent track,
    so mean volume has a floor too; when speech segments are given, the
    final audio must also cover every line (render dropping/ducking the
    dub after the WAV gate passed must not complete).
    """
    path = Path(path)
    if not path.is_file() or path.stat().st_size < 1024:
        raise QualityGateError('Video xuất ra thiếu/trống; không hoàn thành.')
    info = probe_media(path)
    if not info.get('vcodec') or not info.get('width') or not info.get('height'):
        raise QualityGateError('Video xuất ra không có luồng hình hợp lệ.')
    # Codec identity is part of "playable": an HEVC/VP9/AV1 picture or
    # DTS/TrueHD audio stream-copied into the .mp4 completed as a
    # black/silent file on common players. Render re-encodes anything
    # outside the copy allowlist, so a non-allowlisted codec here means
    # that guard was bypassed -- fail, never complete.
    if not _video_copy_allowed(info.get('vcodec')):
        raise QualityGateError(
            f"Video xuất ra dùng codec hình {info.get('vcodec')} không "
            'tương thích MP4 phổ thông (cần h264); không hoàn thành.')
    if not _audio_copy_allowed(info.get('acodec')):
        raise QualityGateError(
            f"Video xuất ra dùng codec tiếng {info.get('acodec')} không "
            'tương thích MP4 phổ thông (cần aac/mp3); không hoàn thành.')
    if not info.get('duration'):
        raise QualityGateError('Video xuất ra không đọc được thời lượng.')
    if expected_size:
        # Geometry is part of the request even at "original" aspect:
        # a multi-stream source rendered from its small first stream
        # (320x180 for a 1280x720 video) passed every gate and
        # completed downgraded. Display dims, so rotation metadata
        # on a stream-copied output is not a false mismatch; +-2px
        # absorbs the even-truncation of the encode graph.
        _dw = info.get('display_width') or info.get('width')
        _dh = info.get('display_height') or info.get('height')
        if abs(_dw - int(expected_size[0])) > 2 \
                or abs(_dh - int(expected_size[1])) > 2:
            raise QualityGateError(
                f'Video xuất {_dw}x{_dh} không đúng kích thước nguồn '
                f'{int(expected_size[0])}x{int(expected_size[1])}; '
                'không hoàn thành video bị hạ độ phân giải.')
    if expected_fps and float(expected_fps) > 0:
        _fps = float(info.get('fps') or 0)
        if not _fps or _fps < 0.45 * float(expected_fps) \
                or _fps > 2.2 * float(expected_fps):
            raise QualityGateError(
                f'Tốc độ khung hình video xuất ({_fps:g} fps) lệch '
                f'nguồn ({float(expected_fps):g} fps); không hoàn '
                'thành video sai nhịp hình.')
    if audible_audio is None:
        audible_audio = require_audio
    if expected_duration:
        # Capped tolerance: 3% of a 383s video is 11.5s of truncation.
        # Render cuts at exactly the source duration (-t), so 1.0-2.0s
        # already absorbs container/AAC rounding.
        allowed = max(1.0, min(2.0, 0.02 * float(expected_duration)))
        if abs(info['duration'] - float(expected_duration)) > allowed:
            raise QualityGateError(
                f"Thời lượng video xuất ({info['duration']:.1f}s) lệch nguồn "
                f"({float(expected_duration):.1f}s).")
        # Format duration is the longest stream: a 2s video stream muxed
        # with 6s of audio reported 6.0s and completed with the picture
        # gone for the tail. Each stream must span the source itself
        # (stream duration may be absent in some containers: then the
        # format check above is the only evidence available).
        _streams = [('hình', info.get('vduration'))]
        if audible_audio:  # original audio may legitimately end early
            _streams.append(('âm thanh', info.get('aduration')))
        for label, stream_dur in _streams:
            if stream_dur and abs(stream_dur - float(expected_duration)) > allowed:
                raise QualityGateError(
                    f"Luồng {label} của video xuất chỉ dài "
                    f"{stream_dur:.1f}s, lệch nguồn "
                    f"({float(expected_duration):.1f}s); không hoàn thành "
                    'video cụt luồng.')
    report = dict(info)
    if require_audio and not info.get('acodec'):
        # Presence is required whenever the job needed source audio
        # (dub or subs): a subs-only export that dropped the original
        # track completed silent. Loudness floors below stay scoped
        # to dub/music, whose level is normalized; quiet/sparse
        # original speech must not false-fail a subs-only job.
        raise QualityGateError('Video xuất ra thiếu luồng âm thanh; '
                               'không hoàn thành video mất tiếng gốc.')
    if audible_audio:
        if not info.get('acodec'):
            raise QualityGateError('Video xuất ra thiếu luồng âm thanh '
                                   '(lồng tiếng/nhạc đã bật).')
        try:
            proc = subprocess.run(
                ['ffmpeg', '-v', 'info', '-i', str(path), '-map', '0:a:0',
                 '-af', 'volumedetect', '-f', 'null', '-'],
                capture_output=True, timeout=300, **hidden_subprocess_kwargs())
            err = proc.stderr.decode('utf-8', 'replace')
        except Exception as exc:
            raise QualityGateError(f'Không kiểm tra được âm thanh đầu ra: {exc}')
        m = re.search(r'mean_volume:\s*(-?(?:[\d.]+|inf)) dB', err)
        x = re.search(r'max_volume:\s*(-?(?:[\d.]+|inf)) dB', err)
        if not m or not x:
            raise QualityGateError('Không đo được âm lượng đầu ra; '
                                   'không xác nhận hoàn thành.')
        report['mean_volume_db'] = float(m.group(1))
        report['max_volume_db'] = float(x.group(1))
        # Mean floor -45dB: normalized voice RMS is ~-16dB while speaking,
        # so even 1% speech coverage averages above -36dB; below -45dB
        # the track is a blip or near-silence, not a dub/music bed.
        if report['max_volume_db'] < -50.0 \
                or report['mean_volume_db'] < -45.0:
            raise QualityGateError(
                'Âm thanh video xuất gần như im lặng '
                f"(mean {report['mean_volume_db']:.1f} dB, "
                f"max {report['max_volume_db']:.1f} dB); "
                'không đánh dấu hoàn thành. Kiểm tra âm lượng giọng/nhạc.')
        speech = _speech_segments(segs) if segs is not None else []
        if segs is not None and not speech:
            raise QualityGateError(
                'Lồng tiếng đã bật nhưng không có câu thoại nào trong '
                'video xuất; không đánh dấu hoàn thành.')
        if speech:
            rate = 16000
            try:
                proc = subprocess.run(
                    ['ffmpeg', '-v', 'error', '-i', str(path),
                     '-map', '0:a:0', '-ac', '1', '-ar', str(rate),
                     '-f', 's16le', '-'],
                    capture_output=True, timeout=300,
                    **hidden_subprocess_kwargs())
                raw = proc.stdout
                if proc.returncode != 0 or len(raw) < 2048:
                    raise RuntimeError('ffmpeg decode failed')
            except Exception as exc:
                raise QualityGateError(
                    f'Không kiểm tra được giọng trong video xuất: {exc}')
            try:
                import numpy as np
            except ImportError:
                np = None
            if np is not None:
                audio = (np.frombuffer(raw, dtype=np.int16)
                         .astype(np.float32) / 32768.0)

                def _rms(a, b):
                    window = audio[int(a * rate):max(int(b * rate),
                                                     int(a * rate) + 1)]
                    return (float(np.sqrt(np.mean(np.square(window))))
                            if len(window) else 0.0)
            else:
                import array as _array
                import math as _math
                samples = _array.array('h')
                samples.frombytes(raw[:len(raw) - (len(raw) % 2)])
                if _array.array('h', [1]).tobytes() != b'\x01\x00':
                    samples.byteswap()
                audio = [v / 32768.0 for v in samples]

                def _rms(a, b):
                    window = audio[int(a * rate):max(int(b * rate),
                                                     int(a * rate) + 1)]
                    return (_math.sqrt(sum(v * v for v in window)
                                       / len(window)) if window else 0.0)
            audible, min_coverage = _check_speech_coverage(
                _rms, speech, len(audio) / float(rate),
                'Âm thanh video xuất')
            report['audible'] = audible
            report['speech'] = len(speech)
            report['min_coverage'] = round(min_coverage, 3)
    return report


def _hex_rgb(value, default=(255, 255, 255)):
    m = re.fullmatch(r'#([0-9A-Fa-f]{6})', str(value or ''))
    if not m:
        return default
    h = m.group(1)
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def _subtitle_band_frame(path, t, width, position, filter_complex=None):
    """Extract the subtitle band (top/bottom 40%) of one frame as RGB bytes.

    Returns (rows, band_bytes). Raises QualityGateError on extract
    failure: no frame, no proof, no completion. filter_complex (with
    a [vout] label, already scaled to width) replays the render's
    aspect transform on a reference frame so diff works in output
    geometry.
    """
    vf = (['-filter_complex', filter_complex, '-map', '[vout]']
          if filter_complex else ['-map', _video_stream_map(path),
                                   '-vf', f'scale={width}:-2'])
    try:
        proc = subprocess.run(
            ['ffmpeg', '-v', 'error', '-ss', f'{t:.3f}', '-i', str(path),
             '-frames:v', '1'] + vf +
            ['-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'],
            capture_output=True, timeout=30,
            **hidden_subprocess_kwargs())
        raw = proc.stdout
        if proc.returncode != 0 or len(raw) < width * 3 * 16:
            raise RuntimeError('ffmpeg frame extract failed')
    except Exception as exc:
        raise QualityGateError(
            f'Không trích được khung hình để kiểm tra phụ đề đã '
            f'burn tại {t:.1f}s: {exc}')
    height = len(raw) // (width * 3)
    raw = raw[:height * width * 3]
    band_h = max(8, int(height * 0.40))
    if position == 'top':
        return band_h, raw[:band_h * width * 3]
    return band_h, raw[(height - band_h) * width * 3:]


def _subtitle_evidence(band, rows, width, primary, outline, has_adjacency):
    """Glyph-evidence fractions for one band frame.

    Returns (evidence_frac, prim_frac, outl_frac) where evidence is the
    primary-near-outline fraction when the style has outline/box/shadow
    adjacency, else the primary fraction itself. Pure stdlib so the
    gate behaves identically in pre-dependency CI (no numpy); the band
    is 480x~108, so the dilation pass is cheap.
    """
    total = rows * width
    prim = bytearray(total)
    outl = bytearray(total)
    pr, pg, pb = primary
    orr, og, ob = outline
    for i in range(total):
        j = i * 3
        r, g, b = band[j], band[j + 1], band[j + 2]
        if abs(r - pr) <= 60 and abs(g - pg) <= 60 and abs(b - pb) <= 60:
            prim[i] = 1
        if abs(r - orr) <= 60 and abs(g - og) <= 60 and abs(b - ob) <= 60:
            outl[i] = 1
    prim_frac = sum(prim) / total
    outl_frac = sum(outl) / total
    if not (has_adjacency and primary != outline):
        return prim_frac, prim_frac, outl_frac
    # Dilate outline by <=3px (8 shifts, radius 1 and 3): glyph cores
    # sit within outline width of outline pixels. No wrap-around: the
    # old np.roll dilation wrapped left-edge outline onto the right
    # edge, which could only inflate evidence.
    dil = bytearray(outl)
    for dy, dx in ((0, 1), (0, -1), (1, 0), (-1, 0),
                   (0, 3), (0, -3), (3, 0), (-3, 0),
                   (2, 2), (2, -2), (-2, 2), (-2, -2)):
        y0, y1 = max(0, -dy), min(rows, rows - dy)
        x0, x1 = max(0, -dx), min(width, width - dx)
        for y in range(y0, y1):
            src = y * width
            dst = (y + dy) * width + dx
            for x in range(x0, x1):
                if outl[src + x]:
                    dil[dst + x] = 1
    prox = sum(1 for i in range(total) if prim[i] and dil[i])
    return prox / total, prim_frac, outl_frac


def _subtitle_diff_evidence(band, ref_band, primary, outline, has_adjacency):
    """Fraction of band pixels that look like subtitle glyph/outline in
    the output AND differ strongly from the reference (cleaned/source)
    frame at the same timestamp.

    Uncovered original text is identical in output and reference, so it
    contributes ~0; burned glyphs were not in the reference, so they
    contribute their glyph+outline area. Re-encode noise stays well
    under the 70/channel threshold except at hard moving edges, which
    is why the caller also requires a floor fraction of the on-cue
    evidence, not just any nonzero diff.
    """
    total = len(band) // 3
    if len(ref_band) != len(band) or not total:
        return 0.0
    pr, pg, pb = primary
    orr, og, ob = outline
    hits = 0
    for i in range(total):
        j = i * 3
        r, g, b = band[j], band[j + 1], band[j + 2]
        glyph = (abs(r - pr) <= 60 and abs(g - pg) <= 60
                 and abs(b - pb) <= 60)
        if not glyph and has_adjacency and primary != outline:
            glyph = (abs(r - orr) <= 60 and abs(g - og) <= 60
                     and abs(b - ob) <= 60)
        if glyph and max(abs(r - ref_band[j]), abs(g - ref_band[j + 1]),
                         abs(b - ref_band[j + 2])) > 70:
            hits += 1
    return hits / total


def _cue_off_time(cue, cues, dur):
    """Nearest cue-off timestamp for one sampled cue, or None.

    A usable gap is >=0.32s wide with no cue active (0.12s guard on each
    side for ASS page flips / frame rounding), within 15s of the cue so
    the scene is still comparable. Before-first and after-last count.
    Contiguous-cue timelines return None: on/off cannot discriminate
    there and the caller must fall back to reference diff or fail.
    """
    gaps = []
    prev_end = 0.0
    for c in sorted(cues, key=lambda s: float(s['start'])):
        gaps.append((prev_end, float(c['start'])))
        prev_end = max(prev_end, float(c['end']))
    gaps.append((prev_end, dur))
    mid = (float(cue['start']) + float(cue['end'])) / 2.0
    best = None
    for a, b in gaps:
        lo, hi = a + 0.12, b - 0.12
        if hi - lo < 0.08:  # original gap <0.32s: not a clean off frame
            continue
        t = min(max(mid, lo), hi)
        if abs(t - mid) > 15.0:
            continue
        if best is None or abs(t - mid) < abs(best - mid):
            best = t
    return best


def validate_burned_subtitles(path, segs, options=None, reference_path=None):
    """Pixel-proof that subtitles were actually burned into the output.

    SRT validation + output-media validation together still completed a
    video with no subtitle pixels at all (filter regression, dropped
    stage, stale tmp): each gate checked a different artifact and
    neither looked at the picture. The first pixel proof only looked
    for primary-colour pixels adjacent to outline-colour pixels at cue
    midpoints -- exactly what an UNCOVERED original subtitle (white
    glyphs, black outline) provides, so "cover failed + subtitle
    filter dropped" passed as burned (adversarial P0-1: constant white
    bars on a black box, zero burned subs, passed 3/3).

    A sampled cue now passes only with discriminating evidence:
    glyph evidence at the cue midpoint AND at least one of
      * reference diff -- glyph/outline pixels that differ strongly
        from the cleaned/source frame at the same timestamp
        (reference_path, same geometry; render() passes the stage
        source). Uncovered original text is in both frames: diff ~0.
      * cue on/off -- glyph evidence collapses at the nearest cue-off
        gap. Constant original-text bars do not collapse.
    When neither discriminator is available for a cue (contiguous cues
    and no usable reference) the cue does not pass: absence of proof
    is not proof. At least 4 of 5 sampled cues must pass (one false
    sample absorbed at any sample size: n-1 of n), so 2 missing cues
    can no longer hide in a majority.
    """
    path = Path(path)
    cues = [s for s in (segs or [])
            if re.search(r'[^\W_]', str(s.get('text') or ''), re.UNICODE)
            and float(s.get('end', 0)) > float(s.get('start', 0))]
    if not cues:
        raise QualityGateError(
            'Phụ đề đã bật nhưng không có câu nào để chứng minh đã burn '
            'vào video; không đánh dấu hoàn thành.')
    if not path.is_file() or path.stat().st_size < 1024:
        raise QualityGateError('Video xuất ra thiếu/trống; không hoàn thành.')
    o = normalize_render_options(options)
    info = probe_media(path)
    dur = float(info.get('duration') or 0)
    if not info.get('width') or not dur:
        raise QualityGateError(
            'Không đọc được video xuất để kiểm tra phụ đề đã burn.')
    # Reference diff needs the reference put through the same graph
    # the render used, minus subtitles: manual-blur cover and/or the
    # aspect transform replayed on the reference frame, so the diff
    # isolates burned glyphs in output geometry. (On/off alone fails
    # real subs over a busy band: scene white/black evidence does not
    # collapse off-cue.) reference_path must be the render's stage
    # source -- the cleaned source when inpainted, else the original;
    # render() passes exactly that. A mismatched/missing reference
    # disables diff (on/off must then carry the proof); it never
    # silently counts as diff evidence.
    width = 480
    ref = Path(reference_path) if reference_path else None
    ref_fc = None
    if ref is not None:
        rinfo = probe_media(ref) if ref.is_file() else {}
        rw, rh = rinfo.get('width') or 0, rinfo.get('height') or 0
        if not rw or not rh:
            ref = None
        else:
            _rvsel = (f"0:{rinfo['vindex']}"
                      if rinfo.get('vindex') is not None else '0:v')
            parts = [f'[{_rvsel}]settb=AVTB,setpts=PTS-STARTPTS[vsrc]']
            if o['cover_mode'] == 'blur':
                parts.append(_blurred_cover_chain(
                    'vsrc', 'v0',
                    [(0, 0, o['cover_x'] / 100, o['cover_y'] / 100,
                      o['cover_width'] / 100, o['cover_height'] / 100)],
                    o, (rw, rh), tag='manual', use_enable=False))
            else:
                parts.append('[vsrc]null[v0]')
            base, expected = 'v0', (rw - rw % 2, rh - rh % 2)
            if o['aspect_ratio'] != 'original':
                afilter, asize = aspect_filter(base, 'v1', (rw, rh), o)
                if not afilter:
                    ref = None
                else:
                    parts.append(afilter)
                    base, expected = 'v1', asize
            elif rw % 2 or rh % 2:
                parts.append(f"[{base}]scale='trunc(iw/2)*2':"
                             f"'trunc(ih/2)*2'[veven]")
                base = 'veven'
            if ref is not None:
                if (abs(expected[0] - info['width']) > 2
                        or abs(expected[1] - info['height']) > 2):
                    ref = None
                else:
                    parts.append(f'[{base}]scale={width}:-2[vout]')
                    ref_fc = ';'.join(parts)
    # Evenly spaced sample of at most 5 cues (first/middle/last kept).
    if len(cues) <= 5:
        sample = list(cues)
    else:
        idx = sorted({round(k * (len(cues) - 1) / 4) for k in range(5)})
        sample = [cues[i] for i in idx]
    primary = _hex_rgb(o['sub_color'])
    outline = _hex_rgb(o['sub_outline_color'], (0, 0, 0))
    # BorderStyle=3 box / shadow provide the dark adjacency when the
    # outline width itself is zero.
    has_adjacency = bool(o['sub_outline'] > 0 or o['sub_box']
                         or o.get('sub_shadow', 0) > 0)
    if o['sub_box']:
        outline = (0, 0, 0)
    passed = 0
    evidence = []
    detail = []
    for cue in sample:
        t = (float(cue['start']) + float(cue['end'])) / 2.0
        t = max(0.05, min(t, max(0.05, dur - 0.05)))
        rows, band = _subtitle_band_frame(path, t, width, o['sub_position'])
        ev, prim_frac, outl_frac = _subtitle_evidence(
            band, rows, width, primary, outline, has_adjacency)
        if has_adjacency and primary != outline:
            on_ok = (prim_frac >= 0.0008 and outl_frac >= 0.0008
                     and ev >= 0.0005)
        else:
            on_ok = 0.0015 <= prim_frac <= 0.40
        evidence.append(round(ev, 5))
        diff_frac = None
        if ref is not None:
            rrows, rband = _subtitle_band_frame(
                ref, t, width, o['sub_position'],
                filter_complex=ref_fc)
            if rrows == rows:
                diff_frac = _subtitle_diff_evidence(
                    band, rband, primary, outline, has_adjacency)
        off_ev = None
        off_t = _cue_off_time(cue, cues, dur)
        if off_t is not None:
            orows, oband = _subtitle_band_frame(
                path, max(0.05, min(off_t, max(0.05, dur - 0.05))),
                width, o['sub_position'])
            off_ev, _, _ = _subtitle_evidence(
                oband, orows, width, primary, outline, has_adjacency)
        # Discriminators. Diff: glyph-shaped change vs reference, at
        # least the on-evidence floor and a real share of the on
        # evidence (re-encode edge noise is neither). On/off: evidence
        # collapses off-cue to a small residue of the on value.
        # Ratio floor is low on purpose: uncovered original text in
        # the band inflates ev, so real glyphs over constant bars
        # measured diff/ev = 0.31, while re-encode-only diff (filter
        # dropped, cover failed) measured 0.0. 0.15 sits between.
        diff_ok = (diff_frac is not None and diff_frac >= 0.0005
                   and diff_frac >= 0.15 * ev)
        off_ok = (off_ev is not None
                  and off_ev <= max(0.0002, 0.35 * ev))
        ok = bool(on_ok and (diff_ok or off_ok))
        detail.append({
            't': round(t, 2), 'evidence': round(ev, 5),
            'diff': None if diff_frac is None else round(diff_frac, 5),
            'off': None if off_ev is None else round(off_ev, 5),
            'ok': ok})
        passed += 1 if ok else 0
    # >=4/5 sampled cues; one busy-scene/same-colour false sample is
    # absorbed at any sample size (n-1 of n), two missing cues or
    # constant original text are not.
    needed = max(1, len(sample) - 1)
    if passed < needed:
        raise QualityGateError(
            f'Phụ đề đã bật nhưng không thấy chữ phụ đề trong video xuất '
            f'({passed}/{len(sample)} khung mẫu có bằng chứng pixel '
            'phân biệt được với chữ gốc chưa che); '
            'không đánh dấu hoàn thành video thiếu phụ đề. Thử lại; '
            'nếu vẫn lỗi, đổi màu/viền phụ đề tương phản hơn.')
    return {'sampled': len(sample), 'passed': passed,
            'evidence': evidence, 'detail': detail}

def validate_music_file(path):
    """Background music was requested: the file must actually be audible.

    A silent/corrupt music upload mixed under a loud dub passed every
    output gate (voice covers the mean-volume floor), completing with
    no music at all. Same floors as the output gate.
    """
    path = Path(path)
    if not path.is_file() or path.stat().st_size < 1024:
        raise QualityGateError(
            'Đã bật nhạc nền nhưng file nhạc thiếu/trống; chọn lại file nhạc.')
    try:
        proc = subprocess.run(
            ['ffmpeg', '-v', 'info', '-i', str(path), '-map', '0:a:0',
             '-af', 'volumedetect', '-f', 'null', '-'],
            capture_output=True, timeout=120, **hidden_subprocess_kwargs())
        err = proc.stderr.decode('utf-8', 'replace')
    except Exception as exc:
        raise QualityGateError(f'Không kiểm tra được file nhạc nền: {exc}')
    m = re.search(r'mean_volume:\s*(-?(?:[\d.]+|inf)) dB', err)
    x = re.search(r'max_volume:\s*(-?(?:[\d.]+|inf)) dB', err)
    if not m or not x:
        raise QualityGateError(
            'File nhạc nền không đọc được âm thanh; chọn lại file nhạc.')
    mean_db, max_db = float(m.group(1)), float(x.group(1))
    if max_db < -50.0 or mean_db < -45.0:
        raise QualityGateError(
            f'File nhạc nền gần như im lặng (mean {mean_db:.1f} dB, '
            f'max {max_db:.1f} dB); chọn lại file nhạc có tiếng.')
    return {'mean_volume_db': mean_db, 'max_volume_db': max_db}


def make_preview_thumbnail(src, dst, duration=0):
    """Extract a representative (non-black) frame with FFmpeg.

    Tries several timestamps and keeps the largest JPEG: a black/fade frame
    compresses far smaller than a real scene, so size is a cheap proxy.
    """
    src, dst = Path(src), Path(dst)
    dur = float(duration or 0)
    stamps = [dur * f for f in (0.1, 0.25, 0.5, 0.05)] if dur > 2 else [0.5, 0.0]
    best = None
    for i, ts in enumerate(stamps):
        tmp = dst.with_name(f'{dst.stem}-{i}{dst.suffix}')
        try:
            run(['ffmpeg', '-y', '-v', 'error', '-ss', f'{max(0.0, ts):.3f}',
                 '-i', str(src), '-map', _video_stream_map(src),
                 '-frames:v', '1',
                 '-vf', 'scale=480:-2', '-q:v', '4', str(tmp)])
        except Exception:
            tmp.unlink(missing_ok=True)
            continue
        if tmp.is_file() and tmp.stat().st_size > 0:
            if best is None or tmp.stat().st_size > best.stat().st_size:
                if best is not None:
                    best.unlink(missing_ok=True)
                best = tmp
            else:
                tmp.unlink(missing_ok=True)
    if best is None:
        return False
    best.replace(dst)
    return dst.is_file()

def make_preview_proxy(src, dst):
    """Transcode an unplayable source to a small H.264/AAC MP4 preview."""
    src, dst = Path(src), Path(dst)
    tmp = dst.with_name(dst.stem + '.part.mp4')
    _probe = probe_media(src)
    run(['ffmpeg', '-y', '-v', 'error', '-i', str(src),
         '-map', (f"0:{_probe['vindex']}"
                  if _probe.get('vindex') is not None else '0:v:0'),
         '-map', (f"0:{_probe['aindex']}"
                  if _probe.get('aindex') is not None else '0:a?'),
         '-vf', "scale='min(854,iw)':-2", '-c:v', 'libx264', '-preset', 'veryfast',
         '-crf', '23', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '128k',
         '-movflags', '+faststart', str(tmp)], timeout=900)
    if not tmp.is_file() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError('Không tạo được bản xem trước.')
    tmp.replace(dst)
    return dst

def _preview_unit_check():
    assert preview_playable('.mp4', 'h264', 'aac')
    assert preview_playable('.webm', 'vp9', 'opus')
    assert not preview_playable('.mp4', 'hevc', 'aac')   # black picture in WebView2
    assert not preview_playable('.mkv', 'h264', 'aac')
    assert not preview_playable('.mp4', 'h264', 'ac3')
    assert not preview_playable('.mp4', '', '')
    # Export copy allowlist: only h264 video / aac+mp3 audio may copy.
    assert _video_copy_allowed('h264') and not _video_copy_allowed('hevc')
    assert not _video_copy_allowed('vp9') and not _video_copy_allowed('')
    assert _audio_copy_allowed('aac') and _audio_copy_allowed('mp3')
    assert _audio_copy_allowed('')  # no audio stream: copy is a no-op
    assert not _audio_copy_allowed('dts')
    assert not _audio_copy_allowed('truehd')


def run_unit_checks():
    """Kiểm tra hồi quy không cần mạng: catalog giọng, tuning, nhạc, phụ đề/che chữ."""
    validate_voice_catalog()
    _preview_unit_check()
    for lang in VOICES:
        for gender in ('female','male'):
            for profile in VOICE_PROFILES:
                cand=_voice_candidates(lang,gender,profile=profile)
                assert cand and all(v.startswith(VOICE_LOCALES[lang]+'-') for v in cand), (lang,gender,profile,cand)
                assert all(_voice_gender(lang, v) == gender for v in cand), (lang,gender,profile,cand)
    assert voice_tuning('energetic',999,-999,None)=={'rate':50,'pitch':-50,'volume':8}
    o=normalize_render_options({'music_enabled':True,'music_volume':9,'music_fade_in':99,'music_fade_out':-1,'music_file':'evil.mp3;rm','sub_font':'Bad,FontSize=99','sub_color':'red','cover_mode':'bad','cover_y':999})
    assert o['music_volume']==1 and o['music_fade_in']==15 and o['music_fade_out']==0 and o['music_file']==''
    assert o['sub_font']=='Arial' and o['sub_color']=='#FFFFFF' and o['cover_mode']=='none' and o['cover_y']==82
    f=music_audio_filter({'music_enabled':True,'music_volume':0.15,'music_fade_in':2,'music_fade_out':3,'music_ducking':True},10,1,2)
    assert 'volume=0.150' in f and 'afade=t=in' in f and 'afade=t=out:st=7.000' in f and 'sidechaincompress' in f
    assert 'FontName=Arial' in subtitle_style({'sub_font':'Arial','sub_size':24})
    _typo = normalize_render_options({'sub_font':'Segoe UI','sub_bold':True,'sub_weight':300,
        'sub_italic':True,'sub_underline':True,'sub_shadow':3,'sub_letter_spacing':2,
        'sub_line_spacing':1.6})
    assert _typo['sub_weight'] == 700 and _typo['sub_bold'] is True
    assert normalize_render_options({'sub_weight':900})['sub_bold'] is True
    assert normalize_render_options({'sub_weight':200})['sub_bold'] is False
    _st = subtitle_style(_typo, (1080, 1920))
    assert 'FontName=Segoe UI' in _st and 'Italic=-1' in _st and 'Underline=-1' in _st
    assert 'Shadow=' in _st and 'Spacing=' in _st and 'Bold=-1' in _st
    assert _font_family_from_name('Arial Bold (TrueType)') == 'Arial'
    assert _font_family_from_name('Wingdings (TrueType)') is None
    assert _sanitize_font('x,FontSize=99') == 'Arial'
    assert len(SUB_FONTS) >= 30 and 'Segoe UI' in SUB_FONTS
    _fonts = available_subtitle_fonts()
    assert _fonts and _fonts[0]['name'] == 'Arial Narrow' and all(_FONT_NAME_RE.fullmatch(f['name']) for f in _fonts)
    import tempfile as _tf
    with _tf.TemporaryDirectory() as _td:
        _srt = Path(_td) / 't.srt'; _ass = Path(_td) / 't.ass'
        _srt.write_text('1\n00:00:00,000 --> 00:00:02,000\n'
                        'Dòng một ăâîșț rất dài để kiểm tra giãn dòng phụ đề\n'
                        'Dòng hai ĂÂÎȘȚ\n', encoding='utf-8')
        assert ass_from_srt(_srt, _ass, _typo, (1080, 1920))
        _txt = _ass.read_text(encoding='utf-8')
        assert '\\b700' in _txt and '\\pos(' in _txt and 'Segoe UI' in _txt
    import inspect; assert all('progress' in inspect.signature(f).parameters for f in (download,transcribe,translate,render))
    nc=_blur_chain('0:v','v0',0,.82,1,.15,normalize_render_options({'cover_strength':100}),'t')
    assert normalize_render_options({'cover_mode':'black'})['cover_mode']=='blur'
    assert normalize_render_options({'cover_mode':'noise_inpaint'})['cover_mode']=='blur'
    _manual = normalize_render_options({'cover_mode':'blur','cover_region':'custom',
        'cover_x':12.5,'cover_y':70,'cover_width':55,'cover_height':20})
    assert (_manual['cover_x'],_manual['cover_y'],_manual['cover_width'],_manual['cover_height']) == (12.5,70,55,20)
    _clamped = normalize_render_options({'cover_mode':'blur','cover_region':'custom',
        'cover_x':90,'cover_y':95,'cover_width':80,'cover_height':40})
    assert _clamped['cover_width'] == 10 and _clamped['cover_height'] == 5
    _preset = normalize_render_options({'cover_mode':'blur','cover_region':'bottom',
        'cover_x':30,'cover_width':20})
    assert (_preset['cover_x'],_preset['cover_width']) == (0,100)
    _manual_chain = _blur_chain('vsrc','v0',.125,.7,.55,.2,
        normalize_render_options({'cover_mode':'blur','cover_region':'custom','cover_blur':35,'cover_opacity':.6}),'manualtest',size=(1280,720))
    assert 'overlay=x=160:y=504' in _manual_chain and 'colorchannelmixer=aa=0.600' in _manual_chain
    assert normalize_render_options({'export_speed':'bad'})['export_speed']=='balanced'
    ao=normalize_render_options({'aspect_ratio':'9/16','aspect_mode':'crop','aspect_offset_x':999,'aspect_offset_y':-999})
    assert ao['aspect_ratio']=='9:16' and ao['aspect_mode']=='fill' and ao['aspect_offset_x']==50 and ao['aspect_offset_y']==-50
    assert aspect_output_size((1920,1080),{'aspect_ratio':'9:16'})==(1080,1920)
    assert aspect_output_size((576,1024),{'aspect_ratio':'16:9'})==(1024,576)
    assert aspect_output_size((1920,1080),{'aspect_ratio':'original'}) is None
    assert aspect_bar_fraction((540,960),{'aspect_ratio':'1:1','aspect_mode':'fit'}) > 0.35
    assert 'Nền mờ' in aspect_fit_warning((540,960),{'aspect_ratio':'1:1','aspect_mode':'fit'})
    assert normalize_render_options({})['aspect_mode']=='blur_pad'
    st=subtitle_style({'sub_size':15},(768,768)); assert 'PlayResX=768' in st and 'FontSize=40' in st and 'MarginV=37' in st and 'MarginL=31' in st and 'MarginR=31' in st and 'WrapStyle=0' in st
    for mode,needle in (('fit','pad=1080:1920'),('fill','crop=1080:1920'),('blur_pad','boxblur')):
        af,asz=aspect_filter('v0','v1',(1920,1080),{'aspect_ratio':'9:16','aspect_mode':mode,'aspect_offset_x':25})
        assert asz==(1080,1920) and needle in af and 'setsar=1' in af
    assert video_codec_args('libx264','balanced')[1:6]==['libx264','-preset','veryfast','-crf','20']
    _default_sub = normalize_render_options({})
    assert (_default_sub['sub_font'], _default_sub['sub_size'], _default_sub['sub_color'],
            _default_sub['sub_outline'], _default_sub['sub_bold'], _default_sub['sub_italic'],
            _default_sub['sub_weight'], _default_sub['sub_scale_x'], _default_sub['sub_box'],
            _default_sub['sub_position'], _default_sub['sub_margin_v']) == \
        ('Arial Narrow', 19, '#FFFFFF', 2, True, True, 900, 90, False, 'bottom', 14)
    for _size, _font, _outline in (((1080, 1920), 95, 10), ((1920, 1080), 95, 10), ((1080, 1080), 71, 8), ((768, 768), 51, 5)):
        _dst = subtitle_style({}, _size)
        for _needle in ('FontName=Arial Narrow', f'FontSize={_font}', 'PrimaryColour=&H00FFFFFF&',
                        'OutlineColour=&H00000000&', 'Bold=-1', 'Italic=-1', 'ScaleX=90',
                        'BorderStyle=1', f'Outline={_outline}', 'Shadow=0', 'Alignment=2'):
            assert _needle in _dst, (_size, _needle, _dst)
    assert 'MarginV=93' in subtitle_style({}, (1080, 1920))
    assert 'MarginV=52' in subtitle_style({}, (1920, 1080))
    import tempfile as _tf2
    with _tf2.TemporaryDirectory() as _td2:
        _srt2 = Path(_td2) / 'ro.srt'; _ass2 = Path(_td2) / 'ro.ass'
        _srt2.write_text('1\n00:00:00,000 --> 00:00:02,000\n'
                         'TE SIMȚI ÎMPINS DE LA SPATE DE GRIJI? ăâîșț ĂÂÎȘȚ\n',
                         encoding='utf-8')
        assert ass_from_srt(_srt2, _ass2, {}, (1920, 1080))
        _ro = _ass2.read_text(encoding='utf-8')
        assert 'Arial Narrow,95' in _ro and ',90,100,' in _ro and 'TE SIMȚI ÎMPINS' in _ro
    _douyin_url_unit_check()
    _compat_api_unit_check()
    _cookie_unit_check()
    _tts_fallback_unit_check()
    _watchdog_unit_check()
    _asr_unit_check()
    assert '-surfaces' in video_codec_args('h264_nvenc','fast') and '-async_depth' in video_codec_args('h264_qsv','fast')
    assert 'h264_nvenc' in video_codec_args('h264_nvenc','fast') and 'h264_qsv' in video_codec_args('h264_qsv','quality') and 'h264_amf' in video_codec_args('h264_amf','balanced')
    assert 'noise=' not in nc and 'chroma_radius=1' in nc and 'iw/' not in nc and 'trunc(iw*' not in nc
    many=[(i,i+1,0.05+(i%5)*0.18,0.05+(i//5)*0.12,0.08,0.03) for i in range(40)]
    merged=_merge_ocr_boxes(many); assert 0 < len(merged) <= 128
    simple=_simplify_ocr_boxes(many); assert 0 < len(simple) <= 32
    assert all(b[5] <= OCR_MAX_HEIGHT and b[4]*b[5] <= OCR_MAX_AREA for b in merged+simple)
    # Screenshot regression: a 65%-high union/face box and a guessed band are
    # rejected; only the actual subtitle line survives.
    screenshot=[(0,74,0,0,1,.65),(0,74,.22,.70,.56,.09),(0,74,.18,.82,.64,.055)]
    assert len(_merge_ocr_boxes(screenshot))==2 and max(b[5] for b in _merge_ocr_boxes(screenshot)) <= .09
    # Build #52 packaged sample: RapidOCR raw box is 465x30 on 960x240
    # (h=12.5%); the old flat 11% cap discarded a correctly detected line.
    _tall = _sanitize_ocr_box((0,1,92/960,142/240,465/960,30/240),
                              score=OCR_DET_ONLY_SCORE, sensitivity=50)
    assert _tall is not None and _tall[5] > OCR_MAX_HEIGHT, _tall
    assert len(_merge_ocr_boxes([(0,1,92/960,142/240,465/960,30/240)])) == 1
    assert _expand_ocr_line_box(_tall)[5] >= _tall[5]
    # The exception is caption-only: tall mid-frame / near-full-width /
    # low-evidence bands are still rejected.
    assert _sanitize_ocr_box((0,1,.25,.42,.50,.125), score=.91) is None
    assert _sanitize_ocr_box((0,1,.05,.72,.90,.125), score=.91) is None
    assert _sanitize_ocr_box((0,1,92/960,142/240,465/960,30/240),
                             score=.80) is None
    assert _sanitize_ocr_box((0,1,.2,.2,.5,.4)) is None
    assert _sanitize_ocr_box((0,1,.1,.8,.8,.05),score=.60,text='phụ đề gốc',sensitivity=70) is None
    assert _sanitize_ocr_box((0,1,.1,.8,.8,.05),score=.95,text='!!!',sensitivity=70) is None
    distant=_merge_ocr_boxes([(0,2,.1,.05,.5,.04),(0,2,.1,.85,.5,.04)])
    assert len(distant)==2 and all(b[5] <= .05 for b in distant)
    det=_ocr_detections_from_result([
        ([[100,600],[700,600],[700,640],[100,640]],'phụ đề gốc',.96),
        ([[200,50],[700,50],[700,450],[200,450]],'khuôn mặt',.99),
        ([[100,100],[700,250],[650,300],[50,150]],'skewed text',.99),
    ],960,720,sensitivity=70,t0=0,t1=1)
    assert len(det)==1 and det[0][5] < .08, det
    clustered=_cluster_ocr_detections(
        det+_ocr_detections_from_result([([[100,600],[700,600],[700,640],[100,640]],'câu tiếp theo',.94)],960,720,sensitivity=70,t0=1,t1=2)
        +_ocr_detections_from_result([([[300,100],[600,100],[600,180],[300,180]],'false face',.72)],960,720,sensitivity=70,t0=0,t1=1),
        interval=1,duration=10)
    assert len(clustered)==1 and clustered[0][3] > .75, clustered
    transformed=transform_ocr_box_to_output((0,1,.18,.45,.64,.06),(576,1024),{'aspect_ratio':'1:1','aspect_mode':'fill'})
    assert transformed and .35 < transformed[0][3] < .55 and transformed[1] > .9, transformed
    assert transform_ocr_box_to_output((0,1,.18,.90,.64,.06),(576,1024),{'aspect_ratio':'1:1','aspect_mode':'fill'}) is None
    ocr_chain=_blurred_cover_chain('vsrc','v0',[(0,4,.6192,.2188,.1856,.057),(0,75,.516,.6467,.0658,.0371)],normalize_render_options({'cover_strength':100}),(1280,720),tag='ocr',ocr=True)
    # Perf regression: no per-pixel geq, no full-res blurred branch split;
    # patches crop from the low-res branch and feather via an alpha mask.
    assert 'geq=' not in ocr_chain and 'alphamerge' in ocr_chain and 'alphaextract' in ocr_chain
    assert 'scale=32:18' in ocr_chain and 'scale=1280:720' not in ocr_chain
    # Uneven-length lines at one baseline: each time segment keeps its own
    # exact width -- long line fully covered, short line not over-covered,
    # and fragments merge only within the same time/baseline.
    def _det(t,x,w,score=.95):
        return [t,t+1,x,.82,w,.045,((t,t+1),),score,'line']
    uneven=_cluster_ocr_detections(
        [_det(0,.14,.72),_det(1,.14,.72),          # long line, t=0-2
         _det(2,.38,.24),_det(3,.38,.24),          # short line, t=2-4
         _det(4,.10,.80),_det(5,.10,.80)],         # longest line, t=4-6
        interval=1,duration=6)
    assert len(uneven)==3, uneven
    by_time=sorted(uneven,key=lambda b:b[0])
    assert by_time[0][2]<=.145 and by_time[0][2]+by_time[0][4]>=.855, by_time
    assert by_time[1][4]<=.27 and by_time[1][2]>=.36, by_time  # short stays short
    assert by_time[2][2]<=.105 and by_time[2][2]+by_time[2][4]>=.895, by_time
    assert all(b[1]-b[0]<=4.01 for b in by_time), by_time  # exact widths; intervals padded 0.75-sample
    frag=_merge_ocr_boxes([(0,1,.14,.82,.20,.045),(0,1,.40,.82,.20,.045),
                           (0,1,.66,.82,.20,.045),(2,3,.38,.82,.24,.045)])
    assert len(frag)==2, frag  # same-time fragments merge; later short line separate
    assert max(b[4] for b in frag)>=.72 and min(b[4] for b in frag)<=.25, frag
    expanded=_expand_ocr_line_box((0,1,.14,.82,.72,.045),100)
    assert expanded[2]<.14 and expanded[2]+expanded[4]>.86 and expanded[4]<=.80, expanded  # exact zone, no band
    assert _expand_ocr_line_box((0,1,.38,.82,.24,.045),0)[4]==.24
    assert normalize_render_options({'cover_padding':999})['cover_padding']==200
    # Rendered-video regression: wide mid-frame band over face/torso is
    # rejected, small bottom-zone original subtitle is kept, boxes do not
    # persist across scene cuts/gaps, simultaneous blur area is capped.
    assert _sanitize_ocr_box((0,1,.05,.38,.90,.09),score=.97,text='wide band',sensitivity=50) is None
    assert _sanitize_ocr_box((0,1,.20,.72,.60,.045),score=.70,text='Original Untertitel',sensitivity=50) is not None
    cut_boxes=_cluster_ocr_detections([_det(0,.20,.60),_det(1,.20,.60),_det(10,.20,.60),_det(11,.20,.60)],interval=1,duration=20,scene_cuts=(5.0,))
    assert cut_boxes and all(not (a<5<z) for b in cut_boxes for a,z in _box_intervals(b)), cut_boxes
    assert all(z-a<=4.01 for b in cut_boxes for a,z in _box_intervals(b)), cut_boxes
    q=ocr_cover_quality([(0,1,.05,.7,.9,.1),(0,1,.05,.82,.9,.1)])
    assert q['max_area']>=.18 and q['warnings'], q
    assert _expand_ocr_line_box((0,1,.02,.7,.9,.1),200)[4]<=.995
    _dd=_dedupe_detections([(0,1,.1,.8,.5,.05,(),.7,'a'),(0,1,.11,.8,.5,.05,(),.95,'b')])
    assert len(_dd)==1 and _dd[0][8]=='b'
    # Cover contract regression: OCR cover is inpaint-plate or FAIL.
    # With boxes found but inpaint unavailable, render must raise the
    # quality gate (never export uncovered, never OCR blur band).
    _saved={k:globals()[k] for k in ('_render_once','choose_video_encoder','ocr_segments_cached','inpaint_ocr_source','validate_burned_subtitles')}
    _attempts=[]
    def _fake_render_once(*args,**kwargs):
        oo=args[5] if len(args)>5 else kwargs.get('options') or {}
        _attempts.append((oo.get('_cover_stage'),oo.get('cover_mode'),kwargs.get('encoder')))
        return 'ok'
    try:
        globals()['_render_once']=_fake_render_once
        globals()['choose_video_encoder']=lambda options=None:'h264_nvenc'
        globals()['ocr_segments_cached']=lambda *a,**k:[(0,4,.2,.82,.6,.05)]
        globals()['inpaint_ocr_source']=lambda *a,**k:None
        globals()['validate_burned_subtitles']=lambda *a,**k:{'sampled':1,'passed':1,'evidence':[0.01]}
        try:
            render('/tmp','in.mp4','voice.wav','sub.srt','out.mp4',{'cover_mode':'ocr_bbox'})
            raise AssertionError('uncovered OCR export must fail the gate')
        except QualityGateError:
            pass
        assert _attempts==[],_attempts
        # With a cleaned plate source, exactly one inpaint stage is tried.
        _attempts.clear()
        globals()['inpaint_ocr_source']=lambda *a,**k:'cleaned.mp4'
        import tempfile as _tf, os as _os
        with _tf.TemporaryDirectory() as _td:
            open(_os.path.join(_td,'cleaned.mp4'),'wb').write(b'x')
            open(_os.path.join(_td,'sub.srt'),'w',encoding='utf-8').write('1\n00:00:00,000 --> 00:00:01,000\nXin chào\n')
            assert render(_td,'in.mp4','voice.wav','sub.srt','out.mp4',{'cover_mode':'ocr_bbox'})=='ok'
        assert _attempts[0][0]=='inpaint' and all(a[1]=='none' for a in _attempts),_attempts
    finally:
        globals().update(_saved)
    _ocr_scan_unit_check()
    _inpaint_unit_check()
    return f"{len(VOICES)} ngôn ngữ × 2 giới × {len(VOICE_PROFILES)} phong cách; nhạc/phụ đề/che chữ/tỉ lệ khung đạt"


def _asr_unit_check():
    """Model/device selection and CUDA->CPU fallback without downloading."""
    assert WHISPER_MODELS[:2] == ('large-v3-turbo', 'distil-large-v3')
    assert _asr_attempts('large-v3-turbo', 1, {'int8_float16', 'float16'}) == [
        ('cuda', 'int8_float16'), ('cuda', 'float16'), ('cpu', 'int8')]
    assert _asr_attempts('small', 0, ()) == [('cpu', 'int8')]
    assert _asr_attempts('large-v3', 1, {'float16'}) == [
        ('cuda', 'float16'), ('cpu', 'int8')]
    assert _is_cuda_failure(RuntimeError('Library cublas64_12.dll is not found'))
    assert _effective_whisper_model('small', 1) == 'large-v3-turbo'
    assert _effective_whisper_model('large-v3-turbo', 0) == 'small'
    assert _effective_whisper_model('small', 0) == 'small'
    # Slim bundle: only wanted inference DLLs are extracted from wheels;
    # headers, import libs and *_train* DLLs never reach the cache/bundle.
    assert _cuda_wheel_member('cublas', 'nvidia/cublas/bin/cublas64_12.dll')
    assert not _cuda_wheel_member('cudnn', 'nvidia/cudnn/bin/cudnn_ops_train64_9.dll')
    assert not _cuda_wheel_member('cudnn', 'nvidia/cudnn/include/cudnn.h')
    assert not _cuda_wheel_member('cublas', 'nvidia/cublas/lib/cublas.lib')
    assert all(len(v) == 64 for _l, _u, v in _CUDA_WHEELS)
    import tempfile as _tf
    with _tf.TemporaryDirectory() as _td:
        assert not _cuda_dlls_present(_td)
        for _lib, _names in _CUDA_DLLS.items():
            _d = Path(_td) / 'nvidia' / _lib / 'bin'; _d.mkdir(parents=True)
            for _n in _names:
                (_d / _n).write_bytes(b'x')
        assert _cuda_dlls_present(_td)
    assert not _is_cuda_failure(RuntimeError('Không nhận ra lời nói nào'))
    # Fake model: CUDA load fails, CPU succeeds; distil forces English.
    saved = {k: globals()[k] for k in ('_load_whisper_model', '_register_cuda_dll_dirs',
                                       '_cuda_dlls_present', '_ensure_cuda_dlls', '_cuda_device_info',
                                       '_model', '_model_key')}
    old_env = os.environ.get('WHISPER_MODEL')
    calls = []
    class _Seg:
        start, end, text = 0.0, 1.0, 'hello'
    class _Info:
        duration, language = 1.0, 'en'
    class _Fake:
        def transcribe(self, path, **kwargs):
            calls.append(kwargs)
            return iter([_Seg()]), _Info()
    def fake_load(name, device, compute):
        calls.append((name, device, compute))
        if device == 'cuda':
            raise RuntimeError('Could not locate cudnn_ops64_9.dll')
        return _Fake()
    try:
        globals()['_register_cuda_dll_dirs'] = lambda: []
        globals()['_cuda_dlls_present'] = lambda *a: True  # no download in tests
        globals()['_cuda_device_info'] = lambda: (1, {'int8_float16', 'float16'})
        globals()['_load_whisper_model'] = fake_load
        # Pretend CUDA exists by monkeypatching attempts through env-independent
        # path: temporarily replace _asr_attempts as transcribe resolves it.
        saved_attempts = globals()['_asr_attempts']
        globals()['_asr_attempts'] = lambda *a, **k: [
            ('cuda', 'int8_float16'), ('cpu', 'int8')]
        try:
            os.environ['WHISPER_MODEL'] = 'distil-large-v3'
            segs, lang = transcribe('x.mp4')
        finally:
            globals()['_asr_attempts'] = saved_attempts
        assert lang == 'en' and segs[0]['text'] == 'hello'
        assert calls[0] == ('distil-large-v3', 'cuda', 'int8_float16')
        assert calls[1] == ('distil-large-v3', 'cpu', 'int8')
        assert calls[2]['language'] == 'en' and calls[2]['vad_filter'] is True
        assert calls[2]['beam_size'] == 1  # CPU fallback path
        assert calls[2]['condition_on_previous_text'] is False
    finally:
        globals().update(saved)
        if old_env is None:
            os.environ.pop('WHISPER_MODEL', None)
        else:
            os.environ['WHISPER_MODEL'] = old_env


def _tts_fallback_unit_check():
    """Giọng nam Romania: Edge chỉ thử Emil; Piper offline đứng trước gTTS,
    gTTS (khi Piper tắt) phải hạ pitch và cảnh báo rõ."""
    import tempfile
    saved = {k: globals()[k] for k in ('_synth_once', '_gtts_once', '_valid_audio', '_tts_pause', '_pitch_shift_audio', '_validate_tts_clip')}
    edge_calls, gtts_calls, pitch_calls, logs = [], [], [], []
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
        globals()['_pitch_shift_audio'] = lambda out, factor=0.82: pitch_calls.append((str(out), factor))
        globals()['_valid_audio'] = lambda p: Path(p).is_file() and Path(p).stat().st_size >= 1024
        # Fake clips are not real audio; clip decode-validation is covered
        # with real synthetic media in qa_check, not this gender-logic check.
        globals()['_validate_tts_clip'] = lambda p, text, label='': 1.0
        globals()['_tts_pause'] = lambda: None
        _old_piper = os.environ.get('PIPER_FALLBACK')
        os.environ['PIPER_FALLBACK'] = '0'  # nhánh gTTS thuần bên dưới
        state = _tts_job_state()
        male = _voice_candidates('ro', 'male')
        assert male == ['ro-RO-EmilNeural'], male
        with tempfile.TemporaryDirectory() as td:
            for i in range(5):
                # Cố tình truyền cả Alina như caller cũ để chứng minh bộ lọc giới.
                used = synth(f'Propoziția {i + 1}.', male[0], Path(td) / f'{i}.mp3',
                             tries=2, voices=list(VOICES['ro']), log=logs.append,
                             label=f'Lồng tiếng câu {i + 1}/5', lang='ro',
                             prefer_gtts=state, gender='male')
                assert used == {'gtts-ro-male-pitch'}, used
                logs.append(f'Lồng tiếng {i + 1}/5 câu')
            cached = Path(td) / 'cached.mp3'; cached.write_bytes(b'x' * 2048)
            assert synth('Cache.', male[0], cached, voices=male, lang='ro',
                         prefer_gtts=state, cached_voice='gtts-ro-male-pitch',
                         gender='male') == {'gtts-ro-male-pitch'}
            # Cache nữ cũ dưới lựa chọn nam phải bị loại và tạo lại.
            stale = Path(td) / 'stale.mp3'; stale.write_bytes(b'x' * 2048)
            assert synth('Stale.', male[0], stale, voices=male, lang='ro',
                         prefer_gtts=state, cached_voice='ro-RO-AlinaNeural',
                         gender='male') == {'gtts-ro-male-pitch'}
        assert edge_calls == ['ro-RO-EmilNeural'] * 4, edge_calls  # proper Edge retry before backend lock
        assert gtts_calls == ['ro'] * 6, gtts_calls
        assert len(pitch_calls) == 6 and all(f == 0.82 for _, f in pitch_calls), pitch_calls
        assert state['prefer_gtts'] is True and state['fallback_logged'] is True, state
        fallback_logs = [x for x in logs if 'CẢNH BÁO GIỌNG' in x]
        assert len(fallback_logs) == 1 and 'hạ pitch' in fallback_logs[0], logs
        assert sum(bool(re.fullmatch(r'Lồng tiếng \d+/5 câu', x)) for x in logs) == 5, logs
        # Piper bật: Edge hỏng -> Piper Mihai offline, không chạm gTTS.
        if _old_piper is None:
            os.environ.pop('PIPER_FALLBACK', None)
        else:
            os.environ['PIPER_FALLBACK'] = _old_piper
        _saved_piper = globals()['_piper_chunk']
        globals()['_piper_chunk'] = lambda text, lang, out, log, label, state=None, gender='male': (
            Path(out).write_bytes(b'x' * 2048), PIPER_MARKER)[1] \
            if _piper_applicable(lang, gender) else None
        try:
            _gtts_before = len(gtts_calls)
            with tempfile.TemporaryDirectory() as td:
                _st2 = _tts_job_state()
                used = synth('Propoziția piper.', male[0], Path(td) / 'p.mp3',
                             tries=2, voices=male, log=logs.append, lang='ro',
                             prefer_gtts=_st2, gender='male')
                assert used == {PIPER_MARKER}, used
                assert len(gtts_calls) == _gtts_before  # Piper trước gTTS
        finally:
            globals()['_piper_chunk'] = _saved_piper
        # Mọi ngôn ngữ/giới/profile: candidate không bao giờ lẫn giới.
        for lang in VOICES:
            for gender in ('female', 'male'):
                for profile in VOICE_PROFILES:
                    cand = _voice_candidates(lang, gender, profile=profile)
                    assert cand and all(_voice_gender(lang, v) == gender for v in cand), (lang, gender, profile, cand)
    finally:
        time.sleep = _real_sleep
        globals().update(saved)


RENDER_STALL_TIMEOUT = 25.0

class CancelledError(RuntimeError):
    """User cancel: never treated as encoder failure / never retried."""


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

def _run_ffmpeg_progress(cmd, cwd, dur, progress=None, log=None, encoder='ffmpeg', stall_timeout=RENDER_STALL_TIMEOUT, checkpoint=None):
    """Chạy FFmpeg với watchdog theo frame/out_time thật.

    Heartbeat vẫn gọi progress cùng mốc để UI bỏ ETA cũ khi đứng; log chỉ ghi
    khi có tiến triển và tối đa mỗi 15 giây, tránh spam như ảnh chụp lỗi.
    """
    import queue, threading
    from collections import deque
    proc=subprocess.Popen(cmd,cwd=cwd,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                          text=True,**hidden_subprocess_kwargs())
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
    try:
        return _ffmpeg_progress_loop(proc, lines, errors, stats, dur, progress, log, encoder, stall_timeout, started, checkpoint=checkpoint)
    except BaseException:
        _terminate_process(proc)  # cancel/pause must not orphan FFmpeg
        raise


def _ffmpeg_progress_loop(proc, lines, errors, stats, dur, progress, log, encoder, stall_timeout, started, checkpoint=None):
    import queue
    last_advance=started; last_log=started
    best_frame=-1; best_sec=-1.0; last_reported=-1.0; last_heartbeat=started; logged_advance=False
    while True:
        try:
            line=lines.get(timeout=0.25)
        except queue.Empty:
            line=''
        now=time.monotonic()
        if checkpoint:
            # Pause/cancel every loop turn (0.25s), not only when FFmpeg
            # emits progress or the 5s heartbeat fires: a stalled encode
            # previously ignored cancel until the stall watchdog.
            checkpoint()
        if line is None:
            break
        if line and '=' in line:
            k,v=line.strip().split('=',1); stats[k]=v
            frame,sec=_ffmpeg_progress_position(stats,best_frame,best_sec)
            if frame>best_frame or sec>best_sec+0.05:
                best_frame=max(best_frame,frame); best_sec=max(best_sec,sec); last_advance=now
                if progress and (best_sec-last_reported>=0.25 or best_sec>=dur):
                    last_reported=best_sec; last_heartbeat=now
                    progress(min(1,best_sec/dur),round(min(best_sec,dur),1),round(dur,1),f"giây · {encoder} · {stats.get('fps','?')} fps · {stats.get('speed','?')} · khung {max(0,best_frame)}")
                if log and now-last_log>=15:
                    last_log=now; logged_advance=True
                    log(f"Đang xuất ({encoder}): {stats.get('fps','?')} fps, tốc độ {stats.get('speed','?')}, khung {best_frame}, {min(best_sec,dur):.1f}/{dur:.1f} giây.")
        if progress and now-last_heartbeat>=5:
            last_heartbeat=now
            sec=max(0.0,best_sec)
            progress(min(1,sec/dur),round(min(sec,dur),1),round(dur,1),f"giây · {encoder} · {stats.get('fps','?')} fps · {stats.get('speed','?')} · khung {max(0,best_frame)}")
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

def _render_once(job_dir, source_name, wav_name, srt_name, out_name, options=None, progress=None, log=None, encoder=None, checkpoint=None):
    """Chạy ffmpeg trong thư mục job; options=None giữ nguyên hành vi cũ.

    Nhạc nền (music_enabled + music_file trong thư mục job): lặp tới hết video,
    fade in/out, ducking sidechain dưới giọng đọc khi bật music_ducking.
    Mọi số đều đã kẹp khoảng ở normalize_render_options nên filter an toàn.
    """
    import re
    o = normalize_render_options(options)
    if srt_name and not re.fullmatch(r'[A-Za-z0-9_.-]+', srt_name):
        raise ValueError('Tên file phụ đề không hợp lệ.')
    if srt_name:
        # Subtitles were requested (an SRT was passed in): it must contain
        # at least one readable cue in strict UTF-8. The old '-->' substring
        # check (errors ignored) let an empty-body or broken-encoding SRT
        # export with no/garbled subtitles and still complete. Callers
        # with genuinely speechless video must not pass an SRT.
        validate_subtitle_file(Path(job_dir) / srt_name)
    music = bool(o['music_enabled'] and o['music_file']
                 and (Path(job_dir) / o['music_file']).is_file())
    if o['music_enabled'] and not music:
        raise RuntimeError('Đã bật nhạc nền nhưng không tìm thấy file nhạc. Hãy chọn lại file nhạc.')
    if wav_name and not (Path(job_dir) / wav_name).is_file():
        raise QualityGateError('Lồng tiếng đã bật nhưng thiếu file giọng đọc; '
                               'không xuất video thiếu giọng.')
    threads = _thread_alloc()['export']  # filter+x264 share the budget
    cmd = ['ffmpeg', '-y', '-v', 'error', '-threads', str(threads), '-filter_complex_threads', str(threads), '-i', source_name]
    _src_probe = probe_media(Path(job_dir) / source_name)
    _vindex = _src_probe.get('vindex')
    _aindex = _src_probe.get('aindex')
    main_idx = None
    if wav_name:
        cmd += ['-i', wav_name]; main_idx = 1
    elif music and _aindex is None:
        cmd += ['-f', 'lavfi', '-i', 'anullsrc=channel_layout=stereo:sample_rate=44100']
        main_idx = 1
    music_idx = None
    if music:
        music_idx = 2 if main_idx == 1 else 1
        cmd += ['-stream_loop', '-1', '-i', o['music_file']]
    cover = o['cover_mode'] != 'none'
    aspect = o['aspect_ratio'] != 'original'
    # Stream-copy only allowlisted codecs (P1-7): HEVC/VP9/AV1 video or
    # DTS/TrueHD audio copied into the .mp4 completes as a black/silent
    # file on common players. Non-allowlisted video forces the encode
    # graph even for dub-only jobs; non-allowlisted audio re-encodes to
    # AAC while an allowlisted video may still copy.
    _src_info = _src_probe
    _vcopy = _video_copy_allowed(_src_info.get('vcodec'))
    _acopy = _audio_copy_allowed(_src_info.get('acodec'))
    chains = []
    if cover or srt_name or aspect or not _vcopy:
        size = _video_size(Path(job_dir) / source_name)
        # Normalize timestamps before split/overlay enable so t=0 is the first
        # frame even when the source container starts at a nonzero PTS.
        # The largest real video stream, the same one admission and
        # _video_size measured -- [0:v]/0:v:0 took the FIRST stream,
        # so a multi-stream source rendered its small preview track.
        _vsel = f'0:{_vindex}' if _vindex is not None else '0:v'
        chain = f'[{_vsel}]settb=AVTB,setpts=PTS-STARTPTS[vsrc]'
        x, y = o['cover_x'] / 100, o['cover_y'] / 100
        w, h = o['cover_width'] / 100, o['cover_height'] / 100
        stage = o.get('_cover_stage') or 'detailed'
        if o['cover_mode'] == 'blur':
            if not size: raise RuntimeError('Không đọc được kích thước video để che text gốc.')
            chain += ';' + _blurred_cover_chain(
                'vsrc', 'v0', [(0, 0, x, y, w, h)], o, size, tag='manual', use_enable=False)
        elif o['cover_mode'] == 'ocr_bbox':
            # OCR cover is applied by the inpaint pre-pass on the cleaned
            # source; the export graph itself never blurs OCR boxes (that
            # chain produced the broad band).  Reaching here means the
            # cleaned source is in use or cover was unavailable.
            chain += ';[vsrc]null[v0]'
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
        out_size = asize or size
        sub_file, sub_style = srt_name, subtitle_style(o, out_size)
        if srt_name:
            # No silent style downgrade: the SRT force_style fallback
            # drops the requested weight/line-spacing/paging (and its
            # PlayRes style can push glyphs off-frame, failing pixel
            # proof with a misleading "change colour" error). ASS
            # generation is a pure text transform; its failure is a
            # real error and must fail the job by name.
            try:
                _ass_ok = ass_from_srt(Path(job_dir) / srt_name,
                                       Path(job_dir) / 'subtitles.ass',
                                       o, out_size)
            except Exception as exc:
                raise QualityGateError(
                    f'Không tạo được phụ đề ASS theo kiểu chữ đã chọn '
                    f'({type(exc).__name__}: {exc}); không xuất video '
                    'sai kiểu phụ đề. Bấm Thử lại.') from exc
            if not _ass_ok:
                raise QualityGateError(
                    'Không tạo được phụ đề ASS từ file phụ đề; không '
                    'xuất video sai kiểu phụ đề. Bấm Thử lại.')
            sub_file, sub_style = 'subtitles.ass', None
        if sub_file and out_size:
            chain += f";[{base}]subtitles={sub_file}:original_size={out_size[0]}x{out_size[1]}"
            chain += f":force_style='{sub_style}'[vtmp]" if sub_style else '[vtmp]'
        elif sub_file:
            chain += f";[{base}]subtitles={sub_file}:force_style='{sub_style}'[vtmp]"
        else:
            chain += f';[{base}]null[vtmp]'
        chain += ';[vtmp]setpts=PTS-STARTPTS[vout]'
        chains.append(chain)
        if not encoder or encoder == 'copy':
            encoder = choose_video_encoder(o)
        vmap, vcodec = '[vout]', video_codec_args(encoder, o['export_speed'])
    else:
        encoder = 'copy'
        vmap = f'0:{_vindex}' if _vindex is not None else '0:v:0'
        vcodec = ['-c:v', 'copy']
    if music:
        dur = max(0.5, duration(Path(job_dir) / source_name))
        _main_stream = None
        if main_idx is None and _aindex is not None:
            _main_stream = f'0:{_aindex}'
        achain = music_audio_filter(o, dur, main_idx, music_idx,
                                    main_stream=_main_stream)
        chains.append(achain)
        amap, acodec = '[aout]', ['-c:a', 'aac', '-b:a', '160k']
    else:
        amap = ('1:a:0' if wav_name
                else f'0:{_aindex}' if _aindex is not None else '0:a?')
        acodec = (['-c:a', 'aac', '-b:a', '160k']
                  if wav_name or not _acopy else ['-c:a', 'copy'])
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
        warning = aspect_fit_warning(size, o) if 'size' in locals() else ''
        if warning: log(warning)
        log(f"Xuất video một lượt: encoder={encoder}, chế độ={mode}, tỉ lệ={o['aspect_ratio']}/{o['aspect_mode']}, luồng lọc={threads}" + (' (copy stream, không encode lại).' if encoder=='copy' else '.'))
        if srt_name and 'out_size' in locals() and out_size:
            # Effective subtitle size on the real output canvas, so a
            # screenshot/log pair proves the setting that actually ran.
            _scale = max(0.5, (out_size[0] * out_size[1]) ** 0.5 / 288.0)
            log(f"Phụ đề: cỡ cài {o['sub_size']} -> {max(10, round(o['sub_size'] * _scale))}px "
                f"trên khung xuất {out_size[0]}x{out_size[1]}, font {o['sub_font']}, đậm {o['sub_weight']}.")
        log('Lệnh FFmpeg (đã ẩn tên file): ' + _sanitized_ffmpeg_cmd(cmd))
    cmd[1:1]=['-progress','pipe:1','-nostats']
    _run_ffmpeg_progress(cmd, job_dir, source_dur, progress=progress, log=log, encoder=encoder, checkpoint=checkpoint)



def render(job_dir, source_name, wav_name, srt_name, out_name, options=None, progress=None, log=None, checkpoint=None):
    """Export: exact subtitle-zone inpaint plate, or no cover -- never a band.

    OCR cover has exactly one path: the inpainted cleaned source.  The old
    detailed/simple FFmpeg blur stages produced the broad smear across
    faces/bodies in real renders and are removed; if inpainting is
    unavailable the export proceeds uncovered with a clear warning rather
    than degrading the picture.  Manual blur (user-drawn region) is
    unchanged.  Encoder fallback/watchdog behaviour is unchanged.
    """
    o = normalize_render_options(options)
    # A non-allowlisted source video codec (HEVC/VP9/AV1/unprobeable)
    # must re-encode even when nothing else needs the filter graph;
    # 'copy' here would ship an unplayable MP4 as completed (P1-7).
    _vcopy = _video_copy_allowed(
        probe_media(Path(job_dir) / source_name).get('vcodec'))
    needs_encode = bool(srt_name or o['cover_mode'] != 'none'
                        or o['aspect_ratio'] != 'original' or not _vcopy)
    chosen = choose_video_encoder(o) if needs_encode else 'copy'
    ocr_segs = None
    if o['cover_mode'] == 'ocr_bbox':
        ocr_segs = o.get('_ocr_segments')
        if ocr_segs is None:
            ocr_segs = ocr_segments_cached(job_dir, source_name, o, log=log)
    cleaned = o.get('_cleaned_source')
    if cleaned and not (Path(job_dir) / cleaned).is_file():
        cleaned = None
    if not cleaned and o['cover_mode'] == 'ocr_bbox' and ocr_segs and not o.get('_disable_inpaint'):
        try:
            cleaned = inpaint_ocr_source(
                job_dir, source_name, ocr_segs, o, log=log,
                progress=(lambda f: progress(f * 0.3)) if progress else None)
        except CancelledError:
            raise
        except Exception as exc:
            raise QualityGateError(
                f'Che text gốc thất bại ({type(exc).__name__}: {exc}); '
                'không xuất video còn chữ gốc.') from exc
    if o['cover_mode'] == 'ocr_bbox':
        if cleaned:
            # No uncovered fallback stage: if the cleaned-source export
            # stalls/fails on every encoder the job FAILS instead of
            # completing with original text visible.
            stages = [('inpaint', 'none', cleaned)]
        elif ocr_segs:
            raise QualityGateError(
                f'Che text gốc không hoàn thành cho {len(ocr_segs)} vùng chữ; '
                'không xuất video còn chữ gốc. Thử lại để che tiếp.')
        else:
            if log:
                log('OCR không phát hiện chữ gốc nào; xuất không cần che.')
            stages = [('none', 'none', source_name)]
    elif o['cover_mode'] == 'blur':
        stages = [('detailed', 'blur', source_name)]
    else:
        stages = [('none', 'none', source_name)]
    last = None
    for stage_index, (stage, cover_mode, stage_source) in enumerate(stages):
        stalled = set()  # reset per stage so simpler/no-cover graphs get tried
        encoder_iter = iter([chosen]) if chosen == 'copy' else _encoder_sequence(chosen)
        for encoder in encoder_iter:
            if encoder in stalled:
                continue
            oo = dict(o); oo['cover_mode'] = cover_mode; oo['_cover_stage'] = stage
            if ocr_segs is not None: oo['_ocr_segments'] = ocr_segs
            try:
                if checkpoint:
                    checkpoint()
                result = _render_once(job_dir, stage_source, wav_name, srt_name, out_name,
                                    oo, progress, log=log, encoder=encoder,
                                    checkpoint=checkpoint)
                if srt_name:
                    # Pixel proof before this stage may succeed: an SRT
                    # gate + output gate never looked at the picture, so
                    # a render that dropped the subtitles filter still
                    # completed. Gate failure is not an encoder failure.
                    try:
                        _cues = _parse_srt_strict(
                            (Path(job_dir) / srt_name).read_text('utf-8'))
                    except Exception as exc:
                        raise QualityGateError(
                            f'Không đọc được phụ đề để chứng minh đã burn: '
                            f'{exc}') from exc
                    # Reference = the exact stage source (cleaned when
                    # inpainted, else original); validate replays the
                    # blur/aspect graph on it, so the diff isolates
                    # burned glyphs from uncovered original text.
                    _proof = validate_burned_subtitles(
                        Path(job_dir) / out_name, _cues, oo,
                        reference_path=Path(job_dir) / stage_source)
                    if log:
                        log(f"Kiểm tra phụ đề đã burn đạt: "
                            f"{_proof['passed']}/{_proof['sampled']} khung mẫu "
                            'có chữ phụ đề.')
                if checkpoint:
                    checkpoint()
                return result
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
            except (CancelledError, QualityGateError):
                raise  # gate/cancel failures are not encoder failures
            except Exception as e:
                last = e
                if log:
                    detail = re.sub(r'\s+', ' ', str(e)).strip()[:220]
                    log(f"Xuất bằng {encoder} chưa được ({detail}), tự thử encoder dự phòng.")
    raise RuntimeError('Xuất video thất bại. Hãy thử lại; nếu vẫn lỗi, đổi kiểu che text gốc hoặc tắt che text.') from last

def _encoder_sequence(chosen):
    yield chosen
    yield from fallback_video_encoders(chosen)
