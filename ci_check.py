"""Fast pre-build checks (seconds, stdlib only). Run before PyInstaller:
    python ci_check.py
Catches syntax errors, voice-catalog regressions and spec/layout drift
without downloading ffmpeg or building the 500MB bundle."""
import ast, pathlib, sys
for _s in (sys.stdout, sys.stderr):
    try: _s.reconfigure(encoding='utf-8', errors='replace')
    except Exception: pass
ROOT=pathlib.Path(__file__).parent
for name in ('desktop.py','pipeline.py','jobs.py','main.py','paths.py','settings.py','VideoDubTool.spec'):
    ast.parse((ROOT/name).read_text(encoding='utf-8'),filename=name,feature_version=(3,11))  # CI runs Python 3.11: catches f-string backslash etc.
sys.path.insert(0,str(ROOT))
import pipeline as P  # flat root module; stdlib-only at import time
print(P.run_unit_checks())
spec=(ROOT/'VideoDubTool.spec').read_text(encoding='utf-8')
for needle in ("'vdt_app.pipeline'","forced vdt_app.pipeline","missing in PYZ"):
    assert needle in spec, f'spec lost guard: {needle}'
assert "os.path.join(PKG,'pipeline.py')]" not in spec, 'pipeline must not be an Analysis script'
for name in ('index.html','app.js','style.css','icon.ico'):
    assert (ROOT/name).is_file(), f'missing {name}'
print('ci_check OK')
