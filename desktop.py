"""Điểm khởi động của ứng dụng: chạy máy chủ nội bộ rồi mở cửa sổ riêng (WebView2)."""
import multiprocessing, socket, sys, threading, time, traceback


def _safe_utf8_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None:
                stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass


_safe_utf8_stdio()

import importlib
_PKG = 'vdt_app' if getattr(sys, 'frozen', False) else 'app'
try:  # Real static imports so PyInstaller bundles every app module.
    import vdt_app.jobs, vdt_app.main, vdt_app.paths, vdt_app.pipeline, vdt_app.settings  # noqa: F401
except ImportError:  # Source checkout uses the app package name.
    import app.jobs, app.main, app.paths, app.pipeline, app.settings  # noqa: F401
paths = importlib.import_module(_PKG + '.paths')

paths.setup_logging()
import logging  # noqa: E402

log = logging.getLogger('desktop')
LOCK_PORT = 47931  # giữ cổng này để chỉ cho một bản app chạy cùng lúc


def message(text, title='Video Dub Tool'):
    if sys.platform == 'win32':
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, text, title, 0x10)
    else:
        print(title + ': ' + text)


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def start_server():
    import uvicorn
    app = importlib.import_module(_PKG + '.main').app
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_config=None, access_log=False))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if server.started:
            return server, port
        time.sleep(0.1)
    raise RuntimeError('Máy chủ nội bộ không khởi động được.')


class DesktopApi:
    """Các hàm trang web được phép gọi trực tiếp (chọn thư mục)."""

    def __init__(self):
        self._window = None

    def choose_folder(self):
        import webview
        kind = webview.FileDialog.FOLDER if hasattr(webview, 'FileDialog') else webview.FOLDER_DIALOG
        r = self._window.create_file_dialog(kind)
        return r[0] if r else None


def selftest():
    """Tự kiểm tra bản đóng gói: nạp đủ thư viện, thấy ffmpeg, dựng thử một video có phụ đề.
    Kết quả ghi vào selftest.txt trong thư mục dữ liệu. Trả về 0 nếu đạt hết."""
    _safe_utf8_stdio()
    import glob, os, tempfile
    from pathlib import Path
    lines, state = ['SELFTEST START'], {'ok': True}
    def _write_report():
        try:
            paths.DATA_DIR.mkdir(parents=True, exist_ok=True)
            (paths.DATA_DIR / 'selftest.txt').write_text('\n'.join(lines) + '\n', encoding='utf-8')
        except Exception:
            state['ok'] = False
    _write_report()
    try:
        P = importlib.import_module(_PKG + '.pipeline')
        for _m in ('jobs','main','paths','settings'): importlib.import_module(_PKG + '.' + _m)
        lines.append(f'OK   import {_PKG}.pipeline/jobs/main/paths/settings')
    except BaseException:
        lines.append(f'FAIL import {_PKG}.*:\n' + traceback.format_exc())
        _write_report(); return 1
    _write_report()

    def check(name, fn):
        try:
            lines.append(f'OK   {name}: {fn()}')
        except Exception as e:  # noqa: BLE001
            state['ok'] = False
            lines.append(f'FAIL {name}: {e!r}')
        _write_report()

    def run_text(*cmd):
        return P.run(list(cmd)).decode('utf-8', 'replace')

    check('ffmpeg', lambda: run_text('ffmpeg', '-version').splitlines()[0])
    check('ffprobe', lambda: run_text('ffprobe', '-version').splitlines()[0])
    check('ffmpeg có bộ lọc phụ đề (libass)', lambda: 'subtitles' in run_text('ffmpeg', '-hide_banner', '-filters') or 1 / 0)
    check('ffmpeg có bộ mã hóa libx264', lambda: 'libx264' in run_text('ffmpeg', '-hide_banner', '-encoders') or 1 / 0)
    def ui_static_parity():
        # A green build once shipped stale/missing packaged UI assets while
        # index.html alone existed. Require all three static files plus the
        # controls Luis checks first (voice, subtitle, cover, aspect), so a
        # mismatched installer fails selftest instead of reaching his laptop.
        for root in (paths.BASE / 'static', paths.BASE / 'app' / 'static'):
            files = {name: root / name for name in ('index.html', 'app.js', 'style.css')}
            if all(p.is_file() and p.stat().st_size > 1000 for p in files.values()):
                html = files['index.html'].read_text(encoding='utf-8', errors='replace')
                js = files['app.js'].read_text(encoding='utf-8', errors='replace')
                for marker in ('id="testKey"', 'id="voiceProfile"', 'id="subSize"',
                               'id="coverMode"', 'id="aspectRatio"'):
                    if marker not in html:
                        raise AssertionError(f'Giao diện đóng gói thiếu {marker}')
                for marker in ('voice_profile', 'cover_mode', 'aspect_ratio'):
                    if marker not in js:
                        raise AssertionError(f'app.js đóng gói thiếu {marker}')
                return str(root)
        raise AssertionError('Thiếu index.html/app.js/style.css trong bản đóng gói')
    check('giao diện đóng gói đồng bộ (index/app/style)', ui_static_parity)
    for mod in ['faster_whisper', 'ctranslate2', 'av', 'onnxruntime', 'tokenizers', 'huggingface_hub',
                'yt_dlp', 'edge_tts', 'gtts', 'anthropic', 'numpy', 'uvicorn', 'fastapi', 'multipart',
                'rapidocr_onnxruntime', 'cv2', 'PIL']:
        check('thư viện ' + mod, lambda m=mod: getattr(__import__(m), '__version__', 'đã nạp'))

    if sys.platform == 'win32':
        check('thư viện webview (cửa sổ)', lambda: __import__('webview').__name__)
        check('thư viện clr (pythonnet)', lambda: __import__('clr').__name__)

    def vad():
        import faster_whisper
        files = glob.glob(os.path.join(os.path.dirname(faster_whisper.__file__), 'assets', '*.onnx'))
        return files[0] if files else 1 / 0
    check('tệp VAD của Whisper', vad)

    def ct2():
        import ctranslate2
        return 'int8' in ctranslate2.get_supported_compute_types('cpu') or 1 / 0
    check('ctranslate2 hỗ trợ int8 trên CPU', ct2)

    def render_demo():
        d = Path(tempfile.mkdtemp())
        P.run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc=size=320x180:rate=25:duration=2',
               '-f', 'lavfi', '-i', 'sine=frequency=400:duration=2', '-shortest', '-pix_fmt', 'yuv420p', str(d / 's.mp4')])
        P.write_srt([{'start': 0.2, 'end': 1.8, 'text': 'Xin chào, thử phụ đề'}], d / 's.srt')
        P.render(d, 's.mp4', None, 's.srt', 'o.mp4')
        return f"{(d / 'o.mp4').stat().st_size} byte"
    def ocr_runtime():
        # Packaged OCR must actually construct RapidOCR and run Telea;
        # importing numpy alone let a broken OCR bundle pass selftest
        # while jobs silently exported uncovered.
        import cv2
        import numpy as np
        from PIL import Image
        d = Path(tempfile.mkdtemp())
        img = np.full((240, 960, 3), 40, np.uint8)
        cv2.putText(img, 'ORIGINAL SUBTITLE TEXT', (90, 170),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.3, (255, 255, 255), 3,
                    cv2.LINE_AA)
        frame = d / 'ocr.png'
        Image.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB)).save(frame)
        # Prove the PyInstaller bundle really carries RapidOCR's config and
        # ONNX models; collect_all + slimming must not drop them silently.
        import importlib.util as _ilu
        _spec = _ilu.find_spec('rapidocr_onnxruntime')
        _roots = [Path(p) for p in
                  (getattr(_spec, 'submodule_search_locations', None) or [])]
        _required = ('config.yaml', 'models/ch_PP-OCRv4_det_infer.onnx',
                     'models/ch_PP-OCRv4_rec_infer.onnx',
                     'models/ch_ppocr_mobile_v2.0_cls_infer.onnx')
        _missing = [rel for rel in _required
                    if not any((root / rel).is_file()
                               and (root / rel).stat().st_size > 0
                               for root in _roots)]
        if _missing:
            raise AssertionError(
                'Thiếu file RapidOCR đóng gói: ' + ', '.join(_missing))
        engine = P._make_ocr_engine(0)
        raw, _elapse = P._ocr_engine_call(engine, str(frame))
        if not raw:
            raise AssertionError(
                'RapidOCR detector thô không dò được chữ mẫu đóng gói '
                '(model/config/threshold)')
        dets = P._rapidocr_detect_frame(engine, frame, sensitivity=50,
                                        t0=0, t1=1)
        if not dets:
            raise AssertionError(
                'RapidOCR dò được chữ mẫu nhưng bộ lọc hình học loại hết: '
                f'raw={raw!r}')
        roi = img[120:205, 60:900]
        mask = P._text_glyph_mask(cv2, np, roi)
        if mask is None:
            raise AssertionError('Không tạo được glyph mask đóng gói')
        fixed = P._inpaint_roi(cv2, np, roi, mask)
        if P._glyph_residual(cv2, np, fixed) >= P._glyph_residual(cv2, np, roi):
            raise AssertionError('Telea đóng gói không giảm chữ mẫu')
        return f'{len(dets)} vùng OCR, Telea đạt'
    check('OCR RapidOCR + Telea đóng gói', ocr_runtime)
    check('catalog giọng đúng ngôn ngữ + nhạc/phụ đề/che chữ', P.run_unit_checks)
    def endpoint_smoke():
        """Start the real packaged server and exercise safe endpoints.

        Only GETs and validation/no-op POSTs are used: selftest must never
        spend API quota, change the user's provider/key, or start a job.
        """
        import json as _json
        import urllib.error
        import urllib.request
        server, port = start_server()
        base = f'http://127.0.0.1:{port}'
        def request(path, body=None):
            data = None if body is None else _json.dumps(body).encode('utf-8')
            req = urllib.request.Request(
                base + path, data=data,
                method='GET' if body is None else 'POST',
                headers={'Content-Type': 'application/json'})
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    raw = resp.read().decode('utf-8', 'replace')
                    return resp.status, (_json.loads(raw) if raw[:1] in '[{' else raw)
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode('utf-8', 'replace')
                try:
                    return exc.code, _json.loads(raw)
                except Exception:
                    return exc.code, raw
        try:
            status, html = request('/')
            assert status == 200 and 'Video Dub Tool' in html and 'id="testKey"' in html
            assert 'id="voiceProfile"' in html and 'id="aspectRatio"' in html
            status, js = request('/app.js')
            assert status == 200 and 'aspect_ratio' in js and 'cover_mode' in js
            status, css = request('/style.css')
            assert status == 200 and len(css) > 1000
            status, config = request('/api/config')
            assert status == 200 and config['provider'] and config['langs']
            status, settings_body = request('/api/settings')
            assert status == 200 and 'deepseek_model' in settings_body
            assert 'api_key' not in settings_body and 'gemini_api_key' not in settings_body
            status, jobs_body = request('/api/jobs')
            assert status == 200 and isinstance(jobs_body, list)
            status, fonts_body = request('/api/fonts')
            assert status == 200 and fonts_body['fonts']
            status, cookie_body = request('/api/cookies/test', {'source': 'none', 'profile': 'Default'})
            assert status == 200 and cookie_body['category'] == 'no_douyin_cookies'
            status, invalid = request('/api/voice-gender', {'gender': 'invalid'})
            assert status == 422 and '[object Object]' not in _json.dumps(invalid)
            return 'GET /,/api/config,/api/settings,/api/jobs,/api/fonts + safe POSTs'
        finally:
            server.should_exit = True
    check('endpoint smoke (máy chủ đóng gói thật)', endpoint_smoke)
    def options_validation():
        main_mod = importlib.import_module(_PKG + '.main')
        Options = main_mod.Options
        # Empty unrelated Settings fields must not block test-key for any
        # provider (the 2026-12-20 [object Object] regression).
        repaired = main_mod.SettingsIn(provider='', whisper_model='',
            cookie_source='', cookie_profile='', claude_model='', gemini_model='',
            openai_model='', deepseek_model='deepseek-chat', openrouter_model='')
        assert repaired.provider == 'anthropic'
        assert repaired.whisper_model == 'large-v3-turbo'
        assert repaired.cookie_source == 'none' and repaired.cookie_profile == 'Default'
        assert repaired.deepseek_model == 'deepseek-flash'
        assert repaired.gemini_model == 'gemini-2.5-flash'
        Options(voice_profile='cinematic', voice_rate=10)
        for bad in ({'voice_profile':'bad'}, {'voice_rate':999}, {'music_volume':2}, {'cover_mode':'bad'}):
            try: Options(**bad)
            except Exception: continue
            raise AssertionError(f'Options không chặn {bad}')
        return 'voice/music/cover validation đạt'
    check('kiểm tra cài đặt Options', options_validation)
    check('dựng thử video có phụ đề', render_demo)

    lines.append('SELFTEST ' + ('OK' if state['ok'] else 'FAILED'))
    report = '\n'.join(lines) + '\n'
    _write_report()
    try:
        print(report, end='', flush=True)
    except Exception:
        pass
    return 0 if state['ok'] else 1


def serve_only():
    """Chạy máy chủ không mở cửa sổ (dùng để kiểm thử hoặc mở bằng trình duyệt)."""
    server, port = start_server()
    (paths.DATA_DIR / 'server.url').write_text(f'http://127.0.0.1:{port}/', encoding='utf-8')
    print(f'http://127.0.0.1:{port}/', flush=True)
    while not server.should_exit:
        time.sleep(0.5)


def main():
    multiprocessing.freeze_support()
    if '--selftest' in sys.argv:
        _safe_utf8_stdio()
        try:
            sys.exit(selftest())
        except SystemExit:
            raise
        except BaseException:
            try:
                log.exception('Selftest failed')
            except Exception:
                pass
            sys.exit(1)
    if '--serve' in sys.argv:
        return serve_only()
    lock = socket.socket()
    try:
        lock.bind(('127.0.0.1', LOCK_PORT))
    except OSError:
        message('Video Dub Tool đang chạy rồi. Hãy tìm cửa sổ của ứng dụng trên thanh taskbar.')
        return
    server, port = start_server()
    url = f'http://127.0.0.1:{port}/'
    log.info('Máy chủ chạy tại %s', url)
    try:
        import webview
        jobs = importlib.import_module(_PKG + '.jobs')
        api = DesktopApi()
        win = webview.create_window('Video Dub Tool', url, width=1120, height=840, min_size=(780, 560), js_api=api)
        api._window = win

        def on_closing():
            busy = [j for j in jobs.store.snapshot() if j['status'] in ('queued', 'running')]
            if busy and not win.create_confirmation_dialog(
                    'Video Dub Tool', f'Còn {len(busy)} video đang chờ hoặc đang xử lý. Thoát sẽ dừng chúng. Thoát luôn?'):
                return False

        win.events.closing += on_closing
        webview.start()
    except Exception:
        log.exception('Không mở được cửa sổ ứng dụng')
        import webbrowser
        webbrowser.open(url)
        message('Không mở được cửa sổ ứng dụng (có thể thiếu Microsoft Edge WebView2). '
                'Ứng dụng đang chạy trong trình duyệt. Bấm OK để thoát hẳn.')
    server.should_exit = True


if __name__ == '__main__':
    _safe_utf8_stdio()
    try:
        main()
    except SystemExit:
        raise
    except BaseException:
        try:
            log.exception('Lỗi nghiêm trọng')
        except Exception:
            pass
        if '--selftest' in sys.argv:
            sys.exit(1)
        message('Ứng dụng gặp lỗi và phải đóng.\n\n' + traceback.format_exc()[-600:])
