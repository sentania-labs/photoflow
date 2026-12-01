"""`photoflow.gui.kind_model.KindModel`: what the inspector's kind action submits and refuses. No Qt."""

from __future__ import annotations

from dataclasses import replace

import pytest

from photoflow.classify import ClassifyError
from photoflow.gui.engine import Job, JobKind
from photoflow.gui.kind_model import CHOICES, KindModel
from photoflow.inspector import KindItem

JUDGED = KindItem(
    file_id=7, source="personal", path="/staging/personal/IMG_0007.PNG", kind="screenshot",
    judged_kind="screenshot", judged_confidence="medium", owner_kind=None,
)
OWNED = replace(JUDGED, kind="document", owner_kind="document")


def test_set_kind_queues_the_classify_set_job_for_the_files_source() -> None:
    submitted: list[Job] = []
    model = KindModel(lambda job: (submitted.append(job), True)[1])
    assert model.item is None
    model.replace(JUDGED)
    assert [value for value, _label in model.choices] == ["photo", "screenshot", "document", "unknown"], "auto only once the owner has spoken"
    assert model.set_kind(7, "document") == Job(JobKind.CLASSIFY_SET, "personal", file_id=7, value="document")
    assert model.set_kind(7, " Photo ") == Job(JobKind.CLASSIFY_SET, "personal", file_id=7, value="photo"), "the word is normalised"
    model.replace(OWNED)
    assert [value for value, _label in model.choices] == ["photo", "screenshot", "document", "unknown", "auto"]
    assert CHOICES[-1][1].startswith("Let the pass decide")
    assert model.set_kind(7, "auto") == Job(JobKind.CLASSIFY_SET, "personal", file_id=7, value="auto")
    assert model.set_kind(7, "screenshot") == Job(JobKind.CLASSIFY_SET, "personal", file_id=7, value="screenshot")
    assert [job.value for job in submitted] == ["document", "photo", "auto", "screenshot"]


def test_refusals_happen_before_anything_is_queued() -> None:
    submitted: list[Job] = []
    model = KindModel(lambda job: (submitted.append(job), True)[1])
    with pytest.raises(ClassifyError, match="not the file in the inspector"):
        model.set_kind(7, "document")
    model.replace(JUDGED)
    with pytest.raises(ClassifyError, match="not the file in the inspector"):
        model.set_kind(8, "document")
    with pytest.raises(ClassifyError, match="is not a kind"):
        model.set_kind(7, "meme")
    with pytest.raises(ClassifyError, match="no word of yours to withdraw"):
        model.set_kind(7, "auto")
    model.replace(OWNED)
    with pytest.raises(ClassifyError, match="already document by your word"):
        model.set_kind(7, "document")
    assert submitted == []
    closing = KindModel(lambda job: False)
    closing.replace(JUDGED)
    with pytest.raises(ClassifyError, match="closing"):
        closing.set_kind(7, "document")
