'The production half of the documented contract, exercised offline.'

from __future__ import annotations

import json
import sys
from typing import Any

from photoflow.icloud.adapter import _UpstreamSource, _import_upstream
from photoflow.icloud.fake import make_record_pair


def _photo_album_class() -> Any:
    """Reach the real `PhotoAlbum` without importing the vendored tree here.

    The adapter is the single sanctioned importer of `pyicloud_ipd` (enforced
    by `tools/verify_vendor.py`), so this test takes the class off the module
    upstream itself already loaded rather than writing its own vendor import.
    """
    upstream = _import_upstream()
    photos_module = sys.modules[upstream.PhotosService.__module__]

    return photos_module.PhotoAlbum


def _response_records(pairs: list[tuple[dict[str, Any], dict[str, Any]]]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for master, asset in pairs:
        records.append(master)
        linked = dict(asset)
        linked["fields"] = {
            **asset["fields"],
            "masterRef": {"value": {"recordName": master["recordName"]}},
        }
        records.append(linked)
    return records


class _Response:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


class _StubSession:
    """Answers `PhotoAlbum`'s query out of a list, honoring `startRank`."""

    def __init__(self, pairs: list[tuple[dict[str, Any], dict[str, Any]]], page_size: int) -> None:
        self.pairs = pairs
        self.page_size = page_size
        #: Every `startRank` this session was asked for, in call order.
        self.offsets: list[int] = []

    def post(self, url: str, data: str = "", headers: Any = None) -> _Response:
        query = json.loads(data)
        offset = query["query"]["filterBy"][0]["fieldValue"]["value"]
        self.offsets.append(offset)
        window = self.pairs[offset : offset + self.page_size]
        return _Response({"records": _response_records(window)})


class _Photos:
    def __init__(self, session: _StubSession, page_size: int) -> None:
        self._session = session
        self._page_size = page_size

    @property
    def all(self) -> Any:
        # A fresh album per access, exactly like the vendored
        # `PhotosService.all` property (services/photos.py:368).
        return _photo_album_class()(
            {},
            self._session,
            "https://photos.example.invalid",
            "",
            "CPLAssetAndMasterByAssetDateWithoutHiddenOrDeleted",
            "CPLAssetByAssetDateWithoutHiddenOrDeleted",
            page_size=self._page_size,
        )


class _Service:
    def __init__(self, pairs: list[tuple[dict[str, Any], dict[str, Any]]], page_size: int) -> None:
        self.session_data: dict[str, Any] = {}
        self.stub_session = _StubSession(pairs, page_size)
        self.photos = _Photos(self.stub_session, page_size)


def _pairs(count: int) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    return [
        make_record_pair(f"asset-{i}", url=f"https://example.invalid/{i}") for i in range(count)
    ]


def test_every_record_is_ranked_by_its_position_in_the_walk() -> None:
    # An off-by-one here would send `refresh_record` to a neighbour's rank,
    # which the id check would then refuse: a systematically dead retry path
    # that looks, from the outside, exactly like "links never expire".
    pairs = _pairs(5)
    source = _UpstreamSource(_Service(pairs, page_size=2))

    walked = [master["recordName"] for master, _asset in source.iter_records()]

    assert walked == [f"asset-{i}" for i in range(5)]
    assert source._record_offsets == {f"asset-{i}": i for i in range(5)}


def test_the_page_clock_stamps_once_per_response_not_once_per_asset() -> None:
    # The whole point of the documented contract: every URL in a page is minted when
    # that page's response lands, so page-mates must share one arrival.
    pairs = _pairs(5)
    service = _Service(pairs, page_size=2)
    source = _UpstreamSource(service)

    stamps: list[int | None] = []
    for _master, _asset in source.iter_records():
        stamps.append(source.last_page_arrival_ns())

    assert source.page_clock_unavailable_cause is None
    assert all(stamp is not None for stamp in stamps)
    # Pages of 2: (0,1), (2,3), (4). Page-mates share a stamp, pages differ.
    assert stamps[0] == stamps[1]
    assert stamps[2] == stamps[3]
    assert stamps[0] < stamps[2] < stamps[4]
    # And every asset arrived stamped, including the first: the wrap stamps
    # on the response, before the page's first record is yielded.
    assert service.stub_session.offsets[0] == 0


def test_a_refresh_re_issues_the_walks_query_at_the_assets_own_rank() -> None:
    pairs = _pairs(5)
    service = _Service(pairs, page_size=2)
    source = _UpstreamSource(service)
    list(source.iter_records())
    walk_offsets = list(service.stub_session.offsets)

    fresh = source.refresh_record("asset-3")

    assert fresh is not None
    master, asset = fresh
    assert master["recordName"] == "asset-3"
    assert asset["fields"]["masterRef"]["value"]["recordName"] == "asset-3"
    # One further query, anchored at that asset's rank and no other.
    assert service.stub_session.offsets == [*walk_offsets, 3]


def test_a_refresh_leaves_the_suspended_walks_page_clock_alone() -> None:
    # The refresh mints one record's URL. The rest of the page the walk is
    # part way through was minted when that page arrived, and stamping the
    # refresh here would understate their age.
    pairs = _pairs(4)
    source = _UpstreamSource(_Service(pairs, page_size=2))
    list(source.iter_records())
    before = source.last_page_arrival_ns()

    source.refresh_record("asset-1")

    assert source.last_page_arrival_ns() == before


def test_a_refresh_refuses_when_that_rank_now_holds_a_different_asset() -> None:
    # The library changed between the walk and the retry. Trusting the record
    # at that rank would download some other asset's bytes into this asset's
    # destination.
    pairs = _pairs(4)
    service = _Service(pairs, page_size=2)
    source = _UpstreamSource(service)
    list(source.iter_records())
    service.stub_session.pairs.insert(0, make_record_pair("asset-new"))

    assert source.refresh_record("asset-2") is None


def test_a_refresh_refuses_an_asset_the_walk_never_ranked() -> None:
    service = _Service(_pairs(2), page_size=2)
    source = _UpstreamSource(service)
    list(source.iter_records())
    queries_after_walk = len(service.stub_session.offsets)

    assert source.refresh_record("asset-never-seen") is None
    # No rank, no query: nothing is guessed at.
    assert len(service.stub_session.offsets) == queries_after_walk


def test_an_album_with_no_photos_request_records_why_the_page_clock_is_off() -> None:
    # A vendored bump that renames or removes `photos_request` must degrade
    # to the per-selection stamp with a reason, not silently.
    class _NoRequestAlbum:
        def __iter__(self) -> Any:
            return iter(())

    class _NoRequestPhotos:
        all = _NoRequestAlbum()

    service = _Service([], page_size=2)
    service.photos = _NoRequestPhotos()  # type: ignore[assignment]
    source = _UpstreamSource(service)

    assert list(source.iter_records()) == []
    assert source.page_clock_unavailable_cause == "no_photos_request"
    assert source.last_page_arrival_ns() is None


def test_an_album_that_refuses_the_wrap_records_why_the_page_clock_is_off() -> None:
    class _SlottedAlbum:
        __slots__ = ()

        def photos_request(self) -> Any:  # pragma: no cover - never called
            raise AssertionError("not reached")

        def __iter__(self) -> Any:
            return iter(())

    class _SlottedPhotos:
        all = _SlottedAlbum()

    service = _Service([], page_size=2)
    service.photos = _SlottedPhotos()  # type: ignore[assignment]
    source = _UpstreamSource(service)

    assert list(source.iter_records()) == []
    assert source.page_clock_unavailable_cause == "photos_request_not_assignable"
    assert source.last_page_arrival_ns() is None


def test_the_upstream_source_declares_that_it_tracks_pages() -> None:
    # `_mint_ns_for` uses this to tell "no page clock by design" (the offline
    # fake) apart from "page clock broke" (this source, degraded).
    assert _UpstreamSource.tracks_page_arrival is True


def test_page_request_timings_cover_enumeration_and_refresh_without_changing_clock() -> None:
    source = _UpstreamSource(_Service(_pairs(3), page_size=2))
    events = []
    # The listing record's own events (count, readiness answers) share this sink; only pages are timed here.
    source.set_timing_sink(
        lambda event, fields: events.append((event, fields)) if event == "provider.page" else None
    )
    list(source.iter_records())
    arrival = source.last_page_arrival_ns()
    source.refresh_record('asset-0')
    assert source.last_page_arrival_ns() == arrival
    assert len(events) >= 3
    assert events[-1][1]['request_kind'] == 'refresh'
    assert all(e == 'provider.page' and f['page_request_ms'] >= 0 for e, f in events)
    assert all(f['request_kind'] == 'enumeration' for e, f in events[:-1])
