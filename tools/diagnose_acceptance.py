#!/usr/bin/env python3
"""Acceptance gate: a diagnose run must produce an answerable artifact.

This is not a boundary test and does not pretend to be one. It drives
`run_diagnose` against a controlled authenticated source through the existing
`open_upstream_source` seam, then reads the artifact as a diagnostic consumer
would.

File existence is not the bar. The prior Windows build could not run the
diagnostic, and the next-worst outcome is a small file carrying only an
`auth.failed` record. That looks like success and answers nothing, so this
check rejects an authentication-only artifact explicitly by name.

What it certifies, against a source that authenticates and serves bytes:

1. The run authenticates and gets past the dispatch block that carried the
   round-4 crash.
2. `run.started` carries `stale_rscd_401_present`, which is the table's third
   column.
3. The **immediate** fetch produced a `diagnose.first.*` record, which is the
   diagnostic result.
4. The **deferred** re-fetch produced a `diagnose.second.*` record carrying
   `url_age_ms`, which bounds the signed URL expiry window.
5. The run reached `run.finished`.

Reaching only 1 and 2 is the authentication-only outcome and fails here.

Run it directly (`python tools/diagnose_acceptance.py`) or import `check()`.
It writes nothing outside a temporary directory it removes, touches no
network, and uses no real account state: the source is `FakeSource`, whose
records are synthetic by construction.
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "src") not in sys.path:  # running from a checkout, not an install
    sys.path.insert(0, str(REPO_ROOT / "src"))

from photoflow.cli import Config, PeriodConfig  # noqa: E402
from photoflow.diagnose import run_diagnose  # noqa: E402
from photoflow.icloud import adapter as adapter_module  # noqa: E402
from photoflow.icloud.adapter import AccountRef  # noqa: E402
from photoflow.icloud.fake import FakeSource, make_record_pair  # noqa: E402

#: In `PERIOD`, so the walk selects them. Two of them, so "the first asset"
#: is a real choice rather than the only one there was.
FIRST_URL = "https://example.invalid/acceptance-first"
SECOND_URL = "https://example.invalid/acceptance-second"
PAYLOAD = b"synthetic-01"
PERIOD = "2024-04"


def _controlled_source() -> FakeSource:
    """An authenticated source that answers, which is the controlled part.

    Everything here is hand-built to the shape of Apple's records by
    `make_record_pair`. No real account, no real corpus, no credential.
    """
    first = make_record_pair(
        "12345678-ABCD",
        asset_date=datetime(2024, 4, 15, tzinfo=UTC),
        url=FIRST_URL,
        byte_size=len(PAYLOAD),
    )
    second = make_record_pair(
        "23456789-BCDE",
        asset_date=datetime(2024, 4, 16, tzinfo=UTC),
        url=SECOND_URL,
        byte_size=len(PAYLOAD),
    )
    source = FakeSource(
        [first, second],
        payloads={FIRST_URL: PAYLOAD, SECOND_URL: PAYLOAD},
    )
    # The table's third column has to arrive as a real boolean read off the
    # source, not as a default nobody set.
    source.stale_rscd_401_present = False
    return source


def _config(root: Path) -> Config:
    return Config(
        accounts=(
            AccountRef(
                name="acceptance",
                apple_id="someone@example.invalid",
                session_dir=root / "sessions" / "acceptance",
            ),
        ),
        period=PeriodConfig(
            timezone="UTC",
            book_year_start_month=4,
            book_year_start_day=1,
            default=PERIOD,
        ),
        staging_root=root / "staging",
        catalog_path=root / "catalog.sqlite",
        audit_log_dir=root / "logs",
    )


def check() -> list[str]:
    """Run the diagnostic against a controlled source. Returns failure lines.

    An empty list is a pass. Every failure is phrased as what the section 5.3
    table would be missing, because that is the consequence a reader needs,
    not the assertion that produced it.
    """
    failures: list[str] = []
    original_opener = adapter_module.open_upstream_source
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        out_path = root / "diagnose.jsonl"

        def open_controlled(**_: object) -> FakeSource:
            return _controlled_source()

        adapter_module.open_upstream_source = open_controlled  # type: ignore[assignment]
        try:
            report = run_diagnose(
                _config(root),
                account_name="acceptance",
                out_path=out_path,
                stream=io.StringIO(),
                interactive=False,
            )
        finally:
            adapter_module.open_upstream_source = original_opener  # type: ignore[assignment]

        if not out_path.is_file():
            return ["no diagnose.jsonl was written at all"]

        records = [
            json.loads(line)
            for line in out_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    events = [str(record.get("event", "")) for record in records]

    # `diagnose.stream_state` is emitted before authentication, so it is
    # present on an authentication-only artifact and says nothing about how
    # far the run reached. Counting it as content would defeat the check below.
    # `run.blocked` is discounted on the same ground: it means the run never
    # reached the Apple content path, so `auth.*` plus `run.blocked` is still
    # the authentication-only case.
    PREAMBLE_EVENTS = ("diagnose.stream_state", "run.blocked")
    reach = [event for event in events if event not in PREAMBLE_EVENTS]

    # A file whose only content is the authentication attempt is the failure
    # that looks like a success, so check it first.
    if reach and all(event.startswith("auth.") for event in reach):
        failures.append(
            "authentication-only artifact: the run produced "
            f"{events} and nothing else, leaving no diagnostic result."
        )
        return failures

    started = [record for record in records if record.get("event") == "run.started"]
    if not started:
        failures.append("no run.started record, so the run never got past authentication")
    elif not isinstance(started[0].get("stale_rscd_401_present"), bool):
        failures.append(
            "run.started carries no boolean stale_rscd_401_present, which is "
            "the table's third column"
        )

    immediate = [event for event in events if event.startswith("diagnose.first.")]
    if not immediate:
        failures.append(
            "no diagnose.first.* record: the immediate fetch never happened, "
            "which is the table's first column"
        )

    deferred = [
        record
        for record in records
        if str(record.get("event", "")).startswith("diagnose.second.")
    ]
    if not deferred:
        failures.append(
            "no diagnose.second.* record: the deferred re-fetch never "
            "happened, which is the table's second column and the whole M2 "
            "discrimination"
        )
    elif not isinstance(deferred[0].get("url_age_ms"), int):
        failures.append(
            "the deferred record carries no integer url_age_ms, so nothing "
            "bounds the URL expiry window"
        )

    if "run.finished" not in events:
        failures.append("no run.finished record: the run did not complete")

    if report.status.name not in {"OK", "INCOMPLETE"}:
        failures.append(f"the controlled run reported status {report.status.name}")

    return failures


def main() -> int:
    failures = check()
    if failures:
        print("diagnose acceptance FAILED")
        for line in failures:
            print(f"  - {line}")
        return 1
    print("diagnose acceptance passed: a controlled source reaches both the")
    print("immediate and the deferred diagnostic records.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
