"""The vendored v1.34.0 walk, driven through photoflow's own seam.

Offline and synthetic: `PhotoAlbum.photos_request` is replaced by canned CloudKit
pages, so the real vendored pagination runs and only the HTTP call is absent.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

import pytest

from photoflow.icloud import adapter as adapter_module
from photoflow.icloud.adapter import _UpstreamSource, _import_upstream
from photoflow.icloud.reasons import Reason, reason_for_exception


class _Page:
    def __init__(self, records: list[dict[str, Any]]) -> None:
        self._records = records

    def json(self) -> dict[str, Any]:
        return {"records": self._records}


def _master(name: str) -> dict[str, Any]:
    return {"recordType": "CPLMaster", "recordName": name, "fields": {}}


def _asset(name: str, master: str) -> dict[str, Any]:
    return {
        "recordType": "CPLAsset",
        "recordName": name,
        "fields": {"masterRef": {"value": {"recordName": master}}},
    }


class _Service:
    def __init__(self, pages: list[list[dict[str, Any]]]) -> None:
        _import_upstream()
        upstream_photos = importlib.import_module("pyicloud_ipd.services.photos")
        self.requested_offsets: list[int] = []
        album = upstream_photos.PhotoAlbum({}, None, "https://example.invalid", "All", "l", "o")
        remaining = list(pages)

        def photos_request() -> _Page:
            self.requested_offsets.append(album.offset)
            return _Page(remaining.pop(0) if remaining else [])

        album.photos_request = photos_request  # type: ignore[method-assign]
        self.photos = type("Photos", (), {"all": album})()
        self.session_data: dict[str, str] = {}


def _service(pages: list[list[dict[str, Any]]]) -> _Service:
    return _Service(pages)


def test_assets_sharing_one_master_are_walked_once_and_the_rank_stays_exact() -> None:
    # Photos' "Duplicate": two assets, one master. v1.34.0 yields both.
    service = _service([
        [_master("m1"), _master("m2"), _asset("a1", "m1"), _asset("a2", "m1"), _asset("a3", "m2")],
        [_master("m3"), _asset("a4", "m3")],
    ])
    source = _UpstreamSource(service)

    walked = [(m["recordName"], a["recordName"]) for m, a in source.iter_records()]

    assert walked == [("m1", "a1"), ("m2", "a3"), ("m3", "a4")]
    # The second page starts after the three assets of the first, not the two masters.
    assert service.requested_offsets == [0, 3, 4]
    # A refresh re-queries at the asset's true CloudKit rank.
    assert source._record_offsets == {"m1": 0, "m2": 2, "m3": 3}


def test_a_skipped_asset_does_not_shift_later_ranks() -> None:
    service = _service([
        [_master("m1"), _master("m3"), _asset("a1", "m1"), _asset("a2", "missing"), _asset("a3", "m3")],
    ])
    source = _UpstreamSource(service)

    walked = [m["recordName"] for m, _ in source.iter_records()]

    assert walked == ["m1", "m3"]
    assert source._record_offsets == {"m1": 0, "m3": 2}


def _open(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, password: str | None, exc_name: str) -> Any:
    exc_type = type(exc_name, (Exception,), {})

    class FakeUpstream:
        @staticmethod
        def PyiCloudService(_domain: str, _apple_id: str, provider: Any, **_kw: Any) -> Any:
            provider()
            raise exc_type("refused")

    monkeypatch.setattr(adapter_module, "_import_upstream", lambda: FakeUpstream)
    return adapter_module.open_upstream_source(
        apple_id="someone@example.invalid",
        session_dir=tmp_path,
        password_provider=lambda: password,
        code_prompt=None,
    )


def test_an_expired_session_with_no_password_is_reported_as_no_password(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # v1.34.0 raises its login failure when the provider gives nothing.
    with pytest.raises(adapter_module.NoStoredPasswordAvailable) as caught:
        _open(monkeypatch, tmp_path, None, "PyiCloudFailedLoginException")
    assert reason_for_exception(caught.value) is Reason.AUTH_NO_PASSWORD


def test_a_refused_password_stays_a_failed_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(Exception) as caught:
        _open(monkeypatch, tmp_path, "wrong", "PyiCloudFailedLoginException")
    assert type(caught.value).__name__ == "PyiCloudFailedLoginException"
    assert reason_for_exception(caught.value) is Reason.AUTH_FAILED
