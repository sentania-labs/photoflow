"""Compare the isolated CDN transport with the pinned session using fake HTTP."""
from __future__ import annotations

import io
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
import requests
from requests.cookies import create_cookie

from photoflow.icloud.adapter import _TransferSource, _UpstreamSource
from photoflow.icloud.reasons import reason_for_exception, refine_reason
from test_seam_fetch_diagnostics import _Service


class TrackedBody(io.BytesIO):
    def __init__(self, data):
        super().__init__(data)
        self.was_closed = False

    def release_conn(self):
        # requests releases a fully consumed urllib3 response through this
        # method; an unread response goes through close instead.
        self.close()

    def close(self):
        self.was_closed = True
        super().close()


def fake_response(request, status, headers, body):
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers)
    response.reason = 'synthetic'
    response.url = request.url
    response.request = request
    response.raw = TrackedBody(body)
    return response


def consume(source):
    try:
        data = b''.join(source.fetch('https://cdn.example.invalid/file?SECRET=signed'))
        reason = None
    except Exception as exc:
        data = None
        reason = reason_for_exception(exc)
    fields = source.last_fetch_diagnostics().audit_fields()
    return data, refine_reason(reason, fields.get('http_status')) if reason else None, fields


@pytest.mark.parametrize('status,headers,body,state', [
    (200, {'Content-Type': 'application/octet-stream'}, b'original', {}),
    (200, {'Content-Type': 'video/quicktime'}, b'movie', {'apple_rscd': '401'}),
    (200, {'Content-Type': 'image/heic', 'X-Apple-I-Rscd': '401'}, b'bad', {'apple_rscd': '401'}),
    (200, {'Content-Type': 'image/heic', 'X-Apple-I-Rscd': '200'}, b'image', {'apple_rscd': '401'}),
    (401, {'Content-Type': 'text/html'}, b'SECRET body', {'apple_rscd': '401'}),
    (403, {'Content-Type': 'text/html'}, b'SECRET body', {}),
    (410, {'Content-Type': 'text/html'}, b'SECRET body', {}),
    (429, {'Content-Type': 'text/plain'}, b'SECRET body', {}),
    (503, {'Content-Type': 'text/plain', 'X-Apple-I-Rscd': '401'}, b'SECRET', {}),
    (500, {'Content-Type': 'application/json'}, b'{"error":"SECRET"}', {}),
    (200, {'Content-Type': 'application/json'}, b'{"errorCode":"ACCESS_DENIED","reason":"SECRET"}', {}),
    (200, {'Content-Type': 'application/json'}, b'{"hasError":true,"service_errors":[{"code":"ZONE_NOT_FOUND","message":"SECRET"}]}', {}),
])
def test_equivalent_cdn_response_policy_and_explicit_closure(tmp_path, monkeypatch, status, headers, body, state):
    responses, calls = [], []
    def send(adapter, request, **kwargs):
        calls.append((request, kwargs))
        response = fake_response(request, status, headers, body)
        responses.append(response)
        return response
    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', send)
    serial_service = _Service(tmp_path / 'serial.json', dict(state))
    worker_service = _Service(tmp_path / 'worker.json', dict(state))
    for service in (serial_service, worker_service):
        service.session.headers['X-Test-Header'] = 'synthetic'
        service.session.cookies.set_cookie(create_cookie('session', 'synthetic-token', domain='cdn.example.invalid', path='/'))
    serial = _UpstreamSource(serial_service)
    transport = _TransferSource(worker_service)
    expected = consume(serial)
    with ThreadPoolExecutor(max_workers=1) as pool:
        actual = pool.submit(consume, transport).result()
    transport.close()
    assert actual == expected
    assert 'SECRET' not in repr(actual[1:])
    assert responses[-1].raw.was_closed
    assert calls[0][0].headers == calls[1][0].headers
    assert calls[0][1]['timeout'] == calls[1][1]['timeout'] == 2
    # Only the owner can accept response changes or persist them.
    assert worker_service.session_data == state
    assert not (tmp_path / 'worker.json').exists()
    assert not (tmp_path / 'worker.cookies').exists()


def test_redirects_keep_cookie_domain_rules_and_response_deltas_owner_only(tmp_path, monkeypatch):
    requests_seen, bodies = [], []
    owner = threading.get_ident()
    def send(adapter, request, **kwargs):
        assert threading.get_ident() != owner
        requests_seen.append(request)
        if len(requests_seen) == 1:
            response = fake_response(request, 302, {'Location': 'https://other.invalid/file'}, b'')
        else:
            response = fake_response(request, 200, {'Content-Type': 'video/mp4', 'X-Apple-Session-Token': 'new-secret'}, b'movie')
            response.cookies.set_cookie(create_cookie('response', 'new-cookie', domain='other.invalid', path='/'))
        bodies.append(response.raw)
        return response
    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', send)
    service = _Service(tmp_path / 'session.json', {'apple_rscd': '401'})
    service.session.cookies.set_cookie(create_cookie('session', 'old-cookie', domain='cdn.example.invalid', path='/'))
    source = _UpstreamSource(service)
    transport = source.transfer_source()
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(consume, transport).result()[0] == b'movie'
    assert 'old-cookie' in requests_seen[0].headers['Cookie']
    assert 'Cookie' not in requests_seen[1].headers
    assert service.session_data == {'apple_rscd': '401'}
    assert len(list(service.session.cookies)) == 1
    source.accept_transfer(transport)
    assert service.session_data['session_token'] == 'new-secret'
    assert len(list(service.session.cookies)) == 2
    assert json.loads((tmp_path / 'session.json').read_text()) == service.session_data
    transport.close()
    assert all(body.was_closed for body in bodies)


def test_close_before_first_chunk_and_after_stream_failure(tmp_path, monkeypatch):
    bodies = []
    def send(adapter, request, **kwargs):
        response = fake_response(request, 200, {'Content-Type': 'image/heic'}, b'original')
        bodies.append(response.raw)
        return response
    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', send)
    source = _TransferSource(_Service(tmp_path / 'session.json', {}))
    chunks = source.fetch('https://cdn.example.invalid/original')
    chunks.close()
    source.close()
    assert bodies[0].was_closed


def test_idle_lane_refreshes_credentials_without_replacing_connection_pool(tmp_path, monkeypatch):
    seen = []
    def send(adapter, request, **kwargs):
        seen.append((adapter, request))
        return fake_response(request, 200, {'Content-Type': 'image/heic'}, b'original')
    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', send)
    service = _Service(tmp_path / 'session.json', {})
    source = _UpstreamSource(service)
    transport = source.transfer_source()
    assert consume(transport)[0] == b'original'
    service.session.headers['X-Test-Header'] = 'updated'
    service.session.cookies.set_cookie(create_cookie('new', 'cookie', domain='cdn.example.invalid', path='/'))
    source.prepare_transfer(transport)
    assert consume(transport)[0] == b'original'
    assert seen[0][0] is seen[1][0]
    assert seen[1][1].headers['X-Test-Header'] == 'updated'
    assert seen[1][1].headers['Cookie'] == 'new=cookie'
    transport.close()
