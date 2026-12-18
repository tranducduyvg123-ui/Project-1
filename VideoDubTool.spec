# -*- mode: python ; coding: utf-8 -*-
import importlib.util, os, shutil, sys
from PyInstaller.utils.hooks import collect_all, collect_submodules
ROOT = os.path.abspath(SPECPATH)
if ROOT not in sys.path: sys.path.insert(0, ROOT)
PKG = os.path.join(ROOT, 'vdt_app'); os.makedirs(PKG, exist_ok=True)
for _name in ('__init__.py','paths.py','settings.py','pipeline.py','jobs.py','main.py'):
    _src = os.path.join(ROOT, 'app', _name)
    if not os.path.isfile(_src): _src = os.path.join(ROOT, _name)
    if not os.path.isfile(_src): raise SystemExit(f'[spec] thieu file nguon {_name}')
    shutil.copyfile(_src, os.path.join(PKG, _name))
print('[spec] vdt_app:', sorted(os.listdir(PKG)))
datas, binaries = [('app/static','static')], []
hidden = ['multipart','python_multipart','vdt_app','vdt_app.paths','vdt_app.settings','vdt_app.pipeline','vdt_app.jobs','vdt_app.main']
_sub = collect_submodules('vdt_app'); print('[spec] collect_submodules(vdt_app):', _sub); hidden += _sub
for pkg in ['faster_whisper','ctranslate2','av','onnxruntime','tokenizers','huggingface_hub','yt_dlp','edge_tts','gtts','anthropic','certifi','webview','uvicorn','numpy','pythonnet','clr_loader','rapidocr_onnxruntime','cv2','PIL']:
    d,b,h = collect_all(pkg); datas+=d; binaries+=b; hidden+=h
_explicit=['vdt_app','vdt_app.paths','vdt_app.settings','vdt_app.pipeline','vdt_app.jobs','vdt_app.main']
for _m in _explicit:
    _spec=importlib.util.find_spec(_m); print('[spec] find_spec',_m,'->',None if _spec is None else _spec.origin)
    if _spec is None: raise SystemExit(f'[spec] khong tim thay {_m} tren sys.path={sys.path}')
# Hidden imports must be finalized BEFORE Analysis() runs: PyInstaller
# resolves them during Analysis construction; mutating them afterwards
# would have no effect on the PYZ.
HIDDENIMPORTS = sorted(set(hidden)|set(_explicit))
print('[spec] Analysis hiddenimports vdt_app:', [h for h in HIDDENIMPORTS if h.startswith('vdt_app')])
def _norm(p): return str(p).replace('\\','/').strip('/').lower()
def _is_pkg_file(src,dest):
    s,d=_norm(src),_norm(dest)
    return d.split('/')[0] in ('app','vdt_app') or (s.endswith('.py') and ('/app/' in '/'+s or '/vdt_app/' in '/'+s))
datas=[(s,d) for s,d in datas if not _is_pkg_file(s,d)]; binaries=[(s,d) for s,d in binaries if not _is_pkg_file(s,d)]
_x='.exe' if sys.platform=='win32' else ''
binaries += [(f'build/bin/ffmpeg{_x}','bin'),(f'build/bin/ffprobe{_x}','bin')]
_excludes=['tkinter','matplotlib','scipy','pandas','IPython','pytest','PyQt5','PyQt6','PySide2','PySide6']; print('[spec] Analysis excludes:',_excludes)
assert not any(e=='vdt_app' or e.startswith('vdt_app.') for e in _excludes)
a=Analysis([os.path.join(ROOT,'desktop.py'),os.path.join(PKG,'pipeline.py')],pathex=[ROOT],binaries=binaries,datas=datas,hiddenimports=HIDDENIMPORTS,excludes=_excludes)
_before=len(a.datas); a.datas=[e for e in a.datas if not _is_pkg_file(e[1],e[0])]; a.binaries=[e for e in a.binaries if not _is_pkg_file(e[1],e[0])]
print(f'[spec] removed {_before-len(a.datas)} package data entries')
if 'vdt_app.pipeline' not in {e[0] for e in a.pure}: a.pure.append(('vdt_app.pipeline',os.path.join(PKG,'pipeline.py'),'PYMODULE')); print('[spec] forced vdt_app.pipeline into PYZ')
_pure=sorted({e[0] for e in a.pure if e[0].startswith('vdt_app')}); print('[spec] vdt_app in PYZ:',_pure)
_missing=[m for m in ('vdt_app.pipeline','vdt_app.jobs','vdt_app.main','vdt_app.paths','vdt_app.settings') if m not in _pure]
if _missing: raise SystemExit(f'[spec] THIEU module trong PYZ: {_missing}')
pyz=PYZ(a.pure)
exe=EXE(pyz,a.scripts,[],exclude_binaries=True,name='VideoDubTool',console=False,icon='assets/icon.ico',upx=False)
coll=COLLECT(exe,a.binaries,a.datas,name='VideoDubTool',upx=False)
