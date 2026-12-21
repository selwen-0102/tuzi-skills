"""Local HTTP integration tests: fake credentials and mocked generation only.

Run with app/.venv/bin/python tests/api-playground/test_generation_server.py
No billable request, image analyzer or external network transport is permitted.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import http.client
import importlib.util
import io
import json
import math
from pathlib import Path
import random
import socket
import sys
import threading
import time
import unittest
from email import policy
from email.parser import BytesParser
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / 'app'
sys.path.insert(0, str(APP))
import generation_api as generation

spec = importlib.util.spec_from_file_location('tuji_generation_http_test_server', APP / 'server.py')
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

TEST_KEY = 'TEST_ONLY_GENERATION_SECRET_NOT_REAL'
TEST_PROMPT = 'TEST_ONLY_PRIVATE_PROMPT_NOT_FOR_REPORT'
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20"><circle cx="10" cy="10" r="8" fill="red"/></svg>'


def png_bytes():
    from PIL import Image, PngImagePlugin
    out = io.BytesIO()
    image = Image.frombytes('RGB', (192, 128), random.Random(20261217).randbytes(192 * 128 * 3))
    metadata = PngImagePlugin.PngInfo()
    metadata.add_itxt('Description', '测试原始字节与元数据不变')
    image.save(out, format='PNG', pnginfo=metadata)
    image.close()
    return out.getvalue()


PNG = png_bytes()


class QuietHandler(server.Handler):
    def log_message(self, *_args):
        pass


class GenerationServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = server.LimitedServer(('127.0.0.1', 0), QuietHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(3)

    def setUp(self):
        self.settings = copy.deepcopy(server.SETTINGS)
        self.temp_paths = []
        self.calls = []
        self.call_patch = patch.object(generation, 'call', side_effect=self.mock_image)
        self.mock_call = self.call_patch.start()
        self.models_patch = patch.object(generation, 'list_models', return_value={
            'models': [{'id': 'test-image-model', 'name': '测试图片模型', 'protocols': ['images']}],
            'truncated': False, 'skipped': 0, 'message': '仅目录，不代表已生成'})
        self.mock_models = self.models_patch.start()
        # Fail closed if any tested branch escapes the mocked boundary.
        self.transport_patch = patch.object(generation, '_request', side_effect=AssertionError('External transport forbidden in HTTP tests'))
        self.transport = self.transport_patch.start()
        self.analyzer_patch = patch.object(server.subprocess, 'run', side_effect=AssertionError('Image analyzer forbidden in generation tests'))
        self.analyzer = self.analyzer_patch.start()

    def tearDown(self):
        try:
            self.transport.assert_not_called()
            self.analyzer.assert_not_called()
            self.assertEqual(server.SETTINGS, self.settings, 'Generation credentials must not become persistent detector settings')
            # Socket body completion can precede the handler's context-manager exit.
            deadline = time.monotonic() + 2
            while any(path.exists() for path in self.temp_paths) and time.monotonic() < deadline:
                time.sleep(.01)
            for path in self.temp_paths:
                self.assertFalse(path.exists(), 'Temporary generation files must be removed after response/error')
        finally:
            self.analyzer_patch.stop()
            self.transport_patch.stop()
            self.call_patch.stop()
            self.models_patch.stop()

    def config(self, **extra):
        return {'protocol': 'images', 'url': 'https://unused.example/v1/images/generations', 'key': TEST_KEY,
                'auth': 'bearer', 'action': 'submit', 'body': {'model': 'demo-model', 'prompt': TEST_PROMPT}, **extra}

    def mock_image(self, config, workdir):
        self.calls.append(copy.deepcopy(config))
        self.temp_paths.append(workdir)
        path = workdir / 'original.png'
        path.write_bytes(PNG)
        return {'kind': 'image', 'images': [{'path': path, 'mime': 'image/png', 'extension': '.png',
                                             'sourceUrl': 'https://cdn.example/original-upstream.png?signature=fixture'}],
                'responseModel': 'mock-server-model', 'text': '', 'message': '模拟图片响应'}

    def request(self, method, path, body=None, authorized=True, headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        request_headers = {'Connection': 'close'}
        if authorized:
            request_headers['X-Tuji-Token'] = server.TOKEN
        if body is not None:
            request_headers['Content-Type'] = 'application/json'
        request_headers.update(headers or {})
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=request_headers)
            response = conn.getresponse()
            data = response.read()
            result = response.status, dict(response.getheaders()), data
            self.assertEqual(int(response.getheader('Content-Length')), len(data))
            self.assertEqual(response.getheader('Connection'), 'close')
            self.assertEqual(response.getheader('Cache-Control'), 'no-store')
            self.assertEqual(response.getheader('X-Content-Type-Options'), 'nosniff')
            self.assertEqual(response.getheader('Referrer-Policy'), 'no-referrer')
            self.assertIn("frame-ancestors 'none'", response.getheader('Content-Security-Policy'))
            locks = {'/api/generate': server.GENERATION_LOCK, '/api/generation/models': server.MODEL_LIST_LOCK}
            if method == 'POST' and path in locks and result[0] != 429 and request_headers.get('X-Tuji-Token') == server.TOKEN:
                # Reading the declared body is not a barrier for the handler's finally.
                unlocked = locks[path].acquire(timeout=2)
                self.assertTrue(unlocked, 'Endpoint lock must be released after response')
                if unlocked:
                    locks[path].release()
            return result
        finally:
            conn.close()

    def raw_request(self, raw, half_close=False):
        with socket.create_connection(('127.0.0.1', self.port), timeout=5) as conn:
            conn.sendall(raw)
            if half_close:
                conn.shutdown(socket.SHUT_WR)
            response = http.client.HTTPResponse(conn)
            response.begin()
            return response.status, dict(response.getheaders()), response.read()

    def multipart(self, headers, data):
        self.assertTrue(headers['Content-Type'].startswith('multipart/form-data; boundary=tuji-'))
        msg = BytesParser(policy=policy.default).parsebytes(
            ('Content-Type: ' + headers['Content-Type'] + '\r\nMIME-Version: 1.0\r\n\r\n').encode() + data)
        self.assertTrue(msg.is_multipart())
        self.assertFalse(msg.defects)
        parts = list(msg.iter_parts())
        self.assertEqual(parts[0].get_param('name', header='content-disposition'), 'meta')
        self.assertFalse(parts[0].get_filename())
        metadata = json.loads(parts[0].get_payload(decode=True))
        files = {part.get_param('name', header='content-disposition'): part for part in parts[1:]}
        self.assertEqual(set(files), {image['field'] for image in metadata['images']})
        return metadata, files

    def assert_private_absent(self, data):
        self.assertNotIn(TEST_KEY.encode(), data)
        self.assertNotIn(TEST_PROMPT.encode(), data)

    def test_catalog_requires_authorization(self):
        for headers in ({}, {'X-Tuji-Token': 'wrong-token'}):
            with self.subTest(headers=headers):
                status, _, data = self.request('GET', '/api/generation/catalog', authorized=False, headers=headers)
                self.assertEqual(status, 401)
                self.assert_private_absent(data)
        self.mock_call.assert_not_called()

    def test_catalog_is_template_only_and_does_not_disclose_keys(self):
        status, _, data = self.request('GET', '/api/generation/catalog')
        self.assertEqual(status, 200)
        templates = json.loads(data)['templates']
        self.assertEqual({x['id'] for x in templates}, {x['id'] for x in generation.catalog()})
        self.assertGreaterEqual(len(templates), 11)
        self.assertTrue(all(x['doc'].startswith('https://apius.tu-zi.com/') for x in templates))
        self.assert_private_absent(data)
        self.assertNotIn('key', {key for x in templates for key in x})
        self.mock_call.assert_not_called()

    def test_catalog_returns_public_model_snapshot_without_credentials(self):
        snapshot = json.loads((APP / 'generation_models.json').read_text())
        with patch.dict(server.SETTINGS, {'google_key': TEST_KEY, 'openai_key': TEST_KEY}):
            status, _, data = self.request('GET', '/api/generation/catalog')
            self.assertEqual(status, 200)
            payload = json.loads(data)
            self.assertEqual(payload['models'], snapshot['models'])
            self.assertEqual(payload['routes'], snapshot['routes'])
            self.assertEqual(set(payload['routes']), set(snapshot['models']))
            self.assertEqual(payload['modelSource'], snapshot['source'])
            self.assertEqual(payload['modelsCheckedAt'], snapshot['checkedAt'])
            self.assertIsInstance(payload['models'], list)
            self.assertGreater(len(payload['models']), 0)
            self.assert_private_absent(data)
            status, _, status_data = self.request('GET', '/api/status')
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(status_data)['openaiConfigured'])
            self.assertTrue(json.loads(status_data)['googleConfigured'])
            self.assert_private_absent(status_data)
        self.mock_call.assert_not_called()

    def test_catalog_parameter_profiles_match_real_schema_and_safe_defaults(self):
        snapshot = json.loads((APP / 'generation_parameters.json').read_text())
        with patch.dict(server.SETTINGS, {'google_key': TEST_KEY, 'openai_key': TEST_KEY}):
            status, _, data = self.request('GET', '/api/generation/catalog')
        self.assertEqual(status, 200)
        self.assert_private_absent(data)
        payload = json.loads(data)
        self.assertEqual(payload['parameterVersion'], 1)
        self.assertEqual(payload['parameterVersion'], snapshot['version'])
        profiles = payload['parameterProfiles']
        self.assertEqual(profiles, snapshot['profiles'])
        self.assertTrue(profiles)
        self.assertEqual(len({p['id'] for p in profiles}), len(profiles))
        protocols = {'images', 'edits', 'gemini', 'seedream', 'bfl', 'async',
                     'mj_imagine', 'mj_upscale', 'mj_variation', 'mj_pan', 'chat', 'svg'}
        self.assertEqual({protocol for p in profiles for protocol in p['protocols']}, protocols)
        self.assertEqual({t['id'] for t in payload['templates']}, protocols)
        missing = object()

        def lookup(body, path):
            value = body
            for part in path.split('.'):
                if isinstance(value, dict) and part in value:
                    value = value[part]
                elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
                    value = value[int(part)]
                else:
                    return missing
            return value

        def assert_value(value, field):
            types = field.get('types', field.get('unionTypes', [field['type']]))
            predicates = {'string': lambda v: isinstance(v, str),
                          'integer': lambda v: type(v) is int,
                          'number': lambda v: type(v) in (int, float) and math.isfinite(v),
                          'boolean': lambda v: type(v) is bool,
                          'object': lambda v: isinstance(v, dict),
                          'array': lambda v: isinstance(v, list),
                          'file': lambda _v: False}
            self.assertTrue(types)
            self.assertTrue(set(types) <= set(predicates))
            self.assertTrue(any(predicates[t](value) for t in types), (field['path'], value, types))
            if 'enum' in field:
                self.assertTrue(any(type(value) is type(v) and value == v for v in field['enum']),
                                (field['path'], value, field['enum']))
            if type(value) in (int, float):
                if 'min' in field:
                    self.assertGreaterEqual(value, field['min'])
                if 'max' in field:
                    self.assertLessEqual(value, field['max'])

        def leaves(value, prefix=''):
            if isinstance(value, dict) and value:
                for key, child in value.items():
                    self.assertNotIn(key.lower(), {'key', 'api_key', 'apikey', 'authorization',
                                                   'password', 'secret', 'access_token'})
                    yield from leaves(child, prefix + '.' + key if prefix else key)
            elif isinstance(value, list) and value:
                for index, child in enumerate(value):
                    yield from leaves(child, prefix + '.' + str(index))
            elif prefix:
                yield prefix, value

        for profile in profiles:
            with self.subTest(profile=profile['id']):
                fields = profile['fields']
                descriptors = {f['path']: f for f in fields}
                self.assertEqual(len(descriptors), len(fields), 'Duplicate parameter paths')
                body = profile['defaultBody']
                self.assertIsInstance(body, dict)
                for field in fields:
                    path = field['path']
                    self.assertFalse({'__proto__', 'prototype', 'constructor'} & set(path.split('.')))
                    if 'default' in field:
                        assert_value(field['default'], field)
                    value = lookup(body, path)
                    if field['type'] == 'file' or field.get('unsupportedReason'):
                        self.assertIs(value, missing, 'Unsupported/file parameters must not be sent by default')
                    elif value is not missing:
                        assert_value(value, field)
                    condition = field.get('condition')
                    if condition:
                        self.assertIn(condition['path'], descriptors)
                        if value is not missing:
                            expected = condition['equals']
                            actual = lookup(body, condition['path'])
                            self.assertTrue(actual in expected if isinstance(expected, list) else actual == expected)
                    if path == 'n':
                        self.assertEqual(field.get('default'), 1)
                        self.assertLessEqual(field['max'], 4)
                        if value is not missing:
                            self.assertEqual(value, 1)
                    if path == 'stream':
                        self.assertIs(field.get('default'), False)
                        if value is not missing:
                            self.assertIs(value, False)
                    if path in {'taskId', 'customId'}:
                        self.assertNotIn('default', field, 'Task IDs must come from a real response')
                        self.assertIs(value, missing)
                for path, value in leaves(body):
                    covered = path in descriptors or any(
                        path.startswith(parent + '.') and descriptor['type'] in {'object', 'array'}
                        for parent, descriptor in descriptors.items())
                    self.assertTrue(covered, 'Default body lacks a descriptor: ' + path)
                    if isinstance(value, str):
                        if value == 'YOUR_MODEL':
                            self.assertEqual(path, 'model', 'Only the UI-substituted model placeholder is allowed')
                        else:
                            self.assertNotRegex(value, r'(?i)YOUR_|PLACEHOLDER|REPLACE_ME|sk-[A-Za-z0-9]{12,}|data:image/|/fake/|example\.(?:com|org|invalid)')
        self.mock_models.assert_not_called()
        self.mock_call.assert_not_called()

    def model_config(self):
        return {'url': 'https://unused.example', 'key': TEST_KEY, 'auth': 'bearer'}

    def test_models_directory_requires_header_authorization(self):
        for path, token in [('/api/generation/models', None), ('/api/generation/models', 'wrong'),
                            ('/api/generation/models?token=' + server.TOKEN, None),
                            ('/api/generation/models', '\xe9' * 32)]:
            with self.subTest(path=path, token=token):
                headers = {'X-Tuji-Token': token} if token else {}
                status, _, data = self.request('POST', path, self.model_config(), authorized=False, headers=headers)
                self.assertEqual(status, 401)
                self.assert_private_absent(data)
        self.mock_models.assert_not_called()
        self.mock_call.assert_not_called()

    def test_models_directory_success_never_submits_generation_or_persists_key(self):
        config = self.model_config()
        status, headers, data = self.request('POST', '/api/generation/models', config)
        self.assertEqual(status, 200)
        self.assertTrue(headers['Content-Type'].startswith('application/json'))
        self.assertEqual(json.loads(data)['models'][0]['id'], 'test-image-model')
        self.assert_private_absent(data)
        self.mock_models.assert_called_once_with(config)
        self.mock_call.assert_not_called()
        self.assertEqual(self.temp_paths, [])
        self.assertEqual(server.SETTINGS, self.settings)

    def test_models_directory_rejects_bad_length_overlimit_and_transfer_encoding(self):
        token = ('X-Tuji-Token: ' + server.TOKEN + '\r\n').encode()
        cases = [(b'Content-Length: 16385\r\n', 413), (b'Content-Length: -1\r\n', 413),
                 (b'Content-Length: 1\r\n', 413), (b'Content-Length: invalid\r\n', 400),
                 (b'', 413), (b'Transfer-Encoding: chunked\r\n', 400),
                 (b'Transfer-Encoding: identity\r\nContent-Length: 2\r\n', 400)]
        for headers, expected in cases:
            with self.subTest(headers=headers):
                raw = b'POST /api/generation/models HTTP/1.1\r\nHost: localhost\r\n' + token + headers + b'Connection: close\r\n\r\n'
                self.assertEqual(self.raw_request(raw)[0], expected)
        self.mock_models.assert_not_called()
        self.mock_call.assert_not_called()

    def test_models_directory_accepts_exact_16kb_configuration_boundary(self):
        prefix = b'{"url":"https://unused.example","auth":"none","padding":"'
        body = prefix + b'x' * (16384 - len(prefix) - 2) + b'"}'
        self.assertEqual(len(body), 16384)
        self.assertEqual(self.request('POST', '/api/generation/models', body)[0], 200)
        self.mock_models.assert_called_once()
        self.mock_call.assert_not_called()

    def test_models_directory_short_body_is_not_forwarded(self):
        body = json.dumps(self.model_config()).encode()
        raw = ('POST /api/generation/models HTTP/1.1\r\nHost: localhost\r\nX-Tuji-Token: ' + server.TOKEN +
               '\r\nContent-Length: ' + str(len(body) + 10) + '\r\nConnection: close\r\n\r\n').encode() + body
        self.assertEqual(self.raw_request(raw, half_close=True)[0], 400)
        self.mock_models.assert_not_called()
        self.mock_call.assert_not_called()

    def test_models_directory_invalid_json_and_non_object_are_not_forwarded(self):
        for body in [b'not-json', b'null', b'[]', b'"text"', b'\xff\xfe']:
            with self.subTest(body=body):
                status, _, data = self.request('POST', '/api/generation/models', body)
                self.assertEqual(status, 400)
                self.assert_private_absent(data)
        self.mock_models.assert_not_called()
        self.mock_call.assert_not_called()

    def test_models_directory_concurrency_429_catalog_and_generation_lock_independent(self):
        entered, release = threading.Event(), threading.Event()
        output, errors = [], []
        directory = copy.deepcopy(self.mock_models.return_value)
        def slow(config):
            entered.set()
            if not release.wait(4):
                raise RuntimeError('Directory synchronization timeout')
            return copy.deepcopy(directory)
        self.mock_models.side_effect = slow
        def request_first():
            try:
                output.append(self.request('POST', '/api/generation/models', self.model_config()))
            except Exception as exc:
                errors.append(exc)
        first = threading.Thread(target=request_first)
        first.start()
        try:
            self.assertTrue(entered.wait(3))
            status, _, data = self.request('POST', '/api/generation/models', self.model_config())
            self.assertEqual(status, 429)
            self.assert_private_absent(data)
            self.assertEqual(self.request('GET', '/api/generation/catalog')[0], 200)
            self.assertEqual(self.mock_models.call_count, 1)
            self.assertTrue(server.GENERATION_LOCK.acquire(False))
            server.GENERATION_LOCK.release()
        finally:
            release.set()
            first.join(5)
        self.assertFalse(first.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(output[0][0], 200)
        self.mock_models.side_effect = None
        self.assertEqual(self.request('POST', '/api/generation/models', self.model_config())[0], 200)
        self.mock_call.assert_not_called()

    def test_models_directory_errors_are_sanitized_and_release_lock(self):
        for error, expected in [(generation.GenerationError('安全的模型目录错误'), 400),
                                (ValueError(TEST_KEY), 400), (TimeoutError(TEST_KEY), 504),
                                (RuntimeError(TEST_KEY), 502)]:
            with self.subTest(error=type(error).__name__):
                self.mock_models.side_effect = error
                status, _, data = self.request('POST', '/api/generation/models', self.model_config())
                self.assertEqual(status, expected)
                self.assert_private_absent(data)
                self.mock_models.side_effect = None
                self.assertEqual(self.request('POST', '/api/generation/models', self.model_config())[0], 200)
        self.mock_call.assert_not_called()

    def test_generate_requires_header_token_before_processing(self):
        for path, headers in [('/api/generate', {}), ('/api/generate?token=' + server.TOKEN, {}),
                              ('/api/generate', {'X-Tuji-Token': 'incorrect'})]:
            with self.subTest(path=path):
                status, _, data = self.request('POST', path, self.config(), authorized=False, headers=headers)
                self.assertEqual(status, 401)
                self.assert_private_absent(data)
        self.mock_call.assert_not_called()

    def test_non_ascii_token_is_rejected_without_connection_crash(self):
        status, _, _ = self.request('POST', '/api/generate', self.config(), authorized=False,
                                    headers={'X-Tuji-Token': '\xe9' * 32})
        self.assertEqual(status, 401)
        self.mock_call.assert_not_called()

    def test_png_multipart_preserves_original_bytes_and_metadata(self):
        self.assertGreater(len(PNG), 65536, 'Fixture must exercise more than one streaming block')
        status, headers, data = self.request('POST', '/api/generate', self.config())
        self.assertEqual(status, 200)
        metadata, files = self.multipart(headers, data)
        self.assertEqual(metadata['kind'], 'image')
        self.assertEqual(metadata['responseModel'], 'mock-server-model')
        self.assert_private_absent(data)
        part = files['image_0']
        self.assertEqual(part.get_filename(), 'generated-1.png')
        self.assertEqual(part.get_content_type(), 'image/png')
        self.assertEqual(part.get_content_disposition(), 'form-data')
        returned = part.get_payload(decode=True)
        self.assertEqual(hashlib.sha256(returned).digest(), hashlib.sha256(PNG).digest())
        self.assertEqual(returned, PNG)
        self.assertEqual(metadata['images'][0]['size'], len(PNG))
        self.assertEqual(metadata['images'][0]['sourceUrl'],
                         'https://cdn.example/original-upstream.png?signature=fixture')
        self.assertNotIn('path', metadata['images'][0])
        self.assertEqual(self.calls[0]['key'], TEST_KEY)

    def test_edit_input_base64_reaches_adapter_without_reencoding(self):
        image = {'name': 'source.png', 'mime': 'image/png', 'data': base64.b64encode(PNG).decode()}
        status, _, _ = self.request('POST', '/api/generate', self.config(protocol='edits', image=image))
        self.assertEqual(status, 200)
        received = base64.b64decode(self.calls[0]['image']['data'], validate=True)
        self.assertEqual(hashlib.sha256(received).digest(), hashlib.sha256(PNG).digest())

    def test_multi_image_and_svg_filename_mime_download_bytes(self):
        def mock(config, workdir):
            self.temp_paths.append(workdir)
            png, svg = workdir / 'a.png', workdir / 'b.svg'
            png.write_bytes(PNG)
            svg.write_bytes(SVG)
            return {'kind': 'image', 'images': [{'path': png, 'extension': '.png', 'mime': 'image/png'},
                                                {'path': svg, 'extension': '.svg', 'mime': 'image/svg+xml'}]}
        self.mock_call.side_effect = mock
        status, headers, data = self.request('POST', '/api/generate', self.config(protocol='svg'))
        self.assertEqual(status, 200)
        metadata, files = self.multipart(headers, data)
        self.assertEqual(len(metadata['images']), 2)
        self.assertEqual(files['image_1'].get_filename(), 'generated-2.svg')
        self.assertEqual(files['image_1'].get_content_type(), 'image/svg+xml')
        self.assertEqual(files['image_1'].get_payload(decode=True), SVG)
        self.assertEqual(files['image_0'].get_payload(decode=True), PNG)
        self.assert_private_absent(data)

    def test_task_and_text_responses_are_not_images(self):
        for result in ({'kind': 'task', 'taskId': 'mock-job-123', 'taskStatus': 'queued', 'images': [],
                        'message': '仅已受理'}, {'kind': 'text', 'text': '无图的文字响应', 'images': []}):
            with self.subTest(kind=result['kind']):
                self.mock_call.side_effect = lambda config, workdir, r=result: copy.deepcopy(r)
                status, headers, data = self.request('POST', '/api/generate', self.config())
                self.assertEqual(status, 200)
                metadata, files = self.multipart(headers, data)
                self.assertEqual(metadata['kind'], result['kind'])
                self.assertEqual(files, {})
                self.assertEqual(metadata['images'], [])
                self.assert_private_absent(data)

    def test_reject_bad_length_missing_length_and_transfer_encoding(self):
        token = ('X-Tuji-Token: ' + server.TOKEN + '\r\n').encode()
        cases = [(b'Content-Length: 12582913\r\n', 413), (b'Content-Length: -1\r\n', 413),
                 (b'Content-Length: 1\r\n', 413), (b'Content-Length: invalid\r\n', 400),
                 (b'', 413), (b'Transfer-Encoding: chunked\r\n', 400),
                 (b'Transfer-Encoding: identity\r\nContent-Length: 2\r\n', 400)]
        for headers, expected in cases:
            with self.subTest(headers=headers):
                raw = b'POST /api/generate HTTP/1.1\r\nHost: localhost\r\n' + token + headers + b'Connection: close\r\n\r\n'
                status, _, _ = self.raw_request(raw)
                self.assertEqual(status, expected)
        self.mock_call.assert_not_called()

    def test_reject_invalid_json_or_non_object(self):
        for body in [b'not-json', b'null', b'[]', b'"a string"', b'\xff\xfe']:
            with self.subTest(body=body):
                status, _, data = self.request('POST', '/api/generate', body)
                self.assertEqual(status, 400)
                self.assert_private_absent(data)
        self.mock_call.assert_not_called()

    def test_declared_content_length_must_match_received_body(self):
        body = json.dumps(self.config()).encode()
        raw = ('POST /api/generate HTTP/1.1\r\nHost: localhost\r\nX-Tuji-Token: ' + server.TOKEN +
               '\r\nContent-Length: ' + str(len(body) + 10) + '\r\nConnection: close\r\n\r\n').encode() + body
        status, _, _ = self.raw_request(raw, half_close=True)
        self.assertEqual(status, 400)
        self.mock_call.assert_not_called()

    def test_concurrent_generation_is_429_and_catalog_stays_available(self):
        entered, release = threading.Event(), threading.Event()
        result, errors = [], []
        def slow(config, workdir):
            entered.set()
            if not release.wait(4):
                raise RuntimeError('Test synchronization timeout')
            return self.mock_image(config, workdir)
        self.mock_call.side_effect = slow
        def request_first():
            try:
                result.append(self.request('POST', '/api/generate', self.config()))
            except Exception as exc:
                errors.append(exc)
        first = threading.Thread(target=request_first)
        first.start()
        try:
            self.assertTrue(entered.wait(3))
            status, _, data = self.request('POST', '/api/generate', self.config())
            self.assertEqual(status, 429)
            self.assert_private_absent(data)
            status, _, _ = self.request('GET', '/api/generation/catalog')
            self.assertEqual(status, 200)
            self.assertEqual(self.mock_call.call_count, 1)
        finally:
            release.set()
            first.join(5)
        self.assertFalse(first.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(result[0][0], 200)
        self.mock_call.side_effect = self.mock_image
        self.assertEqual(self.request('POST', '/api/generate', self.config())[0], 200)

    def test_error_sanitization_temp_cleanup_and_lock_release(self):
        for error, expected in [(generation.GenerationError('安全的协议错误'), 400),
                                (TimeoutError(TEST_KEY), 504), (RuntimeError(TEST_KEY), 502)]:
            with self.subTest(error=type(error).__name__):
                def fail(config, workdir, error=error):
                    self.temp_paths.append(workdir)
                    (workdir / 'partial.png').write_bytes(PNG)
                    raise error
                self.mock_call.side_effect = fail
                status, _, data = self.request('POST', '/api/generate', self.config())
                self.assertEqual(status, expected)
                self.assert_private_absent(data)
                for path in self.temp_paths:
                    self.assertFalse(path.exists())
                self.mock_call.side_effect = self.mock_image
                self.assertEqual(self.request('POST', '/api/generate', self.config())[0], 200)

    def media_failure(self, diagnostics=None, media_url=None):
        error = generation.GenerationError('返回媒体未通过校验；没有重新生成。')
        # Deliberately set attributes after construction: verify the HTTP boundary,
        # not just the backend exception constructor's sanitization.
        error.diagnostics = diagnostics
        error.media_url = media_url
        return error

    def test_media_failure_returns_safe_diagnostics_and_vetted_url_only(self):
        diagnostics = {'phase': 'validation', 'reason': 'png_integrity', 'mime': 'image/png', 'bytes': 1234}
        url = 'https://93.184.216.34/previous-output.png'
        self.mock_call.side_effect = self.media_failure(diagnostics, url)
        status, headers, data = self.request('POST', '/api/generate', self.config())
        self.assertEqual(status, 400)
        self.assertTrue(headers['Content-Type'].startswith('application/json'))
        payload = json.loads(data)
        self.assertEqual(payload['diagnostics'], diagnostics)
        self.assertEqual(payload['mediaUrl'], url)
        self.assertEqual(set(payload), {'error', 'diagnostics', 'mediaUrl'})
        self.assert_private_absent(data)
        self.assertEqual(self.mock_call.call_count, 1)

    def test_media_failure_discards_unknown_diagnostic_fields(self):
        self.mock_call.side_effect = self.media_failure({
            'phase': 'download', 'reason': 'html_response', 'mime': 'text/html', 'bytes': 0,
            'body': TEST_KEY, 'headers': {'Authorization': TEST_KEY}, 'url': TEST_KEY,
            'key': TEST_KEY, 'prompt': TEST_PROMPT, 'traceback': TEST_KEY})
        status, _, data = self.request('POST', '/api/generate', self.config())
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(data)['diagnostics'], {
            'phase': 'download', 'reason': 'html_response', 'mime': 'text/html', 'bytes': 0})
        self.assertNotIn('mediaUrl', json.loads(data))
        self.assert_private_absent(data)

    def test_media_failure_discards_invalid_diagnostic_values(self):
        cases = [
            {'phase': TEST_KEY, 'reason': TEST_PROMPT, 'mime': 'text/html;secret=' + TEST_KEY, 'bytes': True},
            {'phase': 'download', 'reason': 'invalid_media', 'mime': 123, 'bytes': -1},
            {'phase': 'response', 'reason': 'media_too_large', 'mime': 'image/png', 'bytes': 40 * 1024 * 1024 + 1},
        ]
        for diagnostics in cases:
            with self.subTest(diagnostics=diagnostics):
                self.mock_call.side_effect = self.media_failure(diagnostics)
                status, _, data = self.request('POST', '/api/generate', self.config())
                self.assertEqual(status, 400)
                safe = json.loads(data).get('diagnostics', {})
                self.assertNotIn('bytes', safe)
                self.assertTrue(set(safe) <= {'phase', 'reason', 'mime', 'bytes'})
                self.assert_private_absent(data)

    def test_media_failure_unhashable_diagnostics_do_not_crash_handler(self):
        for phase, reason in [([], {}), ({'key': TEST_KEY}, ['invalid_media']), (None, True)]:
            with self.subTest(phase=phase, reason=reason):
                self.mock_call.side_effect = self.media_failure({'phase': phase, 'reason': reason,
                                                               'mime': 'image/png', 'bytes': 24})
                status, _, data = self.request('POST', '/api/generate', self.config())
                self.assertEqual(status, 400)
                self.assertEqual(json.loads(data)['diagnostics'], {'mime': 'image/png', 'bytes': 24})
                self.assert_private_absent(data)

    def test_media_failure_rejects_dangerous_and_credential_urls(self):
        escaped_key = ''.join('%%%02X' % value for value in TEST_KEY.encode())
        urls = [
            'http://93.184.216.34/file.png', 'javascript:alert(1)',
            'https://user:password@93.184.216.34/file.png',
            'https://93.184.216.34:444/file.png', 'https://93.184.216.34/file.png#fragment',
            'https://93.184.216.34/path\\file.png', 'https://93.184.216.34/file.png\n',
            'https://93.184.216.34/' + TEST_KEY + '.png',
            'https://93.184.216.34/' + escaped_key + '.png',
            'https://93.184.216.34/file.png?key=sk-do-not-expose-secret',
            'https://127.0.0.1/file.png', 'https://10.0.0.1/file.png',
            'https://localhost/file.png', 'https://internal.lan/file.png',
            'https://[::1]/file.png', 'https://[::ffff:127.0.0.1]/file.png',
        ]
        for url in urls:
            with self.subTest(url=url):
                self.mock_call.side_effect = self.media_failure({'phase': 'download', 'reason': 'invalid_media'}, url)
                status, _, data = self.request('POST', '/api/generate', self.config())
                self.assertEqual(status, 400)
                self.assertNotIn('mediaUrl', json.loads(data))
                self.assert_private_absent(data)

    def test_bad_key_types_do_not_crash_failure_handler(self):
        self.mock_call.side_effect = self.media_failure({'phase': 'input', 'reason': 'invalid_media'})
        for key in [None, 123, [], {'key': 'invalid'}, True]:
            with self.subTest(key=key):
                status, _, data = self.request('POST', '/api/generate', self.config(key=key))
                self.assertEqual(status, 400)
                self.assertEqual(json.loads(data)['diagnostics']['phase'], 'input')
                self.assert_private_absent(data)

    def test_download_action_forwarded_once_without_key_or_submit_fallback(self):
        config = {'action': 'download', 'url': 'https://93.184.216.34/previous.png',
                  'protocol': 'images', 'method': 'GET', 'auth': 'none', 'key': '', 'body': {}}
        status, headers, data = self.request('POST', '/api/generate', config)
        self.assertEqual(status, 200)
        metadata, files = self.multipart(headers, data)
        self.assertEqual(metadata['kind'], 'image')
        self.assertEqual(files['image_0'].get_payload(decode=True), PNG)
        self.mock_call.assert_called_once()
        self.assertEqual(self.mock_call.call_args.args[0], config)
        self.assertEqual(self.calls, [config])
        self.mock_models.assert_not_called()
        self.assert_private_absent(data)

    def test_download_failure_is_not_retried_or_converted_to_submit(self):
        url = 'https://93.184.216.34/previous.png'
        self.mock_call.side_effect = self.media_failure({'phase': 'download', 'reason': 'http_error'}, url)
        config = {'action': 'download', 'url': url, 'protocol': 'images', 'method': 'GET',
                  'auth': 'none', 'key': '', 'body': {}}
        status, _, data = self.request('POST', '/api/generate', config)
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(data)['mediaUrl'], url)
        self.mock_call.assert_called_once()
        self.assertEqual(self.mock_call.call_args.args[0]['action'], 'download')
        self.mock_models.assert_not_called()

    def test_unknown_route_does_not_trigger_generation(self):
        self.assertEqual(self.request('POST', '/api/not-a-route', {})[0], 404)
        self.assertEqual(self.request('GET', '/api/generate')[0], 404)
        self.mock_call.assert_not_called()

    def test_optional_static_generation_assets(self):
        assets = [('generation_ui.js', 'text/javascript'), ('generation_ui.css', 'text/css')]
        if not all((APP / name).is_file() for name, _ in assets):
            self.skipTest('UI agent has not finished static assets yet')
        for name, mime in assets:
            with self.subTest(asset=name):
                status, headers, data = self.request('GET', '/' + name, authorized=False)
                self.assertEqual(status, 200)
                self.assertTrue(headers['Content-Type'].startswith(mime))
                self.assertEqual(data, (APP / name).read_bytes())
                self.assert_private_absent(data)
        self.mock_call.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
