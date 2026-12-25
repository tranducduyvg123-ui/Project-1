"""Continuous regression gate for Video Dub Tool (no network; stdlib only
before dependencies are installed, with the NumPy TTS benchmark optional).

Run directly or through ci_check.py before PyInstaller creates an artifact:
    python regression_check.py

The suite deliberately mocks every translation provider. It must never use a
real API key, browser cookie, Douyin/YouTube download, or external network.
Packaged endpoint smoke checks live in desktop.selftest(), because only the
packaged app has FastAPI/uvicorn and the staged static directory available.
"""
import ast
import collections
import io
import json
import os
import pathlib
import re
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.request

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

ROOT = pathlib.Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# paths/settings/jobs read VDT_DATA at import time. Point them at a throwaway
# directory before importing those modules so CI never touches user data.
_REGRESSION_TMP = tempfile.TemporaryDirectory(prefix='vdt-regression-')
os.environ['VDT_DATA'] = _REGRESSION_TMP.name

import pipeline as P  # noqa: E402

PROVIDERS = ('anthropic', 'gemini', 'openai', 'deepseek', 'openrouter', 'custom')
KEY_ENVS = {
    'anthropic': 'ANTHROPIC_API_KEY', 'gemini': 'GEMINI_API_KEY',
    'openai': 'OPENAI_API_KEY', 'deepseek': 'DEEPSEEK_API_KEY',
    'openrouter': 'OPENROUTER_API_KEY', 'custom': 'CUSTOM_API_KEY',
}
MODEL_ENVS = {
    'anthropic': 'CLAUDE_MODEL', 'gemini': 'GEMINI_MODEL',
    'openai': 'OPENAI_MODEL', 'deepseek': 'DEEPSEEK_MODEL',
    'openrouter': 'OPENROUTER_MODEL', 'custom': 'CUSTOM_MODEL',
}
DEFAULT_MODELS = {
    'anthropic': 'claude-sonnet-5-5', 'gemini': 'gemini-2.5-flash',
    'openai': 'gpt-4o-mini', 'deepseek': 'deepseek-flash',
    'openrouter': 'openai/gpt-4o-mini', 'custom': 'custom-model-test',
}
FAKE_KEY = 'sk-regression-SECRET-do-not-leak'


class _Env:
    """Restore environment exactly after a check, including deletions."""

    def __init__(self, **values):
        self.values = values
        self.old = {}

    def __enter__(self):
        for key, value in self.values.items():
            self.old[key] = os.environ.get(key)
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = str(value)
        return self

    def __exit__(self, *exc):
        for key, value in self.old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        return False


class _Response:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode('utf-8')

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.payload


def _provider_env(provider):
    values = {'TRANSLATE_PROVIDER': provider, 'CUSTOM_BASE_URL': 'https://custom.example.test/v1'}
    for name in PROVIDERS:
        values[KEY_ENVS[name]] = FAKE_KEY
        values[MODEL_ENVS[name]] = DEFAULT_MODELS[name]
    return values


def _mock_urlopen(calls, *, text='ok', status=None):
    def fake(req, timeout=None):
        body = json.loads(req.data.decode('utf-8')) if req.data else {}
        headers = {k.lower(): v for k, v in req.header_items()}
        calls.append({'url': req.full_url, 'method': req.get_method(),
                      'headers': headers, 'body': body, 'timeout': timeout})
        if status:
            raise urllib.error.HTTPError(req.full_url, status, 'mock', {}, io.BytesIO(b'{}'))
        if 'generativelanguage.googleapis.com' in req.full_url:
            return _Response({'candidates': [{'content': {'parts': [{'text': text}]}}]})
        return _Response({'choices': [{'message': {'content': text}}]})
    return fake


def _install_fake_anthropic(calls, *, text='ok', status=None):
    module = types.ModuleType('anthropic')

    class FakeError(Exception):
        def __init__(self, code):
            super().__init__(f'mock anthropic {code} {FAKE_KEY}')
            self.status_code = code

    class Messages:
        def create(self, **kwargs):
            calls.append(kwargs)
            if status:
                raise FakeError(status)
            block = types.SimpleNamespace(type='text', text=text)
            return types.SimpleNamespace(content=[block])

    class Anthropic:
        def __init__(self, *args, **kwargs):
            self.messages = Messages()

    module.Anthropic = Anthropic
    old = sys.modules.get('anthropic')
    sys.modules['anthropic'] = module
    return old


def _restore_anthropic(old):
    if old is None:
        sys.modules.pop('anthropic', None)
    else:
        sys.modules['anthropic'] = old


def check_provider_generate_and_test_key_contract():
    """Every provider: endpoint, auth header, model, payload and response."""
    old_urlopen = urllib.request.urlopen
    try:
        for provider in PROVIDERS:
            calls = []
            old_anthropic = None
            if provider == 'anthropic':
                old_anthropic = _install_fake_anthropic(calls, text='ok')
            else:
                urllib.request.urlopen = _mock_urlopen(calls, text='ok')
            try:
                with _Env(**_provider_env(provider)):
                    # Same call shape as POST /api/settings/test-key.
                    assert P.provider_generate('Trả lời ngắn gọn.', 'ok', max_tokens=8) == 'ok'
            finally:
                if provider == 'anthropic':
                    _restore_anthropic(old_anthropic)
            assert len(calls) == 1, (provider, calls)
            call = calls[0]
            if provider == 'anthropic':
                assert call['model'] == DEFAULT_MODELS[provider]
                assert call['max_tokens'] == 8
                assert call['messages'] == [{'role': 'user', 'content': 'ok'}]
            elif provider == 'gemini':
                assert call['url'].endswith('/models/gemini-2.5-flash:generateContent'), call
                assert call['headers'].get('x-goog-api-key') == FAKE_KEY
                assert FAKE_KEY not in call['url'], 'Gemini key must not be in URL/logs'
                assert call['body']['generationConfig']['maxOutputTokens'] == 8
            else:
                expected_base = {
                    'openai': 'https://api.openai.com/v1',
                    'deepseek': 'https://api.deepseek.com',
                    'openrouter': 'https://openrouter.ai/api/v1',
                    'custom': 'https://custom.example.test/v1',
                }[provider]
                assert call['url'] == expected_base + '/chat/completions', call
                assert call['headers'].get('authorization') == 'Bearer ' + FAKE_KEY
                assert call['body']['model'] == DEFAULT_MODELS[provider], call
                assert call['body']['max_tokens'] == 8
                assert call['body']['messages'][-1] == {'role': 'user', 'content': 'ok'}
                if provider == 'deepseek':
                    assert call['body']['thinking'] == {'type': 'disabled'}, call
    finally:
        urllib.request.urlopen = old_urlopen


def check_provider_translation_all_providers():
    """Translation integration, not just test-key, for all six providers."""
    translated = json.dumps([{'i': 0, 't': 'Xin chào'}, {'i': 1, 't': 'Tạm biệt'}],
                            ensure_ascii=False)
    segs = [{'start': 0.0, 'end': 1.0, 'text': 'Hello'},
            {'start': 1.0, 'end': 2.0, 'text': 'Goodbye'}]
    old_urlopen = urllib.request.urlopen
    try:
        for provider in PROVIDERS:
            calls = []
            old_anthropic = None
            if provider == 'anthropic':
                old_anthropic = _install_fake_anthropic(calls, text=translated)
            else:
                urllib.request.urlopen = _mock_urlopen(calls, text=translated)
            try:
                with _Env(**_provider_env(provider)):
                    out = P.translate(segs, 'vi', lambda _msg: None)
            finally:
                if provider == 'anthropic':
                    _restore_anthropic(old_anthropic)
            assert [x['text'] for x in out] == ['Xin chào', 'Tạm biệt'], (provider, out)
            assert calls, provider
    finally:
        urllib.request.urlopen = old_urlopen


def check_provider_errors_are_vietnamese_and_secret_free():
    expected = {
        400: 'từ chối yêu cầu', 401: 'không đúng hoặc đã bị thu hồi',
        402: 'không đủ số dư', 403: 'không có quyền dùng mô hình',
        404: 'Không tìm thấy mô hình', 429: 'giới hạn tần suất',
        500: 'HTTP 500',
    }
    old_urlopen = urllib.request.urlopen
    try:
        for provider in PROVIDERS:
            for status, needle in expected.items():
                # Error-mapping isolation: a tripped circuit from the
                # previous status must not mask this provider message.
                P._reset_provider_circuit()
                calls = []
                old_anthropic = None
                if provider == 'anthropic':
                    old_anthropic = _install_fake_anthropic(calls, status=status)
                else:
                    urllib.request.urlopen = _mock_urlopen(calls, status=status)
                try:
                    with _Env(**_provider_env(provider), PROVIDER_RETRY_DELAY='0',
                              VDT_PROVIDER_CIRCUIT_DELAY='0'):
                        try:
                            P.provider_generate('system', 'ok', max_tokens=8)
                        except RuntimeError as exc:
                            message = str(exc)
                        else:
                            raise AssertionError(f'{provider} HTTP {status} did not fail')
                finally:
                    if provider == 'anthropic':
                        _restore_anthropic(old_anthropic)
                assert needle in message, (provider, status, message)
                assert FAKE_KEY not in message, (provider, status, message)
                assert '[object Object]' not in message
            # Missing key must be a clear settings instruction, never a network call.
            values = _provider_env(provider)
            values[KEY_ENVS[provider]] = ''
            calls = []
            urllib.request.urlopen = _mock_urlopen(calls)
            old_anthropic = _install_fake_anthropic(calls) if provider == 'anthropic' else None
            try:
                with _Env(**values):
                    try:
                        P.provider_generate('system', 'ok', max_tokens=8)
                    except RuntimeError as exc:
                        assert 'Chưa nhập khóa API' in str(exc), (provider, exc)
                    else:
                        raise AssertionError(f'{provider} missing key did not fail')
            finally:
                if provider == 'anthropic':
                    _restore_anthropic(old_anthropic)
            assert not calls, (provider, calls)
        # Transient 503 retries and succeeds; auth errors above do not.
        calls = []
        state = {'n': 0}
        ok_open = _mock_urlopen(calls)
        err_open = _mock_urlopen(calls, status=503)
        def flaky(req, timeout=None):
            state['n'] += 1
            return err_open(req, timeout=timeout) if state['n'] == 1 else ok_open(req, timeout=timeout)
        urllib.request.urlopen = flaky
        with _Env(**_provider_env('deepseek'), PROVIDER_RETRY_DELAY='0'):
            assert P.provider_generate('system', 'ok', max_tokens=8) == 'ok'
        assert state['n'] == 2
        # HTTP 500/529 are transient too; 401 is not.
        assert P._is_transient_provider_error('Máy chủ DeepSeek đang lỗi (HTTP 500).')
        assert P._is_transient_provider_error('Nhà cung cấp trả nội dung rỗng (HTTP 503).')
        assert not P._is_transient_provider_error('Khóa API DeepSeek không đúng (HTTP 401).')
    finally:
        urllib.request.urlopen = old_urlopen

    # One batch dying on persistent empty/503 must FAIL translation
    # (never complete 24/36): clean lines are checkpointed per sentence
    # and a retry only re-asks the missing lines.
    import tempfile as _tf
    orig_generate = P.provider_generate
    segs = [{'start': float(i * 2), 'end': float(i * 2 + 1),
             'text': '我们回家' + chr(0x5000 + i)} for i in range(36)]
    logs = []
    try:
        def flaky_batch(system, payload, max_tokens=4096, timeout=45):
            if chr(0x5000) in payload and '"probe"' not in payload and '"context_after"' in payload and payload.index(chr(0x5000)) < payload.index('context_after'):
                raise RuntimeError('Nhà cung cấp trả nội dung rỗng (HTTP 503).')
            import json as _json
            try:
                lines = _json.loads(payload)['lines']
            except Exception:
                return 'Ne întoarcem acasă.'
            words = ('deal vale lac izvor stâncă peșteră insulă țărm plajă port '
                     'soare lună stea râu munte mare pădure câmp sat oraș '
                     'casă drum pod floare copac pasăre cal câine pisică '
                     'carte masă scaun ușă fereastră grădină').split()
            return _json.dumps([{'i': ln['i'],
                                 't': 'Ne întoarcem acasă lângă ' + words[(ord(ln['t'][-1]) - 0x5000) % len(words)] + '.'}
                                for ln in lines], ensure_ascii=False)
        P.provider_generate = flaky_batch
        progress_events = []
        with _tf.TemporaryDirectory() as td, _Env(VDT_TRANSLATE_RETRY_DELAY='0',
                                                  VDT_TRANSLATE_WORKERS='3'):
            cache = str(pathlib.Path(td) / 'partial.json')
            try:
                P.translate(segs, 'ro', logs.append, partial_cache=cache,
                            progress=lambda f, c, t, label:
                            progress_events.append((f, c, t)))
                raise AssertionError('degraded translation must fail the gate')
            except RuntimeError as exc:
                assert 'checkpoint' in str(exc), exc
            saved = json.loads(pathlib.Path(cache).read_text('utf-8'))
            # Identity-bound checkpoint format: {'_key': ..., 'lines': {...}}
            assert len(saved.get('lines') or {}) >= 20, saved
            # Progress counts only real translated lines: one failed
            # 12-line batch must leave the UI at 24/36, never 36/36.
            assert progress_events and max(c for _f, c, _t in progress_events) == 24, progress_events
            assert max(f for f, _c, _t in progress_events) < 0.67, progress_events
            # Retry with a healthy provider fills only the missing batch.
            asked = []
            def healthy(system, payload, max_tokens=4096, timeout=45):
                asked.append(payload)
                return flaky_batch(system, 'x') if False else _healthy(payload)
            def _healthy(payload):
                try:
                    lines = json.loads(payload)['lines']
                except Exception:
                    return 'Ne întoarcem acasă acum.'
                words = ('deal vale lac izvor stâncă peșteră insulă țărm plajă port '
                         'soare lună stea râu munte mare pădure câmp sat oraș '
                         'casă drum pod floare copac pasăre cal câine pisică '
                         'carte masă scaun ușă fereastră grădină').split()
                return json.dumps([{'i': ln['i'],
                                    't': 'Ne întoarcem acasă lângă ' + words[(ord(ln['t'][-1]) - 0x5000) % len(words)] + '.'}
                                   for ln in lines], ensure_ascii=False)
            P.provider_generate = healthy
            out2 = P.translate(segs, 'ro', logs.append, partial_cache=cache)
            assert all(x['text'].strip() for x in out2), out2
            assert asked and all(chr(0x5000 + 24) not in p.split('context_after')[0] for p in asked), asked
        # Provider-wide outage: stops, message promises checkpoint resume.
        P.provider_generate = lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError('Nhà cung cấp trả nội dung rỗng (HTTP 503).'))
        with _Env(VDT_TRANSLATE_RETRY_DELAY='0'):
            try:
                P.translate(segs[:12], 'ro', logs.append)
            except RuntimeError as exc:
                assert 'checkpoint' in str(exc), exc
            else:
                raise AssertionError('provider-wide outage must stop')
        assert any('thử lại sau' in m for m in logs), logs
        # Build #89: DeepSeek 503 from sentence zero.  A one-line
        # probe must fail over to another saved-key provider before
        # batches start, and with no fallback it must stop after the
        # bounded probe instead of launching every batch.
        probe_calls = []
        def probe_fallback(system, payload, max_tokens=4096, timeout=45):
            provider = os.environ.get('TRANSLATE_PROVIDER')
            probe_calls.append(provider)
            if provider == 'deepseek':
                raise RuntimeError('Nhà cung cấp trả nội dung rỗng (HTTP 503).')
            try:
                lines = json.loads(payload)['lines']
            except Exception:
                return 'Ne întoarcem acasă acum.'
            words = ('deal vale lac izvor stâncă peșteră insulă țărm plajă port '
                     'soare lună stea râu munte mare pădure câmp sat oraș '
                     'casă drum pod floare copac').split()
            return json.dumps([{'i': ln['i'],
                                't': 'Ne întoarcem acasă lângă ' + words[(ord(ln['t'][-1]) - 0x5000) % len(words)] + '.'}
                               for ln in lines], ensure_ascii=False)
        P.provider_generate = probe_fallback
        with _Env(TRANSLATE_PROVIDER='deepseek', DEEPSEEK_API_KEY=FAKE_KEY,
                  GEMINI_API_KEY=FAKE_KEY, OPENAI_API_KEY='',
                  ANTHROPIC_API_KEY='', OPENROUTER_API_KEY='',
                  CUSTOM_API_KEY='', VDT_TRANSLATE_RETRY_DELAY='0'):
            out_fb = P.translate(segs[:24], 'ro', logs.append)
            assert all(x['text'].strip() for x in out_fb), out_fb
            assert probe_calls[:2] == ['deepseek', 'gemini'], probe_calls
            assert os.environ['TRANSLATE_PROVIDER'] == 'deepseek'
        probe_calls.clear()
        P.provider_generate = lambda *a, **k: (
            probe_calls.append(os.environ.get('TRANSLATE_PROVIDER')),
            (_ for _ in ()).throw(RuntimeError(
                'Nhà cung cấp trả nội dung rỗng (HTTP 503).')))[1]
        with _Env(TRANSLATE_PROVIDER='deepseek', DEEPSEEK_API_KEY=FAKE_KEY,
                  GEMINI_API_KEY='', OPENAI_API_KEY='', ANTHROPIC_API_KEY='',
                  OPENROUTER_API_KEY='', CUSTOM_API_KEY='', VDT_TRANSLATE_RETRY_DELAY='0'):
            try:
                P.translate(segs[:24], 'ro', logs.append)
                raise AssertionError('probe outage must fail early')
            except RuntimeError as exc:
                assert 'dừng sớm' in str(exc) and 'checkpoint' in str(exc), exc
        assert probe_calls == ['deepseek'] * 4, probe_calls
        # Build #88 screenshot: 6 batches x provider retry 4 x batch
        # retry 4 hammered an overloaded DeepSeek with synchronised
        # waits.  Mass-503 then recovery must trip the shared circuit
        # (concurrency collapses to sequential probing, jittered
        # cooldown), complete from checkpointed lines, and bound the
        # total request count instead of storming.
        import threading as _th, time as _time
        orig_once = P._provider_generate_once
        P.provider_generate = orig_generate  # undo outage mock above
        storm = {'calls': 0, 'in_flight': 0, 'peak_fail': 0, 'peak_ok': 0}
        storm_lock = _th.Lock()
        words = ('deal vale lac izvor stâncă peșteră insulă țărm plajă port '
                 'soare lună stea râu munte mare pădure câmp sat oraș '
                 'casă drum pod floare copac pasăre cal câine pisică '
                 'carte masă scaun ușă fereastră grădină').split()
        def storm_once(system, payload, max_tokens=4096, timeout=45):
            with storm_lock:
                storm['calls'] += 1
                n = storm['calls']
                storm['in_flight'] += 1
                key = 'peak_fail' if n <= 8 else 'peak_ok'
                storm[key] = max(storm[key], storm['in_flight'])
            try:
                _time.sleep(0.03)
                if n <= 8:
                    raise RuntimeError(
                        'Nhà cung cấp trả nội dung rỗng (HTTP 503).')
                try:
                    lines = json.loads(payload)['lines']
                except Exception:
                    return 'Ne întoarcem acasă acum.'
                return json.dumps(
                    [{'i': ln['i'],
                      't': 'Ne întoarcem acasă lângă '
                           + words[(ord(ln['t'][-1]) - 0x5000) % len(words)]
                           + '.'} for ln in lines], ensure_ascii=False)
            finally:
                with storm_lock:
                    storm['in_flight'] -= 1
        segs72 = [{'start': float(i * 2), 'end': float(i * 2 + 1),
                   'text': '我们回家' + chr(0x5000 + i)} for i in range(72)]
        try:
            P._provider_generate_once = storm_once
            P._reset_provider_circuit()
            with _tf.TemporaryDirectory() as td, _Env(
                    VDT_TRANSLATE_RETRY_DELAY='0.01',
                    VDT_TRANSLATE_WORKERS='6',
                    PROVIDER_RETRY_DELAY='0.01',
                    VDT_PROVIDER_CIRCUIT_DELAY='0.02',
                    VDT_PROVIDER_CONCURRENCY='4'):
                cache = str(pathlib.Path(td) / 'partial.json')
                out = P.translate(segs72, 'ro', logs.append,
                                  partial_cache=cache)
                assert all(x['text'].strip() for x in out), out
                assert P._provider_circuit.trips >= 4, storm
                # After the first failures the gate must collapse
                # concurrency (sequential probing), not keep 6 batches
                # retrying in parallel.
                assert storm['peak_ok'] <= 2, storm
                # Bounded requests: 8 failures + ~6 batch successes,
                # nowhere near the old 6 batches x 16 retries.
                assert storm['calls'] <= 24, storm
                saved = json.loads(pathlib.Path(cache).read_text('utf-8'))
                assert len(saved.get('lines') or {}) >= 60, saved
                # Resume from checkpoint asks the provider nothing.
                calls_before = storm['calls']
                out2 = P.translate(segs72, 'ro', logs.append,
                                   partial_cache=cache)
                assert all(x['text'].strip() for x in out2), out2
                assert storm['calls'] == calls_before, storm
        finally:
            P._provider_generate_once = orig_once
            P._reset_provider_circuit()
    finally:
        P.provider_generate = orig_generate


def check_settings_migration_and_secret_hints():
    import paths
    import settings

    assert pathlib.Path(paths.DATA_DIR).resolve() == pathlib.Path(_REGRESSION_TMP.name).resolve()
    old_file, old_cfg = settings.FILE, dict(settings._cfg)
    try:
        with tempfile.TemporaryDirectory() as td:
            settings.FILE = pathlib.Path(td) / 'config.json'
            settings.FILE.write_text(json.dumps({
                'provider': 'not-a-provider',
                'api_key': 'AIza-regression-key',
                'claude_model': 'gemini-2.5-flash',
                'deepseek_model': 'deepseek-chat',
                'voice_gender': 'male',
                'cookie_source': 'coccoc',
                'cookie_profile': '../secret',
                'whisper_model': 'small',
            }), encoding='utf-8')
            settings._cfg = {}
            settings.load()
            cfg = settings.get()
            assert cfg['provider'] == 'gemini'  # migrated Gemini key switches provider
            assert cfg['gemini_api_key'] == 'AIza-regression-key'
            assert cfg['claude_model'] == settings.DEFAULTS['claude_model']
            assert cfg['deepseek_model'] == 'deepseek-flash'
            assert cfg['voice_gender'] == 'male'
            assert cfg['cookie_source'] == 'coccoc'
            assert cfg['cookie_profile'] == 'Default'
            assert cfg['whisper_model'] == 'large-v3-turbo'  # legacy small migrated once
            assert cfg['whisper_turbo_migrated'] is True
            assert os.environ['GEMINI_API_KEY'] == 'AIza-regression-key'
            assert os.environ['DEEPSEEK_MODEL'] == 'deepseek-flash'

            # Saving one provider must not erase another provider's key/model.
            settings.save(provider='deepseek', deepseek_api_key='sk-deepseek-test',
                          deepseek_model='deepseek-flash', cookie_source='file')
            cfg = settings.get()
            assert cfg['provider'] == 'deepseek'
            assert cfg['gemini_api_key'] == 'AIza-regression-key'
            assert cfg['deepseek_api_key'] == 'sk-deepseek-test'
            assert os.environ['TRANSLATE_PROVIDER'] == 'deepseek'
            saved = json.loads(settings.FILE.read_text(encoding='utf-8'))
            assert saved['deepseek_model'] == 'deepseek-flash'
            # After migration, an explicit manual small choice is respected.
            settings.save(whisper_model='small')
            settings.load()
            assert settings.get()['whisper_model'] == 'small'

            # Legacy reasoner name migrates too; corrupt config falls back safely.
            settings.FILE.write_text(json.dumps({'deepseek_model': 'deepseek-reasoner'}),
                                     encoding='utf-8')
            settings.load()
            assert settings.get()['deepseek_model'] == 'deepseek-flash'
            settings.FILE.write_text('{broken json', encoding='utf-8')
            settings.load()
            # Corrupt main config recovers the last saved backup, keys intact.
            assert settings.get()['provider'] == 'deepseek'
            assert cfg['deepseek_api_key'] == 'sk-deepseek-test'
    finally:
        settings.FILE, settings._cfg = old_file, old_cfg
        settings.apply_env()


def check_douyin_and_cookie_regressions():
    # Detailed URL/cookie cases also run in pipeline.run_unit_checks(); these
    # guard the exact user-reported shapes and secret-free diagnostics.
    assert P.normalize_video_url(
        'Chia sẻ https://www.douyin.com/jingxuan?modal_id=7718335696570954411 nhé'
    ) == 'https://www.douyin.com/video/7718335696570954411'
    assert P.normalize_video_url(
        'https://www.douyin.com/video/123456789?previous_page=app_code_link'
    ) == 'https://www.douyin.com/video/123456789'
    assert P._cookie_opts('coccoc', profile='../secret')['cookiesfrombrowser'][1].endswith('Default')
    result = P.test_cookie_source('none')
    assert result['ok'] is False and result['category'] == 'no_douyin_cookies'
    assert 'SECRET' not in json.dumps(result)
    for raw, category in (
        ('Fresh cookies needed', 'cookie_rejected'),
        ('database is locked', 'browser_db_locked'),
        ('Failed to decrypt with DPAPI', 'dpapi_decrypt_failed'),
        ('session expired', 'cookie_expired'),
        ('not available in your country', 'region_blocked'),
    ):
        assert P.classify_cookie_error(raw) == category
        assert raw not in P.cookie_error_message(category, 'coccoc')


def check_voice_ocr_aspect_subtitle_regressions():
    # Full historical regressions are in run_unit_checks; keep explicit
    # high-value assertions here so failures name the broken user feature.
    assert P._voice_candidates('ro', 'male') == ['ro-RO-EmilNeural']
    assert P._voice_candidates('ro', 'female') == ['ro-RO-AlinaNeural']
    assert P._gtts_marker('ro', 'male') == 'gtts-ro-male-pitch'
    # Piper Mihai offline: chỉ ro/nam, không bao giờ thay giọng nữ.
    assert P.PIPER_MARKER == 'piper-ro-mihai'
    assert P._piper_applicable('ro', 'male')
    assert not P._piper_applicable('ro', 'female')
    assert not P._piper_applicable('vi', 'male')
    assert P._tts_job_state()['prefer_piper'] is False
    for lang in P.VOICES:
        for gender in ('female', 'male'):
            for profile in P.VOICE_PROFILES:
                candidates = P._voice_candidates(lang, gender, profile=profile)
                assert candidates
                assert all(P._voice_gender(lang, voice) == gender for voice in candidates)
                assert all(voice.startswith(P.VOICE_LOCALES[lang] + '-') for voice in candidates)

    assert P._sanitize_ocr_box((0, 1, .05, .38, .90, .09), score=.97,
                               text='wide band', sensitivity=50) is None
    assert P._sanitize_ocr_box((0, 1, .20, .72, .60, .045), score=.70,
                               text='Original Untertitel', sensitivity=50) is not None
    chain = P._blurred_cover_chain(
        'vsrc', 'v0', [(0, 2, .2, .8, .6, .05)],
        P.normalize_render_options({'cover_strength': 100}), (1280, 720),
        tag='regression', ocr=True)
    assert 'geq=' not in chain and 'alphamerge' in chain
    # Natural cover: glyph-mask Telea inpainting is primary, blur is the
    # fallback; mask guards reject broad blocks, budget caps the pre-pass
    # inside the 5-minute total, cache key tracks boxes.
    P._inpaint_unit_check()
    assert P._inpaint_budget_seconds(300) == 330.0
    assert P.INPAINT_MAX_MASK_COVERAGE <= 0.62
    pipe_src = (ROOT / 'pipeline.py').read_text(encoding='utf-8')
    for needle in ('inpaint_ocr_source', '_text_glyph_mask', 'INPAINT_TELEA',
                   'segment-plate-v40-replicate-reuse-mask-v41-stride-overlap', "('inpaint', 'none', cleaned)"):
        assert needle in pipe_src, needle
    assert 'opencv-python-headless' in (ROOT / 'requirements.txt').read_text(encoding='utf-8')
    # Speed: detector-only OCR (no cls/rec), parallel engines, learned
    # zone gating, background OCR->inpaint chain, NVENC balanced p3/CQ21.
    for needle in ('LAMA_MODEL_SHA256', '_build_lama_plates',
                   '_glyph_residual', '_ocr_max_boxes', 'fill_boxes=True',
                   'VDT_NO_LAMA_DOWNLOAD'):
        assert needle in pipe_src, needle
    assert P._ocr_max_boxes(75) >= 64
    for needle in ('use_cls=False, use_rec=False', 'OCR_DET_ONLY_SCORE',
                   '_ocr_worker_count', "zones = ('bottom',)",
                   "'balanced':('p3','21')", '_cleaned_source'):
        assert needle in pipe_src, needle
    jobs_src = (ROOT / 'jobs.py').read_text(encoding='utf-8')
    assert '_ocr_then_inpaint' in jobs_src and '_cleaned_source' in jobs_src
    det_item = [[[200, 460], [700, 460], [700, 495], [200, 495]]]
    dets = P._ocr_detections_from_result(det_item, 960, 540)
    assert len(dets) == 1 and dets[0][7] == P.OCR_DET_ONLY_SCORE, dets
    # AI OCR Auto Scan & Smart Cover: stage order, representative real
    # frames, temporal masks, broad-blur validation, timeout.
    P._ocr_scan_unit_check()
    html = (ROOT / 'index.html').read_text(encoding='utf-8')
    for label in ('SCAN OCR', 'Initializing', 'Extracting Frames',
                  'Detecting Text', 'Generating Masks', 'Preview Ready'):
        assert label in html, label
    js = (ROOT / 'app.js').read_text(encoding='utf-8')
    for needle in ('startOcrScan', 'pollOcrScan', 'renderOcrScanResults',
                   'ocr-beforeafter', '/api/ocr-scan'):
        assert needle in js, needle

    assert P.normalize_render_options({})['aspect_mode'] == 'blur_pad'
    assert P.aspect_output_size((1920, 1080), {'aspect_ratio': '9:16'}) == (1080, 1920)
    square = P.aspect_output_size((576, 1024), {'aspect_ratio': '1:1'})
    assert square[0] == square[1] and square[0] % 2 == 0 and square[0] <= 1920
    style = P.subtitle_style({'sub_size': 16, 'sub_bold': True, 'sub_italic': True},
                             (960, 960))
    for needle in ('PlayResX=960', 'MarginL=38', 'MarginR=38', 'WrapStyle=0',
                   'Bold=-1', 'Italic=-1'):
        assert needle in style, needle
    default_sub = P.normalize_render_options({})
    assert default_sub['sub_font'] == 'Arial Narrow' and default_sub['sub_italic']
    assert default_sub['sub_size'] == 19 and default_sub['sub_weight'] == 900 and default_sub['sub_outline'] == 2 and default_sub['sub_scale_x'] == 90
    assert 'BorderStyle=1' in P.subtitle_style({}, (1920, 1080))
    assert 'data-preset="reference"' in html and 'TE SIMȚI ÎMPINS' in html
    assert 'sub_scale_x' in js and 'scaleX(${o.sub_scale_x / 100})' in js
    assert P.run_unit_checks()


def check_queue_store_regressions():
    import jobs

    store = jobs.Store()
    jid = store.create('https://example.test/video', 'https://example.test/video',
                       {'langs': ['ro']})
    job = store.get(jid)
    assert job['status'] == 'queued'
    assert job['steps'] == ['download', 'transcribe', 'translate', 'dub', 'render']
    store.set_paused(jid, True)
    assert store.get(jid)['paused'] is True
    store.set_paused(jid, False)
    assert store.get(jid)['paused'] is False
    store.request_cancel(jid)
    assert store.get(jid)['status'] == 'cancelled'
    store.retry(jid)
    job = store.get(jid)
    assert job['status'] == 'queued' and job['progress'] == 0 and job['error'] is None
    store.delete(jid)
    assert store.get(jid) is None
    # Batch snapshot: mutating caller options after create must not leak
    # into queued jobs; same batch/settings hash across the batch.
    opts = {'langs': ['ro'], 'gender': 'male', 'batch_id': 'abcd1234abcd1234',
            'locked_voices': {'ro': 'ro-RO-EmilNeural'}, 'sub_size': 24}
    ids = [store.create(f'https://example.test/{i}', f'https://example.test/{i}', opts) for i in range(3)]
    opts['gender'] = 'female'; opts['locked_voices']['ro'] = 'ro-RO-AlinaNeural'; opts['sub_size'] = 12
    batch = [store.get(i) for i in ids]
    assert {j['batch_id'] for j in batch} == {'abcd1234abcd1234'}
    assert len({j['settings_hash'] for j in batch}) == 1
    assert all(j['options']['gender'] == 'male' and j['options']['sub_size'] == 24 for j in batch)
    assert all(j['options']['locked_voices']['ro'] == 'ro-RO-EmilNeural' for j in batch)
    for i in ids: store.delete(i)
    js = (ROOT / 'app.js').read_text(encoding='utf-8')
    assert js.count('structuredClone(snapshot)') == 2 and 'options: options()' not in js
    # Final copy is atomic: a failed copy leaves no truncated finished MP4
    # and no .part residue; a good copy lands byte-identical.
    import settings as _settings
    with tempfile.TemporaryDirectory() as _td:
        _src = pathlib.Path(_td) / 'out_ro.mp4'; _src.write_bytes(b'x' * 4096)
        _old_out = _settings.output_dir
        _settings.output_dir = lambda: pathlib.Path(_td) / 'final'
        try:
            _dst = jobs.export_copy(_src, 'Phim hay', 'ro')
            assert _dst.read_bytes() == b'x' * 4096
            assert not list((pathlib.Path(_td) / 'final').glob('*.part'))
            _real_copy2 = jobs.shutil.copy2
            def _boom(a, b):
                pathlib.Path(b).write_bytes(b'partial'); raise OSError('disk full')
            jobs.shutil.copy2 = _boom
            try:
                try:
                    jobs.export_copy(_src, 'Phim hay', 'ro'); assert False
                except OSError:
                    pass
            finally:
                jobs.shutil.copy2 = _real_copy2
            assert not (pathlib.Path(_td) / 'final' / 'Phim hay - ro (2).mp4').exists()
            assert not list((pathlib.Path(_td) / 'final').glob('*.part'))
        finally:
            _settings.output_dir = _old_out
    # Prosody: energetic is not one uniform rate/pitch; punctuation shapes it.
    plans = [P.prosody_plan(t, 'energetic', i, 5, {'rate':7,'pitch':5,'volume':8}) for i,t in enumerate([
        'Ai auzit ce s-a întâmplat?', 'Nu se poate!', 'Și apoi...', 'A plecat.', 'O propoziție foarte lungă despre familie; despre casă și despre tot ce a pierdut în acea zi grea de iarnă.'])]
    assert len({(x['tuning']['rate'], x['tuning']['pitch']) for x in plans}) >= 4
    assert plans[0]['tuning']['pitch'] > plans[3]['tuning']['pitch']
    assert plans[2]['pause_ms'] > plans[3]['pause_ms']
    assert len(plans[4]['clauses']) == 2
    assert P.prosody_plan('Nu se poate!', 'energetic', 1, 5, {'rate':7,'pitch':5,'volume':8}) == plans[1]


def _routes_from_main():
    tree = ast.parse((ROOT / 'main.py').read_text(encoding='utf-8'), filename='main.py')
    routes = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call) or not decorator.args:
                continue
            func = decorator.func
            if (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
                    and func.value.id == 'app' and func.attr in ('get', 'post', 'delete', 'put', 'patch')):
                path = decorator.args[0]
                if isinstance(path, ast.Constant) and isinstance(path.value, str):
                    routes.add((func.attr.upper(), path.value))
    return routes


def check_ui_ids_handlers_and_api_contract():
    html = (ROOT / 'index.html').read_text(encoding='utf-8')
    js = (ROOT / 'app.js').read_text(encoding='utf-8')
    ids = re.findall(r'\bid="([^"]+)"', html)
    duplicates = [name for name, count in collections.Counter(ids).items() if count > 1]
    assert not duplicates, f'duplicate HTML ids: {duplicates}'
    refs = set(re.findall(r"\$\('#([A-Za-z0-9_-]+)'\)", js))
    dynamic_ids = {'videoPreview'}  # created by the file-preview handler
    missing = sorted(refs - set(ids) - dynamic_ids)
    assert not missing, f'app.js references missing HTML ids: {missing}'

    # Provider fields are addressed dynamically as $('#' + k + 'ApiKey'), etc.
    for provider in ('gemini', 'openai', 'deepseek', 'openrouter', 'custom'):
        for suffix in ('ApiKey', 'KeyState', 'Model'):
            assert provider + suffix in ids, provider + suffix
    for required in ('provider', 'testKey', 'testMsg', 'cookieSource', 'cookieProfile',
                     'testCookies', 'jobs', 'activityLog', 'topupBody', 'queuePills',
                     'aspectRatio', 'aspectMode', 'subFont', 'subBold', 'subItalic',
                     'coverMode', 'coverPreview', 'ocrPreviewBtn', 'ocrScanBtn',
                     'ocrScanStatus', 'ocrScanStages', 'ocrScanResults',
                     'ocrScanRetryBtn'):
        assert required in ids, required

    # Every queue action rendered by JS must have a delegated handler branch.
    rendered_actions = {'settings', 'open', 'reveal', 'retry', 'pause', 'resume', 'cancel', 'del'}
    for action in rendered_actions:
        assert f"data-act=\"{action}\"" in js or f"'{action}'" in js, action
        assert (f"b.dataset.act === '{action}'" in js
                or "['pause','resume','cancel'].includes(b.dataset.act)" in js), action

    # Local OCR only: no AI-vision UI, options, endpoints or frame upload.
    for needle in ('ocrAiFallback', 'ocrAiProvider', 'ocr_ai_fallback',
                   'AI vision', 'Qwen-VL'):
        assert needle not in js and needle not in html, needle
    main_src = (ROOT / 'main.py').read_text(encoding='utf-8')
    pipe_src = (ROOT / 'pipeline.py').read_text(encoding='utf-8')
    for needle in ('ocr_ai_fallback', '_vision_detect_frame', '_VISION_PROMPT'):
        assert needle not in main_src and needle not in pipe_src, needle
    assert 'OCR chạy hoàn toàn trên máy' in html

    routes = _routes_from_main()
    required_routes = {
        ('GET', '/api/config'), ('GET', '/api/settings'), ('POST', '/api/settings'),
        ('POST', '/api/settings/test-key'), ('GET', '/api/fonts'),
        ('POST', '/api/voice-gender'), ('POST', '/api/cookies'),
        ('POST', '/api/cookies/test'), ('POST', '/api/music'),
        ('POST', '/api/voice-preview'), ('POST', '/api/ocr-preview'),
        ('POST', '/api/ocr-scan'), ('GET', '/api/ocr-scan/{scan_id}'),
        ('POST', '/api/ocr-scan/{scan_id}/retry'),
        ('GET', '/api/ocr-scan/{scan_id}/preview/{name}'),
        ('GET', '/api/jobs'), ('POST', '/api/jobs'), ('POST', '/api/upload'),
        ('POST', '/api/jobs/{jid}/retry'), ('POST', '/api/jobs/{jid}/pause'),
        ('POST', '/api/jobs/{jid}/resume'), ('POST', '/api/jobs/{jid}/cancel'),
        ('GET', '/api/jobs/{jid}/thumbnail'), ('DELETE', '/api/jobs/{jid}'),
        ('POST', '/api/local-preview'), ('GET', '/api/local-preview/{pid}'),
        ('POST', '/api/local-preview/{pid}/proxy'),
        ('GET', '/api/local-preview/{pid}/thumb'),
        ('GET', '/api/local-preview/{pid}/original'),
        ('GET', '/api/local-preview/{pid}/proxy'),
        ('POST', '/api/open'),
    }
    assert required_routes <= routes, sorted(required_routes - routes)

    # Literal frontend API calls must correspond to a backend route. Dynamic
    # job-action URLs are covered by required_routes above.
    literal_calls = set(re.findall(r"api\('(/api/[^']+)'", js))
    route_paths = {path for _method, path in routes}
    assert literal_calls <= route_paths, sorted(literal_calls - route_paths)
    assert "await saveSettings();\n    const r = await api('/api/settings/test-key'" in js, \
        'test-key must save the currently selected provider/key/model first'
    assert '[object Object]' not in js
    main_src = (ROOT / 'main.py').read_text(encoding='utf-8')
    for needle in ('_cookie_profile_default', '_provider_default', '_whisper_default',
                   '_cookie_source_default', '_model_not_empty', 'max_tokens=64'):
        assert needle in main_src, f'empty-settings test-key guard lost: {needle}'
    assert "cookie_profile: $('#cookieProfile').value || 'Default'" in js

    # Preview modal regression: HEVC black picture + dialog overflow/clipped controls.
    css = (ROOT / 'style.css').read_text(encoding='utf-8')
    for needle in ('dialog.video-preview-dialog{', 'width:min(94vw,960px)',
                   'dialog.video-preview-dialog video{', 'width:100%',
                   'object-fit:contain', 'max-height:calc(100vh - 150px)'):
        assert needle in css, f'preview modal CSS lost: {needle}'
    assert 'width:min(80vw,900px)' not in js, 'video must not overflow its dialog'
    for needle in ('canvasIsBlack', 'backendPreview', 'waitProxy', 'openVideoPreview',
                   '/api/local-preview', 'needsProxy', 'stopVideoPreview',
                   'previewingFile===x', "addEventListener('cancel',stop)",
                   "addEventListener('pagehide',stopVideoPreview)"):
        assert needle in js, f'preview codec fallback lost: {needle}'
    assert 'v.pause()' in js and "v.removeAttribute('src')" in js and 'v.load()' in js
    assert 'URL.revokeObjectURL(x.url)' in js
    assert not P.preview_playable('.mp4', 'hevc', 'aac')
    assert P.preview_playable('.mp4', 'h264', 'aac')
    main_src2 = (ROOT / 'main.py').read_text(encoding='utf-8')
    for needle in ('make_preview_thumbnail', 'make_preview_proxy', 'validate_input_video'):
        assert needle in main_src2, f'preview backend lost: {needle}'


def check_packaged_smoke_contract():
    desktop = (ROOT / 'desktop.py').read_text(encoding='utf-8')
    for needle in ('def selftest():', 'endpoint smoke', '/api/config',
                   '/api/settings', '/api/jobs', '/api/fonts',
                   '/api/cookies/test', 'SELFTEST',
                   'ui_static_parity', "'/app.js'", "'/style.css'",
                   'id="aspectRatio"', 'id="coverMode"'):
        assert needle in desktop, f'packaged selftest lost: {needle}'
    spec = (ROOT / 'VideoDubTool.spec').read_text(encoding='utf-8')
    for needle in ("'vdt_app.pipeline'", 'missing in PYZ', 'cudart64_12.dll'):
        assert needle in spec, f'packaging guard lost: {needle}'


def check_performance_pipeline_regressions():
    """Mock benchmarks: parallel network stages must beat sequential waits."""
    # Translation: 60 sentences = 3 batches, each mocked at 0.20s.
    segs = [{'start': i * 2.0, 'end': i * 2.0 + 1.5, 'text': f'câu {i}'}
            for i in range(60)]
    old_generate = P.provider_generate
    _conc = {'now': 0, 'peak': 0}
    _conc_lock = threading.Lock()
    def slow_generate(system, payload, max_tokens=4096, **_kw):
        with _conc_lock:
            _conc['now'] += 1
            _conc['peak'] = max(_conc['peak'], _conc['now'])
        try:
            time.sleep(0.20)
        finally:
            with _conc_lock:
                _conc['now'] -= 1
        batch = json.loads(payload)['lines']
        return json.dumps([{'i': x['i'], 't': 'propoziția ' + x['t'].split()[-1]} for x in batch],
                          ensure_ascii=False)
    try:
        P.provider_generate = slow_generate
        started = time.monotonic()
        translated = P.translate(segs, 'ro', lambda _m: None)
        elapsed = time.monotonic() - started
    finally:
        P.provider_generate = old_generate
    assert [x['text'] for x in translated] == [f'propoziția {i}' for i in range(60)]
    # Parallelism proof is peak concurrency, not wall time: a loaded
    # CI/VM runner inflates elapsed (observed 1.62s under contention
    # with correct parallelism) and must not flake the build gate.
    # Serial execution would peak at 1; workers=3 must overlap.
    assert _conc['peak'] >= 2, f"translation not parallel: peak={_conc['peak']}"
    assert elapsed < 6.0, f'parallel translation pathologically slow: {elapsed:.2f}s'

    # TTS: 12 sentences mocked at 0.10s each; bounded workers=3.
    # ci_check runs before dependencies are installed, so NumPy (used by
    # build_dub's audio mixing) may be absent. This benchmark is optional:
    # skip only it, never fail the whole pre-dependency gate.
    try:
        import numpy as np
    except ModuleNotFoundError:
        np = None
        print('SKIP regression: parallel TTS benchmark (numpy not installed yet)')
    if np is not None:
        saved = {k: getattr(P, k) for k in ('duration', 'decode', 'synth')}
        _tconc = {'now': 0, 'peak': 0}
        _tconc_lock = threading.Lock()
        def slow_synth(text, voice, out, **kwargs):
            with _tconc_lock:
                _tconc['now'] += 1
                _tconc['peak'] = max(_tconc['peak'], _tconc['now'])
            try:
                time.sleep(0.10)
            finally:
                with _tconc_lock:
                    _tconc['now'] -= 1
            pathlib.Path(out).write_bytes(b'x' * 2048)
            return {voice}
        try:
            P.duration = lambda _p: 24.0
            def _mock_decode(_p, tempo=1.0):
                # Speech-like mock voice: varying f0/envelope per clip.
                # A constant/tone mock is now rejected by the TTS
                # speech-likeness gate, and identical audio for
                # different lines by the duplicate-clip gate.
                import hashlib as _hl
                seed = int(_hl.sha256(str(_p).encode()).hexdigest()[:6], 16)
                tt = np.arange(P.SR // 2) / P.SR
                f0 = 100 + seed % 60 + 30 * np.sin(2 * np.pi * 1.7 * tt)
                ph = np.cumsum(f0) / P.SR + (seed % 628) / 100.0
                sig = sum((0.25 / h) * np.sin(2 * np.pi * h * ph + h * seed % 7)
                          for h in range(1, 12))
                sig = sig * (0.3 + 0.7 * np.abs(np.sin(2 * np.pi * 2.2 * tt)))
                return sig.astype(np.float32)
            P.decode = _mock_decode
            P.synth = slow_synth
            with tempfile.TemporaryDirectory() as td, _Env(VDT_TTS_CACHE=str(pathlib.Path(td) / 'tts')):
                dub_segs = [{'start': i * 2.0, 'end': i * 2.0 + 1.5,
                             'text': f'Propoziția {i}'} for i in range(12)]
                started = time.monotonic()
                P.build_dub('source.mp4', dub_segs, 'ro', 'male', 0.1, td,
                            pathlib.Path(td) / 'dub.wav', lambda _m: None)
                elapsed = time.monotonic() - started
                assert (pathlib.Path(td) / 'dub.wav').is_file()
        finally:
            for key, value in saved.items():
                setattr(P, key, value)
        assert _tconc['peak'] >= 2, f"TTS not parallel: peak={_tconc['peak']}"
        assert elapsed < 6.0, f'parallel TTS pathologically slow: {elapsed:.2f}s'

    # OCR sampling/cache: short clips sample every second for accuracy,
    # and a second call reuses boxes without rescanning.
    assert P._ocr_sample_interval(30) == 0.8
    assert P._ocr_sample_interval(74) == 0.8
    assert P._ocr_sample_interval(300) == 0.8
    assert P._ocr_sample_interval(406) == 0.8
    assert P._ocr_sample_interval(646) == 0.8
    # Bilingual capacity: Chinese+English lines every ~2s on a 646s video
    # need >512 tracked boxes; the old cap dropped short lines.
    assert P._ocr_max_boxes(646) >= 700
    # One missed sample must not leave a hole: same exact line seen at
    # t=0 and t=2.0 (one missed 1s sample) bridges into one covered interval.
    def _det(t, x, y, w, h):
        return [t, t + 0.9, x, y, w, h, ((t, t + 0.9),), 0.91, '', None, 'full_frame']
    bridged = P._cluster_ocr_detections(
        [_det(0.0, .35, .82, .30, .07), _det(2.0, .35, .82, .30, .07)],
        interval=0.65, duration=10)
    assert bridged and len(P._box_intervals(bridged[0])) == 1, bridged
    # Bilingual pair: large Chinese line + smaller English line above it
    # both survive clustering as separate boxes at the same time.
    pair = P._cluster_ocr_detections(
        [_det(0.0, .35, .82, .30, .07), _det(1.0, .35, .82, .30, .07),
         _det(0.0, .25, .75, .50, .035), _det(1.0, .25, .75, .50, .035)],
        interval=0.65, duration=10)
    assert len(pair) == 2, pair
    assert len(P._active_ocr_boxes(pair, 0.5)) == 2
    # Real 383s video: short CJK line (w.14 h.089, one observation,
    # detector-only score .91) must survive clustering, and a merged
    # interval spanning a scene cut must keep its post-cut tail.
    short = P._cluster_ocr_detections(
        [_det(4.8, .43, .878, .139, .089)], interval=0.8, duration=20)
    assert short and P._active_ocr_boxes(short, 5.0), short
    # Crop-only steady state (probe/re-learned zone): taller detector
    # boxes (h.102) with y jitter inflate cluster extent to h~.117;
    # a short bottom line (w.19, aspect <3) must not be dropped by
    # the OCR_MAX_HEIGHT sanitize cap (Luis 383s 103-109s line).
    crop_short = P._cluster_ocr_detections(
        [_det(102.4 + 0.8 * i, .407, y, .19, .102)
         for i, y in enumerate((.866, .872, .866, .877,
                                .872, .866, .877, .872))],
        interval=0.8, duration=383.5)
    assert crop_short and P._active_ocr_boxes(crop_short, 105.0), crop_short
    assert crop_short[0][5] <= P.OCR_MAX_HEIGHT + 1e-9, crop_short
    # The height clamp is caption-zone only: a mid-frame tall box
    # with the same jitter still fails sanitize (no blur band).
    mid_tall = P._cluster_ocr_detections(
        [_det(10.0 + 0.8 * i, .407, y, .19, .102)
         for i, y in enumerate((.40, .406, .40, .411,
                                .406, .40, .411, .406))],
        interval=0.8, duration=60)
    assert not P._active_ocr_boxes(mid_tall, 12.0), mid_tall
    spanning = P._cluster_ocr_detections(
        [_det(239.6, .39, .88, .22, .084), _det(240.0, .39, .88, .22, .084),
         _det(241.6, .39, .88, .22, .084)],
        interval=0.8, duration=300, scene_cuts=(239.72,))
    assert spanning and P._active_ocr_boxes(spanning, 241.0), spanning
    # Adaptive sampling picks the frame where a short subtitle appears
    # between base samples.
    try:
        from PIL import Image as _Image
        with tempfile.TemporaryDirectory() as td:
            frames = []
            for i in range(25):  # 10s at 0.4s probe
                img = _Image.new('RGB', (320, 320), (90, 90, 90))
                if i in (13, 14):  # short line at 5.2-6.0s
                    for yy in range(255, 280):
                        for xx in range(60, 260):
                            img.putpixel((xx, yy), (255, 255, 255))
                fp = str(pathlib.Path(td) / f'{i:05d}.jpg')
                img.save(fp); frames.append(fp)
            _sel, _times = P._select_ocr_sample_frames(frames, 0.4, 1.0, 10)
            assert any(5.0 <= t <= 5.6 for t in _times), _times
    except ImportError:
        pass
    old_ocr = P._ocr_segments
    calls = []
    try:
        P._ocr_segments = lambda *a, **k: calls.append(1) or [(0, 2, .2, .8, .5, .05)]
        with tempfile.TemporaryDirectory() as td:
            source = pathlib.Path(td) / 'source.mp4'
            source.write_bytes(b'video')
            first = P.ocr_segments_cached(td, 'source.mp4', {'cover_mode': 'ocr_bbox'})
            second = P.ocr_segments_cached(td, 'source.mp4', {'cover_mode': 'ocr_bbox'})
        assert first == second and len(calls) == 1
    finally:
        P._ocr_segments = old_ocr

    import jobs
    budgets = jobs._stage_budgets(300)
    assert budgets['total'] == 300
    assert budgets['transcribe'] + budgets['translate'] + budgets['dub'] + budgets['render'] <= 280
    assert budgets['ocr_background'] <= 240, budgets
    assert jobs._stage_budgets(60)['total'] == 300
    jobs_src = (ROOT / 'jobs.py').read_text(encoding='utf-8')
    for needle in ('Thời gian {labels.get(name,name)}', 'Tổng thời gian xử lý',
                   'ocr_background', 'ThreadPoolExecutor', 'cache' ):
        assert needle in jobs_src, needle
    pipeline_src = (ROOT / 'pipeline.py').read_text(encoding='utf-8')
    for needle in ('condition_on_previous_text=False', 'VDT_TTS_WORKERS',
                   'VDT_TRANSLATE_WORKERS', '_ocr_sample_interval'):
        assert needle in pipeline_src, needle


def check_hidden_console_subprocesses():
    """Packaged GUI must never flash black console windows on rerun.

    Audit every direct subprocess call in the shipped Python modules.  The
    only exceptions are the explicit user-requested GUI openers in
    main.open_path (Explorer/open/xdg-open); ffmpeg/ffprobe and every other
    console child must pass hidden_subprocess_kwargs().  A Popen wrapper in
    pipeline additionally covers library-internal children such as yt-dlp's
    ffmpeg post-processing.
    """
    hidden = P.hidden_subprocess_kwargs('win32')
    assert hidden['creationflags'] & 0x08000000  # CREATE_NO_WINDOW
    assert hidden['startupinfo'].dwFlags & 0x00000001  # STARTF_USESHOWWINDOW
    assert hidden['startupinfo'].wShowWindow == 0  # SW_HIDE
    assert P.hidden_subprocess_kwargs('linux') == {}

    applied = P._apply_hidden_console(
        {'creationflags': 0x00000010 | 0x00000200},  # NEW_CONSOLE | NEW_PROCESS_GROUP
        (['ffmpeg', '-version'],), platform='win32')
    assert not applied['creationflags'] & 0x00000010
    assert applied['creationflags'] & 0x08000000
    assert applied['creationflags'] & 0x00000200
    assert applied['startupinfo'].wShowWindow == 0
    visible = {'creationflags': 0}
    assert P._apply_hidden_console(
        visible, (['explorer', '/select,C:/video.mp4'],), platform='win32') == visible

    # yt-dlp does ``class Popen(subprocess.Popen)`` at import time.  The
    # hidden-console wrapper must therefore be a genuine Popen subclass:
    # a plain function is treated as a metaclass and packaged selftest
    # dies importing yt_dlp with "function code must be code, not str".
    import subprocess as _subprocess

    class _FakePopen:
        def __init__(self, args, bufsize=-1, executable=None, stdin=None,
                     stdout=None, stderr=None, preexec_fn=None,
                     close_fds=True, shell=False, cwd=None, env=None,
                     universal_newlines=None, startupinfo=None,
                     creationflags=0, restore_signals=True, **kwargs):
            self.captured = {
                'args': args, 'startupinfo': startupinfo,
                'creationflags': creationflags,
                'restore_signals': restore_signals, **kwargs}

    _real_popen = _subprocess.Popen
    _subprocess.Popen = _FakePopen
    try:
        P._install_hidden_console_popen('win32')
        assert isinstance(_subprocess.Popen, type), (
            'hidden-console Popen wrapper must be a class, not a function')
        assert issubclass(_subprocess.Popen, _FakePopen)

        class _YtDlpStylePopen(_subprocess.Popen):
            pass

        proc = _YtDlpStylePopen(
            ['ffmpeg', '-version'], creationflags=0x00000010)
        assert not proc.captured['creationflags'] & 0x00000010
        assert proc.captured['creationflags'] & 0x08000000
        assert proc.captured['startupinfo'].wShowWindow == 0
        # Positional startupinfo/creationflags/restore_signals must not
        # shift when hidden-console options are injected.
        positional = [None] * 12 + [None, 0x00000010, False]
        proc2 = _YtDlpStylePopen(['ffmpeg', '-version'], *positional[1:])
        assert proc2.captured['restore_signals'] is False
        assert not proc2.captured['creationflags'] & 0x00000010
        assert proc2.captured['creationflags'] & 0x08000000
    finally:
        _subprocess.Popen = _real_popen

    pipeline_src = (ROOT / 'pipeline.py').read_text(encoding='utf-8')
    for needle in ('def hidden_subprocess_kwargs', 'CREATE_NO_WINDOW',
                   'STARTF_USESHOWWINDOW', 'SW_HIDE',
                   '_install_hidden_console_popen()', '_vdt_hidden_console',
                   'class HiddenConsolePopen(original_popen)'):
        assert needle in pipeline_src, f'hidden-console guard lost: {needle}'
    spec = (ROOT / 'VideoDubTool.spec').read_text(encoding='utf-8')
    assert 'console=False' in spec, 'packaged app must remain a GUI executable'

    process_calls = {'Popen', 'run', 'call', 'check_call', 'check_output'}
    for filename in ('desktop.py', 'pipeline.py', 'jobs.py', 'main.py',
                     'paths.py', 'settings.py'):
        tree = ast.parse((ROOT / filename).read_text(encoding='utf-8'),
                         filename=filename)

        def visit(node, function_name=''):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                function_name = node.name
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == 'subprocess'
                    and node.func.attr in process_calls):
                keywords = {kw.arg for kw in node.keywords}
                unpacks_hidden = any(
                    kw.arg is None and isinstance(kw.value, ast.Call)
                    and ((isinstance(kw.value.func, ast.Name)
                          and kw.value.func.id == 'hidden_subprocess_kwargs')
                         or (isinstance(kw.value.func, ast.Attribute)
                             and kw.value.func.attr == 'hidden_subprocess_kwargs'))
                    for kw in node.keywords)
                explicit_hidden = {'creationflags', 'startupinfo'} <= keywords
                visible_gui = (
                    filename == 'main.py' and function_name == 'open_path')
                assert unpacks_hidden or explicit_hidden or visible_gui, (
                    f'{filename}:{node.lineno} subprocess.{node.func.attr} '
                    'would flash a console window on Windows')
            for child in ast.iter_child_nodes(node):
                visit(child, function_name)

        visit(tree)



def check_segment_sync_regressions():
    """e1 failure: short lines stuck across turns/scenes + name variants."""
    words = []
    t = 0.0
    for phrase in ('你好 我是姐姐', '你想要什么', '妈妈 别把我送走', '放学了 能不能第一个来接我'):
        for ch in phrase.replace(' ', ''):
            words.append({'start': t, 'end': t + 0.28, 'word': ch}); t += 0.30
        t += 0.8  # dialogue pause / scene change
    segs = P.normalize_segments([{'start': 0, 'end': t, 'text': 'long', 'words': words}])
    assert len(segs) >= 4, segs
    assert all(x['end'] - x['start'] <= 5.1 for x in segs), segs
    assert all(segs[i]['end'] <= segs[i + 1]['start'] + 0.01 for i in range(len(segs) - 1))
    # Cached transcript without words: 24s multi-turn segment must split.
    legacy = P.normalize_segments([{'start': 10, 'end': 34,
        'text': 'Ce dorești? ' + ' '.join(['cuvânt'] * 80)}])
    assert len(legacy) >= 4 and max(x['end'] - x['start'] for x in legacy) <= 5.2, legacy
    # SRT end is readable-window capped, not next-turn capped.
    with tempfile.TemporaryDirectory() as td:
        out = pathlib.Path(td) / 'x.srt'
        P.write_srt([{'start': 0, 'end': 30, 'text': 'Ce dorești?'},
                     {'start': 30, 'end': 32, 'text': 'Da.'}], out)
        body = out.read_text('utf-8')
        assert '00:00:00,000 --> 00:00:00,846' in body, body
    names = P._canonicalize_names([
        {'start': 0, 'end': 1, 'text': 'Qiu Shui vine.'},
        {'start': 1, 'end': 2, 'text': 'Qiushui pleacă.'},
        {'start': 2, 'end': 3, 'text': 'Qiu Shui rămâne.'}])
    assert [x['text'].split()[0] for x in names] == ['Qiu', 'Qiu', 'Qiu'], names
    src = (ROOT / 'pipeline.py').read_text('utf-8')
    for needle in ('word_timestamps=True', 'context_before', 'max_chars',
                   'Hard no-overlap guard', 'Bit-reversal',
                   'residual quality gate runs only on sampled frames', 'segment-plate-v40-replicate-reuse-mask-v41-stride-overlap',
                   'Judge the frame that actually ships', '_frag_zone'):
        assert needle in src, needle
    assert 'state.clear()' not in src

def check_final_acceptance_regressions():
    """Acceptance gates from real batch failures (Luis, 2026-12-21)."""
    # Prosody: same line = same tuning at any index/video; pitch excursion
    # capped so energetic cannot flip perceived gender.
    base = {'rate': 7, 'pitch': 5, 'volume': 8}
    plans = [P.prosody_plan('Ce vrei?', 'energetic', i, 30, base) for i in (0, 5, 20)]
    assert plans[0] == plans[1] == plans[2], plans
    assert abs(plans[0]['tuning']['pitch'] - base['pitch']) <= 6, plans
    long_plan = P.prosody_plan(
        'O frază lungă, cu multe părți, care continuă, și se termină aici acum în final.',
        'energetic', 0, 30, base)
    assert len(long_plan['clauses']) >= 2, long_plan
    assert long_plan['clause_tunings'][0] != long_plan['clause_tunings'][-1], long_plan
    # Short dialogue turns stay separate lines.
    turns = P.normalize_segments([{'start': 0, 'end': 5, 'text': 'Nu. Da.', 'words': [
        {'word': 'Nu.', 'start': 0, 'end': 0.4}, {'word': 'Da.', 'start': 0.5, 'end': 0.9}]}])
    assert [t['text'] for t in turns] == ['Nu.', 'Da.'], turns
    # Translated lines are never re-split with invented timings.
    kept = P.normalize_segments([{'start': 0, 'end': 4.8, 'text': 'x ' * 60}], resplit=False)
    assert len(kept) == 1 and kept[0]['end'] == 4.8, kept
    # SRT never overlaps the next subtitle.
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / 'x.srt'
        P.write_srt([{'start': 0, 'end': 2, 'text': 'Unu.'},
                     {'start': 0.25, 'end': 2, 'text': 'Doi.'}], out)
        body = out.read_text('utf-8')
        assert '00:00:00,000 --> 00:00:00,210' in body, body
    # Romanian cedilla forms normalized.
    ro = P._canonicalize_names([{'start': 0, 'end': 1, 'text': 'Ştefan şi Ţara'}])
    assert 'ș' in ro[0]['text'] and 'ş' not in ro[0]['text'], ro
    # Translation validation: empty/overlong/number-changed rejected + retried.
    calls = {'n': 0}
    orig = P.provider_generate
    def fake(system, payload, max_tokens=4096, **_kw):
        calls['n'] += 1
        if calls['n'] == 1:
            return '[{"i":0,"t":""},{"i":1,"t":"' + 'x' * 200 + '"}]'
        return '[{"i":0,"t":"Ce vrei?"},{"i":1,"t":"Are 6 ani."}]'
    P.provider_generate = fake
    try:
        out = P.translate([{'start': 0, 'end': 1, 'text': '你要什么'},
                           {'start': 1, 'end': 3, 'text': '她6岁'}], 'ro', lambda m: None)
    finally:
        P.provider_generate = orig
    assert [x['text'] for x in out] == ['Ce vrei?', 'Are 6 ani.'], out
    assert calls['n'] == 2, calls
    # DeepSeek-like output: fenced object, complete 1-based indexes,
    # renamed fields, one empty + one overlong line. (A partial 1..n-1
    # set is trusted as explicit indexes, never shifted: dropped-i0.) Repair only bad lines, accept the
    # best usable text, and move progress before the batch is perfect.
    calls = {'n': 0, 'repair': None}
    def deepseek_like(system, payload, max_tokens=4096, **_kw):
        calls['n'] += 1
        if calls['n'] == 1:
            return ('```json\n{"translations":['
                    '{"index":1,"translation":"Are șase ani."},'
                    '{"index":2,"translation":"Ce vrei?"},'
                    '{"index":3,"translation":"' + 'foarte ' * 30 + '"},'
                    '{"index":4,"translation":"Bine."},'
                    '{"index":5,"translation":"Da."},'
                    '{"index":6,"translation":""}]}\n```')
        calls['repair'] = [x['i'] for x in json.loads(payload)['lines']]
        return json.dumps([{'i': i, 't': f'Are {i + 6} ani, ce vrei {i}?'}
                           for i in calls['repair']], ensure_ascii=False)
    P.provider_generate = deepseek_like
    progress_seen = []
    try:
        out = P.translate(
            [{'start': i * 2, 'end': i * 2 + 1.5,
              'text': f'她{i + 6}岁，你要什么{i}'} for i in range(6)],
            'ro', lambda m: None,
            progress=lambda f, c, t, label: progress_seen.append(f))
    finally:
        P.provider_generate = orig
    assert calls['n'] == 2 and 2 in calls['repair'] and 5 in calls['repair'], calls
    assert out[2]['text'] == 'Are 8 ani, ce vrei 2?' and out[5]['text'] == 'Are 11 ani, ce vrei 5?', out
    assert any(0 < f < 1 for f in progress_seen) and progress_seen[-1] == 1, progress_seen
    # Garbage provider: bounded calls, then FAIL the gate (never complete
    # with source-text fallback lines).
    calls = {'n': 0}
    P.provider_generate = lambda *a, **k: (calls.__setitem__('n', calls['n'] + 1), '???')[1]
    try:
        try:
            P.translate([{'start': i * 2, 'end': i * 2 + 1.5, 'text': f'Câu gốc {i}'}
                         for i in range(6)], 'ro', lambda m: None)
            raise AssertionError('garbage translation must fail')
        except RuntimeError:
            pass
    finally:
        P.provider_generate = orig
    assert calls['n'] <= 9, calls  # 1 probe + bounded batch/repair
    # CJK source + dead provider: fail, never burn Chinese into sub/voice.
    P.provider_generate = lambda *a, **k: ''
    try:
        try:
            P.translate([{'start': 0, 'end': 2, 'text': '我们都在议论我'}],
                        'ro', lambda m: None)
            raise AssertionError('dead-provider translation must fail')
        except RuntimeError:
            pass
    finally:
        P.provider_generate = orig
    # 1-2 word subtitle fragments merge with neighbours (Luis 5/10 render).
    frag = P.normalize_segments([
        {'start': 0, 'end': 1.0, 'text': 'Eu'},
        {'start': 1.2, 'end': 3.0, 'text': 'vreau să merg acasă acum'},
        {'start': 3.2, 'end': 4.0, 'text': 'Tu'},
        {'start': 4.2, 'end': 6.0, 'text': 'ce spui despre asta'}], resplit=False)
    assert all(len(x['text'].split()) > 2 for x in frag), frag
    # Batch snapshot + backend lock + dub checkpoint keying are wired.
    main_src = (ROOT / 'main.py').read_text('utf-8')
    jobs_src = (ROOT / 'jobs.py').read_text('utf-8')
    pipe_src = (ROOT / 'pipeline.py').read_text('utf-8')
    for needle in ('env_snapshot', 'locked_voices'):
        assert needle in main_src, needle
    for needle in ('_dub_key', 'ocr_segs', 'env_snapshot'):
        assert needle in jobs_src, needle
    for needle in ('Backend lock', 'Never guess the voice', 'use the free gap'):
        assert needle.lower() in pipe_src.lower(), needle


def check_core_reset_acceptance():
    """Core reset gates from the 3f acceptance video (Luis, 2026-12-21).

    Broad blur band + tiny subtitle + residual Chinese + nonsense
    translation must be structurally impossible, not just unlikely.
    """
    pipe_src = (ROOT / 'pipeline.py').read_text('utf-8')
    jobs_src = (ROOT / 'jobs.py').read_text('utf-8')
    main_src = (ROOT / 'main.py').read_text('utf-8')
    app_src = (ROOT / 'app.js').read_text('utf-8')
    # No OCR blur stage anywhere in render/export graph.
    assert "('detailed', 'ocr_bbox'" not in pipe_src
    assert "('simple', 'ocr_bbox'" not in pipe_src
    assert "tag='ocrsimple'" not in pipe_src and "tag='ocr', use_enable" not in pipe_src
    assert 'segment-plate-v40-replicate-reuse-mask-v41-stride-overlap' in pipe_src and 'partial_until' in pipe_src
    # Defaults agree: OCR inpaint everywhere, reset preset included.
    assert "'cover_mode': 'ocr_bbox'" in pipe_src
    assert "= 'ocr_bbox'" in main_src
    assert "coverMode:'ocr_bbox',coverRegion:'bottom',coverStrength:60,coverSensitivity:50" in app_src
    # Failures are not cached as successes.
    assert 'if boxes:' in pipe_src  # empty OCR result never cached
    assert 'không lưu cache dịch' in jobs_src
    # Upload enqueues only after the file is fully written; retry keeps
    # the original batch snapshot.
    assert 'enqueue=False' in main_src and '.uploading' in main_src
    # Whole batch written before any enqueue; mid-batch failure cleans up.
    assert main_src.index('tmp.replace(dst)') < main_src.index('jobs.store.q.put(jid)')
    assert 'jobs.store.delete(jid)' in main_src
    assert "jobs.store.update(jid, options=_opts)" not in main_src
    # TTS dedupe + no destructive shared-cache deletion.
    assert '_by_clip' in pipe_src and '-gtts.mp3' in pipe_src
    # Translation sanity scoring: artifacts/repetition/extreme ratio.
    src = {'start': 0, 'end': 2, 'text': '她今年六岁半了'}
    assert P._translation_issue_score(src, 'Are șase ani și jumătate.') < 2
    assert P._translation_issue_score(src, '{"translation": "Are 6 ani"}') >= 4
    assert P._translation_issue_score(src, 'bine bine bine bine bine bine bine') >= 4
    assert P._translation_issue_score(src, 'x') >= 5
    # Parser trusts explicit indexes: dropped i=0 / repair subset [1,3]
    # must not shift; only a complete 1..n set is 1-based numbering.
    dropped = P._parse_translation_output(
        json.dumps([{'i': i, 't': f'd{i}'} for i in range(1, 10)]), 10)
    assert dropped == {i: f'd{i}' for i in range(1, 10)}, dropped
    subset = P._parse_translation_output(
        json.dumps([{'i': 1, 't': 'mot'}, {'i': 3, 't': 'ba'}]), 10)
    assert subset == {1: 'mot', 3: 'ba'}, subset
    neg = {'start': 0, 'end': 2, 'text': '\u4f60\u4e0d\u8981\u53bb'}
    assert P._translation_issue_score(neg, 'Du-te acolo.') >= 2
    assert P._translation_issue_score(neg, 'Nu te duce acolo.') < 2
    # Subtitle size verified on a real rendered frame: size 15 on a
    # 720x720 canvas must produce large glyphs (competitor reference),
    # measured from pixels, not from the style string alone.
    import shutil, subprocess, tempfile
    from pathlib import Path
    if shutil.which('ffmpeg'):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            (td / 't.srt').write_text(
                '1\n00:00:00,000 --> 00:00:04,000\n'
                'TE SIMȚI ÎMPINS DE LA SPATE DE GRIJI?\n', encoding='utf-8')
            assert P.ass_from_srt(td / 't.srt', td / 't.ass',
                                  {'sub_size': 15}, (720, 720))
            # Relative name + cwd, like production render: an absolute
            # Windows path (C:\...) inside the subtitles filter breaks
            # ffmpeg option parsing at the drive colon (build #86 CI).
            _ff = subprocess.run(
                ['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi',
                 '-i', 'color=c=0x404040:size=720x720:duration=1:rate=1',
                 '-vf', 'subtitles=t.ass:original_size=720x720',
                 '-frames:v', '1', 'out.png'],
                capture_output=True, timeout=60, cwd=td)
            assert _ff.returncode == 0, (
                'subtitle burn failed: '
                + _ff.stderr.decode('utf-8', 'replace')[-2000:])
            try:
                import cv2
                import numpy as np
                img = cv2.imread(str(td / 'out.png'))
                bright = (img.max(axis=2) > 200)
                rows = np.where(bright.any(axis=1))[0]
                assert len(rows), 'no subtitle pixels rendered'
                glyph_h = int(rows.max() - rows.min() + 1)
                # 38px font -> cap height well above the ~14px tiny
                # subtitle in the rejected render.
                assert glyph_h >= 24, f'subtitle glyph height {glyph_h}px too small'
            except ImportError:
                pass  # cv2 absent in pre-dependency CI; style asserts cover it
    style = P.subtitle_style({'sub_size': 15}, (720, 720))
    assert 'FontSize=38' in style and 'PlayResX=720' in style, style



def check_local_ocr_optimization_spec():
    """Spec gates: geometry, eligibility, tracking, mask, diagnostics.

    Labeled synthetic detections (not a claim about real-world accuracy):
    two subtitle lines, a duplicate/contained detection, a face-like
    false positive, a persistent corner overlay, brief text, and the same
    geometry across a scene cut.
    """
    def det(t, x, y, w, h, score=0.91, source='full_frame'):
        polygon = [[x, y], [x + w, y], [x + w, y + h], [x, y + h]]
        return [t, t + 1, x, y, w, h, ((t, t + 1),), score, '',
                polygon, source]
    raw = []
    for t in range(3):
        raw += [det(t, .2, .82, .6, .05),
                det(t, .205, .821, .59, .049, source='bottom_zone'),
                det(t, .2, .74, .6, .05),
                det(t, .35, .35, .3, .2, score=.72),
                det(t, .02, .02, .16, .04)]
    raw.append(det(1, .3, .45, .4, .05))  # brief mid-frame text
    deduped = P._dedupe_detections(raw)
    assert len(deduped) == len(raw) - 3, deduped
    assert all(d[10] == 'full_frame' for d in deduped
               if abs(d[3] - .82) < .01)
    boxes = P._cluster_ocr_detections(
        deduped, interval=1, duration=4, scene_cuts=(2.5,))
    serialized = P._serialize_ocr_boxes(boxes)
    assert serialized and all(b['track_id'] for b in serialized)
    assert all(b['polygon'] and len(b['polygon']) == 4 for b in serialized)
    assert all(b['score'] is None for b in serialized), serialized
    categories = {b['category'] for b in serialized}
    assert 'subtitle_text' in categories, serialized
    assert 'ui_logo_watermark' in categories, serialized
    assert any(b['review'] for b in serialized), serialized
    # A line observed on both sides of a scene cut keeps coverage on
    # both sides (splitting at the cut must not truncate the tail).
    assert any(start < 2.5 < end for box in boxes
               for start, end in P._box_intervals(box)), boxes
    # Explicit exclude wins; explicit include overrides heuristics.
    excluded = P._cluster_ocr_detections(
        deduped, 1, 4, scene_cuts=(2.5,),
        options={'ocr_exclude_regions': [[.15, .78, .7, .12]]})
    assert all(not (.78 <= b[3] <= .90) for b in excluded), excluded
    included = P._classify_ocr_region(
        [0, 1, .02, .02, .16, .04, ((0, 1),)], observations=5,
        duration=10, options={'ocr_include_regions': [[0, 0, .25, .1]]})
    assert included['category'] == 'target_text' and included['eligible']
    # Detection normalization preserves polygon/provenance and rejects
    # invalid geometry safely.
    parsed = P._ocr_detections_from_result(
        [[[100, 600], [700, 600], [700, 640], [100, 640]]],
        960, 720, sensitivity=50, t0=0, t1=1, source_region='bottom_zone')
    assert parsed and parsed[0][9][0] == [round(100 / 960, 6), round(600 / 720, 6)]
    assert parsed[0][10] == 'bottom_zone'
    assert P._ocr_detections_from_result(
        [([[0, 0], [10, 0], [10, 10]], '', .91)], 960, 720) == []
    # Backend policy is deterministic and mask validation is strict.
    assert P._inpaint_backend_policy(.05, (50, 600)) == 'telea_glyph'
    assert P._inpaint_backend_policy(.6, (50, 600)) == 'telea_fill'
    assert P._inpaint_backend_policy(.48, (50, 600)) == 'telea_fill'  # 370s: fill+r2 Telea, glyph mask left white core blobs
    assert P._inpaint_backend_policy(.19, (50, 600)) == 'telea_glyph'  # sparse line: glyph/fill tie, less collateral
    assert P._inpaint_backend_policy(.5, (50, 600), True) == 'lama_plate'
    # Sweep box must never swallow real lines in containment dedupe:
    # that starved LaMa plates (lama=0) and left glyphs on real renders.
    _real = [0, 2, .3, .86, .4, .1, ((0, 2),), {'track_id': 'ocr-1'}]
    _sweep = [0, 80, .17, .86, .77, .13, ((0, 80),),
              {'synthetic': True, 'track_id': 'ocr-sweep'}]
    assert P._dedupe_active_boxes([_sweep, _real]) == [_real]
    assert P._dedupe_active_boxes([_sweep]) == [_sweep]
    try:
        import numpy as np
        mask = np.zeros((20, 100), np.uint8); mask[5:15, 10:90] = 255
        assert P._validate_inpaint_mask(mask, (20, 100))
        assert not P._validate_inpaint_mask(mask, (21, 100))
        gray = mask.copy(); gray[0, 0] = 128
        assert not P._validate_inpaint_mask(gray, (20, 100))
    except ImportError:
        pass
    diagnostics = P._onnx_provider_diagnostics()
    assert diagnostics['lama'] == ['CPUExecutionProvider']
    assert 'rapidocr' in diagnostics
    # Scan stages/diagnostics/cancel are wired without external OCR APIs.
    pipe_src = (ROOT / 'pipeline.py').read_text('utf-8')
    main_src = (ROOT / 'main.py').read_text('utf-8')
    assert "'validating', 'Validating Regions'" in pipe_src
    assert "'tracking', 'Tracking Text'" in pipe_src
    assert "'diagnostics': diagnostics" in pipe_src
    assert "/api/ocr-scan/{scan_id}/cancel" in main_src
    assert 'ocr_include_regions' in main_src
    assert 'AI Vision' not in pipe_src and 'ai_vision' not in pipe_src
    # Build #51 OCR-not-working regressions: stale v3 blur migration,
    # detection consuming the whole inpaint deadline, silent OCR/import
    # failures, stale cleaned cache, and packaged OCR selftest.
    app_src = (ROOT / 'app.js').read_text('utf-8')
    jobs_src = (ROOT / 'jobs.py').read_text('utf-8')
    desktop_src = (ROOT / 'desktop.py').read_text('utf-8')
    assert '_coreResetMigrated' in app_src
    assert "o.coverMode='ocr_bbox'" in app_src
    assert '_detect_budget_seconds' in jobs_src and 'publish_export' in jobs_src and '_publish_and_complete' in jobs_src
    _settings_src = (ROOT / 'settings.py').read_text(encoding='utf-8')
    assert 'def hold_env' in _settings_src and 'settings.hold_env()' in jobs_src
    assert '_stride_sample_chunks' in pipe_src and '_PlateStore' in pipe_src
    assert 'OCR che text gốc không khởi động được' in pipe_src
    assert 'phát hiện thô' in pipe_src
    assert 'Cache video đã che không khớp' in pipe_src
    assert "fingerprint = _content_fingerprint(Path(job_dir) / source_name)" in pipe_src
    assert 'OCR RapidOCR + Telea đóng gói' in desktop_src
    # Build #52: packaged sample raw box 465x30 on 960x240 (h=12.5%) was
    # detected by RapidOCR, then discarded by the flat 11% height cap.
    _tall = P._sanitize_ocr_box(
        (0, 1, 92 / 960, 142 / 240, 465 / 960, 30 / 240),
        score=P.OCR_DET_ONLY_SCORE, sensitivity=50)
    assert _tall is not None and _tall[5] > P.OCR_MAX_HEIGHT
    assert len(P._merge_ocr_boxes(
        [(0, 1, 92 / 960, 142 / 240, 465 / 960, 30 / 240)])) == 1
    assert P._sanitize_ocr_box((0, 1, .25, .42, .50, .125),
                               score=.91) is None  # mid-frame band
    assert P._sanitize_ocr_box((0, 1, .05, .72, .90, .125),
                               score=.91) is None  # near-full-width band
    assert 'detector thô không dò được' in desktop_src
    assert 'bộ lọc hình học loại hết' in desktop_src
    assert 'ch_PP-OCRv4_det_infer.onnx' in desktop_src
    _spec_src = (ROOT / 'VideoDubTool.spec').read_text('utf-8')
    assert 'missing RapidOCR bundle files' in _spec_src
    assert 'rapidocr_onnxruntime/config.yaml' in _spec_src
    assert P.normalize_render_options({'cover_mode': 'ocr'})['cover_mode'] == 'ocr_bbox'
    assert P.normalize_render_options({'cover_mode': 'smart_cover'})['cover_mode'] == 'ocr_bbox'


def check_translation_fidelity_regressions():
    """No hallucination/major mistranslation gates (Luis, 2026-12-21).

    Fluent-but-wrong lines must be caught per sentence and repaired with
    the exact issue fed back: changed/dropped/invented numbers (incl.
    Chinese numerals and spelled-out Romanian), dropped/added negation,
    changed names/brands, dropped question, duplicated lines.
    """
    def seg(text):
        return {'start': 0, 'end': 2, 'text': text}
    # Exact numeric values, not merely "some number exists".
    assert P._number_values('她今年六岁半了') == P._number_values('Are șase ani și jumătate.')
    assert P._number_values('百分之六点五') == P._number_values('6,5%')
    assert P._number_values('他有十万块') == P._number_values('Are 100.000 de yuani.')
    assert P._number_values('hai mươi mốt') == P._number_values('douăzeci și unu')
    for src, bad in (
            ('她今年六岁半了', 'Are 8 ani.'),
            ('她今年六岁半了', 'Are șapte ani.'),
            ('她今年六岁半了', 'Este mică.'),
            ('她很小', 'Are 6 ani.'),  # invented number
            ('百分之六点五', '7,5%.'),
            ('他有十万块', 'Are 10.000 de yuani.')):
        hard, _soft = P._translation_issues(seg(src), bad)
        assert 'number_changed' in hard, (src, bad, hard)
    assert not P._translation_issues(seg('她今年六岁半了'),
                                     'Are șase ani și jumătate.')[0]
    # Vietnamese homographs/dates are not facts (audit 2026-12-23):
    # năm nay/ba mẹ/thứ hai must not burn repairs; 23/12 is a date.
    for src, good in (('Ngày 23/12 anh ấy đến', 'A venit pe 23 decembrie.'),
                      ('Năm nay cô ấy buồn', 'Anul acesta este tristă.'),
                      ('Ba mẹ tôi ở nhà', 'Părinții mei sunt acasă.'),
                      ('Thứ hai anh đến', 'Vine luni.'),
                      ('Anh ấy có một ngôi nhà', 'Are o casă.'),
                      ('Cô ấy ăn một nửa', 'Mănâncă jumătate.'),
                      ('Hai phần ba số người', 'Două treimi dintre oameni.'),
                      ('Tháng 12 trời lạnh', 'În decembrie este frig.')):
        assert not P._translation_issues(seg(src), good)[0], (src, good)
    assert 'number_changed' in P._translation_issues(
        seg('Cô ấy sáu tuổi'), 'Are opt ani.')[0]
    # năm = year noun in durations/dates (ba năm=3, not 8; năm 2026),
    # mai târziu is not May, VN compounds hai trăm năm mươi=250,
    # không trăm lẻ năm=1005, rưỡi = half.  năm tuổi/tháng năm keep 5.
    for src, good in (('Ba năm sau anh quay lại', 'Trei ani mai târziu s-a întors.'),
                      ('Cô ấy chờ mười năm', 'A așteptat zece ani.'),
                      ('Năm 2026 họ gặp nhau', 'În 2026 s-au întâlnit.'),
                      ('Đầu năm gia đình đoàn tụ', 'La începutul anului familia s-a reunit.'),
                      ('Anh chờ hai trăm năm mươi ngày', 'A așteptat două sute cincizeci de zile.'),
                      ('Một nghìn không trăm lẻ năm người', 'O mie cinci oameni.'),
                      ('Hai năm rưỡi trôi qua', 'Au trecut doi ani și jumătate.'),
                      ('Bé năm tuổi', 'Copilul are cinci ani.'),
                      ('Ngày 5 tháng 5 họ cưới', 'Pe 5 mai s-au căsătorit.')):
        assert not P._translation_issues(seg(src), good)[0], (src, good)
    assert 'number_changed' in P._translation_issues(
        seg('Ba năm sau'), 'Opt ani mai târziu.')[0]
    assert 'provider_artifact' in P._translation_issues(
        seg('Anh quay lại'), 'Xin lỗi, tôi không thể dịch câu này.')[0]
    assert not P._translation_issues(
        seg('Xin lỗi anh đến muộn'), 'Îmi pare rău că am întârziat.')[0]
    # Negation both directions, name/brand, question.
    assert 'negation_changed' in P._translation_issues(seg('你不要去'), 'Du-te acolo.')[0]
    assert 'negation_changed' in P._translation_issues(seg('你去吧'), 'Nu te duce.')[0]
    assert not P._translation_issues(seg('你不要去'), 'Nu te duce acolo.')[0]
    assert 'name_or_brand_changed' in P._translation_issues(
        seg('Qiu Shui 有三个人'), 'Sunt trei oameni.')[0]
    assert 'question_changed' in P._translation_issues(seg('你好吗'), 'Salut.')[0]
    # Adversarial (build55 VM): common non-negation compounds must not
    # trigger repair loops; sute/întâi/standalone 半 are real numbers.
    for src, good in (('他非常高兴。', 'Este foarte fericit.'),
                      ('未来我们会见面。', 'Ne vom întâlni în viitor.'),
                      ('她无聊。', 'Ea se plictisește.'),
                      ('他有三百五十块钱。', 'Are trei sute cincizeci de lei.'),
                      ('他等了半小时。', 'A așteptat o jumătate de oră.'),
                      ('第一名', 'locul întâi')):
        assert not P._translation_issues(seg(src), good)[0], (src, good)
    # Adversarial (real-video follow-up): idioms whose natural Romanian
    # rendering uses "nu", digit-by-digit years, abbreviated numerals,
    # decimal+unit and fractions must not burn repairs; a real negation
    # next to an idiom still must survive.
    for src, good in (('未必是他。', 'Nu neapărat el.'),
                      ('无所谓。', 'Nu contează.'),
                      ('没关系。', 'Nu e nimic.'),
                      ('不错。', 'Nu e rău.'),
                      ('二零二六年见。', 'Ne vedem în 2026.'),
                      ('一万五', '15000'),
                      ('三千五', '3500'),
                      ('一百零五', '105'),
                      ('三点五万', '35000'),
                      ('三分之二', 'două treimi'),
                      ('他住三楼。', 'Locuiește la etajul trei.')):
        assert not P._translation_issues(seg(src), good)[0], (src, good)
    assert 'negation_changed' in P._translation_issues(
        seg('他来了，不过我没来。'), 'El a venit, dar eu am venit.')[0]
    # Build #90 (1/169 left): locale number formats, percent phrases,
    # ordinals, half quantities and proper names must not false-flag;
    # genuinely wrong number/language still rejects.
    for src, good in (('他有10000块', 'Are 10 000 de yuani.'),
                      ('1500', '1 500'),
                      ('百分之五十', 'Cincizeci la sută.'),
                      ('百分之百', 'O sută la sută.'),
                      ('百分之五十的人', 'Cincizeci la sută dintre oameni.'),
                      ('他第二名', 'A ieșit al doilea.'),
                      ('他第三名', 'A ieșit al treilea.'),
                      ('他等了一个半小时', 'A așteptat o oră și jumătate.'),
                      ('他等了三个半小时', 'A așteptat trei ore și jumătate.'),
                      ('Anh chờ một giờ rưỡi', 'A așteptat o oră și jumătate.'),
                      ('他有二十万', 'Are două sute de mii.'),
                      ('Đức Anh đến', 'Đức Anh a venit.'),
                      ('Nguyễn Văn Đức đến nhà',
                       'Nguyễn Văn Đức a venit acasă.')):
        assert not P._translation_issues(seg(src), good)[0], (src, good)
    for src, bad in (('他回家了', 'Anh ấy đã về nhà rồi.'),
                     ('他回家了', 'He went home now.'),
                     ('百分之五十', 'Șaizeci la sută.'),
                     ('他第二名', 'A ieșit al treilea.'),
                     ('他有10000块', 'Are 10 500 de yuani.')):
        _hard = P._translation_issues(seg(src), bad)[0]
        assert 'number_changed' in _hard or 'wrong_language' in _hard, \
            (src, bad, _hard)
    # Final targeted repair: a stubborn line gets per-issue prompts at
    # temperature variants, then a saved fallback provider; the gate
    # itself is unchanged (bad candidates never merge).
    import os as _os
    _saved_env = {k: _os.environ.get(k) for k in
                  ('TRANSLATE_PROVIDER', 'GEMINI_API_KEY')}
    _os.environ['TRANSLATE_PROVIDER'] = 'deepseek'
    _os.environ['GEMINI_API_KEY'] = 'test-key-not-real'
    _final_calls = []
    def _stubborn(system, payload, max_tokens=4096, **kw):
        _final_calls.append((payload, kw))
        if kw.get('provider') == 'gemini':
            assert 'số trong bản dịch không khớp' in payload, payload
            return 'Are șase ani.'
        if 'Bản dịch trước bị loại vì' in payload:
            assert 'số bắt buộc giữ đúng: [6.0]' in payload, payload
            return 'Are opt ani.'
        return '[{"i":0,"t":"Are 8 ani."}]'
    _orig_gen = P.provider_generate
    P.provider_generate = _stubborn
    try:
        out = P.translate([{'start': 0, 'end': 2, 'text': '她六岁'}],
                          'ro', lambda _m: None)
    finally:
        P.provider_generate = _orig_gen
        for k, v in _saved_env.items():
            if v is None:
                _os.environ.pop(k, None)
            else:
                _os.environ[k] = v
    assert out[0]['text'] == 'Are șase ani.', out
    _temps = [kw.get('temperature') for _pl, kw in _final_calls
              if 'Bản dịch trước bị loại vì' in _pl]
    assert _temps[:2] == [0.3, 0.6], _final_calls
    assert any(kw.get('provider') == 'gemini'
               for _pl, kw in _final_calls), _final_calls
    # Glossary: one spelling per name across the whole video/batches.
    glossary = P._translation_glossary([
        {'text': 'Qiu Shui vine. Xiaohong pleacă.'},
        {'text': 'Qiu Shui rămâne cu iPhone 15.'},
        {'text': 'Vorbește cu Xiaohong acum.'}])
    assert glossary == ['Qiu Shui', 'Xiaohong', 'iPhone 15'], glossary
    # End-to-end repair: first pass changes age, drops negation and the
    # name; repair payload must carry numbers/must_keep/fix/previous and
    # the glossary, and timings must stay locked to the source lines.
    calls = []
    orig = P.provider_generate
    def fake(system, payload, max_tokens=4096, **_kw):
        calls.append((system, payload))
        if len(calls) == 1:
            assert 'TRUNG THỰC TUYỆT ĐỐI' in system and 'Không bịa' in system
            return json.dumps([
                {'i': 0, 't': 'Are 8 ani.'},
                {'i': 1, 't': 'Du-te acolo.'},
                {'i': 2, 't': 'Sunt trei oameni.'},
                {'i': 3, 't': 'Bine.'}], ensure_ascii=False)
        data = json.loads(payload)
        lines = {x['i']: x for x in data['lines']}
        assert lines[0]['numbers'] == [6.5] and lines[0]['fix'] == ['number_changed']
        assert lines[0]['previous'] == 'Are 8 ani.'
        assert lines[1]['fix'] == ['negation_changed']
        assert lines[2]['must_keep'] == ['Qiu Shui']
        assert lines[2]['fix'] == ['name_or_brand_changed']
        assert data['glossary'] == ['Qiu Shui'], data
        return json.dumps([
            {'i': 0, 't': 'Are șase ani și jumătate.'},
            {'i': 1, 't': 'Nu te duce acolo.'},
            {'i': 2, 't': 'Qiu Shui are trei oameni.'}], ensure_ascii=False)
    P.provider_generate = fake
    try:
        out = P.translate([
            {'start': 0, 'end': 2, 'text': '她今年六岁半了'},
            {'start': 2, 'end': 4, 'text': '你不要去那里'},
            {'start': 4, 'end': 6, 'text': 'Qiu Shui 有三个人'},
            {'start': 6, 'end': 8, 'text': '好'}], 'ro', lambda _m: None)
    finally:
        P.provider_generate = orig
    assert len(calls) == 2, calls
    assert [x['text'] for x in out] == [
        'Are șase ani și jumătate.', 'Nu te duce acolo.',
        'Qiu Shui are trei oameni.', 'Bine.'], out
    assert [x['start'] for x in out] == [0, 2, 4, 6], out  # sync locked
    # Duplicated output for different source lines is repaired, not kept.
    calls = {'n': 0}
    def dup_fake(system, payload, max_tokens=4096, **_kw):
        calls['n'] += 1
        if calls['n'] == 1:
            return '[{"i":0,"t":"Vine acasă."},{"i":1,"t":"Vine acasă."}]'
        data = json.loads(payload)
        assert any('duplicate_of_other_line' in x.get('fix', [])
                   for x in data['lines']), data
        return json.dumps([{'i': x['i'], 't': 'Pleacă acum.'}
                           for x in data['lines']], ensure_ascii=False)
    P.provider_generate = dup_fake
    try:
        out = P.translate([{'start': 0, 'end': 2, 'text': '他回家了'},
                           {'start': 2, 'end': 4, 'text': '她现在离开'}],
                          'ro', lambda _m: None)
    finally:
        P.provider_generate = orig
    assert out[0]['text'] != out[1]['text'], out
    # P1-8 gate set (adversarial-next): strong name/question/dropped
    # content are release-gating; acronym localisation, JSON dialogue
    # and chant are not false failures; sign is part of the number.
    assert P._number_values('-5 độ', 'vi') == P._number_values('minus cinci grade', 'ro')
    assert P._number_values('âm năm độ', 'vi') == P._number_values('-5 grade', 'ro')
    assert P._number_values('负五度', 'zh') == P._number_values('minus 5 grade', 'ro')
    assert P._number_values('từ 5-10 độ', 'vi') == P._number_values('de la 5 la 10 grade', 'ro')
    assert 'number_changed' in P._translation_issues(
        seg('Nhiệt độ là -5 độ'), 'Temperatura este 5 grade.')[0]
    assert not P._translation_issues(
        seg('Nhiệt độ là âm năm độ'), 'Temperatura este minus cinci grade.')[0]
    # Number words are language-scoped: Romanian chant is not vi hai=2.
    assert not P._number_values('hai hai hai hai hai hai', 'ro')
    assert not P._translation_issues(
        seg('他喊 hai hai hai hai hai hai'),
        'A strigat hai hai hai hai hai hai.')[0]
    assert not P._translation_issues(
        seg('Anh ấy có năm người bạn'), 'Are cinci prieteni.')[0]
    assert not P._translation_issues(
        seg('Five people came'), 'Au venit cinci oameni.')[0]
    assert not P._translation_issues(
        seg('Hay cinco personas'), 'Sunt cinci oameni.')[0]
    # Provider-artifact token present in source dialogue is content.
    assert not P._translation_issues(
        seg('他说 JSON 很难'), 'A spus că JSON este greu.')[0]
    assert 'provider_artifact' in P._translation_issues(
        seg('Anh quay lại'), '{"i": 0, "t": "A venit."}')[0]
    # Strong must-keep (multi-word/digit/CamelCase) hard; acronym soft.
    for src, bad in (('Qiu Shui đến rồi', 'Mihai Popescu a venit.'),
                     ('iPhone của anh ấy hỏng', 'Telefonul lui s-a stricat.'),
                     ('RTX3050 rất mạnh', 'Placa RTX este puternică.')):
        assert 'name_or_brand_changed' in P._translation_issues(seg(src), bad)[0], src
    _hard, _soft = P._translation_issues(
        seg('NASA phóng tên lửa'), 'ONU a lansat racheta.')
    assert 'name_or_brand_changed' not in _hard
    assert 'name_or_brand_changed' in _soft
    assert not P._translation_issues(
        seg('iPhone của anh ấy hỏng'), 'iPhone-ul lui s-a stricat.')[0]
    # Long source truncated below 0.35x is hard; short line stays soft.
    _long = 'Cô ấy kể rằng sáng hôm đó cô ấy đã đi chợ mua rất nhiều rau và trái cây tươi cho cả nhà'
    assert 'possible_dropped_content' in P._translation_issues(
        seg(_long), 'A povestit.')[0]
    assert 'possible_dropped_content' not in P._translation_issues(
        seg('Anh ấy đến nhà cô ấy hôm qua'), 'A venit.')[0]
    assert {'name_or_brand_changed', 'question_changed',
            'possible_dropped_content'} <= P._TRANSLATION_GATE_ISSUES
    # End-to-end: persistent rename/question-drop/truncation FAIL the
    # translation; acronym localisation completes.
    def _always(text):
        return lambda system, payload, max_tokens=4096, **_kw: json.dumps(
            [{'i': 0, 't': text}], ensure_ascii=False)
    for src, bad in (('Qiu Shui đến rồi', 'Mihai Popescu a venit.'),
                     ('你好吗', 'Salut.'),
                     (_long, 'A povestit.')):
        P.provider_generate = _always(bad)
        try:
            P.translate([seg(src)], 'ro', lambda _m: None)
            raise AssertionError(f'gate must fail: {src} -> {bad}')
        except P.QualityGateError:
            pass
        finally:
            P.provider_generate = orig
    P.provider_generate = _always('ONU a lansat racheta.')
    try:
        out = P.translate([seg('NASA phóng tên lửa')], 'ro', lambda _m: None)
        assert out[0]['text'] == 'ONU a lansat racheta.', out
    finally:
        P.provider_generate = orig
    # Unresolved fidelity errors are never cached as a good translation,
    # and the cache key moved so pre-fidelity translations are not reused.
    jobs_src = (ROOT / 'jobs.py').read_text('utf-8')
    assert 'fidelity-glossary-v10-sign-namegate' in jobs_src
    assert '_translation_issues(_a, _b.get' in jobs_src
    assert 'không lưu cache dịch' in jobs_src


def check_late_segment_sync_regressions():
    """Luis 2026-12-22: good start, voice/subtitle mixed later; OCR ~1s."""
    # Repair subset renumbered 0..k-1 must map to requested indexes,
    # never shift onto an accidentally intersecting line.
    calls = {'n': 0}
    orig = P.provider_generate
    def fake(system, payload, max_tokens=4096, **_kw):
        calls['n'] += 1
        data = json.loads(payload)
        if calls['n'] == 1:
            out = []
            for x in data['lines']:
                t = 'Bine.' if x['i'] not in (1, 5) else 'Are 99 de ani.'
                out.append({'i': x['i'], 't': t})
            return json.dumps(out, ensure_ascii=False)
        # Model renumbers repair subset from 0.
        return json.dumps([{'i': 0, 't': 'Are doi ani.'},
                           {'i': 1, 't': 'Are șase ani.'}],
                          ensure_ascii=False)
    P.provider_generate = fake
    try:
        segs = [{'start': i * 2, 'end': i * 2 + 2,
                 'text': ('他两岁' if i == 1 else '她六岁' if i == 5 else '好')}
                for i in range(10)]
        out = P.translate(segs, 'ro', lambda _m: None)
    finally:
        P.provider_generate = orig
    assert out[1]['text'] == 'Are doi ani.', out
    assert out[5]['text'] == 'Are șase ani.', out
    # Subtitle stays for whole voice slot.
    with tempfile.TemporaryDirectory() as td:
        srt = pathlib.Path(td) / 'x.srt'
        P.write_srt([{'start': 0, 'end': 4.5,
                      'text': 'O propoziție foarte lungă care trebuie să rămână pe ecran cât vorbește vocea.'},
                     {'start': 6, 'end': 8, 'text': 'Următoarea.'}], srt)
        body = srt.read_text('utf-8')
        assert '00:00:00,000 --> 00:00:04,900' in body, body
    # Actual voice end wins over seg+0.4 cap (clip borrowing a long gap:
    # voice 10-15s must not lose its subtitle at 12.4s), capped by next.
    with tempfile.TemporaryDirectory() as td:
        srt = pathlib.Path(td) / 'y.srt'
        P.write_srt([{'start': 10, 'end': 12, 'voice_end': 15.0,
                      'text': 'Clip lung imprumuta pauza.'},
                     {'start': 20, 'end': 21, 'voice_end': 20.6,
                      'text': 'Scurt.'}], srt)
        body = srt.read_text('utf-8')
        assert '00:00:10,000 --> 00:00:15,150' in body, body
    # Adversarial ASR timing: negative clamped, NaN/inf dropped.
    _n = P.normalize_segments([
        {'start': -2, 'end': 1, 'text': 'Negativ.'},
        {'start': float('nan'), 'end': 3, 'text': 'NaN.'},
        {'start': 4, 'end': float('inf'), 'text': 'Inf.'}], resplit=False)
    assert len(_n) == 1 and _n[0]['start'] == 0, _n
    _jobs = (ROOT / 'jobs.py').read_text('utf-8')
    assert 'timings.json' in _jobs and '_timed = P.build_dub(' in _jobs
    # Dub checkpoint reuse requires complete voice_end timings and is
    # bound to the source fingerprint (wav embeds bg audio + duration).
    assert '_saved_timed' in _jobs and "'source': _source_fingerprint(source)" in _jobs
    _pipe = (ROOT / 'pipeline.py').read_text('utf-8')
    # ASR: VAD/hallucination filter swallowing all speech gets one
    # relaxed no-VAD pass before the job fails.
    assert '_collect(False, False)' in _pipe
    # gTTS has a hard timeout (requests stalls must not hang the job).
    assert "GTTS_TIMEOUT" in _pipe and "name='vdt-gtts'" in _pipe
    assert "'socket_timeout': 30" in _pipe and "glob('source.*')" in _pipe
    # Functional: a hanging gTTS raises instead of blocking forever.
    import sys as _sys, types as _types, time as _time
    _fake = _types.ModuleType('gtts')
    class _HangTTS:
        def __init__(self, text=None, lang=None): pass
        def save(self, path): _time.sleep(30)
    _fake.gTTS = _HangTTS
    _prev_gtts = _sys.modules.get('gtts')
    _prev_env = os.environ.get('GTTS_TIMEOUT')
    _sys.modules['gtts'] = _fake
    os.environ['GTTS_TIMEOUT'] = '5'  # clamped minimum
    try:
        with tempfile.TemporaryDirectory() as td:
            _t0 = _time.time()
            try:
                # Temporarily lower via direct env float clamp check:
                P._gtts_once('xin chào', 'vi', pathlib.Path(td) / 'x.mp3')
                raise AssertionError('hanging gTTS must time out')
            except RuntimeError as _e:
                assert 'không phản hồi' in str(_e), _e
            assert _time.time() - _t0 < 20
    finally:
        if _prev_gtts is None: _sys.modules.pop('gtts', None)
        else: _sys.modules['gtts'] = _prev_gtts
        if _prev_env is None: os.environ.pop('GTTS_TIMEOUT', None)
        else: os.environ['GTTS_TIMEOUT'] = _prev_env
    assert 'Không có câu phụ đề nào' in (ROOT / 'pipeline.py').read_text('utf-8')
    src = (ROOT / 'pipeline.py').read_text('utf-8')
    assert 'Voice-consistency gate' in src
    assert 'force_exact_blur' in src
    assert 'không lưu cache vùng che' in src
    assert 'ocr-cache-v20-otherzone-rescan-senscap' in src
    # Detector must not upscale crops (RapidOCR default limit_type=min
    # turned a caption crop into ~2920x736 and ate the deadline), the
    # learned-zone crop-only path and uniform-prefix scan order stay.
    assert "'det_limit_type': 'max'" in src
    assert 'crop_only=crop_only' in src
    assert 'Bit-reversal' in src


def check_release_gate_f1_regressions():
    # Partial word timestamps keep full segment text.
    segs = P.normalize_segments([{'start': 0, 'end': 4,
        'text': 'alpha beta gamma delta epsilon zeta eta theta',
        'words': [{'start': 0, 'end': .5, 'word': 'alpha'},
                  {'start': .5, 'end': 1, 'word': 'beta'}]}])
    assert 'theta' in ' '.join(x['text'] for x in segs), segs
    # Full fingerprint: files differing outside old samples differ.
    with tempfile.TemporaryDirectory() as td:
        a = pathlib.Path(td) / 'a.bin'; b = pathlib.Path(td) / 'b.bin'
        data = bytearray(b'x' * (3 * 1024 * 1024))
        a.write_bytes(data); data[2 * 1024 * 1024] = 121; b.write_bytes(data)
        assert P._content_fingerprint(a) != P._content_fingerprint(b)
    # OCR zone-only engine failure must raise, not return zero boxes.
    try:
        from PIL import Image
        with tempfile.TemporaryDirectory() as td:
            img = pathlib.Path(td) / 'f.png'
            Image.new('RGB', (320, 180), 'white').save(img)
            class Boom:
                def text_det(self, _x): raise RuntimeError('zone boom')
            try:
                P._rapidocr_detect_frame(Boom(), img, crop_only='bottom')
                raise AssertionError('zone failure swallowed')
            except RuntimeError as exc:
                assert 'zone boom' in str(exc)
    except ImportError:
        pass  # pre-dependency CI: source guard below still applies
    src = (ROOT / 'pipeline.py').read_text('utf-8')
    jobs = (ROOT / 'jobs.py').read_text('utf-8')
    assert '_lama_inpaint_rois' in src and 'start + 2.0' in src
    assert "len(_tr_cached['segs']) == len(segs)" in jobs
    assert 'failed >= 1 and failed > 0.15 * checked' in src
    # Adversarial follow-up: wrong-language translation, tone-as-voice,
    # unburned subtitles and cancel-at-done must stay fail-closed.
    for needle in ('wrong_language', '_wrong_language_aggregate',
                   '_tts_speech_likeness_problem',
                   'validate_burned_subtitles', 'checkpoint=checkpoint'):
        assert needle in src, f'adversarial guard lost: {needle}'
    assert 'try_complete' in jobs and 'wrong_language' in jobs


def check_input_admission_regressions():
    """P1-9: probe at admission, before ASR/translate/TTS spend."""
    import shutil as _sh
    import subprocess as _sp
    # Download metadata gate: live / multi-hour rejected pre-download.
    assert P._download_rejection({'is_live': True})
    assert P._download_rejection({'duration': 3 * 3600})
    assert P._download_rejection({'duration': 300}) is None
    assert P._download_rejection({}) is None  # unknown: post-probe decides
    pipe_src = (ROOT / 'pipeline.py').read_text('utf-8')
    assert "'max_filesize': input_max_bytes()" in pipe_src
    assert "'match_filter': _match_filter" in pipe_src
    jobs_src = (ROOT / 'jobs.py').read_text('utf-8')
    assert 'P.validate_input_video(' in jobs_src
    assert jobs_src.index('P.validate_input_video(') < \
        jobs_src.index("step('transcribe')")
    main_src = (ROOT / 'main.py').read_text('utf-8')
    assert main_src.count('P.validate_input_video(') >= 3  # upload/scan/preview
    assert '_save_upload_capped' in main_src
    if not (_sh.which('ffmpeg') and _sh.which('ffprobe')):
        return
    with tempfile.TemporaryDirectory() as td:
        td = pathlib.Path(td)
        def _make(name, args):
            _sp.run(['ffmpeg', '-v', 'error', '-y', *args, str(td / name)],
                    check=True)
            return td / name
        ok = _make('ok.mp4', ['-f', 'lavfi', '-i',
                              'color=c=gray:s=640x360:d=3:r=10',
                              '-f', 'lavfi', '-i', 'sine=frequency=440:d=3',
                              '-shortest', '-c:v', 'libx264',
                              '-pix_fmt', 'yuv420p', '-c:a', 'aac'])
        info = P.validate_input_video(ok)
        assert info['has_video'] and info['has_audio'], info
        assert (info['width'], info['height']) == (640, 360), info
        audio_only = _make('audio.mp4', ['-f', 'lavfi', '-i',
                                         'sine=frequency=440:d=3',
                                         '-c:a', 'aac'])
        no_audio = _make('silent.mp4', ['-f', 'lavfi', '-i',
                                        'color=c=gray:s=640x360:d=3:r=10',
                                        '-c:v', 'libx264',
                                        '-pix_fmt', 'yuv420p'])
        huge = _make('8k.mp4', ['-f', 'lavfi', '-i',
                                'color=c=gray:s=7680x4320:d=1:r=1',
                                '-f', 'lavfi', '-i', 'sine=frequency=440:d=1',
                                '-shortest', '-c:v', 'libx264',
                                '-pix_fmt', 'yuv420p', '-c:a', 'aac'])
        for path, kwargs in ((audio_only, {}), (no_audio, {}),
                             (huge, {})):
            try:
                P.validate_input_video(path, **kwargs)
                raise AssertionError(f'admission must reject {path.name}')
            except P.QualityGateError:
                pass
        # Silent video is fine where audio is not required (OCR/preview).
        assert P.validate_input_video(no_audio, require_audio=False)
        # Duration/size caps via the env-backed helpers (monkeypatched
        # to test-sized values; floors keep real env sane).
        _saved = (P.input_max_seconds, P.input_max_bytes)
        try:
            P.input_max_seconds = lambda: 2.0
            try:
                P.validate_input_video(ok)
                raise AssertionError('duration cap must reject')
            except P.QualityGateError:
                pass
            P.input_max_seconds, P.input_max_bytes = _saved[0], lambda: 2048
            try:
                P.validate_input_video(ok)
                raise AssertionError('size cap must reject')
            except P.QualityGateError:
                pass
        finally:
            P.input_max_seconds, P.input_max_bytes = _saved



def check_adversarial_309_regressions():
    """Slice-B fake-COMPLETED hunt: settings substitution, bg-audio
    drop, same-language wrong-language skip, multi-stream geometry/
    fps/audio-presence, ASS style fallback, download fragment pick."""
    import jobs as J
    # H1: invalid requested settings fail by name in the jobs layer
    # instead of normalize_render_options substituting defaults
    # (gender "Male" dubbed female, mistyped cover_region moved the
    # manual blur band, export/font/colour silently downgraded).
    base = {**P.RENDER_DEFAULTS, 'langs': ['ro'], 'dub': True,
            'subs': True, 'gender': 'female', 'bg_volume': 0.12,
            'voice_profile': 'natural', 'voice_rate': 0,
            'voice_pitch': 0, 'voice_volume': 0}
    assert J._validate_job_options(dict(base)) is None
    for bad in ({'gender': 'Male'}, {'voice_profile': 'energetic!'},
                {'cover_region': 'customm'}, {'sub_position': 'middle'},
                {'export_speed': 'ultra'}, {'export_encoder': 'nvenc'},
                {'bg_volume': -0.5}, {'bg_volume': 2},
                {'sub_color': 'red'}, {'sub_font': 'Bad,FontSize=99'},
                {'sub_size': 100}, {'dub': 'false'},
                {'locked_voices': {'ro': 'ro-RO-EmilNeural'}},
                {'env_snapshot': {'TRANSLATE_PROVIDER': 'deepsek'}},
                {'env_snapshot': {'WHISPER_MODEL': 'large-v4'}},
                {'ocr_exclude_regions': [[0.9, 0.9, 0.5, 0.5]]},
                {'music_enabled': True, 'music_id': None}):
        assert J._validate_job_options({**base, **bad}), bad
    # H3: same-language skip revoked on wrong-language evidence.
    es = [{'start': i * 2, 'end': i * 2 + 1.5, 'text': t} for i, t in
          enumerate(['Gracias por venir a mi casa hoy',
                     'Quiero que te quedes aquí conmigo',
                     'Mañana vamos a salir muy temprano'])]
    pt = [{'start': i * 2, 'end': i * 2 + 1.5, 'text': t} for i, t in
          enumerate(['Obrigado por vir à minha casa hoje',
                     'Quero que você fique aqui comigo',
                     'Amanhã vamos sair muito cedo'])]
    assert P._transcript_wrong_language(es, 'pt')
    assert not P._transcript_wrong_language(pt, 'pt')
    jobs_src = (ROOT / 'jobs.py').read_text('utf-8')
    assert '_transcript_wrong_language(segs, lang)' in jobs_src
    assert '_validate_job_options(o)' in jobs_src
    # H6: download returns the requested_downloads file, never glob
    # order (fragment created after the merged file lists first).
    import shutil as _sh
    import subprocess as _sp
    import types as _types
    if not (_sh.which('ffmpeg') and _sh.which('ffprobe')):
        return
    with tempfile.TemporaryDirectory() as td:
        td = pathlib.Path(td)
        def _make(name, args):
            _sp.run(['ffmpeg', '-v', 'error', '-y', *args, str(td / name)],
                    check=True, capture_output=True)
            return td / name
        merged = _make('source.mp4', ['-f', 'lavfi', '-i',
                       'testsrc=s=640x360:d=3:r=10', '-f', 'lavfi', '-i',
                       'sine=frequency=440:d=3', '-shortest', '-c:v',
                       'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac'])
        (td / 'source.f137.mp4').write_bytes(b'x' * 4096)
        (td / 'source.webm').write_bytes(b'x' * 4096)
        fake = _types.ModuleType('yt_dlp')
        class _YDL:
            def __init__(self, opts): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def extract_info(self, url, download=True):
                return {'title': 'Real', 'duration': 3,
                        'requested_downloads': [{'filepath': str(merged)}]}
        fake.YoutubeDL = _YDL
        _old_yt = sys.modules.get('yt_dlp')
        sys.modules['yt_dlp'] = fake
        try:
            # download() deletes stale source.* first; recreate inside.
            class _YDL2(_YDL):
                def extract_info(self, url, download=True):
                    _sp.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi',
                             '-i', 'testsrc=s=640x360:d=3:r=10', '-f',
                             'lavfi', '-i', 'sine=frequency=440:d=3',
                             '-shortest', '-c:v', 'libx264', '-pix_fmt',
                             'yuv420p', '-c:a', 'aac', str(merged)],
                            check=True, capture_output=True)
                    (td / 'source.f137.mp4').write_bytes(b'x' * 4096)
                    (td / 'source.webm').write_bytes(b'x' * 4096)
                    return {'title': 'Real', 'duration': 3,
                            'requested_downloads':
                                [{'filepath': str(merged)}]}
            fake.YoutubeDL = _YDL2
            name, _title = P.download('https://example.com/v', td)
            assert name == 'source.mp4', name
        finally:
            if _old_yt is None:
                sys.modules.pop('yt_dlp', None)
            else:
                sys.modules['yt_dlp'] = _old_yt
        # H4: multi-stream source renders the largest stream, and the
        # output gate enforces geometry/fps/audio presence.
        multi = _make('multi.mkv', ['-f', 'lavfi', '-i',
                      'color=c=red:s=320x180:d=3:r=10', '-f', 'lavfi',
                      '-i', 'testsrc=s=1280x720:d=3:r=10', '-f', 'lavfi',
                      '-i', 'sine=frequency=440:d=3', '-map', '0:v',
                      '-map', '1:v', '-map', '2:a', '-c:v', 'libx264',
                      '-pix_fmt', 'yuv420p', '-c:a', 'aac'])
        job = td / 'job'; job.mkdir()
        _sh.copy(multi, job / 'source.mkv')
        P.render(job, 'source.mkv', None, None, 'out.mp4',
                 options={'cover_mode': 'none'}, log=lambda m: None)
        info = P.probe_media(job / 'out.mp4')
        assert (info['width'], info['height']) == (1280, 720), info
        assert P.validate_output_media(
            job / 'out.mp4', expected_duration=3, require_audio=True,
            audible_audio=False, expected_size=(1280, 720),
            expected_fps=10)
        for kwargs in ({'expected_size': (640, 360)},
                       {'expected_fps': 60}):
            try:
                P.validate_output_media(job / 'out.mp4',
                                        expected_duration=3,
                                        require_audio=True,
                                        audible_audio=False, **kwargs)
                raise AssertionError(f'output gate must reject {kwargs}')
            except P.QualityGateError:
                pass
        noaud = _make('noaud.mp4', ['-f', 'lavfi', '-i',
                      'testsrc=s=640x360:d=3:r=10', '-c:v', 'libx264',
                      '-pix_fmt', 'yuv420p'])
        try:
            P.validate_output_media(noaud, expected_duration=3,
                                    require_audio=True,
                                    audible_audio=False)
            raise AssertionError('subs-only no-audio output must fail')
        except P.QualityGateError:
            pass
        # H5: ASS generation failure fails by name, no SRT downgrade.
        job2 = td / 'job2'; job2.mkdir()
        _sp.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i',
                 'color=c=black:s=640x360:d=3:r=10', '-f', 'lavfi', '-i',
                 'sine=frequency=440:d=3', '-shortest', '-c:v', 'libx264',
                 '-pix_fmt', 'yuv420p', '-c:a', 'aac',
                 str(job2 / 'source.mp4')], check=True, capture_output=True)
        (job2 / 'subs.srt').write_text(
            '1\n00:00:00,200 --> 00:00:02,800\nHello world test line\n',
            encoding='utf-8')
        _orig_ass = P.ass_from_srt
        P.ass_from_srt = lambda *a, **k: (_ for _ in ()).throw(
            OSError('disk full'))
        try:
            P.render(job2, 'source.mp4', None, 'subs.srt', 'out.mp4',
                     options={'cover_mode': 'none'}, log=lambda m: None)
            raise AssertionError('ASS failure must fail closed')
        except P.QualityGateError as exc:
            assert 'ASS' in str(exc), exc
        finally:
            P.ass_from_srt = _orig_ass
        # H2: requested background audio decode failure fails closed.
        try:
            import numpy as np
        except ImportError:
            return
        srcv = _make('src.mp4', ['-f', 'lavfi', '-i',
                     'testsrc=s=320x180:d=4:r=10', '-f', 'lavfi', '-i',
                     'sine=frequency=220:d=4', '-shortest', '-c:v',
                     'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac'])
        _orig_synth, _orig_decode = P.synth, P.decode
        def _fake_synth(text, voice, out, **kw):
            _sp.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i',
                     'sine=frequency=660:d=1.5', '-codec:a',
                     'libmp3lame', str(out)], check=True,
                    capture_output=True)
            return {kw.get('voices', [voice])[0]}
        def _fake_decode(path, tempo=1.0, cwd=None, stream_index=None):
            if pathlib.Path(path).name == 'src.mp4':
                raise RuntimeError('corrupt audio stream')
            t = np.arange(int(1.5 * P.SR)) / P.SR
            env = 0.15 + 0.25 * (0.5 + 0.5 * np.sin(2 * np.pi * 4 * t)) ** 2
            phase = 2 * np.pi * np.cumsum(
                300 + 500 * (0.5 + 0.5 * np.sin(2 * np.pi * 1.7 * t))) / P.SR
            return (env * np.sin(phase)).astype(np.float32)
        P.synth, P.decode = _fake_synth, _fake_decode
        _old_cache = os.environ.get('VDT_TTS_CACHE')
        os.environ['VDT_TTS_CACHE'] = str(td / 'tts')
        try:
            P.build_dub(srcv, [{'start': 0.5, 'end': 2.0,
                        'text': 'Hello world this is a test line'}],
                        'en', 'female', 0.9, td, td / 'dub.wav',
                        log=lambda m: None)
            raise AssertionError('bg decode failure must fail closed')
        except P.QualityGateError as exc:
            assert 'nền' in str(exc), exc
        finally:
            P.synth, P.decode = _orig_synth, _orig_decode
            if _old_cache is None:
                os.environ.pop('VDT_TTS_CACHE', None)
            else:
                os.environ['VDT_TTS_CACHE'] = _old_cache


def check_cache_eviction_regressions():
    """P1-9 tail: previews/scans/TTS/OCR/inpaint caches and finished-job
    intermediates are bounded (cap + TTL/LRU), active work and resume
    checkpoints are never deleted, and eviction never raises."""
    import paths as _paths
    import jobs as _jobs
    now, day = 1_800_000_000.0, 86400

    def put(path, size, age_days=0):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'x' * size)
        t = now - age_days * day
        os.utime(path, (t, t))
        return path

    def total(root):
        return sum(f.stat().st_size for f in pathlib.Path(root).rglob('*')
                   if f.is_file() and not f.is_symlink())

    with tempfile.TemporaryDirectory() as td, _Env(VDT_TTS_CACHE=None):
        data = pathlib.Path(td) / 'data'
        # TTS cap + LRU + .voice/clause grouping + in-flight grace.
        tts = data / 'cache' / 'tts'
        for i in range(6):
            put(tts / f'tts_ro_{i:020x}.mp3', 1000, 10 - i)
            put(tts / f'tts_ro_{i:020x}.mp3.voice', 10, 10 - i)
            put(tts / f'tts_ro_{i:020x}.clause0.mp3', 100, 10 - i)
        recent = put(tts / f'tts_ro_{99:020x}.mp3', 5000)
        os.utime(recent, (now - 60, now - 60))
        _paths.evict_caches(data, now=now, job_states={},
                            referenced_music=set(),
                            limits={'tts': {'cap': 2500, 'ttl': 30 * day,
                                            'grace': 600}})
        assert recent.is_file(), 'in-flight TTS clip evicted'
        assert not (tts / f'tts_ro_{0:020x}.mp3').exists()
        assert not (tts / f'tts_ro_{0:020x}.mp3.voice').exists()
        assert (tts / f'tts_ro_{5:020x}.mp3').is_file(), 'LRU newest evicted'
        # Previews cap; protected (transcoding) dir survives.
        prev = data / 'previews'
        for i in range(5):
            put(prev / f'{i:016x}' / 'source.mp4', 2000, 5 - i)
        _paths.evict_caches(
            data, now=now, job_states={}, referenced_music=set(),
            protected_paths=[prev / f'{0:016x}'],
            limits={'previews': {'cap': 4000, 'ttl': 365 * day,
                                 'grace': 600, 'keep': 3}})
        assert (prev / f'{0:016x}').is_dir(), 'protected preview evicted'
        assert not (prev / f'{1:016x}').exists(), 'preview cap not enforced'
        assert (prev / f'{4:016x}').is_dir()
        # OCR scans: restart orphans TTL-pruned, running protected.
        scans = data / 'ocr-scans'
        for i in range(6):
            put(scans / f'{i:032x}' / 'source.mp4', 1000, 10 - i)
        _paths.evict_caches(
            data, now=now, job_states={}, referenced_music=set(),
            protected_paths=[scans / f'{0:032x}'],
            limits={'ocr_scans': {'cap': 10 ** 9, 'ttl': day,
                                  'grace': 600, 'keep': 4}})
        assert (scans / f'{0:032x}').is_dir(), 'running scan evicted'
        assert not (scans / f'{1:032x}').exists(), 'orphan scan kept'
        # Jobs: active untouched; done-old heavy pruned, small kept;
        # error/cancelled keep the whole resume set.
        jobs_dir, states = data / 'jobs', {}
        for jid, status in [('run1', 'running'), ('que1', 'queued'),
                            ('pau1', 'paused'), ('done1', 'done'),
                            ('err1', 'error'), ('can1', 'cancelled')]:
            for name in ('source.mp4', 'source-inpaint-abc.mp4',
                         'out_ro.mp4', 'dub_ro.wav', 'checkpoint.json',
                         'translation-partial-ro.json', 'subs_ro.srt',
                         'music.mp3'):
                put(jobs_dir / jid / name, 1000, 20)
            put(jobs_dir / jid / 'ocr_frames' / '00001.jpg', 1000, 20)
            states[jid] = {'status': status, 'finished_at': now - 20 * day}
        put(jobs_dir / 'orphanold' / 'source.mp4', 1000, 40)
        put(jobs_dir / 'orphanyoung' / 'source.mp4', 1000, 1)
        before = {j: total(jobs_dir / j) for j in ('run1', 'que1', 'pau1')}
        _paths.evict_caches(data, now=now, job_states=states,
                            referenced_music=set())
        for j in ('run1', 'que1', 'pau1'):
            assert total(jobs_dir / j) == before[j], f'active job {j} touched'
        for gone in ('source.mp4', 'source-inpaint-abc.mp4', 'out_ro.mp4',
                     'dub_ro.wav', 'music.mp3', 'ocr_frames'):
            assert not (jobs_dir / 'done1' / gone).exists(), gone
        for kept in ('checkpoint.json', 'subs_ro.srt'):
            assert (jobs_dir / 'done1' / kept).is_file(), kept
        for j in ('err1', 'can1'):
            for kept in ('source.mp4', 'dub_ro.wav', 'checkpoint.json',
                         'translation-partial-ro.json', 'music.mp3'):
                assert (jobs_dir / j / kept).is_file(), (j, kept)
        assert not (jobs_dir / 'orphanold').exists()
        assert (jobs_dir / 'orphanyoung').is_dir()
        # Over-cap pressure still cannot touch active/resume files.
        _paths.evict_caches(data, now=now, job_states=states,
                            referenced_music=set(),
                            limits={'jobs': {'cap': 1, 'ttl': 365 * day,
                                             'grace': 60}})
        assert not (jobs_dir / 'err1' / 'source-inpaint-abc.mp4').exists()
        assert (jobs_dir / 'err1' / 'source.mp4').is_file()
        assert total(jobs_dir / 'run1') == before['run1']
        # Music referenced by a retained job is kept; unknown -> untouched.
        put(data / 'music' / 'aaaaaaaaaaaaaaaa.mp3', 1000, 200)
        put(data / 'music' / 'bbbbbbbbbbbbbbbb.mp3', 1000, 200)
        _paths.evict_caches(data, now=now, job_states={},
                            referenced_music={'aaaaaaaaaaaaaaaa'})
        assert (data / 'music' / 'aaaaaaaaaaaaaaaa.mp3').is_file()
        assert not (data / 'music' / 'bbbbbbbbbbbbbbbb.mp3').exists()
        # Excluded areas (models/cuda/config/cookies/jobs.json/log).
        for rel in ('models/whisper.bin', 'cuda12/x.dll', 'config.json',
                    'cookies.txt', 'jobs.json', 'app.log'):
            put(data / rel, 1000, 400)
        _paths.evict_caches(data, now=now, job_states={},
                            referenced_music={'aaaaaaaaaaaaaaaa'},
                            limits={'jobs': {'cap': 0, 'ttl': 0, 'grace': 0}})
        for rel in ('models/whisper.bin', 'cuda12/x.dll', 'config.json',
                    'cookies.txt', 'jobs.json', 'app.log'):
            assert (data / rel).is_file(), rel
        # Corrupt/missing/symlink tolerance; never raises; kill switch.
        assert _paths.evict_caches(
            pathlib.Path(td) / 'missing', now=now, job_states={},
            referenced_music=set())['deleted_files'] == 0
        weird = pathlib.Path(td) / 'weird'
        put(weird / 'previews', 10)        # file where a dir is expected
        put(weird / 'jobs' / 'ancient' / 'source.mp4', 1000, 400)
        outside = put(pathlib.Path(td) / 'outside.mp4', 1000, 400)
        try:
            os.symlink(outside, weird / 'ocr-scans')
        except (OSError, NotImplementedError):
            pass
        _paths.evict_caches(weird, now=now, job_states=None,
                            referenced_music=set())
        assert outside.is_file(), 'symlink target deleted'
        assert (weird / 'jobs' / 'ancient' / 'source.mp4').is_file(), \
            'job_states=None must leave job dirs alone'
        with _Env(VDT_CACHE_EVICT='0', VDT_TTS_CACHE_MAX_MB='bogus'):
            put(tts / f'tts_ro_{7:020x}.mp3', 1000, 400)
            _paths.evict_caches(data, now=now, job_states={},
                                referenced_music=set())
            assert (tts / f'tts_ro_{7:020x}.mp3').is_file()
        # jobs.prune_caches wrapper: status/music/OCR-active protection
        # and fail-safe return, against a throwaway data dir.
        _old = (_jobs.DATA, _jobs.JOBS_DIR, dict(_jobs.store.jobs))
        try:
            _jobs.DATA, _jobs.JOBS_DIR = data, jobs_dir
            _jobs.store.jobs = {
                'run1': {'id': 'run1', 'status': 'running', 'created': 1,
                         'options': {'music_id': 'aaaaaaaaaaaaaaaa'}},
                'done1': {'id': 'done1', 'status': 'done', 'created': 0,
                          'finished_at': now - 20 * day, 'options': {}}}
            stats = _jobs.prune_caches('test', force=True)
            assert isinstance(stats, dict)
            assert total(jobs_dir / 'run1') == before['run1']
            assert (data / 'music' / 'aaaaaaaaaaaaaaaa.mp3').is_file()
        finally:
            _jobs.DATA, _jobs.JOBS_DIR, _jobs.store.jobs = _old
    # Evictor must prune the inpaint dir pipeline actually writes to.
    assert _paths._norm(P._shared_cache_dir()) in {
        _paths._norm(r) for r in _paths._inpaint_cache_roots(_paths.DATA_DIR)}
    # Wiring: startup + job-end + preview/scan creation, all protected.
    main_src = (ROOT / 'main.py').read_text(encoding='utf-8')
    jobs_src = (ROOT / 'jobs.py').read_text(encoding='utf-8')
    assert '_prune_caches_bg(force=True)' in main_src
    assert main_src.count('_prune_caches_bg()') >= 2
    assert "prune_caches('job-end')" in jobs_src
    assert 'evict_caches' in jobs_src and 'referenced_music' in jobs_src



def check_adversarial_post309_regressions():
    """Post-309 hunt: multi-stream cover paths, OCR zone lock-in,
    eviction snapshot race, stale OCR/inpaint cache versions."""
    import paths as _paths
    pipe_src = (ROOT / 'pipeline.py').read_text('utf-8')
    # Cache versions bumped so pre-fix boxes/cleaned sources (wrong
    # stream, zone-locked) are never reused after the fix.
    assert 'ocr-cache-v20-otherzone-rescan-senscap' in pipe_src
    assert 'v44-randn-grain' in pipe_src
    assert pipe_src.count('_video_stream_map(') >= 6
    assert 'bỏ plate LaMa' in pipe_src
    # Zone lock-in: bottom learned early, top-only lines later must
    # all be found via periodic full scan + crop-frame rescan.
    frames = [f'f{i}.jpg' for i in range(60)]
    def fake_detect(engine, frame, sensitivity=50, t0=0.0, t1=0.0,
                    zones=('top', 'bottom'), crop_only=None):
        i = int(frame[1:-4])
        def det(y):
            return [t0, t1, .2, y, .6, .05, ((t0, t1),), .91, '', [], 'x']
        dets = []
        if i < 30 and crop_only in (None, 'bottom'):
            dets.append(det(.85))
        if i >= 30 and crop_only in (None, 'top'):
            dets.append(det(.05))
        return dets
    _orig_det, _orig_eng = P._rapidocr_detect_frame, P._make_ocr_engine
    P._rapidocr_detect_frame = fake_detect
    P._make_ocr_engine = lambda *a, **k: object()
    try:
        raw = P._detect_ocr_raw(frames, 0.8, 48,
                                {'cover_sensitivity': 50},
                                log=lambda m: None,
                                times=[i * 0.8 for i in range(60)])
    finally:
        P._rapidocr_detect_frame = _orig_det
        P._make_ocr_engine = _orig_eng
    top = {round(d[0], 1) for d in raw if d[3] < .28}
    assert len(top) == 30, sorted(top)
    # Targeted rescan: a mid-frame line first seen on a pre-learn
    # frame (probe-blind video) must chain into the crop era -- the
    # boolean-evidence guard lost it (zone_hits counts only y<0.28
    # as top) and cached the boxes as complete; and one isolated
    # outside hit must rescan only its neighbourhood, not every
    # crop frame (deadline/inpaint-reserve blowup).
    def _run_fake(bottom, outside_y, outside_idx):
        calls = {'full': 0}
        def _fake(engine, frame, sensitivity=50, t0=0.0, t1=0.0,
                  zones=('top', 'bottom'), crop_only=None):
            i = int(frame[1:-4])
            def det(y):
                return [t0, t1, .2, y, .6, .05, ((t0, t1),), .91, '', [], 'x']
            if crop_only is None:
                calls['full'] += 1
            dets = []
            if i in bottom and crop_only in (None, 'bottom'):
                dets.append(det(.85))
            if i in outside_idx and crop_only is None:
                dets.append(det(outside_y))
            return dets
        P._rapidocr_detect_frame = _fake
        P._make_ocr_engine = lambda *a, **k: object()
        try:
            raw2 = P._detect_ocr_raw(
                frames, 0.8, 48, {'cover_sensitivity': 50},
                log=lambda m: None,
                times=[i * 0.8 for i in range(60)])
        finally:
            P._rapidocr_detect_frame = _orig_det
            P._make_ocr_engine = _orig_eng
        found = {round(d[0] / 0.8) for d in raw2
                 if abs(d[3] - outside_y) < 1e-9}
        return found, calls['full']
    _mid, _ = _run_fake(set(range(8, 60)), .40, set(range(13, 24)))
    assert _mid == set(range(13, 24)), sorted(_mid)
    _iso, _full_calls = _run_fake(set(range(60)), .05, {36})
    assert _iso == {36}, sorted(_iso)
    # 8 probe + 4 periodic + <=8 neighbourhood rescans, never ~60.
    assert _full_calls <= 24, _full_calls
    # Partial-cover tail gate: a good prefix must not dilute a bad
    # cheap tail (real90: 56/61 overall passed, readable line at
    # t61.2 in the tail). >5% tail failures fails closed.
    # Low sensitivity must not silently drop detector lines: the
    # threshold cap (0.92) sat above the detector-only score (0.91),
    # so sensitivity <~3 rejected every mid-frame/tall line.
    for _box in ([0, 4, .2, .45, .6, .05], [0, 4, .2, .80, .6, .10],
                 [0, 4, .2, .85, .6, .05]):
        assert P._sanitize_ocr_box(
            _box, score=P.OCR_DET_ONLY_SCORE, sensitivity=0) is not None
    assert "zones=(_other,)" in pipe_src  # rescan: other zone only
    assert P._partial_tail_failed({'tail_checked': 40, 'tail_failed': 3})
    assert not P._partial_tail_failed({'tail_checked': 40, 'tail_failed': 2})
    assert not P._partial_tail_failed({'tail_checked': 4, 'tail_failed': 4})
    assert not P._partial_tail_failed({})
    assert 'tail_failed' in pipe_src and '_partial_tail_failed(quality)' in pipe_src
    # Eviction snapshot race: done in snapshot, retrying live; music
    # unreferenced in snapshot, referenced live. Neither may go.
    now = time.time()
    with tempfile.TemporaryDirectory() as td:
        data = pathlib.Path(td) / 'data'
        job = data / 'jobs' / 'job1'
        job.mkdir(parents=True)
        for name in ('source.mp4', 'dub_ro.wav', 'checkpoint.json'):
            (job / name).write_bytes(b'x' * 1000)
            old = now - 20 * 86400
            os.utime(job / name, (old, old))
        music = data / 'music' / 'aaaaaaaaaaaaaaaa.mp3'
        music.parent.mkdir(parents=True)
        music.write_bytes(b'x' * 1000)
        old = now - 200 * 86400
        os.utime(music, (old, old))
        _paths.evict_caches(
            data,
            job_states={'job1': {'status': 'done',
                                 'finished_at': now - 20 * 86400}},
            referenced_music=set(),
            revalidate=lambda: {
                'job_states': {'job1': {'status': 'running',
                                        'finished_at': None}},
                'referenced_music': {'aaaaaaaaaaaaaaaa'}})
        assert (job / 'source.mp4').is_file(), 'retrying job source evicted'
        assert music.is_file(), 'live-referenced music evicted'
    # Multi-stream: metadata + stream map select the largest stream.
    import shutil as _sh
    import subprocess as _sp
    if not (_sh.which('ffmpeg') and _sh.which('ffprobe')):
        return
    with tempfile.TemporaryDirectory() as td:
        td = pathlib.Path(td)
        _sp.run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i',
                 'color=c=red:s=320x180:d=3:r=10', '-f', 'lavfi', '-i',
                 'color=c=green:s=1280x720:d=3:r=10', '-f', 'lavfi',
                 '-i', 'sine=frequency=440:d=3', '-map', '0:v', '-map',
                 '1:v', '-map', '2:a', '-c:v', 'libx264', '-pix_fmt',
                 'yuv420p', '-c:a', 'aac', str(td / 'multi.mkv')],
                check=True, capture_output=True)
        meta = P.probe_video_metadata(td / 'multi.mkv')
        assert (meta['width'], meta['height']) == (1280, 720), meta
        assert P._video_stream_map(td / 'multi.mkv') == '0:1'
        info = P.probe_media(td / 'multi.mkv')
        assert info['vindex'] == 1 and info['first_vindex'] == 0, info
        # VFR source (phone/screen recording): frame-counted inpaint
        # at avg fps overran the audio and died on a broken pipe,
        # and cover boxes landed at wrong times. Decode must
        # resample VFR to CFR by timestamps.
        try:
            import cv2 as _cv2  # noqa: F401
        except Exception:
            return
        _sp.run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i',
                 'color=c=0x204060:s=640x360:d=12:r=25', '-f', 'lavfi',
                 '-i', 'sine=frequency=440:d=12', '-vf',
                 "drawtext=text='ORIGINALTEXT':fontsize=36:"
                 'fontcolor=white:x=(w-text_w)/2:y=h-60:'
                 "enable='between(t,8,11)'",
                 '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac',
                 '-shortest', str(td / 'cfr.mp4')],
                check=True, capture_output=True)
        _sp.run(['ffmpeg', '-y', '-v', 'error', '-i', str(td / 'cfr.mp4'),
                 '-vf', "select='if(lt(t,6),eq(mod(n,12),0),1)'",
                 '-fps_mode', 'vfr', '-c:v', 'libx264', '-pix_fmt',
                 'yuv420p', '-c:a', 'copy', str(td / 'source.mp4')],
                check=True, capture_output=True)
        _vinfo = P.probe_media(td / 'source.mp4')
        assert _vinfo['rfps'] > _vinfo['fps'] * 1.4, _vinfo
        _clean = P.inpaint_ocr_source(
            str(td), 'source.mp4',
            [(8.0, 11.0, 0.25, 0.80, 0.5, 0.12, ((8.0, 11.0),))], {},
            log=lambda m: None, deadline=time.monotonic() + 15)
        assert _clean, 'VFR inpaint returned no cleaned source'
        assert abs(P.probe_media(td / _clean)['duration'] - 12.0) <= 1.0


CHECKS = (
    ('provider test-key contract (6 providers)', check_provider_generate_and_test_key_contract),
    ('provider translation integration (6 providers)', check_provider_translation_all_providers),
    ('provider errors 400/401/402/403/404/429/500 + missing key',
     check_provider_errors_are_vietnamese_and_secret_free),
    ('settings migration + provider key preservation', check_settings_migration_and_secret_hints),
    ('Douyin URL + cookie diagnostics', check_douyin_and_cookie_regressions),
    ('voice gender + OCR + aspect + subtitle', check_voice_ocr_aspect_subtitle_regressions),
    ('queue store pause/resume/cancel/retry/delete', check_queue_store_regressions),
    ('queue/settings UI ids, handlers and API contract', check_ui_ids_handlers_and_api_contract),
    ('packaged app endpoint smoke contract', check_packaged_smoke_contract),
    ('performance: parallel translation/TTS, OCR cache, stage timing',
     check_performance_pipeline_regressions),
    ('hidden Windows console for every subprocess', check_hidden_console_subprocesses),
    ('segment sync: word timestamps, pauses, names, OCR tail', check_segment_sync_regressions),
    ('final acceptance: prosody/batch/translation/SRT gates', check_final_acceptance_regressions),
    ('core reset: no blur band, subtitle px, sanity, cache rules', check_core_reset_acceptance),
    ('local OCR spec: geometry/classification/tracking/mask/diagnostics',
     check_local_ocr_optimization_spec),
    ('translation fidelity: numbers/names/negation/glossary/repair',
     check_translation_fidelity_regressions),
    ('late sync: repair mapping/voice unify/OCR deadline',
     check_late_segment_sync_regressions),
    ('quality gate: voice/subtitle/cover/output fail-closed (synthetic media)',
     lambda: __import__('qa_check').run_qa_checks()),
    ('release gate f1: ASR/cache/OCR-zone/LaMa-batch fail-closed',
     check_release_gate_f1_regressions),
    ('input admission: video stream/duration/resolution/size caps',
     check_input_admission_regressions),
    ('adversarial 309: settings/bg/lang/geometry/ASS/download fail-closed',
     check_adversarial_309_regressions),
    ('cache eviction: caps/TTL/LRU, active+resume protection, fail-safe',
     check_cache_eviction_regressions),
    ('adversarial post-309: stream-select cover/zone rescan/evict race',
     check_adversarial_post309_regressions),
)


def run_regression_checks():
    passed = []
    for name, fn in CHECKS:
        fn()
        passed.append(name)
        print(f'PASS regression: {name}', flush=True)
    return f'{len(passed)}/{len(CHECKS)} regression groups passed'


if __name__ == '__main__':
    print(run_regression_checks())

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

# cover guards: exact subtitle-zone inpaint plate is the only OCR cover;
# no broad blur-band fallback may return.
def _cover95_guards():
    import pathlib as _pl
    pipe = _pl.Path('pipeline.py').read_text('utf-8') if _pl.Path('pipeline.py').exists() else ''
    if pipe:
        assert 'segment-plate-v40-replicate-reuse-mask-v41-stride-overlap' in pipe and 'partial_until' in pipe
        assert "('detailed', 'ocr_bbox'" not in pipe
        assert "('simple', 'ocr_bbox'" not in pipe
        # Residual classes 2026-12-24 (157/172/175/257/275s): LaMa
        # reflect-padding tiled the subtitle and reconstructed it,
        # reuse-after-refresh copied original glyphs back, raw-area
        # mask ranking chose clothing over a single glyph, plate
        # union/alpha composite ghosted, fragment cap kept slivers.
        assert 'cv2.BORDER_REPLICATE' in pipe
        assert 'cv2.BORDER_REFLECT' not in pipe
        assert '_glyph_position_score' in pipe and '_last_mask' in pipe
        assert "'glyph_dil'" in pipe and '_prev_mask_strategy' in pipe
        assert '0.85 * _cur_n' in pipe
        assert "('strategy', 'last_fixed'" not in pipe
_cover95_guards()

# voice-unify redo must keep clause prosody (energetic preset rhythm)
def _voice_unify_clause_guards():
    import pathlib as _pl
    pipe = _pl.Path('pipeline.py').read_text('utf-8') if _pl.Path('pipeline.py').exists() else ''
    if pipe:
        assert 'clip_override=gclip, force_voice=_marker' in pipe
_voice_unify_clause_guards()
