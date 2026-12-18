# -*- mode: python ; coding: utf-8 -*-
"""Single staging rule: flattened root files -> vdt_app package + static/.
The repo stores modules flat; CI also restores app/. Having root, app.* and
vdt_app.* copies of the same code is what made PyInstaller drop/shadow
pipeline. This spec stages ONE package (vdt_app) and never bundles app/.
"""
import os, shutil, sys
from PyInstaller.utils.hooks import collect_all
ROOT=os.path.abspath(SPECPATH)
if ROOT not in sys.path: sys.path.insert(0,ROOT)
PKG=os.path.join(ROOT,'vdt_app'); os.makedirs(PKG,exist_ok=True)
for name in ('__init__.py','paths.py','settings.py','pipeline.py','jobs.py','main.py'):
    src=os.path.join(ROOT,name)
    if not os.path.isfile(src): src=os.path.join(ROOT,'app',name)
    if not os.path.isfile(src): raise SystemExit(f'[spec] missing source {name}')
    shutil.copyfile(src,os.path.join(PKG,name))
STATIC=os.path.join(ROOT,'build','static'); os.makedirs(STATIC,exist_ok=True)
for name in ('index.html','app.js','style.css'):
    src=os.path.join(ROOT,name)
    if not os.path.isfile(src): src=os.path.join(ROOT,'app','static',name)
    if not os.path.isfile(src): raise SystemExit(f'[spec] missing static {name}')
    shutil.copyfile(src,os.path.join(STATIC,name))
os.makedirs(os.path.join(ROOT,'assets'),exist_ok=True)
if not os.path.isfile(os.path.join(ROOT,'assets','icon.ico')):
    shutil.copyfile(os.path.join(ROOT,'icon.ico'),os.path.join(ROOT,'assets','icon.ico'))
datas,binaries=[(STATIC,'static')],[]
hidden=['multipart','python_multipart','vdt_app','vdt_app.paths','vdt_app.settings','vdt_app.pipeline','vdt_app.jobs','vdt_app.main']
for pkg in ['faster_whisper','ctranslate2','av','onnxruntime','tokenizers','huggingface_hub','yt_dlp','edge_tts','gtts','anthropic','certifi','webview','uvicorn','numpy','pythonnet','clr_loader','rapidocr_onnxruntime','cv2','PIL']:
    d,b,h=collect_all(pkg); datas+=d; binaries+=b; hidden+=h
def _pkg_data(src,dest):
    s=str(src).replace('\\','/').lower(); d=str(dest).replace('\\','/').strip('/').lower()
    return d.split('/')[0] in ('app','vdt_app')
datas=[x for x in datas if not _pkg_data(*x)]; binaries=[x for x in binaries if not _pkg_data(*x)]
_x='.exe' if sys.platform=='win32' else ''
binaries+=[(f'build/bin/ffmpeg{_x}','bin'),(f'build/bin/ffprobe{_x}','bin')]
a=Analysis([os.path.join(ROOT,'desktop.py')],pathex=[ROOT],binaries=binaries,datas=datas,
           hiddenimports=sorted(set(hidden)),
           excludes=['tkinter','matplotlib','scipy','pandas','IPython','pytest','PyQt5','PyQt6','PySide2','PySide6'])
a.datas=[e for e in a.datas if not _pkg_data(e[1],e[0])]
a.binaries=[e for e in a.binaries if not _pkg_data(e[1],e[0])]
# Modulegraph may register pipeline under a flat/app name because the same
# file exists at root and in app/; force the canonical name into the PYZ.
if 'vdt_app.pipeline' not in {e[0] for e in a.pure}:
    a.pure.append(('vdt_app.pipeline',os.path.join(PKG,'pipeline.py'),'PYMODULE'))
    print('[spec] forced vdt_app.pipeline into PYZ')
pure=sorted({e[0] for e in a.pure if e[0].startswith('vdt_app')})
print('[spec] vdt_app in PYZ:',pure)
missing=[m for m in ('vdt_app.pipeline','vdt_app.jobs','vdt_app.main','vdt_app.paths','vdt_app.settings') if m not in pure]
if missing: raise SystemExit(f'[spec] missing in PYZ: {missing}')
pyz=PYZ(a.pure)
exe=EXE(pyz,a.scripts,[],exclude_binaries=True,name='VideoDubTool',console=False,icon='assets/icon.ico',upx=False)
coll=COLLECT(exe,a.binaries,a.datas,name='VideoDubTool',upx=False)
