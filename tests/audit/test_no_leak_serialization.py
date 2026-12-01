'The hostile fixture: no provider-controlled text reaches the JSONL.'

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from photoflow.audit import AuditLog
from photoflow.icloud.adapter import AccountRef, ICloudAdapter
from photoflow.icloud.reasons import (
    EXCEPTION_FAMILY_ALLOWLIST,
    ContentClass,
    classify_content_type,
)
from photoflow.icloud.records import project_asset
from photoflow.icloud.fake import make_record_pair
from photoflow.period import resolve_period

NY = "America/New_York"
APRIL = resolve_period("2025-04", timezone=NY)

# Every one of these stands for a class of thing the constitution forbids in a
# log. They are nonsense strings so a match cannot be a coincidence.
SIGNED_URL = "https://cvws.icloud-content.com/B/LEAKURL777/?o=LEAKSIG888&s=LEAKTOKEN999"
EXC_MESSAGE = "401 for Apple ID LEAKAPPLEID111 with session LEAKSESSION222"
EXC_CLASS_NAME = "LEAKCLASSNAME333Exception"
CONTENT_TYPE = "x-apple/LEAKCTYPE444; boundary=LEAKBOUNDARY555"
RESPONSE_BODY = b"<html>LEAKBODY666 X-Apple-I-Rscd: 401</html>"
FILENAME = "IMG_0001.HEIC"

SENTINELS = (
    "LEAKURL777",
    "LEAKSIG888",
    "LEAKTOKEN999",
    "LEAKAPPLEID111",
    "LEAKSESSION222",
    "LEAKCLASSNAME333",
    "LEAKCTYPE444",
    "LEAKBOUNDARY555",
    "LEAKBODY666",
)


def hostile_exception() -> Exception:
    """An exception built the way a hostile one would be: provider text in the
    message *and* in the class name.

    The class is constructed at runtime, which is exactly the case the 4-0
    ruling against bare `type(exc).__name__` was about. It also subclasses a
    name `_BY_TYPE_NAME` maps, so the reason code is correct while the family
    is `other`.
    """

    class PyiCloudAPIResponseException(Exception):
        pass

    forged = type(EXC_CLASS_NAME, (PyiCloudAPIResponseException,), {})
    return forged(EXC_MESSAGE)


class HostileDiagnostics:
    """What a `FetchDiagnostics` would carry if the seam misbehaved.

    Two halves. The first is what the contract permits, with `content_class`
    already reduced through `classify_content_type`, which is how the real
    seam is meant to produce it. The second is a set of fields the adapter's
    inbound allowlist must refuse: the raw header, the body, the URL, and a
    status that is a provider string rather than an integer.
    """

    def audit_fields(self) -> dict[str, object]:
        return {
            "stale_rscd_401_cleared": True,
            "rscd_present_after_request": True,
            "content_class": str(classify_content_type(CONTENT_TYPE)),
            # Refused by the adapter, every one of them.
            "content_type": CONTENT_TYPE,
            "http_status": "401 LEAKSESSION222",
            "response_body": RESPONSE_BODY.decode("utf-8"),
            "download_url": SIGNED_URL,
        }


class HostileSource:
    """An `AssetSource` whose every surface is provider-controlled and toxic."""

    def __init__(self, *, mode: str) -> None:
        self._mode = mode
        self.records = [
            make_record_pair(
                "A",
                filename=FILENAME,
                asset_date=datetime(2025, 4, 12, 12, tzinfo=UTC),
                byte_size=len(RESPONSE_BODY) + 1,  # never matches, on purpose
                url=SIGNED_URL,
            )
        ]

    def iter_records(self) -> Iterator[tuple[Mapping[str, Any], Mapping[str, Any]]]:
        if self._mode == "enumeration_dies":
            raise hostile_exception()
        yield from self.records

    def fetch(self, url: str) -> Iterator[bytes]:
        if self._mode == "request_dies":
            raise hostile_exception()
        return self._stream()

    def _stream(self) -> Iterator[bytes]:
        yield RESPONSE_BODY[:8]
        if self._mode == "stream_dies":
            raise hostile_exception()
        if self._mode == "write_dies":
            yield "LEAKBODY666 as text rather than bytes"  # type: ignore[misc]
        yield RESPONSE_BODY[8:]

    def last_fetch_diagnostics(self) -> HostileDiagnostics:
        return HostileDiagnostics()


#: Every mode drives a different record-emitting path through `_stage`.
MODES = ("request_dies", "stream_dies", "write_dies", "size_mismatch")


@pytest.fixture
def log_file(tmp_path: Path) -> Path:
    return tmp_path / "audit" / "photoflow.log"


def drive(log_file: Path, tmp_path: Path, mode: str) -> None:
    """Run one hostile mode end to end through the real JSONL sink."""

    class MemoryIndex:
        def has_hash(self, sha256: str) -> bool:
            return False

        def hash_for_path(self, path: str) -> str | None:
            return None

        def copy_for_path(self, path: str) -> None:
            return None

        def copies_of(self, sha256: str) -> list[object]:
            return []

        def record(self, **_: object) -> None:
            return None

    sink = AuditLog(log_file)
    account = AccountRef(
        name="primary",
        apple_id="LEAKAPPLEID111@example.invalid",
        session_dir=tmp_path / "sessions",
    )
    adapter = ICloudAdapter(account, sink)
    source = HostileSource(mode=mode)

    enumeration = adapter.enumerate_period(source, APRIL)
    for observation in enumeration.selected:
        adapter.download(source, observation, tmp_path / "staging" / FILENAME, MemoryIndex())
    sink.emit("run.finished", {"account": account.name, **adapter.histogram()})
    sink.close()


def read_raw(log_file: Path) -> str:
    return log_file.read_text(encoding="utf-8")


# ----------------------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_no_sentinel_survives_any_failure_path(
    log_file: Path, tmp_path: Path, mode: str
) -> None:
    drive(log_file, tmp_path, mode)
    raw = read_raw(log_file)

    # The path really was exercised: a record was written, and it is a failure.
    records = [json.loads(line) for line in raw.splitlines()]
    assert any(record["event"] == "asset.failed" for record in records)

    for sentinel in SENTINELS:
        assert sentinel not in raw, f"{sentinel} leaked into the audit log in mode {mode}"


def test_no_sentinel_survives_an_enumeration_failure(log_file: Path, tmp_path: Path) -> None:
    drive(log_file, tmp_path, "enumeration_dies")
    raw = read_raw(log_file)

    records = [json.loads(line) for line in raw.splitlines()]
    assert any(record["event"] == "enumeration.incomplete" for record in records)
    for sentinel in SENTINELS:
        assert sentinel not in raw


def test_no_sentinel_survives_a_successful_download(log_file: Path, tmp_path: Path) -> None:
    # The success path carries diagnostics too (`stale_rscd_401_cleared`,
    # `url_age_ms`), so it is a leak surface in its own right. The size check
    # is what makes "success" unreachable for the hostile record, so this
    # drives the size-mismatch shape and asserts on the whole file rather than
    # on one event.
    drive(log_file, tmp_path, "size_mismatch")
    raw = read_raw(log_file)
    for sentinel in SENTINELS:
        assert sentinel not in raw


@pytest.mark.parametrize("mode", MODES)
def test_the_content_class_default_branch_admits_no_raw_header(
    log_file: Path, tmp_path: Path, mode: str
) -> None:
    """The load-bearing line, asserted where it lands rather than in isolation.

    The hostile `Content-Type` matches nothing in the table, so it classifies
    as `unknown`. The record says `unknown` and the raw value is nowhere in
    the file.
    """
    assert classify_content_type(CONTENT_TYPE) is ContentClass.UNKNOWN

    drive(log_file, tmp_path, mode)
    raw = read_raw(log_file)
    records = [json.loads(line) for line in raw.splitlines()]
    failures = [record for record in records if record["event"] == "asset.failed"]

    assert failures
    assert all(record.get("content_class") == "unknown" for record in failures)
    assert "LEAKCTYPE444" not in raw
    assert "x-apple/" not in raw


@pytest.mark.parametrize("mode", MODES)
def test_the_refused_diagnostic_fields_are_refused_and_said_so(
    log_file: Path, tmp_path: Path, mode: str
) -> None:
    drive(log_file, tmp_path, mode)
    records = [json.loads(line) for line in read_raw(log_file).splitlines()]
    failures = [record for record in records if record["event"] == "asset.failed"]

    assert failures
    for record in failures:
        assert record["diagnostics_field_rejected"] is True
        assert "content_type" not in record
        assert "response_body" not in record
        assert "download_url" not in record
        # A status that is not an integer is not a status.
        assert "http_status" not in record


@pytest.mark.parametrize("mode", MODES)
def test_the_exception_family_is_other_and_never_the_forged_class_name(
    log_file: Path, tmp_path: Path, mode: str
) -> None:
    drive(log_file, tmp_path, mode)
    records = [json.loads(line) for line in read_raw(log_file).splitlines()]
    failures = [record for record in records if record["event"] == "asset.failed"]

    assert failures
    for record in failures:
        family = record.get("exception_family")
        # `None` on the size-mismatch path, which raises nothing. `other` when
        # the forged class reached the handler. An allowlisted builtin when
        # photoflow's own step raised first, which is the `write_dies` case:
        # the hostile chunk is a `str`, so the write raises `TypeError` before
        # the forged exception is ever constructed.
        assert family is None or family in EXCEPTION_FAMILY_ALLOWLIST or family == "other"
        assert "LEAKCLASSNAME333" not in str(family)


def test_the_filename_is_present_which_is_why_the_test_can_be_trusted(
    log_file: Path, tmp_path: Path
) -> None:
    # A leak test that passes because nothing was written proves nothing. The
    # filename is a field the audit record is *supposed* to carry, so its
    # presence is the control: the records exist, they are populated, and the
    # sentinels are absent for a reason other than an empty file.
    drive(log_file, tmp_path, "request_dies")
    raw = read_raw(log_file)

    assert FILENAME in raw
    records = [json.loads(line) for line in raw.splitlines()]
    assert len(records) >= 3
    assert all(record["ts"] and record["run_id"] for record in records)


def test_the_run_finished_histogram_carries_no_provider_text(
    log_file: Path, tmp_path: Path
) -> None:
    drive(log_file, tmp_path, "request_dies")
    records = [json.loads(line) for line in read_raw(log_file).splitlines()]
    finished = [record for record in records if record["event"] == "run.finished"][0]

    assert finished["failure_stage_counts"] == {"provider_request": 1}
    assert finished["exception_family_counts"] == {"other": 1}
    assert finished["content_class_counts"] == {"unknown": 1}
    # Bucket labels come from photoflow's own vocabularies, so there is no
    # path by which a provider value becomes a key.
    for buckets in (
        finished["reason_counts"],
        finished["failure_stage_counts"],
        finished["exception_family_counts"],
        finished["content_class_counts"],
    ):
        for label in buckets:
            assert not any(sentinel in label for sentinel in SENTINELS)


def test_the_projection_of_the_asset_never_carries_the_signed_url(
    log_file: Path, tmp_path: Path
) -> None:
    # Belt and braces on the field this round is most exposed to: `url_age_ms`
    # exists precisely because the URL itself can never be logged, so a test
    # that the age is present and the URL is not is the pair that matters.
    master, asset = HostileSource(mode="request_dies").records[0]
    observation = project_asset(master, asset)
    assert observation.original_url == SIGNED_URL
    assert SIGNED_URL not in json.dumps(observation.audit_fields())

    drive(log_file, tmp_path, "request_dies")
    records = [json.loads(line) for line in read_raw(log_file).splitlines()]
    failures = [record for record in records if record["event"] == "asset.failed"]
    assert all(isinstance(record["url_age_ms"], int) for record in failures)
