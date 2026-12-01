"""`photoflow review set|accept` on a placed file and `review undo`: the correction workflow, moved for real.

Roadmap slice 12. Every test stages crafted files with the offline fake,
decides and places them, then corrects a date through
`cli.run_review_command` (the function the engine and the console both
call) and asserts the bytes on disk, the `files` rows, the decision chain
(`dates`, `date_history`, `date_corrections`), the journal, the audit
lines and the summary. Interruption reuses the slice 5 harness: each step
of the move does its real work and then dies, and the next run finishes
or rolls it back.
"""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from photoflow import place as place_module
from photoflow.catalog import DATE_SOURCE_OWNER, Catalog, DateRow, PlacementTotals, VariantMemberRow, calculate_hash
from photoflow.cli import ConfigError, load_config, main, run_review_command
from photoflow.correct import correction_members
from photoflow.dates import run_dates
from photoflow.exit_codes import RunStatus
from photoflow.inspector import build_inspector
from photoflow.place import PLACED_CORRECTED, PLACED_UNDONE
from synthetic_media import heic_bytes, jpeg_bytes, mov_bytes, tiff_bytes
from test_place import (  # noqa: F401  (the fixtures `config` and `catalog` ride along)
    AGREEING_EXIF,
    AGREEING_QT,
    STEP_NAMES,
    RecordingSink,
    calculate_hash_bytes,
    catalog,
    config,
    copies,
    dates,
    high_heic,
    interrupt_after,
    library_files,
    place,
    stage,
    staging_files,
    write_config,
)

NEW_DATE = "2023-01-05T10:00"
NEW_ISO = "2023-01-05T10:00:00"
ORIGINAL_ISO = "2025-04-12T07:00:00"


def review(config, catalog, action: str, file_id: int, value: str | None = None, sink=None):
    sink = sink or RecordingSink()
    stream = io.StringIO()
    status = run_review_command(
        config, action=action, account_name=None, file_id=file_id, value=value,
        sink=sink, index=catalog, stream=stream,
    )
    return status, sink, stream.getvalue()


def placed_pair(config, catalog):
    """A high HEIC and a JPEG, decided and placed under 2025/04. Returns the HEIC's row."""
    stage(config, catalog, {"A": high_heic(), "B": jpeg_bytes(None)}, filenames={"B": "IMG_B.JPG"})
    dates(config, catalog)
    report, _, _ = place(config, catalog)
    assert report.placed == 2
    return copies(catalog)[("A", "original")]


def intact(path: Path, sha256: str) -> bool:
    return path.is_file() and calculate_hash(path) == sha256


# ----------------------------------------------------------------------
# Correct, undo, correct again
# ----------------------------------------------------------------------


def test_correcting_a_placed_file_moves_it_by_the_journal_and_keeps_the_old_decision(config, catalog) -> None:
    copy = placed_pair(config, catalog)
    file_id = copy.id
    old_path = Path(copy.path)
    old_decision = catalog.date_for(file_id)
    assert old_path.parent == config.library_root / "2025" / "04" and old_decision.source == "exif"
    catalog.record_perceptual_hash(file_id=file_id, sha256=copy.sha256, phash=12345, width=40, height=30)

    status, sink, out = review(config, catalog, "set", file_id, NEW_DATE)
    assert status is RunStatus.OK

    # The file: same name, new month, nothing left behind, nothing in staging.
    now = catalog.copy_by_id(file_id)
    new_path = Path(now.path)
    assert new_path == config.library_root / "2023" / "01" / old_path.name
    assert new_path.read_bytes() == high_heic() and not old_path.exists()
    assert not Path(str(new_path) + ".partial").exists()
    assert len(library_files(config)) == 2 and staging_files(config) == []
    assert catalog.is_placed(now) and catalog.placement_totals("primary") == PlacementTotals(2, 0, 0)

    # The decision: the owner's, high, with the old candidates kept; the old one in the chain.
    decision = catalog.date_for(file_id)
    assert (decision.source, decision.confidence, decision.chosen) == (DATE_SOURCE_OWNER, "high", NEW_ISO)
    assert decision.candidates_json == old_decision.candidates_json and decision.sha256 == copy.sha256
    assert "was 2025-04-12T07:00:00 (high, from exif)" in decision.note
    [link] = catalog.date_history_for(file_id)
    assert (link.chosen, link.confidence, link.source, link.superseded_by) == (ORIGINAL_ISO, "high", "exif", "correction")
    correction = catalog.correction(link.correction_id)
    assert correction.file_id == file_id and correction.chosen == NEW_ISO and correction.how == "set"
    assert correction.member_ids == (file_id,) and correction.active
    assert catalog.active_correction_for(now) == correction
    assert catalog.corrected_count() == 1 and catalog.corrected_count("primary") == 1 and catalog.corrected_count("secondary") == 0

    # The journal: the move from the old library path to the new, reason `corrected`.
    journal = catalog.placements_for_file(file_id)
    assert [row.state for row in journal] == ["done", "done"]
    assert journal[-1].reason == PLACED_CORRECTED and journal[-1].chosen == NEW_ISO
    assert (journal[-1].source_path, journal[-1].dest_path) == (old_path.as_posix(), new_path.as_posix())
    assert catalog.open_placements("primary") == []
    library_dates = catalog.library_dates()
    assert len(library_dates) == 2 and NEW_ISO in library_dates and ORIGINAL_ISO not in library_dates

    # The audit: the correction, then the move.
    [corrected] = sink.of("review.corrected")
    assert corrected["file_id"] == file_id and corrected["date"] == NEW_ISO and corrected["how"] == "set"
    assert (corrected["previous_date"], corrected["previous_source"], corrected["previous_confidence"]) == (ORIGINAL_ISO, "exif", "high")
    assert corrected["also_file_ids"] == [] and corrected["correction_id"] == correction.id
    [item] = sink.items()
    assert (item["outcome"], item["reason"], item["year"], item["month"]) == ("placed", PLACED_CORRECTED, "2023", "01")
    assert item["dest_path"] == new_path.as_posix() and item["file_id"] == file_id
    assert f"file {file_id} corrected to {NEW_ISO}; moved to {new_path.as_posix()}" in out

    # The thumbnail cache and the variants table follow the file by id: the hash row is still there.
    hashed = catalog.perceptual_hash_for(file_id)
    assert hashed is not None and hashed.phash == 12345 and hashed.sha256 == copy.sha256 and hashed.pending

    # The Browser and the inspector see it.
    [row] = [r for r in catalog.browser_rows() if r.file_id == file_id]
    assert row.corrected and row.placed and row.chosen == NEW_ISO
    facts = build_inspector(config, catalog, file_id)
    assert facts.corrected and facts.correction_id == correction.id and facts.library_path == new_path.as_posix()
    lines = dict(facts.lines())
    assert lines["Date"] == f"{NEW_ISO} (high, from you)"
    assert lines["Corrected"].startswith(f"by you (correction {correction.id})")
    assert lines["Previously"].startswith(f"{ORIGINAL_ISO} (high, from exif), corrected by you")

    # The next place run has nothing to do: no candidates, nothing to re-place.
    report, sink, _ = place(config, catalog)
    assert (report.candidates, report.placed, report.corrected, report.recovered, report.rolled_back) == (0, 0, 0, 0, 0)
    assert sink.items() == []


def test_undo_restores_the_previous_decision_and_moves_the_file_back_and_the_chain_is_never_lost(config, catalog) -> None:
    copy = placed_pair(config, catalog)
    file_id = copy.id
    original = Path(copy.path)
    review(config, catalog, "set", file_id, NEW_DATE)
    moved = Path(catalog.copy_by_id(file_id).path)

    status, sink, out = review(config, catalog, "undo", file_id)
    assert status is RunStatus.OK
    assert Path(catalog.copy_by_id(file_id).path) == original
    assert original.read_bytes() == high_heic() and not moved.exists()
    assert len(library_files(config)) == 2 and staging_files(config) == []
    decision = catalog.date_for(file_id)
    assert (decision.source, decision.confidence, decision.chosen) == ("exif", "high", ORIGINAL_ISO)
    assert decision.sha256 == copy.sha256
    chain = catalog.date_history_for(file_id)
    assert [(c.chosen, c.source, c.superseded_by) for c in chain] == [
        (ORIGINAL_ISO, "exif", "correction"),
        (NEW_ISO, DATE_SOURCE_OWNER, "undo"),
    ]
    assert catalog.correction(chain[0].correction_id).undone_at is not None
    assert catalog.active_correction_for(catalog.copy_by_id(file_id)) is None and catalog.corrected_count() == 0
    journal = catalog.placements_for_file(file_id)
    assert [row.reason for row in journal] == ["high", PLACED_CORRECTED, PLACED_UNDONE]
    assert journal[-1].state == "done" and journal[-1].dest_path == original.as_posix()
    library_dates = catalog.library_dates()
    assert len(library_dates) == 2 and library_dates.count(ORIGINAL_ISO) == 1, "one date per file, not per finished move"
    [undone] = sink.of("review.undone")
    assert undone["file_id"] == file_id and undone["undone_date"] == NEW_ISO and undone["date"] == ORIGINAL_ISO
    assert undone["skipped_file_ids"] == [] and undone["also_file_ids"] == []
    [item] = sink.items()
    assert (item["reason"], item["year"], item["month"], item["dest_path"]) == (PLACED_UNDONE, "2025", "04", original.as_posix())
    assert f"file {file_id} restored to {ORIGINAL_ISO}; moved to {original.as_posix()}" in out
    facts = build_inspector(config, catalog, file_id)
    assert not facts.corrected and facts.correction_item is not None and not facts.correction_item.corrected
    assert [value for label, value in facts.lines() if label == "Previously"] == [
        f"{NEW_ISO} (high, from you), undone by you {chain[1].superseded_at}",
        f"{ORIGINAL_ISO} (high, from exif), corrected by you {chain[0].superseded_at}",
    ]

    # Nothing left to undo.
    with pytest.raises(ConfigError, match="has no correction to undo"):
        review(config, catalog, "undo", file_id)

    # Correct again, to a third date, then undo: four links, every decision still there.
    review(config, catalog, "set", file_id, "2022-07-04")
    assert Path(catalog.copy_by_id(file_id).path).parent == config.library_root / "2022" / "07"
    assert catalog.date_for(file_id).chosen == "2022-07-04T00:00:00"
    review(config, catalog, "undo", file_id)
    assert Path(catalog.copy_by_id(file_id).path) == original and catalog.date_for(file_id).chosen == ORIGINAL_ISO
    chain = catalog.date_history_for(file_id)
    assert [(c.chosen, c.superseded_by) for c in chain] == [
        (ORIGINAL_ISO, "correction"), (NEW_ISO, "undo"), (ORIGINAL_ISO, "correction"), ("2022-07-04T00:00:00", "undo"),
    ]
    assert [row.reason for row in catalog.placements_for_file(file_id)] == [
        "high", PLACED_CORRECTED, PLACED_UNDONE, PLACED_CORRECTED, PLACED_UNDONE,
    ]
    assert len(library_files(config)) == 2 and catalog.open_placements("primary") == []


def test_a_second_correction_undone_puts_the_first_back_in_effect_and_a_second_undo_the_original(config, catalog) -> None:
    copy = placed_pair(config, catalog)
    file_id = copy.id
    original = Path(copy.path)
    review(config, catalog, "set", file_id, NEW_DATE)
    review(config, catalog, "set", file_id, "2022-07-04")
    assert Path(catalog.copy_by_id(file_id).path).parent == config.library_root / "2022" / "07"

    review(config, catalog, "undo", file_id)
    decision = catalog.date_for(file_id)
    assert (decision.source, decision.chosen) == (DATE_SOURCE_OWNER, NEW_ISO), "the first correction again"
    assert Path(catalog.copy_by_id(file_id).path).parent == config.library_root / "2023" / "01"
    first = catalog.active_correction_for(catalog.copy_by_id(file_id))
    assert first is not None and first.chosen == NEW_ISO and first.active
    facts = build_inspector(config, catalog, file_id)
    assert facts.corrected and facts.correction_id == first.id

    review(config, catalog, "undo", file_id)
    decision = catalog.date_for(file_id)
    assert (decision.source, decision.chosen) == ("exif", ORIGINAL_ISO)
    assert Path(catalog.copy_by_id(file_id).path) == original
    assert catalog.active_correction_for(catalog.copy_by_id(file_id)) is None
    assert all(not catalog.correction(c.correction_id).active for c in catalog.date_history_for(file_id))
    assert len(catalog.date_history_for(file_id)) == 4 and len(library_files(config)) == 2


def test_accepting_another_candidate_corrects_without_a_move_when_the_month_is_the_same(config, catalog) -> None:
    copy = placed_pair(config, catalog)
    file_id = copy.id
    status, sink, out = review(config, catalog, "accept", file_id, "icloud_asset_date")
    assert status is RunStatus.OK
    decision = catalog.date_for(file_id)
    assert (decision.source, decision.chosen) == (DATE_SOURCE_OWNER, "2025-04-12T12:00:00+00:00")
    assert catalog.correction(catalog.date_history_for(file_id)[0].correction_id).how == "accepted:icloud_asset_date:asset_date"
    assert Path(catalog.copy_by_id(file_id).path) == Path(copy.path), "same month: the file stays"
    assert len(catalog.placements_for_file(file_id)) == 1 and sink.items() == []
    assert [e["how"] for e in sink.of("review.corrected")] == ["accepted:icloud_asset_date:asset_date"]
    assert "already under that folder" in out
    # Undo of a correction that moved nothing moves nothing either.
    review(config, catalog, "undo", file_id)
    assert catalog.date_for(file_id).source == "exif" and len(catalog.placements_for_file(file_id)) == 1


def test_corrections_refuse_what_they_cannot_act_on(config, catalog) -> None:
    copy = placed_pair(config, catalog)
    file_id = copy.id
    with pytest.raises(ConfigError, match="no candidate 'filename'"):
        review(config, catalog, "accept", file_id, "filename")
    with pytest.raises(ConfigError, match="could not read 'soon'"):
        review(config, catalog, "set", file_id, "soon")
    with pytest.raises(ConfigError, match="has no correction to undo"):
        review(config, catalog, "undo", file_id)
    with pytest.raises(ConfigError, match="no file with id 999"):
        review(config, catalog, "undo", 999)
    with pytest.raises(ConfigError, match="no file with id 999"):
        review(config, catalog, "set", 999, NEW_DATE)
    # A staged file that is not held is still refused the way slice 5 refused it.
    stage(config, catalog, {"Z": high_heic()}, account="secondary")
    staged = copies(catalog, "secondary")[("Z", "original")]
    with pytest.raises(ConfigError, match="not held for review"):
        review(config, catalog, "set", staged.id, NEW_DATE)
    assert catalog.date_for(file_id).source == "exif" and catalog.date_history_for(file_id) == []
    assert len(library_files(config)) == 2


# ----------------------------------------------------------------------
# Interruption: the slice 5 harness over the correction's move
# ----------------------------------------------------------------------


def interrupt_correction(monkeypatch: pytest.MonkeyPatch, step: str) -> None:
    if step == "before_journal":
        real = place_module._journal
        fired = {"done": False}

        def dying(*args, **kwargs):
            if not fired["done"]:
                fired["done"] = True
                raise KeyboardInterrupt
            return real(*args, **kwargs)

        monkeypatch.setattr(place_module, "_journal", dying)
        return
    interrupt_after(monkeypatch, step)


@pytest.mark.parametrize("step", ["before_journal", *STEP_NAMES])
def test_a_correction_interrupted_at_any_step_loses_nothing_and_the_next_run_finishes_it(
    config, catalog, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    copy = placed_pair(config, catalog)
    file_id = copy.id
    source = Path(copy.path)
    dest = config.library_root / "2023" / "01" / source.name

    interrupt_correction(monkeypatch, step)
    with pytest.raises(KeyboardInterrupt):
        review(config, catalog, "set", file_id, NEW_DATE)

    # After the crash: the decision is the owner's (written first, in one
    # transaction), the bytes are intact somewhere the catalog or the
    # journal names, and the catalog names an intact copy.
    row = catalog.copy_by_id(file_id)
    decision = catalog.date_for(file_id)
    assert (decision.source, decision.chosen) == (DATE_SOURCE_OWNER, NEW_ISO)
    assert len(catalog.date_history_for(file_id)) == 1
    journal = catalog.placements_for_file(file_id)
    assert len(journal) == (1 if step == "before_journal" else 2)
    partial = Path(str(dest) + ".partial")
    assert intact(Path(row.path), row.sha256) and Path(row.path) in (source, dest)
    assert any(intact(p, row.sha256) for p in (source, dest, partial))
    if step in ("before_journal", "journal", "copy", "install", "mark_copied"):
        assert row.path == source.as_posix()
    else:
        assert row.path == dest.as_posix()
    if step in ("delete", "mark_done"):
        assert not source.exists()

    # The next run, a place pass, recovers exactly as it does its own moves,
    # then puts the corrected file under its decision's folder.
    monkeypatch.undo()
    report, sink, _ = place(config, catalog)
    assert report.status is RunStatus.OK, sink.events
    assert not source.exists() and not partial.exists()
    assert dest.is_file() and dest.read_bytes() == high_heic()
    assert catalog.copy_by_id(file_id).path == dest.as_posix()
    assert len(library_files(config)) == 2 and staging_files(config) == []
    states = [j.state for j in catalog.placements_for_file(file_id)]
    assert states[-1] == "done" and states.count("done") == 2 and catalog.open_placements("primary") == []
    assert catalog.placements_for_file(file_id)[-1].reason == PLACED_CORRECTED
    assert catalog.placement_totals("primary") == PlacementTotals(2, 0, 0)
    if step == "before_journal":
        assert (report.recovered, report.rolled_back, report.corrected) == (0, 0, 1)
    elif step in ("journal", "copy"):
        # Nothing verified at dest: rolled back, then moved afresh by the run.
        assert (report.recovered, report.rolled_back, report.corrected) == (0, 1, 1)
    elif step == "mark_done":
        assert (report.recovered, report.rolled_back, report.corrected) == (0, 0, 0)
    else:
        assert (report.recovered, report.rolled_back, report.corrected) == (1, 0, 0)
    assert report.candidates == 0 and report.placed == 0
    recovered = sink.of("place.recovered")
    assert [r["file_id"] for r in recovered] == ([] if step in ("before_journal", "mark_done") else [file_id])

    # Another run: nothing. And the correction is still reversible.
    report, _, _ = place(config, catalog)
    assert (report.candidates, report.recovered, report.corrected) == (0, 0, 0)
    review(config, catalog, "undo", file_id)
    assert Path(catalog.copy_by_id(file_id).path) == source and source.read_bytes() == high_heic()
    assert catalog.date_for(file_id).chosen == ORIGINAL_ISO and len(library_files(config)) == 2


@pytest.mark.parametrize("step", ["before_journal", *STEP_NAMES])
def test_an_undo_interrupted_at_any_step_is_finished_by_the_next_run(
    config, catalog, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    copy = placed_pair(config, catalog)
    file_id = copy.id
    original = Path(copy.path)
    review(config, catalog, "set", file_id, NEW_DATE)
    moved = Path(catalog.copy_by_id(file_id).path)

    interrupt_correction(monkeypatch, step)
    with pytest.raises(KeyboardInterrupt):
        review(config, catalog, "undo", file_id)
    row = catalog.copy_by_id(file_id)
    assert catalog.date_for(file_id).chosen == ORIGINAL_ISO and len(catalog.date_history_for(file_id)) == 2
    assert intact(Path(row.path), row.sha256) and Path(row.path) in (original, moved)

    # This time the next run is another correction command, which recovers
    # first exactly as a place pass would, then does its own work.
    monkeypatch.undo()
    status, sink, _ = review(config, catalog, "set", file_id, "2022-07-04")
    assert status is RunStatus.OK
    final = config.library_root / "2022" / "07" / original.name
    assert Path(catalog.copy_by_id(file_id).path) == final and final.read_bytes() == high_heic()
    assert not original.exists() and not moved.exists() and not Path(str(original) + ".partial").exists()
    assert len(library_files(config)) == 2 and staging_files(config) == []
    assert catalog.open_placements("primary") == []
    assert catalog.date_for(file_id).chosen == "2022-07-04T00:00:00"
    assert len(catalog.date_history_for(file_id)) == 3
    reasons = [j.reason for j in catalog.placements_for_file(file_id) if j.state == "done"]
    assert reasons[0] == "high" and reasons[-1] == PLACED_CORRECTED and PLACED_UNDONE in reasons


def test_a_copy_that_fails_during_a_correction_leaves_the_file_where_it_was_with_the_decision_corrected(
    config, catalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy = placed_pair(config, catalog)
    file_id = copy.id

    def explode(dest, sha256):
        raise place_module.CopyFailed("disk full, simulated")

    monkeypatch.setattr(place_module, "_install", explode)
    status, sink, out = review(config, catalog, "set", file_id, NEW_DATE)
    assert status is RunStatus.INCOMPLETE
    assert Path(catalog.copy_by_id(file_id).path) == Path(copy.path) and Path(copy.path).read_bytes() == high_heic()
    assert catalog.date_for(file_id).chosen == NEW_ISO
    [item] = sink.items("failed")
    assert item["reason"] == "copy_failed" and "disk full" in item["message"]
    assert catalog.placements_for_file(file_id)[-1].state == "rolled_back"
    assert "move did not finish" in out and len(library_files(config)) == 2
    monkeypatch.undo()
    report, _, _ = place(config, catalog)
    assert report.corrected == 1 and Path(catalog.copy_by_id(file_id).path).parent == config.library_root / "2023" / "01"


# ----------------------------------------------------------------------
# What moves together
# ----------------------------------------------------------------------


def test_a_live_photo_pair_moves_together_whichever_half_is_corrected(config, catalog) -> None:
    still = high_heic("CID-12")
    video = mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-12")
    stage(config, catalog, {"A": still}, live={"A": video})
    dates(config, catalog)
    place(config, catalog)
    still_id = copies(catalog)[("A", "original")].id
    video_id = copies(catalog)[("A", "complement")].id
    h8 = calculate_hash_bytes(still)[:8]

    status, sink, _ = review(config, catalog, "set", still_id, NEW_DATE)
    assert status is RunStatus.OK
    folder = config.library_root / "2023" / "01"
    assert library_files(config) == sorted([folder / f"IMG_A-{h8}.heic", folder / f"IMG_A-{h8}.mov"])
    for file_id in (still_id, video_id):
        decision = catalog.date_for(file_id)
        assert (decision.source, decision.chosen) == (DATE_SOURCE_OWNER, NEW_ISO)
        assert catalog.placements_for_file(file_id)[-1].reason == PLACED_CORRECTED
    assert catalog.date_for(video_id).paired_with == still_id
    [corrected] = sink.of("review.corrected")
    assert corrected["also_file_ids"] == [video_id]
    assert sorted(item["file_id"] for item in sink.items()) == sorted([still_id, video_id])
    assert catalog.correction(catalog.date_history_for(still_id)[0].correction_id).member_ids == (still_id, video_id)

    # Undo from the video's side: both back.
    status, sink, _ = review(config, catalog, "undo", video_id)
    assert status is RunStatus.OK
    folder = config.library_root / "2025" / "04"
    assert library_files(config) == sorted([folder / f"IMG_A-{h8}.heic", folder / f"IMG_A-{h8}.mov"])
    assert catalog.date_for(still_id).source == "exif" and catalog.date_for(video_id).source == "exif"
    [undone] = sink.of("review.undone")
    assert undone["also_file_ids"] == [still_id]

    # Correct from the video's side: both move.
    review(config, catalog, "set", video_id, "2022-07-04")
    folder = config.library_root / "2022" / "07"
    assert library_files(config) == sorted([folder / f"IMG_A-{h8}.heic", folder / f"IMG_A-{h8}.mov"])
    assert catalog.date_for(still_id).chosen == "2022-07-04T00:00:00"
    assert catalog.inventory_entry("primary", "A") is not None


def test_library_copies_of_the_same_bytes_and_variant_group_members_sharing_the_decision_move_together(config, catalog) -> None:
    same = high_heic()
    agreeing = jpeg_bytes(tiff_bytes(datetime_original=AGREEING_EXIF))
    other_day = jpeg_bytes(tiff_bytes(datetime_original="2025:04:20 07:00:00"))
    stage(
        config, catalog, {"A": same, "V": agreeing, "W": other_day},
        filenames={"V": "IMG_V.JPG", "W": "IMG_W.JPG"}, asset_dates={"W": datetime(2025, 4, 20, 12, tzinfo=UTC)},
    )
    stage(config, catalog, {"A2": same}, account="secondary")
    dates(config, catalog)
    dates(config, catalog, account="secondary")
    place(config, catalog)
    place(config, catalog, account="secondary")
    a = copies(catalog)[("A", "original")]
    v = copies(catalog)[("V", "original")]
    w = copies(catalog)[("W", "original")]
    a2 = copies(catalog, "secondary")[("A2", "original")]
    assert len(library_files(config)) == 4
    # V and W are variants of A (one picture at another size, says the pass).
    members = [
        VariantMemberRow(sha256=a.sha256, group_id=0, file_id=a.id, distance=0, width=4000, height=3000, format="HEIF", byte_size=10),
        VariantMemberRow(sha256=v.sha256, group_id=0, file_id=v.id, distance=3, width=800, height=600, format="JPEG", byte_size=5),
        VariantMemberRow(sha256=w.sha256, group_id=0, file_id=w.id, distance=4, width=800, height=600, format="JPEG", byte_size=5),
    ]
    catalog.replace_variant_groups(dissolved=[], groups=[(None, a.sha256, a.id, 6, members)], settled=[a.id, v.id, w.id])

    covered = correction_members(catalog, a, catalog.date_for(a.id), tolerance=config.dates.tolerance, zone=None)
    assert [member.id for member, _row in covered] == [a.id, a2.id, v.id], "the same bytes and the agreeing variant, not the other day's"

    status, sink, _ = review(config, catalog, "set", a.id, NEW_DATE)
    assert status is RunStatus.OK
    for file_id in (a.id, a2.id, v.id):
        assert Path(catalog.copy_by_id(file_id).path).parent == config.library_root / "2023" / "01"
        assert catalog.date_for(file_id).source == DATE_SOURCE_OWNER
    assert Path(catalog.copy_by_id(w.id).path).parent == config.library_root / "2025" / "04"
    assert catalog.date_for(w.id).source == "exif"
    assert len(library_files(config)) == 4 and staging_files(config) == [] and staging_files(config, "secondary") == []
    [corrected] = sink.of("review.corrected")
    assert corrected["also_file_ids"] == [a2.id, v.id]
    assert catalog.corrected_count() == 3 and catalog.corrected_count("secondary") == 1

    # Undo from the variant's side restores all three.
    review(config, catalog, "undo", v.id)
    for file_id in (a.id, a2.id, v.id):
        assert Path(catalog.copy_by_id(file_id).path).parent == config.library_root / "2025" / "04"
        assert catalog.date_for(file_id).source == "exif"
    assert catalog.corrected_count() == 0 and len(library_files(config)) == 4


def placed_pair_with_variant(config, catalog):
    """A Live Photo (HEIC A, MOV half B) and an agreeing JPEG variant V, placed under 2025/04. Returns (a, b, v, group id)."""
    still = high_heic("CID-12")
    video = mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-12")
    agreeing = jpeg_bytes(tiff_bytes(datetime_original=AGREEING_EXIF))
    stage(config, catalog, {"A": still, "V": agreeing}, live={"A": video}, filenames={"V": "IMG_V.JPG"})
    dates(config, catalog)
    place(config, catalog)
    a = copies(catalog)[("A", "original")]
    b = copies(catalog)[("A", "complement")]
    v = copies(catalog)[("V", "original")]
    members = [
        VariantMemberRow(sha256=a.sha256, group_id=0, file_id=a.id, distance=0, width=4000, height=3000, format="HEIF", byte_size=10),
        VariantMemberRow(sha256=v.sha256, group_id=0, file_id=v.id, distance=3, width=800, height=600, format="JPEG", byte_size=5),
    ]
    [group_id] = catalog.replace_variant_groups(dissolved=[], groups=[(None, a.sha256, a.id, 6, members)], settled=[a.id, v.id])
    assert len(library_files(config)) == 3
    return a, b, v, group_id


def folders(config, catalog, *file_ids: int) -> list[Path]:
    return [Path(catalog.copy_by_id(file_id).path).parent.relative_to(config.library_root) for file_id in file_ids]


def test_correcting_the_video_half_covers_the_stills_variant_group_too(config, catalog) -> None:
    a, b, v, _group_id = placed_pair_with_variant(config, catalog)
    # Named from the video half: the still comes along as its pair, and the
    # still's agreeing variant through the still, not the video's own bytes.
    covered = correction_members(catalog, b, catalog.date_for(b.id), tolerance=config.dates.tolerance, zone=None)
    assert sorted(member.id for member, _row in covered) == sorted([a.id, b.id, v.id])

    status, sink, _ = review(config, catalog, "set", b.id, NEW_DATE)
    assert status is RunStatus.OK
    assert folders(config, catalog, a.id, b.id, v.id) == [Path("2023/01")] * 3
    assert all(catalog.date_for(file_id).chosen == NEW_ISO for file_id in (a.id, b.id, v.id))
    [corrected] = sink.of("review.corrected")
    assert sorted(corrected["also_file_ids"]) == sorted([a.id, v.id])
    assert len(library_files(config)) == 3 and staging_files(config) == []

    # Undo from the variant's side brings all three back.
    review(config, catalog, "undo", v.id)
    assert folders(config, catalog, a.id, b.id, v.id) == [Path("2025/04")] * 3
    assert catalog.corrected_count() == 0

    # And named from the still, the same three.
    review(config, catalog, "set", a.id, "2022-07-04")
    assert folders(config, catalog, a.id, b.id, v.id) == [Path("2022/07")] * 3
    assert len(library_files(config)) == 3


def test_a_group_correction_undone_for_some_members_stays_undoable_for_the_rest(config, catalog) -> None:
    a, b, v, group_id = placed_pair_with_variant(config, catalog)
    # First correction covers all three; a second, from the video half,
    # covers the pair only (V has been left alone by then).
    review(config, catalog, "set", a.id, NEW_DATE)
    first = catalog.active_correction_for(catalog.copy_by_id(v.id))
    assert sorted(first.member_ids) == sorted([a.id, b.id, v.id])
    catalog.replace_variant_groups(dissolved=[group_id], groups=[], settled=[a.id, v.id])
    review(config, catalog, "set", b.id, "2022-07-04")
    second = catalog.active_correction_for(catalog.copy_by_id(a.id))
    assert second.id != first.id and sorted(second.member_ids) == sorted([a.id, b.id])
    assert folders(config, catalog, a.id, b.id, v.id) == [Path("2022/07"), Path("2022/07"), Path("2023/01")]

    # Undo on V restores V alone: the pair is under the newer correction.
    _status, sink, _ = review(config, catalog, "undo", v.id)
    [undone] = sink.of("review.undone")
    assert undone["also_file_ids"] == [] and sorted(undone["skipped_file_ids"]) == sorted([a.id, b.id])
    assert catalog.date_for(v.id).source == "exif" and folders(config, catalog, v.id) == [Path("2025/04")]
    # The first correction is not spent: A and B still carry it under the second.
    assert catalog.correction(first.id).active
    assert catalog.active_correction_for(catalog.copy_by_id(v.id)) is None

    # Undo on B puts the first correction back in effect for the pair,
    # and the pair can still be undone from either half.
    review(config, catalog, "undo", b.id)
    assert all(catalog.date_for(file_id).chosen == NEW_ISO for file_id in (a.id, b.id))
    assert folders(config, catalog, a.id, b.id) == [Path("2023/01")] * 2
    assert catalog.active_correction_for(catalog.copy_by_id(a.id)).id == first.id
    assert catalog.active_correction_for(catalog.copy_by_id(b.id)).id == first.id
    facts = build_inspector(config, catalog, a.id)
    assert facts.corrected and facts.correction_id == first.id and facts.correction_item is not None
    status, sink, _ = review(config, catalog, "undo", a.id)
    assert status is RunStatus.OK
    [undone] = sink.of("review.undone")
    assert undone["also_file_ids"] == [b.id] and undone["skipped_file_ids"] == [v.id]
    assert all(catalog.date_for(file_id).source == "exif" for file_id in (a.id, b.id, v.id))
    assert folders(config, catalog, a.id, b.id, v.id) == [Path("2025/04")] * 3
    # Now every member is back to its original decision and the correction is spent.
    assert not catalog.correction(first.id).active and not catalog.correction(second.id).active
    assert catalog.corrected_count() == 0 and len(library_files(config)) == 3
    # The chain for A shows the whole story: two corrections, two undos.
    assert [row.superseded_by for row in catalog.date_history_for(a.id)] == ["correction", "correction", "undo", "undo"]


def test_a_member_corrected_again_on_its_own_is_left_alone_by_the_groups_undo(config, catalog) -> None:
    same = high_heic()
    stage(config, catalog, {"A": same})
    stage(config, catalog, {"A2": same}, account="secondary")
    dates(config, catalog)
    dates(config, catalog, account="secondary")
    place(config, catalog)
    place(config, catalog, account="secondary")
    a = copies(catalog)[("A", "original")]
    a2 = copies(catalog, "secondary")[("A2", "original")]
    review(config, catalog, "set", a.id, NEW_DATE)
    assert catalog.date_for(a2.id).chosen == NEW_ISO
    # The owner then corrects the secondary copy on its own (its correction
    # covers A too, since they still share the decision).
    review(config, catalog, "set", a2.id, "2022-07-04")
    assert catalog.date_for(a.id).chosen == "2022-07-04T00:00:00"
    # Undo on A undoes the second correction for both; undo again, the first.
    review(config, catalog, "undo", a.id)
    assert catalog.date_for(a.id).chosen == NEW_ISO and catalog.date_for(a2.id).chosen == NEW_ISO
    _status, sink, out = review(config, catalog, "undo", a2.id)
    assert catalog.date_for(a.id).source == "exif" and catalog.date_for(a2.id).source == "exif"
    assert sink.of("review.undone")[0]["skipped_file_ids"] == []
    assert len(library_files(config)) == 2
    for file_id in (a.id, a2.id):
        assert Path(catalog.copy_by_id(file_id).path).parent == config.library_root / "2025" / "04"


# ----------------------------------------------------------------------
# The owner wins
# ----------------------------------------------------------------------


def test_a_later_dates_pass_never_overrides_the_owners_correction(config, catalog) -> None:
    still = high_heic("CID-13")
    stage(config, catalog, {"A": still})
    dates(config, catalog)
    place(config, catalog)
    still_id = copies(catalog)[("A", "original")].id
    review(config, catalog, "set", still_id, NEW_DATE)
    owner = catalog.date_for(still_id)

    # A direct write of a reader's decision for the same bytes changes nothing.
    catalog.record_dates([DateRow(file_id=still_id, sha256=owner.sha256, confidence="high", chosen=ORIGINAL_ISO, source="exif", candidates_json="[]")])
    assert catalog.date_for(still_id) == owner

    # A dates pass with nothing undecided writes nothing.
    report = run_dates(config, account_name="primary", sink=RecordingSink(), catalog=catalog, stream=io.StringIO())
    assert report.undecided == 0 and catalog.date_for(still_id) == owner

    # The video half arrives later: the pairing would re-decide the still
    # from its bytes. The owner's decision stands, and the video takes it.
    video = mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-13")
    stage(config, catalog, {"B": video}, filenames={"B": "IMG_A.MOV"})
    sink = RecordingSink()
    report = run_dates(config, account_name="primary", sink=sink, catalog=catalog, stream=io.StringIO())
    assert report.status is RunStatus.OK and report.decided == 1
    assert catalog.date_for(still_id) == owner
    video_id = copies(catalog)[("B", "original")].id
    paired = catalog.date_for(video_id)
    assert (paired.source, paired.confidence, paired.chosen, paired.paired_with) == (DATE_SOURCE_OWNER, "high", NEW_ISO, still_id)
    [item] = [f for f in sink.of("dates.item") if f["file_id"] == video_id]
    assert item["source"] == DATE_SOURCE_OWNER and item["paired_with"] == still_id
    assert [f["file_id"] for f in sink.of("dates.item")] == [video_id], "the still was not judged again"

    # And the video goes beside the still, under the corrected month.
    report, sink, _ = place(config, catalog)
    assert report.placed == 1
    h8 = calculate_hash_bytes(still)[:8]
    folder = config.library_root / "2023" / "01"
    assert library_files(config) == sorted([folder / f"IMG_A-{h8}.heic", folder / f"IMG_A-{h8}.mov"])


# ----------------------------------------------------------------------
# The CLI
# ----------------------------------------------------------------------


def test_review_set_and_undo_through_main_on_a_placed_file_write_the_audit_log(tmp_path: Path) -> None:
    config_path = write_config(tmp_path)
    config = load_config(config_path)
    with Catalog(config.catalog_path) as catalog:
        copy = placed_pair(config, catalog)
        file_id = copy.id
    original = Path(copy.path)

    stream = io.StringIO()
    assert main(["--config", str(config_path), "review", "set", str(file_id), NEW_DATE], stream=stream) == 0, stream.getvalue()
    assert f"file {file_id} corrected to {NEW_ISO}; moved to" in stream.getvalue()
    moved = config.library_root / "2023" / "01" / original.name
    assert moved.is_file() and not original.exists()

    stream = io.StringIO()
    assert main(["--config", str(config_path), "review", "undo", str(file_id)], stream=stream) == 0, stream.getvalue()
    assert f"file {file_id} restored to {ORIGINAL_ISO}; moved to {original.as_posix()}" in stream.getvalue()
    assert original.is_file() and not moved.exists()

    stream = io.StringIO()
    assert main(["--config", str(config_path), "review", "undo", str(file_id)], stream=stream) == 1
    assert "has no correction to undo" in stream.getvalue()

    stream = io.StringIO()
    assert main(["--config", str(config_path), "review", "accept", str(file_id), "exif"], stream=stream) == 0, stream.getvalue()
    with Catalog(config.catalog_path) as catalog:
        assert catalog.date_for(file_id).source == DATE_SOURCE_OWNER
        assert len(catalog.date_history_for(file_id)) == 3

    records = [json.loads(line) for line in (config.audit_log_dir / "photoflow.jsonl").read_text(encoding="utf-8").splitlines()]
    events = [r["event"] for r in records if r.get("file_id") == file_id and r["event"].startswith(("review.", "place.item"))]
    assert events[-5:] == ["review.corrected", "place.item", "review.undone", "place.item", "review.corrected"]
    moves = [r for r in records if r["event"] == "place.item" and r.get("file_id") == file_id]
    assert [m["reason"] for m in moves] == [PLACED_CORRECTED, PLACED_UNDONE], "the first placement went to a test sink"


# ----------------------------------------------------------------------
# Peer review of the first commit: where "back" is when the restored
# decision has no date, and a half arriving after the correction
# ----------------------------------------------------------------------


def test_undo_moves_a_file_placed_by_a_review_answer_back_to_the_answers_month(config, catalog) -> None:
    # A conflict HEIC: placed under the owner's review answer, its decision
    # still `conflict` with no date. Correcting and undoing it must bring it
    # back under the answer's month, not leave it under the correction's.
    conflict = heic_bytes(tiff_bytes(datetime_original="2023:01:05 10:00:00"))
    stage(config, catalog, {"C": conflict})
    dates(config, catalog)
    place(config, catalog)
    file_id = copies(catalog)[("C", "original")].id
    review(config, catalog, "set", file_id, "2023-01-05")
    place(config, catalog)
    original = Path(catalog.copy_by_id(file_id).path)
    assert original.parent == config.library_root / "2023" / "01" and catalog.date_for(file_id).chosen is None

    review(config, catalog, "set", file_id, "2024-01-01")
    assert Path(catalog.copy_by_id(file_id).path).parent == config.library_root / "2024" / "01"
    status, sink, out = review(config, catalog, "undo", file_id)
    assert status is RunStatus.OK
    assert Path(catalog.copy_by_id(file_id).path) == original and original.read_bytes() == conflict
    assert catalog.date_for(file_id).confidence == "conflict" and catalog.date_for(file_id).chosen is None
    [item] = sink.items()
    assert (item["reason"], item["year"], item["month"]) == (PLACED_UNDONE, "2023", "01")
    assert len(library_files(config)) == 1 and catalog.open_placements("primary") == []
    report, _, _ = place(config, catalog)
    assert (report.candidates, report.corrected) == (0, 0)


def test_a_pair_placed_in_conflict_beside_its_still_comes_back_together(config, catalog) -> None:
    # The still is placed; its video arrives in conflict and goes beside it
    # (`paired_still`); the dates pass left both halves `conflict` with no
    # date. Correcting the still moves both; undo brings both back to the
    # still's original month, never to the halves' own (absent) dates.
    still = high_heic("CID-21")
    stage(config, catalog, {"A": still})
    dates(config, catalog)
    place(config, catalog)
    video = mov_bytes(creationdate="2019-04-12T06:59:58-0500", content_identifier="CID-21")
    stage(config, catalog, {"B": video}, filenames={"B": "IMG_A.MOV"})
    dates(config, catalog)
    place(config, catalog)
    still_id = copies(catalog)[("A", "original")].id
    video_id = copies(catalog)[("B", "original")].id
    assert catalog.date_for(still_id).confidence == "conflict" and catalog.date_for(video_id).chosen is None
    h8 = calculate_hash_bytes(still)[:8]
    folder = config.library_root / "2025" / "04"
    assert library_files(config) == sorted([folder / f"IMG_A-{h8}.heic", folder / f"IMG_A-{h8}.mov"])

    review(config, catalog, "set", still_id, NEW_DATE)
    folder = config.library_root / "2023" / "01"
    assert library_files(config) == sorted([folder / f"IMG_A-{h8}.heic", folder / f"IMG_A-{h8}.mov"])
    review(config, catalog, "undo", video_id)
    folder = config.library_root / "2025" / "04"
    assert library_files(config) == sorted([folder / f"IMG_A-{h8}.heic", folder / f"IMG_A-{h8}.mov"])
    assert catalog.date_for(still_id).confidence == "conflict" and catalog.date_for(video_id).paired_with == still_id
    assert catalog.corrected_count() == 0


def test_a_video_half_arriving_after_the_still_was_corrected_joins_the_correction_and_its_undo(config, catalog) -> None:
    still = high_heic("CID-22")
    stage(config, catalog, {"A": still})
    dates(config, catalog)
    place(config, catalog)
    still_id = copies(catalog)[("A", "original")].id
    review(config, catalog, "set", still_id, NEW_DATE)
    correction = catalog.active_correction_for(catalog.copy_by_id(still_id))

    video = mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-22")
    stage(config, catalog, {"B": video}, filenames={"B": "IMG_A.MOV"})
    report = run_dates(config, account_name="primary", sink=RecordingSink(), catalog=catalog, stream=io.StringIO())
    assert report.decided == 1 and report.paired == 1
    video_id = copies(catalog)[("B", "original")].id
    assert catalog.date_for(video_id).source == DATE_SOURCE_OWNER and catalog.date_for(video_id).chosen == NEW_ISO
    # The half joined the still's correction, its own decision in the chain.
    assert catalog.correction(correction.id).member_ids == (still_id, video_id)
    [own] = catalog.date_history_for(video_id)
    assert (own.source, own.chosen, own.correction_id, own.superseded_by) == ("quicktime", "2025-04-12T06:59:58-05:00", correction.id, "correction")
    assert catalog.active_correction_for(catalog.copy_by_id(video_id)).id == correction.id
    place(config, catalog)
    h8 = calculate_hash_bytes(still)[:8]
    folder = config.library_root / "2023" / "01"
    assert library_files(config) == sorted([folder / f"IMG_A-{h8}.heic", folder / f"IMG_A-{h8}.mov"])

    # Undo from either half restores both and moves both back beside each other.
    status, sink, _ = review(config, catalog, "undo", still_id)
    assert status is RunStatus.OK
    folder = config.library_root / "2025" / "04"
    assert library_files(config) == sorted([folder / f"IMG_A-{h8}.heic", folder / f"IMG_A-{h8}.mov"])
    assert catalog.date_for(still_id).source == "exif"
    restored = catalog.date_for(video_id)
    assert (restored.source, restored.chosen, restored.paired_with) == ("quicktime", "2025-04-12T06:59:58-05:00", still_id)
    assert sink.of("review.undone")[0]["also_file_ids"] == [video_id]
    assert catalog.corrected_count() == 0 and catalog.open_placements("primary") == []
    with pytest.raises(ConfigError, match="has no correction to undo"):
        review(config, catalog, "undo", video_id)
