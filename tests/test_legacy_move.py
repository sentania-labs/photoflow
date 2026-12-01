"""Tests for the temporary legacy working-folder move. Delete this file with `photoflow/gui/legacy_move.py`.

The module is written for `C:\\photoflow`; every test here points it at a
folder under `tmp_path` through its `legacy_root` and `working` arguments, so
the same code paths run on a POSIX host.
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from photoflow import cli
from photoflow.catalog import Catalog
from photoflow.gui import legacy_move
from photoflow.gui.legacy_move import migrate


def _config_text(legacy: Path, *, library: bool = True, export: bool = True, extra: str = "") -> str:
    root = legacy.as_posix()
    lines = [
        "[paths]",
        f'staging_root = "{root}/staging"',
        f'catalog = "{root}/photoflow.sqlite"',
        f'audit_log_dir = "{root}/logs"',
    ]
    if library:
        lines.append(f'library_root = "{root}/library"')
    if export:
        lines.append(f'export_root = "{root}/Shutterfly export"')
    lines += [
        "",
        "[period]",
        'timezone = "America/Chicago"',
        "book_year_start_month = 4",
        "book_year_start_day = 1",
        'default = "since-last-sync"',
        "",
        "[[accounts]]",
        'name = "primary"',
        'apple_id = "someone@example.invalid"',
        f'session_dir = "{root}/sessions/primary"',
        "",
        extra,
    ]
    return "\n".join(lines)


def _build_world(tmp_path):
    """An old install: staging with files, a catalog that names them, logs, a session, a library, an export."""
    legacy = tmp_path / "old"
    working = tmp_path / "appdata" / "PhotoFlow"
    for rel, data in {
        "staging/primary/IMG_0001.HEIC": b"one" * 1000,
        "staging/primary/sub/IMG_0002.JPG": b"two" * 500,
        "staging/quarantine/primary/IMG_0003.JPG": b"three",
        "library/2024/05/IMG_0004.JPG": b"library photo",
        "Shutterfly export/Book 2024/2024-05/IMG_0004.jpg": b"export copy",
        "logs/photoflow.jsonl": b'{"event": "old"}\n',
        "sessions/primary/cookie.txt": b"session",
        "Thumbnails/grid/1-abc.jpg": b"thumb",
    }.items():
        path = legacy / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    config_path = tmp_path / "config" / "config.toml"
    config_path.parent.mkdir()
    config_path.write_text(_config_text(legacy), encoding="utf-8")
    with Catalog(legacy / "photoflow.sqlite") as catalog:
        for index, rel in enumerate(("staging/primary/IMG_0001.HEIC", "staging/primary/sub/IMG_0002.JPG"), start=1):
            catalog.conn.execute(
                "INSERT INTO files (sha256, account, asset_id, role, dest_path, byte_size) VALUES (?, 'primary', ?, 'original', ?, 1)",
                (hashlib.sha256(rel.encode()).hexdigest(), f"asset-{index}", str(legacy / rel)),
            )
        catalog.conn.execute(
            "INSERT INTO files (sha256, account, asset_id, role, dest_path, byte_size) VALUES ('f', 'primary', 'lib', 'original', ?, 1)",
            (str(legacy / "library/2024/05/IMG_0004.JPG"),),
        )
    (legacy / "photoflow.sqlite.bak-v20").write_bytes(b"older catalog")
    return {"legacy": legacy, "working": working, "config_path": config_path, "tmp": tmp_path}


@pytest.fixture
def world(tmp_path):
    return _build_world(tmp_path)


def _run(world, **kwargs):
    return migrate(world["config_path"], legacy_root=world["legacy"], working=world["working"], **kwargs)


def _snapshot(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _dest_paths(catalog_path: Path) -> list[str]:
    conn = sqlite3.connect(catalog_path)
    try:
        return [row[0] for row in conn.execute("SELECT dest_path FROM files ORDER BY id")]
    finally:
        conn.close()


class Crash(BaseException):
    """Stands in for a power cut: nothing in the module may catch it as an ordinary error."""


# -- the move itself ----------------------------------------------------------


def test_it_renames_the_working_files_and_switches_the_config(world) -> None:
    legacy, working = world["legacy"], world["working"]
    before = _snapshot(legacy)

    outcome = _run(world)

    assert outcome.status == "moved"
    config = cli.load_config(world["config_path"])
    assert config.staging_root == working / "staging"
    assert config.catalog_path == working / "photoflow.sqlite"
    assert config.audit_log_dir == working / "logs"
    assert [a.session_dir for a in config.accounts] == [working / "sessions" / "primary"]
    for rel in (
        "staging/primary/IMG_0001.HEIC",
        "staging/primary/sub/IMG_0002.JPG",
        "staging/quarantine/primary/IMG_0003.JPG",
        "logs/photoflow.jsonl",
        "sessions/primary/cookie.txt",
        "Thumbnails/grid/1-abc.jpg",
    ):
        assert (working / rel).read_bytes() == before[rel]
    assert (working / "photoflow.sqlite.bak-v20").read_bytes() == b"older catalog"
    # Nothing is left behind in the old place, except what is not PhotoFlow's own.
    assert sorted(p.name for p in legacy.iterdir()) == ["Shutterfly export", "library"]


def test_a_rename_leaves_the_files_themselves_untouched(world) -> None:
    """The same inode is still there: nothing was copied, so there was nothing to lose."""
    old_file = world["legacy"] / "staging" / "primary" / "IMG_0001.HEIC"
    inode = old_file.stat().st_ino

    _run(world)

    assert (world["working"] / "staging" / "primary" / "IMG_0001.HEIC").stat().st_ino == inode


def test_the_library_and_the_export_never_move(world) -> None:
    legacy = world["legacy"]
    library_before = _snapshot(legacy / "library")
    export_before = _snapshot(legacy / "Shutterfly export")

    assert _run(world).status == "moved"

    assert _snapshot(legacy / "library") == library_before
    assert _snapshot(legacy / "Shutterfly export") == export_before
    config = cli.load_config(world["config_path"])
    assert config.library_root == legacy / "library"
    assert config.export_root == legacy / "Shutterfly export"
    assert not (world["working"] / "library").exists()


def test_a_library_and_export_left_out_of_the_config_are_pinned_where_they_were(world) -> None:
    """Left out, both default to a folder beside staging, which would follow staging to app data."""
    legacy = world["legacy"]
    world["config_path"].write_text(_config_text(legacy, library=False, export=False), encoding="utf-8")

    assert _run(world).status == "moved"

    config = cli.load_config(world["config_path"])
    assert config.library_root == legacy / "library"
    assert config.export_root == legacy / "Shutterfly export"
    assert (legacy / "library" / "2024" / "05" / "IMG_0004.JPG").exists()


def test_the_catalog_paths_follow_the_staged_files_and_the_library_rows_stay(world) -> None:
    legacy, working = world["legacy"], world["working"]
    _run(world)

    paths = _dest_paths(working / "photoflow.sqlite")
    assert paths == [
        str(working / "staging/primary/IMG_0001.HEIC"),
        str(working / "staging/primary/sub/IMG_0002.JPG"),
        str(legacy / "library/2024/05/IMG_0004.JPG"),
    ]
    with Catalog(working / "photoflow.sqlite") as catalog:  # opens as a real, current catalog
        assert catalog.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 3
    for path in paths[:2]:
        assert Path(path).exists()


def test_a_second_launch_has_nothing_to_do(world) -> None:
    _run(world)
    config_after = world["config_path"].read_text(encoding="utf-8")

    outcome = _run(world)

    assert outcome.status == "nothing"
    assert world["config_path"].read_text(encoding="utf-8") == config_after


def test_an_install_that_is_not_under_the_old_folder_is_left_alone(world, tmp_path) -> None:
    elsewhere = tmp_path / "somewhere" / "else"
    elsewhere.mkdir(parents=True)
    world["config_path"].write_text(_config_text(elsewhere, library=False, export=False), encoding="utf-8")
    before = world["config_path"].read_text(encoding="utf-8")

    assert _run(world).status == "nothing"

    assert world["config_path"].read_text(encoding="utf-8") == before
    assert not world["working"].exists()


def test_a_path_the_owner_pointed_elsewhere_stays_put(world, tmp_path) -> None:
    """Staging on another drive is on purpose; only the paths under the old folder move."""
    other = tmp_path / "bigdrive" / "staging"
    other.mkdir(parents=True)
    (other / "keep.jpg").write_bytes(b"keep")
    text = _config_text(world["legacy"]).replace(f'{world["legacy"].as_posix()}/staging', other.as_posix())
    world["config_path"].write_text(text, encoding="utf-8")

    # Staging is elsewhere but the catalog is not: the catalog's rows name the old staging, so it moves.
    assert _run(world).status == "moved"

    config = cli.load_config(world["config_path"])
    assert config.staging_root == other and (other / "keep.jpg").read_bytes() == b"keep"
    assert config.catalog_path == world["working"] / "photoflow.sqlite"


def test_staging_does_not_move_without_its_catalog(world, tmp_path) -> None:
    """Staged-file rows live in the catalog; moving one without the other would strand them."""
    elsewhere = tmp_path / "bigdrive" / "photoflow.sqlite"
    elsewhere.parent.mkdir(parents=True)
    text = _config_text(world["legacy"]).replace(f'{world["legacy"].as_posix()}/photoflow.sqlite', elsewhere.as_posix())
    world["config_path"].write_text(text, encoding="utf-8")
    before_legacy, before_config = _snapshot(world["legacy"]), world["config_path"].read_text(encoding="utf-8")

    outcome = _run(world)

    assert outcome.status == "skipped"
    assert _snapshot(world["legacy"]) == before_legacy
    assert world["config_path"].read_text(encoding="utf-8") == before_config


def test_a_local_source_inside_the_old_folder_is_never_moved(world) -> None:
    legacy = world["legacy"]
    (legacy / "camera").mkdir()
    (legacy / "camera" / "DSC.JPG").write_bytes(b"camera")
    world["config_path"].write_text(
        _config_text(legacy, extra=f'[[local_sources]]\nname = "camera"\npath = "{legacy.as_posix()}/camera"\n'),
        encoding="utf-8",
    )

    assert _run(world).status == "moved"

    assert (legacy / "camera" / "DSC.JPG").read_bytes() == b"camera"
    assert [s.path for s in cli.load_config(world["config_path"]).local_sources] == [legacy / "camera"]


def test_stored_paths_match_whatever_case_and_slashes_the_catalog_used(world) -> None:
    legacy, working = world["legacy"], world["working"]
    conn = sqlite3.connect(legacy / "photoflow.sqlite")
    conn.execute(
        "UPDATE files SET dest_path = ? WHERE asset_id = 'asset-1'",
        (str(legacy).upper().replace("/", "\\") + "\\STAGING\\primary\\IMG_0001.HEIC",),
    )
    conn.commit()
    conn.close()

    _run(world)

    stored = _dest_paths(working / "photoflow.sqlite")[0]
    assert stored.startswith(str(working))
    assert stored.lower() == str(working / "staging" / "primary" / "IMG_0001.HEIC").lower()


def test_there_is_no_old_catalog_yet(world) -> None:
    (world["legacy"] / "photoflow.sqlite").unlink()
    (world["legacy"] / "photoflow.sqlite.bak-v20").unlink()

    assert _run(world).status == "moved"
    assert cli.load_config(world["config_path"]).catalog_path == world["working"] / "photoflow.sqlite"


def test_an_empty_destination_folder_is_fine(world) -> None:
    (world["working"] / "staging").mkdir(parents=True)

    assert _run(world).status == "moved"
    assert (world["working"] / "staging" / "primary" / "IMG_0001.HEIC").exists()


# -- leaving the old folder in use ---------------------------------------------


def _untouched(world, before_legacy, before_config) -> None:
    # The catalog file's bytes may differ after a rewrite and its undo (a change counter); its rows are checked below.
    now = _snapshot(world["legacy"])
    assert {k: v for k, v in now.items() if k != "photoflow.sqlite"} == {k: v for k, v in before_legacy.items() if k != "photoflow.sqlite"}
    assert world["config_path"].read_text(encoding="utf-8") == before_config
    assert cli.load_config(world["config_path"]).staging_root == world["legacy"] / "staging"
    assert _dest_paths(world["legacy"] / "photoflow.sqlite")[0] == str(world["legacy"] / "staging/primary/IMG_0001.HEIC")


def test_a_destination_that_already_holds_files_is_not_merged_into(world) -> None:
    (world["working"] / "staging").mkdir(parents=True)
    (world["working"] / "staging" / "someone.jpg").write_bytes(b"theirs")
    before_legacy, before_config = _snapshot(world["legacy"]), world["config_path"].read_text(encoding="utf-8")

    outcome = _run(world)

    assert outcome.status == "skipped" and "already holds files" in outcome.reason
    _untouched(world, before_legacy, before_config)
    assert (world["working"] / "staging" / "someone.jpg").read_bytes() == b"theirs"
    assert not (world["working"] / "photoflow.sqlite").exists()


def test_a_rename_that_fails_part_way_puts_everything_back(world, monkeypatch) -> None:
    """Another drive, or a folder something holds open: the third rename fails, the first two are undone."""
    before_legacy, before_config = _snapshot(world["legacy"]), world["config_path"].read_text(encoding="utf-8")
    real = legacy_move.os.rename
    calls = {"n": 0}

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] == 3:
            raise OSError(18, "Invalid cross-device link")
        return real(src, dst)

    monkeypatch.setattr(legacy_move.os, "rename", flaky)

    outcome = _run(world)

    assert outcome.status == "skipped" and "cross-device" in outcome.reason
    monkeypatch.undo()
    _untouched(world, before_legacy, before_config)
    assert not (world["working"] / "staging").exists()


def test_a_failed_config_write_puts_the_folders_and_the_catalog_back(world, monkeypatch) -> None:
    before_legacy, before_config = _snapshot(world["legacy"]), world["config_path"].read_text(encoding="utf-8")

    def refuse(*_a, **_k):
        raise cli.ConfigError("could not write config: read-only")

    monkeypatch.setattr(legacy_move, "write_config_file", refuse)

    outcome = _run(world)

    assert outcome.status == "skipped"
    _untouched(world, before_legacy, before_config)
    assert not (world["working"] / "staging").exists()


def test_a_failed_catalog_rewrite_puts_the_folders_back(world, monkeypatch) -> None:
    before_legacy, before_config = _snapshot(world["legacy"]), world["config_path"].read_text(encoding="utf-8")

    def broken(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(legacy_move, "_rewrite_catalog", broken)

    outcome = _run(world)

    assert outcome.status == "skipped" and "locked" in outcome.reason
    _untouched(world, before_legacy, before_config)


def test_the_config_never_names_a_place_the_data_is_not_in(world, monkeypatch) -> None:
    """At the instant the config is written, the folders and the catalog are already in the new place."""
    seen = {}
    real = legacy_move.write_config_file

    def check(config_path, config, **kwargs):
        seen["staging"] = config.staging_root.is_dir()
        seen["catalog"] = config.catalog_path.is_file()
        seen["rows"] = _dest_paths(config.catalog_path)[0]
        return real(config_path, config, **kwargs)

    monkeypatch.setattr(legacy_move, "write_config_file", check)

    _run(world)

    assert seen == {"staging": True, "catalog": True, "rows": str(world["working"] / "staging/primary/IMG_0001.HEIC")}


# -- crashing ------------------------------------------------------------------


@pytest.mark.parametrize("where", ["after_rename", "after_catalog"])
def test_a_crash_anywhere_lets_the_next_launch_finish(world, monkeypatch, where) -> None:
    """A power cut leaves some steps done. Each step is safe to repeat, so the next launch completes the move."""
    legacy, working = world["legacy"], world["working"]
    original = _snapshot(legacy)
    real_rewrite = legacy_move._rewrite_catalog

    if where == "after_rename":
        def crash(*_a, **_k):
            raise Crash
        monkeypatch.setattr(legacy_move, "_rewrite_catalog", crash)
    else:
        def crash(*a, **k):
            real_rewrite(*a, **k)
            raise Crash
        monkeypatch.setattr(legacy_move, "_rewrite_catalog", crash)
    # A real crash runs no cleanup, so the undo does not get to run either.
    monkeypatch.setattr(legacy_move, "_rename_back", lambda _done: None)

    with pytest.raises(Crash):
        _run(world)
    monkeypatch.undo()

    # The config still names the old paths; the data is already at the new ones.
    assert cli.load_config(world["config_path"]).staging_root == legacy / "staging"
    assert (working / "staging" / "primary" / "IMG_0001.HEIC").exists()

    assert _run(world).status == "moved"

    config = cli.load_config(world["config_path"])
    assert config.staging_root == working / "staging"
    for rel in ("staging/primary/IMG_0001.HEIC", "staging/primary/sub/IMG_0002.JPG", "staging/quarantine/primary/IMG_0003.JPG"):
        assert (working / rel).read_bytes() == original[rel]
    assert _dest_paths(config.catalog_path)[0] == str(working / "staging/primary/IMG_0001.HEIC")
    assert not (legacy / "staging").exists()
    assert (legacy / "library" / "2024" / "05" / "IMG_0004.JPG").exists()


# -- the launch hook ------------------------------------------------------------


def test_at_launch_returns_the_config_it_was_given_when_nothing_applies(world, monkeypatch) -> None:
    config = cli.load_config(world["config_path"])
    monkeypatch.setattr(legacy_move, "working_folder", lambda: world["working"])

    assert legacy_move.at_launch(world["config_path"], config) is config


def test_at_launch_moves_silently_and_logs_it(world, monkeypatch) -> None:
    """No Qt application exists in this test: the move needs no window of any kind."""
    config = cli.load_config(world["config_path"])
    monkeypatch.setattr(legacy_move, "working_folder", lambda: world["working"])
    monkeypatch.setattr(legacy_move, "LEGACY_ROOT", world["legacy"])
    monkeypatch.setattr(legacy_move, "migrate", lambda *a, **k: migrate(*a, **{**k, "legacy_root": world["legacy"], "working": world["working"]}))

    result = legacy_move.at_launch(world["config_path"], config)

    assert result.staging_root == world["working"] / "staging"
    log = (world["working"] / "logs" / "photoflow.jsonl").read_text(encoding="utf-8")
    assert "legacy_move.moved" in log


def test_at_launch_starts_on_the_old_folder_and_logs_when_it_cannot_move(world, monkeypatch) -> None:
    config = cli.load_config(world["config_path"])

    def refuse(*_a, **_k):
        raise OSError(18, "Invalid cross-device link")

    monkeypatch.setattr(legacy_move.os, "rename", refuse)
    monkeypatch.setattr(legacy_move, "migrate", lambda *a, **k: migrate(*a, **{**k, "legacy_root": world["legacy"], "working": world["working"]}))

    result = legacy_move.at_launch(world["config_path"], config)

    assert result is config
    log = (world["legacy"] / "logs" / "photoflow.jsonl").read_text(encoding="utf-8")
    assert "legacy_move.skipped" in log and "cross-device" in log
