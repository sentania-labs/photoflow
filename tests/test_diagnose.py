from pathlib import Path
import os
import io
import sys
import time
import tempfile
import sqlite3
import pytest
from unittest.mock import patch, MagicMock

from photoflow.cli import (
    AUDIT_LOG_NAME,
    COVERAGE_RECORD_NAME,
    Config,
    ConfigError,
    PeriodConfig,
    build_coverage,
)
from photoflow.catalog import Catalog
from photoflow.diagnose import run_diagnose
from photoflow.exit_codes import RunStatus
from photoflow.failure_site import FailureSite, reset_failure_site, site_was_reached
from photoflow.icloud.adapter import AccountRef, AuthResult
from photoflow.icloud.reasons import Reason
from photoflow import diagnose as diagnose_module
from photoflow.icloud.fake import FakeSource, make_record_pair
from datetime import datetime, UTC
import json

def test_diagnose_sequencing(tmp_path: Path):
    """Verify the 5-step discriminator sequence in run_diagnose."""
    account_ref = AccountRef(name="primary", apple_id="test@example.com", session_dir=tmp_path / "session")
    config = Config(
        accounts=(account_ref,),
        period=PeriodConfig(timezone="UTC", book_year_start_month=4, book_year_start_day=1, default="2024-04"),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog.sqlite",
        audit_log_dir=tmp_path / "audit"
    )
    stream = io.StringIO()
    
    class DiagnosingFakeSource(FakeSource):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.fetch_count = 0
            
        def iter_records(self):
            for i, record in enumerate(super().iter_records()):
                if i > 0:
                    time.sleep(0.05) # Simulate walk taking time
                yield record

        def fetch(self, url: str):
            self.fetch_count += 1
            if self.fetch_count == 2:
                raise RuntimeError("Stale URL on second fetch")
            return super().fetch(url)

    r1, a1 = make_record_pair("12345678-ABCD", asset_date=datetime(2024, 4, 15, tzinfo=UTC), url="https://example.com/asset1", byte_size=12)
    r2, a2 = make_record_pair("23456789-BCDE", asset_date=datetime(2024, 4, 16, tzinfo=UTC), url="https://example.com/asset2", byte_size=12)
    
    source = DiagnosingFakeSource([ (r1, a1), (r2, a2) ], payloads={"https://example.com/asset1": b"dummy_bytes1"})
    source.stale_rscd_401_present = True

    out_path = tmp_path / "diag.jsonl"

    with patch("photoflow.diagnose.ICloudAdapter.authenticate") as mock_auth:
        mock_auth_result = MagicMock()
        mock_auth_result.ok = True
        mock_auth_result.source = source
        mock_auth.return_value = mock_auth_result
        
        report = run_diagnose(
            config,
            account_name="primary",
            out_path=out_path,
            stream=stream,
            interactive=True,
        )
        
    assert report.status == RunStatus.OK

    # Footprint checks
    assert not (tmp_path / "staging").exists(), "Nothing should be written to staging_root"

    lines = [json.loads(line) for line in out_path.read_text().splitlines() if line.strip()]

    # Verify run.started carries stale_rscd_401_present
    started = [e for e in lines if e.get("event") == "run.started"][0]
    assert started.get("stale_rscd_401_present") is True

    # Immediate fetch (first)
    first_fetch = [e for e in lines if e.get("event", "").startswith("diagnose.first.")]
    assert len(first_fetch) == 1
    assert first_fetch[0]["event"] == "diagnose.first.downloaded"
    age1 = first_fetch[0]["url_age_ms"]
    
    # Second fetch
    second_fetch = [e for e in lines if e.get("event", "").startswith("diagnose.second.")]
    assert len(second_fetch) == 1
    assert second_fetch[0]["event"] == "diagnose.second.failed"
    age2 = second_fetch[0]["url_age_ms"]

    assert age2 > age1, f"Second fetch should be older ({age2} vs {age1})"

    # URL must not leak
    log_content = out_path.read_text()
    assert "https://example.com/asset1" not in log_content


def test_diagnose_out_artifact_contains_only_the_current_run(tmp_path: Path):
    """A cold reader never has to separate this run from older content."""
    account_ref = AccountRef(
        name="primary",
        apple_id="test@example.com",
        session_dir=tmp_path / "session",
    )
    config = Config(
        accounts=(account_ref,),
        period=PeriodConfig(
            timezone="UTC",
            book_year_start_month=4,
            book_year_start_day=1,
            default="2024-04",
        ),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog.sqlite",
        audit_log_dir=tmp_path / "audit",
    )
    out_path = tmp_path / "diag.jsonl"
    out_path.write_text(
        '{"event":"run.finished","run_id":"prior-run","photoflow_version":"0.1.0"}\n',
        encoding="utf-8",
    )
    source = FakeSource([])

    with patch("photoflow.diagnose.ICloudAdapter.authenticate") as mock_auth:
        mock_auth.return_value = AuthResult(
            ok=True,
            reason=Reason.AUTH_OK,
            account="primary",
            source=source,
        )
        run_diagnose(
            config,
            account_name="primary",
            out_path=out_path,
            stream=io.StringIO(),
            interactive=False,
        )

    records = [json.loads(line) for line in out_path.read_text().splitlines()]
    run_ids = {record["run_id"] for record in records}
    assert len(run_ids) == 1
    assert "prior-run" not in run_ids
    assert all(record.get("photoflow_version") != "0.1.0" for record in records)

    # The marker that records exist is set by the open itself, so anything
    # that reports on this run afterwards can say so without guessing from
    # where the run happened to end.
    assert site_was_reached(FailureSite.DIAGNOSE_SINK_OPEN)

def test_diagnose_scratch_catalog_closed(tmp_path: Path):
    """Verify that the scratch catalog connection is closed before tempdir cleanup."""
    account_ref = AccountRef(name="primary", apple_id="test@example.com", session_dir=tmp_path / "session")
    config = Config(
        accounts=(account_ref,),
        period=PeriodConfig(timezone="UTC", book_year_start_month=4, book_year_start_day=1, default="2024-04"),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog.sqlite",
        audit_log_dir=tmp_path / "audit"
    )
    stream = io.StringIO()
    
    r1, a1 = make_record_pair("12345678-ABCD", asset_date=datetime(2024, 4, 15, tzinfo=UTC), url="https://example.com/asset1", byte_size=12)
    source = FakeSource([ (r1, a1) ], payloads={"https://example.com/asset1": b"dummy_bytes1"})

    out_path = tmp_path / "diag.jsonl"
    
    catalog_instances = []
    original_init = Catalog.__init__
    
    def mocked_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        path_str = str(args[0]) if args else str(kwargs.get('db_path', ''))
        if "scratch.sqlite" in path_str:
            catalog_instances.append(self)

    original_tempdir_exit = tempfile.TemporaryDirectory.__exit__
    
    def mocked_exit(self, exc_type, exc_val, exc_tb):
        for c in catalog_instances:
            try:
                c.conn.execute("SELECT 1")
                raise AssertionError("Scratch catalog connection is still open during TemporaryDirectory cleanup!")
            except sqlite3.ProgrammingError:
                pass
        return original_tempdir_exit(self, exc_type, exc_val, exc_tb)

    with patch.object(Catalog, "__init__", new=mocked_init), \
         patch.object(tempfile.TemporaryDirectory, "__exit__", new=mocked_exit), \
         patch("photoflow.diagnose.ICloudAdapter.authenticate") as mock_auth:
        
        mock_auth_result = MagicMock()
        mock_auth_result.ok = True
        mock_auth_result.source = source
        mock_auth.return_value = mock_auth_result
        
        report = run_diagnose(
            config,
            account_name="primary",
            out_path=out_path,
            stream=stream,
            interactive=True,
        )
        
    assert report.status == RunStatus.OK
    assert len(catalog_instances) == 1, "Expected exactly one scratch catalog to be created"

def test_diagnose_survives_auth_exception(tmp_path: Path):
    """Verify that the stream state record is emitted even if auth raises an exception."""
    account_ref = AccountRef(name="primary", apple_id="test@example.com", session_dir=tmp_path / "session")
    config = Config(
        accounts=(account_ref,),
        period=PeriodConfig(timezone="UTC", book_year_start_month=4, book_year_start_day=1, default="2024-04"),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog.sqlite",
        audit_log_dir=tmp_path / "audit"
    )
    stream = io.StringIO()
    out_path = tmp_path / "diag.jsonl"

    with patch("photoflow.diagnose.ICloudAdapter.authenticate", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError, match="boom"):
            run_diagnose(
                config,
                account_name="primary",
                out_path=out_path,
                stream=stream,
                interactive=True,
            )

    lines = [json.loads(line) for line in out_path.read_text().splitlines() if line.strip()]
    stream_state = [e for e in lines if e.get("event") == "diagnose.stream_state"]
    assert len(stream_state) == 1

def test_diagnose_stream_state_types_and_none(tmp_path: Path):
    """Verify stream state correctly detects None and emits exactly booleans."""
    account_ref = AccountRef(name="primary", apple_id="test@example.com", session_dir=tmp_path / "session")
    config = Config(
        accounts=(account_ref,),
        period=PeriodConfig(timezone="UTC", book_year_start_month=4, book_year_start_day=1, default="2024-04"),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog.sqlite",
        audit_log_dir=tmp_path / "audit"
    )
    stream = io.StringIO()
    out_path = tmp_path / "diag.jsonl"

    with patch.object(sys, "stdin", None), \
         patch.object(sys, "stdout", None), \
         patch.object(sys, "stderr", None), \
         patch("photoflow.diagnose.ICloudAdapter.authenticate") as mock_auth:

        mock_auth_result = MagicMock()
        mock_auth_result.ok = False
        mock_auth_result.source = None
        mock_auth_result.message = "auth failed"
        mock_auth.return_value = mock_auth_result

        report = run_diagnose(
            config,
            account_name="primary",
            out_path=out_path,
            stream=stream,
            interactive=True,
        )

    assert report.status == RunStatus.AUTH_REQUIRED

    lines = [json.loads(line) for line in out_path.read_text().splitlines() if line.strip()]
    stream_state = [e for e in lines if e.get("event") == "diagnose.stream_state"]
    assert len(stream_state) == 1

    record = stream_state[0]

    assert record["stdin_is_none"] is True
    assert record["stdout_is_none"] is True
    assert record["stderr_is_none"] is True

    assert isinstance(record["stdin_is_none"], bool)
    assert isinstance(record["stdout_is_none"], bool)
    assert isinstance(record["stderr_is_none"], bool)


# ----------------------------------------------------------------------
# A diagnostic that could not begin is not a diagnostic result
# ----------------------------------------------------------------------
#
# With the stdin fix in place, a run against a source whose session has
# expired exits 2 having written one `auth.failed` line.
# That file exists, and a file that exists reads as an answer. The records
# below are what makes the difference legible from the artifact alone.


def _diagnose_config(tmp_path: Path) -> Config:
    account_ref = AccountRef(
        name="primary",
        apple_id="test@example.invalid",
        session_dir=tmp_path / "session",
    )
    return Config(
        accounts=(account_ref,),
        period=PeriodConfig(
            timezone="UTC",
            book_year_start_month=4,
            book_year_start_day=1,
            default="2024-04",
        ),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog.sqlite",
        audit_log_dir=tmp_path / "audit",
    )


def _run_blocked_diagnose(tmp_path: Path, reason: Reason, interactive: bool = False):
    """Drive `run_diagnose` to the sign-in failure path and read the artifact back."""
    config = _diagnose_config(tmp_path)
    out_path = tmp_path / "diag.jsonl"
    stream = io.StringIO()

    with patch("photoflow.diagnose.ICloudAdapter.authenticate") as mock_auth:
        mock_auth.return_value = AuthResult(ok=False, reason=reason, account="primary")
        report = run_diagnose(
            config,
            account_name="primary",
            out_path=out_path,
            stream=stream,
            interactive=interactive,
        )

    lines = [
        json.loads(line)
        for line in out_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return report, lines, stream.getvalue()


def test_an_expired_session_blocks_the_diagnostic_and_the_file_says_so(tmp_path: Path):
    report, lines, printed = _run_blocked_diagnose(tmp_path, Reason.AUTH_MFA_REQUIRED)

    assert report.status == RunStatus.AUTH_REQUIRED

    events = [entry["event"] for entry in lines]
    # The terminal record, and the two that must not be there. `run.started`
    # would say the diagnostic began; `run.finished` would say it ended with a
    # histogram, and the empty histogram of a run that never authenticated is
    # exactly the misleading "ran and found nothing" reading this path must
    # prevent.
    assert "run.blocked" in events
    assert "run.started" not in events
    assert "run.finished" not in events
    # No diagnostic *result* record, which is what would make the file read as
    # an answer. `diagnose.stream_state` is exempt because it is emitted
    # upstream of authentication so it survives this exit-2 path, and
    # it measures this process's own streams rather than carrying any finding.
    # The exemption is an allowlist on purpose, so a real `diagnose.first` here
    # still fails.
    PREAMBLE_EVENTS = ("diagnose.stream_state",)
    assert not [
        name
        for name in events
        if name.startswith("diagnose.") and name not in PREAMBLE_EVENTS
    ]

    blocked = [entry for entry in lines if entry["event"] == "run.blocked"][0]
    assert blocked["reason"] == "auth_mfa_required"
    assert blocked["needs_human_sign_in"] is True
    assert blocked["diagnostic_complete"] is False
    assert blocked["next_action"] == "sign_in_at_the_photoflow_window"
    assert "did not begin" in blocked["statement"]
    assert "Accounts tab" in blocked["statement"]
    assert "not a diagnostic result" in blocked["statement"]

    # And it reaches the stream too, for the console case, where there is one.
    assert "did not begin" in printed


def test_the_blocked_record_is_the_last_line_of_the_file(tmp_path: Path):
    # Ordering is the whole readability argument: whoever opens this file sees
    # the statement at the end, after the `auth.failed` line that explains it,
    # rather than having to know that one record is the whole story.
    _, lines, _ = _run_blocked_diagnose(tmp_path, Reason.AUTH_MFA_REQUIRED)

    assert lines[-1]["event"] == "run.blocked"


@pytest.mark.parametrize(
    ("reason", "next_action"),
    [
        (Reason.PROVIDER_CONNECTION_ERROR, "retry_when_icloud_is_reachable"),
        (Reason.PROVIDER_UNAVAILABLE, "retry_when_icloud_is_reachable"),
        (Reason.PROVIDER_THROTTLED, "retry_later"),
        (Reason.PROVIDER_NOT_ACTIVATED, "review_the_failure_reason"),
        (Reason.PROVIDER_RESPONSE_INVALID, "review_the_failure_reason"),
        (Reason.PROVIDER_UNEXPECTED_ERROR, "review_the_failure_reason"),
    ],
)
def test_nonhuman_auth_failures_get_truthful_next_actions(
    tmp_path: Path, reason: Reason, next_action: str
):
    # Only failures that establish iCloud was unreachable use the reachability
    # action. A response-invalid failure proves iCloud answered, throttling
    # means retry later, and other provider outcomes need the recorded reason
    # reviewed before prescribing a recovery step.
    _, lines, _ = _run_blocked_diagnose(tmp_path, reason)

    blocked = [entry for entry in lines if entry["event"] == "run.blocked"][0]
    assert blocked["needs_human_sign_in"] is False
    assert blocked["next_action"] == next_action
    assert "Accounts tab" not in blocked["statement"]
    assert "not a diagnostic result" in blocked["statement"]


def test_an_interactive_console_run_is_blocked_the_same_way(tmp_path: Path):
    # `interactive=True` is the console path, and it gets the same record. The
    # artifact is the same artifact wherever it was produced, so a run that
    # never started never looks like one that did.
    report, lines, _ = _run_blocked_diagnose(
        tmp_path, Reason.AUTH_MFA_REQUIRED, interactive=True
    )

    assert report.status == RunStatus.AUTH_REQUIRED
    assert [entry["event"] for entry in lines].count("run.blocked") == 1


def test_the_blocked_record_carries_only_this_module_s_own_vocabulary(tmp_path: Path):
    """No value on this record arrives from a provider.

    Built as a unit check on `_blocked_fields` as well as through the run,
    because the no-leak property is a claim about what the function will
    accept: a reason that is not a `Reason` member is reported as the fixed
    placeholder rather than serialized.
    """
    fields = diagnose_module._blocked_fields("primary", "https://provider.invalid/x?t=SECRET")

    assert fields["reason"] == diagnose_module._REASON_UNKNOWN
    assert fields["needs_human_sign_in"] is False
    assert "SECRET" not in json.dumps(fields)

    for reason in Reason:
        rendered = diagnose_module._blocked_fields("primary", reason)
        assert rendered["reason"] == str(reason)
        assert rendered["next_action"] in (
            diagnose_module._NEXT_SIGN_IN,
            diagnose_module._NEXT_RETRY,
            diagnose_module._NEXT_RETRY_LATER,
            diagnose_module._NEXT_REVIEW,
        )
        assert rendered["statement"] in (
            diagnose_module._BLOCKED_NEEDS_A_CODE,
            diagnose_module._BLOCKED_NEEDS_A_PASSWORD,
            diagnose_module._BLOCKED_NO_SESSION,
        )


@pytest.mark.parametrize("reason", [Reason.AUTH_NO_PASSWORD, Reason.AUTH_FAILED])
def test_a_password_failure_is_not_reported_as_a_two_factor_prompt(
    tmp_path: Path, reason: Reason
):
    # iCloud never asked for a code on this path, so the artifact the user reads
    # and sends back must not say it did. The remediation is the same (sign in
    # at the window), which is why the two share `needs_human_sign_in`, but the
    # statement is the part that has to stay true to what happened.
    _, lines, _ = _run_blocked_diagnose(tmp_path, reason)

    blocked = [entry for entry in lines if entry["event"] == "run.blocked"][0]
    assert blocked["needs_human_sign_in"] is True
    assert blocked["next_action"] == "sign_in_at_the_photoflow_window"
    assert "two-factor" not in blocked["statement"]
    assert "password" in blocked["statement"]
    assert "Accounts tab" in blocked["statement"]
    assert "not a diagnostic result" in blocked["statement"]


# ----------------------------------------------------------------------
# `--out` is opened in replacement mode, so the destination matters
# ----------------------------------------------------------------------


def _diagnose_out(config: Config, out_path: Path):
    """Call `run_diagnose` for `out_path` with authentication stubbed out."""
    reset_failure_site()
    stream = io.StringIO()
    with patch("photoflow.diagnose.ICloudAdapter.authenticate") as mock_auth:
        mock_auth.return_value = AuthResult(
            ok=False, reason=Reason.AUTH_NO_PASSWORD, account="primary"
        )
        report = run_diagnose(
            config,
            account_name="primary",
            out_path=out_path,
            stream=stream,
            interactive=False,
        )
    return report, stream.getvalue()


def test_out_may_not_replace_the_operational_audit_log(tmp_path: Path):
    # The audit log is the cross-run history the documented contract leans on when it makes
    # the diagnostic artifact disposable. `--out` opens its file in replacement
    # mode, so pointing it here would truncate that history before anything
    # checked, and the previous behaviour (append) made the same typo
    # recoverable.
    config = _diagnose_config(tmp_path)
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    audit_log = config.audit_log_dir / AUDIT_LOG_NAME
    audit_log.write_text('{"event":"run.finished","run_id":"old"}\n', encoding="utf-8")

    with pytest.raises(ConfigError) as caught:
        _diagnose_out(config, audit_log)

    assert "--out" in str(caught.value)
    assert audit_log.read_text(encoding="utf-8").strip() == (
        '{"event":"run.finished","run_id":"old"}'
    )
    assert not site_was_reached(FailureSite.DIAGNOSE_SINK_OPEN)


def test_out_may_not_replace_the_catalog(tmp_path: Path):
    # The catalog is the idempotency guarantee itself. Truncating it would not
    # lose one run's evidence, it would make every hash it holds unknown again.
    config = _diagnose_config(tmp_path)
    config.catalog_path.parent.mkdir(parents=True, exist_ok=True)
    config.catalog_path.write_bytes(b"SQLite format 3\x00 pretend catalog")

    with pytest.raises(ConfigError):
        _diagnose_out(config, config.catalog_path)

    assert config.catalog_path.read_bytes() == b"SQLite format 3\x00 pretend catalog"


def test_a_state_path_spelled_differently_is_still_refused(tmp_path: Path):
    # "Different string, same file" is the whole risk: the guard compares
    # resolved real paths, so a `..` hop, a relative path, and a symlinked
    # directory all land on the same refusal rather than walking around it.
    config = _diagnose_config(tmp_path)
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    audit_log = config.audit_log_dir / AUDIT_LOG_NAME
    audit_log.write_text('{"event":"run.finished","run_id":"old"}\n', encoding="utf-8")

    aliases = [audit_log.parent / "sub" / ".." / AUDIT_LOG_NAME]
    (audit_log.parent / "sub").mkdir(exist_ok=True)

    link = tmp_path / "linked-audit"
    try:
        link.symlink_to(config.audit_log_dir, target_is_directory=True)
    except (OSError, NotImplementedError):  # pragma: no cover, Windows without privilege
        pass
    else:
        aliases.append(link / AUDIT_LOG_NAME)

    for alias in aliases:
        with pytest.raises(ConfigError):
            _diagnose_out(config, alias)

    assert audit_log.read_text(encoding="utf-8").strip() == (
        '{"event":"run.finished","run_id":"old"}'
    )


def test_an_ordinary_out_path_is_not_second_guessed(tmp_path: Path):
    # The guard refuses two configured state paths and nothing else. An
    # operator who names some other existing file is naming an output file,
    # and replacing it is what the documented contract decided.
    config = _diagnose_config(tmp_path)
    out_path = tmp_path / "diag.jsonl"
    out_path.write_text('{"event":"run.blocked","run_id":"old"}\n', encoding="utf-8")

    report, _ = _diagnose_out(config, out_path)

    assert report.status == RunStatus.AUTH_REQUIRED
    assert "old" not in out_path.read_text(encoding="utf-8")
    assert site_was_reached(FailureSite.DIAGNOSE_SINK_OPEN)


def test_out_may_not_replace_the_coverage_record(tmp_path: Path):
    # Truncating this one is worse than losing history in place. `build_coverage`
    # parses whatever file it finds, so a zero-byte coverage.json raises out of
    # every later `download` until somebody deletes it by hand.
    config = _diagnose_config(tmp_path)
    coverage_path = config.audit_log_dir / COVERAGE_RECORD_NAME
    coverage_path.parent.mkdir(parents=True, exist_ok=True)
    coverage_path.write_text('{"primary|a|b|v1": {"assets_found": 3}}', encoding="utf-8")

    with pytest.raises(ConfigError):
        _diagnose_out(config, coverage_path)

    assert coverage_path.read_text(encoding="utf-8") == (
        '{"primary|a|b|v1": {"assets_found": 3}}'
    )
    # The proof that the refusal is what matters: `download` still starts.
    assert build_coverage(config).records == {"primary|a|b|v1": {"assets_found": 3}}


def test_a_coverage_record_alias_is_refused_too(tmp_path: Path):
    # Same alias handling as the other two state paths, because the guard
    # compares files rather than strings for all of them.
    config = _diagnose_config(tmp_path)
    coverage_path = config.audit_log_dir / COVERAGE_RECORD_NAME
    coverage_path.parent.mkdir(parents=True, exist_ok=True)
    coverage_path.write_text("{}", encoding="utf-8")
    (coverage_path.parent / "sub").mkdir(exist_ok=True)

    with pytest.raises(ConfigError):
        _diagnose_out(config, coverage_path.parent / "sub" / ".." / COVERAGE_RECORD_NAME)

    assert coverage_path.read_text(encoding="utf-8") == "{}"


def test_the_guard_name_is_the_one_build_coverage_actually_writes(tmp_path: Path):
    # The guard and the builder join the same constant, so the refusal cannot
    # drift onto a filename photoflow stopped using.
    config = _diagnose_config(tmp_path)

    assert build_coverage(config).record_path == config.audit_log_dir / COVERAGE_RECORD_NAME


def test_a_hard_link_to_state_is_refused_when_resolution_cannot_tell(tmp_path: Path):
    # `realpath` sees two distinct names for one inode as two files, so this is
    # the case only `samefile` answers. It is also the case a `realpath` failure
    # used to take out with it, when the first check returned instead of falling
    # through to the second.
    config = _diagnose_config(tmp_path)
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    audit_log = config.audit_log_dir / AUDIT_LOG_NAME
    audit_log.write_text('{"event":"run.finished","run_id":"old"}\n', encoding="utf-8")

    hard_link = tmp_path / "same-inode.jsonl"
    try:
        os.link(audit_log, hard_link)
    except (OSError, AttributeError, NotImplementedError):  # pragma: no cover
        pytest.skip("this filesystem does not support hard links")

    assert os.path.realpath(hard_link) != os.path.realpath(audit_log)

    with pytest.raises(ConfigError):
        _diagnose_out(config, hard_link)

    assert audit_log.read_text(encoding="utf-8").strip() == (
        '{"event":"run.finished","run_id":"old"}'
    )


def test_a_realpath_failure_does_not_open_the_guard(tmp_path: Path):
    # The fail-open the reviewer found: the resolution check answers one
    # question and `samefile` answers another, so resolution raising must not
    # take the second check with it.
    config = _diagnose_config(tmp_path)
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    audit_log = config.audit_log_dir / AUDIT_LOG_NAME
    audit_log.write_text('{"event":"run.finished","run_id":"old"}\n', encoding="utf-8")

    def realpath_that_refuses(path, *args, **kwargs):
        raise OSError("resolution is unavailable here")

    with patch("photoflow.diagnose.os.path.realpath", realpath_that_refuses):
        assert diagnose_module._is_the_same_file(audit_log, audit_log)

        with pytest.raises(ConfigError):
            _diagnose_out(config, audit_log)

    assert audit_log.read_text(encoding="utf-8").strip() == (
        '{"event":"run.finished","run_id":"old"}'
    )
