"""A folder of their own for videos: `[paths] videos_root`, the routing in `place`, and the moves between the trees.

Synthetic HEIC and MOV files are staged through `run_download` with the
offline fake, dated and placed for real, exactly as `tests/place/test_place.py`
does. Every assertion is about bytes on disk and rows in the catalog.
"""

from __future__ import annotations

import io
import os
import time
from dataclasses import replace
from pathlib import Path

import pytest

from photoflow import place as place_module
from photoflow.catalog import Catalog, calculate_hash
from photoflow.cli import ConfigError, load_config
from photoflow.exit_codes import RunStatus
from photoflow.library_scan import run_library_scan
from photoflow.place import PENDING_VIDEOS_FOLDER, PLACED_VIDEO_MOVED, CopyFailed
from photoflow.videos import move_videos, plan_moves, put_back
from synthetic_media import mov_bytes
from tests.place.test_place import (
    AGREEING_QT,
    RecordingSink,
    copies,
    dates,
    high_heic,
    interrupt_after,
    place,
    stage,
    write_config,
)


def video(marker: str = "a") -> bytes:
    """A real video: no content identifier, so it pairs with no still. `marker` makes the bytes distinct."""
    return mov_bytes(creationdate=AGREEING_QT, location=f"+41.{ord(marker[0]):04d}-087.6500/")


@pytest.fixture
def config(tmp_path: Path):
    return load_config(write_config(tmp_path, library=f'videos_root = "{tmp_path.as_posix()}/videos"\n'))


@pytest.fixture
def plain(tmp_path: Path):
    """The same folders with no videos folder set."""
    return load_config(write_config(tmp_path))


@pytest.fixture
def catalog(config):
    with Catalog(config.catalog_path) as catalog:
        yield catalog


def files_under(root: Path) -> list[str]:
    if not root.exists():
        return []
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def stage_mixed(config, catalog, *, live: bool = True):
    """One photo (a Live Photo when `live`) and one real video, dated."""
    stage(
        config, catalog,
        {"PHOTO": high_heic("CID-1" if live else None), "CLIP": video("v")},
        live={"PHOTO": mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-1")} if live else None,
        filenames={"CLIP": "IMG_CLIP.MOV"},
    )
    dates(config, catalog)


# ----------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------


def test_no_videos_folder_is_the_default(plain) -> None:
    assert plain.videos_root is None
    assert plain.live_clips_with_photo is True


def test_the_videos_folder_and_the_clip_setting_are_read(tmp_path: Path) -> None:
    config = load_config(
        write_config(tmp_path, library=f'videos_root = "{tmp_path.as_posix()}/v"\n\n[library]\nlive_clips_with_photo = false\n')
    )
    assert config.videos_root == tmp_path / "v"
    assert config.live_clips_with_photo is False


@pytest.mark.parametrize(
    "where",
    ["{root}/library", "{root}/library/videos", "{root}", "{root}/staging/videos", "{root}/Shutterfly export"],
)
def test_a_videos_folder_tangled_with_another_tree_is_refused(tmp_path: Path, where: str) -> None:
    library = f'library_root = "{tmp_path.as_posix()}/library"\nvideos_root = "{where.format(root=tmp_path.as_posix())}"\n'
    with pytest.raises(ConfigError, match="videos_root"):
        load_config(write_config(tmp_path, library=library))


def test_the_clip_setting_must_be_a_boolean(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="live_clips_with_photo"):
        load_config(write_config(tmp_path, library='\n[library]\nlive_clips_with_photo = "yes"\n'))


# ----------------------------------------------------------------------
# Placement routes a new video
# ----------------------------------------------------------------------


def test_a_video_is_filed_in_the_videos_folder_and_a_photo_in_the_library(config, catalog) -> None:
    stage_mixed(config, catalog, live=False)
    report, sink, _ = place(config, catalog)

    assert report.placed == 2 and report.status is RunStatus.OK
    library = files_under(config.library_root)
    videos = files_under(config.videos_root)
    assert len(library) == 1 and library[0].startswith("2025/04/") and library[0].endswith(".heic")
    assert len(videos) == 1 and videos[0].startswith("2025/04/") and videos[0].endswith(".mov")
    clip = copies(catalog)[("CLIP", "original")]
    assert Path(clip.path) == config.videos_root / videos[0]
    assert catalog.is_placed(clip)
    assert calculate_hash(Path(clip.path)) == clip.sha256
    assert sink.of("place.started")[0]["videos_root"] == config.videos_root.as_posix()


def test_a_live_photo_clip_stays_beside_its_photo_by_default(config, catalog) -> None:
    stage_mixed(config, catalog)
    place(config, catalog)

    library = files_under(config.library_root)
    assert sorted(Path(name).suffix for name in library) == [".heic", ".mov"]
    assert len({Path(name).parent for name in library}) == 1
    assert [Path(name).suffix for name in files_under(config.videos_root)] == [".mov"]


def test_a_live_photo_clip_goes_with_the_videos_when_the_setting_is_off(config, catalog) -> None:
    config = replace(config, live_clips_with_photo=False)
    stage_mixed(config, catalog)
    place(config, catalog)

    assert [Path(name).suffix for name in files_under(config.library_root)] == [".heic"]
    assert sorted(Path(name).suffix for name in files_under(config.videos_root)) == [".mov", ".mov"]


def test_without_a_videos_folder_nothing_changes(plain, tmp_path: Path) -> None:
    with Catalog(plain.catalog_path) as catalog:
        stage_mixed(plain, catalog, live=False)
        report, sink, _ = place(plain, catalog)
        assert report.placed == 2
        assert len(files_under(plain.library_root)) == 2
        assert not (tmp_path / "videos").exists()
        assert "videos_root" not in sink.of("place.started")[0]
        assert "videos_waiting" not in report.counts()


def test_a_videos_folder_that_cannot_be_reached_holds_videos_and_files_photos(config, catalog, monkeypatch) -> None:
    stage_mixed(config, catalog, live=False)
    monkeypatch.setattr(place_module, "root_available", lambda root: False)
    report, sink, out = place(config, catalog)

    assert report.placed == 1 and report.pending == 1 and report.videos_waiting == 1
    assert report.status is RunStatus.OK
    assert files_under(config.videos_root) == []
    waiting = [item for item in sink.items("pending") if item["reason"] == PENDING_VIDEOS_FOLDER]
    assert len(waiting) == 1 and waiting[0]["asset_id"] == "CLIP"
    clip = copies(catalog)[("CLIP", "original")]
    assert Path(clip.path).is_file() and not catalog.is_placed(clip)
    assert "waiting in staging" in out and "no date decision" not in out

    monkeypatch.undo()
    again, _, _ = place(config, catalog)
    assert again.placed == 1 and again.videos_waiting == 0
    assert len(files_under(config.videos_root)) == 1


# ----------------------------------------------------------------------
# Moving the videos already in the library
# ----------------------------------------------------------------------


def placed_in_one_tree(plain, catalog, *, live: bool = True) -> None:
    stage_mixed(plain, catalog, live=live)
    report, _, _ = place(plain, catalog)
    assert report.placed == (3 if live else 2)


def test_the_plan_counts_what_would_move_and_moves_nothing(config, plain, catalog) -> None:
    placed_in_one_tree(plain, catalog)
    before = files_under(plain.library_root)

    plan = plan_moves(config, catalog)

    assert plan.to_videos == 1 and plan.to_photos == 0
    assert plan.clips_staying == 1
    assert plan.bytes == len(video("v"))
    assert plan.available and plan.fits and plan.free is not None
    assert plan.moves[0].dest.parent == config.videos_root / "2025" / "04"
    assert files_under(plain.library_root) == before
    assert files_under(config.videos_root) == []


def test_moving_takes_each_video_to_the_same_month_of_the_videos_folder(config, plain, catalog) -> None:
    placed_in_one_tree(plain, catalog)
    clip = copies(catalog)[("CLIP", "original")]
    old = Path(clip.path)
    sink = RecordingSink()

    report = move_videos(config, catalog=catalog, sink=sink, stream=io.StringIO())

    assert report.status is RunStatus.OK and report.moved == 1 and report.failed == 0
    moved = copies(catalog)[("CLIP", "original")]
    assert Path(moved.path) == config.videos_root / "2025" / "04" / old.name
    assert not old.exists() and calculate_hash(Path(moved.path)) == moved.sha256
    assert catalog.is_placed(moved)
    assert catalog.placements_for_file(moved.id)[-1].reason == PLACED_VIDEO_MOVED
    # The photo and its Live Photo clip did not move.
    assert sorted(Path(name).suffix for name in files_under(plain.library_root)) == [".heic", ".mov"]
    assert sink.of("videos.finished")[0]["moved"] == 1


def test_moving_twice_moves_nothing_more(config, plain, catalog) -> None:
    placed_in_one_tree(plain, catalog)
    move_videos(config, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    before = files_under(config.videos_root)

    again = move_videos(config, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())

    assert again.planned == 0 and again.moved == 0 and again.status is RunStatus.OK
    assert files_under(config.videos_root) == before


def test_turning_the_videos_folder_off_moves_the_videos_back_beside_the_photos(config, plain, catalog) -> None:
    placed_in_one_tree(plain, catalog)
    move_videos(config, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())

    # Once the config names no videos folder the catalog cannot tell that tree
    # from any other folder, so nothing is guessed without being told.
    assert plan_moves(plain, catalog).moves == []

    plan = plan_moves(plain, catalog, previous_root=config.videos_root)
    assert plan.to_photos == 1 and plan.to_videos == 0
    back = move_videos(plain, catalog=catalog, sink=RecordingSink(), stream=io.StringIO(), previous_root=config.videos_root)

    assert back.moved == 1
    assert files_under(config.videos_root) == []
    assert len(files_under(plain.library_root)) == 3


def test_a_new_videos_folder_takes_the_videos_from_the_old_one(config, plain, catalog, tmp_path: Path) -> None:
    placed_in_one_tree(plain, catalog)
    move_videos(config, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    elsewhere = replace(config, videos_root=tmp_path / "films")

    report = move_videos(elsewhere, catalog=catalog, sink=RecordingSink(), stream=io.StringIO(), previous_root=config.videos_root)

    assert report.moved == 1
    assert files_under(config.videos_root) == []
    assert len(files_under(tmp_path / "films")) == 1


def test_a_video_put_back_returns_to_the_path_it_left(config, plain, catalog) -> None:
    placed_in_one_tree(plain, catalog)
    old = Path(copies(catalog)[("CLIP", "original")].path)
    move_videos(config, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())

    back = put_back(config, [copies(catalog)[("CLIP", "original")].id], catalog=catalog, sink=RecordingSink(), stream=io.StringIO())

    assert back.moved == 1 and old.exists()
    assert files_under(config.videos_root) == []


def test_changing_the_clip_setting_moves_clips_out_and_back(config, plain, catalog) -> None:
    placed_in_one_tree(plain, catalog)
    apart = replace(config, live_clips_with_photo=False)

    out = move_videos(apart, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    assert out.moved == 2
    assert [Path(name).suffix for name in files_under(plain.library_root)] == [".heic"]

    back = move_videos(config, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    assert back.moved == 1
    library = files_under(plain.library_root)
    assert sorted(Path(name).suffix for name in library) == [".heic", ".mov"]
    assert len({Path(name).parent for name in library}) == 1


def test_a_move_that_dies_after_the_copy_is_finished_by_the_next_run(config, plain, catalog, monkeypatch) -> None:
    placed_in_one_tree(plain, catalog, live=False)
    old = Path(copies(catalog)[("CLIP", "original")].path)
    interrupt_after(monkeypatch, "copy")
    with pytest.raises(KeyboardInterrupt):
        move_videos(config, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    monkeypatch.undo()
    assert old.exists()  # the source is never deleted before the copy is recorded

    report = move_videos(config, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())

    assert report.status is RunStatus.OK
    clip = copies(catalog)[("CLIP", "original")]
    assert catalog.is_placed(clip)
    on_disk = [p for p in (old, Path(clip.path)) if p.exists()]
    assert len(on_disk) == 1 and calculate_hash(on_disk[0]) == clip.sha256
    assert len(files_under(config.videos_root)) + sum(1 for n in files_under(plain.library_root) if n.endswith(".mov")) == 1


def test_a_copy_that_fails_leaves_the_video_where_it_was(config, plain, catalog, monkeypatch) -> None:
    placed_in_one_tree(plain, catalog, live=False)
    old = Path(copies(catalog)[("CLIP", "original")].path)

    def fails(*args, **kwargs):
        raise CopyFailed("disk full")

    monkeypatch.setattr(place_module, "_copy_to_partial", fails)
    report = move_videos(config, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())

    assert report.status is RunStatus.INCOMPLETE and report.failed == 1 and report.moved == 0
    clip = copies(catalog)[("CLIP", "original")]
    assert Path(clip.path) == old and old.exists() and catalog.is_placed(clip)
    assert files_under(config.videos_root) == []


def test_no_room_refuses_the_whole_move(config, plain, catalog, monkeypatch) -> None:
    placed_in_one_tree(plain, catalog, live=False)
    monkeypatch.setattr("photoflow.videos.free_bytes", lambda root: 10)

    report = move_videos(config, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())

    assert report.status is RunStatus.INCOMPLETE and report.moved == 0 and report.skipped == 1
    assert "not enough room" in report.message
    assert files_under(config.videos_root) == []


def test_a_date_correction_keeps_a_video_in_the_tree_it_is_in(config, plain, catalog) -> None:
    from photoflow.correct import correct_date

    placed_in_one_tree(plain, catalog, live=False)
    clip = copies(catalog)[("CLIP", "original")]
    correct_date(config, file_id=clip.id, date_text="2024-12-25T10:00:00-06:00", catalog=catalog, sink=RecordingSink(), stream=io.StringIO())

    moved = copies(catalog)[("CLIP", "original")]
    assert Path(moved.path).parent == plain.library_root / "2024" / "12"


# ----------------------------------------------------------------------
# A video the owner copies into the photos folder
# ----------------------------------------------------------------------


def drop(root: Path, relative: str, data: bytes) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    stamp = time.time() - 3600
    os.utime(path, (stamp, stamp))
    return path


def scan(config, catalog):
    sink = RecordingSink()
    report = run_library_scan(config, sink=sink, catalog=catalog, stream=io.StringIO())
    return report, sink


def test_a_video_copied_into_the_photos_folder_is_moved_to_the_videos_folder(config, catalog) -> None:
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    data = video("d")
    dropped = drop(config.library_root, "2025/04/holiday.mov", data)
    photo = drop(config.library_root, "2025/04/picture.jpg", b"\xff\xd8\xff\xe0" + b"p" * 64 + b"\xff\xd9")

    report, sink = scan(config, catalog)

    assert report.new >= 1 and len(report.videos_moved_ids) == 1
    assert report.counts()["videos_moved"] == 1
    assert not dropped.exists() and photo.exists()
    target = config.videos_root / "2025" / "04" / "holiday.mov"
    assert target.read_bytes() == data
    moved = catalog.copy_by_id(report.videos_moved_ids[0])
    assert Path(moved.path) == target and catalog.is_placed(moved)

    # The next sweep finds nothing to do and does not call the video deleted.
    again, _ = scan(config, catalog)
    assert again.removed == 0 and again.new == 0 and not again.videos_moved_ids
    assert target.exists()


def test_a_video_put_back_is_left_alone_by_the_next_scan(config, catalog) -> None:
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    dropped = drop(config.library_root, "2025/04/holiday.mov", video("e"))
    report, _ = scan(config, catalog)
    file_id = report.videos_moved_ids[0]

    back = put_back(config, [file_id], catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    assert back.moved == 1 and dropped.exists()
    assert files_under(config.videos_root) == []

    again, _ = scan(config, catalog)
    assert not again.videos_moved_ids and again.removed == 0
    assert dropped.exists()


def test_the_scan_moves_no_video_without_a_videos_folder(plain) -> None:
    plain.audit_log_dir.mkdir(parents=True, exist_ok=True)
    with Catalog(plain.catalog_path) as catalog:
        dropped = drop(plain.library_root, "2025/04/holiday.mov", video("f"))
        report, _ = scan(plain, catalog)
        assert report.new == 1 and not report.videos_moved_ids
        assert "videos_moved" not in report.counts()
        assert dropped.exists()


# ----------------------------------------------------------------------
# Home's notice, a stop, the console
# ----------------------------------------------------------------------


def test_the_scan_leaves_a_notice_for_home_and_putting_back_or_seeing_it_clears_it(config, catalog) -> None:
    from photoflow.dashboard import build_dashboard

    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    drop(config.library_root, "2025/04/holiday.mov", video("g"))
    drop(config.library_root, "2025/04/beach.mov", video("h"))
    report, _ = scan(config, catalog)
    moved = sorted(report.videos_moved_ids)
    assert len(moved) == 2

    assert sorted(catalog.found_video_ids()) == moved
    assert build_dashboard(config, catalog).videos_found == 2
    # Seeing one, putting the other back: both are dealt with.
    assert catalog.acknowledge_found_videos([moved[0]]) == 1
    put_back(config, [moved[1]], catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    assert catalog.found_video_ids() == []
    dashboard = build_dashboard(config, catalog)
    assert dashboard.videos_found == 0 and not dashboard.videos_unreachable


def test_home_is_told_when_the_videos_folder_cannot_be_reached(config, catalog, monkeypatch) -> None:
    from photoflow.dashboard import build_dashboard

    # A drive that is not plugged in: on Windows its letter is gone, which this stands in for.
    monkeypatch.setattr(place_module, "root_available", lambda root: Path(root) != config.videos_root)
    stage_mixed(config, catalog, live=False)
    place(config, catalog)
    dashboard = build_dashboard(config, catalog)
    assert dashboard.videos_unreachable and dashboard.videos_waiting == 1


def test_a_stop_between_videos_leaves_the_rest_where_they_are(plain, config, catalog, monkeypatch) -> None:
    from photoflow import videos as videos_module

    stage(plain, catalog, {"V1": video("i"), "V2": video("j")}, filenames={"V1": "ONE.MOV", "V2": "TWO.MOV"})
    dates(plain, catalog)
    place(plain, catalog)
    answers = iter([False, True])
    monkeypatch.setattr(videos_module, "stop_requested", lambda: next(answers))

    report = move_videos(config, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())

    assert report.status is RunStatus.STOPPED and report.moved == 1
    assert len(files_under(config.videos_root)) == 1
    assert len([name for name in files_under(config.library_root) if name.lower().endswith(".mov")]) == 1
    # The rerun finishes it.
    monkeypatch.undo()
    assert move_videos(config, catalog=catalog, sink=RecordingSink(), stream=io.StringIO()).moved == 1


def test_the_videos_command_through_main(plain, config, catalog, tmp_path: Path) -> None:
    from photoflow.cli import main

    stage(plain, catalog, {"V": video("k")}, filenames={"V": "ONE.MOV"})
    dates(plain, catalog)
    place(plain, catalog)
    clip = copies(catalog)[("V", "original")]
    catalog.close()
    # The fixtures wrote the config twice; the file on disk is the last one. Write the one with a videos folder.
    write_config(tmp_path, library=f'videos_root = "{tmp_path.as_posix()}/videos"\n')
    base = ["--config", str(tmp_path / "config.toml")]

    def run(*argv: str) -> tuple[int, str]:
        stream = io.StringIO()
        return main([*base, *argv], stream=stream), stream.getvalue()

    code, text = run("videos")
    assert code == 0 and f"videos folder: {config.videos_root.as_posix()}" in text
    assert "to move to the videos folder 1" in text and "'photoflow videos move' moves them" in text
    code, text = run("videos", "move")
    assert code == 0 and "moved 1" in text
    with Catalog(config.catalog_path) as after:
        assert Path(after.copy_by_id(clip.id).path).is_relative_to(config.videos_root)
    code, text = run("videos")
    assert code == 0 and "in place 1" in text and "to move to the videos folder 0" in text
    code, text = run("videos", "put-back")
    assert code == 1 and "needs --ids" in text
    code, text = run("videos", "put-back", "--ids", str(clip.id))
    assert code == 0
    with Catalog(config.catalog_path) as after:
        assert after.copy_by_id(clip.id).path == clip.path
