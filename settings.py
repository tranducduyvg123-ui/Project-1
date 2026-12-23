"""Cài đặt của người dùng, lưu trong thư mục dữ liệu của app."""
import json, os
from pathlib import Path

try:
    from . import paths
except ImportError:  # flat-root regression/source run
    import paths

FILE = paths.DATA_DIR / 'config.json'
WHISPER_MODELS = ['large-v3-turbo', 'distil-large-v3', 'tiny', 'base', 'small', 'medium', 'large-v3']
PROVIDERS = ('anthropic', 'gemini', 'openai', 'deepseek', 'openrouter', 'custom')
DEFAULTS = {'provider': 'anthropic', 'api_key': '', 'gemini_api_key': '', 'openai_api_key': '',
            'deepseek_api_key': '', 'openrouter_api_key': '', 'custom_api_key': '',
            'whisper_model': 'large-v3-turbo', 'claude_model': 'claude-sonnet-5-5',
            'gemini_model': 'gemini-2.5-flash', 'openai_model': 'gpt-4o-mini',
            'deepseek_model': 'deepseek-flash', 'openrouter_model': 'openai/gpt-4o-mini',
            'custom_model': '', 'custom_base_url': '', 'output_dir': '', 'voice_gender': 'female',
            'cookie_source': 'none', 'cookie_profile': 'Default',
            'whisper_turbo_migrated': False}
_cfg = {}
_key_from_config = False
_keys_from_config = set()


def load():
    global _cfg
    _cfg = {}
    for candidate in (FILE, FILE.with_suffix('.json.bak')):
        try:
            loaded = json.loads(candidate.read_text('utf-8'))
            if isinstance(loaded, dict):
                _cfg = loaded
                break
        except Exception:
            continue
    for _k, _v in list(_cfg.items()):
        if _k in DEFAULTS and not isinstance(_v, type(DEFAULTS[_k])):
            _cfg[_k] = DEFAULTS[_k]
    # Di trú cấu hình cũ: khóa Gemini (AIza...) hoặc tên model Gemini nhập nhầm ở ô Claude.
    if str(_cfg.get('api_key', '')).startswith('AIza') and not _cfg.get('gemini_api_key'):
        _cfg['gemini_api_key'] = _cfg.pop('api_key'); _cfg['provider'] = 'gemini'
    if 'gemini' in str(_cfg.get('claude_model', '')).lower():
        _cfg.setdefault('provider', 'gemini'); _cfg.setdefault('gemini_model', 'gemini-2.5-flash')
        _cfg['claude_model'] = DEFAULTS['claude_model']
    if str(_cfg.get('deepseek_model', '')).strip() in ('deepseek-chat', 'deepseek-reasoner'):
        _cfg['deepseek_model'] = 'deepseek-flash'
    # One-time performance migration: configs created before GPU ASR often
    # still pin small/base, forcing minutes of CPU transcription on an NVIDIA
    # laptop. Move those legacy choices to large-v3-turbo once; after the
    # marker is set, a later manual choice of small is respected.
    if not _cfg.get('whisper_turbo_migrated'):
        if _cfg.get('whisper_model') in ('tiny', 'base', 'small', 'medium'):
            _cfg['whisper_model'] = 'large-v3-turbo'
        _cfg['whisper_turbo_migrated'] = True
    if _cfg.get('whisper_model') not in WHISPER_MODELS:
        _cfg['whisper_model'] = 'large-v3-turbo'
    if _cfg.get('provider') not in PROVIDERS:
        _cfg['provider'] = 'anthropic'
    if _cfg.get('voice_gender') not in ('female', 'male'):
        _cfg['voice_gender'] = 'female'
    if _cfg.get('cookie_source') not in ('none', 'coccoc', 'chrome', 'edge', 'firefox', 'file'):
        _cfg['cookie_source'] = 'none'
    if not __import__('re').fullmatch(r'Default|Profile \d+|Guest Profile', str(_cfg.get('cookie_profile') or '')):
        _cfg['cookie_profile'] = 'Default'
    _apply_env_or_defer()


def get():
    return {**DEFAULTS, **_cfg}


def output_dir():
    return Path(get()['output_dir'] or (paths.documents_dir() / 'VideoDubTool'))


import threading as _threading
_save_lock = _threading.Lock()

# Batch-snapshot guard: while a job is running it reads provider/model/
# ASR/cookie/API-key values live from os.environ, so a Settings save
# mid-job must persist to disk without overwriting the running job's
# environment. jobs.process holds the env for the whole job; the latest
# saved settings are applied when the last hold is released (i.e. for
# the next job / test-key, never retroactively inside the running one).
_env_hold_lock = _threading.Lock()
_env_holds = 0
_env_dirty = False


def hold_env():
    """Pin os.environ against settings.save()/load() until release_env()."""
    global _env_holds
    with _env_hold_lock:
        _env_holds += 1


def release_env():
    """Drop one hold; apply deferred settings when the last hold ends."""
    global _env_holds, _env_dirty
    apply_now = False
    with _env_hold_lock:
        _env_holds = max(0, _env_holds - 1)
        if _env_holds == 0 and _env_dirty:
            _env_dirty = False
            apply_now = True
    if apply_now:
        apply_env()


def env_held():
    with _env_hold_lock:
        return _env_holds > 0


def _apply_env_or_defer():
    global _env_dirty
    with _env_hold_lock:
        if _env_holds > 0:
            _env_dirty = True
            return
    apply_env()


def save(**changes):
    with _save_lock:
        _cfg.update({k: v for k, v in changes.items() if k in DEFAULTS})
        tmp = FILE.with_suffix(f'.tmp-{__import__("os").getpid()}-{__import__("threading").get_ident()}')
        payload = json.dumps(_cfg, ensure_ascii=False, indent=1)
        tmp.write_text(payload, encoding='utf-8')
        tmp.replace(FILE)
        # Backup lets a torn/corrupt config recover saved keys instead of
        # silently resetting every provider on next launch.
        bak = FILE.with_suffix('.json.bak')
        bak_tmp = bak.with_suffix(f'.tmp-{os.getpid()}-{__import__("threading").get_ident()}')
        bak_tmp.write_text(payload, encoding='utf-8')
        bak_tmp.replace(bak)
        # Persist always; apply to os.environ only when no job holds
        # its batch snapshot (see hold_env). A mid-job save previously
        # leaked the new provider/model/key/cookie into the running
        # job, which reads them live from the environment.
        _apply_env_or_defer()


def apply_env():
    # Explicit apply (startup / hold release). Callers must not invoke
    # this directly while a job holds its snapshot; save()/load() defer.
    global _keys_from_config, _env_dirty
    with _env_hold_lock:
        _env_dirty = False
    c = get()
    mapping = {'ANTHROPIC_API_KEY': c['api_key'], 'GEMINI_API_KEY': c['gemini_api_key'],
               'OPENAI_API_KEY': c['openai_api_key'], 'DEEPSEEK_API_KEY': c['deepseek_api_key'],
               'OPENROUTER_API_KEY': c['openrouter_api_key'], 'CUSTOM_API_KEY': c['custom_api_key']}
    for env, val in mapping.items():
        if val:
            os.environ[env] = val; _keys_from_config.add(env)
        elif env in _keys_from_config:
            os.environ.pop(env, None); _keys_from_config.discard(env)
    os.environ['TRANSLATE_PROVIDER'] = c['provider']
    os.environ['CLAUDE_MODEL'] = c['claude_model']
    os.environ['GEMINI_MODEL'] = c['gemini_model']
    os.environ['OPENAI_MODEL'] = c['openai_model']
    os.environ['DEEPSEEK_MODEL'] = c['deepseek_model']
    os.environ['OPENROUTER_MODEL'] = c['openrouter_model']
    os.environ['CUSTOM_MODEL'] = c['custom_model']
    os.environ['CUSTOM_BASE_URL'] = c['custom_base_url']
    os.environ['WHISPER_MODEL'] = c['whisper_model']
    os.environ['VDT_DATA'] = str(paths.DATA_DIR)
    os.environ['VDT_TTS_CACHE'] = str(paths.DATA_DIR / 'cache' / 'tts')
    os.environ['VDT_COOKIE_SOURCE'] = c.get('cookie_source', 'none')
    os.environ['VDT_COOKIE_FILE'] = str(paths.DATA_DIR / 'cookies.txt')
    os.environ['VDT_COOKIE_PROFILE'] = c.get('cookie_profile', 'Default')
