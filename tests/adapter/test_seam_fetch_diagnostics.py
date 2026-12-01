from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from http.cookiejar import MozillaCookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import pytest
import requests

from photoflow.icloud.adapter import _UpstreamSource, _import_upstream
from photoflow.icloud.diagnostics import FetchDiagnostics
from photoflow.icloud.fake import FakeSource
from photoflow.icloud.ports import AssetSource
from photoflow.icloud.reasons import ContentClass


class _Service:
    def __init__(self, session_path: Path, session_data: dict[str, Any]) -> None:
        upstream = _import_upstream()
        self.session_path = str(session_path)
        self.session_data = session_data
        self.cookiejar_path = str(session_path.with_suffix(".cookies"))
        self.http_timeout = 2
        self.password_filter = None
        self.requires_2sa = False
        self.user: dict[str, str] = {}
        self.session = upstream.PyiCloudSession(self)
        self.session.cookies = MozillaCookieJar(self.cookiejar_path)


@contextmanager
def _response_server(
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
    body: bytes = b"synthetic-binary",
    include_content_type: bool = True,
) -> Iterator[str]:
    response_headers = dict(headers or {})
    if include_content_type:
        response_headers.setdefault("Content-Type", "application/octet-stream")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(status)
            for name, value in response_headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/asset"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def _source(tmp_path: Path, session_data: dict[str, Any]) -> _UpstreamSource:
    session_path = tmp_path / "session.json"
    session_path.write_text(json.dumps(session_data), encoding="utf-8")
    return _UpstreamSource(_Service(session_path, session_data))


def _consume(source: _UpstreamSource, url: str) -> bytes:
    return b"".join(source.fetch(url))


def test_diagnostics_serialization_is_closed_and_omits_none() -> None:
    assert FetchDiagnostics(True).audit_fields() == {
        "stale_rscd_401_cleared": True,
    }
    assert FetchDiagnostics(False, True, None).audit_fields() == {
        "stale_rscd_401_cleared": False,
        "rscd_present_after_request": True,
    }
    assert FetchDiagnostics(False, False, 403).audit_fields() == {
        "stale_rscd_401_cleared": False,
        "rscd_present_after_request": False,
        "http_status": 403,
    }
    assert FetchDiagnostics(False, content_class=ContentClass.JSON).audit_fields() == {
        "stale_rscd_401_cleared": False,
        "content_class": "json",
    }


def test_sources_expose_diagnostics_port_before_and_after_fetch(tmp_path: Path) -> None:
    source = _source(tmp_path, {})
    fake = FakeSource([])

    assert isinstance(source, AssetSource)
    assert isinstance(fake, AssetSource)
    assert source.last_fetch_diagnostics() is None
    assert fake.last_fetch_diagnostics() is None
    assert source.stale_rscd_401_present is False

    list(fake.fetch("https://example.invalid/synthetic"))
    assert fake.last_fetch_diagnostics() == FetchDiagnostics(False)


def test_stale_401_is_cleared_before_successful_binary_fetch(tmp_path: Path) -> None:
    state: dict[str, Any] = {"apple_rscd": "401"}
    source = _source(tmp_path, state)
    assert source.stale_rscd_401_present is True

    with _response_server() as url:
        assert _consume(source, url) == b"synthetic-binary"

    assert state["apple_rscd"] == "401"
    persisted = json.loads((tmp_path / "session.json").read_text(encoding="utf-8"))
    assert persisted["apple_rscd"] == "401"
    assert source.last_fetch_diagnostics() == FetchDiagnostics(
        True,
        rscd_present_after_request=False,
        content_class=ContentClass.BINARY,
    )


def test_response_rscd_replaces_stale_value_in_memory_and_on_disk(
    tmp_path: Path,
) -> None:
    state: dict[str, Any] = {"apple_rscd": "401"}
    source = _source(tmp_path, state)

    with _response_server(headers={"X-Apple-I-Rscd": "200"}) as url:
        assert _consume(source, url) == b"synthetic-binary"

    assert state["apple_rscd"] == "200"
    persisted = json.loads((tmp_path / "session.json").read_text(encoding="utf-8"))
    assert persisted["apple_rscd"] == "200"
    assert source.last_fetch_diagnostics() == FetchDiagnostics(
        True,
        rscd_present_after_request=True,
        content_class=ContentClass.BINARY,
    )


@pytest.mark.parametrize("status", [401, 403, 500])
def test_stale_401_does_not_mask_current_http_failure(
    tmp_path: Path, status: int
) -> None:
    source = _source(tmp_path, {"apple_rscd": "401"})
    exception_type = _import_upstream().PyiCloudAPIResponseException

    with _response_server(status=status) as url:
        with pytest.raises(exception_type):
            source.fetch(url)

    diagnostics = source.last_fetch_diagnostics()
    assert diagnostics == FetchDiagnostics(
        stale_rscd_401_cleared=True,
        rscd_present_after_request=False,
        http_status=status,
        content_class=ContentClass.BINARY,
    )


def test_current_rscd_401_is_not_misreported_as_http_status(tmp_path: Path) -> None:
    source = _source(tmp_path, {"apple_rscd": "401"})
    exception_type = _import_upstream().PyiCloudAPIResponseException

    with _response_server(headers={"X-Apple-I-Rscd": "401"}) as url:
        with pytest.raises(exception_type):
            source.fetch(url)

    diagnostics = source.last_fetch_diagnostics()
    assert diagnostics == FetchDiagnostics(
        stale_rscd_401_cleared=True,
        rscd_present_after_request=True,
        content_class=ContentClass.BINARY,
    )
    assert "http_status" not in diagnostics.audit_fields()


@pytest.mark.parametrize("existing", ["200", "", 401])
def test_non_poison_values_are_left_untouched(tmp_path: Path, existing: object) -> None:
    state: dict[str, Any] = {"apple_rscd": existing}
    source = _source(tmp_path, state)

    with _response_server() as url:
        assert _consume(source, url) == b"synthetic-binary"

    assert state["apple_rscd"] == existing
    assert source.last_fetch_diagnostics() == FetchDiagnostics(
        False,
        rscd_present_after_request=True,
        content_class=ContentClass.BINARY,
    )


def test_json_error_uses_real_http_status_and_content_class(tmp_path: Path) -> None:
    source = _source(tmp_path, {})
    exception_type = _import_upstream().PyiCloudAPIResponseException
    body = json.dumps(
        {
            "hasError": True,
            "service_errors": [{"code": "503", "message": "synthetic failure"}],
        }
    ).encode("ascii")

    with _response_server(
        headers={"Content-Type": "application/json"}, body=body
    ) as url:
        with pytest.raises(exception_type):
            source.fetch(url)

    assert source.last_fetch_diagnostics() == FetchDiagnostics(
        False,
        rscd_present_after_request=False,
        http_status=200,
        content_class=ContentClass.JSON,
    )


def test_service_unavailable_keeps_captured_response_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _source(tmp_path, {})
    throw_on_503 = type(source._service.session).request.__globals__["throw_on_503"]

    def fail_after_response_hook(
        url: str, *, stream: bool, hooks: dict[str, Any]
    ) -> Any:
        response = requests.Response()
        response.status_code = 503
        response.headers["Content-Type"] = "application/json"
        hooks["response"](response)
        throw_on_503(response)

    monkeypatch.setattr(source._service.session, "get", fail_after_response_hook)

    with pytest.raises(Exception) as raised:
        source.fetch("https://example.invalid/synthetic")
    assert type(raised.value).__name__ == "PyiCloudServiceUnavailableException"

    assert source.last_fetch_diagnostics() == FetchDiagnostics(
        False,
        rscd_present_after_request=False,
        http_status=503,
        content_class=ContentClass.JSON,
    )


def test_non_numeric_provider_token_is_not_status_or_audit_content(
    tmp_path: Path,
) -> None:
    marker = "provider-controlled-marker"
    source = _source(tmp_path, {"apple_rscd": "401"})
    exception_type = _import_upstream().PyiCloudAPIResponseException
    body = json.dumps(
        {
            "hasError": True,
            "service_errors": [{"code": marker, "message": marker}],
        }
    ).encode("ascii")

    with _response_server(
        headers={
            "Content-Type": "application/json",
            "X-Apple-I-Rscd": "401",
        },
        body=body,
    ) as url:
        with pytest.raises(exception_type):
            source.fetch(url)

    diagnostics = source.last_fetch_diagnostics()
    assert diagnostics == FetchDiagnostics(
        True,
        rscd_present_after_request=True,
        content_class=ContentClass.JSON,
    )
    fields = diagnostics.audit_fields()
    assert "http_status" not in fields
    assert marker not in json.dumps(fields)


def test_response_without_content_type_is_classified_missing(tmp_path: Path) -> None:
    source = _source(tmp_path, {})

    with _response_server(include_content_type=False) as url:
        assert _consume(source, url) == b"synthetic-binary"
    assert source.last_fetch_diagnostics() == FetchDiagnostics(
        False,
        rscd_present_after_request=False,
        content_class=ContentClass.MISSING,
    )


def test_second_fetch_replaces_first_fetch_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _source(tmp_path, {})

    with _response_server() as url:
        assert _consume(source, url) == b"synthetic-binary"
    assert source.last_fetch_diagnostics() == FetchDiagnostics(
        False,
        rscd_present_after_request=False,
        content_class=ContentClass.BINARY,
    )

    def fail(*args: object, **kwargs: object) -> Any:
        raise requests.ConnectionError("synthetic connection failure")

    monkeypatch.setattr(source._service.session, "get", fail)
    with pytest.raises(requests.ConnectionError):
        source.fetch("https://example.invalid/synthetic")
    assert source.last_fetch_diagnostics() == FetchDiagnostics(False)


def test_requests_http_error_keeps_response_diagnostics(tmp_path: Path) -> None:
    source = _source(tmp_path, {})

    with _response_server(
        status=418,
        headers={"Content-Type": "application/json"},
        body=b"{}",
    ) as url:
        with pytest.raises(requests.HTTPError):
            source.fetch(url)

    assert source.last_fetch_diagnostics() == FetchDiagnostics(
        False,
        rscd_present_after_request=False,
        http_status=418,
        content_class=ContentClass.JSON,
    )


def test_provider_strings_never_enter_audit_fields(tmp_path: Path) -> None:
    marker = "provider-controlled-marker"
    source = _source(tmp_path, {"apple_rscd": "401"})
    exception_type = _import_upstream().PyiCloudAPIResponseException

    with _response_server(
        headers={"X-Apple-I-Rscd": "401", "X-Synthetic-Marker": marker},
        body=marker.encode("ascii"),
    ) as url:
        with pytest.raises(exception_type):
            source.fetch(url)

    fields = source.last_fetch_diagnostics().audit_fields()  # type: ignore[union-attr]
    assert marker not in json.dumps(fields)
    assert {value for value in fields.values() if isinstance(value, str)} == {
        str(ContentClass.BINARY)
    }


def test_crash_before_vendor_write_leaves_disk_state_for_repeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_path = tmp_path / "session.json"
    session_path.write_text(json.dumps({"apple_rscd": "401"}), encoding="utf-8")

    first_service = _Service(session_path, {"apple_rscd": "401"})
    first = _UpstreamSource(first_service)

    def crash(*args: object, **kwargs: object) -> Any:
        raise SystemExit

    monkeypatch.setattr(first_service.session, "get", crash)
    with pytest.raises(SystemExit):
        first.fetch("https://example.invalid/synthetic")

    persisted = json.loads(session_path.read_text(encoding="utf-8"))
    assert persisted == {"apple_rscd": "401"}
    assert first.last_fetch_diagnostics() == FetchDiagnostics(True)

    second_service = _Service(session_path, persisted)
    second = _UpstreamSource(second_service)
    monkeypatch.setattr(second_service.session, "get", crash)
    with pytest.raises(SystemExit):
        second.fetch("https://example.invalid/synthetic")
    assert second.last_fetch_diagnostics() == FetchDiagnostics(True)
