# -*- mode: python ; coding: utf-8 -*-
# Đóng gói bằng: pyinstaller VideoDubTool.spec --noconfirm
from PyInstaller.utils.hooks import collect_all, collect_submodules

# Chỉ đóng gói app/static làm datas, đích là 'static' (KHÔNG phải 'app/static'):
# thư mục _internal/app/ thật trên đĩa sẽ che (shadow) package app đóng băng trong PYZ,
# khiến import app.pipeline thất bại. Không bao giờ đưa app/*.py hay app/__init__.py vào datas.
datas, binaries, hidden = [('app/static', 'static')], [], ['multipart', 'python_multipart']
# Package nội bộ: desktop.py chỉ import tĩnh app.paths, còn app.main/app.jobs/app.pipeline
# được import động trong hàm nên PyInstaller có thể bỏ sót (lỗi thiếu app.pipeline).
# Khai báo tường minh mọi module + collect_submodules để không sót module nào.
hidden += ['app', 'app.paths', 'app.settings', 'app.pipeline', 'app.jobs', 'app.main']
try:
    hidden += collect_submodules('app')
except Exception:
    pass
hidden = sorted(set(hidden))
for pkg in ['faster_whisper', 'ctranslate2', 'av', 'onnxruntime', 'tokenizers', 'huggingface_hub',
            'yt_dlp', 'edge_tts', 'gtts', 'anthropic', 'certifi', 'webview', 'uvicorn', 'numpy',
            'pythonnet', 'clr_loader', 'rapidocr_onnxruntime', 'cv2', 'PIL']:  # hai gói cuối chỉ có trên Windows
    d, b, h = collect_all(pkg)
    datas += d; binaries += b; hidden += h

# Loại mọi datas có đích app/* mà collect_all có thể kéo theo, tránh shadow package app.
datas = [(s, d) for s, d in datas
         if d.replace('\\', '/').strip('/') != 'app'
         and not d.replace('\\', '/').startswith('app/')]

# ffmpeg đi kèm (tải bằng scripts/fetch_ffmpeg.ps1)
import sys
_x = '.exe' if sys.platform == 'win32' else ''
binaries += [(f'build/bin/ffmpeg{_x}', 'bin'), (f'build/bin/ffprobe{_x}', 'bin')]

a = Analysis(['desktop.py'], pathex=['.'], binaries=binaries, datas=datas, hiddenimports=hidden,
             excludes=['tkinter', 'matplotlib', 'scipy', 'pandas', 'IPython', 'pytest',
                       'PyQt5', 'PyQt6', 'PySide2', 'PySide6'])
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='VideoDubTool', console=False,
          icon='assets/icon.ico', upx=False)
coll = COLLECT(exe, a.binaries, a.datas, name='VideoDubTool', upx=False)
