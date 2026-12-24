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
for pkg in ['faster_whisper','ctranslate2','av','onnxruntime','tokenizers','huggingface_hub','yt_dlp','edge_tts','gtts','anthropic','certifi','webview','uvicorn','numpy','pythonnet','clr_loader','rapidocr_onnxruntime','cv2','PIL','sherpa_onnx']:
    d,b,h=collect_all(pkg); datas+=d; binaries+=b; hidden+=h
def _pkg_data(src,dest):
    s=str(src).replace('\\','/').lower(); d=str(dest).replace('\\','/').strip('/').lower()
    return d.split('/')[0] in ('app','vdt_app')
datas=[x for x in datas if not _pkg_data(*x)]; binaries=[x for x in binaries if not _pkg_data(*x)]
_x='.exe' if sys.platform=='win32' else ''
binaries+=[(f'build/bin/ffmpeg{_x}','bin'),(f'build/bin/ffprobe{_x}','bin')]
# Slim bundle: cuBLAS+cuDNN wheels are ~967 MB compressed and the artifact
# carries installer + portable, so bundling them took it 579 MB -> ~2.05 GB.
# Only cudart64_12.dll ships (lets CTranslate2 count CUDA devices); pipeline
# downloads cuBLAS/cuDNN inference DLLs once on first GPU use into the app
# data dir, with CPU int8 fallback if that fails. No Whisper model is
# bundled. torch is never a dependency and must stay out even if a stray
# package pulls it into the build environment.
if sys.platform=='win32':
    import importlib.util as _ilu
    _spec=_ilu.find_spec('nvidia.cuda_runtime')
    _locs=list(getattr(_spec,'submodule_search_locations',None) or [])
    if not _locs: raise SystemExit('[spec] missing nvidia-cuda-runtime-cu12; install requirements.txt')
    _src=os.path.join(_locs[0],'bin','cudart64_12.dll')
    if not os.path.isfile(_src): raise SystemExit(f'[spec] missing CUDA DLL {_src}')
    binaries.append((_src,'nvidia/cuda_runtime/bin'))
    print('[spec] bundled CUDA DLLs: cudart only (cuBLAS/cuDNN download on first GPU use)')

def _slim(entries):
    """Drop build-only files and duplicate destinations from collect_all."""
    out,seen=[],set()
    for src,dest in entries:
        s=str(src).replace('\\','/'); d=str(dest).replace('\\','/').strip('/')
        low=(d+'/'+os.path.basename(s)).lower()
        if low.endswith(('.lib','.a','.h','.hpp','.pdb')): continue
        if '/tests/' in '/'+low or '/test/' in '/'+low or '__pycache__' in low: continue
        if any(x in low for x in ('cublas64','cublaslt64','cudnn','torch')): continue
        if low in seen: continue
        seen.add(low); out.append((src,dest))
    return out
datas,binaries=_slim(datas),_slim(binaries)
print('[spec] slimmed datas/binaries:',len(datas),len(binaries))
# RapidOCR resolves config.yaml + models/*.onnx relative to its package at
# runtime.  collect_all must carry them and slimming must not drop them;
# fail the build here instead of shipping an OCR that silently finds
# nothing.  (Build #52's failure was downstream geometry filtering, but
# this guard keeps the bundle itself provably complete.)
_rapid_dests={str(dest).replace('\\','/').strip('/').lower()+'/'+os.path.basename(str(src)).lower()
              for src,dest in datas}
_rapid_required={
 'rapidocr_onnxruntime/config.yaml',
 'rapidocr_onnxruntime/models/ch_pp-ocrv4_det_infer.onnx',
 'rapidocr_onnxruntime/models/ch_pp-ocrv4_rec_infer.onnx',
 'rapidocr_onnxruntime/models/ch_ppocr_mobile_v2.0_cls_infer.onnx',
}
_rapid_missing=sorted(_rapid_required-_rapid_dests)
if _rapid_missing:
    raise SystemExit(f'[spec] missing RapidOCR bundle files: {_rapid_missing}; collected={sorted(x for x in _rapid_dests if x.startswith("rapidocr"))}')
print('[spec] RapidOCR config/models bundled:',sorted(_rapid_required))

a=Analysis([os.path.join(ROOT,'desktop.py')],pathex=[ROOT],binaries=binaries,datas=datas,
           hiddenimports=sorted(set(hidden)),
           excludes=['tkinter','matplotlib','scipy','pandas','IPython','pytest','PyQt5','PyQt6','PySide2','PySide6','torch','torchvision','torchaudio','tensorflow','jax'])
a.datas=[e for e in a.datas if not _pkg_data(e[1],e[0])]
a.binaries=[e for e in a.binaries if not _pkg_data(e[1],e[0])]
def _slim_analysis(entries):
    out,seen=[],set()
    for e in entries:
        low=str(e[0]).replace('\\','/').lower()
        if low.endswith(('.lib','.a','.h','.hpp','.pdb')): continue
        if '/tests/' in '/'+low or '__pycache__' in low: continue
        if any(x in low for x in ('cublas64','cublaslt64','cudnn','torch')): continue
        if low in seen: continue
        seen.add(low); out.append(e)
    return out
a.datas,a.binaries=_slim_analysis(a.datas),_slim_analysis(a.binaries)
print('[spec] final datas/binaries:',len(a.datas),len(a.binaries))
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
