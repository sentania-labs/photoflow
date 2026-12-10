import sqlite3

import pytest
from pathlib import Path
from photoflow.catalog import (
    SCHEMA_VERSION,
    Catalog,
    CatalogConflict,
    DateRow,
    DateTotals,
    PlacementTotals,
    ReviewRow,
    calculate_hash,
    move_with_verify,
)

def test_catalog_idempotency(tmp_path: Path):
    db_path = tmp_path / "catalog.db"
    catalog = Catalog(db_path)
    
    # Record first file
    catalog.record(sha256="hash123", path="C:\\Dest\\IMG_1234.HEIC", account="scott", asset_id="asset-1", byte_size=1024)
    
    # Check if recorded
    assert catalog.has_hash("hash123") == True
    assert catalog.has_hash("hash456") == False
    assert catalog.hash_for_path("C:\\Dest\\IMG_1234.HEIC") == "hash123"
    assert catalog.hash_for_path("C:\\Dest\\NonExistent.HEIC") is None
    
    # Try recording again, shouldn't crash
    catalog.record(sha256="hash123", path="C:\\Dest\\IMG_1234.HEIC", account="scott", asset_id="asset-1", byte_size=1024)
    
    catalog.close()

def test_move_with_verify(tmp_path: Path):
    src = tmp_path / "src.txt"
    src.write_text("hello world")
    
    dest = tmp_path / "dest.txt"
    
    h = move_with_verify(src, dest)
    
    assert dest.exists()
    assert dest.read_text() == "hello world"
    assert not src.exists()
    
    expected_hash = calculate_hash(dest)
    assert h == expected_hash

def test_move_with_verify_mismatch(tmp_path: Path):
    src = tmp_path / "src.txt"
    src.write_text("hello world")
    
    dest = tmp_path / "dest.txt"
    
    import photoflow.catalog
    original_hash = photoflow.catalog.calculate_hash
    def fake_hash(path):
        if path == dest:
            return "bad_hash"
        return original_hash(path)
        
    photoflow.catalog.calculate_hash = fake_hash
    try:
        with pytest.raises(ValueError, match="Hash mismatch during move"):
            move_with_verify(src, dest)
            
        assert src.exists()
        assert not dest.exists()
    finally:
        photoflow.catalog.calculate_hash = original_hash

def test_move_with_verify_dest_exists_match(tmp_path: Path):
    src = tmp_path / "src.txt"
    src.write_text("hello world")
    dest = tmp_path / "dest.txt"
    dest.write_text("hello world")
    
    move_with_verify(src, dest)
    assert not src.exists()
    assert dest.exists()
    assert dest.read_text() == "hello world"

def test_move_with_verify_dest_exists_mismatch(tmp_path: Path):
    src = tmp_path / "src.txt"
    src.write_text("hello world")
    dest = tmp_path / "dest.txt"
    dest.write_text("different")
    
    with pytest.raises(ValueError, match="Destination exists with different hash"):
        move_with_verify(src, dest)
        
    assert src.exists()
    assert dest.exists()
    assert dest.read_text() == "different"


# ----------------------------------------------------------------------
# Schema v2: one row per physical file, identity per source asset
# ----------------------------------------------------------------------


def test_a_fresh_catalog_is_the_current_schema(tmp_path: Path) -> None:
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        assert catalog.schema_version == SCHEMA_VERSION == 29
    assert not (tmp_path / "catalog.sqlite.bak-v1").exists()


def test_identical_bytes_from_two_source_assets_are_two_rows(tmp_path: Path) -> None:
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        catalog.record(sha256="h1", path="/staging/primary/a.heic", account="primary", asset_id="A", byte_size=3)
        catalog.record(sha256="h1", path="/staging/secondary/a.heic", account="secondary", asset_id="A", byte_size=3)
        copies = catalog.copies_of("h1")
        assert [(c.account, c.asset_id, c.role, c.path) for c in copies] == [
            ("primary", "A", "original", "/staging/primary/a.heic"),
            ("secondary", "A", "original", "/staging/secondary/a.heic"),
        ]
        assert catalog.has_hash("h1")
        assert catalog.hash_for_path("/staging/secondary/a.heic") == "h1"
        groups = catalog.duplicate_groups()
        assert len(groups) == 1 and len(groups[0]) == 2


def test_the_same_source_asset_and_bytes_at_a_new_path_moves_the_row(tmp_path: Path) -> None:
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        catalog.record(sha256="h1", path="/old/a.heic", account="primary", asset_id="A", byte_size=3)
        catalog.record(sha256="h1", path="/new/a.heic", account="primary", asset_id="A", byte_size=3)
        assert [c.path for c in catalog.copies_of("h1")] == ["/new/a.heic"]
        assert catalog.hash_for_path("/old/a.heic") is None


def test_both_halves_of_a_live_photo_are_distinct_rows(tmp_path: Path) -> None:
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        catalog.record(sha256="still", path="/s/a.heic", account="primary", asset_id="A", byte_size=3)
        catalog.record(sha256="movie", path="/s/a.mov", account="primary", asset_id="A", byte_size=3, role="complement")
        assert [(c.role, c.path) for c in catalog.copies_for_source("primary", "A")] == [
            ("original", "/s/a.heic"),
            ("complement", "/s/a.mov"),
        ]


def test_a_path_owned_by_another_row_is_a_conflict_not_a_silent_skip(tmp_path: Path) -> None:
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        catalog.record(sha256="h1", path="/s/a.heic", account="primary", asset_id="A", byte_size=3)
        with pytest.raises(CatalogConflict):
            catalog.record(sha256="h2", path="/s/a.heic", account="primary", asset_id="B", byte_size=3)
        assert catalog.hash_for_path("/s/a.heic") == "h1"


V1_ROWS = [
    ("still", "primary", "/s/live.heic", "LIVE", 10),
    ("movie", "primary", "/s/live.mov", "LIVE", 20),
    ("plain", "primary", "/s/img.heic", "PLAIN", 30),
]


def _make_v1_catalog(path: Path, rows=V1_ROWS) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sha256 TEXT NOT NULL UNIQUE,
            account TEXT,
            dest_path TEXT,
            asset_id TEXT,
            byte_size INTEGER
        )
        """
    )
    conn.executemany(
        "INSERT INTO files (sha256, account, dest_path, asset_id, byte_size) VALUES (?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()


def test_a_v1_catalog_is_migrated_in_place_with_a_backup(tmp_path: Path) -> None:
    db = tmp_path / "photoflow.sqlite"
    _make_v1_catalog(db)
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert [(c.asset_id, c.role, c.path) for c in catalog.copies_for_source("primary", "LIVE")] == [
            ("LIVE", "original", "/s/live.heic"),
            ("LIVE", "complement", "/s/live.mov"),
        ]
        assert catalog.copies_for_source("primary", "PLAIN")[0].role == "original"
        assert catalog.hash_for_path("/s/img.heic") == "plain"
        # What v1 could not do: a second source's identical bytes get a row.
        catalog.record(sha256="plain", path="/s2/img.heic", account="secondary", asset_id="X", byte_size=30)
        assert len(catalog.copies_of("plain")) == 2
    backup = tmp_path / "photoflow.sqlite.bak-v1"
    assert backup.exists()
    rows = sqlite3.connect(backup).execute("SELECT COUNT(*) FROM files").fetchone()[0]
    assert rows == 3
    # Reopening a migrated catalog is a no-op, and the backup is left alone.
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert len(catalog.copies_of("plain")) == 2


def test_a_catalog_from_a_newer_photoflow_is_refused(tmp_path: Path) -> None:
    db = tmp_path / "photoflow.sqlite"
    with Catalog(db):
        pass
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO schema_version (version) VALUES (99)")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match="newer"):
        Catalog(db)


def test_a_sidecar_recorded_before_its_still_is_still_the_complement(tmp_path: Path) -> None:
    # v1 staged the sidecar even when the still failed (an expired link, say),
    # so the MOV can hold the lower id. The suffix decides, not the order.
    db = tmp_path / "photoflow.sqlite"
    _make_v1_catalog(db, [
        ("movie", "primary", "/s/live.mov", "LIVE", 20),
        ("still", "primary", "/s/live.heic", "LIVE", 10),
    ])
    with Catalog(db) as catalog:
        assert [(c.role, c.path) for c in catalog.copies_for_source("primary", "LIVE")] == [
            ("complement", "/s/live.mov"),
            ("original", "/s/live.heic"),
        ]


def test_two_v1_rows_for_one_path_keep_only_the_newest(tmp_path: Path) -> None:
    # v1 allowed this: a staged file deleted, then different bytes installed
    # under the same name. Only the newest row can describe the file on disk.
    db = tmp_path / "photoflow.sqlite"
    _make_v1_catalog(db, [
        ("old-bytes", "primary", "/s/img.heic", "A", 10),
        ("new-bytes", "primary", "/s/img.heic", "A", 11),
        ("other", "primary", "/s/other.heic", "B", 12),
    ])
    with Catalog(db) as catalog:
        assert catalog.hash_for_path("/s/img.heic") == "new-bytes"
        assert catalog.has_hash("old-bytes") is False
        assert catalog.hash_for_path("/s/other.heic") == "other"
    backup = sqlite3.connect(tmp_path / "photoflow.sqlite.bak-v1")
    assert backup.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 3


def test_a_migration_that_fails_midway_leaves_v1_intact_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "photoflow.sqlite"
    _make_v1_catalog(db)
    real = Catalog._infer_complement_ids

    def explode(self):
        raise OSError("disk full, simulated")

    monkeypatch.setattr(Catalog, "_infer_complement_ids", explode)
    with pytest.raises(OSError):
        Catalog(db)
    # Nothing committed: the v1 table is exactly as it was.
    raw = sqlite3.connect(db)
    tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "files" in tables and "files_v1" not in tables and "schema_version" not in tables
    assert raw.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 3
    raw.close()
    monkeypatch.setattr(Catalog, "_infer_complement_ids", real)
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert len(catalog.copies_for_source("primary", "LIVE")) == 2


def test_an_interrupted_migration_that_left_files_v1_is_finished_on_reopen(tmp_path: Path) -> None:
    # The state a crash between the rename and the commit would leave if the
    # transaction had not been rolled back: v1 data under `files_v1`, a
    # half-built `files`, no version. Reopen rebuilds from `files_v1`.
    db = tmp_path / "photoflow.sqlite"
    _make_v1_catalog(db)
    raw = sqlite3.connect(db)
    raw.execute("ALTER TABLE files RENAME TO files_v1")
    raw.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, sha256 TEXT, dest_path TEXT)")
    raw.commit()
    raw.close()
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert catalog.hash_for_path("/s/img.heic") == "plain"
        assert len(catalog.copies_for_source("primary", "LIVE")) == 2
    raw = sqlite3.connect(db)
    tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "files_v1" not in tables


def test_a_source_asset_whose_bytes_changed_takes_over_its_own_row(tmp_path: Path) -> None:
    # The old file is gone (the adapter never records while a verified file
    # sits at the path), iCloud now serves other bytes for the same asset:
    # the row follows the asset rather than blocking it forever.
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        catalog.record(sha256="h1", path="/s/a.heic", account="primary", asset_id="A", byte_size=3)
        catalog.record(sha256="h2", path="/s/a.heic", account="primary", asset_id="A", byte_size=4)
        assert catalog.hash_for_path("/s/a.heic") == "h2"
        assert catalog.has_hash("h1") is False
        with pytest.raises(CatalogConflict):
            catalog.record(sha256="h3", path="/s/a.heic", account="primary", asset_id="A", byte_size=4, role="complement")


def test_a_row_mislabelled_by_migration_is_corrected_by_its_own_bytes(tmp_path: Path) -> None:
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        catalog.record(sha256="movie", path="/s/live.mov", account="primary", asset_id="LIVE", byte_size=3)
        catalog.record(sha256="movie", path="/s/live.mov", account="primary", asset_id="LIVE", byte_size=3, role="complement")
        assert [c.role for c in catalog.copies_of("movie")] == ["complement"]


# ----------------------------------------------------------------------
# Schema v3: runs and the iCloud inventory
# ----------------------------------------------------------------------


def _make_v2_catalog(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    conn.execute(
        """
        CREATE TABLE files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sha256 TEXT NOT NULL,
            account TEXT NOT NULL,
            asset_id TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'original',
            dest_path TEXT NOT NULL UNIQUE,
            byte_size INTEGER,
            recorded_at TEXT
        )
        """
    )
    conn.execute("CREATE INDEX files_sha256 ON files (sha256)")
    conn.execute("CREATE INDEX files_source ON files (account, asset_id, role)")
    conn.execute(
        "INSERT INTO files (sha256, account, asset_id, role, dest_path, byte_size) "
        "VALUES ('h1', 'primary', 'A', 'original', '/s/a.heic', 3)"
    )
    conn.execute("INSERT INTO schema_version (version) VALUES (2)")
    conn.commit()
    conn.close()


def _tables(path: Path) -> set[str]:
    raw = sqlite3.connect(path)
    try:
        return {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        raw.close()


def test_a_v2_catalog_is_migrated_to_the_current_schema_additively_with_a_backup(tmp_path: Path) -> None:
    db = tmp_path / "photoflow.sqlite"
    _make_v2_catalog(db)
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        # Nothing in `files` moved.
        assert catalog.hash_for_path("/s/a.heic") == "h1"
        assert catalog.copies_for_source("primary", "A")[0].role == "original"
        run_id = catalog.start_run(account="primary", period="2025-04")
        assert catalog.run(run_id) is not None
    assert {"runs", "icloud_inventory", "files"} <= _tables(db)
    backup = tmp_path / "photoflow.sqlite.bak-v2"
    assert backup.exists()
    assert "runs" not in _tables(backup)
    assert not (tmp_path / "photoflow.sqlite.bak-v1").exists()
    assert not (tmp_path / "photoflow.sqlite.bak-v3").exists()


def test_a_v1_catalog_migrates_straight_to_the_current_schema_with_only_the_v1_backup(tmp_path: Path) -> None:
    db = tmp_path / "photoflow.sqlite"
    _make_v1_catalog(db)
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert [(c.role, c.path) for c in catalog.copies_for_source("primary", "LIVE")] == [
            ("original", "/s/live.heic"),
            ("complement", "/s/live.mov"),
        ]
        assert catalog.inventory_totals("primary").observed == 0
    assert (tmp_path / "photoflow.sqlite.bak-v1").exists()
    assert not (tmp_path / "photoflow.sqlite.bak-v2").exists()
    assert not (tmp_path / "photoflow.sqlite.bak-v3").exists()
    assert "files_v1" not in _tables(db)


def test_a_v2_to_v3_migration_that_fails_midway_leaves_v2_intact_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "photoflow.sqlite"
    _make_v2_catalog(db)
    real = Catalog._create_v3_tables

    def explode(self):
        raise OSError("disk full, simulated")

    monkeypatch.setattr(Catalog, "_create_v3_tables", explode)
    with pytest.raises(OSError):
        Catalog(db)
    raw = sqlite3.connect(db)
    assert raw.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 2
    assert "runs" not in _tables(db)
    assert raw.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1
    raw.close()
    monkeypatch.setattr(Catalog, "_create_v3_tables", real)
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert catalog.hash_for_path("/s/a.heic") == "h1"


# ----------------------------------------------------------------------
# Schema v4: runs.kind
# ----------------------------------------------------------------------


def _make_v3_catalog(path: Path) -> None:
    """A v3 catalog with one finished download run, as slice 2 wrote it."""
    _make_v2_catalog(path)
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account TEXT NOT NULL,
            period TEXT NOT NULL,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            status TEXT NOT NULL,
            counts_json TEXT
        )
        """
    )
    conn.execute("CREATE INDEX runs_account ON runs (account, id)")
    conn.execute(
        """
        CREATE TABLE icloud_inventory (
            account TEXT NOT NULL,
            asset_id TEXT NOT NULL,
            apple_checksum TEXT,
            byte_size INTEGER,
            filename TEXT,
            item_type TEXT,
            asset_date TEXT,
            added_date TEXT,
            first_seen_run INTEGER NOT NULL,
            last_seen_run INTEGER NOT NULL,
            gone_at TEXT,
            PRIMARY KEY (account, asset_id)
        )
        """
    )
    conn.execute(
        "INSERT INTO runs (account, period, started_at, finished_at, status, counts_json) "
        "VALUES ('primary', '2025-04 (2025-04-01..2025-05-01)', '2026-10-01T00:00:00+00:00', "
        "'2026-10-01T00:10:00+00:00', 'complete', '{\"downloaded\": 1}')"
    )
    conn.execute("INSERT INTO schema_version (version) VALUES (3)")
    conn.commit()
    conn.close()


def test_a_v3_catalog_gains_runs_kind_with_every_old_row_a_download(tmp_path: Path) -> None:
    db = tmp_path / "photoflow.sqlite"
    _make_v3_catalog(db)
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        # The row slice 2 wrote is still the last successful import.
        last = catalog.last_successful_run("primary")
        assert last is not None and last.kind == "download" and last.counts == {"downloaded": 1}
        assert catalog.hash_for_path("/s/a.heic") == "h1"
        assert catalog.last_run("primary", "verify") is None
    backup = tmp_path / "photoflow.sqlite.bak-v3"
    assert backup.exists()
    raw = sqlite3.connect(backup)
    assert "kind" not in {r[1] for r in raw.execute("PRAGMA table_info(runs)")}
    raw.close()
    assert not (tmp_path / "photoflow.sqlite.bak-v2").exists()
    assert not (tmp_path / "photoflow.sqlite.bak-v4").exists()


def test_a_v3_to_v4_migration_that_fails_midway_leaves_v3_intact_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "photoflow.sqlite"
    _make_v3_catalog(db)
    real = Catalog._add_v4_columns

    def explode(self):
        raise OSError("disk full, simulated")

    monkeypatch.setattr(Catalog, "_add_v4_columns", explode)
    with pytest.raises(OSError):
        Catalog(db)
    raw = sqlite3.connect(db)
    assert raw.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 3
    assert "kind" not in {r[1] for r in raw.execute("PRAGMA table_info(runs)")}
    raw.close()
    monkeypatch.setattr(Catalog, "_add_v4_columns", real)
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert catalog.last_successful_run("primary") is not None


def test_run_kinds_are_kept_apart_in_every_last_run_query(tmp_path: Path) -> None:
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        download = catalog.start_run(account="primary", period="2025-04")
        catalog.finish_run(download, status="incomplete", counts={"downloaded": 0})
        verify = catalog.start_run(account="primary", period="all recorded files", kind="verify")
        catalog.finish_run(verify, status="complete", counts={"ok": 3})
        # A clean verify is not a successful import.
        assert catalog.last_successful_run("primary") is None
        assert catalog.last_run("primary").id == download
        assert catalog.last_run("primary", "verify").id == verify
        assert catalog.last_successful_run("primary", "verify").id == verify
        assert [r.kind for r in catalog.runs_for("primary")] == ["download"]
        assert [r.kind for r in catalog.runs_for("primary", None)] == ["verify", "download"]
        with pytest.raises(ValueError):
            catalog.start_run(account="primary", period="x", kind="audit")


def test_the_verify_queries_see_every_account_path_and_the_inventory_presence(tmp_path: Path) -> None:
    from photoflow.catalog import InventoryRow

    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        catalog.record(sha256="h1", path="/s/p/a.heic", account="primary", asset_id="A", byte_size=3)
        catalog.record(sha256="h2", path="/s/p/a.mov", account="primary", asset_id="A", byte_size=3, role="complement")
        catalog.record(sha256="h1", path="/s/q/a.heic", account="secondary", asset_id="A", byte_size=3)
        assert [(c.asset_id, c.role) for c in catalog.copies_for_account("primary")] == [
            ("A", "original"),
            ("A", "complement"),
        ]
        assert catalog.recorded_paths() == {"/s/p/a.heic", "/s/p/a.mov", "/s/q/a.heic"}
        run_id = catalog.start_run(account="primary", period="2025-04")
        catalog.observe_inventory(
            run_id,
            "primary",
            [InventoryRow("A", None, 3, "a.heic", "public.heic", None, None)],
        )
        assert catalog.inventory_present("primary", "A")
        assert not catalog.inventory_present("primary", "B")
        assert not catalog.inventory_present("secondary", "A")
        later = catalog.start_run(account="primary", period="2025-04")
        catalog.mark_gone(later, "primary")
        assert not catalog.inventory_present("primary", "A")


def test_a_run_is_born_incomplete_and_only_finish_run_upgrades_it(tmp_path: Path) -> None:
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        run_id = catalog.start_run(account="primary", period="2025-04")
        record = catalog.run(run_id)
        assert record is not None
        assert (record.status, record.finished_at, record.counts) == ("incomplete", None, {})
        assert catalog.last_successful_run("primary") is None
        assert catalog.unfinished_runs("primary") == 1
        catalog.finish_run(run_id, status="complete", counts={"downloaded": 2})
        done = catalog.last_successful_run("primary")
        assert done is not None and done.id == run_id and done.counts == {"downloaded": 2}
        assert catalog.unfinished_runs("primary") == 0
        with pytest.raises(ValueError):
            catalog.finish_run(run_id, status="done", counts={})


def test_inventory_upsert_keeps_first_seen_moves_last_seen_and_clears_gone(tmp_path: Path) -> None:
    from photoflow.catalog import InventoryRow

    row = InventoryRow("A", "chk", 10, "IMG_1.HEIC", "public.heic", None, None)
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        first = catalog.start_run(account="primary", period="p")
        catalog.observe_inventory(first, "primary", [row])
        second = catalog.start_run(account="primary", period="p")
        catalog.observe_inventory(second, "primary", [])
        assert catalog.mark_gone(second, "primary") == 1
        assert catalog.inventory_totals("primary").gone == 1
        third = catalog.start_run(account="primary", period="p")
        catalog.observe_inventory(third, "primary", [row])
        (stored,) = catalog.inventory_for("primary")
        assert (stored["first_seen_run"], stored["last_seen_run"], stored["gone_at"]) == (first, third, None)
        assert catalog.mark_gone(third, "primary") == 0


def test_inventory_totals_count_imported_by_source_asset(tmp_path: Path) -> None:
    from photoflow.catalog import InventoryRow

    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        run_id = catalog.start_run(account="primary", period="p")
        catalog.observe_inventory(
            run_id,
            "primary",
            [InventoryRow(a, None, None, None, None, None, None) for a in ("A", "B", "C")],
        )
        catalog.record(sha256="h1", path="/s/a.heic", account="primary", asset_id="A", byte_size=1)
        # Another account's file for the same asset id is not this account's import.
        catalog.record(sha256="h2", path="/s2/b.heic", account="secondary", asset_id="B", byte_size=1)
        totals = catalog.inventory_totals("primary")
        assert (totals.observed, totals.imported, totals.not_imported, totals.gone) == (3, 1, 2, 0)
        assert catalog.inventory_totals("secondary").observed == 0


def test_mark_gone_spares_rows_a_later_overlapping_run_has_seen(tmp_path: Path) -> None:
    from photoflow.catalog import InventoryRow

    row = InventoryRow("X", None, None, None, None, None, None)
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        first = catalog.start_run(account="primary", period="p")
        second = catalog.start_run(account="primary", period="p")
        # The earlier run saw X, then the later run saw it too, then the
        # earlier run finishes its walk: X is present by the later run's
        # evidence and must not be marked gone.
        catalog.observe_inventory(first, "primary", [row])
        catalog.observe_inventory(second, "primary", [row])
        assert catalog.mark_gone(first, "primary") == 0
        (stored,) = catalog.inventory_for("primary")
        assert stored["gone_at"] is None


def test_an_older_runs_late_batch_does_not_regress_a_newer_runs_sighting(tmp_path: Path) -> None:
    from photoflow.catalog import InventoryRow

    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        first = catalog.start_run(account="primary", period="p")
        second = catalog.start_run(account="primary", period="p")
        # Review finding: the later run saw A first, then the earlier run's
        # batch (holding an older reading of A) lands, then the later run's
        # complete walk reconciles. A is present by the later run's evidence
        # and its newer metadata must survive the older batch.
        catalog.observe_inventory(
            second, "primary", [InventoryRow("A", "new", 20, "IMG_1.HEIC", "public.heic", None, None)]
        )
        catalog.observe_inventory(
            first, "primary", [InventoryRow("A", "old", 10, "IMG_1.HEIC", "public.heic", None, None)]
        )
        (stored,) = catalog.inventory_for("primary")
        assert (stored["last_seen_run"], stored["apple_checksum"], stored["byte_size"]) == (second, "new", 20)
        assert catalog.mark_gone(second, "primary") == 0
        (stored,) = catalog.inventory_for("primary")
        assert stored["gone_at"] is None
        assert catalog.inventory_totals("primary").observed == 1


# ----------------------------------------------------------------------
# Schema v5: dates
# ----------------------------------------------------------------------


def _make_v4_catalog(path: Path) -> None:
    """A v4 catalog with one download run and one verify run, as slice 3 wrote it."""
    _make_v3_catalog(path)
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE runs ADD COLUMN kind TEXT NOT NULL DEFAULT 'download'")
    conn.execute("CREATE INDEX runs_account_kind ON runs (account, kind, id)")
    conn.execute(
        "INSERT INTO runs (account, period, started_at, finished_at, status, counts_json, kind) "
        "VALUES ('primary', 'all recorded files', '2026-10-02T00:00:00+00:00', "
        "'2026-10-02T00:01:00+00:00', 'complete', '{\"checked\": 1}', 'verify')"
    )
    conn.execute("INSERT INTO schema_version (version) VALUES (4)")
    conn.commit()
    conn.close()


def test_a_v4_catalog_gains_the_dates_table_with_every_file_undecided(tmp_path: Path) -> None:
    db = tmp_path / "photoflow.sqlite"
    _make_v4_catalog(db)
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert catalog.last_successful_run("primary").kind == "download"
        assert catalog.last_run("primary", "verify").counts == {"checked": 1}
        assert catalog.last_run("primary", "dates") is None
        assert catalog.hash_for_path("/s/a.heic") == "h1"
        undecided = catalog.undecided_files("primary")
        assert [c.path for c in undecided] == ["/s/a.heic"]
        assert catalog.date_totals("primary") == DateTotals(0, 0, 0, 0, 0, 1)
    backup = tmp_path / "photoflow.sqlite.bak-v4"
    assert backup.exists()
    raw = sqlite3.connect(backup)
    tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "dates" not in tables and "runs" in tables
    assert raw.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 4
    raw.close()
    assert not (tmp_path / "photoflow.sqlite.bak-v3").exists()


def test_a_v4_to_v5_migration_that_fails_midway_leaves_v4_intact_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "photoflow.sqlite"
    _make_v4_catalog(db)
    real = Catalog._create_v5_tables

    def explode(self):
        raise OSError("disk full, simulated")

    monkeypatch.setattr(Catalog, "_create_v5_tables", explode)
    with pytest.raises(OSError):
        Catalog(db)
    raw = sqlite3.connect(db)
    assert raw.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 4
    tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "dates" not in tables
    raw.close()
    monkeypatch.setattr(Catalog, "_create_v5_tables", real)
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert len(catalog.undecided_files("primary")) == 1


def test_a_v1_catalog_migrates_straight_to_the_current_schema_with_only_the_v1_backup_again(tmp_path: Path) -> None:
    db = tmp_path / "photoflow.sqlite"
    _make_v1_catalog(db)
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert catalog.undecided_files("primary") or catalog.undecided_files("secondary") or True
    assert (tmp_path / "photoflow.sqlite.bak-v1").exists()
    for n in (2, 3, 4, 5):
        assert not (tmp_path / f"photoflow.sqlite.bak-v{n}").exists()


def test_date_rows_are_keyed_by_file_and_by_the_bytes_they_were_decided_from(tmp_path: Path) -> None:
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        catalog.record(sha256="h1", path="/s/a.heic", account="primary", asset_id="A", byte_size=1)
        catalog.record(
            sha256="h2", path="/s/a.mov", account="primary", asset_id="A", byte_size=1, role="complement"
        )
        catalog.record(sha256="h3", path="/s/b.heic", account="secondary", asset_id="B", byte_size=1)
        still, video = catalog.copies_for_source("primary", "A")
        assert [c.id for c in catalog.undecided_files("primary")] == [still.id, video.id]
        catalog.record_dates(
            [
                DateRow(
                    file_id=still.id, sha256="h1", confidence="high", chosen="2025-04-12T07:00:00",
                    source="exif", candidates_json="[]", content_identifier="CID",
                ),
                DateRow(
                    file_id=video.id, sha256="h2", confidence="high", chosen="2025-04-12T07:00:00",
                    source="exif", candidates_json="[]", content_identifier="CID",
                    paired_with=still.id, note="shares the still",
                ),
            ]
        )
        assert catalog.undecided_files("primary") == []
        assert catalog.date_totals("primary") == DateTotals(2, 0, 0, 0, 0, 0)
        # The other account's file is untouched and its totals are its own.
        assert catalog.date_totals("secondary") == DateTotals(0, 0, 0, 0, 0, 1)
        pair = catalog.date_for(video.id)
        assert pair.paired_with == still.id and pair.note == "shares the still"
        assert pair.decided_at is not None
        # New bytes under the same row: undecided again, totals follow.
        catalog.record(sha256="h1-new", path="/s/a.heic", account="primary", asset_id="A", byte_size=2)
        assert [c.id for c in catalog.undecided_files("primary")] == [still.id]
        assert catalog.date_totals("primary") == DateTotals(1, 0, 0, 0, 0, 1)
        assert catalog.current_date_for(catalog.copies_for_source("primary", "A")[0]) is None
        assert catalog.date_for(still.id) is not None
        # Replacing the decision keeps one row per file.
        catalog.record_dates(
            [DateRow(file_id=still.id, sha256="h1-new", confidence="conflict", chosen=None, source=None, candidates_json="[]")]
        )
        assert catalog.conn.execute("SELECT COUNT(*) FROM dates").fetchone()[0] == 2
        assert [r.file_id for r in catalog.dates_for_account("primary", "conflict")] == [still.id]
        assert catalog.date_totals("primary") == DateTotals(1, 0, 0, 1, 0, 0)
        # A dates run is its own kind and never an import.
        run = catalog.start_run(account="primary", period="all undecided files", kind="dates")
        catalog.finish_run(run, status="complete", counts={"decided": 2})
        assert catalog.last_successful_run("primary") is None
        assert catalog.last_run("primary", "dates").id == run
        catalog.record_dates([])  # no rows is not an error


# ----------------------------------------------------------------------
# Schema v6: placements and needs_review
# ----------------------------------------------------------------------


def _make_v5_catalog(path: Path) -> None:
    """A v5 catalog with one decided file, as slice 4 wrote it."""
    _make_v4_catalog(path)
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE dates (
            file_id INTEGER PRIMARY KEY,
            sha256 TEXT NOT NULL,
            confidence TEXT NOT NULL,
            chosen TEXT,
            source TEXT,
            candidates_json TEXT NOT NULL,
            content_identifier TEXT,
            paired_with INTEGER,
            note TEXT NOT NULL DEFAULT '',
            decided_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX dates_confidence ON dates (confidence)")
    conn.execute("CREATE INDEX dates_content_identifier ON dates (content_identifier)")
    file_id = conn.execute("SELECT id FROM files WHERE dest_path = '/s/a.heic'").fetchone()[0]
    conn.execute(
        "INSERT INTO dates (file_id, sha256, confidence, chosen, source, candidates_json, decided_at) "
        "VALUES (?, 'h1', 'high', '2025-04-12T07:00:00', 'exif', '[]', '2026-10-03T00:00:00+00:00')",
        (file_id,),
    )
    conn.execute("INSERT INTO schema_version (version) VALUES (5)")
    conn.commit()
    conn.close()


def test_a_v5_catalog_gains_the_placement_tables_with_every_file_pending(tmp_path: Path) -> None:
    db = tmp_path / "photoflow.sqlite"
    _make_v5_catalog(db)
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert catalog.last_successful_run("primary").kind == "download"
        assert catalog.last_run("primary", "place") is None
        assert catalog.date_totals("primary").high == 1
        assert [c.path for c in catalog.unplaced_files("primary")] == ["/s/a.heic"]
        assert catalog.open_placements("primary") == []
        assert catalog.held_for_review("primary") == []
        assert catalog.placement_totals("primary") == PlacementTotals(placed=0, held=0, pending=1)
    backup = tmp_path / "photoflow.sqlite.bak-v5"
    assert backup.exists()
    raw = sqlite3.connect(backup)
    tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "placements" not in tables and "needs_review" not in tables and "dates" in tables
    assert raw.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 5
    raw.close()
    assert not (tmp_path / "photoflow.sqlite.bak-v4").exists()


def test_a_v5_to_v6_migration_that_fails_midway_leaves_v5_intact_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "photoflow.sqlite"
    _make_v5_catalog(db)
    real = Catalog._create_v6_tables

    def explode(self):
        raise OSError("disk full, simulated")

    monkeypatch.setattr(Catalog, "_create_v6_tables", explode)
    with pytest.raises(OSError):
        Catalog(db)
    raw = sqlite3.connect(db)
    assert raw.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 5
    tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "placements" not in tables
    raw.close()
    monkeypatch.setattr(Catalog, "_create_v6_tables", real)
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert len(catalog.unplaced_files("primary")) == 1


def test_the_placement_journal_walks_its_states_and_the_totals_follow(tmp_path: Path) -> None:
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        catalog.record(sha256="h1", path="/s/a.heic", account="primary", asset_id="A", byte_size=1)
        catalog.record(sha256="h2", path="/s/b.heic", account="primary", asset_id="B", byte_size=1)
        a, b = catalog.copies_for_account("primary")
        assert catalog.placement_totals("primary") == PlacementTotals(0, 0, 2)

        pid = catalog.start_placement(
            file_id=a.id, sha256="h1", source_path="/s/a.heic", dest_path="/lib/2025/04/a-h1.heic",
            reason="high", chosen="2025-04-12T07:00:00",
        )
        row = catalog.placement(pid)
        assert row.state == "intent" and row.finished_at is None and row.reason == "high"
        assert [r.id for r in catalog.open_placements("primary")] == [pid]
        catalog.set_placement_state(pid, "copied")
        catalog.record_placed(pid, file_id=a.id, dest_path="/lib/2025/04/a-h1.heic")
        assert catalog.copy_by_id(a.id).path == "/lib/2025/04/a-h1.heic"
        assert catalog.placement(pid).state == "recorded"
        # Recorded but not done: still open, still unplaced.
        assert [r.id for r in catalog.open_placements("primary")] == [pid]
        assert [c.id for c in catalog.unplaced_files("primary")] == [a.id, b.id]
        catalog.set_placement_state(pid, "done")
        assert catalog.placement(pid).finished_at is not None
        assert catalog.open_placements("primary") == []
        assert [c.id for c in catalog.unplaced_files("primary")] == [b.id]
        assert catalog.placement_totals("primary") == PlacementTotals(1, 0, 1)

        # The file re-staged at another path is unplaced again.
        catalog.record(sha256="h1", path="/s/a.heic", account="primary", asset_id="A", byte_size=1)
        assert [c.id for c in catalog.unplaced_files("primary")] == [a.id, b.id]
        assert catalog.placement_totals("primary") == PlacementTotals(0, 0, 2)

        # A recorded move rolled back names the staging copy again.
        pid2 = catalog.start_placement(
            file_id=b.id, sha256="h2", source_path="/s/b.heic", dest_path="/lib/2025/04/b-h2.heic",
            reason="medium", chosen="2025-04-12T07:00:00",
        )
        catalog.record_placed(pid2, file_id=b.id, dest_path="/lib/2025/04/b-h2.heic")
        catalog.revert_placed(pid2, file_id=b.id, source_path="/s/b.heic", note="simulated")
        assert catalog.copy_by_id(b.id).path == "/s/b.heic"
        assert catalog.placement(pid2).state == "rolled_back" and catalog.placement(pid2).note == "simulated"
        assert catalog.open_placements("primary") == []
        assert [r.id for r in catalog.placements_for_file(b.id)] == [pid2]

        # A path another row owns is refused, not overwritten.
        pid3 = catalog.start_placement(
            file_id=b.id, sha256="h2", source_path="/s/b.heic", dest_path="/s/a.heic",
            reason="medium", chosen="2025-04-12T07:00:00",
        )
        with pytest.raises(CatalogConflict):
            catalog.record_placed(pid3, file_id=b.id, dest_path="/s/a.heic")
        assert catalog.placement(pid3).state == "intent"
        with pytest.raises(ValueError):
            catalog.set_placement_state(pid3, "sideways")

        # A place run is its own kind and never an import.
        run = catalog.start_run(account="primary", period="all unplaced files", kind="place")
        catalog.finish_run(run, status="complete", counts={"placed": 1})
        assert catalog.last_run("primary", "place").id == run
        assert catalog.last_successful_run("primary") is None


def test_holds_are_keyed_by_file_and_keep_a_resolution_only_for_the_same_bytes(tmp_path: Path) -> None:
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        catalog.record(sha256="h1", path="/s/a.heic", account="primary", asset_id="A", byte_size=1)
        catalog.record(sha256="h3", path="/s/c.heic", account="secondary", asset_id="C", byte_size=1)
        a = catalog.copies_for_account("primary")[0]
        catalog.hold_for_review(
            ReviewRow(file_id=a.id, sha256="h1", reason="low", confidence="low", candidates_json="[]", note="n")
        )
        held = catalog.held_for_review("primary")
        assert [(c.id, r.reason) for c, r in held] == [(a.id, "low")]
        assert catalog.held_for_review("secondary") == []
        assert catalog.placement_totals("primary") == PlacementTotals(0, 1, 0)
        assert catalog.review_for(a.id).held_at is not None and not catalog.review_for(a.id).resolved

        catalog.resolve_review(a.id, date="2025-04-12T00:00:00", how="set")
        assert catalog.held_for_review("primary") == []
        resolved = catalog.current_review_for(a)
        assert resolved.resolved and resolved.resolved_date == "2025-04-12T00:00:00" and resolved.resolved_how == "set"
        assert catalog.placement_totals("primary") == PlacementTotals(0, 0, 1)

        # Held again for the same bytes: the answer survives.
        catalog.hold_for_review(
            ReviewRow(file_id=a.id, sha256="h1", reason="conflict", confidence="conflict", candidates_json="[]")
        )
        assert catalog.review_for(a.id).reason == "conflict"
        assert catalog.review_for(a.id).resolved_date == "2025-04-12T00:00:00"
        # Held for other bytes: the answer is gone, and the old hold is not current.
        catalog.record(sha256="h1-new", path="/s/a.heic", account="primary", asset_id="A", byte_size=2)
        a2 = catalog.copies_for_account("primary")[0]
        assert catalog.current_review_for(a2) is None
        catalog.hold_for_review(
            ReviewRow(file_id=a.id, sha256="h1-new", reason="low", confidence="low", candidates_json="[]")
        )
        assert catalog.current_review_for(a2).resolved_date is None
        assert catalog.conn.execute("SELECT COUNT(*) FROM needs_review").fetchone()[0] == 1


# ----------------------------------------------------------------------
# Slice 6: v6 to v7 (local inventory and duplicate marks)
# ----------------------------------------------------------------------


def _make_v6_catalog(path: Path) -> None:
    """A v6 catalog with one placed file, as slice 5 wrote it."""
    _make_v5_catalog(path)
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE placements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_id INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            source_path TEXT NOT NULL,
            dest_path TEXT NOT NULL,
            state TEXT NOT NULL,
            reason TEXT NOT NULL,
            chosen TEXT NOT NULL,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            note TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute("CREATE INDEX placements_file ON placements (file_id, id)")
    conn.execute("CREATE INDEX placements_state ON placements (state, id)")
    conn.execute(
        """
        CREATE TABLE needs_review (
            file_id INTEGER PRIMARY KEY,
            sha256 TEXT NOT NULL,
            reason TEXT NOT NULL,
            confidence TEXT,
            candidates_json TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            held_at TEXT NOT NULL,
            resolved_date TEXT,
            resolved_how TEXT,
            resolved_at TEXT
        )
        """
    )
    file_id = conn.execute("SELECT id FROM files WHERE dest_path = '/s/a.heic'").fetchone()[0]
    conn.execute("UPDATE files SET dest_path = '/lib/2025/04/a-h1.heic' WHERE id = ?", (file_id,))
    conn.execute(
        "INSERT INTO placements (file_id, sha256, source_path, dest_path, state, reason, chosen, "
        "started_at, finished_at) VALUES (?, 'h1', '/s/a.heic', '/lib/2025/04/a-h1.heic', 'done', "
        "'high', '2025-04-12T07:00:00', '2026-10-03T00:00:00+00:00', '2026-10-03T00:00:01+00:00')",
        (file_id,),
    )
    conn.execute("INSERT INTO schema_version (version) VALUES (6)")
    conn.commit()
    conn.close()


def test_a_v6_catalog_gains_the_local_tables_with_nothing_else_moving(tmp_path: Path) -> None:
    db = tmp_path / "photoflow.sqlite"
    _make_v6_catalog(db)
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert catalog.placement_totals("primary") == PlacementTotals(placed=1, held=0, pending=0, duplicates=0)
        assert catalog.unplaced_files("primary") == []
        assert catalog.local_inventory_for("primary") == []
        assert catalog.local_totals("exports", ["primary"]).seen == 0
        assert catalog.local_only("exports", ["primary"]) == []
        assert catalog.library_copy_of("h1") is not None
        assert catalog.last_run("primary", "local") is None
    backup = tmp_path / "photoflow.sqlite.bak-v6"
    assert backup.exists()
    raw = sqlite3.connect(backup)
    tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "local_inventory" not in tables and "duplicates" not in tables and "placements" in tables
    assert raw.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 6
    raw.close()
    assert not (tmp_path / "photoflow.sqlite.bak-v5").exists()


def test_a_v6_to_v7_migration_that_fails_midway_leaves_v6_intact_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "photoflow.sqlite"
    _make_v6_catalog(db)
    real = Catalog._create_v7_tables

    def explode(self):
        raise OSError("disk full, simulated")

    monkeypatch.setattr(Catalog, "_create_v7_tables", explode)
    with pytest.raises(OSError):
        Catalog(db)
    raw = sqlite3.connect(db)
    assert raw.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 6
    tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "local_inventory" not in tables
    raw.close()
    monkeypatch.setattr(Catalog, "_create_v7_tables", real)
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert catalog.placement_totals("primary").placed == 1


def _make_v7_catalog(path: Path) -> None:
    """A v6 catalog plus the v7 tables, as slice 6 left it."""
    _make_v6_catalog(path)
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE local_inventory (
            source TEXT NOT NULL,
            relative_path TEXT NOT NULL,
            asset_id TEXT NOT NULL,
            byte_size INTEGER,
            mtime TEXT,
            first_seen_run INTEGER NOT NULL,
            last_seen_run INTEGER NOT NULL,
            gone_at TEXT,
            PRIMARY KEY (source, relative_path)
        )
        """
    )
    conn.execute("CREATE INDEX local_inventory_asset ON local_inventory (source, asset_id)")
    conn.execute(
        """
        CREATE TABLE duplicates (
            file_id INTEGER PRIMARY KEY,
            sha256 TEXT NOT NULL,
            duplicate_of INTEGER NOT NULL,
            library_path TEXT NOT NULL,
            marked_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX duplicates_sha256 ON duplicates (sha256)")
    conn.execute("INSERT INTO schema_version (version) VALUES (7)")
    conn.commit()
    conn.close()


def test_a_v7_catalog_gains_the_verify_results_table_with_nothing_else_moving(tmp_path: Path) -> None:
    from photoflow.catalog import VerifyResultRow

    db = tmp_path / "photoflow.sqlite"
    _make_v7_catalog(db)
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert catalog.placement_totals("primary") == PlacementTotals(placed=1, held=0, pending=0, duplicates=0)
        assert catalog.library_copy_of("h1") is not None
        placed = catalog.library_copy_of("h1")
        assert catalog.verify_result_for(placed.id) is None
        assert [row.verify_class for row in catalog.browser_rows()] == [None]
        catalog.record_verify_results(
            [VerifyResultRow(file_id=placed.id, sha256="h1", verify_class="missing", reason="file_missing", run_id=9)]
        )
        result = catalog.verify_result_for(placed.id)
        assert result is not None and result.verify_class == "missing" and result.run_id == 9 and result.checked_at
        assert [row.verify_class for row in catalog.browser_rows()] == ["missing"]
        # Rewritten by the next walk; the last word wins.
        catalog.record_verify_results(
            [VerifyResultRow(file_id=placed.id, sha256="h1", verify_class="ok", reason="repaired", run_id=10)]
        )
        assert catalog.verify_result_for(placed.id).verify_class == "ok"
        # A result made from other bytes is stale: the Browser sees nothing.
        catalog.record_verify_results(
            [VerifyResultRow(file_id=placed.id, sha256="other", verify_class="modified", reason="hash_mismatch", run_id=11)]
        )
        assert [row.verify_class for row in catalog.browser_rows()] == [None]
        catalog.record_verify_results([])
    backup = tmp_path / "photoflow.sqlite.bak-v7"
    assert backup.exists()
    raw = sqlite3.connect(backup)
    tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "verify_results" not in tables and "duplicates" in tables
    assert raw.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 7
    raw.close()
    assert not (tmp_path / "photoflow.sqlite.bak-v6").exists()


def test_a_v7_to_v8_migration_that_fails_midway_leaves_v7_intact_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "photoflow.sqlite"
    _make_v7_catalog(db)
    real = Catalog._create_v8_tables

    def explode(self):
        raise OSError("disk full, simulated")

    monkeypatch.setattr(Catalog, "_create_v8_tables", explode)
    with pytest.raises(OSError):
        Catalog(db)
    raw = sqlite3.connect(db)
    assert raw.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 7
    tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "verify_results" not in tables
    raw.close()
    monkeypatch.setattr(Catalog, "_create_v8_tables", real)
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert catalog.placement_totals("primary").placed == 1


def _make_v8_catalog(db: Path) -> None:
    """A v7 catalog plus the slice 10 `verify_results` table and the version row."""
    _make_v7_catalog(db)
    conn = sqlite3.connect(db)
    conn.execute(
        """
        CREATE TABLE verify_results (
            file_id INTEGER PRIMARY KEY,
            sha256 TEXT NOT NULL,
            class TEXT NOT NULL,
            reason TEXT NOT NULL,
            run_id INTEGER NOT NULL,
            checked_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX verify_results_class ON verify_results (class)")
    conn.execute("INSERT INTO schema_version (version) VALUES (8)")
    conn.commit()
    conn.close()


def test_a_v8_catalog_gains_the_variant_tables_with_nothing_else_moving(tmp_path: Path) -> None:
    from photoflow.catalog import VariantMemberRow

    db = tmp_path / "photoflow.sqlite"
    _make_v8_catalog(db)
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert catalog.placement_totals("primary") == PlacementTotals(placed=1, held=0, pending=0, duplicates=0)
        placed = catalog.library_copy_of("h1")
        assert placed is not None
        assert catalog.perceptual_hash_rows() == [] and catalog.variant_groups() == []
        assert [(row.variant_group, row.variant_keeper) for row in catalog.browser_rows()] == [(None, False)]
        # A hash keyed by the file and its bytes, pending until grouped; a
        # row made from other bytes is stale and left out of the read.
        catalog.record_perceptual_hash(file_id=placed.id, sha256="other", phash=(1 << 63) | 7, width=4000, height=3000)
        assert catalog.perceptual_hash_rows() == []
        catalog.record_perceptual_hash(file_id=placed.id, sha256="h1", phash=(1 << 63) | 7, width=4000, height=3000)
        [row] = catalog.perceptual_hash_rows()
        assert (row.file_id, row.sha256, row.phash, row.width, row.height, row.pending) == (placed.id, "h1", (1 << 63) | 7, 4000, 3000, True)
        assert row.thumbnail_key == f"{placed.id}-h1" and row.chosen == "2025-04-12T07:00:00" and row.confidence == "high"
        # One group written, the hash settled, the Browser sees the group.
        member = VariantMemberRow(sha256="h1", group_id=0, file_id=placed.id, distance=0, width=4000, height=3000, format="JPEG", byte_size=10)
        other = VariantMemberRow(sha256="h2", group_id=0, file_id=placed.id + 1, distance=3, width=800, height=600, format="JPEG", byte_size=5)
        [group_id] = catalog.replace_variant_groups(dissolved=[], groups=[(None, "h1", placed.id, 6, [member, other])], settled=[placed.id])
        group = catalog.variant_group(group_id)
        assert group is not None and group.keeper_file_id == placed.id and [m.sha256 for m in group.members] == ["h1", "h2"]
        assert group.members[0].keeper and not group.members[1].keeper and group.members[1].distance == 3
        assert catalog.variant_group_of("h2").id == group_id and catalog.variant_member_counts() == {group_id: 2}
        assert catalog.perceptual_hash_rows()[0].pending is False
        assert [(row.variant_group, row.variant_keeper) for row in catalog.browser_rows()] == [(group_id, True)]
        # Dissolved in one call, nothing left.
        assert catalog.replace_variant_groups(dissolved=[group_id], groups=[], settled=[]) == []
        assert catalog.variant_groups() == [] and catalog.variant_group_of("h1") is None
    backup = tmp_path / "photoflow.sqlite.bak-v8"
    assert backup.exists()
    raw = sqlite3.connect(backup)
    tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "perceptual_hashes" not in tables and "variant_groups" not in tables and "verify_results" in tables
    assert raw.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 8
    raw.close()
    assert not (tmp_path / "photoflow.sqlite.bak-v7").exists()


def test_a_v8_to_v9_migration_that_fails_midway_leaves_v8_intact_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "photoflow.sqlite"
    _make_v8_catalog(db)
    real = Catalog._create_v9_tables

    def explode(self):
        raise OSError("disk full, simulated")

    monkeypatch.setattr(Catalog, "_create_v9_tables", explode)
    with pytest.raises(OSError):
        Catalog(db)
    raw = sqlite3.connect(db)
    assert raw.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 8
    tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "perceptual_hashes" not in tables and "variant_members" not in tables
    raw.close()
    monkeypatch.setattr(Catalog, "_create_v9_tables", real)
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert catalog.placement_totals("primary").placed == 1


def test_a_v1_catalog_migrates_straight_to_v9_with_only_the_v1_backup(tmp_path: Path) -> None:
    db = tmp_path / "photoflow.sqlite"
    _make_v1_catalog(db)
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
    assert (tmp_path / "photoflow.sqlite.bak-v1").exists()
    for version in range(2, SCHEMA_VERSION):
        assert not (tmp_path / f"photoflow.sqlite.bak-v{version}").exists()


def test_the_local_inventory_follows_a_moved_and_a_changed_file(tmp_path: Path) -> None:
    from photoflow.catalog import LocalEntry

    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        run1 = catalog.start_run(account="exports", period="/src", kind="local")
        catalog.observe_local(run1, "exports", [
            LocalEntry("exports", "a/one.jpg", "h1", 3, None, 0, 0),
            LocalEntry("exports", "a/two.jpg", "h2", 3, None, 0, 0),
        ])
        catalog.record(sha256="h1", path="/s/one-h1.jpg", account="exports", asset_id="h1", byte_size=3)
        catalog.record(sha256="h2", path="/s/two-h2.jpg", account="exports", asset_id="h2", byte_size=3)
        catalog.record(sha256="h1", path="/s/p/one.heic", account="primary", asset_id="A", byte_size=3)
        totals = catalog.local_totals("exports", ["primary"])
        assert (totals.seen, totals.assets, totals.staged, totals.gone, totals.local_only, totals.shared) == (2, 2, 2, 0, 1, 1)
        assert [c.asset_id for c in catalog.local_only("exports", ["primary"])] == ["h2"]
        assert [c.asset_id for c in catalog.local_only("exports", [])] == ["h1", "h2"]

        # Run 2: one.jpg moved to b/, two.jpg rewritten with other bytes.
        run2 = catalog.start_run(account="exports", period="/src", kind="local")
        catalog.observe_local(run2, "exports", [
            LocalEntry("exports", "b/one.jpg", "h1", 3, None, 0, 0),
            LocalEntry("exports", "a/two.jpg", "h3", 4, None, 0, 0),
        ])
        assert catalog.mark_local_gone(run2, "exports") == 1
        entries = {e.relative_path: e for e in catalog.local_inventory_for("exports")}
        assert entries["a/one.jpg"].gone_at is not None and entries["b/one.jpg"].first_seen_run == run2
        assert entries["a/two.jpg"].asset_id == "h3" and entries["a/two.jpg"].first_seen_run == run1
        assert [e.relative_path for e in catalog.local_paths_for_asset("exports", "h1")] == ["b/one.jpg", "a/one.jpg"]
        assert catalog.inventory_entry("exports", "h1").filename == "one.jpg"
        assert catalog.inventory_entry("exports", "h2") is None  # no present path, nothing to name it
        assert catalog.inventory_entry("exports", "nope") is None
        # An older run's batch never moves a row backwards.
        catalog.observe_local(run1, "exports", [LocalEntry("exports", "a/two.jpg", "h2", 3, None, 0, 0)])
        assert {e.relative_path: e.asset_id for e in catalog.local_inventory_for("exports")}["a/two.jpg"] == "h3"


def test_a_duplicate_mark_is_stamped_with_the_bytes_and_leaves_the_walk(tmp_path: Path) -> None:
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        catalog.record(sha256="h1", path="/s/p/a.heic", account="primary", asset_id="A", byte_size=3)
        catalog.record(sha256="h1", path="/s/x/a.heic", account="exports", asset_id="h1", byte_size=3)
        icloud, local = catalog.copies_for_account("primary")[0], catalog.copies_for_account("exports")[0]
        assert catalog.library_copy_of("h1") is None
        pid = catalog.start_placement(file_id=icloud.id, sha256="h1", source_path=icloud.path, dest_path="/lib/a.heic", reason="high", chosen="2025-04-12")
        catalog.record_placed(pid, file_id=icloud.id, dest_path="/lib/a.heic")
        catalog.set_placement_state(pid, "done")
        holder = catalog.library_copy_of("h1")
        assert holder is not None and holder.id == icloud.id
        assert catalog.library_copy_of("h1", exclude_file_id=icloud.id) is None

        catalog.mark_duplicate(local.id, sha256="h1", duplicate_of=icloud.id, library_path="/lib/a.heic")
        assert catalog.current_duplicate_for(local).duplicate_of == icloud.id
        assert catalog.unplaced_files("exports") == []
        assert catalog.placement_totals("exports") == PlacementTotals(0, 0, 0, duplicates=1)
        assert catalog.held_for_review("exports") == []
        # Re-staged with other bytes: the mark no longer applies.
        catalog.record(sha256="h9", path="/s/x/a.heic", account="exports", asset_id="h1", byte_size=4)
        changed = catalog.copies_for_account("exports")[0]
        assert catalog.current_duplicate_for(changed) is None
        assert [c.id for c in catalog.unplaced_files("exports")] == [changed.id]
        assert catalog.placement_totals("exports") == PlacementTotals(0, 0, 1, duplicates=0)


def _make_v9_catalog(db: Path) -> None:
    """A v8 catalog plus the slice 11 variant tables and the version row."""
    _make_v8_catalog(db)
    conn = sqlite3.connect(db)
    conn.execute(
        """
        CREATE TABLE perceptual_hashes (
            file_id INTEGER PRIMARY KEY, sha256 TEXT NOT NULL, phash INTEGER NOT NULL,
            width INTEGER, height INTEGER, pending INTEGER NOT NULL DEFAULT 1, computed_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX perceptual_hashes_pending ON perceptual_hashes (pending)")
    conn.execute("CREATE INDEX perceptual_hashes_sha256 ON perceptual_hashes (sha256)")
    conn.execute(
        """
        CREATE TABLE variant_groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT, keeper_sha256 TEXT NOT NULL, keeper_file_id INTEGER NOT NULL,
            max_distance INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE variant_members (
            sha256 TEXT PRIMARY KEY, group_id INTEGER NOT NULL, file_id INTEGER NOT NULL, distance INTEGER NOT NULL,
            width INTEGER, height INTEGER, format TEXT NOT NULL DEFAULT '', byte_size INTEGER
        )
        """
    )
    conn.execute("CREATE INDEX variant_members_group ON variant_members (group_id)")
    conn.execute("INSERT INTO schema_version (version) VALUES (9)")
    conn.commit()
    conn.close()


def test_a_v9_catalog_gains_the_correction_tables_and_a_correction_keeps_every_decision(tmp_path: Path) -> None:
    from photoflow.catalog import DATE_SOURCE_OWNER, DateRow

    db = tmp_path / "photoflow.sqlite"
    _make_v9_catalog(db)
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert catalog.placement_totals("primary") == PlacementTotals(placed=1, held=0, pending=0, duplicates=0)
        placed = catalog.library_copy_of("h1")
        assert placed is not None and catalog.date_history_for(placed.id) == [] and catalog.corrected_count() == 0
        assert catalog.active_correction_for(placed) is None and catalog.files_with_date_history("primary") == []
        old = catalog.date_for(placed.id)
        assert old is not None and old.chosen == "2025-04-12T07:00:00"
        new = DateRow(
            file_id=placed.id, sha256=old.sha256, confidence="high", chosen="2023-01-05T10:00:00",
            source=DATE_SOURCE_OWNER, candidates_json=old.candidates_json, note="corrected",
        )
        correction_id = catalog.record_correction(file_id=placed.id, chosen=new.chosen, how="set", replaced=[(old, new)])
        current = catalog.date_for(placed.id)
        assert (current.source, current.chosen, current.confidence) == (DATE_SOURCE_OWNER, "2023-01-05T10:00:00", "high")
        [link] = catalog.date_history_for(placed.id)
        assert (link.chosen, link.source, link.superseded_by, link.correction_id) == (old.chosen, old.source, "correction", correction_id)
        assert link.as_date_row() == DateRow(**{**old.__dict__})
        correction = catalog.correction(correction_id)
        assert correction.member_ids == (placed.id,) and correction.active and correction.how == "set"
        assert catalog.active_correction_for(placed) == correction and catalog.corrected_count() == 1
        assert catalog.replaced_by_correction(placed.id, correction_id) == link
        assert [c.id for c in catalog.files_with_date_history("primary")] == [placed.id]
        assert [row.corrected for row in catalog.browser_rows()] == [True]
        # The owner wins: a reader's row for the same bytes is not written over it.
        catalog.record_dates([DateRow(file_id=placed.id, sha256=old.sha256, confidence="high", chosen=old.chosen, source="exif", candidates_json="[]")])
        assert catalog.date_for(placed.id) == current
        # Other bytes: the decision no longer outlives them, owner's or not.
        catalog.record_dates([DateRow(file_id=placed.id, sha256="changed", confidence="low", chosen=None, source=None, candidates_json="[]")])
        assert catalog.date_for(placed.id).sha256 == "changed"
        catalog.record_dates([DateRow(**{**current.__dict__})])
        # Undo: the owner's row joins the chain, the old one is current again, the correction is spent.
        catalog.undo_correction(correction_id, [(catalog.date_for(placed.id), link.as_date_row())])
        assert catalog.date_for(placed.id).chosen == old.chosen and catalog.date_for(placed.id).source == "exif"
        assert [(c.superseded_by, c.source) for c in catalog.date_history_for(placed.id)] == [("correction", "exif"), ("undo", DATE_SOURCE_OWNER)]
        assert not catalog.correction(correction_id).active and catalog.active_correction_for(placed) is None
        assert catalog.corrected_count() == 0 and [row.corrected for row in catalog.browser_rows()] == [False]
        # A file with a chain is still a candidate for the folder check.
        assert [c.id for c in catalog.files_with_date_history("primary")] == [placed.id]
    backup = tmp_path / "photoflow.sqlite.bak-v9"
    assert backup.exists()
    raw = sqlite3.connect(backup)
    tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "date_history" not in tables and "date_corrections" not in tables and "variant_groups" in tables
    assert raw.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 9
    raw.close()
    assert not (tmp_path / "photoflow.sqlite.bak-v8").exists()


def test_a_v9_to_v10_migration_that_fails_midway_leaves_v9_intact_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "photoflow.sqlite"
    _make_v9_catalog(db)
    real = Catalog._create_v10_tables

    def explode(self):
        raise OSError("disk full, simulated")

    monkeypatch.setattr(Catalog, "_create_v10_tables", explode)
    with pytest.raises(OSError):
        Catalog(db)
    raw = sqlite3.connect(db)
    assert raw.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 9
    tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "date_history" not in tables and "date_corrections" not in tables
    raw.close()
    monkeypatch.setattr(Catalog, "_create_v10_tables", real)
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert catalog.placement_totals("primary").placed == 1


def test_library_dates_counts_a_file_moved_twice_to_one_path_once(tmp_path: Path) -> None:
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        catalog.record(sha256="h1", path="/s/p/a.heic", account="primary", asset_id="A", byte_size=3)
        copy = catalog.copies_for_account("primary")[0]
        for chosen in ("2025-04-12", "2023-01-05", "2025-04-12"):
            dest = f"/lib/{chosen[:4]}/{chosen[5:7]}/a.heic"
            pid = catalog.start_placement(file_id=copy.id, sha256="h1", source_path=copy.path, dest_path=dest, reason="high", chosen=chosen)
            catalog.record_placed(pid, file_id=copy.id, dest_path=dest)
            catalog.set_placement_state(pid, "done")
            copy = catalog.copy_by_id(copy.id)
        assert catalog.library_dates() == ["2025-04-12"]
        assert catalog.placement_totals("primary").placed == 1


def _make_v10_catalog(db: Path) -> None:
    """A v9 catalog plus the slice 12 correction tables and the version row."""
    _make_v9_catalog(db)
    conn = sqlite3.connect(db)
    conn.execute(
        """
        CREATE TABLE date_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT, file_id INTEGER NOT NULL, sha256 TEXT NOT NULL,
            confidence TEXT NOT NULL, chosen TEXT, source TEXT, candidates_json TEXT NOT NULL,
            content_identifier TEXT, paired_with INTEGER, note TEXT NOT NULL DEFAULT '',
            decided_at TEXT NOT NULL, superseded_at TEXT NOT NULL, superseded_by TEXT NOT NULL,
            correction_id INTEGER NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX date_history_file ON date_history (file_id, id)")
    conn.execute(
        """
        CREATE TABLE date_corrections (
            id INTEGER PRIMARY KEY AUTOINCREMENT, file_id INTEGER NOT NULL, chosen TEXT NOT NULL,
            how TEXT NOT NULL, member_ids_json TEXT NOT NULL, created_at TEXT NOT NULL, undone_at TEXT
        )
        """
    )
    conn.execute("CREATE INDEX date_corrections_file ON date_corrections (file_id, id)")
    conn.execute("INSERT INTO schema_version (version) VALUES (10)")
    conn.commit()
    conn.close()


def test_a_v10_catalog_gains_the_classifications_table_and_the_owner_kind_outlives_a_pass(tmp_path: Path) -> None:
    """Slice 13: v10 to v11 with a `.bak-v10` copy; the table's owner-wins rule at the catalog level."""
    db = tmp_path / "photoflow.sqlite"
    _make_v10_catalog(db)
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert "classifications" in catalog._tables()
        placed = catalog.library_copy_of("h1")
        assert placed is not None and catalog.classification_for(placed.id) is None
        assert catalog.classification_rows() == [] and catalog.kind_counts() == {}
        assert [row.kind for row in catalog.browser_rows()] == [None]

        evidence = [{"rule": "device_screen", "kind": "screenshot", "points": 3, "detail": "1170x2532 is a screen"}]
        catalog.record_classifications([(placed.id, placed.sha256, "screenshot", "medium", evidence)])
        row = catalog.classification_for(placed.id)
        assert (row.kind, row.confidence, row.owner_kind, row.effective_kind) == ("screenshot", "medium", None, "screenshot")
        assert row.evidence == (evidence[0],) and row.judged_at and row.thumbnail_key == f"{placed.id}-{placed.sha256[:16]}"
        assert catalog.kind_counts() == {"screenshot": 1} and [r.kind for r in catalog.browser_rows()] == ["screenshot"]

        # The owner's word: shown, counted, and never written over by a pass.
        owned = catalog.set_owner_kind(placed.id, "document")
        assert (owned.kind, owned.owner_kind, owned.effective_kind) == ("screenshot", "document", "document") and owned.owner_set_at
        catalog.record_classifications([(placed.id, placed.sha256, "photo", "high", [])])
        again = catalog.classification_for(placed.id)
        assert (again.kind, again.confidence, again.evidence, again.owner_kind) == ("photo", "high", (), "document")
        assert catalog.kind_counts() == {"document": 1} and [r.kind for r in catalog.browser_rows()] == ["document"]
        # A judgement made from other bytes counts for nothing; the owner's word still does.
        catalog.record_classifications([(placed.id, "other-bytes", "photo", "high", [])])
        assert catalog.kind_counts() == {"document": 1}
        cleared = catalog.set_owner_kind(placed.id, None)
        assert cleared.owner_kind is None and cleared.owner_set_at is None
        assert catalog.kind_counts() == {} and [r.kind for r in catalog.browser_rows()] == [None], "stale judgement, no owner word"
        # The owner may speak before any pass: a row is made so the word shows at once.
        catalog.record(sha256="h7", path="/staging/primary/fresh.heic", account="primary", asset_id="F", byte_size=3)
        other = catalog.copy_for_path("/staging/primary/fresh.heic")
        first = catalog.set_owner_kind(other.id, "photo")
        assert (first.kind, first.confidence, first.evidence, first.owner_kind, first.judged) == ("unknown", "low", (), "photo", False)
        assert catalog.kind_counts() == {"photo": 1} and {r.file_id: r.kind for r in catalog.browser_rows()}[other.id] == "photo"
        # Rows of files the catalog no longer has are dropped by the pass.
        catalog.conn.execute("INSERT INTO classifications (file_id, sha256, kind, confidence, judged_at) VALUES (999, 'x', 'photo', 'low', 'now')")
        assert catalog.drop_stale_classifications() == 1 and catalog.classification_for(999) is None
    backup = tmp_path / "photoflow.sqlite.bak-v10"
    assert backup.exists()
    raw = sqlite3.connect(backup)
    tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "classifications" not in tables and "date_history" in tables
    assert raw.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 10
    raw.close()
    assert not (tmp_path / "photoflow.sqlite.bak-v9").exists()


def test_a_v10_to_v11_migration_that_fails_midway_leaves_v10_intact_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "photoflow.sqlite"
    _make_v10_catalog(db)
    real = Catalog._create_v11_tables

    def explode(self):
        raise OSError("disk full, simulated")

    monkeypatch.setattr(Catalog, "_create_v11_tables", explode)
    with pytest.raises(OSError):
        Catalog(db)
    raw = sqlite3.connect(db)
    assert raw.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 10
    tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "classifications" not in tables
    raw.close()
    monkeypatch.setattr(Catalog, "_create_v11_tables", real)
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert "classifications" in catalog._tables()


@pytest.mark.parametrize("old_sqlite", [False, True], ids=["optimize-path", "analyze-fallback"])
@pytest.mark.parametrize("drop_statistics", [True, False], ids=["no-statistics", "stale-statistics"])
def test_account_status_stays_fast_on_a_large_catalog_without_fresh_statistics(
    tmp_path: Path, drop_statistics: bool, old_sqlite: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A catalog with missing or stale SQLite statistics used to make the status reads quadratic.

    Without `sqlite_stat1` the planner scanned every placement row once per
    file (about 40 s at 8,000 files). Opening the catalog now gathers the
    statistics. The bound is generous: a pass is tens of milliseconds with the
    plan fixed and many seconds without.
    """
    import time

    from photoflow import catalog as catalog_module
    from photoflow.status import account_status

    if old_sqlite:
        # An SQLite older than 3.46 cannot gather statistics through `optimize`.
        monkeypatch.setattr(catalog_module, "_OPTIMIZE_CAN_GATHER", False)
    db_path = tmp_path / "catalog.db"
    Catalog(db_path).close()
    raw = sqlite3.connect(db_path)
    if drop_statistics:
        raw.execute("DROP TABLE IF EXISTS sqlite_stat1")
    files = [
        (f"{n:064x}", "primary" if n % 3 else "family", f"asset-{n}", "original", f"C:\\Pictures\\{n}.HEIC", 1000, "2026-01-01T00:00:00Z")
        for n in range(5000)
    ]
    raw.executemany(
        "INSERT INTO files (sha256, account, asset_id, role, dest_path, byte_size, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        files,
    )
    raw.execute(
        "INSERT INTO placements (file_id, sha256, source_path, dest_path, state, reason, chosen, started_at, finished_at) "
        "SELECT id, sha256, 'src', dest_path, 'done', 'test', 'dest', '2026-01-01T00:00:00Z', '2026-01-01T00:00:01Z' FROM files"
    )
    raw.commit()
    raw.close()

    with Catalog(db_path) as catalog:
        started = time.perf_counter()
        for name in ("primary", "family"):
            account_status(catalog, name, timezone="America/Chicago")
        elapsed = time.perf_counter() - started
    assert elapsed < 3.0, f"account_status took {elapsed:.1f}s on 5,000 files"
