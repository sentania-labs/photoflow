'The catalog under more than one thread the documented contract. No Qt.'

from __future__ import annotations

import shutil
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from photoflow import catalog as catalog_module
from photoflow.catalog import (
    BUSY_TIMEOUT_SECONDS,
    JOURNAL_ROLLBACK,
    JOURNAL_WAL,
    SCHEMA_VERSION,
    Catalog,
    checkpoint_file,
    wal_is_safe,
)

#: SQLite's own default busy timeout, the one every connection had before the documented contract.
OLD_TIMEOUT_SECONDS = 5.0


@pytest.fixture(autouse=True)
def local_disk(monkeypatch: pytest.MonkeyPatch):
    """The scratch folder is a local disk for these tests, wherever the machine keeps its temp files."""
    monkeypatch.setattr(catalog_module, "wal_is_safe", lambda path: True)


def record(catalog: Catalog, name: str) -> None:
    catalog.record(sha256=name.ljust(64, "0"), path=f"/library/{name}.jpg", account="personal", asset_id=name, byte_size=1)


def files_in(path: Path) -> int:
    conn = sqlite3.connect(path)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
    except sqlite3.OperationalError:
        return 0  # not even the table yet: everything is still in the log
    finally:
        conn.close()


def test_opening_a_catalog_does_not_sit_behind_another_connections_write(tmp_path: Path) -> None:
    """The statistics an open gathers are a courtesy: a writer on another connection is not waited out for them."""
    path = tmp_path / "catalog.sqlite"
    with Catalog(path) as writer:
        writer.conn.execute("BEGIN IMMEDIATE")
        writer.conn.execute(
            "INSERT INTO files (sha256, account, asset_id, role, dest_path, byte_size) VALUES ('a', 'personal', 'a', 'original', '/a', 1)"
        )
        began = time.monotonic()
        with Catalog(path) as second:
            opened = time.monotonic() - began
            assert second.conn.execute("PRAGMA busy_timeout").fetchone()[0] == int(BUSY_TIMEOUT_SECONDS * 1000), "the long wait is back for real work"
        closed = time.monotonic() - began
        writer.conn.execute("COMMIT")
    assert opened < 2.0 and closed < 3.0, (opened, closed)


# ----------------------------------------------------------------------
# Journal mode and the busy timeout
# ----------------------------------------------------------------------


def test_a_catalog_on_a_local_disk_is_opened_in_wal_with_the_long_busy_timeout(tmp_path: Path) -> None:
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        assert catalog.journal_mode == JOURNAL_WAL
        assert catalog.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert catalog.conn.execute("PRAGMA busy_timeout").fetchone()[0] == int(BUSY_TIMEOUT_SECONDS * 1000)
        assert BUSY_TIMEOUT_SECONDS > OLD_TIMEOUT_SECONDS
        with Catalog(tmp_path / "catalog.sqlite") as second:
            # Every connection, not only the first: the mode is the file's, the timeout each connection's.
            assert second.journal_mode == JOURNAL_WAL
            assert second.conn.execute("PRAGMA busy_timeout").fetchone()[0] == int(BUSY_TIMEOUT_SECONDS * 1000)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["catalog.sqlite"], "the last connection to close folds the log in and removes it"


def test_a_catalog_where_wal_is_unsafe_keeps_the_rollback_journal_and_still_waits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "catalog.sqlite"
    with Catalog(path) as catalog:
        record(catalog, "a")
        assert catalog.journal_mode == JOURNAL_WAL
    # The same file now sits somewhere a sync client uploads: the next open takes it back to the rollback journal.
    monkeypatch.setattr(catalog_module, "wal_is_safe", lambda _path: False)
    with Catalog(path) as catalog:
        assert catalog.journal_mode == JOURNAL_ROLLBACK
        assert catalog.conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert catalog.conn.execute("PRAGMA busy_timeout").fetchone()[0] == int(BUSY_TIMEOUT_SECONDS * 1000)
        assert catalog.has_hash("a".ljust(64, "0")), "nothing was lost on the way back"
        record(catalog, "b")
        assert not Path(str(path) + "-wal").exists() and not Path(str(path) + "-shm").exists()
    assert files_in(path) == 2


def test_a_connection_is_never_usable_from_a_second_thread(tmp_path: Path) -> None:
    """One connection per thread, enforced by sqlite3 itself rather than by anyone remembering."""
    caught: list[BaseException] = []
    with Catalog(tmp_path / "catalog.sqlite") as catalog:

        def other_thread() -> None:
            try:
                catalog.has_hash("x")
            except BaseException as exc:  # noqa: BLE001
                caught.append(exc)

        thread = threading.Thread(target=other_thread)
        thread.start()
        thread.join()
    assert len(caught) == 1 and isinstance(caught[0], sqlite3.ProgrammingError)


def test_two_threads_opening_a_new_catalog_at_once_both_get_a_current_one(tmp_path: Path) -> None:
    path = tmp_path / "catalog.sqlite"
    errors: list[BaseException] = []
    versions: list[int] = []
    start = threading.Barrier(4)

    def open_it() -> None:
        try:
            start.wait(timeout=10)
            with Catalog(path) as catalog:
                versions.append(catalog.schema_version)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=open_it) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert errors == [] and versions == [SCHEMA_VERSION] * 4


# ----------------------------------------------------------------------
# Two writers and a reader, one writer held longer than the old timeout
# ----------------------------------------------------------------------


def test_a_second_writer_waits_out_a_write_held_longer_than_the_old_timeout_and_a_reader_never_waits(tmp_path: Path) -> None:
    """The report's acceptance case for the documented contract.

    Writer A holds a write transaction for longer than SQLite's default five
    seconds. Writer B, on its own connection in its own thread, starts a
    write meanwhile: with the old timeout it failed with "database is
    locked"; now it waits and its row lands. A reader on a third connection
    reads throughout, never waits for either writer, and never sees half a
    transaction.
    """
    path = tmp_path / "catalog.sqlite"
    with Catalog(path) as seed:
        record(seed, "seed")
    hold = OLD_TIMEOUT_SECONDS + 1.0
    holding = threading.Event()
    connected = threading.Event()
    done = threading.Event()
    errors: list[BaseException] = []
    waited: dict[str, float] = {}
    slowest_read = [0.0]
    seen: set[int] = set()

    def writer_a() -> None:
        try:
            with Catalog(path) as catalog:
                assert connected.wait(timeout=10)
                catalog.conn.execute("BEGIN IMMEDIATE")
                catalog.conn.execute(
                    "INSERT INTO files (sha256, account, asset_id, role, dest_path, byte_size) VALUES ('a', 'personal', 'a1', 'original', '/a1', 1)"
                )
                catalog.conn.execute(
                    "INSERT INTO files (sha256, account, asset_id, role, dest_path, byte_size) VALUES ('a', 'personal', 'a2', 'original', '/a2', 1)"
                )
                holding.set()
                time.sleep(hold)
                catalog.conn.execute("COMMIT")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def writer_b() -> None:
        try:
            with Catalog(path) as catalog:
                connected.set()
                assert holding.wait(timeout=10)
                began = time.monotonic()
                record(catalog, "b")
                waited["b"] = time.monotonic() - began
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def reader() -> None:
        try:
            with Catalog(path) as catalog:
                while not done.is_set():
                    began = time.monotonic()
                    count = int(catalog.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
                    slowest_read[0] = max(slowest_read[0], time.monotonic() - began)
                    seen.add(count)
                    time.sleep(0.02)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=target) for target in (writer_a, writer_b, reader)]
    for thread in threads:
        thread.start()
    threads[0].join(timeout=60)
    threads[1].join(timeout=60)
    done.set()
    threads[2].join(timeout=60)

    assert errors == [], errors
    assert waited["b"] > OLD_TIMEOUT_SECONDS, "the second writer was still waiting past the point the old timeout gave up"
    assert files_in(path) == 4, "the seed, writer A's two rows and writer B's one"
    assert slowest_read[0] < 1.0, "a reader reads past a writer instead of waiting for it"
    assert seen <= {1, 3, 4} and 2 not in seen, "a reader never sees half of writer A's transaction"


def test_a_writer_that_is_never_let_in_fails_with_locked_and_leaves_the_catalog_whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The timeout is a wait, not a guarantee: past it the second writer is told, and nothing is half written."""
    monkeypatch.setattr(catalog_module, "BUSY_TIMEOUT_SECONDS", 0.2)
    path = tmp_path / "catalog.sqlite"
    with Catalog(path) as first, Catalog(path) as second:
        first.conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            record(second, "late")
        first.conn.execute("ROLLBACK")
        record(second, "late")
    assert files_in(path) == 1


# ----------------------------------------------------------------------
# The pre-migration copy with a write-ahead log beside the file
# ----------------------------------------------------------------------


def _older_catalog_killed_mid_run(tmp_path: Path) -> Path:
    """A catalog one schema step back whose last rows are only in its `-wal` file, as a killed process leaves it."""
    live = tmp_path / "live" / "catalog.sqlite"
    with Catalog(live) as catalog:
        record(catalog, "checkpointed")
    writer = sqlite3.connect(live, isolation_level=None)
    try:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "INSERT INTO files (sha256, account, asset_id, role, dest_path, byte_size) VALUES ('w', 'personal', 'wal-only', 'original', '/wal-only', 1)"
        )
        # The last step is data only, so a catalog put back one version is a true older catalog.
        writer.execute("UPDATE schema_version SET version = ? WHERE version = ?", (SCHEMA_VERSION - 1, SCHEMA_VERSION))
        killed = tmp_path / "killed"
        killed.mkdir()
        # The process dies here: the files are taken as they lie, the log not folded in.
        for name in ("catalog.sqlite", "catalog.sqlite-wal"):
            shutil.copy2(live.with_name(name), killed / name)
        assert (killed / "catalog.sqlite-wal").stat().st_size > 0
    finally:
        writer.close()
    assert files_in_main_file_alone(killed / "catalog.sqlite") == 1, "the main file alone does not have the last row"
    return killed / "catalog.sqlite"


def files_in_main_file_alone(path: Path) -> int:
    alone = path.with_name("alone.sqlite")
    shutil.copy2(path, alone)
    try:
        return files_in(alone)
    finally:
        for leftover in alone.parent.glob("alone.sqlite*"):
            leftover.unlink()


def test_a_migration_with_a_leftover_wal_backs_up_the_whole_catalog(tmp_path: Path) -> None:
    path = _older_catalog_killed_mid_run(tmp_path)
    backup = path.with_name(f"catalog.sqlite.bak-v{SCHEMA_VERSION - 1}")

    with Catalog(path) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert len(catalog.copies_for_account("personal")) == 2

    assert backup.exists()
    assert files_in(backup) == 2, "the copy holds the row that was only in the log"
    conn = sqlite3.connect(backup)
    try:
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == SCHEMA_VERSION - 1, "the copy is the catalog as it was found"
    finally:
        conn.close()
    assert not backup.with_name(backup.name + ".partial").exists()


def test_a_migration_backup_is_whole_even_when_a_reader_keeps_the_log_from_folding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another connection is reading, so the log cannot be folded in: SQLite makes the copy, which reads through it."""
    monkeypatch.setattr(catalog_module, "_MODE_CHANGE_TIMEOUT_MS", 50)
    path = _older_catalog_killed_mid_run(tmp_path)
    backup = path.with_name(f"catalog.sqlite.bak-v{SCHEMA_VERSION - 1}")
    reader = sqlite3.connect(path, isolation_level=None)
    try:
        reader.execute("BEGIN")
        assert reader.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 2
        with Catalog(path) as catalog:
            assert catalog.schema_version == SCHEMA_VERSION
    finally:
        reader.execute("ROLLBACK")
        reader.close()
    assert files_in(backup) == 2
    assert not backup.with_name(backup.name + ".partial").exists()


def test_checkpoint_file_folds_the_log_in_so_the_file_alone_is_the_catalog(tmp_path: Path) -> None:
    path = tmp_path / "catalog.sqlite"
    assert checkpoint_file(tmp_path / "not-there.sqlite") is True and not (tmp_path / "not-there.sqlite").exists()
    with Catalog(path) as catalog:
        record(catalog, "one")
        writer = sqlite3.connect(path, isolation_level=None)
        try:
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute(
                "INSERT INTO files (sha256, account, asset_id, role, dest_path, byte_size) VALUES ('w', 'personal', 'two', 'original', '/two', 1)"
            )
            assert files_in_main_file_alone(path) < 2, "the last row is only in the log"
            assert checkpoint_file(path) is True
            assert files_in_main_file_alone(path) == 2
        finally:
            writer.close()


# ----------------------------------------------------------------------
# Where write-ahead logging is not safe
# ----------------------------------------------------------------------


@pytest.fixture
def real_wal_is_safe(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.undo()
    for name in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        monkeypatch.delenv(name, raising=False)
    return wal_is_safe


def test_wal_is_refused_in_a_synced_folder_by_name(real_wal_is_safe, tmp_path: Path) -> None:
    for folder in ("OneDrive", "OneDrive - Contoso", "Dropbox", "Dropbox (Personal)", "Google Drive", "iCloudDrive", "Nextcloud", "Box"):
        assert real_wal_is_safe(tmp_path / folder / "PhotoFlow" / "photoflow.sqlite") is False, folder
    assert real_wal_is_safe(tmp_path / "AppData" / "Local" / "PhotoFlow" / "photoflow.sqlite") is True
    assert real_wal_is_safe(tmp_path / "Boxes" / "photoflow.sqlite") is True, "a name that only starts like one is not one"


def test_wal_is_refused_under_the_folder_onedrive_names_in_the_environment(real_wal_is_safe, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    synced = tmp_path / "Cloud Files"
    monkeypatch.setenv("OneDriveCommercial", str(synced))
    assert real_wal_is_safe(synced / "Records" / "photoflow.sqlite") is False
    assert real_wal_is_safe(tmp_path / "Elsewhere" / "photoflow.sqlite") is True


def test_wal_is_refused_on_a_network_path(real_wal_is_safe) -> None:
    assert real_wal_is_safe("//fileserver/share/photoflow.sqlite") is False


def test_the_mount_table_tells_a_network_mount_from_a_local_one(tmp_path: Path) -> None:
    table = tmp_path / "mountinfo"
    table.write_text(
        "22 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw\n"
        "40 22 0:35 / /mnt/nas rw,relatime shared:20 - nfs4 nas:/photos rw\n"
        "41 22 0:36 / /mnt/with\\040space rw,relatime shared:21 - cifs //nas/share rw\n",
        encoding="utf-8",
    )
    assert catalog_module._mount_type(Path("/example/photoflow.sqlite"), table) == "ext4"
    assert catalog_module._mount_type(Path("/mnt/nas/records/photoflow.sqlite"), table) == "nfs4"
    assert catalog_module._mount_type(Path("/mnt/with space/photoflow.sqlite"), table) == "cifs"
    assert catalog_module._mount_type(Path("/mnt/nas"), table) == "nfs4"
    assert catalog_module._mount_type(Path("/x"), tmp_path / "no-such-table") is None
    assert {"nfs4", "cifs"} <= catalog_module._NETWORK_FILESYSTEMS and "ext4" not in catalog_module._NETWORK_FILESYSTEMS
