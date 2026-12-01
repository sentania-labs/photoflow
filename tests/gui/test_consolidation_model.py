"""`photoflow.gui.consolidation_model.ConsolidationModel`: what the inspector's consolidation block submits and refuses. No Qt."""

from __future__ import annotations

from dataclasses import replace

import pytest

from photoflow.consolidate import ConsolidateError
from photoflow.gui.consolidation_model import ConsolidationModel
from photoflow.gui.engine import Job, JobKind
from photoflow.inspector import GroupItem

ITEM = GroupItem(
    file_id=7, source="personal", path="/library/2025/04/IMG_0007-abcdef12.heic", group_id="d0123456789ab",
    group_kind="duplicate", member_ids=(7, 9), suggested_keeper=7, placed=True,
)


def test_keep_this_file_and_undo_queue_the_consolidation_jobs_for_the_files_source() -> None:
    submitted: list[Job] = []
    model = ConsolidationModel(lambda job: (submitted.append(job), True)[1])
    assert model.item is None and not model.can_consolidate(7) and not model.can_undo(7)
    model.replace(ITEM)
    assert model.can_consolidate(7) and not model.can_consolidate(9) and not model.can_undo(7)
    assert model.consolidate(7) == Job(JobKind.CONSOLIDATE, "personal", file_id=7, value="d0123456789ab")
    with pytest.raises(ConsolidateError, match="not consolidated; there is nothing to undo"):
        model.undo(7)
    model.replace(replace(ITEM, consolidation_id=3, keeper_file_id=7, undoable=True))
    assert model.can_undo(7) and not model.can_consolidate(7)
    assert model.undo(7) == Job(JobKind.CONSOLIDATE_UNDO, "personal", file_id=7, value="c3"), "the consolidation, not the group of the moment"
    with pytest.raises(ConsolidateError, match="already consolidated keeping file 7"):
        model.consolidate(7)
    assert [job.kind for job in submitted] == [JobKind.CONSOLIDATE, JobKind.CONSOLIDATE_UNDO]


def test_refusals_happen_before_anything_is_queued() -> None:
    submitted: list[Job] = []
    model = ConsolidationModel(lambda job: (submitted.append(job), True)[1])
    with pytest.raises(ConsolidateError, match="not in a duplicate or variant group"):
        model.consolidate(7)
    model.replace(ITEM)
    with pytest.raises(ConsolidateError, match="not in a duplicate or variant group"):
        model.consolidate(8)
    model.replace(replace(ITEM, placed=False))
    with pytest.raises(ConsolidateError, match="not in the library"):
        model.consolidate(7)
    model.replace(replace(ITEM, refusal="duplicate group d0123456789ab is refused: copy file 9 is still in staging"))
    with pytest.raises(ConsolidateError, match="file 9 is still in staging"):
        model.consolidate(7)
    model.replace(replace(ITEM, member_ids=(7,)))
    with pytest.raises(ConsolidateError, match="nothing to set aside"):
        model.consolidate(7)
    model.replace(replace(ITEM, consolidation_id=3, keeper_file_id=7, undoable=False))
    with pytest.raises(ConsolidateError, match="set-aside copy gone"):
        model.undo(7)
    assert submitted == []
    closing = ConsolidationModel(lambda job: False)
    closing.replace(ITEM)
    with pytest.raises(ConsolidateError, match="closing"):
        closing.consolidate(7)
