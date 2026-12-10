"""`photoflow import-local`, `duplicates` and `local-only`: a synthetic local tree in the one catalog.

Every test builds a folder of crafted files under tmp, imports it as a
local source, and where the scenario needs an iCloud side stages the same
or other bytes through `run_download` with the offline fake into a second
source of the same catalog. The staged copies, the `files` rows, the local
inventory, the duplicate marks, the audit lines, the run rows, the library
after `dates` and `place`, and the listings are all asserted. The source
folder is read only throughout: the tests check that nothing under it was
created, changed or removed.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import stat as stat_module
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

import pytest

from photoflow import local as local_module
from photoflow.catalog import SCHEMA_VERSION, Catalog, PlacementTotals, calculate_hash
from photoflow.cli import ConfigError, load_config, main, run_download, run_status
from photoflow.coverage import CoverageRecord
from photoflow.dates import run_dates
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.icloud.fake import FakeSource, make_record_pair
from photoflow.local import (
    OUTCOME_ALREADY_RECORDED,
    OUTCOME_COLLISION,
    OUTCOME_SKIPPED,
    OUTCOME_STAGED,
    OUTCOME_UNCHANGED,
    OUTCOME_UNREADABLE,
    list_duplicates,
    list_local_only,
    local_staging_name,
    run_import_local,
)
from photoflow.place import OUTCOME_DUPLICATE, run_place, summary_line
from synthetic_media import heic_bytes, jpeg_bytes, mov_bytes, tiff_bytes

CONFIG_TEMPLATE = """
[paths]
staging_root = "{root}/staging"
catalog = "{root}/catalog.sqlite"
audit_log_dir = "{root}/logs"

[period]
timezone = "America/Chicago"
book_year_start_month = 4
book_year_start_day = 1
default = "last-month"

[[accounts]]
name = "primary"
apple_id = "someone@example.invalid"
session_dir = "{root}/sessions/primary"

[[local_sources]]
name = "exports"
path = "{root}/source"
{extra}
"""

ASSET_DATE = datetime(2025, 4, 12, 12, tzinfo=UTC)
AGREEING_EXIF = "2025:04:12 07:00:00"
AGREEING_QT = "2025-04-12T06:59:58-0500"


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def emit(self, event: str, fields: Mapping[str, object]) -> None:
        self.events.append((event, dict(fields)))

    def of(self, event: str) -> list[dict[str, object]]:
        return [fields for name, fields in self.events if name == event]

    def items(self, outcome: str | None = None) -> list[dict[str, object]]:
        return [f for f in self.of("local.item") if outcome is None or f["outcome"] == outcome]


def write_config(tmp_path: Path, extra: str = "") -> Path:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TEMPLATE.format(root=tmp_path.as_posix(), extra=extra), encoding="utf-8")
    return path


@pytest.fixture
def config(tmp_path: Path):
    return load_config(write_config(tmp_path))


@pytest.fixture
def catalog(config):
    with Catalog(config.catalog_path) as catalog:
        yield catalog


def high_heic(identifier: str | None = None) -> bytes:
    return heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF, offset_original="-05:00", content_identifier=identifier))


def high_jpeg(seed: bytes = b"") -> bytes:
    return jpeg_bytes(tiff_bytes(datetime_original=AGREEING_EXIF, offset_original="-05:00")) + seed


def build_tree(root: Path, files: dict[str, bytes]) -> dict[str, Path]:
    out: dict[str, Path] = {}
    for relative, data in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        out[relative] = path
    return out


def snapshot(root: Path) -> dict[str, tuple[int, int, str]]:
    """Every entry under `root` with size, mtime (ns) and hash, for the read-only assertion."""
    out: dict[str, tuple[int, int, str]] = {}
    for path in sorted(root.rglob("*")):
        st = path.lstat()
        digest = calculate_hash(path) if path.is_file() else ""
        out[path.relative_to(root).as_posix()] = (st.st_size, st.st_mtime_ns, digest)
    return out


def import_local(config, catalog, *, source: str = "exports", sink=None, full_hash: bool = False):
    sink = sink or RecordingSink()
    stream = io.StringIO()
    report = run_import_local(
        config, source_name=source, sink=sink, catalog=catalog, stream=stream, full_hash=full_hash
    )
    return report, sink, stream.getvalue()


def stage_icloud(config, catalog, files: dict[str, bytes], *, live: dict[str, bytes] | None = None, filenames=None):
    live = live or {}
    filenames = filenames or {}
    records = [
        make_record_pair(
            asset_id,
            asset_date=ASSET_DATE,
            filename=filenames.get(asset_id, f"IMG_{asset_id}.HEIC"),
            url=f"https://example.invalid/{asset_id}",
            byte_size=len(data),
            with_video_complement=asset_id in live,
            complement_url=f"https://example.invalid/{asset_id}.mov",
            complement_size=len(live.get(asset_id, b"")),
        )
        for asset_id, data in files.items()
    ]
    payloads = {f"https://example.invalid/{a}": d for a, d in files.items()}
    payloads.update({f"https://example.invalid/{a}.mov": d for a, d in live.items()})
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    return run_download(
        config,
        account_name="primary",
        period_spec="2025-04",
        limit=None,
        full_inventory=False,
        sink=RecordingSink(),
        index=catalog,
        coverage=CoverageRecord(config.audit_log_dir / "coverage-primary.json"),
        open_source=lambda **_: FakeSource(records, payloads=payloads),
        password_provider=lambda: "unused",
        stream=io.StringIO(),
    )


def dates(config, catalog, account: str):
    return run_dates(config, account_name=account, sink=RecordingSink(), catalog=catalog, stream=io.StringIO())


def place(config, catalog, account: str, sink=None):
    sink = sink or RecordingSink()
    report = run_place(config, account_name=account, sink=sink, catalog=catalog, stream=io.StringIO())
    return report, sink


def library_files(config) -> list[Path]:
    root = config.library_root
    return sorted(p for p in root.rglob("*") if p.is_file()) if root.exists() else []


def staging_files(config, source: str = "exports") -> list[Path]:
    folder = config.staging_root / source
    return sorted(p for p in folder.rglob("*") if p.is_file()) if folder.exists() else []


# ----------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------


def test_a_local_source_is_configured_by_name_and_path_beside_the_accounts(config, tmp_path: Path) -> None:
    assert [s.name for s in config.local_sources] == ["exports"]
    assert config.local_source("exports").path == tmp_path / "source"
    assert config.source("exports").kind == "local" and config.source("primary").kind == "icloud"
    assert config.source_names() == ["primary", "exports"]
    with pytest.raises(ConfigError, match="no local source named 'primary'"):
        config.local_source("primary")
    with pytest.raises(ConfigError, match="no account or local source named 'nope'"):
        config.source("nope")


def test_a_config_without_local_sources_still_loads(tmp_path: Path) -> None:
    text = CONFIG_TEMPLATE.format(root=tmp_path.as_posix(), extra="")
    head = text[: text.index("[[local_sources]]")]
    (tmp_path / "config.toml").write_text(head, encoding="utf-8")
    config = load_config(tmp_path / "config.toml")
    assert config.local_sources == () and config.source_names() == ["primary"]


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ('[[local_sources]]\nname = "primary"\npath = "{root}/other"\n', "already used by an account"),
        ('[[local_sources]]\nname = "exports"\npath = "{root}/other"\n', "already used by an account or another"),
        ('[[local_sources]]\nname = "bad name"\npath = "{root}/other"\n', "may only use letters"),
        ('[[local_sources]]\nname = "staged"\npath = "{root}/staging/exports"\n', "staging_root"),
        ('[[local_sources]]\nname = "lib"\npath = "{root}/library"\n', "library_root"),
        ('[[local_sources]]\nname = "whole"\npath = "{root}"\n', "must be separate folders"),
        ('[[local_sources]]\nname = "nopath"\n', "missing a non-empty 'path'"),
    ],
)
def test_bad_local_source_entries_are_refused(tmp_path: Path, extra: str, message: str) -> None:
    path = write_config(tmp_path, extra=extra.format(root=tmp_path.as_posix()))
    with pytest.raises(ConfigError, match=message):
        load_config(path)


def test_nesting_is_refused_whatever_the_case_of_the_letters(tmp_path: Path) -> None:
    extra = f'[[local_sources]]\nname = "shout"\npath = "{tmp_path.as_posix().upper()}/STAGING/x"\n'
    with pytest.raises(ConfigError, match="staging_root"):
        load_config(write_config(tmp_path, extra=extra))


@pytest.mark.parametrize(
    "spelling",
    [
        "{root}/work/../source/staging",  # a parent component
        "{root}/alias/staging",  # a symlink alias of the source folder
        "{relative}/staging",  # a relative path, judged from the working directory
    ],
)
def test_a_staging_root_that_really_sits_in_the_source_is_refused_before_anything_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    source = tmp_path / "source"
    build_tree(source, {"photo.jpg": high_jpeg(b"photo")})
    (tmp_path / "work").mkdir()
    (tmp_path / "alias").symlink_to(source, target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    before = snapshot(source)
    text = CONFIG_TEMPLATE.format(root=tmp_path.as_posix(), extra="").replace(
        f'staging_root = "{tmp_path.as_posix()}/staging"',
        'staging_root = "' + spelling.format(root=tmp_path.as_posix(), relative="source") + '"',
    )
    (tmp_path / "config.toml").write_text(text, encoding="utf-8")

    with pytest.raises(ConfigError, match="staging_root"):
        load_config(tmp_path / "config.toml")
    stream = io.StringIO()
    code = main(["--config", str(tmp_path / "config.toml"), "import-local", "--source", "exports"], stream=stream)
    assert code != 0
    assert "must be separate folders" in stream.getvalue()
    assert snapshot(source) == before
    assert sorted(p.name for p in source.iterdir()) == ["photo.jpg"]


def test_on_windows_a_drive_path_is_resolved_against_the_filesystem_not_by_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the target runtime the host can resolve `C:/...` itself, junctions included, so it does."""
    from photoflow import cli as cli_module

    # On a POSIX host `C:/...` is a relative path, so it resolves under the working
    # directory. Pin that directory: the checkout path must not leak into the check
    # (CI runs from a folder that itself contains `/work/`).
    monkeypatch.chdir(tmp_path)
    # Built before the monkeypatch: pathlib picks its flavour from os.name at construction.
    spelled = Path("C:/Example/s/work/../Pictures")
    source, staging = Path("C:/Example/s/Pictures"), Path("C:/Example/s/work/../Pictures/staging")
    expected = spelled.resolve().as_posix().casefold()
    assert cli_module._real_form(spelled) == "c:/example/s/pictures"
    monkeypatch.setattr(cli_module.os, "name", "nt")
    resolved = cli_module._real_form(spelled)
    assert resolved == expected
    assert resolved == (tmp_path.resolve() / "c:/example/s/pictures").as_posix().casefold()
    assert cli_module._nested(source, staging)


def test_a_catalog_or_log_folder_inside_the_source_is_refused(tmp_path: Path) -> None:
    for key, value in (("catalog", "source/cat.sqlite"), ("audit_log_dir", "work/../source/logs")):
        text = CONFIG_TEMPLATE.format(root=tmp_path.as_posix(), extra="")
        line = next(l for l in text.splitlines() if l.startswith(f"{key} = "))
        text = text.replace(line, f'{key} = "{tmp_path.as_posix()}/{value}"')
        (tmp_path / "config.toml").write_text(text, encoding="utf-8")
        with pytest.raises(ConfigError, match=f"{key}.*is inside"):
            load_config(tmp_path / "config.toml")
    # The source under the log folder is fine: logs are written beside it, not in it.
    text = CONFIG_TEMPLATE.format(root=tmp_path.as_posix(), extra="")
    line = next(l for l in text.splitlines() if l.startswith("audit_log_dir = "))
    (tmp_path / "config.toml").write_text(text.replace(line, f'audit_log_dir = "{tmp_path.as_posix()}"'), encoding="utf-8")
    assert load_config(tmp_path / "config.toml").audit_log_dir == tmp_path


def test_a_windows_source_path_loads_on_a_posix_host(tmp_path: Path) -> None:
    path = write_config(tmp_path, extra='[[local_sources]]\nname = "onedrive"\npath = "D:\\\\Pictures\\\\Camera Roll"\n')
    config = load_config(path)
    assert config.local_source("onedrive").path.as_posix() == "D:/Pictures/Camera Roll"


# ----------------------------------------------------------------------
# The import
# ----------------------------------------------------------------------


def test_a_first_import_hashes_every_photo_and_video_and_stages_a_copy_with_one_audit_line_each(config, catalog, tmp_path: Path) -> None:
    source = tmp_path / "source"
    photo, video, other = high_jpeg(b"1"), mov_bytes(creationdate=AGREEING_QT), b"not a photo"
    build_tree(source, {"2019/IMG_0001.JPG": photo, "2019/clip.MOV": video, "notes.txt": other, ".DS_Store": b"x"})
    before = snapshot(source)

    report, sink, text = import_local(config, catalog)

    assert report.status is RunStatus.OK and report.exit_code is ExitCode.OK
    assert (report.seen, report.hashed, report.staged, report.skipped) == (4, 2, 2, 2)
    assert "exports: import-local ok (seen 4, hashed 2, unchanged 0, staged 2, already recorded 0" in text
    # One audit line per file visited, media or not.
    assert len(sink.items()) == 4
    outcomes = {f["relative_path"]: f["outcome"] for f in sink.items()}
    assert outcomes == {
        "2019/IMG_0001.JPG": OUTCOME_STAGED,
        "2019/clip.MOV": OUTCOME_STAGED,
        "notes.txt": OUTCOME_SKIPPED,
        ".DS_Store": OUTCOME_SKIPPED,
    }
    reasons = {f["relative_path"]: f["reason"] for f in sink.items(OUTCOME_SKIPPED)}
    assert reasons == {"notes.txt": "not_media", ".DS_Store": "hidden"}
    # The asset id is the bytes, never the path.
    rows = {c.asset_id: c for c in catalog.copies_for_account("exports")}
    assert set(rows) == {calculate_hash(source / "2019/IMG_0001.JPG"), calculate_hash(source / "2019/clip.MOV")}
    for copy in rows.values():
        assert copy.sha256 == copy.asset_id and copy.role == "original"
        assert Path(copy.path).is_file() and calculate_hash(copy.path) == copy.sha256
        assert Path(copy.path).parent == config.staging_root / "exports"
    staged_names = sorted(p.name for p in staging_files(config))
    assert staged_names == sorted(
        [local_staging_name("IMG_0001.JPG", calculate_hash(source / "2019/IMG_0001.JPG")),
         local_staging_name("clip.MOV", calculate_hash(source / "2019/clip.MOV"))]
    )
    assert staged_names[0].endswith(".jpg") or staged_names[0].endswith(".mov")
    # The inventory remembers where each asset was seen.
    inventory = {e.relative_path: e for e in catalog.local_inventory_for("exports")}
    assert set(inventory) == {"2019/IMG_0001.JPG", "2019/clip.MOV"}
    assert inventory["2019/IMG_0001.JPG"].asset_id == calculate_hash(source / "2019/IMG_0001.JPG")
    assert inventory["2019/IMG_0001.JPG"].byte_size == len(photo)
    # The run row.
    run = catalog.last_successful_run("exports", "local")
    assert run is not None and run.kind == "local" and run.period == source.as_posix()
    assert run.counts["staged"] == 2 and run.counts["hashed"] == 2
    assert catalog.last_successful_run("exports") is None  # no download ever
    # The source folder is untouched.
    assert snapshot(source) == before
    assert not list(source.rglob("*.partial"))


def test_a_rerun_adds_nothing_twice_and_a_moved_file_is_the_same_asset(config, catalog, tmp_path: Path) -> None:
    source = tmp_path / "source"
    build_tree(source, {"a/IMG_0001.JPG": high_jpeg(b"1"), "a/IMG_0002.JPG": high_jpeg(b"2")})
    first, _, _ = import_local(config, catalog)
    assert first.staged == 2
    rows_before = {c.id: c for c in catalog.copies_for_account("exports")}

    second, sink, _ = import_local(config, catalog)
    assert (second.staged, second.already_recorded, second.hashed, second.unchanged) == (0, 0, 0, 2)
    assert {f["outcome"] for f in sink.items()} == {OUTCOME_UNCHANGED}
    assert {c.id: c for c in catalog.copies_for_account("exports")} == rows_before
    assert len(staging_files(config)) == 2

    # Move one file to a new folder and name; the bytes are the identity.
    moved = source / "b" / "renamed.jpg"
    moved.parent.mkdir()
    (source / "a/IMG_0002.JPG").rename(moved)
    third, sink, _ = import_local(config, catalog)
    assert (third.staged, third.already_recorded, third.unchanged, third.gone) == (0, 1, 1, 1)
    assert {c.id: c for c in catalog.copies_for_account("exports")} == rows_before
    assert len(staging_files(config)) == 2
    inventory = {e.relative_path: e for e in catalog.local_inventory_for("exports")}
    assert inventory["b/renamed.jpg"].asset_id == inventory["a/IMG_0002.JPG"].asset_id
    assert inventory["a/IMG_0002.JPG"].gone_at is not None and inventory["b/renamed.jpg"].gone_at is None
    assert catalog.local_totals("exports", ["primary"]).seen == 2
    assert catalog.local_totals("exports", ["primary"]).gone == 1


def test_a_changed_file_is_a_new_asset_and_the_old_row_keeps_its_history(config, catalog, tmp_path: Path) -> None:
    source = tmp_path / "source"
    build_tree(source, {"IMG_0001.JPG": high_jpeg(b"v1")})
    import_local(config, catalog)
    dates(config, catalog, "exports")
    (old,) = catalog.copies_for_account("exports")
    assert catalog.current_date_for(old) is not None

    (source / "IMG_0001.JPG").write_bytes(high_jpeg(b"v2, edited"))
    report, sink, _ = import_local(config, catalog)
    assert (report.staged, report.already_recorded) == (1, 0)
    rows = {c.asset_id: c for c in catalog.copies_for_account("exports")}
    assert len(rows) == 2 and old.asset_id in rows
    assert rows[old.asset_id] == old  # untouched: same path, same hash, same id
    assert Path(old.path).is_file() and calculate_hash(old.path) == old.sha256
    assert catalog.current_date_for(old) is not None  # its history stays
    new = rows[calculate_hash(source / "IMG_0001.JPG")]
    assert new.id != old.id and Path(new.path).is_file()
    # Two staged names from one original name differ in the hash fragment.
    assert Path(new.path).name != Path(old.path).name
    # The inventory shows the path with its new bytes; the old asset has no present path.
    (entry,) = catalog.local_inventory_for("exports")
    assert entry.asset_id == new.asset_id and entry.gone_at is None
    assert catalog.local_paths_for_asset("exports", old.asset_id) == []
    assert catalog.local_totals("exports", ["primary"]).assets == 1


def test_identical_bytes_in_two_folders_of_one_source_are_one_asset(config, catalog, tmp_path: Path) -> None:
    source = tmp_path / "source"
    data = high_jpeg(b"same")
    build_tree(source, {"a/one.jpg": data, "b/two.jpg": data})
    report, sink, _ = import_local(config, catalog)
    assert (report.hashed, report.staged, report.already_recorded) == (2, 1, 1)
    assert len(catalog.copies_for_account("exports")) == 1
    assert len(catalog.local_inventory_for("exports")) == 2
    assert catalog.local_totals("exports", ["primary"]).assets == 1


def test_a_crash_between_the_row_and_the_install_is_restored_on_the_rerun(config, catalog, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "source"
    build_tree(source, {"IMG_0001.JPG": high_jpeg(b"1"), "IMG_0002.JPG": high_jpeg(b"2")})
    real = local_module._install
    calls = {"n": 0}

    def crash_after_second_record(partial, dest, sha256):
        # The row is recorded and the verified partial is on disk; the
        # process dies before the rename.
        calls["n"] += 1
        if calls["n"] == 2:
            raise KeyboardInterrupt
        return real(partial, dest, sha256)

    monkeypatch.setattr(local_module, "_install", crash_after_second_record)
    with pytest.raises(KeyboardInterrupt):
        import_local(config, catalog)
    # Two rows, one file: the second row names a staged path nothing is at.
    rows = catalog.copies_for_account("exports")
    assert len(rows) == 2
    missing = [c for c in rows if not Path(c.path).exists()]
    assert len(missing) == 1
    run = catalog.last_run("exports", "local")
    assert run is not None and run.status == "incomplete" and run.counts == {"interrupted": True}
    # The dead run's partial stays for verify to report; nothing is at the staged name.
    assert len(list(config.staging_root.rglob("*.partial"))) == 1

    monkeypatch.setattr(local_module, "_install", real)
    report, sink, _ = import_local(config, catalog)
    assert (report.staged, report.restored, report.already_recorded, report.unchanged) == (1, 1, 0, 1)
    restored = [f for f in sink.items(OUTCOME_STAGED)]
    assert len(restored) == 1 and restored[0]["restored"] is True and restored[0]["reason"] == "restored"
    assert restored[0]["path"] == missing[0].path
    assert {c.id for c in catalog.copies_for_account("exports")} == {c.id for c in rows}
    for copy in catalog.copies_for_account("exports"):
        assert calculate_hash(copy.path) == copy.sha256
    assert len([p for p in staging_files(config) if not p.name.endswith(".partial")]) == 2

    third, _, _ = import_local(config, catalog)
    assert (third.staged, third.already_recorded, third.unchanged) == (0, 0, 2)


def test_a_file_that_changes_during_the_copy_gets_no_row_and_is_staged_on_the_rerun(config, catalog, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "source"
    build_tree(source, {"IMG_0001.JPG": high_jpeg(b"v1")})
    real = local_module._write_partial

    def rewrite_then_copy(src, dest, sha256):
        # Still syncing: the bytes change between the walk's hash and the copy.
        src.write_bytes(high_jpeg(b"v2, still syncing"))
        return real(src, dest, sha256)

    monkeypatch.setattr(local_module, "_write_partial", rewrite_then_copy)
    report, sink, text = import_local(config, catalog)
    assert report.status is RunStatus.INCOMPLETE and report.unreadable == 1 and report.staged == 0
    item = sink.items(OUTCOME_UNREADABLE)[0]
    assert item["reason"] == "source_changed" and "changed while it was being copied" in item["message"]
    assert catalog.copies_for_account("exports") == []  # no phantom row
    assert staging_files(config) == [] and not list(config.staging_root.rglob("*.partial"))

    monkeypatch.setattr(local_module, "_write_partial", real)
    report, _, _ = import_local(config, catalog)
    assert report.status is RunStatus.OK and report.staged == 1
    (row,) = catalog.copies_for_account("exports")
    assert row.sha256 == calculate_hash(source / "IMG_0001.JPG")
    assert dates(config, catalog, "exports").unreadable == 0
    assert catalog.local_totals("exports", ["primary"]).assets == 1


def test_a_read_only_original_makes_a_writable_staged_copy_that_place_can_delete(config, catalog, tmp_path: Path) -> None:
    source = tmp_path / "source"
    build_tree(source, {"disc/IMG_0001.JPG": high_jpeg(b"from a cd")})
    original = source / "disc/IMG_0001.JPG"
    original.chmod(0o444)
    try:
        report, _, _ = import_local(config, catalog)
        assert report.staged == 1
        (copy,) = catalog.copies_for_account("exports")
        staged = Path(copy.path)
        assert staged.stat().st_mode & stat_module.S_IWUSR, "the staged copy must be writable"
        # The mtime still comes across, since dates reads it as its weakest candidate.
        assert staged.stat().st_mtime_ns == original.stat().st_mtime_ns
        dates(config, catalog, "exports")
        placed, _ = place(config, catalog, "exports")
        assert placed.placed == 1 and placed.failed == 0
        assert not staged.exists() and len(library_files(config)) == 1
        assert original.read_bytes() == high_jpeg(b"from a cd")
    finally:
        original.chmod(0o644)


def test_a_modified_staged_copy_is_reported_and_never_overwritten(config, catalog, tmp_path: Path) -> None:
    source = tmp_path / "source"
    build_tree(source, {"IMG_0001.JPG": high_jpeg(b"1")})
    import_local(config, catalog)
    (copy,) = catalog.copies_for_account("exports")
    Path(copy.path).write_bytes(b"edited in place by somebody")
    report, sink, text = import_local(config, catalog)
    assert report.status is RunStatus.INCOMPLETE and report.failed == 1 and report.staged == 0
    item = [f for f in sink.items() if f["outcome"] == "failed"][0]
    assert item["reason"] == "destination_modified" and item["path"] == copy.path
    assert Path(copy.path).read_bytes() == b"edited in place by somebody"
    assert catalog.copies_for_account("exports") == [copy]
    assert not list(config.staging_root.rglob("*.partial"))


def test_an_interrupt_mid_walk_keeps_what_landed_and_marks_nothing_gone(config, catalog, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "source"
    build_tree(source, {"a.jpg": high_jpeg(b"a"), "b.jpg": high_jpeg(b"b"), "c.jpg": high_jpeg(b"c")})
    import_local(config, catalog)
    (source / "a.jpg").unlink()
    real = local_module._visit
    seen = {"n": 0}

    def interrupt_on_second(*args, **kwargs):
        seen["n"] += 1
        if seen["n"] == 2:
            raise KeyboardInterrupt
        return real(*args, **kwargs)

    monkeypatch.setattr(local_module, "_visit", interrupt_on_second)
    with pytest.raises(KeyboardInterrupt):
        import_local(config, catalog)
    # The incomplete walk did not call a.jpg gone.
    assert all(e.gone_at is None for e in catalog.local_inventory_for("exports"))
    monkeypatch.setattr(local_module, "_visit", real)
    report, _, _ = import_local(config, catalog)
    assert report.gone == 1 and report.unchanged == 2
    assert len(catalog.copies_for_account("exports")) == 3  # the copy of a.jpg is kept


def test_a_read_only_source_folder_is_imported_and_nothing_is_written_there(config, catalog, tmp_path: Path) -> None:
    source = tmp_path / "source"
    build_tree(source, {"sub/IMG_0001.JPG": high_jpeg(b"1"), "clip.mov": mov_bytes(creationdate=AGREEING_QT)})
    before = snapshot(source)
    folders = [source, source / "sub"]
    for folder in folders:
        folder.chmod(stat_module.S_IRUSR | stat_module.S_IXUSR)
    try:
        report, _, _ = import_local(config, catalog)
        assert report.status is RunStatus.OK and report.staged == 2
        assert snapshot(source) == before
        second, _, _ = import_local(config, catalog)
        assert second.unchanged == 2 and second.hashed == 0
        assert snapshot(source) == before
    finally:
        for folder in folders:
            folder.chmod(0o755)
    assert len(staging_files(config)) == 2


def test_an_unreadable_file_and_an_unlistable_folder_make_the_run_incomplete_and_mark_nothing_gone(config, catalog, tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads everything")
    source = tmp_path / "source"
    build_tree(source, {"ok.jpg": high_jpeg(b"ok"), "secret.jpg": high_jpeg(b"s"), "locked/inside.jpg": high_jpeg(b"i")})
    import_local(config, catalog)
    (source / "ok.jpg").unlink()
    (source / "secret.jpg").chmod(0)
    (source / "locked").chmod(0)
    try:
        # Fast mode: `secret.jpg` still matches its recorded size and mtime, so
        # nothing is read and only the unlistable folder is a problem.
        fast, fast_sink, fast_text = import_local(config, catalog)
        assert fast.status is RunStatus.INCOMPLETE and fast.exit_code is ExitCode.INCOMPLETE
        assert (fast.unchanged, fast.unreadable, fast.folders_unreadable, fast.gone) == (1, 0, 1, 0)
        assert fast_sink.items(OUTCOME_UNCHANGED)[0]["relative_path"] == "secret.jpg"
        assert fast_sink.of("local.folder_unreadable")[0]["path"].endswith("/locked")
        assert "1 folder(s) could not be listed" in fast_text
        assert all(e.gone_at is None for e in catalog.local_inventory_for("exports"))
        assert catalog.last_run("exports", "local").status == "incomplete"

        # Full-hash mode reads the bytes, so the same file is `unreadable`.
        report, sink, text = import_local(config, catalog, full_hash=True)
    finally:
        (source / "secret.jpg").chmod(0o644)
        (source / "locked").chmod(0o755)
    assert report.status is RunStatus.INCOMPLETE and report.exit_code is ExitCode.INCOMPLETE
    assert report.unreadable == 1 and report.folders_unreadable == 1 and report.gone == 0
    assert sink.items(OUTCOME_UNREADABLE)[0]["relative_path"] == "secret.jpg"
    assert sink.of("local.folder_unreadable")[0]["path"].endswith("/locked")
    assert "1 folder(s) could not be listed; 1 file(s) could not be read" in text
    assert all(e.gone_at is None for e in catalog.local_inventory_for("exports"))
    assert catalog.last_run("exports", "local").status == "incomplete"


def test_a_missing_source_folder_is_an_incomplete_run_not_a_crash(config, catalog) -> None:
    report, sink, text = import_local(config, catalog)
    assert report.status is RunStatus.INCOMPLETE
    assert "is not there, or is not a folder" in text
    assert sink.of("local.folder_unreadable")


def test_a_stranger_at_the_staged_name_is_a_collision_never_overwritten(config, catalog, tmp_path: Path) -> None:
    source = tmp_path / "source"
    data = high_jpeg(b"1")
    build_tree(source, {"IMG_0001.JPG": data})
    staged = config.staging_root / "exports" / local_staging_name("IMG_0001.JPG", calculate_hash(source / "IMG_0001.JPG"))
    staged.parent.mkdir(parents=True)
    staged.write_bytes(b"somebody else's file")
    report, sink, _ = import_local(config, catalog)
    assert report.status is RunStatus.INCOMPLETE and report.collisions == 1
    assert sink.items(OUTCOME_COLLISION)[0]["path"] == staged.as_posix()
    assert staged.read_bytes() == b"somebody else's file"
    assert catalog.copies_for_account("exports") == []


def test_symlinks_and_partials_are_skipped_not_followed(config, catalog, tmp_path: Path) -> None:
    source = tmp_path / "source"
    build_tree(source, {"real.jpg": high_jpeg(b"1"), "x.jpg.partial": b"half"})
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(high_jpeg(b"outside"))
    (source / "link.jpg").symlink_to(outside)
    (source / "linkdir").symlink_to(tmp_path / "elsewhere")
    report, sink, _ = import_local(config, catalog)
    # The dangling folder link is listed as a file by the walk and skipped as the link it is.
    assert report.staged == 1 and report.skipped == 3
    reasons = {f["relative_path"]: f["reason"] for f in sink.items(OUTCOME_SKIPPED)}
    assert reasons == {"link.jpg": "symlink", "linkdir": "symlink", "x.jpg.partial": "partial"}
    assert len(catalog.copies_for_account("exports")) == 1


def test_the_staging_name_keeps_the_original_name_and_a_hash_fragment() -> None:
    sha = "0123456789abcdef" * 4
    assert local_staging_name("IMG_0001.JPG", sha) == "IMG_0001-0123456.jpg"
    assert local_staging_name("holiday photo: 2019.heic", sha) == "holiday_photo__2019-0123456.heic"
    assert local_staging_name("noext", sha) == "noext-0123456"
    assert local_staging_name("...", sha) == "0123456.bin"
    assert local_staging_name("IMG_0001.JPG", sha, length=16) == "IMG_0001-0123456789abcdef.jpg"


# ----------------------------------------------------------------------
# Cross-source duplicates, dates and place
# ----------------------------------------------------------------------


def test_identical_files_in_a_local_source_and_an_icloud_account_land_once_in_the_library(config, catalog, tmp_path: Path) -> None:
    shared = high_heic()
    local_only = high_jpeg(b"only here")
    stage_icloud(config, catalog, {"A": shared, "B": high_jpeg(b"icloud only")})
    build_tree(tmp_path / "source", {"old/IMG_0001.HEIC": shared, "old/IMG_0009.JPG": local_only})

    report, sink, _ = import_local(config, catalog)
    assert report.staged == 2 and report.duplicates == 1
    dup_line = [f for f in sink.items(OUTCOME_STAGED) if f["relative_path"] == "old/IMG_0001.HEIC"][0]
    assert dup_line["duplicate_of"] == catalog.copies_for_source("primary", "A")[0].path
    # Both rows stay: every copy preserved, grouped by the bytes.
    groups = catalog.duplicate_groups()
    assert len(groups) == 1 and {c.account for c in groups[0]} == {"primary", "exports"}
    assert len(staging_files(config, "primary")) == 2 and len(staging_files(config)) == 2

    for name in ("primary", "exports"):
        assert dates(config, catalog, name).status is RunStatus.OK
    primary_report, _ = place(config, catalog, "primary")
    assert primary_report.placed == 2 and primary_report.duplicates == 0
    local_report, place_sink = place(config, catalog, "exports")
    assert (local_report.placed, local_report.duplicates, local_report.held) == (1, 1, 0)
    assert local_report.status is RunStatus.OK

    # One library file for the shared bytes, one for each of the others.
    files = library_files(config)
    assert len(files) == 3
    hashes = sorted(calculate_hash(p) for p in files)
    assert hashes == sorted({calculate_hash(p) for p in files})
    local_rows = {c.sha256: c for c in catalog.copies_for_account("exports")}
    shared_hash = next(h for h in local_rows if h == groups[0][0].sha256)
    dup_row = local_rows[shared_hash]
    mark = catalog.current_duplicate_for(dup_row)
    assert mark is not None
    primary_shared = catalog.copies_for_source("primary", "A")[0]
    assert mark.duplicate_of == primary_shared.id and mark.library_path == primary_shared.path
    assert Path(dup_row.path).is_file() and Path(dup_row.path).parent == config.staging_root / "exports"
    assert not catalog.is_placed(dup_row)
    item = [f for f in place_sink.of("place.item") if f["file_id"] == dup_row.id][0]
    assert item["outcome"] == OUTCOME_DUPLICATE and item["reason"] == "library_has_bytes"
    assert item["dest_path"] == primary_shared.path
    assert catalog.placement_totals("exports") == PlacementTotals(placed=1, held=0, pending=0, duplicates=1)
    assert catalog.unplaced_files("exports") == []

    # A rerun of place moves nothing more and marks nothing more.
    again, _ = place(config, catalog, "exports")
    assert (again.candidates, again.placed, again.duplicates) == (0, 0, 0)
    assert len(library_files(config)) == 3

    # The listings.
    stream = io.StringIO()
    assert list_duplicates(config, source_name=None, catalog=catalog, stream=stream) == 1
    text = stream.getvalue()
    assert text.startswith("== Duplicates: 1 group ==")
    assert "[in library]" in text and f"[duplicate of id {primary_shared.id}]" in text
    assert "from: old/IMG_0001.HEIC" in text
    stream = io.StringIO()
    assert list_duplicates(config, source_name="exports", catalog=catalog, stream=stream) == 1
    stream = io.StringIO()
    assert list_local_only(config, source_name="exports", catalog=catalog, stream=stream) == 1
    text = stream.getvalue()
    assert text.startswith("== Local only: exports (1 file not in any iCloud account) ==")
    assert "old/IMG_0009.JPG" in text and "[in library]" in text and "IMG_0001" not in text


def test_a_local_copy_placed_first_makes_the_icloud_copy_the_duplicate(config, catalog, tmp_path: Path) -> None:
    shared = high_heic()
    build_tree(tmp_path / "source", {"IMG_0001.HEIC": shared})
    import_local(config, catalog)
    dates(config, catalog, "exports")
    assert place(config, catalog, "exports")[0].placed == 1

    stage_icloud(config, catalog, {"A": shared})
    dates(config, catalog, "primary")
    report, _ = place(config, catalog, "primary")
    assert (report.placed, report.duplicates) == (0, 1)
    assert len(library_files(config)) == 1
    icloud_row = catalog.copies_for_source("primary", "A")[0]
    local_row = catalog.copies_for_account("exports")[0]
    assert catalog.current_duplicate_for(icloud_row).duplicate_of == local_row.id
    assert Path(icloud_row.path).is_file()


def _shared_pair_placed_for_icloud(config, catalog, tmp_path: Path):
    """Identical bytes in the account and the local source, the iCloud copy placed. Returns its library path."""
    shared = high_heic()
    stage_icloud(config, catalog, {"A": shared})
    build_tree(tmp_path / "source", {"IMG_0001.HEIC": shared})
    import_local(config, catalog)
    for name in ("primary", "exports"):
        dates(config, catalog, name)
    assert place(config, catalog, "primary")[0].placed == 1
    [library_copy] = library_files(config)
    return library_copy


@pytest.mark.parametrize("damage", ["missing", "changed"])
def test_a_duplicate_mark_is_not_made_when_the_library_copy_is_gone_or_changed(config, catalog, tmp_path: Path, damage: str) -> None:
    library_copy = _shared_pair_placed_for_icloud(config, catalog, tmp_path)
    if damage == "missing":
        library_copy.unlink()
    else:
        library_copy.write_bytes(b"not the photo any more")

    report, sink = place(config, catalog, "exports")
    assert (report.placed, report.duplicates, report.released) == (1, 0, 0)
    assert report.status is RunStatus.OK
    local_row = catalog.copies_for_account("exports")[0]
    assert catalog.is_placed(local_row) and catalog.current_duplicate_for(local_row) is None
    good = [p for p in library_files(config) if calculate_hash(p) == local_row.sha256]
    assert len(good) == 1 and good[0] == Path(local_row.path)
    assert [f["outcome"] for f in sink.of("place.item")] == ["placed"]
    # Nothing left to do on a rerun.
    again, _ = place(config, catalog, "exports")
    assert (again.candidates, again.placed, again.duplicates) == (0, 0, 0)


@pytest.mark.parametrize("damage", ["missing", "changed"])
def test_a_duplicate_mark_whose_library_copy_is_gone_or_changed_is_released_on_a_later_run(config, catalog, tmp_path: Path, damage: str) -> None:
    library_copy = _shared_pair_placed_for_icloud(config, catalog, tmp_path)
    first, _ = place(config, catalog, "exports")
    assert (first.placed, first.duplicates) == (0, 1)
    local_row = catalog.copies_for_account("exports")[0]
    assert catalog.current_duplicate_for(local_row) is not None
    if damage == "missing":
        library_copy.unlink()
    else:
        library_copy.write_bytes(b"not the photo any more")

    # A dry run reports the release and the placement, and changes nothing.
    stream = io.StringIO()
    dry_sink = RecordingSink()
    dry = run_place(config, account_name="exports", sink=dry_sink, catalog=catalog, stream=stream, dry_run=True)
    assert (dry.released, dry.candidates, dry.placed, dry.duplicates) == (1, 1, 1, 0)
    assert catalog.current_duplicate_for(local_row) is not None
    assert dry_sink.of("place.duplicate_released")[0]["dry_run"] is True
    assert Path(local_row.path).is_file()

    report, sink = place(config, catalog, "exports")
    assert (report.released, report.candidates, report.placed, report.duplicates) == (1, 1, 1, 0)
    assert report.status is RunStatus.OK
    [release] = sink.of("place.duplicate_released")
    assert release["file_id"] == local_row.id and release["reason"] == f"holder_{damage}"
    assert release["library_path"] == library_copy.as_posix()
    local_row = catalog.copies_for_account("exports")[0]
    assert catalog.current_duplicate_for(local_row) is None and catalog.is_placed(local_row)
    assert calculate_hash(Path(local_row.path)) == local_row.sha256
    assert catalog.placement_totals("exports") == PlacementTotals(placed=1, held=0, pending=0, duplicates=0)
    assert ", released 1)" in summary_line("exports", report)
    # Steady state afterwards.
    again, again_sink = place(config, catalog, "exports")
    assert (again.released, again.candidates, again.placed) == (0, 0, 0)
    assert again_sink.of("place.duplicate_released") == []


def test_a_duplicate_mark_whose_holder_was_restaged_is_released(config, catalog, tmp_path: Path) -> None:
    """The holder row no longer claims the library path (a repair re-staged it): the mark goes."""
    _shared_pair_placed_for_icloud(config, catalog, tmp_path)
    assert place(config, catalog, "exports")[0].duplicates == 1
    icloud_row = catalog.copies_for_source("primary", "A")[0]
    catalog.conn.execute("DELETE FROM placements WHERE file_id = ?", (icloud_row.id,))

    report, sink = place(config, catalog, "exports")
    assert (report.released, report.placed, report.duplicates) == (1, 1, 0)
    assert sink.of("place.duplicate_released")[0]["reason"] == "holder_not_in_library"


def test_two_local_sources_with_the_same_file_share_one_library_copy(tmp_path: Path) -> None:
    extra = f'[[local_sources]]\nname = "camera"\npath = "{tmp_path.as_posix()}/camera"\n'
    config = load_config(write_config(tmp_path, extra=extra))
    shared = high_jpeg(b"shared")
    build_tree(tmp_path / "source", {"a.jpg": shared})
    build_tree(tmp_path / "camera", {"DCIM/b.jpg": shared})
    with Catalog(config.catalog_path) as catalog:
        for name in ("exports", "camera"):
            import_local(config, catalog, source=name)
            dates(config, catalog, name)
        first, _ = place(config, catalog, "exports")
        second, _ = place(config, catalog, "camera")
        assert (first.placed, second.placed, second.duplicates) == (1, 0, 1)
        assert len(library_files(config)) == 1
        assert catalog.local_totals("camera", ["primary"]).shared == 1
        assert catalog.local_totals("camera", ["primary"]).local_only == 1  # not in iCloud


def test_local_files_go_through_dates_and_place_like_icloud_files(config, catalog, tmp_path: Path) -> None:
    source = tmp_path / "source"
    build_tree(
        source,
        {
            "sure/IMG_0001.JPG": high_jpeg(b"1"),
            "unsure/old-scan.jpg": jpeg_bytes(None),
            "older/IMG_0002.JPG": jpeg_bytes(tiff_bytes(datetime_original="2020:01:01 00:00:00", offset_original="-05:00")),
        },
    )
    import_local(config, catalog)
    report = dates(config, catalog, "exports")
    assert report.decided == 3 and report.unreadable == 0
    by_name = {Path(c.path).name.split("-")[0]: c for c in catalog.copies_for_account("exports")}
    # A local file has no iCloud asset date to agree with its EXIF, so one
    # trustworthy source is `medium` (slice 4), which `place` still moves.
    assert catalog.current_date_for(by_name["IMG_0001"]).confidence == "medium"
    assert catalog.current_date_for(by_name["IMG_0002"]).chosen.startswith("2020-01-01")
    assert catalog.current_date_for(by_name["old"]).confidence == "low"
    # The filename candidate comes from the file's own name, not an iCloud inventory.
    candidates = json.loads(catalog.current_date_for(by_name["IMG_0001"]).candidates_json)
    assert {c["source"] for c in candidates} >= {"exif", "filesystem"}
    assert not any(c["source"] == "icloud_asset_date" for c in candidates)

    placed, sink = place(config, catalog, "exports")
    assert placed.placed == 2 and placed.held == 1
    held = catalog.held_for_review("exports")
    assert [c.id for c, _ in held] == [by_name["old"].id]
    files = library_files(config)
    # The library name keeps the original stem and the hash fragment: no staging suffix inside it.
    names = sorted(p.name for p in files)
    assert any(n.startswith("IMG_0001-") and n.endswith(".jpg") for n in names)
    assert all(n.count("-") == 1 for n in names), names
    # The originals in the source folder are exactly as they were.
    assert all((source / rel).is_file() for rel in ("sure/IMG_0001.JPG", "unsure/old-scan.jpg", "older/IMG_0002.JPG"))
    # The 2020-01-01T00:00 EXIF stamp at -05:00 is the evening of 2019-12-31 in Chicago.
    assert (config.library_root / "2025" / "04").is_dir() and (config.library_root / "2019" / "12").is_dir()
    reasons = {f["file_id"]: f["reason"] for f in sink.of("place.item")}
    assert reasons[by_name["IMG_0001"].id] == "medium" and reasons[by_name["old"].id] == "low"
    # The held file is listed by review under the source's name.
    from photoflow.review import list_review
    stream = io.StringIO()
    list_review(config, account_name="exports", catalog=catalog, stream=stream)
    assert stream.getvalue().startswith("== Needs Review: exports (1 item) ==")


def test_a_live_photo_pair_in_a_local_folder_is_paired_by_identifier_and_placed_together(config, catalog, tmp_path: Path) -> None:
    source = tmp_path / "source"
    still = high_heic("CID-L1")
    video = mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-L1")
    build_tree(source, {"IMG_0001.HEIC": still, "IMG_0001.MOV": video})
    import_local(config, catalog)
    report = dates(config, catalog, "exports")
    assert report.paired == 1 and report.decided == 2 and report.conflict == 0
    rows = {Path(c.path).suffix: c for c in catalog.copies_for_account("exports")}
    still_row, video_row = rows[".heic"], rows[".mov"]
    assert still_row.asset_id != video_row.asset_id  # two assets, by bytes
    still_date, video_date = catalog.current_date_for(still_row), catalog.current_date_for(video_row)
    assert video_date.paired_with == still_row.id and video_date.chosen == still_date.chosen
    assert still_date.confidence == "medium" and video_date.confidence == "medium"
    placed, _ = place(config, catalog, "exports")
    assert placed.placed == 2
    files = library_files(config)
    assert len(files) == 2 and len({p.parent for p in files}) == 1
    stems = {p.stem for p in files}
    assert stems == {f"IMG_0001-{still_row.sha256[:8]}"}
    assert {p.suffix for p in files} == {".heic", ".mov"}


def test_verify_checks_a_local_source_without_a_session(config, catalog, tmp_path: Path) -> None:
    from photoflow.verify import run_verify

    build_tree(tmp_path / "source", {"a.jpg": high_jpeg(b"a")})
    import_local(config, catalog)
    (copy,) = catalog.copies_for_account("exports")
    report = run_verify(config, account_name="exports", repair=False, sink=RecordingSink(), catalog=catalog, stream=io.StringIO())
    assert report.ok == 1 and report.status is RunStatus.OK
    Path(copy.path).unlink()
    report = run_verify(config, account_name="exports", repair=True, sink=RecordingSink(), catalog=catalog, stream=io.StringIO())
    assert report.missing == 1 and report.repaired == 0
    # The import is the local source's repair path.
    again, _, _ = import_local(config, catalog)
    assert again.restored == 1


# ----------------------------------------------------------------------
# Status and the CLI through main
# ----------------------------------------------------------------------


def test_status_shows_a_local_source_like_an_account(config, catalog, tmp_path: Path) -> None:
    stream = io.StringIO()
    run_status(config, account_name="exports", index=catalog, stream=stream)
    assert stream.getvalue().splitlines() == [
        "exports: no successful import recorded",
        "exports: local source: files seen 0, distinct 0, staged 0, no longer there 0, local only 0, shared with another source 0",
        "exports: no verify run recorded",
        "exports: dates: high 0, medium 0, low 0, conflict 0, not yet decided 0",
        "exports: library: placed 0, held for review 0, pending 0",
    ]
    shared = high_heic()
    stage_icloud(config, catalog, {"A": shared})
    build_tree(tmp_path / "source", {"a/IMG_0001.HEIC": shared, "b/mine.jpg": high_jpeg(b"mine"), "c/also.jpg": high_jpeg(b"mine")})
    import_local(config, catalog)
    for name in ("primary", "exports"):
        dates(config, catalog, name)
        place(config, catalog, name)
    stream = io.StringIO()
    run_status(config, account_name="exports", index=catalog, stream=stream)
    lines = stream.getvalue().splitlines()
    assert lines[0].startswith("exports: last successful import ")
    assert lines[0].endswith(f"({(tmp_path / 'source').as_posix()}): seen 3, hashed 3, unchanged 0, staged 2, already recorded 1, restored 0, duplicates 1, skipped 0, unreadable 0, failed 0, gone 0")
    assert "CDT" in lines[0] or "CST" in lines[0]
    assert lines[1] == (
        "exports: local source: files seen 3, distinct 2, staged 2, no longer there 0, "
        "local only 1, shared with another source 1"
    )
    assert lines[-1].startswith("exports: library: placed 1, held for review 0, pending 0, duplicates 1; last place ")
    # The iCloud account's status is unchanged in shape.
    stream = io.StringIO()
    run_status(config, account_name="primary", index=catalog, stream=stream)
    assert "primary: iCloud inventory: observed 1, imported 1" in stream.getvalue()


def test_the_subcommands_through_main_write_the_audit_log_and_default_to_every_source(tmp_path: Path) -> None:
    config_path = write_config(tmp_path)
    config = load_config(config_path)
    shared = high_heic()
    with Catalog(config.catalog_path) as catalog:
        stage_icloud(config, catalog, {"A": shared})
    build_tree(tmp_path / "source", {"IMG_0001.HEIC": shared, "sub/mine.jpg": high_jpeg(b"mine"), "readme.txt": b"x"})

    stream = io.StringIO()
    code = main(["--log-level", "detailed", "--config", str(config_path), "import-local", "--source", "exports"], stream=stream)
    assert code == 0, stream.getvalue()
    assert "exports: import-local ok (seen 3, hashed 2, unchanged 0, staged 2, already recorded 0, restored 0, duplicates 1, skipped 1" in stream.getvalue()
    assert main(["--config", str(config_path), "import-local", "--source", "primary"], stream=io.StringIO()) == 1

    log = config.audit_log_dir / "photoflow.jsonl"
    records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    items = [r for r in records if r["event"] == "local.item"]
    assert len(items) == 3 and all("ts" in r and "run_id" in r for r in items)
    assert {r["outcome"] for r in items} == {"staged", "skipped"}
    assert [r for r in records if r["event"] == "local.finished"][-1]["staged"] == 2
    assert not any("https://" in json.dumps(r) for r in items)

    # dates and place with no --account cover the account and the local source.
    stream = io.StringIO()
    assert main(["--config", str(config_path), "dates"], stream=stream) == 0
    assert "primary: dates ok" in stream.getvalue() and "exports: dates ok" in stream.getvalue()
    stream = io.StringIO()
    assert main(["--config", str(config_path), "place"], stream=stream) == 0
    text = stream.getvalue()
    assert "primary: place ok (candidates 1, placed 1, held 0, pending 0, recovered 0, rolled back 0, failed 0)" in text
    assert "exports: place ok (candidates 2, placed 1, held 0, pending 0, recovered 0, rolled back 0, failed 0, duplicates 1)" in text
    assert len(library_files(config)) == 2

    stream = io.StringIO()
    assert main(["--config", str(config_path), "duplicates"], stream=stream) == 0
    assert stream.getvalue().startswith("== Duplicates: 1 group ==")
    stream = io.StringIO()
    assert main(["--config", str(config_path), "duplicates", "--source", "exports"], stream=stream) == 0
    assert "[duplicate of id" in stream.getvalue()
    assert main(["--config", str(config_path), "duplicates", "--source", "nope"], stream=io.StringIO()) == 1

    stream = io.StringIO()
    assert main(["--config", str(config_path), "local-only", "--source", "exports"], stream=stream) == 0
    assert stream.getvalue().startswith("== Local only: exports (1 file not in any iCloud account) ==")
    assert "sub/mine.jpg" in stream.getvalue()
    assert main(["--config", str(config_path), "local-only", "--source", "primary"], stream=io.StringIO()) == 1

    stream = io.StringIO()
    assert main(["--config", str(config_path), "status", "--account", "exports"], stream=stream) == 0
    assert "exports: local source: files seen 2, distinct 2, staged 2" in stream.getvalue()
    stream = io.StringIO()
    assert main(["--config", str(config_path), "verify"], stream=stream) == 0
    assert "exports: verify" in stream.getvalue() or "exports:" in stream.getvalue()
    stream = io.StringIO()
    assert main(["--config", str(config_path), "review"], stream=stream) == 0
    assert "== Needs Review: exports (0 items) ==" in stream.getvalue()

    raw = sqlite3.connect(config.catalog_path)
    assert raw.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == SCHEMA_VERSION
    assert raw.execute("SELECT COUNT(*) FROM duplicates").fetchone()[0] == 1
    assert raw.execute("SELECT kind FROM runs WHERE account = 'exports' ORDER BY id LIMIT 1").fetchone()[0] == "local"
    raw.close()


def test_the_parser_knows_the_new_subcommands() -> None:
    from photoflow.cli import build_parser

    args = build_parser().parse_args(["import-local", "--source", "exports"])
    assert (args.command, args.source) == ("import-local", "exports")
    args = build_parser().parse_args(["duplicates"])
    assert (args.command, args.source) == ("duplicates", None)
    args = build_parser().parse_args(["local-only", "--source", "exports"])
    assert (args.command, args.source) == ("local-only", "exports")
    with pytest.raises(SystemExit):
        build_parser().parse_args(["import-local"])


def test_an_import_never_re_copies_a_file_the_owners_consolidation_set_aside(config, catalog, tmp_path: Path) -> None:
    """Slice 15: a set-aside copy is the owner's; a rerun of the import leaves it alone, present or gone."""
    from photoflow.catalog import PLACEMENT_DONE
    from photoflow.place import PLACED_SET_ASIDE

    build_tree(tmp_path / "source", {"one.heic": high_heic()})
    import_local(config, catalog)
    dates(config, catalog, "exports")
    assert place(config, catalog, "exports")[0].placed == 1
    [copy] = catalog.copies_for_account("exports")
    aside = config.library_root / "set-aside" / "2026-10-24" / Path(copy.path).relative_to(config.library_root)
    aside.parent.mkdir(parents=True)
    Path(copy.path).rename(aside)
    placement_id = catalog.start_placement(
        file_id=copy.id, sha256=copy.sha256, source_path=copy.path, dest_path=aside.as_posix(),
        reason=PLACED_SET_ASIDE, chosen="2025-04-12T07:00:00",
    )
    catalog.record_placed(placement_id, file_id=copy.id, dest_path=aside.as_posix())
    catalog.set_placement_state(placement_id, PLACEMENT_DONE)
    assert catalog.is_set_aside(catalog.copy_by_id(copy.id))

    report, sink, _ = import_local(config, catalog)
    # Fast mode carries it on the row: the set-aside copy is the owner's, no
    # read at all, nothing re-copied.
    assert (report.already_recorded, report.staged, report.restored, report.unchanged) == (0, 0, 0, 1)
    [item] = sink.of("local.item")
    assert item["outcome"] == OUTCOME_UNCHANGED and item["set_aside"] is True and item["reason"] == "fast_unchanged"
    # Full-hash mode checks the recorded bytes and still re-copies nothing.
    report, sink, _ = import_local(config, catalog, full_hash=True)
    assert (report.already_recorded, report.staged, report.restored) == (1, 0, 0)
    [item] = sink.of("local.item")
    assert item["outcome"] == "already_recorded" and item["set_aside"] is True and item["reason"] == "set_aside"
    aside.unlink()
    report, _, _ = import_local(config, catalog)
    # The set-aside folder is the owner's to empty: the row is carried again
    # with no read, and the gone file is `verify`'s to report.
    assert (report.already_recorded, report.staged, report.restored, report.unchanged) == (0, 0, 0, 1)
    assert not aside.exists() and staging_files(config) == [] and catalog.copy_by_id(copy.id).path == aside.as_posix()


def test_stop_during_copy_finishes_asset_and_preserves_unseen_inventory(config, catalog, monkeypatch):
    from threading import Event
    from photoflow.stop import stopping_with
    flag = Event()
    build_tree(config.local_sources[0].path, {"a.jpg": high_jpeg(b"a"), "b.jpg": high_jpeg(b"b")})
    original = local_module._write_partial

    def request_during_copy(*args, **kwargs):
        result = original(*args, **kwargs)
        flag.set()
        return result

    monkeypatch.setattr(local_module, "_write_partial", request_during_copy)
    sink = RecordingSink()
    with stopping_with(flag):
        report = run_import_local(config, source_name="exports", sink=sink, catalog=catalog, stream=io.StringIO())
    assert report.status is RunStatus.STOPPED
    copies = catalog.copies_for_account("exports")
    assert len(copies) == 1
    assert calculate_hash(Path(copies[0].path)) == copies[0].sha256
    assert sink.items(OUTCOME_STAGED)
    assert not list(config.staging_root.rglob("*.partial"))
    assert catalog.last_run("exports", kind="local").status == "stopped"
    assert report.gone == 0
    monkeypatch.setattr(local_module, "_write_partial", original)
    resumed = run_import_local(config, source_name="exports", sink=sink, catalog=catalog, stream=io.StringIO())
    assert resumed.status is RunStatus.OK
    assert len(catalog.copies_for_account("exports")) == 2


def test_a_removed_photo_is_not_brought_back_by_the_copy_another_source_still_holds(config, catalog, tmp_path: Path) -> None:
    # The acceptance test for "Remove means removed" across sources. The same
    # bytes are in an iCloud account (placed) and a folder (staged, marked a
    # duplicate). The owner removes the photo. The folder's copy is not
    # filed in its place by the next pass, before or after the photo is
    # deleted for good, and it is filed again by nothing but Put back.
    import io

    from photoflow.browser import build_browser
    from photoflow.place import DUPLICATE_OF_REMOVED
    from photoflow.remove import delete_forever, remove_files, restore_files
    from test_place import RecordingSink

    shared = high_heic("shared-identifier")
    later = high_heic("arrives-later")
    stage_icloud(config, catalog, {"CLOUD": shared, "LATER": later})
    build_tree(tmp_path / "source", {"phone/IMG_0001.HEIC": shared})
    import_local(config, catalog)
    for name in ("primary", "exports"):
        dates(config, catalog, name)
    place(config, catalog, "primary")
    report, _ = place(config, catalog, "exports")
    assert report.duplicates == 1
    cloud = next(c for c in catalog.copies_for_account("primary") if c.asset_id == "CLOUD")
    other = next(c for c in catalog.copies_for_account("primary") if c.asset_id == "LATER")
    [folder_copy] = catalog.copies_for_account("exports")

    def remove(ids):
        return remove_files(config, ids, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())

    assert remove([cloud.id, other.id]).removed == [cloud.id, other.id]
    assert [p.name for p in library_files(config) if "set-aside" not in p.parts] == []

    # The next pass: the folder's copy stays staged, its mark stands, the library stays empty.
    report, _ = place(config, catalog, "exports")
    assert (report.placed, report.released, report.duplicates) == (0, 0, 0)
    assert not catalog.is_placed(catalog.copy_by_id(folder_copy.id)) and Path(folder_copy.path).is_file()
    assert [p for p in library_files(config) if "set-aside" not in p.parts] == []
    assert folder_copy.id not in {item.file_id for item in build_browser(config, catalog).items}, "not shown as a photo of its own"

    # A copy of removed bytes that arrives afterwards from the folder is held back the same way, and says why.
    build_tree(tmp_path / "source", {"phone/IMG_0002.HEIC": later})
    import_local(config, catalog)
    dates(config, catalog, "exports")
    report, sink = place(config, catalog, "exports")
    assert (report.placed, report.duplicates) == (0, 1)
    [line] = [e for e in sink.of("place.item") if e["outcome"] == "duplicate"]
    assert line["reason"] == DUPLICATE_OF_REMOVED and "you removed this picture" in line["message"]
    arrived = next(c for c in catalog.copies_for_account("exports") if c.id != folder_copy.id)
    assert arrived.id not in {item.file_id for item in build_browser(config, catalog).items}

    # Deleted for good: still not brought back.
    deleted = delete_forever(config, file_ids=[other.id], catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    assert deleted.deleted == [other.id]
    report, _ = place(config, catalog, "exports")
    assert report.placed == 0 and not catalog.is_placed(catalog.copy_by_id(arrived.id))
    assert arrived.id not in {item.file_id for item in build_browser(config, catalog).items}

    # Put back returns the photo; the folder's copy is its duplicate again, as before the removal.
    restored = restore_files(config, file_ids=[cloud.id], catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    assert restored.restored == [cloud.id]
    report, _ = place(config, catalog, "exports")
    assert report.placed == 0 and report.released == 0
    assert [p for p in library_files(config) if "set-aside" not in p.parts] == [Path(cloud.path)]


def test_a_copy_waiting_outside_the_library_is_no_duplicate_to_decide_and_does_not_hold_the_real_ones_up(
    config, catalog, tmp_path: Path
) -> None:
    # The same photo in iCloud (placed) and in a folder (kept in staging,
    # marked): one file in the library, so nothing for the owner to do. A
    # second copy in the library itself is the duplicate, and removing it
    # goes ahead with the folder's copy left exactly where it is.
    import io
    import os
    import shutil
    import time

    from photoflow.browser import build_browser, flatten_cells
    from photoflow.consolidate import consolidate_group
    from photoflow.duplicates import build_duplicates
    from photoflow.library_scan import run_library_scan
    from test_place import RecordingSink as PlaceSink

    shared = high_heic("shared-identifier")
    stage_icloud(config, catalog, {"CLOUD": shared})
    build_tree(tmp_path / "source", {"phone/IMG_0001.HEIC": shared})
    import_local(config, catalog)
    for name in ("primary", "exports"):
        dates(config, catalog, name)
    place(config, catalog, "primary")
    report, _ = place(config, catalog, "exports")
    assert report.duplicates == 1
    [cloud] = catalog.copies_for_account("primary")
    [waiting] = catalog.copies_for_account("exports")

    index = build_browser(config, catalog)
    assert index.queue_counts["duplicates"] == 0
    view = build_duplicates(flatten_cells(index.items))
    assert view.exact == () and view.lookalike == ()

    by_hand = Path(cloud.path).with_name("copied by hand.heic")
    shutil.copyfile(cloud.path, by_hand)
    old = time.time() - 7200
    os.utime(by_hand, (old, old))
    run_library_scan(config, sink=PlaceSink(), catalog=catalog, stream=io.StringIO(), keep_quiet_run=False)

    index = build_browser(config, catalog)
    assert index.queue_counts["duplicates"] == 1
    [group] = build_duplicates(flatten_cells(index.items)).exact
    assert waiting.id not in [m.file_id for m in group.members] and len(group.members) == 2
    assert not group.blocked and group.keeper_id == cloud.id and group.extra == 1

    staged_before = Path(waiting.path).read_bytes()
    status = consolidate_group(config, group=group.ref, keep=cloud.id, catalog=catalog, sink=PlaceSink(), stream=io.StringIO())
    assert status is RunStatus.OK and not by_hand.exists() and Path(cloud.path).is_file()
    after = catalog.copy_by_id(waiting.id)
    assert after.path == waiting.path and Path(after.path).read_bytes() == staged_before, "the waiting copy was not touched"
    assert build_browser(config, catalog).queue_counts["duplicates"] == 0
