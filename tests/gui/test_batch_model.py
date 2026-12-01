"""`photoflow.gui.batch_model.BatchModel`: what a selection admits and what each action queues. No Qt."""

from __future__ import annotations

import pytest

from photoflow.batch import ACTION_ACCEPT, ACTION_CORRECT, ACTION_KIND, ACTION_SET, ACTION_UNDO, BatchError, BatchRequest
from photoflow.browser import BrowserItem
from photoflow.gui.batch_model import BatchModel
from photoflow.gui.engine import Job, JobKind

EXIF = '[{"source": "exif", "key": "DateTimeOriginal", "value": "2025-04-12T14:03:00"}]'
EXIF_AND_FS = (
    '[{"source": "filesystem", "key": "mtime", "value": "2025-05-01T00:00:00"},'
    ' {"source": "exif", "key": "DateTimeOriginal", "value": "2025-04-12T14:03:00"},'
    ' {"source": "exif", "key": "CreateDate", "value": "2025-04-12T14:03:00"}]'
)
FS_ONLY = '[{"source": "filesystem", "key": "mtime", "value": "2025-05-01T00:00:00"}]'


def item(file_id: int, *, held: bool = True, placed: bool = False, corrected: bool = False, candidates: str | None = EXIF) -> BrowserItem:
    return BrowserItem(
        file_id=file_id, account="personal", path=f"/x/{file_id}.jpg", name=f"{file_id}.jpg", sha256="a" * 64,
        chosen=None, year=None, month=None, placed=placed, needs_review=held and not placed, duplicate=False, video=False,
        corrected=corrected, review_reason="low" if held and not placed else None, candidates_json=candidates,
    )


def model_with(*items: BrowserItem) -> tuple[BatchModel, list[Job]]:
    queued: list[Job] = []
    model = BatchModel(lambda job: queued.append(job) or True)
    model.replace(items)
    return model, queued


def test_sources_are_what_every_selected_held_file_shares_in_the_offered_order() -> None:
    model, _ = model_with(item(1, candidates=EXIF_AND_FS), item(2, candidates=EXIF_AND_FS))
    assert model.sources == ("exif", "filesystem"), "CANDIDATE_SOURCES order, each source once"
    model.replace([item(1, candidates=EXIF_AND_FS), item(2, candidates=EXIF)])
    assert model.sources == ("exif",)
    model.replace([item(1, candidates=EXIF), item(2, candidates=FS_ONLY)])
    assert model.sources == ()
    model.replace([item(1), item(2, candidates=None)])
    assert model.sources == ()
    model.replace([item(1), item(9, held=False, placed=True)])
    assert model.sources == (), "a placed file takes correct, not accept"
    model.replace([])
    assert model.sources == () and len(model) == 0
    assert item(1).candidate_sources() == ("exif",)
    assert item(1, candidates=EXIF_AND_FS).candidate_sources() == ("filesystem", "exif")
    assert item(1, candidates="not json").candidate_sources() == ()


def test_the_counts_say_what_each_action_acts_on() -> None:
    model, _ = model_with(item(1), item(2), item(3, held=False, placed=True), item(4, held=False, placed=True, corrected=True), item(5, held=False))
    assert (model.held, model.placed, model.corrected) == (2, 2, 1)
    assert model.file_ids == (1, 2, 3, 4, 5)


def test_each_action_queues_one_batch_job_over_the_whole_selection() -> None:
    model, queued = model_with(item(1), item(2), item(3, held=False, placed=True, corrected=True))
    model.replace([item(1), item(2)])
    accept = model.accept("exif")
    assert accept == Job(JobKind.BATCH, "*", batch=BatchRequest(ACTION_ACCEPT, (1, 2), "exif"))
    assert accept.label == "batch accept candidate exif over 2 files"
    set_job = model.set_date(" 2025-04-12 ")
    assert set_job.batch == BatchRequest(ACTION_SET, (1, 2), "2025-04-12T00:00:00")
    kind = model.set_kind("Screenshot")
    assert kind.batch == BatchRequest(ACTION_KIND, (1, 2), "screenshot")
    model.replace([item(1), item(3, held=False, placed=True, corrected=True)])
    correct = model.correct("2023-01-05T10:00")
    assert correct.batch == BatchRequest(ACTION_CORRECT, (1, 3), "2023-01-05T10:00:00"), "the held one is refused by the worker, listed, never skipped"
    undo = model.undo()
    assert undo.batch == BatchRequest(ACTION_UNDO, (1, 3), None)
    assert queued == [accept, set_job, kind, correct, undo]


def test_bad_input_is_refused_before_anything_is_queued() -> None:
    model, queued = model_with(item(1), item(2, candidates=FS_ONLY))
    with pytest.raises(BatchError, match="not every selected file has a 'exif' candidate"):
        model.accept("exif")
    with pytest.raises(BatchError, match="could not read"):
        model.set_date("yesterday")
    with pytest.raises(BatchError, match="not a kind a batch sets"):
        model.set_kind("auto")
    with pytest.raises(BatchError, match="no selected file is in the library"):
        model.correct("2023-01-05")
    with pytest.raises(BatchError, match="no selected file carries a correction"):
        model.undo()
    model.replace([])
    with pytest.raises(BatchError, match="no files selected"):
        model.set_kind("photo")
    assert queued == []


def test_a_closing_engine_is_reported_not_swallowed() -> None:
    model = BatchModel(lambda job: False)
    model.replace([item(1)])
    with pytest.raises(BatchError, match="closing"):
        model.set_kind("photo")


def test_consolidate_queues_one_batch_job_and_counts_the_files_in_groups() -> None:
    """Slice 15: the bar's consolidate acts on the files in a duplicate or variant group."""
    from dataclasses import replace

    from photoflow.batch import ACTION_CONSOLIDATE

    grouped = replace(item(3, held=False, placed=True), copies=2)
    variant = replace(item(4, held=False, placed=True), variant_group=7)
    model, queued = model_with(item(1), grouped, variant)
    assert model.grouped == 2
    job = model.consolidate()
    assert job == Job(JobKind.BATCH, "*", batch=BatchRequest(ACTION_CONSOLIDATE, (1, 3, 4), None))
    assert queued == [job] and job.label == "batch consolidate, keeping the suggested keeper over 3 files"
    model.replace([item(1), item(2)])
    with pytest.raises(BatchError, match="no selected file is in a duplicate or variant group"):
        model.consolidate()
    assert len(queued) == 1


# Slice 16: the album actions


def test_add_to_album_and_remove_from_album_queue_one_batch_job_and_follow_the_album_filter() -> None:
    from photoflow.batch import ACTION_ALBUM_ADD, ACTION_ALBUM_REMOVE
    from photoflow.catalog import ALBUM_KIND_BOOK_YEAR, ALBUM_KIND_USER, AlbumRow

    albums = (
        AlbumRow(1, "2024-2025", ALBUM_KIND_BOOK_YEAR, "2026-10-24T00:00:00Z", "April 1, 2024 to March 31, 2025", 40),
        AlbumRow(2, "Holiday", ALBUM_KIND_USER, "2026-10-24T00:00:00Z", "", 3),
        AlbumRow(3, "Scans", ALBUM_KIND_USER, "2026-10-24T00:00:00Z", "", 0),
    )
    model, queued = model_with(item(1), item(2, held=False, placed=True))
    assert model.album_choices == () and model.active_album is None
    model.set_albums(albums, None)
    assert model.album_choices == ("Holiday", "Scans"), "the owner's albums only, in the listing's order"
    with pytest.raises(BatchError, match="no album filter is active"):
        model.remove_from_album()
    add = model.add_to_album("  Beach  day ")
    assert add == Job(JobKind.BATCH, "*", batch=BatchRequest(ACTION_ALBUM_ADD, (1, 2), "Beach day"))
    assert add.label == "batch add to album Beach day over 2 files"
    existing = model.add_to_album("Holiday")
    assert existing.batch == BatchRequest(ACTION_ALBUM_ADD, (1, 2), "Holiday")
    with pytest.raises(BatchError, match="'2024-2025' is a book year"):
        model.add_to_album("2024-2025")
    with pytest.raises(BatchError, match="needs an album name"):
        model.add_to_album("   ")
    model.set_albums(albums, "#2")
    assert model.active_album == "Holiday" and not model.active_album_is_book_year
    remove = model.remove_from_album()
    assert remove.batch == BatchRequest(ACTION_ALBUM_REMOVE, (1, 2), "Holiday")
    model.set_albums(albums, "#1")
    assert model.active_album is None and model.active_album_is_book_year
    with pytest.raises(BatchError, match="book year's members follow the files' dates"):
        model.remove_from_album()
    model.set_albums(albums, "Holiday")
    assert model.active_album == "Holiday", "a name (the console's form) reaches the owner's album"
    model.set_albums(albums, "Gone")
    assert model.active_album is None and not model.active_album_is_book_year
    model.set_albums(albums, "#9")
    assert model.active_album is None and not model.active_album_is_book_year
    assert queued == [add, existing, remove]
    model.replace([])
    with pytest.raises(BatchError, match="no files selected"):
        model.add_to_album("Holiday")



def test_an_album_of_the_owners_that_shares_a_book_years_name_is_its_own_collection_in_the_bar() -> None:
    from photoflow.batch import ACTION_ALBUM_ADD, ACTION_ALBUM_REMOVE
    from photoflow.catalog import ALBUM_KIND_BOOK_YEAR, ALBUM_KIND_USER, AlbumRow

    albums = (
        AlbumRow(1, "2025", ALBUM_KIND_BOOK_YEAR, "2026-10-24T00:00:00Z", "January 1, 2025 to December 31, 2025", 1),
        AlbumRow(2, "2025", ALBUM_KIND_USER, "2026-10-24T00:00:00Z", "", 1),
    )
    model, queued = model_with(item(1), item(2, held=False, placed=True))
    model.set_albums(albums, "#2")
    assert model.active_album == "2025" and not model.active_album_is_book_year
    remove = model.remove_from_album()
    assert remove.batch == BatchRequest(ACTION_ALBUM_REMOVE, (1, 2), "2025")
    add = model.add_to_album("2025")
    assert add.batch == BatchRequest(ACTION_ALBUM_ADD, (1, 2), "2025"), "the owner's album of that name, not the book year"
    model.set_albums(albums, "#1")
    assert model.active_album is None and model.active_album_is_book_year
    with pytest.raises(BatchError, match="book year"):
        model.remove_from_album()
    assert queued == [remove, add]
