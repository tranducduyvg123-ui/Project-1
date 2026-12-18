"""Cài đặt của người dùng, lưu trong thư mục dữ liệu của app."""
import json, os
from pathlib import Path

from . import paths

FILE = paths.DATA_DIR / 'config.json'
WHISPER_MODELS = ['tiny', 'base', 'small', 'medium', 'large-v3']
DEFAULTS = {'api_key': '', 'whisper_model': 'small', 'claude_model': 'claude-sonnet-5-5', 'output_dir': ''}
_cfg = {}
_key_from_config = False


def load():
    global _cfg
    try:
        _cfg = json.loads(FILE.read_text('utf-8'))
    except Exception:
        _cfg = {}
    apply_env()


def get():
    return {**DEFAULTS, **_cfg}


def output_dir():
    return Path(get()['output_dir'] or (paths.documents_dir() / 'VideoDubTool'))


def save(**changes):
    _cfg.update({k: v for k, v in changes.items() if k in DEFAULTS})
    tmp = FILE.with_suffix('.tmp')
    tmp.write_text(json.dumps(_cfg, ensure_ascii=False, indent=1), encoding='utf-8')
    tmp.replace(FILE)
    apply_env()


def apply_env():
    global _key_from_config
    c = get()
    if c['api_key']:
        os.environ['ANTHROPIC_API_KEY'] = c['api_key']
        _key_from_config = True
    elif _key_from_config:
        os.environ.pop('ANTHROPIC_API_KEY', None)
        _key_from_config = False
    os.environ['WHISPER_MODEL'] = c['whisper_model']
    os.environ['CLAUDE_MODEL'] = c['claude_model']
