"""The help report: what it keeps, what it blanks, and that it never opens a sign-in folder."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from photoflow.cli import AccountRef, Config, PeriodConfig
from photoflow.help_report import (
    LOG_LINES,
    REMOVED,
    build_report,
    last_check_problems,
    listing_summaries,
    mask_email,
    redact_line,
    redact_text,
)

NOW = datetime(2026, 11, 26, 9, 30)


def _config(tmp_path: Path) -> Config:
    sessions = tmp_path / "sessions"
    return Config(
        accounts=(AccountRef("Nora", "nora.smith@example.invalid", sessions / "Nora"),),
        period=PeriodConfig("America/Chicago", 4, 1, "last-month"),
        staging_root=tmp_path / "waiting",
        catalog_path=tmp_path / "records.sqlite",
        audit_log_dir=tmp_path / "logs",
        library_root=tmp_path / "photos",
    )


def test_an_apple_id_is_masked_to_two_letters() -> None:
    assert mask_email("nora.smith@example.invalid") == "no•••••@example.invalid"
    assert mask_email("no-at-sign") == "no-at-sign"
    assert redact_text("mail nora.smith@example.invalid now") == "mail no•••••@example.invalid now"


def test_a_json_line_keeps_its_shape_and_loses_its_secrets() -> None:
    line = json.dumps(
        {
            "event": "auth.failed",
            "account": "Nora",
            "password": "hunter2",
            "trust_token": "abc",
            "cookies": {"x": "y"},
            "nested": {"api_key": "k", "note": "nora.smith@example.invalid"},
            "count": 3,
        }
    )
    clean = json.loads(redact_line(line))
    assert clean["event"] == "auth.failed" and clean["account"] == "Nora" and clean["count"] == 3
    assert clean["password"] == REMOVED and clean["trust_token"] == REMOVED and clean["cookies"] == REMOVED
    assert clean["nested"] == {"api_key": REMOVED, "note": "no•••••@example.invalid"}


def test_plain_lines_lose_inline_secrets_and_sign_in_folders() -> None:
    folder = "/example/.local/share/PhotoFlow/sessions/Nora"
    text = redact_line(
        f"password=hunter2 token: zzz from {folder}/cookies.txt Cookie: abc123",
        private_paths=[folder],
    )
    assert "abc123" not in text and "hunter2" not in text and "zzz" not in text and folder not in text
    assert "[sign-in folder]" in text
    # A Windows spelling of the same folder is hidden too.
    win = r"C:\Example\nora\AppData\Local\PhotoFlow\sessions\Nora"
    assert win not in redact_line(f"opened {win}\\trust.json", private_paths=[win])


def test_a_cookie_or_authorization_line_loses_every_value_on_it() -> None:
    cookie = redact_line("Cookie: a=b; session=XYZ123; c=d")
    assert cookie == f"Cookie: {REMOVED}"
    bearer = redact_line("Authorization: Bearer abc123")
    assert bearer == f"Authorization: {REMOVED}"
    header = redact_text("Set-Cookie: a=b; Path=/; Secure")
    assert "Path" not in header and "a=b" not in header


def test_ordinary_log_words_survive() -> None:
    line = '{"event": "asset.downloaded", "filename": "IMG_0001.HEIC", "bytes": 1234}'
    assert json.loads(redact_line(line)) == json.loads(line)
    assert redact_line("Getting new photos for Nora") == "Getting new photos for Nora"


def test_the_report_has_the_facts_and_only_the_newest_log_lines(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.audit_log_dir.mkdir()
    lines = [json.dumps({"event": "tick", "n": n}) for n in range(LOG_LINES + 50)]
    (config.audit_log_dir / "photoflow.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    text = build_report(config, version="1.2.3", now=NOW, nightly=True)
    assert "PhotoFlow version: 1.2.3" in text and "Saved: 2026-11-26 09:30" in text
    assert "Check every night: on" in text and "Nora: iCloud, no•••••@example.invalid" in text
    assert f"Your photos: {config.library_root}" in text
    assert f'"n": {LOG_LINES + 49}}}' in text and '"n": 49}' not in text and '"n": 50}' in text
    assert "no passwords, codes or sign-in details" in text


def test_the_report_still_saves_with_no_settings_and_no_log(tmp_path: Path) -> None:
    text = build_report(None, version="1.2.3", now=NOW)
    assert "settings did not load" in text and "the log is empty" in text


def test_the_report_survives_unreadable_records(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.catalog_path.write_bytes(b"not a database" * 50)
    text = build_report(config, version="1.2.3", now=NOW)
    assert "What the last runs did" in text and "could not be read" in text


def test_nothing_in_a_sign_in_folder_reaches_the_report(tmp_path: Path) -> None:
    config = _config(tmp_path)
    folder = config.accounts[0].session_dir
    folder.mkdir(parents=True)
    (folder / "cookies.txt").write_text("COOKIE-VALUE", encoding="utf-8")
    config.audit_log_dir.mkdir()
    (config.audit_log_dir / "photoflow.jsonl").write_text(f'{{"event": "x", "where": "{folder.as_posix()}"}}\n', encoding="utf-8")
    text = build_report(config, version="1.2.3", now=NOW, activity=[f"opened {folder}"])
    assert "COOKIE-VALUE" not in text and str(folder) not in text and folder.as_posix() not in text


# -- the photos that did not come down -----------------------------------------------------


def _write_log(config: Config, events: list[dict]) -> None:
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    (config.audit_log_dir / "photoflow.jsonl").write_text(
        "\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8"
    )


def _failed(name: str, *, reason: str = "download_failed", stage: str = "fetch", account: str = "Nora") -> dict:
    return {"event": "asset.failed", "account": account, "asset_id": f"id-{name}", "filename": name, "reason": reason, "failure_stage": stage}


def _noise(count: int) -> list[dict]:
    return [{"event": "variants.item", "n": n, "path": f"C:/photos/IMG_{n}.heic"} for n in range(count)]


def test_every_failed_download_is_listed_even_when_the_log_tail_is_all_something_else(tmp_path: Path) -> None:
    config = _config(tmp_path)
    failures = [_failed(f"IMG_{n:04d}.HEIC") for n in range(12)]
    events = [{"event": "sync.started"}, {"event": "run.started", "account": "Nora"}, *failures]
    events += [{"event": "asset.link_refresh_failed", "account": "Nora", "asset_id": "AaBb", "cause": "errored"}]
    events += [{"event": "sync.finished"}, *_noise(LOG_LINES + 300)]
    _write_log(config, events)
    text = build_report(config, version="1.2.3", now=NOW)
    section = text.split("Photos that did not come down in the last check")[1].split("Recent activity")[0].split("The log (newest")[0]
    for n in range(12):
        assert f"Nora: IMG_{n:04d}.HEIC: iCloud didn't hand over every photo [download_failed at fetch]" in section
    assert "12 photo(s) could not be downloaded, 1 download link(s) could not be refreshed" in section
    assert "AaBb: the download link had expired and asking for a fresh one failed" in section
    # The 400-line tail itself shows none of them, which is why the section exists.
    assert "asset.failed" not in text.split("The log (newest")[1]


def test_only_the_newest_check_is_listed_and_a_check_with_no_trouble_says_so(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _write_log(config, [{"event": "sync.started"}, _failed("OLD.HEIC"), {"event": "sync.finished"}, {"event": "sync.started"}, {"event": "sync.finished"}])
    assert last_check_problems(config) == ["  none were recorded in the last check"]
    _write_log(config, [{"event": "sync.started"}, _failed("OLD.HEIC"), {"event": "sync.finished"}, {"event": "sync.started"}, _failed("NEW.HEIC"), {"event": "sync.finished"}])
    lines = "\n".join(last_check_problems(config))
    assert "NEW.HEIC" in lines and "OLD.HEIC" not in lines


def test_a_download_run_after_a_sync_is_the_check_that_is_listed(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _write_log(config, [
        {"event": "sync.started"}, _failed("SYNCED.HEIC"), {"event": "sync.finished"},
        {"event": "run.started", "account": "Nora"}, _failed("LATER.HEIC"),
    ])
    lines = "\n".join(last_check_problems(config))
    assert "LATER.HEIC" in lines and "SYNCED.HEIC" not in lines


def test_a_check_longer_than_the_first_block_is_still_found_from_its_start(tmp_path: Path) -> None:
    config = _config(tmp_path)
    padding = [{"event": "variants.item", "path": "C:/photos/" + "x" * 400} for _ in range(12000)]
    _write_log(config, [{"event": "sync.started"}, _failed("FIRST.HEIC"), *padding, _failed("LAST.HEIC"), {"event": "sync.finished"}])
    lines = "\n".join(last_check_problems(config))
    assert "FIRST.HEIC" in lines and "LAST.HEIC" in lines


def test_a_refused_or_partial_list_is_told_in_plain_words(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _write_log(config, [
        {"event": "sync.started"},
        {"event": "enumeration.incomplete", "account": "primary", "reason": "provider_not_activated", "refusal_kind": "indexing_check"},
        {"event": "enumeration.partial_listing", "account": "Nora", "reason": "provider_partial_listing", "indexing": "running"},
        {"event": "sync.finished"},
    ])
    lines = "\n".join(last_check_problems(config))
    assert "primary: the photo list stopped early: iCloud refused to list this library just now, because its readiness check for the library said the library was not ready" in lines
    assert "Nora: iCloud would only give a partial list of the photos" in lines


def test_the_failure_lines_get_the_same_redaction_as_the_rest_of_the_report(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _write_log(config, [{"event": "sync.started"}, _failed("note for nora.smith@example.invalid.jpg")])
    text = build_report(config, version="1.2.3", now=NOW)
    assert "nora.smith@example.invalid" not in text and "no•••••@example.invalid" in text


def test_a_very_long_list_is_cut_with_an_honest_count(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _write_log(config, [{"event": "sync.started"}, *[_failed(f"P{n}.HEIC") for n in range(30)]])
    lines = last_check_problems(config, limit=10)
    assert "30 photo(s) could not be downloaded" in "\n".join(lines)
    assert lines[-1].strip().startswith("...and 20 more")


def _padding(megabytes: float) -> list[dict]:
    return [{"event": "file.checked", "n": n, "pad": "x" * 900} for n in range(int(megabytes * 1024))]


def test_a_check_start_far_beyond_the_first_block_is_still_found(tmp_path: Path) -> None:
    from photoflow import help_report

    log = tmp_path / "audit.jsonl"
    events = [{"event": "sync.started"}, _failed("FIRST.HEIC"), *_padding(9), _failed("LAST.HEIC")]
    log.write_text("\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8")
    assert [event["filename"] for event in help_report._events_of_last_check(log)[0]] == ["FIRST.HEIC", "LAST.HEIC"]


def test_a_refused_list_does_not_blank_the_count_of_failed_downloads_on_the_next_line(tmp_path: Path) -> None:
    """The saved report passes through the secret-blanking pass as one text.

    A refusal line must not end in a word that pass treats as a secret's name
    (the word before a value), or it would swallow the first token of the next
    line, which is the number of photos that did not download.
    """
    config = _config(tmp_path)
    failures = [_failed(f"IMG_{n:04d}.HEIC", account="Scott") for n in range(12)]
    _write_log(config, [
        {"event": "sync.started"},
        {"event": "enumeration.incomplete", "account": "Nora", "reason": "provider_not_activated", "refusal_kind": "indexing_check"},
        *failures,
        {"event": "sync.finished"},
    ])
    text = build_report(config, version="1.2.3", now=NOW)
    assert "12 photo(s) could not be downloaded" in text
    assert REMOVED not in text


def _listing_events() -> list[dict]:
    return [
        {"event": "provider.indexing_answer", "account": "Nora", "attempt": 1, "state": "running"},
        {"event": "provider.library_count", "account": "Nora", "ok": True, "server_count": 5000},
        {"event": "enumeration.listing_summary", "account": "Nora", "read": 4990, "skipped_same_master": 5,
         "skipped_master_missing": 5, "server_count": 5000, "ended": "reached_end", "pages": 50},
    ]


def test_a_list_that_proved_itself_complete_says_so_and_is_not_a_problem_while_a_short_one_stays_partial(tmp_path: Path) -> None:
    config = _config(tmp_path)
    proved = {"event": "enumeration.listing_proved_complete", "account": "Nora", "observed": 4990, "indexing": "failed_missing_index"}
    _write_log(config, [
        {"event": "sync.started"}, {"event": "run.started", "account": "Nora"},
        {"event": "provider.indexing_answer", "account": "Nora", "attempt": 1, "state": "running"},
        {"event": "provider.indexing_answer", "account": "Nora", "attempt": 2, "state": "failed", "kind": "failed_missing_index"},
        *_listing_events()[1:], proved, {"event": "sync.finished"},
    ])
    text = build_report(config, version="1.2.3", now=NOW)
    said = text.split("What iCloud said about each library")[1].split("Photos that did not come down")[0]
    # The readiness check's own answers are still shown, and the list is said to be complete.
    assert "Its readiness check was asked 2 time(s): running x1, failed x1" in said
    assert "iCloud's readiness check did not pass, but the whole list was read and matched iCloud's total, so PhotoFlow counts the list as complete" in said
    assert "partial" not in text.lower()
    assert "none were recorded in the last check" in text
    # A short list keeps the old wording and says nothing of the proof.
    _write_log(config, [
        {"event": "sync.started"}, {"event": "run.started", "account": "Nora"}, *_listing_events(),
        {"event": "enumeration.partial_listing", "account": "Nora", "reason": "provider_partial_listing", "indexing": "running"},
        {"event": "sync.finished"},
    ])
    text = build_report(config, version="1.2.3", now=NOW)
    assert "Nora: iCloud would only give a partial list of the photos" in text
    assert "so PhotoFlow counts the list as complete" not in text


def test_the_listing_summary_and_failures_survive_more_log_than_one_report_reads(tmp_path: Path) -> None:
    """The regression: a check's listing lines sat past every window a report read, so both sections said nothing."""
    config = _config(tmp_path)
    _write_log(config, [
        {"event": "sync.started"}, {"event": "run.started", "account": "Nora"},
        *_listing_events(), _failed("EARLY.HEIC"),
        *_padding(40), {"event": "sync.finished"}, *_noise(LOG_LINES + 300),
    ])
    text = build_report(config, version="1.2.3", now=NOW)
    said = text.split("What iCloud said about each library")[1].split("Photos that did not come down")[0]
    assert "iCloud's own total: 5,000 photos and videos" in said and "it reached the end, after 50 page(s)" in said
    assert "nothing was recorded" not in said and "may be missing" not in said
    assert "EARLY.HEIC" in text.split("Photos that did not come down in the last check")[1].split("The log (newest")[0]


def test_a_log_bigger_than_the_scan_cap_says_its_list_may_be_short_instead_of_claiming_none(tmp_path: Path, monkeypatch) -> None:
    from photoflow import help_report

    monkeypatch.setattr(help_report, "_MAX_SCAN", 1024 * 1024)
    config = _config(tmp_path)
    # A failure, then far more log than one report scans, and no start of a check inside what is read.
    _write_log(config, [{"event": "sync.started"}, _failed("EARLY.HEIC"), *_padding(3)])
    lines = "\n".join(last_check_problems(config))
    assert "the start of the last check was not in the part that was read" in lines
    assert "none were found in the part that was read" in lines
    assert "none were recorded in the last check" not in lines
    # With failures in the part that is read, the counts are honest about being a floor.
    _write_log(config, [{"event": "sync.started"}, *_padding(3), _failed("LATE.HEIC"), *_listing_events()])
    lines = "\n".join(last_check_problems(config))
    assert "at least 1 photo(s) could not be downloaded" in lines and "LATE.HEIC" in lines
    assert "the first part of the last check may be missing here" in "\n".join(listing_summaries(config))
    # A check whose start is inside the scan is never called short, however large the log behind it.
    _write_log(config, [*_padding(3), {"event": "sync.started"}, _failed("A.HEIC"), *_listing_events()])
    assert "at least" not in "\n".join(last_check_problems(config))
    assert "may be missing" not in "\n".join(listing_summaries(config))


def test_a_log_read_whole_never_claims_to_be_short(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _write_log(config, [{"event": "sync.started"}, _failed("A.HEIC"), {"event": "sync.finished"}])
    lines = "\n".join(last_check_problems(config))
    assert "at least" not in lines and "1 photo(s) could not be downloaded" in lines


def test_a_download_in_a_later_program_start_is_the_check_after_a_sync_that_never_finished(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _write_log(config, [
        {"event": "sync.started", "run_id": "one"},
        {"event": "run.started", "run_id": "one", "account": "Nora"},
        {**_failed("ABANDONED.HEIC"), "run_id": "one"},
        # The program was closed here: no sync.finished. The next start downloads on its own.
        {"event": "run.started", "run_id": "two", "account": "Nora"},
        {**_failed("LATER.HEIC"), "run_id": "two"},
    ])
    lines = "\n".join(last_check_problems(config))
    assert "LATER.HEIC" in lines and "ABANDONED.HEIC" not in lines


def test_an_unfinished_syncs_own_downloads_still_belong_to_that_sync(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _write_log(config, [
        {"event": "sync.started", "run_id": "one"},
        {"event": "run.started", "run_id": "one", "account": "Nora"},
        {**_failed("A.HEIC"), "run_id": "one"},
        {"event": "run.started", "run_id": "one", "account": "primary"},
        {**_failed("B.HEIC", account="primary"), "run_id": "one"},
    ])
    lines = "\n".join(last_check_problems(config))
    assert "A.HEIC" in lines and "B.HEIC" in lines


# -- a log spread over rotated files -------------------------------------------------------


def _rotated(config: Config, stamp: str, events: list[dict]) -> None:
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    (config.audit_log_dir / f"photoflow.{stamp}.jsonl").write_text(
        "\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8"
    )


def test_a_check_that_spans_a_rotation_is_read_as_one_check(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _rotated(config, "20261101-000000", [{"event": "sync.started"}, _failed("EARLY.HEIC")])
    _write_log(config, [_failed("LATE.HEIC"), {"event": "sync.finished"}])
    lines = "\n".join(last_check_problems(config))
    assert "EARLY.HEIC" in lines and "LATE.HEIC" in lines


def test_a_check_in_the_active_file_does_not_pull_in_an_older_checks_failures(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _rotated(config, "20261101-000000", [{"event": "sync.started"}, _failed("OLD.HEIC"), {"event": "sync.finished"}])
    _write_log(config, [{"event": "sync.started"}, _failed("NEW.HEIC"), {"event": "sync.finished"}])
    lines = "\n".join(last_check_problems(config))
    assert "NEW.HEIC" in lines and "OLD.HEIC" not in lines


def test_the_log_tail_reaches_back_into_the_rotated_file_when_the_active_one_is_short(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _rotated(config, "20261101-000000", [{"event": "sync.started", "marker": f"older-{n}"} for n in range(5)])
    _write_log(config, [{"event": "sync.finished", "marker": "newest"}])
    text = build_report(config, version="1.2.3", now=NOW)
    tail = text.split("The log (newest")[1]
    assert "newest" in tail and "older-4" in tail and "older-0" in tail


def test_the_log_section_says_the_level_it_was_written_at_and_how_many_files_there_are(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _rotated(config, "20261101-000000", [{"event": "sync.started", "log_level": "detailed"}])
    _write_log(config, [{"event": "sync.finished"}])
    text = build_report(config, version="1.2.3", now=NOW)
    section = text.split("What the log holds")[1].split("What iCloud said")[0]
    assert "written at: detailed (every line is written)" in section
    assert "Log files: 2 (the current one and 1 older)" in section
    _write_log(config, [{"event": "sync.started"}, {"event": "sync.finished"}])
    section = build_report(config, version="1.2.3", now=NOW).split("What the log holds")[1].split("What iCloud said")[0]
    assert "not recorded" in section


def _library_scan(items: int, *, run: str = "scan") -> list[dict]:
    """What a library scan writes: one line per file, long paths, and a lot of them."""
    return [
        {"event": "library.item", "run_id": run, "path": f"C:/Example/someone/OneDrive/Pictures/Trip/2019/IMG_{n:06d}.JPG",
         "outcome": "unreadable", "message": "x" * 120}
        for n in range(items)
    ]


def test_the_listing_lines_survive_many_library_scans_written_after_the_check(tmp_path: Path) -> None:
    """The owner's baseline report: a sync, then hours of library scans, and the report said nothing was recorded."""
    config = _config(tmp_path)
    _write_log(config, [
        {"event": "sync.started"}, {"event": "run.started", "account": "Nora"}, *_listing_events(), _failed("EARLY.HEIC"),
        {"event": "sync.finished"},
        *_library_scan(60000, run="a"), {"event": "library.finished", "status": "incomplete"},
        *_library_scan(60000, run="b"), {"event": "library.finished", "status": "incomplete"},
    ])
    assert (config.audit_log_dir / "photoflow.jsonl").stat().st_size > 20 * 1024 * 1024
    text = build_report(config, version="1.2.3", now=NOW)
    said = text.split("What iCloud said about each library")[1].split("Photos that did not come down")[0]
    assert "iCloud's own total: 5,000 photos and videos" in said and "nothing was recorded" not in said
    assert "EARLY.HEIC" in text.split("Photos that did not come down in the last check")[1].split("The log (newest")[0]
    assert "larger than a report reads" not in said


def test_a_log_too_big_to_scan_never_says_nothing_was_recorded(tmp_path: Path, monkeypatch) -> None:
    from photoflow import help_report

    monkeypatch.setattr(help_report, "_MAX_SCAN", 1024 * 1024)
    config = _config(tmp_path)
    _write_log(config, [{"event": "sync.started"}, *_listing_events(), *_library_scan(8000)])
    lines = "\n".join(listing_summaries(config))
    assert "nothing was recorded" not in lines
    assert "start of the last check was not in the part that was read" in lines and "could not be found here" in lines


def test_the_backward_reader_finds_exactly_the_wanted_lines_across_any_chunk_boundary(tmp_path: Path) -> None:
    from photoflow import help_report

    wanted = [
        {"event": "sync.started", "n": 0},
        {"event": "enumeration.listing_summary", "account": "Nora", "read": 3, "pad": "é" * 40},
        _failed("A.HEIC"),
        {"event": "provider.library_count", "account": "Nora", "ok": True, "server_count": 3},
        {"event": "sync.finished"},
    ]
    noise = [
        {"event": "library.item", "message": "asset.failed sync.started in a file name"},  # names a wanted event, is not one
        {"event": "variants.item", "pad": "x" * 70},
    ]
    events = []
    for index, record in enumerate(wanted):
        events += [dict(noise[n % 2], n=n) for n in range(index * 7 + 3)] + [record]
    events += [dict(noise[1], n=n) for n in range(5)]
    path = tmp_path / "audit.jsonl"
    path.write_bytes(b"\n".join(json.dumps(event).encode() for event in events) + b"\n\xff\xfe broken line asset.failed\n" + json.dumps(wanted[-1]).encode())
    for chunk in (64, 97, 211, 1000, 4096, 4 * 1024 * 1024):
        found = [record for records, _ in help_report._interesting_lines_backwards(path, chunk=chunk) for record in records]
        assert [record["event"] for record in found[::-1]][:-1] == [w["event"] for w in wanted], chunk
        assert found[0]["event"] == "sync.finished"
