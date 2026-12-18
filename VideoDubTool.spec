# -*- mode: python ; coding: utf-8 -*-
# Đóng gói bằng: pyinstaller VideoDubTool.spec --noconfirm
from PyInstaller.utils.hooks import collect_all

datas, binaries, hidden = [('app/static', 'app/static')], [], ['multipart', 'python_multipart']
for pkg in ['faster_whisper', 'ctranslate2', 'av', 'onnxruntime', 'tokenizers', 'huggingface_hub',
            'yt_dlp', 'edge_tts', 'gtts', 'anthropic', 'certifi', 'webview', 'uvicorn', 'numpy',
            'pythonnet', 'clr_loader', 'rapidocr_onnxruntime', 'cv2', 'PIL']:  # hai gói cuối chỉ có trên Windows
    d, b, h = collect_all(pkg)
    datas += d; binaries += b; hidden += h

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
