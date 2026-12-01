"""`photoflow.gui.correction_model.CorrectionModel`: what the inspector's correction actions submit and refuse. No Qt."""

from __future__ import annotations

import pytest

from photoflow.gui.correction_model import CorrectionModel
from photoflow.gui.engine import Job, JobKind
from photoflow.inspector import CorrectionItem
from photoflow.review import ReviewError

ITEM = CorrectionItem(
    file_id=7, source="personal", path="/library/2025/04/IMG_0007-abcdef12.heic", chosen="2025-04-12T14:03:00",
    confidence="high", candidates=(("exif", "DateTimeOriginal", "2025-04-12T14:03:00"), ("icloud_asset_date", "asset_date", "2025-05-01T00:00:00+00:00")),
    corrected=False,
)


def test_the_three_actions_queue_the_review_jobs_for_the_files_source() -> None:
    submitted: list[Job] = []
    model = CorrectionModel(lambda job: (submitted.append(job), True)[1])
    assert model.item is None and model.candidates(7) == ()
    model.replace(ITEM)
    assert model.candidates(7) == ("exif:DateTimeOriginal", "icloud_asset_date:asset_date") and model.candidates(8) == ()
    assert model.set_date(7, "2023-01-05T10:00") == Job(JobKind.REVIEW_SET, "personal", file_id=7, value="2023-01-05T10:00:00")
    assert model.accept(7, "icloud_asset_date:asset_date") == Job(JobKind.REVIEW_ACCEPT, "personal", file_id=7, value="icloud_asset_date:asset_date")
    assert model.accept(7, "exif") == Job(JobKind.REVIEW_ACCEPT, "personal", file_id=7, value="exif")
    with pytest.raises(ReviewError, match="no correction to undo"):
        model.undo(7)
    from dataclasses import replace

    model.replace(replace(ITEM, corrected=True))
    assert model.undo(7) == Job(JobKind.REVIEW_UNDO, "personal", file_id=7)
    assert [job.kind for job in submitted] == [JobKind.REVIEW_SET, JobKind.REVIEW_ACCEPT, JobKind.REVIEW_ACCEPT, JobKind.REVIEW_UNDO]


def test_refusals_happen_before_anything_is_queued() -> None:
    submitted: list[Job] = []
    model = CorrectionModel(lambda job: (submitted.append(job), True)[1])
    with pytest.raises(ReviewError, match="not a placed file with a date"):
        model.set_date(7, "2023-01-05")
    model.replace(ITEM)
    with pytest.raises(ReviewError, match="could not read 'soon'"):
        model.set_date(7, "soon")
    with pytest.raises(ReviewError, match="no candidate 'filename'"):
        model.accept(7, "filename")
    with pytest.raises(ReviewError, match="not a placed file with a date"):
        model.accept(8, "exif")
    from dataclasses import replace

    model.replace(replace(ITEM, candidates=()))
    with pytest.raises(ReviewError, match="no candidate dates to accept"):
        model.accept(7, "exif")
    assert submitted == []
    closing = CorrectionModel(lambda job: False)
    closing.replace(ITEM)
    with pytest.raises(ReviewError, match="closing"):
        closing.set_date(7, "2023-01-05")
