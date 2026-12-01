"The library scan as the background preparation's first pass the documented contract."

from __future__ import annotations

import os
import time
from pathlib import Path

from prepare_helpers import RecordingSink, make_config, picture

from photoflow.catalog import LIBRARY_SOURCE, Catalog
from photoflow.mismatch import open_count
from photoflow.prepare import STAGE_LIBRARY, Preparation, Progress
from photoflow.thumbnails import ThumbnailCache, thumbnails_root_for


def copy_in(config, relative: str, index: int) -> Path:
    path = Path(config.library_root) / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(picture(index))
    old = time.time() - 3600
    os.utime(path, (old, old))
    return path


def prep(config, catalog, sink=None, **kw) -> Preparation:
    return Preparation(config, catalog=catalog, sink=sink if sink is not None else RecordingSink(), **kw)


def test_a_sweep_notices_a_photo_copied_in_by_hand_before_anything_else_and_prepares_it(tmp_path: Path) -> None:
    config = make_config(tmp_path, accounts=(), local_sources=())
    sink = RecordingSink()
    said: list[Progress] = []
    copy_in(config, "Trips/Beach.JPG", 1)
    with Catalog(config.catalog_path) as catalog:
        assert prep(config, catalog, sink, on_progress=said.append).sweep()

        [row] = catalog.library_files(Path(config.library_root).as_posix() + "/")
        assert row.copy.account == LIBRARY_SOURCE and row.placed and row.adopted
        assert Path(row.copy.path).is_file(), "nothing was moved"
        cache = ThumbnailCache(thumbnails_root_for(config))
        assert cache.lookup(row.copy.id, row.copy.sha256).ready, "it got its picture like any other photo"
        # The folder was looked at first: before the dates, the albums and the pictures.
        names = sink.names()
        assert names.index("library.started") < min(
            names.index(n) for n in ("thumbnails.item", "classify.item") if n in names
        )
        assert said[0].stage == STAGE_LIBRARY, "Home's line says what is happening from the first moment"
        run = catalog.last_successful_run(LIBRARY_SOURCE, "library")
        assert run is not None and run.counts["new"] == 1


def test_a_second_sweep_over_an_unchanged_folder_finds_nothing_new(tmp_path: Path) -> None:
    config = make_config(tmp_path, accounts=(), local_sources=())
    copy_in(config, "2026/10/a.JPG", 1)
    with Catalog(config.catalog_path) as catalog:
        first = prep(config, catalog)
        first.sweep()
        assert first.take_changed()
        second = prep(config, catalog)
        second.sweep()
        assert not second.take_changed(), "nothing new in the folder, nothing for the screens to read again"
        assert catalog.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1


def test_the_idle_look_scans_the_folder_alone_and_says_whether_a_sweep_should_follow(tmp_path: Path) -> None:
    config = make_config(tmp_path, accounts=(), local_sources=())
    copy_in(config, "2026/10/a.JPG", 1)
    with Catalog(config.catalog_path) as catalog:
        look = prep(config, catalog)
        assert look.look_at_library() is True
        assert look.look_at_library() is False, "unchanged: no sweep is called for"
        copy_in(config, "2026/10/b.JPG", 2)
        assert look.look_at_library() is True
        assert catalog.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 2


def test_the_sweep_after_an_idle_look_does_not_walk_the_folder_again(tmp_path: Path) -> None:
    config = make_config(tmp_path, accounts=(), local_sources=())
    sink = RecordingSink()
    copy_in(config, "2026/10/a.JPG", 1)
    with Catalog(config.catalog_path) as catalog:
        loop = prep(config, catalog, sink)
        assert loop.look_at_library()
        started = len(sink.of("library.started"))
        loop.sweep(retry=False, scanned=True)
        assert len(sink.of("library.started")) == started


def test_a_photo_in_the_wrong_month_folder_reaches_the_screens_data_by_a_sweep(tmp_path: Path) -> None:
    from PIL import Image

    config = make_config(tmp_path, accounts=(), local_sources=())
    exif = Image.Exif()
    exif.get_ifd(0x8769)[0x9003] = "2025:06:14 10:00:00"
    exif.get_ifd(0x8769)[0x9011] = "-05:00"
    path = Path(config.library_root) / "2023" / "03" / "IMG_1.JPG"
    path.parent.mkdir(parents=True)
    Image.new("RGB", (32, 32), (9, 9, 9)).save(path, "JPEG", exif=exif)
    old = time.time() - 3600
    os.utime(path, (old, old))
    with Catalog(config.catalog_path) as catalog:
        assert open_count(config, catalog) == 0
        prep(config, catalog).sweep()
        assert open_count(config, catalog) == 1
        assert path.is_file(), "the alert only tells; nothing moved"


def test_a_library_folder_that_is_not_there_does_not_stop_the_other_passes(tmp_path: Path) -> None:
    config = make_config(tmp_path, accounts=(), local_sources=())
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        assert prep(config, catalog, sink).sweep()
        run = catalog.last_run(LIBRARY_SOURCE, "library")
        assert run is not None and run.status == "incomplete"
        assert not sink.of("prepare.pass") or all(f["status"] != "failed" for f in sink.of("prepare.pass"))



def test_photos_copied_in_by_hand_are_scanned_on_the_owner_thread_and_prepared_by_helpers_with_the_same_result_as_one_thread(
    tmp_path: Path, monkeypatch
) -> None:
    """The library scan is a coordinator step: it reads and writes the catalog, so it never runs on a helper the documented contract."""
    import threading

    import photoflow.prepare as prepare_module

    scanned_on: set[threading.Thread] = set()
    real_scan = prepare_module.run_library_scan

    def watched(*args, **kw):
        scanned_on.add(threading.current_thread())
        return real_scan(*args, **kw)

    monkeypatch.setattr(prepare_module, "run_library_scan", watched)

    def run(root: Path, workers: int):
        config = make_config(root, accounts=(), local_sources=())
        for index in range(8):
            copy_in(config, f"Trips/IMG_{index}.JPG", index)
        with Catalog(config.catalog_path) as catalog:
            preparation = prep(config, catalog, workers=workers)
            try:
                assert preparation.sweep() is True
            finally:
                preparation.close()
            rows = catalog.library_files(Path(config.library_root).as_posix() + "/")
            cache = ThumbnailCache(thumbnails_root_for(config))
            names = sorted(Path(row.copy.path).name for row in rows)
            ready = sorted(Path(row.copy.path).name for row in rows if cache.lookup(row.copy.id, row.copy.sha256).ready)
            classified = catalog.conn.execute("SELECT COUNT(*) FROM classifications").fetchone()[0]
            hashed = catalog.conn.execute("SELECT COUNT(*) FROM perceptual_hashes").fetchone()[0]
        return names, ready, classified, hashed

    owner = threading.current_thread()
    one = run(tmp_path / "one", 1)
    many = run(tmp_path / "many", 3)
    assert scanned_on == {owner}
    names, ready, classified, hashed = many
    assert len(names) == 8 and ready == names, "every copied-in photo got its picture"
    assert many == one and classified == 8 and hashed == 8
