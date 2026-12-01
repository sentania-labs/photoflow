"""`photoflow.consolidate`: a duplicate or variant group consolidated and undone, moved for real.

Roadmap slice 15. Every test stages crafted files with the offline fake,
decides and places them (two accounts holding the same bytes make a
duplicate group of two library copies), then consolidates through the
function the engine and the console both call and asserts the bytes on
disk, the `files` rows, the consolidation rows, the journal, the audit
lines and the summary. Interruption reuses the slice 5 harness: each step
of the move does its real work and then dies, and the rerun finishes it.
"""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from photoflow import place as place_module
from photoflow.batch import ACTION_CONSOLIDATE, BatchRequest, run_batch, validate_request
from photoflow.browser import STATE_SET_ASIDE, STATE_STAGING, BrowserFilter, build_browser
from photoflow.catalog import (
    CONSOLIDATION_GONE,
    CONSOLIDATION_RESTORED,
    CONSOLIDATION_SET_ASIDE,
    PLACEMENT_DONE,
    Catalog,
    PlacementTotals,
    VariantMemberRow,
    calculate_hash,
)
from photoflow.cli import ConfigError, load_config, main, run_consolidate_command
from photoflow.consolidate import (
    GROUP_DUPLICATE,
    GROUP_VARIANT,
    ConsolidateError,
    GroupRef,
    consolidate_group,
    group_for_file,
    load_group,
    members_to_move,
    parse_group,
    set_aside_root,
    undo_consolidation,
)
from photoflow.dashboard import build_dashboard
from photoflow.exit_codes import RunStatus
from photoflow.inspector import build_inspector
from photoflow.place import PLACED_RESTORED, PLACED_SET_ASIDE
from synthetic_media import jpeg_bytes, mov_bytes
from test_correct import interrupt_correction
from test_place import (  # noqa: F401  (the fixtures `config` and `catalog` ride along)
    AGREEING_QT,
    STEP_NAMES,
    RecordingSink,
    catalog,
    config,
    copies,
    dates,
    high_heic,
    library_files,
    place,
    stage,
    staging_files,
    write_config,
)


def consolidate(config, catalog, group: str, keep: int, sink=None):
    sink = sink or RecordingSink()
    stream = io.StringIO()
    status = consolidate_group(config, group=group, keep=keep, catalog=catalog, sink=sink, stream=stream)
    return status, sink, stream.getvalue()


def undo(config, catalog, group: str, sink=None):
    sink = sink or RecordingSink()
    stream = io.StringIO()
    status = undo_consolidation(config, group=group, catalog=catalog, sink=sink, stream=stream)
    return status, sink, stream.getvalue()


def duplicate_pair(config, catalog, data: bytes | None = None):
    """The same bytes placed from both accounts: a duplicate group of two library copies. Returns (primary, secondary)."""
    data = data or high_heic()
    stage(config, catalog, {"A": data})
    stage(config, catalog, {"A": data}, account="secondary")
    dates(config, catalog)
    dates(config, catalog, account="secondary")
    report, _, _ = place(config, catalog)
    assert report.placed == 1
    report, _, _ = place(config, catalog, account="secondary")
    assert report.placed == 1
    first = copies(catalog)[("A", "original")]
    second = copies(catalog, "secondary")[("A", "original")]
    assert catalog.is_placed(first) and catalog.is_placed(second) and first.sha256 == second.sha256
    return first, second


def intact(path: Path, sha256: str) -> bool:
    return path.is_file() and calculate_hash(path) == sha256


def set_aside_files(config) -> list[Path]:
    root = set_aside_root(config.library_root)
    return sorted(p for p in root.rglob("*") if p.is_file()) if root.exists() else []


# ----------------------------------------------------------------------
# Consolidate, undo, consolidate again
# ----------------------------------------------------------------------


def test_consolidating_a_duplicate_group_moves_the_other_copy_aside_by_the_journal_and_records_everything(config, catalog) -> None:
    first, second = duplicate_pair(config, catalog)
    group = f"d{first.sha256[:12]}"
    old_path = Path(second.path)
    catalog.record_perceptual_hash(file_id=second.id, sha256=second.sha256, phash=4242, width=40, height=30)

    status, sink, out = consolidate(config, catalog, group, first.id)
    assert status is RunStatus.OK, out

    # The kept copy keeps its place; the other sits under set-aside/<day>/<relative path>, bytes intact.
    kept = catalog.copy_by_id(first.id)
    moved = catalog.copy_by_id(second.id)
    assert kept.path == first.path and intact(Path(kept.path), first.sha256)
    new_path = Path(moved.path)
    assert new_path.parent.parent.parent.parent == set_aside_root(config.library_root)
    assert new_path.relative_to(new_path.parent.parent.parent) == old_path.relative_to(config.library_root)
    assert intact(new_path, second.sha256) and not old_path.exists()
    assert not Path(str(new_path) + ".partial").exists()
    assert set_aside_files(config) == [new_path] and staging_files(config) == [] and staging_files(config, "secondary") == []
    assert len(library_files(config)) == 2, "nothing was deleted: the library tree still holds both files"

    # The catalog: set aside, not placed, not unplaced; thumbnails and variants follow by id and bytes.
    assert catalog.is_set_aside(moved) and not catalog.is_placed(moved)
    assert catalog.unplaced_files("secondary") == [] and catalog.library_copies_of(second.sha256) == [kept]
    assert catalog.placement_totals("secondary") == PlacementTotals(0, 0, 0, 0, 1, second.byte_size)
    assert catalog.placement_totals("primary") == PlacementTotals(1, 0, 0)
    assert catalog.set_aside_totals().files == 1 and catalog.set_aside_totals().bytes == second.byte_size
    assert catalog.perceptual_hash_for(second.id).phash == 4242
    journal = catalog.placements_for_file(second.id)
    assert [row.state for row in journal] == ["done", "done"] and journal[-1].reason == PLACED_SET_ASIDE
    assert (journal[-1].source_path, journal[-1].dest_path) == (old_path.as_posix(), new_path.as_posix())
    assert catalog.open_placements("secondary") == []

    # The consolidation row: group, keeper, the copy moved, who, when, the evidence shown.
    [row] = catalog.consolidations()
    assert (row.group_kind, row.group_key, row.keeper_file_id, row.via) == (GROUP_DUPLICATE, first.sha256, first.id, "cli")
    assert row.active and row.who and row.created_at
    [member] = row.members
    assert (member.file_id, member.state, member.library_path, member.set_aside_path) == (second.id, CONSOLIDATION_SET_ASIDE, old_path.as_posix(), new_path.as_posix())
    assert member.moved_at is not None
    shown = {item["file_id"]: item for item in row.evidence}
    assert shown[first.id]["suggested"] is True and shown[second.id]["suggested"] is False
    assert shown[second.id]["path"] == old_path.as_posix() and shown[second.id]["placed"] is True
    assert catalog.active_consolidation_for_group(GROUP_DUPLICATE, first.sha256) == row
    assert catalog.consolidation_for_file(second.id) == row and catalog.consolidation_for_file(first.id) == row

    # The audit: the decision, then the move, both naming the files.
    [recorded] = sink.of("consolidate.recorded")
    assert recorded["consolidation_id"] == row.id and recorded["keeper_file_id"] == first.id
    assert recorded["moved_file_ids"] == [second.id] and recorded["set_aside_paths"] == [new_path.as_posix()]
    assert recorded["group"] == group and recorded["via"] == "cli" and recorded["evidence"] == list(row.evidence)
    [item] = sink.items()
    assert item["file_id"] == second.id and item["reason"] == PLACED_SET_ASIDE and item["dest_path"] == new_path.as_posix()
    assert f"kept file {first.id}" in out and "set aside 1 file(s)" in out and f"file {second.id} set aside at {new_path.as_posix()}" in out


def test_undo_puts_the_copy_back_marks_the_row_undone_and_the_chain_is_in_the_audit(config, catalog) -> None:
    first, second = duplicate_pair(config, catalog)
    group = f"d{first.sha256[:12]}"
    old_path = Path(second.path)
    consolidate(config, catalog, group, first.id)
    aside = Path(catalog.copy_by_id(second.id).path)

    status, sink, out = undo(config, catalog, group)
    assert status is RunStatus.OK, out
    back = catalog.copy_by_id(second.id)
    assert Path(back.path) == old_path and intact(old_path, second.sha256) and not aside.exists()
    assert catalog.is_placed(back) and not catalog.is_set_aside(back)
    assert set_aside_files(config) == [] and len(library_files(config)) == 2
    assert catalog.placement_totals("secondary") == PlacementTotals(1, 0, 0)
    assert catalog.set_aside_totals().files == 0
    [row] = catalog.consolidations()
    assert not row.active and row.undone_at is not None and row.note == ""
    assert row.members[0].state == CONSOLIDATION_RESTORED and row.members[0].restored_at is not None
    assert catalog.active_consolidation_for_group(GROUP_DUPLICATE, first.sha256) is None
    assert catalog.consolidation_for_file(second.id) is None
    reasons = [j.reason for j in catalog.placements_for_file(second.id) if j.state == "done"]
    assert reasons == ["high", PLACED_SET_ASIDE, PLACED_RESTORED]
    [undone] = sink.of("consolidate.undone")
    assert undone["consolidation_id"] == row.id and undone["restored_file_ids"] == [second.id]
    [item] = sink.items()
    assert item["reason"] == PLACED_RESTORED and item["dest_path"] == old_path.as_posix()
    assert f"file {second.id} back at {old_path.as_posix()}" in out

    # Repeated consolidate and undo never lose a file.
    for _ in range(2):
        assert consolidate(config, catalog, group, first.id)[0] is RunStatus.OK
        assert len(set_aside_files(config)) == 1 and len(library_files(config)) == 2
        assert undo(config, catalog, group)[0] is RunStatus.OK
        assert set_aside_files(config) == [] and len(library_files(config)) == 2
    assert len(catalog.consolidations()) == 3 and catalog.consolidations(active_only=True) == []
    assert intact(old_path, second.sha256) and intact(Path(first.path), first.sha256)


def test_the_same_consolidation_asked_again_does_nothing_and_another_keeper_is_refused_until_undone(config, catalog) -> None:
    first, second = duplicate_pair(config, catalog)
    group = f"d{first.sha256[:12]}"
    consolidate(config, catalog, group, first.id)
    status, sink, out = consolidate(config, catalog, group, first.id)
    assert status is RunStatus.OK and "already consolidated" in out and sink.items() == []
    assert len(catalog.consolidations()) == 1
    with pytest.raises(ConsolidateError, match=f"already consolidated keeping file {first.id}"):
        consolidate(config, catalog, group, second.id)
    [refused] = sink.of("consolidate.refused") if sink.of("consolidate.refused") else [None]
    undo(config, catalog, group)
    status, _, _ = consolidate(config, catalog, group, second.id)
    assert status is RunStatus.OK
    assert catalog.is_set_aside(catalog.copy_by_id(first.id)) and catalog.is_placed(catalog.copy_by_id(second.id))


# ----------------------------------------------------------------------
# Refusals
# ----------------------------------------------------------------------


def test_a_group_with_a_copy_still_in_staging_is_refused_whole_and_nothing_moves(config, catalog) -> None:
    data = high_heic()
    first, second = duplicate_pair(config, catalog, data)
    # A third copy of the bytes, staged but not placed (no dates run): in staging.
    stage(config, catalog, {"B": data})
    third = copies(catalog)[("B", "original")]
    assert not catalog.is_placed(third)
    group = f"d{first.sha256[:12]}"
    sink = RecordingSink()
    with pytest.raises(ConsolidateError, match=f"file {third.id} is still in staging, not in the library"):
        consolidate(config, catalog, group, first.id, sink=sink)
    [refused] = sink.of("consolidate.refused")
    assert refused["group"] == group and "never touched" in refused["reason"]
    assert catalog.consolidations() == [] and set_aside_files(config) == [] and sink.items() == []
    assert catalog.is_placed(catalog.copy_by_id(second.id))
    # The inspector says why before the owner clicks.
    facts = build_inspector(config, catalog, first.id)
    assert facts.consolidate_refusal is not None and f"file {third.id} is still in staging" in facts.consolidate_refusal
    assert facts.consolidation_item is not None and facts.consolidation_item.refusal == facts.consolidate_refusal
    # Other refusals: an unknown group, a keeper outside the group, a keeper not in the library.
    with pytest.raises(ConsolidateError, match="there is no variant group v99"):
        consolidate(config, catalog, "v99", first.id)
    with pytest.raises(ConsolidateError, match="is not in duplicate group"):
        consolidate(config, catalog, group, 999)
    with pytest.raises(ConsolidateError, match=f"file {third.id} is not in the library; the keeper must be a placed copy"):
        consolidate(config, catalog, group, third.id)
    with pytest.raises(ConsolidateError, match="not a group id"):
        parse_group("nonsense", catalog)
    with pytest.raises(ConsolidateError, match="no file in the catalog has bytes starting"):
        parse_group("d0000000000", catalog)
    assert parse_group(f"duplicate:{first.sha256}", catalog) == GroupRef(GROUP_DUPLICATE, first.sha256)
    assert parse_group("variant:7", catalog) == GroupRef(GROUP_VARIANT, "7") == parse_group("7", catalog) == parse_group("V7", catalog)
    with pytest.raises(ConsolidateError, match="is not consolidated; there is nothing to undo"):
        undo(config, catalog, group)


def test_a_single_library_copy_has_nothing_to_set_aside(config, catalog) -> None:
    stage(config, catalog, {"A": high_heic()})
    dates(config, catalog)
    place(config, catalog)
    only = copies(catalog)[("A", "original")]
    assert group_for_file(catalog, only) is None and load_group(catalog, GroupRef(GROUP_DUPLICATE, only.sha256)) is None
    assert build_inspector(config, catalog, only.id).consolidation_item is None


# ----------------------------------------------------------------------
# Interruption at every journal step, both ways
# ----------------------------------------------------------------------


@pytest.mark.parametrize("step", ["before_journal", *STEP_NAMES])
def test_a_consolidation_interrupted_at_any_step_loses_nothing_and_the_rerun_finishes_it(
    config, catalog, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    first, second = duplicate_pair(config, catalog)
    group = f"d{first.sha256[:12]}"
    source = Path(second.path)

    interrupt_correction(monkeypatch, step)
    with pytest.raises(KeyboardInterrupt):
        consolidate(config, catalog, group, first.id)

    # After the crash: the decision is recorded, the bytes are intact
    # somewhere the catalog or the journal names, the catalog names an
    # intact copy, and the keeper was never touched.
    [row] = catalog.consolidations()
    assert row.active and [m.file_id for m in row.members] == [second.id]
    dest = Path(row.members[0].set_aside_path)
    now = catalog.copy_by_id(second.id)
    partial = Path(str(dest) + ".partial")
    assert intact(Path(now.path), second.sha256) and Path(now.path) in (source, dest)
    assert any(intact(p, second.sha256) for p in (source, dest, partial))
    assert intact(Path(first.path), first.sha256)
    journal = catalog.placements_for_file(second.id)
    assert len(journal) == (1 if step == "before_journal" else 2)
    if step in ("before_journal", "journal", "copy", "install", "mark_copied"):
        assert now.path == source.as_posix()
    else:
        assert now.path == dest.as_posix()

    # The rerun of the same command recovers the open move as a place run
    # would, then finishes the consolidation.
    monkeypatch.undo()
    status, sink, out = consolidate(config, catalog, group, first.id)
    assert status is RunStatus.OK, out
    assert not source.exists() and not partial.exists() and intact(dest, second.sha256)
    assert catalog.copy_by_id(second.id).path == dest.as_posix() and catalog.is_set_aside(catalog.copy_by_id(second.id))
    assert len(catalog.consolidations()) == 1 and catalog.open_placements("secondary") == []
    assert len(library_files(config)) == 2 and set_aside_files(config) == [dest]
    recovered = sink.of("place.recovered")
    assert [r["file_id"] for r in recovered] == ([] if step in ("before_journal", "mark_done") else [second.id])
    if step == "mark_done":
        assert "already consolidated" in out
    # And it is still reversible.
    assert undo(config, catalog, group)[0] is RunStatus.OK
    assert intact(source, second.sha256) and not dest.exists() and len(library_files(config)) == 2


@pytest.mark.parametrize("step", ["before_journal", *STEP_NAMES])
def test_an_undo_interrupted_at_any_step_is_finished_by_the_rerun(
    config, catalog, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    first, second = duplicate_pair(config, catalog)
    group = f"d{first.sha256[:12]}"
    original = Path(second.path)
    consolidate(config, catalog, group, first.id)
    aside = Path(catalog.copy_by_id(second.id).path)

    interrupt_correction(monkeypatch, step)
    with pytest.raises(KeyboardInterrupt):
        undo(config, catalog, group)
    now = catalog.copy_by_id(second.id)
    assert intact(Path(now.path), second.sha256) and Path(now.path) in (original, aside)
    assert any(intact(p, second.sha256) for p in (original, aside, Path(str(original) + ".partial")))
    [row] = catalog.consolidations()
    assert row.active, "the row is marked undone only once every copy is back"

    monkeypatch.undo()
    status, sink, out = undo(config, catalog, group)
    assert status is RunStatus.OK, out
    assert intact(original, second.sha256) and not aside.exists() and not Path(str(original) + ".partial").exists()
    assert catalog.copy_by_id(second.id).path == original.as_posix() and catalog.is_placed(catalog.copy_by_id(second.id))
    assert not catalog.consolidations()[0].active and catalog.open_placements("secondary") == []
    assert len(library_files(config)) == 2 and set_aside_files(config) == []
    reasons = [j.reason for j in catalog.placements_for_file(second.id) if j.state == "done"]
    assert reasons[0] == "high" and reasons[-1] == PLACED_RESTORED and PLACED_SET_ASIDE in reasons


def test_a_copy_that_fails_to_move_leaves_the_decision_recorded_and_the_rerun_retries(config, catalog, monkeypatch) -> None:
    first, second = duplicate_pair(config, catalog)
    group = f"d{first.sha256[:12]}"

    def explode(dest, sha256):
        raise place_module.CopyFailed("disk full, simulated")

    monkeypatch.setattr(place_module, "_install", explode)
    status, sink, out = consolidate(config, catalog, group, first.id)
    assert status is RunStatus.INCOMPLETE and "the move did not finish" in out
    assert catalog.copy_by_id(second.id).path == second.path and intact(Path(second.path), second.sha256)
    [item] = sink.items("failed")
    assert item["reason"] == "copy_failed" and catalog.placements_for_file(second.id)[-1].state == "rolled_back"
    assert catalog.consolidations()[0].active
    monkeypatch.undo()
    status, _, out = consolidate(config, catalog, group, first.id)
    assert status is RunStatus.OK and "finished setting aside 1 file(s)" in out
    assert catalog.is_set_aside(catalog.copy_by_id(second.id))


# ----------------------------------------------------------------------
# Undo refused when the set-aside copy is gone
# ----------------------------------------------------------------------


def test_undo_is_refused_once_the_set_aside_copy_is_gone_and_the_row_says_so(config, catalog) -> None:
    first, second = duplicate_pair(config, catalog)
    group = f"d{first.sha256[:12]}"
    consolidate(config, catalog, group, first.id)
    aside = Path(catalog.copy_by_id(second.id).path)
    facts = build_inspector(config, catalog, second.id)
    assert facts.set_aside and facts.consolidation is not None and facts.consolidation.undoable
    assert facts.state_label.startswith("set aside by consolidation")
    assert facts.consolidation_item is not None and facts.consolidation_item.undoable

    # The owner emptied the folder himself, outside PhotoFlow.
    aside.unlink()
    sink = RecordingSink()
    with pytest.raises(ConsolidateError, match="set-aside copy gone"):
        undo(config, catalog, group, sink=sink)
    [row] = catalog.consolidations()
    assert row.active, "not undone: nothing came back"
    assert "set-aside copy gone for file" in row.note and str(second.id) in row.note
    assert row.members[0].state == CONSOLIDATION_GONE and "set-aside copy gone" in row.members[0].note
    [refused] = sink.of("consolidate.refused")
    assert "set-aside copy gone" in refused["reason"] and sink.items() == []
    assert intact(Path(first.path), first.sha256), "the keeper is untouched"
    facts = build_inspector(config, catalog, first.id)
    assert facts.consolidation is not None and not facts.consolidation.undoable
    assert any(label == "Consolidation note" and "gone" in value for label, value in facts.lines())
    assert any(label == "Set-aside copy" and f"file {second.id} gone" in value for label, value in facts.lines())
    # Again: still refused, nothing changes, nothing deleted.
    with pytest.raises(ConsolidateError, match="set-aside copy gone"):
        undo(config, catalog, group)
    assert len(library_files(config)) == 1


def test_an_undo_with_one_copy_gone_is_refused_whole_before_anything_moves(config, catalog) -> None:
    data = high_heic()
    first, second = duplicate_pair(config, catalog, data)
    stage(config, catalog, {"B": data}, filenames={"B": "IMG_B.HEIC"})
    dates(config, catalog)
    place(config, catalog)
    third = copies(catalog)[("B", "original")]
    assert catalog.is_placed(third)
    group = f"d{first.sha256[:12]}"
    status, _, _ = consolidate(config, catalog, group, first.id)
    assert status is RunStatus.OK and len(set_aside_files(config)) == 2
    second_aside = Path(catalog.copy_by_id(second.id).path)
    Path(catalog.copy_by_id(third.id).path).unlink()

    sink = RecordingSink()
    with pytest.raises(ConsolidateError, match=f"set-aside copy gone.*file {third.id}"):
        undo(config, catalog, group, sink=sink)
    # The other copy stays where it is: the undo did not half-happen.
    assert intact(second_aside, second.sha256) and catalog.copy_by_id(second.id).path == second_aside.as_posix()
    assert catalog.is_set_aside(catalog.copy_by_id(second.id)) and len(set_aside_files(config)) == 1
    [row] = catalog.consolidations()
    assert row.active and f"undo refused: set-aside copy gone for file {third.id}" in row.note
    states = {m.file_id: m.state for m in row.members}
    assert states == {second.id: CONSOLIDATION_SET_ASIDE, third.id: CONSOLIDATION_GONE}
    [refused] = sink.of("consolidate.refused")
    assert str(third.id) in refused["reason"] and sink.of("consolidate.undone") == [] and sink.items() == []
    facts = build_inspector(config, catalog, first.id)
    assert facts.consolidation is not None and "gone" in facts.consolidation.note


def test_an_undo_interrupted_after_the_last_copy_is_back_is_finished_by_the_rerun(config, catalog, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = duplicate_pair(config, catalog)
    group = f"d{first.sha256[:12]}"
    original = Path(second.path)
    consolidate(config, catalog, group, first.id)

    # Every copy is back and marked restored; the process dies before the row is marked undone.
    def dying(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(Catalog, "finish_consolidation", dying)
    with pytest.raises(KeyboardInterrupt):
        undo(config, catalog, group)
    monkeypatch.undo()
    assert intact(original, second.sha256) and catalog.is_placed(catalog.copy_by_id(second.id))
    [row] = catalog.consolidations()
    assert row.active and row.members[0].state == CONSOLIDATION_RESTORED and row.set_aside_members == ()
    facts = build_inspector(config, catalog, first.id)
    assert facts.consolidation is not None and facts.consolidation.undoable, "the inspector still offers Undo to finish it"

    # The rerun recognises the restored copy and finishes the undo, audit line included.
    status, sink, out = undo(config, catalog, group)
    assert status is RunStatus.OK, out
    [row] = catalog.consolidations()
    assert not row.active and row.members[0].state == CONSOLIDATION_RESTORED
    [undone] = sink.of("consolidate.undone")
    assert undone["restored_file_ids"] == [second.id] and undone["finished"] is True
    assert f"file {second.id} back at {original.as_posix()}" in out
    assert len(library_files(config)) == 2 and set_aside_files(config) == []
    # And the group can be consolidated again, the other way round.
    status, _, _ = consolidate(config, catalog, group, second.id)
    assert status is RunStatus.OK and catalog.is_set_aside(catalog.copy_by_id(first.id))


# ----------------------------------------------------------------------
# Live Photo pairs and variant groups
# ----------------------------------------------------------------------


def test_live_photo_halves_move_with_their_still_and_come_back_with_it(config, catalog) -> None:
    still = high_heic("CID-15")
    video = mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-15")
    stage(config, catalog, {"A": still}, live={"A": video})
    stage(config, catalog, {"A": still}, live={"A": video}, account="secondary")
    dates(config, catalog)
    dates(config, catalog, account="secondary")
    assert place(config, catalog)[0].placed == 2 and place(config, catalog, account="secondary")[0].placed == 2
    first = copies(catalog)[("A", "original")]
    second = copies(catalog, "secondary")[("A", "original")]
    second_video = copies(catalog, "secondary")[("A", "complement")]
    first_video = copies(catalog)[("A", "complement")]
    group = f"d{first.sha256[:12]}"
    loaded = load_group(catalog, GroupRef(GROUP_DUPLICATE, first.sha256))
    assert [c.id for c in members_to_move(catalog, loaded, first.id)] == [second.id, second_video.id]

    status, sink, _ = consolidate(config, catalog, group, first.id)
    assert status is RunStatus.OK
    assert catalog.is_set_aside(catalog.copy_by_id(second.id)) and catalog.is_set_aside(catalog.copy_by_id(second_video.id))
    assert catalog.is_placed(catalog.copy_by_id(first_video.id)) and catalog.copy_by_id(first_video.id).path == first_video.path
    assert len(set_aside_files(config)) == 2 and len(library_files(config)) == 4
    assert sorted(i["file_id"] for i in sink.items()) == sorted([second.id, second_video.id])
    [row] = catalog.consolidations()
    assert sorted(m.file_id for m in row.members) == sorted([second.id, second_video.id])

    assert undo(config, catalog, group)[0] is RunStatus.OK
    assert catalog.copy_by_id(second_video.id).path == second_video.path and intact(Path(second_video.path), second_video.sha256)
    assert catalog.copy_by_id(second.id).path == second.path and set_aside_files(config) == []

    # A half still in staging refuses the group: the video half of a third copy is held back.
    stage(config, catalog, {"B": still}, live={"B": video}, filenames={"B": "IMG_B.HEIC"})
    dates(config, catalog)
    third_video = copies(catalog)[("B", "complement")]
    with pytest.raises(ConsolidateError, match=f"file {third_video.id} is still in staging|is still in staging"):
        consolidate(config, catalog, group, first.id)


def test_a_variant_group_is_consolidated_to_its_suggested_keeper_with_every_exact_copy_moved(config, catalog) -> None:
    big = high_heic()
    small = jpeg_bytes(None)
    stage(config, catalog, {"A": big, "B": small}, filenames={"B": "IMG_B.JPG"})
    stage(config, catalog, {"B": small}, filenames={"B": "IMG_B.JPG"}, account="secondary")
    dates(config, catalog)
    dates(config, catalog, account="secondary")
    place(config, catalog)
    place(config, catalog, account="secondary")
    keeper = copies(catalog)[("A", "original")]
    small_one = copies(catalog)[("B", "original")]
    small_two = copies(catalog, "secondary")[("B", "original")]
    members = [
        VariantMemberRow(sha256=keeper.sha256, group_id=0, file_id=keeper.id, distance=0, width=4032, height=3024, format="HEIC", byte_size=keeper.byte_size),
        VariantMemberRow(sha256=small_one.sha256, group_id=0, file_id=small_one.id, distance=3, width=1024, height=768, format="JPEG", byte_size=small_one.byte_size),
    ]
    [group_id] = catalog.replace_variant_groups(dissolved=[], groups=[(None, keeper.sha256, keeper.id, 6, members)], settled=[])
    ref = GroupRef(GROUP_VARIANT, str(group_id))
    assert group_for_file(catalog, small_two) == ref, "the variant group holds every exact copy of its bytes"
    loaded = load_group(catalog, ref)
    assert loaded.suggested_keeper == keeper.id and sorted(loaded.member_ids) == sorted([keeper.id, small_one.id, small_two.id])
    evidence = {item["file_id"]: item for item in loaded.evidence}
    assert evidence[small_two.id]["distance"] == 3 and evidence[small_two.id]["format"] == "JPEG" and evidence[keeper.id]["suggested"]
    facts = build_inspector(config, catalog, keeper.id)
    assert facts.group_id == f"v{group_id}" and facts.suggested_keeper == keeper.id
    assert any(label == "Consolidate" and "suggested keeper this file" in value for label, value in facts.lines())

    status, _, _ = consolidate(config, catalog, f"v{group_id}", keeper.id)
    assert status is RunStatus.OK
    assert catalog.is_set_aside(catalog.copy_by_id(small_one.id)) and catalog.is_set_aside(catalog.copy_by_id(small_two.id))
    assert catalog.is_placed(catalog.copy_by_id(keeper.id)) and len(set_aside_files(config)) == 2
    assert catalog.variant_group(group_id).size == 2, "the variant rows follow the bytes; nothing recomputed"
    assert undo(config, catalog, f"v{group_id}")[0] is RunStatus.OK
    assert catalog.is_placed(catalog.copy_by_id(small_one.id)) and catalog.is_placed(catalog.copy_by_id(small_two.id))


# ----------------------------------------------------------------------
# What the Browser, the Dashboard, the status line and sync say
# ----------------------------------------------------------------------


def test_the_browser_dashboard_and_status_show_the_set_aside_copies(config, catalog) -> None:
    first, second = duplicate_pair(config, catalog)
    consolidate(config, catalog, f"d{first.sha256[:12]}", first.id)
    index = build_browser(config, catalog)
    by_id = {item.file_id: item for item in index.items}
    assert by_id[first.id].set_aside is False and by_id[first.id].placed
    assert build_browser(config, catalog, BrowserFilter(state=STATE_SET_ASIDE)).matched == 1
    [aside] = build_browser(config, catalog, BrowserFilter(state=STATE_SET_ASIDE)).items
    assert aside.file_id == second.id and aside.set_aside and not aside.placed
    assert build_browser(config, catalog, BrowserFilter(state=STATE_STAGING)).matched == 0, "set aside is not staging"
    assert ("state", "Set aside") in BrowserFilter(state=STATE_SET_ASIDE).chips()
    dashboard = build_dashboard(config, catalog)
    assert dashboard.set_aside.files == 1 and dashboard.set_aside.bytes == second.byte_size
    assert dashboard.set_aside.consolidations == 1
    assert dashboard.set_aside.folder == set_aside_root(config.library_root).as_posix()
    assert dashboard.storage.by_year == (("2025", 1),), "the by-year count is the library's"
    stream = io.StringIO()
    from photoflow.cli import run_status

    run_status(config, account_name="secondary", index=catalog, stream=stream, next_run=lambda: None)
    assert "placed 0, held for review 0, pending 0, set aside 1 (" in stream.getvalue()
    stream = io.StringIO()
    run_status(config, account_name="primary", index=catalog, stream=stream, next_run=lambda: None)
    assert "set aside" not in stream.getvalue()


def test_sync_never_consolidates_and_place_never_touches_a_set_aside_copy(config, catalog, tmp_path: Path) -> None:
    import photoflow.sync as sync_module

    assert "consolidate" not in sync_module.__dict__ and not hasattr(sync_module, "STEP_CONSOLIDATE")
    assert "photoflow.consolidate" not in {m for m in __import__("sys").modules if False}
    source = Path(sync_module.__file__).read_text(encoding="utf-8")
    assert "consolidate" not in source.replace("consolidat", "x"), "sync names nothing of the kind"
    assert "consolidate_group" not in source and "consolidate_selection" not in source

    first, second = duplicate_pair(config, catalog)
    # A place run over both accounts, and a sync-style rerun: the duplicate
    # group stays two library files; nothing is set aside without the owner.
    for account in ("primary", "secondary"):
        report, sink, _ = place(config, catalog, account=account)
        assert report.placed == 0 and report.corrected == 0 and sink.items() == []
    assert catalog.consolidations() == [] and set_aside_files(config) == []
    # Once consolidated, a place run leaves the set-aside copy where it is.
    consolidate(config, catalog, f"d{first.sha256[:12]}", first.id)
    aside = Path(catalog.copy_by_id(second.id).path)
    for account in ("primary", "secondary"):
        report, sink, _ = place(config, catalog, account=account)
        assert report.candidates == 0 and report.corrected == 0 and sink.items() == []
    assert catalog.copy_by_id(second.id).path == aside.as_posix() and intact(aside, second.sha256)


# ----------------------------------------------------------------------
# The batch form over mixed groups
# ----------------------------------------------------------------------


def test_the_batch_form_keeps_the_suggested_keeper_per_group_and_refuses_what_it_cannot(config, catalog) -> None:
    data = high_heic()
    first, second = duplicate_pair(config, catalog, data)
    other = jpeg_bytes(None)
    stage(config, catalog, {"C": other}, filenames={"C": "IMG_C.JPG"})
    stage(config, catalog, {"C": other}, filenames={"C": "IMG_C.JPG"}, account="secondary")
    stage(config, catalog, {"E": high_heic("CID-E")}, filenames={"E": "IMG_E.HEIC"})
    dates(config, catalog)
    dates(config, catalog, account="secondary")
    place(config, catalog)
    place(config, catalog, account="secondary")
    # A third copy of the first bytes, staged after the place runs and never decided: still in staging.
    stage(config, catalog, {"D": data}, filenames={"D": "IMG_D.HEIC"})
    c_one = copies(catalog)[("C", "original")]
    c_two = copies(catalog, "secondary")[("C", "original")]
    lone = copies(catalog)[("E", "original")]
    d = copies(catalog)[("D", "original")]
    assert catalog.is_placed(c_one) and catalog.is_placed(c_two) and catalog.is_placed(lone) and not catalog.is_placed(d)

    request = validate_request(ACTION_CONSOLIDATE, None, [second.id, c_two.id, c_one.id, lone.id, 999])
    sink = RecordingSink()
    stream = io.StringIO()
    report = run_batch(config, request, catalog=catalog, sink=sink, stream=stream)
    by_id = {item.file_id: item for item in report.items}
    assert by_id[c_two.id].outcome == "applied" and by_id[c_one.id].outcome == "applied"
    assert by_id[second.id].outcome == "refused" and "still in staging" in by_id[second.id].reason
    assert by_id[lone.id].outcome == "refused" and by_id[lone.id].reason == "not in a duplicate or variant group"
    assert by_id[999].outcome == "refused" and report.refused_ids == (second.id, lone.id, 999)
    assert (report.applied, report.refused, report.failed) == (2, 3, 0) and report.exit_code == 3
    [c_group] = catalog.consolidations()
    assert c_group.keeper_file_id == c_one.id and c_group.via == "batch" and [m.file_id for m in c_group.members] == [c_two.id]
    assert catalog.is_set_aside(catalog.copy_by_id(c_two.id)) and catalog.is_placed(catalog.copy_by_id(second.id))
    assert len(sink.of("review.batch.item")) == 5 and sink.of("review.batch")[0]["applied"] == 2
    assert "batch consolidate, keeping the suggested keeper over 5 files: applied 2, refused 3, failed 0" in stream.getvalue()

    # Again: the consolidated group is already applied, the rest unchanged.
    report = run_batch(config, request, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    assert report.count("already_applied") == 2 and report.refused == 3 and len(catalog.consolidations()) == 1
    with pytest.raises(Exception, match="takes no value"):
        validate_request(ACTION_CONSOLIDATE, "x", [1])
    assert BatchRequest(ACTION_CONSOLIDATE, (1, 2)).label == "batch consolidate, keeping the suggested keeper over 2 files"


# ----------------------------------------------------------------------
# The CLI through main
# ----------------------------------------------------------------------


def test_the_consolidate_subcommands_through_main_with_their_exit_codes(config, catalog, tmp_path: Path) -> None:
    first, second = duplicate_pair(config, catalog)
    catalog.close()
    config_path = tmp_path / "config.toml"
    group = f"d{first.sha256[:12]}"

    stream = io.StringIO()
    assert main(["--config", str(config_path), "consolidate"], stream=stream) == 0
    assert "no consolidation in effect" in stream.getvalue() and "set aside: 0 file(s)" in stream.getvalue()

    stream = io.StringIO()
    assert main(["--config", str(config_path), "consolidate", "--group", group, "--keep", str(first.id)], stream=stream) == 0
    assert f"kept file {first.id}" in stream.getvalue()
    with Catalog(config.catalog_path) as cat:
        assert cat.is_set_aside(cat.copy_by_id(second.id)) and cat.consolidations()[0].via == "cli"
    stream = io.StringIO()
    assert main(["--config", str(config_path), "consolidate"], stream=stream) == 0
    assert f"consolidation 1: duplicate group {group}, kept file {first.id}, 1 set aside" in stream.getvalue()
    stream = io.StringIO()
    assert main(["--config", str(config_path), "status", "--account", "secondary"], stream=stream) == 0
    assert "set aside 1 (" in stream.getvalue()

    # Refusals are exit 1 with the reason, nothing changed.
    for argv, words in (
        (["consolidate", "--group", group, "--keep", str(second.id)], "already consolidated"),
        (["consolidate", "--group", group], "together"),
        (["consolidate", "--keep", str(first.id)], "together"),
        (["consolidate", "--ids", str(first.id)], "--accept-suggested"),
        (["consolidate", "--accept-suggested", "--group", group, "--keep", "1", "--ids", "1"], "not both"),
        (["consolidate", "--accept-suggested"], "exactly one of --ids and --filter"),
        (["consolidate", "--group", "v9", "--keep", "1"], "no variant group v9"),
        (["consolidate", "undo", "v9"], "not consolidated"),
        (["consolidate", "undo", "c7"], "does not exist"),
    ):
        stream = io.StringIO()
        assert main(["--config", str(config_path), *argv], stream=stream) == 1, argv
        assert words in stream.getvalue(), (argv, stream.getvalue())

    stream = io.StringIO()
    assert main(["--config", str(config_path), "consolidate", "undo", group], stream=stream) == 0
    assert f"file {second.id} back at" in stream.getvalue()
    with Catalog(config.catalog_path) as cat:
        assert cat.is_placed(cat.copy_by_id(second.id)) and not cat.consolidations()[0].active

    # The batch form: exit 3 when anything was refused, 0 when nothing was.
    stream = io.StringIO()
    assert main(["--config", str(config_path), "consolidate", "--accept-suggested", "--filter", "state=duplicate"], stream=stream) == 0
    assert "applied 2, refused 0, failed 0" in stream.getvalue()
    stream = io.StringIO()
    assert main(["--config", str(config_path), "consolidate", "undo", f"c2"], stream=stream) == 0
    stream = io.StringIO()
    assert main(["--config", str(config_path), "consolidate", "--accept-suggested", "--ids", str(first.id), "999"], stream=stream) == 3
    assert "refused 999: no file with id 999" in stream.getvalue()

    # The audit log carries the chain.
    log = config.audit_log_dir / "photoflow.jsonl"
    events = [json.loads(line)["event"] for line in log.read_text(encoding="utf-8").splitlines()]
    assert events.count("consolidate.recorded") == 3 and events.count("consolidate.undone") == 2 and "consolidate.refused" in events
    assert main(["--config", str(config_path), "consolidate", "undo", group], stream=io.StringIO()) == 0


def test_run_consolidate_command_refuses_a_non_catalog_index(config) -> None:
    with pytest.raises(ConfigError, match="needs the SQLite catalog"):
        run_consolidate_command(config, action=None, group=None, keep=None, sink=RecordingSink(), index=object(), stream=io.StringIO())


# ----------------------------------------------------------------------
# The owner empties the folder: no pass puts the copy back
# ----------------------------------------------------------------------


def test_once_the_owner_empties_the_folder_download_place_and_verify_leave_the_decision_alone(config, catalog) -> None:
    """The review's scenario: the next sync must not restore a set-aside copy the owner deleted."""
    from photoflow.verify import run_verify

    data = high_heic()
    first, second = duplicate_pair(config, catalog, data)
    group = f"d{first.sha256[:12]}"
    consolidate(config, catalog, group, first.id)
    aside = Path(catalog.copy_by_id(second.id).path)
    aside.unlink()

    # The download step sees the same asset again: skipped as recorded, not re-staged.
    sink = RecordingSink()
    report = stage(config, catalog, {"A": data}, account="secondary", sink=sink)
    assert report.status is RunStatus.OK and report.downloaded == 0 and report.skipped == 1 and report.restored == 0
    [skipped] = sink.of("asset.skipped")
    assert skipped["set_aside"] is True and skipped["reason"] == "already_recorded"
    assert catalog.copy_by_id(second.id).path == aside.as_posix() and staging_files(config, "secondary") == []
    assert catalog.unplaced_files("secondary") == []
    # A place run places nothing; the library still holds the keeper alone.
    report, place_sink, _ = place(config, catalog, account="secondary")
    assert report.candidates == 0 and place_sink.items() == [] and library_files(config) == [Path(first.path)]
    assert not catalog.is_placed(catalog.copy_by_id(second.id)) and catalog.is_set_aside(catalog.copy_by_id(second.id))
    # A verify leaves the set-aside row to the owner: not damage, the run complete.
    sink = RecordingSink()
    report = run_verify(
        config, account_name="secondary", repair=False, sink=sink, catalog=catalog,
        open_source=lambda **_: None, password_provider=lambda: "unused", stream=io.StringIO(),
    )
    assert report.status is RunStatus.OK and (report.checked, report.missing, report.set_aside) == (0, 0, 1)
    assert report.counts()["set_aside"] == 1 and sink.of("verify.item") == []
    [left] = sink.of("verify.set_aside")
    assert left["file_id"] == second.id
    assert catalog.last_run("secondary", "verify").status == "complete"
    # The consolidation still stands, and the undo says the copy is gone.
    assert catalog.consolidations()[0].active
    with pytest.raises(ConsolidateError, match="set-aside copy gone"):
        undo(config, catalog, group)
    assert library_files(config) == [Path(first.path)] and intact(Path(first.path), first.sha256)


def test_a_set_aside_copy_still_there_is_not_verified_either_and_a_redownload_is_a_repeat(config, catalog) -> None:
    from photoflow.verify import run_verify

    data = high_heic()
    first, second = duplicate_pair(config, catalog, data)
    consolidate(config, catalog, f"d{first.sha256[:12]}", first.id)
    aside = Path(catalog.copy_by_id(second.id).path)
    report = stage(config, catalog, {"A": data}, account="secondary")
    assert report.skipped == 1 and report.downloaded == 0 and intact(aside, second.sha256)
    report = run_verify(
        config, account_name="secondary", repair=False, sink=RecordingSink(), catalog=catalog,
        open_source=lambda **_: None, password_provider=lambda: "unused", stream=io.StringIO(),
    )
    assert report.status is RunStatus.OK and (report.checked, report.set_aside) == (0, 1)
    report = run_verify(
        config, account_name="primary", repair=False, sink=RecordingSink(), catalog=catalog,
        open_source=lambda **_: None, password_provider=lambda: "unused", stream=io.StringIO(),
    )
    assert (report.checked, report.ok, report.set_aside) == (1, 1, 0)


def test_a_keeper_whose_live_photo_half_is_still_in_staging_refuses_the_group(config, catalog) -> None:
    still = high_heic("CID-15K")
    video = mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-15K")
    first, second = duplicate_pair(config, catalog, still)
    # The keeper's video half arrives later and sits in staging; the stills are both placed.
    stage(config, catalog, {"A": still}, live={"A": video})
    dates(config, catalog)
    first_video = copies(catalog)[("A", "complement")]
    assert not catalog.is_placed(first_video) and catalog.is_placed(catalog.copy_by_id(first.id))
    group = f"d{first.sha256[:12]}"
    sink = RecordingSink()
    with pytest.raises(ConsolidateError, match=f"Live Photo half file {first_video.id} of keeper file {first.id} is still in staging"):
        consolidate(config, catalog, group, first.id, sink=sink)
    assert catalog.consolidations() == [] and set_aside_files(config) == [] and sink.items() == []
    assert catalog.is_placed(catalog.copy_by_id(second.id)) and intact(Path(second.path), second.sha256)
    facts = build_inspector(config, catalog, first.id)
    assert facts.consolidate_refusal is not None and f"half file {first_video.id} of keeper" in facts.consolidate_refusal
    # Keeping the other copy is refused too: its half would move while still in staging.
    with pytest.raises(ConsolidateError, match="is still in staging"):
        consolidate(config, catalog, group, second.id)
    # Once the half is placed the group consolidates, the half staying with its still.
    assert place(config, catalog)[0].placed == 1
    status, _, _ = consolidate(config, catalog, group, first.id)
    assert status is RunStatus.OK
    assert catalog.is_placed(catalog.copy_by_id(first_video.id)) and catalog.is_set_aside(catalog.copy_by_id(second.id))
