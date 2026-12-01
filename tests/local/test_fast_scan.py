"""Fast re-scan of a large local source (issue #40).

The default scan compares each file with its `local_inventory` row (path,
size, mtime) and skips what it proves unchanged without reading it;
`--full-hash` re-hashes everything as the first implementation did. These
tests drive both modes over a synthetic tree and count the reads.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from photoflow import local as local_module
from photoflow.catalog import Catalog, calculate_hash
from photoflow.cli import load_config
from photoflow.local import (
    OUTCOME_ALREADY_RECORDED,
    OUTCOME_SKIPPED,
    OUTCOME_STAGED,
    OUTCOME_UNCHANGED,
)
from tests.local.test_local import (
    RecordingSink,
    build_tree,
    high_jpeg,
    import_local,
    staging_files,
    write_config,
)

ONE = high_jpeg(b"one")
TWO = high_jpeg(b"two")


@pytest.fixture
def config(tmp_path: Path):
    return load_config(write_config(tmp_path))


@pytest.fixture
def catalog(config):
    with Catalog(config.catalog_path) as catalog:
        yield catalog


def _counting_hashes(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Wrap the module's `calculate_hash` so a test can see how often it ran."""
    real = local_module.calculate_hash
    calls = {"n": 0}

    def counting(path):
        calls["n"] += 1
        return real(path)

    monkeypatch.setattr(local_module, "calculate_hash", counting)
    return calls


def test_a_fast_rerun_skips_unchanged_files_and_reads_nothing(config, catalog, tmp_path, monkeypatch):
    source = tmp_path / "source"
    build_tree(source, {"a/IMG_0001.JPG": ONE, "a/IMG_0002.JPG": TWO, "notes.txt": b"x"})
    first, _, _ = import_local(config, catalog)
    assert (first.seen, first.hashed, first.staged, first.unchanged) == (3, 2, 2, 0)

    calls = _counting_hashes(monkeypatch)
    sink = RecordingSink()
    second, sink, text = import_local(config, catalog, sink=sink)
    assert calls["n"] == 0, "a fast rerun reads no file at all"
    assert (second.seen, second.hashed, second.unchanged, second.staged) == (3, 0, 2, 0)
    assert "seen 3, hashed 0, unchanged 2, staged 0" in text
    assert {f["outcome"] for f in sink.items()} == {OUTCOME_UNCHANGED, OUTCOME_SKIPPED}
    for item in sink.items(OUTCOME_UNCHANGED):
        assert item["reason"] == "fast_unchanged"
        assert item["sha256"] == item["asset_id"] and item["byte_size"] is not None
    # The run row and the audit line carry the skipped-unchanged count.
    run = catalog.last_successful_run("exports", "local")
    assert run is not None and run.counts["unchanged"] == 2 and run.counts["hashed"] == 0
    assert sink.of("local.started")[0]["mode"] == "fast"
    # Nothing new in staging, and one inventory row per path still.
    assert len(staging_files(config)) == 2
    assert len(catalog.local_inventory_for("exports")) == 2


def test_a_changed_size_or_mtime_is_hashed_again_and_the_other_file_is_not(config, catalog, tmp_path):
    source = tmp_path / "source"
    build_tree(source, {"a/IMG_0001.JPG": ONE, "a/IMG_0002.JPG": TWO})
    import_local(config, catalog)

    # Different bytes, different size: hashed and staged as a new asset.
    (source / "a/IMG_0001.JPG").write_bytes(high_jpeg(b"one, bigger"))
    # Same bytes, a newer mtime only: hashed again, same asset id.
    st = (source / "a/IMG_0002.JPG").stat()
    os.utime(source / "a/IMG_0002.JPG", ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

    report, sink, _ = import_local(config, catalog)
    assert (report.hashed, report.unchanged, report.staged, report.already_recorded) == (2, 0, 1, 1)
    by_path = {f["relative_path"]: f for f in sink.items()}
    assert by_path["a/IMG_0001.JPG"]["outcome"] == OUTCOME_STAGED
    assert by_path["a/IMG_0002.JPG"]["outcome"] == OUTCOME_ALREADY_RECORDED
    inventory = {e.relative_path: e for e in catalog.local_inventory_for("exports")}
    assert inventory["a/IMG_0001.JPG"].asset_id == calculate_hash(source / "a/IMG_0001.JPG")
    assert inventory["a/IMG_0002.JPG"].asset_id == calculate_hash(source / "a/IMG_0002.JPG")
    assert len(staging_files(config)) == 3  # 2 staged + the changed one


def test_a_moved_file_with_the_same_bytes_is_carried_by_the_new_path(config, catalog, tmp_path):
    source = tmp_path / "source"
    build_tree(source, {"a/IMG_0001.JPG": ONE, "a/IMG_0002.JPG": TWO})
    import_local(config, catalog)
    staged_before = [c.path for c in catalog.copies_for_account("exports")]

    moved = source / "b" / "renamed.jpg"
    moved.parent.mkdir()
    (source / "a/IMG_0002.JPG").rename(moved)

    report, sink, _ = import_local(config, catalog)
    # The new path is not in the inventory yet, so it is hashed once and found
    # already recorded; the other file rides the fast path.
    assert (report.hashed, report.unchanged, report.already_recorded, report.staged, report.gone) == (
        1,
        1,
        1,
        0,
        1,
    )
    assert {f["outcome"] for f in sink.items()} == {OUTCOME_UNCHANGED, OUTCOME_ALREADY_RECORDED}
    assert [c.path for c in catalog.copies_for_account("exports")] == staged_before


def test_full_hash_mode_reads_every_file_again(config, catalog, tmp_path, monkeypatch):
    source = tmp_path / "source"
    build_tree(source, {"a/IMG_0001.JPG": ONE, "a/IMG_0002.JPG": TWO, "notes.txt": b"x"})
    import_local(config, catalog)

    calls = _counting_hashes(monkeypatch)
    sink = RecordingSink()
    report, _, text = import_local(config, catalog, sink=sink, full_hash=True)
    assert calls["n"] == 4, "both files and both staged copies are re-hashed; nothing rides the fast path"
    assert (report.hashed, report.unchanged, report.already_recorded) == (2, 0, 2)
    assert {f["outcome"] for f in sink.items(OUTCOME_ALREADY_RECORDED)} == {OUTCOME_ALREADY_RECORDED}
    assert "hashed 2, unchanged 0" in text
    assert sink.of("local.started")[0]["mode"] == "full-hash"
    assert len(staging_files(config)) == 2


def test_repeated_fast_runs_are_idempotent(config, catalog, tmp_path):
    source = tmp_path / "source"
    build_tree(source, {"a/IMG_0001.JPG": ONE, "a/IMG_0002.JPG": TWO, "sub/note.txt": b"x"})
    import_local(config, catalog)
    rows = {c.id: c for c in catalog.copies_for_account("exports")}
    staged = sorted(p.as_posix() for p in staging_files(config))
    inventory = {e.relative_path: e for e in catalog.local_inventory_for("exports")}

    for _ in range(3):
        report, _, _ = import_local(config, catalog)
        assert report.staged == 0 and report.restored == 0 and report.collisions == 0
        assert report.unchanged == 2

    assert {c.id: c for c in catalog.copies_for_account("exports")} == rows
    assert sorted(p.as_posix() for p in staging_files(config)) == staged
    after = {e.relative_path: e for e in catalog.local_inventory_for("exports")}
    assert set(after) == set(inventory)
    for path, entry in after.items():
        assert entry.asset_id == inventory[path].asset_id
        assert entry.gone_at is None


def test_the_parser_passes_both_modes_through_main(tmp_path):
    from photoflow.cli import build_parser, main

    args = build_parser().parse_args(["import-local", "--source", "exports"])
    assert args.full_hash is False
    args = build_parser().parse_args(["import-local", "--source", "exports", "--full-hash"])
    assert args.full_hash is True

    config_path = write_config(tmp_path)
    build_tree(tmp_path / "source", {"IMG_0001.JPG": ONE})
    assert main(["--config", str(config_path), "import-local", "--source", "exports"], stream=None) == 0
    assert (
        main(
            ["--config", str(config_path), "import-local", "--source", "exports", "--full-hash"],
            stream=None,
        )
        == 0
    )
