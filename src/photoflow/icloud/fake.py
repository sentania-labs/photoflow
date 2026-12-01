"""An offline double for the provider, plus synthetic CloudKit records.

No live iCloud call happens in this repository's test suite. Everything here
is hand-built to the *shape* of Apple's records as read from the pinned tree,
and none of it came from a real account or a real corpus.

It lives under `src/` rather than under `tests/` because it is shared by the
adapter tests and the CLI tests, and because a provider double is part of the
seam's contract: if the fake and the adapter disagree, the fake is the thing
that documents what the adapter believes about Apple's record shape.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import time
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime
from typing import Any

from photoflow.icloud.diagnostics import FetchDiagnostics

__all__ = ["FakeSource", "make_record_pair"]

_SAME_AS_STILL: Any = object()


def make_record_pair(
    asset_id: str,
    *,
    filename: str | None = "IMG_0001.HEIC",
    asset_date: datetime | None = None,
    added_date: datetime | None = None,
    byte_size: int | None = 12,
    item_type: str | None = "public.heic",
    url: str | None = "https://example.invalid/original",
    checksum: str | None = "AAAAsynthetic",
    filename_encoding: str = "ENCRYPTED_BYTES",
    with_video_complement: bool = False,
    complement_url: str | None = "https://example.invalid/complement",
    complement_size: int | None = 4,
    complement_file_type: str | None = "com.apple.quicktime-movie",
    complement_checksum: str | None = _SAME_AS_STILL,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build one `(master, asset)` pair in Apple's record shape.

    Every argument accepts None so a test can build the malformed record it
    needs. That is the point: the interesting cases in Phase 1a are the
    records that are missing something.
    """
    master_fields: dict[str, Any] = {}
    if filename is not None:
        if filename_encoding == "STRING":
            master_fields["filenameEnc"] = {"value": filename, "type": "STRING"}
        else:
            encoded = base64.b64encode(filename.encode("utf-8")).decode("ascii")
            master_fields["filenameEnc"] = {"value": encoded, "type": "ENCRYPTED_BYTES"}
    if item_type is not None:
        master_fields["itemType"] = {"value": item_type, "type": "STRING"}
    if byte_size is not None or url is not None:
        master_fields["resOriginalRes"] = {
            "value": {"size": byte_size, "downloadURL": url, "fileChecksum": checksum},
            "type": "ASSETID",
        }
    if with_video_complement:
        # A distinct URL from the still's on purpose: the sidecar is a second
        # file with second bytes, and a fixture that reused the still's URL
        # would let a download path that fetched one thing twice look correct.
        master_fields["resOriginalVidComplRes"] = {
            "value": {
                "size": complement_size,
                "downloadURL": complement_url,
                "fileChecksum": checksum if complement_checksum is _SAME_AS_STILL else complement_checksum,
            },
            "type": "ASSETID",
        }
        if complement_file_type is not None:
            master_fields["resOriginalVidComplFileType"] = {
                "value": complement_file_type,
                "type": "STRING",
            }

    asset_fields: dict[str, Any] = {}
    if asset_date is not None:
        asset_fields["assetDate"] = {"value": _millis(asset_date), "type": "TIMESTAMP"}
    if added_date is not None:
        asset_fields["addedDate"] = {"value": _millis(added_date), "type": "TIMESTAMP"}

    master = {
        "recordName": asset_id,
        "recordType": "CPLMaster",
        "fields": master_fields,
    }
    asset = {
        "recordName": f"{asset_id}-asset",
        "recordType": "CPLAsset",
        "fields": asset_fields,
    }
    return master, asset


class FakeSource:
    """An `AssetSource` that replays fixed records and serves fixed bytes.

    `fail_after` reproduces the throttling case that matters most: iCloud
    answers for a while and then stops. Upstream raises out of the generator
    on a 503 with no retry (`throw_on_503` in `utils.py`), so a mid-walk failure is the
    realistic shape, not an exotic one.
    """

    def __init__(
        self,
        records: Sequence[tuple[Mapping[str, Any], Mapping[str, Any]]],
        *,
        payloads: Mapping[str, bytes] | None = None,
        fail_after: int | None = None,
        failure: Exception | None = None,
        fetch_failure: Exception | None = None,
        fetch_failure_http_status: int | None = None,
        fetch_failure_urls: Sequence[str] | None = None,
        page_size: int | None = None,
        refresh_records: Mapping[str, tuple[Mapping[str, Any], Mapping[str, Any]]] | None = None,
        partial_listing: bool = False,
        server_count: int | None = None,
        server_count_failure: Exception | None = None,
        indexing_answers: Sequence[Mapping[str, Any]] = (),
        ranks: Sequence[int] | None = None,
        sync_token: str | None = None,
        sync_token_end: str | None = None,
    ) -> None:
        self._records = list(records)
        #: Where each record sits in iCloud's list (CloudKit's `startRank`).
        #: Default: its index. A test gives its own to model a deleted photo
        #: that leaves a hole, or one that closes up.
        self._ranks = list(ranks) if ranks is not None else list(range(len(self._records)))
        #: The library's sync token as the first and the last page showed it.
        self._sync_token = sync_token
        self._sync_token_end = sync_token if sync_token_end is None else sync_token_end
        self.last_position: tuple[str, int, str | None] | None = None
        self._first_rank: int | None = None
        self._last_rank: int | None = None
        #: iCloud's readiness check never passes for this fake's library. It
        #: only matters when the walk opts in (`accept_partial_listing`), as
        #: the real source's check is only skipped when asked.
        self._partial_listing = partial_listing
        self.accept_partial_listing = False
        #: iCloud's own total for the library, the readiness answers it gave, and what the walk did,
        #: so the listing record can be tested without a network.
        self._server_count = server_count
        self._server_count_failure = server_count_failure
        self._indexing_answers = list(indexing_answers)
        self._timing_sink = None
        self._walked = 0
        self._payloads = dict(payloads or {})
        self._fail_after = fail_after
        self._failure = failure or RuntimeError("synthetic provider failure")
        self._fetch_failure = fetch_failure
        self._fetch_failure_http_status = fetch_failure_http_status
        # None means "every fetch on this source fails", the original,
        # still-default behaviour every other test relies on. A concrete set
        # narrows `fetch_failure` to only the URLs named, so a test can make
        # one URL fail and a different (e.g. refreshed) one succeed.
        self._fetch_failure_urls = None if fetch_failure_urls is None else set(fetch_failure_urls)
        #: Records `page_size` at a time are treated as arriving in one
        #: CloudKit page, all at once: `last_page_arrival_ns()` is stamped
        #: once at the start of each page rather than per record, mirroring
        #: `_UpstreamSource`'s real pagination the documented contract. `None` (the
        #: default) means no paging is simulated, so `last_page_arrival_ns()`
        #: stays `None` and callers fall back to their own per-selection
        #: clock read, matching this fake's behaviour before the documented contract.
        self._page_size = page_size
        #: True only when this fake actually simulates paging, so a source
        #: that deliberately reports no page clock is not mistaken for one
        #: whose page clock broke (`ICloudAdapter._mint_ns_for`).
        self.tracks_page_arrival = page_size is not None
        self._page_arrival_ns: int | None = None
        self._record_offsets: dict[str, int] = {}
        self._refresh_records = dict(refresh_records or {})
        #: Every asset id `refresh_record` was called for, in call order. A
        #: test asserts on this to prove a retry happened exactly once.
        self.refresh_calls: list[str] = []
        self._last_fetch_diagnostics: FetchDiagnostics | None = None
        self.fetched: list[str] = []

    def set_timing_sink(self, sink) -> None:
        self._timing_sink = sink

    def listing_facts(self) -> dict[str, Any]:
        facts: dict[str, Any] = {
            "server_count": self._server_count,
            "server_count_asked": True,
            "walked": self._walked,
            "skipped_same_master": 0,
            "skipped_master_missing": 0,
            "pages": 0,
            "last_request": "page",
            "first_rank": self._first_rank,
            "last_rank": self._last_rank,
        }
        if self._server_count_failure is not None:
            facts["server_count_error_family"] = type(self._server_count_failure).__name__
        return facts

    def iter_records(self) -> Iterator[tuple[Mapping[str, Any], Mapping[str, Any]]]:
        if self._timing_sink is not None:
            for answer in self._indexing_answers:
                self._timing_sink("provider.indexing_answer", dict(answer))
            if self._server_count_failure is not None:
                self._timing_sink("provider.library_count", {
                    "ok": False,
                    "error_family": type(self._server_count_failure).__name__,
                    "http_status": None,
                })
            elif self._server_count is not None:
                self._timing_sink("provider.library_count", {"ok": True, "server_count": self._server_count})
        for index, pair in enumerate(self._records):
            self._walked = index
            if self._fail_after is not None and index >= self._fail_after:
                raise self._failure
            if self._page_size and index % self._page_size == 0:
                self._page_arrival_ns = time.monotonic_ns()
            master, asset = pair
            asset_id = master.get("recordName")
            if isinstance(asset_id, str):
                self._record_offsets[asset_id] = index
                record_id = asset.get("recordName")
                rank = self._ranks[index]
                self.last_position = (asset_id, rank, record_id if isinstance(record_id, str) else None)
                self._first_rank = rank if self._first_rank is None else self._first_rank
                self._last_rank = rank
            yield pair
            self._walked = index + 1

    def sync_token_digests(self) -> tuple[str | None, str | None]:
        def digest(token: str | None) -> str | None:
            return None if token is None else hashlib.sha256(token.encode()).hexdigest()[:16]

        return digest(self._sync_token), digest(self._sync_token_end)

    @property
    def listing_may_be_partial(self) -> bool:
        return self._partial_listing and self.accept_partial_listing

    @property
    def indexing_note(self) -> str:
        return "running" if self.listing_may_be_partial else ""

    def last_page_arrival_ns(self) -> int | None:
        return self._page_arrival_ns

    def refresh_record(
        self, asset_id: str
    ) -> tuple[Mapping[str, Any], Mapping[str, Any]] | None:
        self.refresh_calls.append(asset_id)
        replacement = self._refresh_records.get(asset_id)
        if replacement is None:
            return None
        # No page-clock write: a refresh mints one record's URL, not the
        # whole page the walk is still part way through. Mirrors
        # `_UpstreamSource.refresh_record`.
        return replacement

    def transfer_source(self):
        """Isolated diagnostics; synthetic payloads are immutable.

        The fetched list is an offline call recorder shared by the clones.
        No provider session, cookies, page clock or refresh state is mutated.
        """
        transport = copy.copy(self)
        transport._last_fetch_diagnostics = None
        return transport

    def fetch(self, url: str) -> Iterator[bytes]:
        self.fetched.append(url)
        should_fail = self._fetch_failure is not None and (
            self._fetch_failure_urls is None or url in self._fetch_failure_urls
        )
        self._last_fetch_diagnostics = FetchDiagnostics(
            stale_rscd_401_cleared=False,
            http_status=self._fetch_failure_http_status if should_fail else None,
        )
        if should_fail and self._fetch_failure is not None:
            raise self._fetch_failure
        payload = self._payloads.get(url, b"synthetic\x00\x01")
        # Chunked, so the adapter's streaming hash is exercised rather than a
        # single-write shortcut.
        for start in range(0, len(payload), 4):
            yield payload[start : start + 4]

    def last_fetch_diagnostics(self) -> FetchDiagnostics | None:
        return self._last_fetch_diagnostics


def _millis(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)
