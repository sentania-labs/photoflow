'The diagnosability fields on download records the documented contract, D3).'

from __future__ import annotations

from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from photoflow.icloud.adapter import AccountRef, ICloudAdapter
from photoflow.icloud.fake import FakeSource, make_record_pair
from photoflow.icloud.reasons import ContentClass, Reason
from photoflow.icloud.records import project_asset
from photoflow.period import resolve_period

NY = "America/New_York"
APRIL = resolve_period("2025-04", timezone=NY)
URL = "https://example.invalid/original"


def in_april(day: int = 12) -> datetime:
    return datetime(2025, 4, day, 12, tzinfo=UTC)


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def emit(self, event: str, fields: Mapping[str, object]) -> None:
        self.events.append((event, dict(fields)))

    def of(self, event: str) -> list[dict[str, object]]:
        return [fields for name, fields in self.events if name == event]

    def only(self, event: str) -> dict[str, object]:
        records = self.of(event)
        assert len(records) == 1, f"expected one {event}, got {len(records)}"
        return records[0]


class MemoryCopy:
    def __init__(self, account: str, asset_id: str, role: str, path: str, sha256: str) -> None:
        self.account, self.asset_id, self.role, self.path, self.sha256 = (
            account, asset_id, role, path, sha256,
        )


class MemoryIndex:
    """A stand-in for the catalog: one record per physical file, by source."""

    def __init__(self) -> None:
        self.copies: list[MemoryCopy] = []

    @property
    def by_hash(self) -> dict[str, str]:
        """Hash to the *first* recorded path, oldest wins."""
        seen: dict[str, str] = {}
        for copy in self.copies:
            seen.setdefault(copy.sha256, copy.path)
        return seen

    @property
    def by_path(self) -> dict[str, str]:
        return {copy.path: copy.sha256 for copy in self.copies}

    def has_hash(self, sha256: str) -> bool:
        return any(copy.sha256 == sha256 for copy in self.copies)

    def hash_for_path(self, path: str) -> str | None:
        return self.by_path.get(path)

    def copy_for_path(self, path: str) -> MemoryCopy | None:
        return next((copy for copy in self.copies if copy.path == path), None)

    def copies_of(self, sha256: str) -> list[MemoryCopy]:
        return [copy for copy in self.copies if copy.sha256 == sha256]

    def forget_path(self, path: str) -> None:
        self.copies = [copy for copy in self.copies if copy.path != path]

    def record(
        self,
        *,
        sha256: str,
        path: str,
        account: str,
        asset_id: str,
        byte_size: int,
        role: str = "original",
        version: str | None = None,
    ) -> None:
        existing = next(
            (c for c in self.copies if (c.account, c.asset_id, c.sha256) == (account, asset_id, sha256)),
            None,
        )
        owner = next((c for c in self.copies if c.path == path), None)
        if existing is not None:
            if owner is not None and owner is not existing:
                raise RuntimeError(f"another recorded file already owns {path}")
            existing.path, existing.role = path, role
        elif owner is not None:
            if (owner.account, owner.asset_id, owner.role) != (account, asset_id, role):
                raise RuntimeError(f"another recorded file already owns {path}")
            owner.sha256 = sha256
        else:
            self.copies.append(MemoryCopy(account, asset_id, role, path, sha256))


class StubDiagnostics:
    """Stands in for review's `FetchDiagnostics` (slice S1).

    The contract this builds to: a frozen value with an `audit_fields()`
    returning closed-vocabulary fields and omitting anything that is None. The
    real one is authored in `icloud/diagnostics.py`, which this slice does not
    own, so the seam is exercised through the shape rather than the class.
    """

    def __init__(self, fields: Mapping[str, object]) -> None:
        self._fields = dict(fields)

    def audit_fields(self) -> dict[str, object]:
        return dict(self._fields)


class StubSource:
    """A minimal `AssetSource` with per-fetch behaviour a test can dictate."""

    def __init__(
        self,
        *,
        chunks: list[object] | None = None,
        raise_on_call: Exception | None = None,
        raise_after: int | None = None,
        failure: Exception | None = None,
        diagnostics: object | None = None,
        generator: bool = True,
    ) -> None:
        self._chunks = chunks if chunks is not None else [b"synthet", b"ic\x00\x01"]
        self._raise_on_call = raise_on_call
        self._raise_after = raise_after
        self._failure = failure or RuntimeError("synthetic stream failure")
        self._diagnostics = diagnostics
        self._generator = generator

    def iter_records(self) -> Iterator[tuple[Mapping[str, Any], Mapping[str, Any]]]:
        return iter(())

    def fetch(self, url: str) -> Iterator[bytes]:
        if self._raise_on_call is not None and not self._generator:
            # An eager source, which is what `_UpstreamSource` is: it issues
            # the request inside `fetch` and returns an iterator afterwards.
            raise self._raise_on_call
        return self._stream()

    def _stream(self) -> Iterator[bytes]:
        if self._raise_on_call is not None:
            raise self._raise_on_call
        for index, chunk in enumerate(self._chunks):
            if self._raise_after is not None and index >= self._raise_after:
                raise self._failure
            yield chunk  # type: ignore[misc]

    def last_fetch_diagnostics(self) -> object | None:
        return self._diagnostics


class MethodlessSource:
    """An `AssetSource` that does not implement `last_fetch_diagnostics` at all.

    Deliberately hand-built and deliberately minimal. Every other source in
    this repository implements the seam method, so the "a source without it"
    case has no natural fixture, and borrowing one that happens to lack the
    method today makes the test hostage to that source growing it tomorrow.
    This class cannot grow it: adding the method here would be visibly
    defeating the only thing it exists to check.
    """

    def __init__(self, *, payload: bytes) -> None:
        self._payload = payload

    def iter_records(self) -> Iterator[tuple[Mapping[str, Any], Mapping[str, Any]]]:
        return iter(())

    def fetch(self, url: str) -> Iterator[bytes]:
        return iter([self._payload])


@pytest.fixture
def sink() -> RecordingSink:
    return RecordingSink()


@pytest.fixture
def adapter(sink: RecordingSink, tmp_path: Path) -> ICloudAdapter:
    account = AccountRef(
        name="primary",
        apple_id="someone@example.invalid",
        session_dir=tmp_path / "sessions" / "primary",
    )
    return ICloudAdapter(account, sink)


@pytest.fixture
def observation():
    master, asset = make_record_pair("A", asset_date=in_april(), byte_size=11, url=URL)
    return project_asset(master, asset)


# ----------------------------------------------------------------------
# failure_stage
# ----------------------------------------------------------------------


def test_a_local_open_failure_is_partial_open_not_a_provider_failure(
    adapter: ICloudAdapter, sink: RecordingSink, observation, tmp_path: Path, monkeypatch
) -> None:
    # The case that used to be indistinguishable from a dead CDN: the open
    # of the `.partial` itself fails (a full disk, a folder that stopped
    # being writable). Forced through `Path.open` so it fails the same way
    # on every platform photoflow targets.
    destination = tmp_path / "staging" / "IMG.HEIC"
    destination.parent.mkdir(parents=True)
    real_open = Path.open

    def refuse_partial(self: Path, *args, **kwargs):
        if self.name.endswith(".partial"):
            raise PermissionError("no room at the inn")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", refuse_partial)
    outcome = adapter.download(StubSource(), observation, destination, MemoryIndex())

    assert not outcome.ok
    record = sink.only("asset.failed")
    assert record["failure_stage"] == "partial_open"
    assert list(destination.parent.iterdir()) == []


def test_something_already_at_the_partial_name_is_never_opened_for_writing(
    adapter: ICloudAdapter, observation, tmp_path: Path
) -> None:
    # A folder at `<name>.partial`, then a file there: neither is opened,
    # truncated, or removed. The stream takes the next free sibling name and
    # the download lands beside whatever was there.
    destination = tmp_path / "staging" / "IMG.HEIC"
    destination.parent.mkdir(parents=True)
    (destination.parent / "IMG.HEIC.partial").mkdir()
    (destination.parent / "IMG.HEIC.2.partial").write_bytes(b"someone else's bytes")

    outcome = adapter.download(StubSource(), observation, destination, MemoryIndex())

    assert outcome.ok and destination.exists()
    assert (destination.parent / "IMG.HEIC.partial").is_dir()
    assert (destination.parent / "IMG.HEIC.2.partial").read_bytes() == b"someone else's bytes"
    assert sorted(p.name for p in destination.parent.iterdir()) == [
        "IMG.HEIC", "IMG.HEIC.2.partial", "IMG.HEIC.partial",
    ]


def test_an_eager_fetch_that_raises_is_provider_request(
    adapter: ICloudAdapter, sink: RecordingSink, observation, tmp_path: Path
) -> None:
    class PyiCloudAPIResponseException(Exception):
        pass

    source = StubSource(
        raise_on_call=PyiCloudAPIResponseException("401"), generator=False
    )
    outcome = adapter.download(source, observation, tmp_path / "IMG.HEIC", MemoryIndex())

    assert outcome.reason is Reason.PROVIDER_RESPONSE_INVALID
    record = sink.only("asset.failed")
    assert record["failure_stage"] == "provider_request"
    assert record["exception_family"] == "PyiCloudAPIResponseException"


def test_a_generator_that_dies_on_its_first_chunk_is_still_provider_request(
    adapter: ICloudAdapter, sink: RecordingSink, observation, tmp_path: Path
) -> None:
    # A lazy source does no network work until the first `next`, so the first
    # chunk belongs to the request. Calling it a stream failure would report
    # bytes flowing when none ever did.
    source = StubSource(raise_on_call=ConnectionError("refused"), generator=True)
    adapter.download(source, observation, tmp_path / "IMG.HEIC", MemoryIndex())

    record = sink.only("asset.failed")
    assert record["failure_stage"] == "provider_request"
    assert record["exception_family"] == "ConnectionError"


def test_a_stream_that_dies_after_a_chunk_is_provider_stream(
    adapter: ICloudAdapter, sink: RecordingSink, observation, tmp_path: Path
) -> None:
    source = StubSource(chunks=[b"abcd", b"efgh"], raise_after=1)
    adapter.download(source, observation, tmp_path / "IMG.HEIC", MemoryIndex())

    record = sink.only("asset.failed")
    assert record["failure_stage"] == "provider_stream"


def test_a_write_that_fails_is_local_write(
    adapter: ICloudAdapter, sink: RecordingSink, observation, tmp_path: Path
) -> None:
    # A chunk that is not writable bytes. The reason code still says the
    # response was invalid, because it was; the stage says where photoflow was
    # standing when it found out, which is the distinction the field exists
    # for.
    source = StubSource(chunks=["not bytes"])
    outcome = adapter.download(source, observation, tmp_path / "IMG.HEIC", MemoryIndex())

    assert outcome.reason is Reason.PROVIDER_RESPONSE_INVALID
    record = sink.only("asset.failed")
    assert record["failure_stage"] == "local_write"


def test_a_size_mismatch_is_content_verify(
    adapter: ICloudAdapter, sink: RecordingSink, observation, tmp_path: Path
) -> None:
    source = StubSource(chunks=[b"short"])
    outcome = adapter.download(source, observation, tmp_path / "IMG.HEIC", MemoryIndex())

    assert outcome.reason is Reason.SIZE_MISMATCH
    record = sink.only("asset.failed")
    assert record["failure_stage"] == "content_verify"


def test_a_partial_is_never_left_behind_by_any_stage(
    adapter: ICloudAdapter, observation, tmp_path: Path
) -> None:
    destination = tmp_path / "IMG.HEIC"
    for source in (
        StubSource(raise_on_call=ConnectionError("x")),
        StubSource(chunks=[b"abcd", b"efgh"], raise_after=1),
        StubSource(chunks=["not bytes"]),
        StubSource(chunks=[b"short"]),
    ):
        adapter.download(source, observation, destination, MemoryIndex())
        assert not destination.with_name("IMG.HEIC.partial").exists()
        assert not destination.exists()


def test_a_successful_download_carries_no_failure_stage(
    adapter: ICloudAdapter, sink: RecordingSink, observation, tmp_path: Path
) -> None:
    adapter.download(StubSource(), observation, tmp_path / "IMG.HEIC", MemoryIndex())

    record = sink.only("asset.downloaded")
    assert "failure_stage" not in record
    assert "exception_family" not in record


# ----------------------------------------------------------------------
# url_age_ms
# ----------------------------------------------------------------------


def test_url_age_ms_is_reported_for_a_url_this_run_minted(
    adapter: ICloudAdapter, sink: RecordingSink, tmp_path: Path
) -> None:
    source = FakeSource(
        [make_record_pair("A", asset_date=in_april(), byte_size=11, url=URL)],
        payloads={URL: b"synthetic\x00\x01"},
    )
    enumeration = adapter.enumerate_period(source, APRIL)
    assert len(enumeration.selected) == 1

    adapter.download(source, enumeration.selected[0], tmp_path / "IMG.HEIC", MemoryIndex())

    record = sink.only("asset.downloaded")
    age = record["url_age_ms"]
    assert isinstance(age, int) and not isinstance(age, bool)
    assert age >= 0


def test_url_age_ms_is_reported_on_the_failure_path_too(
    adapter: ICloudAdapter, sink: RecordingSink, tmp_path: Path
) -> None:
    # The path that matters for mechanism M2. A run where every download fails
    # is exactly the run whose URL ages nobody can see today.
    records = [make_record_pair("A", asset_date=in_april(), byte_size=11, url=URL)]
    enumeration = adapter.enumerate_period(FakeSource(records), APRIL)

    failing = StubSource(raise_on_call=ConnectionError("x"))
    adapter.download(failing, enumeration.selected[0], tmp_path / "IMG.HEIC", MemoryIndex())

    record = sink.only("asset.failed")
    assert isinstance(record["url_age_ms"], int)


def test_url_age_ms_is_absent_when_this_adapter_did_not_mint_the_url(
    adapter: ICloudAdapter, sink: RecordingSink, observation, tmp_path: Path
) -> None:
    # Downloading an observation from somewhere other than this adapter's own
    # walk. An age measured against a mint that never happened would be a
    # fabricated number, so there is none.
    adapter.download(StubSource(), observation, tmp_path / "IMG.HEIC", MemoryIndex())

    assert "url_age_ms" not in sink.only("asset.downloaded")


def test_the_live_photo_complement_reports_an_age_as_well(
    adapter: ICloudAdapter, sink: RecordingSink, tmp_path: Path
) -> None:
    complement_url = "https://example.invalid/complement"
    pair = make_record_pair(
        "A",
        asset_date=in_april(),
        byte_size=11,
        url=URL,
        with_video_complement=True,
        complement_url=complement_url,
        complement_size=4,
    )
    source = FakeSource(
        [pair], payloads={URL: b"synthetic\x00\x01", complement_url: b"mov!"}
    )
    enumeration = adapter.enumerate_period(source, APRIL)
    adapter.download(source, enumeration.selected[0], tmp_path / "IMG.HEIC", MemoryIndex())

    downloaded = sink.of("complement.downloaded")
    assert len(downloaded) == 1
    assert isinstance(downloaded[0]["url_age_ms"], int)


# ----------------------------------------------------------------------
# The seam contract: last_fetch_diagnostics
# ----------------------------------------------------------------------


def test_seam_diagnostics_are_merged_into_the_record(
    adapter: ICloudAdapter, sink: RecordingSink, observation, tmp_path: Path
) -> None:
    source = StubSource(
        raise_on_call=ConnectionError("x"),
        diagnostics=StubDiagnostics(
            {
                "stale_rscd_401_cleared": True,
                "rscd_present_after_request": False,
                "http_status": 403,
                "content_class": str(ContentClass.JSON),
            }
        ),
    )
    adapter.download(source, observation, tmp_path / "IMG.HEIC", MemoryIndex())

    record = sink.only("asset.failed")
    assert record["stale_rscd_401_cleared"] is True
    assert record["rscd_present_after_request"] is False
    assert record["http_status"] == 403
    assert record["content_class"] == "json"
    assert "diagnostics_field_rejected" not in record


def test_a_source_without_the_method_is_fine_and_adds_nothing(
    adapter: ICloudAdapter, sink: RecordingSink, observation, tmp_path: Path
) -> None:
    # the documented contract, D7. This used to use `FakeSource` on the premise that it
    # predates the contract. The S1 dispatch required `last_fetch_diagnostics`
    # on `fake.py`, so that premise stopped being true at integration and the
    # test was asserting against its own fixture rather than against the
    # product. `MethodlessSource` restores what the test is for: a source that
    # genuinely does not implement the method still works, and contributes no
    # fields. Diagnostics are an aid to reading the log; no outcome depends on
    # them, and every source a future phase writes gets that guarantee.
    source = MethodlessSource(payload=b"synthetic\x00\x01")
    outcome = adapter.download(source, observation, tmp_path / "IMG.HEIC", MemoryIndex())

    assert outcome.ok
    record = sink.only("asset.downloaded")
    assert "stale_rscd_401_cleared" not in record
    assert "diagnostics_field_rejected" not in record


def test_a_source_that_has_not_fetched_yet_returns_none_and_adds_nothing(
    adapter: ICloudAdapter, sink: RecordingSink, observation, tmp_path: Path
) -> None:
    source = StubSource(diagnostics=None)
    adapter.download(source, observation, tmp_path / "IMG.HEIC", MemoryIndex())

    record = sink.only("asset.downloaded")
    assert "stale_rscd_401_cleared" not in record


@pytest.mark.parametrize(
    "offered",
    [
        {"response_body": "hunter2"},
        {"http_status": "401 Unauthorized for token abc123"},
        {"http_status": True},
        {"content_class": "x-apple-thing/hunter2"},
        {"stale_rscd_401_cleared": "yes"},
        {"url": "https://cvws.invalid/sig?k=SECRET"},
    ],
)
def test_a_field_the_adapter_does_not_model_is_dropped_and_reported(
    adapter: ICloudAdapter,
    sink: RecordingSink,
    observation,
    tmp_path: Path,
    offered: dict[str, object],
) -> None:
    # The seam allowlists on the way out and the adapter allowlists on the way
    # in. Two constructions rather than one, because `diagnostics.py` is built
    # at the only place in photoflow that holds raw provider material, and a
    # field added there later reaches this sink without anyone re-reading
    # `audit.py`.
    source = StubSource(diagnostics=StubDiagnostics(offered))
    adapter.download(source, observation, tmp_path / "IMG.HEIC", MemoryIndex())

    record = sink.only("asset.downloaded")
    assert record["diagnostics_field_rejected"] is True
    for name, value in offered.items():
        assert record.get(name) != value
    serialized = repr(record)
    assert "hunter2" not in serialized
    assert "abc123" not in serialized
    assert "SECRET" not in serialized


def test_diagnostics_that_blow_up_do_not_break_a_download(
    adapter: ICloudAdapter, sink: RecordingSink, observation, tmp_path: Path
) -> None:
    class Exploding:
        def audit_fields(self) -> dict[str, object]:
            raise RuntimeError("diagnostics are broken")

    source = StubSource(diagnostics=Exploding())
    outcome = adapter.download(source, observation, tmp_path / "IMG.HEIC", MemoryIndex())

    assert outcome.ok
    assert "diagnostics_field_rejected" not in sink.only("asset.downloaded")


# ----------------------------------------------------------------------
# The histogram
# ----------------------------------------------------------------------


def test_the_histogram_counts_every_closed_vocabulary_field(
    adapter: ICloudAdapter, sink: RecordingSink, tmp_path: Path
) -> None:
    records = [
        make_record_pair("A", asset_date=in_april(1), byte_size=11, url=URL),
        make_record_pair("B", asset_date=in_april(2), byte_size=11, url=URL),
    ]
    enumeration = adapter.enumerate_period(FakeSource(records), APRIL)
    for index, observation in enumerate(enumeration.selected):
        adapter.download(
            StubSource(raise_on_call=ConnectionError("x")),
            observation,
            tmp_path / f"IMG{index}.HEIC",
            MemoryIndex(),
        )

    histogram = adapter.histogram()
    assert histogram["reason_counts"]["provider_connection_error"] == 2
    assert histogram["failure_stage_counts"]["provider_request"] == 2
    assert histogram["exception_family_counts"]["ConnectionError"] == 2
    # The shape of issue #5 in one line: every failure at one stage, in one
    # family, under one reason.
    assert sum(histogram["failure_stage_counts"].values()) == 2


def test_the_histogram_is_a_copy_and_cannot_be_mutated_from_outside(
    adapter: ICloudAdapter, observation, tmp_path: Path
) -> None:
    adapter.download(StubSource(), observation, tmp_path / "IMG.HEIC", MemoryIndex())
    snapshot = adapter.histogram()
    snapshot["reason_counts"]["selected"] = 999

    assert adapter.histogram()["reason_counts"]["selected"] == 1


def test_an_adapter_that_did_nothing_has_an_empty_histogram(
    adapter: ICloudAdapter,
) -> None:
    assert adapter.histogram() == {}
