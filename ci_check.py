"""Fast pre-build checks (seconds, stdlib only). Run before PyInstaller:
    python ci_check.py
Catches syntax errors, voice-catalog regressions and spec/layout drift
without downloading ffmpeg or building the 500MB bundle."""
import ast, pathlib, sys
for _s in (sys.stdout, sys.stderr):
    try: _s.reconfigure(encoding='utf-8', errors='replace')
    except Exception: pass
# Build #87: the failing step's log needs GitHub sign-in, so the exact
# traceback was unreadable from outside. Emit it as a workflow annotation
# (public on the run page) before dying; the gate itself is unchanged.
def _ci_excepthook(_etype, _exc, _tb):
    import traceback as _traceback
    _frames = _traceback.extract_tb(_tb)
    _where = ' <- '.join(f'{pathlib.Path(_f.filename).name}:{_f.lineno}'
                          for _f in _frames[-4:])
    _msg = f'ci_check FAILED {_etype.__name__}: {_exc} [{_where}]'
    print('::error::' + _msg.replace('%', '%25').replace('\r', ' ')
          .replace('\n', '%0A'), flush=True)
    _traceback.print_exception(_etype, _exc, _tb)
sys.excepthook = _ci_excepthook
print(f'ci_check on {sys.platform} python {sys.version.split()[0]}',
      flush=True)
ROOT=pathlib.Path(__file__).parent
for name in ('desktop.py','pipeline.py','jobs.py','main.py','paths.py','settings.py','regression_check.py','qa_check.py','VideoDubTool.spec'):
    ast.parse((ROOT/name).read_text(encoding='utf-8'),filename=name,feature_version=(3,11))  # CI runs Python 3.11: catches f-string backslash etc.
sys.path.insert(0,str(ROOT))
import pipeline as P  # flat root module; stdlib-only at import time
print(P.run_unit_checks())
import regression_check
print(regression_check.run_regression_checks())
spec=(ROOT/'VideoDubTool.spec').read_text(encoding='utf-8')
for needle in ("'vdt_app.pipeline'","forced vdt_app.pipeline","missing in PYZ"):
    assert needle in spec, f'spec lost guard: {needle}'
assert "os.path.join(PKG,'pipeline.py')]" not in spec, 'pipeline must not be an Analysis script'
for name in ('index.html','app.js','style.css','icon.ico'):
    assert (ROOT/name).is_file(), f'missing {name}'
html=(ROOT/'index.html').read_text(encoding='utf-8')
nav=[html.index(f'data-view="{v}"') for v in ('source','rendered','render','style','settings')]
assert nav==sorted(nav) and 'class="sidenav"' in html and 'class="topnav"' not in html, 'vertical nav order changed'
assert 'data-panel-view="source"' in html and 'id="ctaDetails"' in html and 'id="coverOpacity"' in html
assert 'id="aspectRatio"' in html and 'id="aspectMode"' in html and 'data-tab="aspect"' in html and 'aspect_ratio' in (ROOT/'pipeline.py').read_text(encoding='utf-8')
assert 'id="exportSpeed"' in html and "export_speed: $('#exportSpeed').value" in (ROOT/'app.js').read_text(encoding='utf-8')
js=(ROOT/'app.js').read_text(encoding='utf-8')
for needle in ("function setView(v)","viewScroll","getBoundingClientRect().top-before","setView('render')"):
    assert needle in js, f'UI guard lost: {needle}'
css=(ROOT/'style.css').read_text(encoding='utf-8')
for needle in ('.sidenav{position:sticky','.stylegrid{','.previewwrap{position:sticky','.ctabar{position:static;width:100%;max-width:none','prefers-reduced-motion'):
    assert needle in css, f'CSS guard lost: {needle}'
assert '.add,.stylebox{width:100%;max-width:none' in css and 'data-panel-view="source render"' in html, 'PC full-width layout lost'
assert '_PROCESS_LOCK' in (ROOT/'jobs.py').read_text(encoding='utf-8'), 'single heavy job lock lost'
_pipe=(ROOT/'pipeline.py').read_text(encoding='utf-8')
for needle in ("'large-v3-turbo', 'distil-large-v3'","'int8_float16'","_register_cuda_dll_dirs","_asr_unit_check"):
    assert needle in _pipe, f'ASR GPU guard lost: {needle}'
assert "device='cpu', compute_type='int8'" not in _pipe, 'ASR forced back to CPU-only'
assert 'large-v3-turbo' in html and 'distil-large-v3' in html and 'CHỈ tiếng Anh' in html
_req=(ROOT/'requirements.txt').read_text(encoding='utf-8')
assert 'nvidia-cuda-runtime-cu12==12.4.127' in _req
assert not any(l.startswith(('nvidia-cublas','nvidia-cudnn')) for l in _req.splitlines()), 'cuBLAS/cuDNN must download on first GPU use, not bundle (artifact 579MB->2.05GB)'
assert 'cudart64_12.dll' in spec and '_ensure_cuda_dlls' in _pipe and '_cuda_wheel_member' in _pipe
assert "'torch'" in spec and '_slim' in spec, 'spec slimming/torch exclusion lost'
# Build #52: RapidOCR bundle completeness + tall-caption geometry guard.
for needle in ('missing RapidOCR bundle files','rapidocr_onnxruntime/config.yaml','ch_pp-ocrv4_det_infer.onnx'):
    assert needle in spec, f'RapidOCR bundle guard lost: {needle}'
assert 'OCR_MAX_CAPTION_HEIGHT' in _pipe and '_is_tall_caption_box' in _pipe, 'tall caption OCR guard lost'
for needle in ('function isTechnicalLog','Chi tiết kỹ thuật · lệnh FFmpeg','splitLogs(run.log).normal.slice(-3)','topup-title'):
    assert needle in js, f'queue log polish lost: {needle}'
for needle in ('.logpanel{max-height:132px','.techlog{max-height:104px','.dash{grid-template-columns:repeat(4','.job{padding:10px 12px'):
    assert needle in css, f'queue compact CSS lost: {needle}'
for needle in ('data-color-target="subColor"','data-preset="reset"','safe-bottom'):
    assert needle in html, f'Style polish HTML lost: {needle}'
for needle in ('Math.sqrt(previewW*previewH)/288','data-color-target','preset reset'):
    assert needle in js or needle=='preset reset', f'Style polish JS lost: {needle}'
assert "b.dataset.preset==='reset'" in js, 'Style reset preset lost'
for needle in ('.tabs{display:grid;grid-template-columns:repeat(4','.safezone{inset:8% 6% 18%','#subPreviewText{position:absolute','.swatches button{width:22px'):
    assert needle in css, f'Style polish CSS lost: {needle}'
# Typography phụ đề: B/I/U, độ đậm, bóng, giãn chữ/dòng, font hệ thống
for needle in ('id="subItalic"','id="subUnderline"','id="subWeight"','id="subShadow"','id="subLetterSpacing"','id="subLineSpacing"','Segoe UI'):
    assert needle in html, f'typography HTML lost: {needle}'
for needle in ('sub_italic','sub_weight','sub_line_spacing','loadFonts','/api/fonts'):
    assert needle in js, f'typography JS lost: {needle}'
for needle in ('available_subtitle_fonts','ass_from_srt','sub_letter_spacing','Italic=','Underline='):
    assert needle in _pipe, f'typography pipeline lost: {needle}'
# Cover UI: mode-specific controls + draggable manual rectangle end-to-end
for needle in ('data-cover-section="none"','data-cover-section="blur"','data-cover-section="ocr_bbox"','id="coverX"','id="coverWidth"','data-cover-handle="se"','id="coverCoords"'):
    assert needle in html, f'cover section HTML lost: {needle}'
for needle in ('function syncCoverSections','function effectiveCoverRect','function initCoverDrag','setPointerCapture','cover_x: Number','cover_width: Number'):
    assert needle in js, f'cover drag JS lost: {needle}'
for needle in ('.cover-section[hidden]','#coverPreview.editable','data-cover-handle="se"','.tabs{grid-template-columns:repeat(4,minmax(0,1fr))!important'):
    assert needle in css, f'cover drag CSS lost: {needle}'
assert "'cover_x': 0" in _pipe and "'cover_width': 100" in _pipe and '[(0, 0, x, y, w, h)]' in _pipe
for needle in ('deepseek-flash','cookieProfileWrap','cookieFileWrap','asrRecommend','useTurbo'):
    assert needle in html or needle in js, f'settings fix lost: {needle}'
assert 'deepseek-chat' not in html, 'retired DeepSeek model back in UI'
# deepseek-chat may only appear in the retired-name migration map, never as default
assert "'deepseek-chat': 'deepseek-flash'" in _pipe and "'deepseek-flash', 'DeepSeek'" in _pipe
for needle in ('_compat_api_unit_check','không đủ số dư','_provider_http_error'):
    assert needle in _pipe, f'provider error handling lost: {needle}'
_main=(ROOT/'main.py').read_text(encoding='utf-8')
assert '_cookie_profile_default' in _main and 'max_tokens=64' in _main, 'test-key regression guard lost'
assert "cookie_profile: $('#cookieProfile').value || 'Default'" in js, 'empty cookie profile guard lost'
assert 'const text = x =>' in js and '[object Object]' not in js, 'API error detail parsing lost'
for needle in ('id="ocrScanBtn"','SCAN OCR','data-scan-stage="preview_ready"','id="ocrScanResults"'):
    assert needle in html, f'OCR scan HTML lost: {needle}'
for needle in ('ocr_scan_video','OCR_SCAN_STAGES','_validate_ocr_scan_boxes','_select_representative_frames','OcrScanTimeout'):
    assert needle in _pipe, f'OCR scan pipeline lost: {needle}'
assert '/api/ocr-scan' in _main and 'retry_ocr_scan' in _main, 'OCR scan endpoints lost'
for needle in ('ocrAiFallback','ocr_ai_fallback','AI vision','Qwen-VL'):
    assert needle not in html and needle not in js and needle not in _main and needle not in _pipe, f'AI vision removal regressed: {needle}'
assert 'OCR chạy hoàn toàn trên máy' in html, 'local OCR notice lost'
for needle in ('inpaint_ocr_source','_text_glyph_mask','INPAINT_TELEA','_inpaint_budget_seconds','LAMA_MODEL_SHA256','_build_lama_plates','_glyph_residual','_ocr_max_boxes'):
    assert needle in _pipe, f'natural inpaint cover lost: {needle}'
assert 'Smart Cover' in html, 'Smart Cover label lost'
for needle in ('use_cls=False, use_rec=False','_ocr_worker_count',"'balanced':('p3','21')"):
    assert needle in _pipe, f'OCR/export speed change lost: {needle}'
# Default subtitle preset matching reference frame
for needle in ('data-preset="reference"','Arial Narrow','TE SIMȚI ÎMPINS','id="subScaleX"'):
    assert needle in html, f'default subtitle preset HTML lost: {needle}'
for needle in ('reference:{','subScaleX:90','sub_scale_x','outlineShadows'):
    assert needle in js, f'default subtitle preset JS lost: {needle}'
for needle in ("'sub_font': 'Arial Narrow'","'sub_scale_x': 90",'ScaleX=','BorderStyle=1'):
    assert needle in _pipe, f'default subtitle preset pipeline lost: {needle}'
_reg=(ROOT/'regression_check.py').read_text(encoding='utf-8')
assert 'SKIP regression: parallel TTS benchmark (numpy not installed yet)' in _reg, 'pre-dependency numpy skip lost'
assert 'fall back to stdlib PCM stats' in _pipe, 'voice gate numpy-free CI fallback lost (qa_check crashes pre-dependency)'
# Build #85: ci_check runs BEFORE pip install, so every gate qa_check
# exercises (_validate_tts_clip/decode/build_dub) needs a stdlib path;
# hard-requiring numpy rejected valid clips and crashed build_dub.
for needle in ('_tts_speech_likeness_problem_stdlib','_rfft_mags_stdlib',
               'Pre-dependency CI only (build #85)'):
    assert needle in _pipe, f'numpy-free CI fallback lost: {needle}'
# Packaged GUI reruns must not flash black console windows for ffmpeg/ffprobe
# or library-internal helpers (yt-dlp post-processing).
for needle in ('def hidden_subprocess_kwargs','CREATE_NO_WINDOW','STARTF_USESHOWWINDOW','SW_HIDE','_install_hidden_console_popen()','class HiddenConsolePopen(original_popen)'):
    assert needle in _pipe, f'hidden-console pipeline guard lost: {needle}'
assert 'console=False' in spec, 'packaged GUI console=False lost'
assert 'check_hidden_console_subprocesses' in _reg, 'hidden-console regression audit lost'
# Build #86: absolute Windows path in subtitles filter breaks ffmpeg
# option parsing at the drive colon; regression must use relative+cwd.
assert "subtitles=t.ass:original_size=720x720" in _reg, 'Windows subtitles-filter path guard lost (build #86)'
assert "subtitles={td" not in _reg, 'absolute path back in subtitles filter (build #86)'
assert _main.count('**P.hidden_subprocess_kwargs()') >= 2, 'main ffmpeg/ffprobe hidden-console kwargs lost'
# Build #87: CI failure must be diagnosable without log sign-in.
_self = (ROOT/'ci_check.py').read_text(encoding='utf-8')
assert '_ci_excepthook' in _self and '::error::' in _self, 'CI failure annotation hook lost (build #87)'
assert "encoding='utf-8'" in _pipe and "open(_os.path.join(_td,'sub.srt'),'w',encoding='utf-8')" in _pipe, 'unit-check SRT write lost explicit utf-8 (Windows cp1252)'
print('ci_check OK')

# ocr-hard-deadline guards (9m01 regression: OCR bg 5m17 + render retry)
def _ocr_deadline_guards():
    import pathlib as _pl
    pipe = _pl.Path('pipeline.py').read_text('utf-8') if _pl.Path('pipeline.py').exists() else ''
    jobs = _pl.Path('jobs.py').read_text('utf-8') if _pl.Path('jobs.py').exists() else ''
    if pipe:
        assert '_LAMA_DOWNLOAD_THREAD' in pipe and 'tải nền 208 MB' in pipe
        assert 'entry_started' in pipe and 'deadline=deadline' in pipe
        assert 'partial scan must not complete' in pipe
    if jobs:
        assert "render_options['_disable_inpaint'] = True" in jobs
        assert 'ocr_deadline' in jobs
_ocr_deadline_guards()

# stability-checkpoint guards: resume, watchdog, atomic output, fallback
def _stability_guards():
    import pathlib as _pl
    jobs = _pl.Path('jobs.py').read_text('utf-8') if _pl.Path('jobs.py').exists() else ''
    if jobs:
        assert 'checkpoint.json' in jobs and '_save_ckpt' in jobs
        assert 'vdt-watchdog' in jobs and 'WATCHDOG' in jobs
        assert '.tmp.mp4' in jobs and 'validate_output_media' in jobs
        assert 'không quét lại' in jobs
_stability_guards()

# cover guards: segment-plate inpaint only, no blur-band fallback
def _cover95_guards():
    import pathlib as _pl
    pipe = _pl.Path('pipeline.py').read_text('utf-8') if _pl.Path('pipeline.py').exists() else ''
    if pipe:
        assert '_inpaint_roi_ns' in pipe and 'INPAINT_NS' in pipe
        assert 'v42-streamselect' in pipe and 'ocr-cache-v20' in pipe and "('detailed', 'ocr_bbox'" not in pipe
_cover95_guards()

# translation-fidelity guards: no hallucinated/changed facts in subtitles
def _translation_fidelity_guards():
    import pathlib as _pl
    pipe = _pl.Path('pipeline.py').read_text('utf-8') if _pl.Path('pipeline.py').exists() else ''
    jobs = _pl.Path('jobs.py').read_text('utf-8') if _pl.Path('jobs.py').exists() else ''
    if pipe:
        for needle in ('_translation_issues', '_number_values', '_translation_glossary',
                       'number_changed', 'negation_changed', 'must_keep',
                       'wrong_language', 'validate_burned_subtitles',
                       '_tts_speech_likeness_problem',
                       '_TRANSLATION_GATE_ISSUES', '_is_strong_must_keep',
                       '_source_number_lang', 'validate_input_video',
                       '_download_rejection',
                       'TRUNG THỰC TUYỆT ĐỐI'):
            assert needle in pipe, f'translation fidelity guard lost: {needle}'
    if jobs:
        assert 'fidelity-glossary-v10-sign-namegate' in jobs
        assert '_TRANSLATION_GATE_ISSUES' in jobs
        assert 'validate_input_video' in jobs
        assert 'try_complete' in jobs
_translation_fidelity_guards()

# residual-class guards (2026-12-24): see regression _cover95_guards
def _residual_class_guards():
    import pathlib as _pl
    pipe = _pl.Path('pipeline.py').read_text('utf-8') if _pl.Path('pipeline.py').exists() else ''
    if pipe:
        assert 'cv2.BORDER_REPLICATE' in pipe and 'cv2.BORDER_REFLECT' not in pipe
        assert '_glyph_position_score' in pipe and '_last_mask' in pipe
        assert 'v42-streamselect' in pipe and 'ocr-cache-v20' in pipe
_residual_class_guards()

# cache-eviction guards (P1-9 tail): bounded previews/scans/caches/jobs,
# active + resume protection, wired at startup/job-end/preview/scan.
def _cache_eviction_guards():
    import pathlib as _pl
    paths = _pl.Path('paths.py').read_text('utf-8') if _pl.Path('paths.py').exists() else ''
    jobs = _pl.Path('jobs.py').read_text('utf-8') if _pl.Path('jobs.py').exists() else ''
    main = _pl.Path('main.py').read_text('utf-8') if _pl.Path('main.py').exists() else ''
    if paths:
        for needle in ('def evict_caches', 'VDT_CACHE_EVICT',
                       '_EVICT_DEFAULTS', 'referenced_music',
                       'job_states is None', 'revalidate', 'job_changed'):
            assert needle in paths, f'cache eviction guard lost: {needle}'
    if jobs:
        assert "prune_caches('job-end')" in jobs
        assert 'def prune_caches' in jobs and 'ocr_active(jid)' in jobs
    if main:
        assert '_prune_caches_bg(force=True)' in main
        assert main.count('_prune_caches_bg()') >= 2
_cache_eviction_guards()
