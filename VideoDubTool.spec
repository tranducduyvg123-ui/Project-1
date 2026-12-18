# -*- mode: python ; coding: utf-8 -*-
# Đóng gói bằng: pyinstaller VideoDubTool.spec --noconfirm
from PyInstaller.utils.hooks import collect_all, collect_submodules

# Chỉ đóng gói app/static làm datas, đích là 'static' (KHÔNG phải 'app/static'):
# thư mục _internal/app/ thật trên đĩa sẽ che (shadow) package app đóng băng trong PYZ,
# khiến import app.pipeline thất bại. Không bao giờ đưa app/*.py hay app/__init__.py vào datas.
datas, binaries, hidden = [('app/static', 'static')], [], ['multipart', 'python_multipart']
hidden += ['app', 'app.paths', 'app.settings', 'app.pipeline', 'app.jobs', 'app.main']
try:
    hidden += collect_submodules('app')
except Exception:
    pass
hidden = sorted(set(hidden))
for pkg in ['faster_whisper', 'ctranslate2', 'av', 'onnxruntime', 'tokenizers', 'huggingface_hub',
            'yt_dlp', 'edge_tts', 'gtts', 'anthropic', 'certifi', 'webview', 'uvicorn', 'numpy',
            'pythonnet', 'clr_loader', 'rapidocr_onnxruntime', 'cv2', 'PIL']:
    d, b, h = collect_all(pkg)
    datas += d; binaries += b; hidden += h

def _norm(p):
    return str(p).replace('\\', '/').strip('/').lower()

def _is_app_package_file(src, dest):
    """True for any data entry that would create _internal/app/* on disk.

    Covers both destination app/* and source .../app/*.py (incl. __init__.py),
    which collect_all/hooks may add even when our own datas are clean.
    Static assets are kept only via ('app/static', 'static') above.
    """
    s, d = _norm(src), _norm(dest)
    if d == 'app' or d.startswith('app/'):
        return True
    # source path ending in /app/<file>.py or exactly app/<file>.py
    if s.endswith('.py') and ('/app/' in '/' + s):
        # allow third-party packages that merely contain an app subdir? Their
        # dest would not be app/*; only drop when dest is top-level-ish or
        # the file is our package __init__/modules.
        base = s.rsplit('/', 1)[-1]
        if base in ('__init__.py', 'main.py', 'paths.py', 'jobs.py', 'pipeline.py', 'settings.py'):
            return True
    return False

datas = [(s, d) for s, d in datas if not _is_app_package_file(s, d)]
binaries = [(s, d) for s, d in binaries if not _is_app_package_file(s, d)]

import sys
_x = '.exe' if sys.platform == 'win32' else ''
binaries += [(f'build/bin/ffmpeg{_x}', 'bin'), (f'build/bin/ffprobe{_x}', 'bin')]

a = Analysis(['desktop.py'], pathex=['.'], binaries=binaries, datas=datas, hiddenimports=hidden,
             excludes=['tkinter', 'matplotlib', 'scipy', 'pandas', 'IPython', 'pytest',
                       'PyQt5', 'PyQt6', 'PySide2', 'PySide6'])

# Final guard: Analysis/hooks may inject datas after our filter (this is how
# _internal/app/__init__.py kept reappearing). Strip them from a.datas/a.binaries
# before PYZ/COLLECT so no real app/ directory is written to _internal.
# a.datas entries are (dest, src, typecode).
_before = len(a.datas)
a.datas = [e for e in a.datas if not _is_app_package_file(e[1], e[0])]
a.binaries = [e for e in a.binaries if not _is_app_package_file(e[1], e[0])]
print(f'[spec] removed {_before - len(a.datas)} app-package data entries; '
      f'app datas remaining: {[e[0] for e in a.datas if _norm(e[0]).startswith("app")]}')

pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='VideoDubTool', console=False,
          icon='assets/icon.ico', upx=False)
coll = COLLECT(exe, a.binaries, a.datas, name='VideoDubTool', upx=False)
