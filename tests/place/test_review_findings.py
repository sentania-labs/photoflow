"""What the pre-PR review found, kept as tests: each of these went wrong once.

Removed stays removed, Put back always has a way back, and the Duplicates
view never offers a group it cannot act on or reaches past the copies the
owner approved. Synthetic files only.
"""

from __future__ import annotations

import io
from pathlib import Path

from photoflow import place as place_mod
from photoflow.batch import ACTION_CONSOLIDATE, CONSOLIDATE_EXACT, BatchRequest, run_batch
from photoflow.browser import build_browser, flatten_cells
from photoflow.catalog import VariantMemberRow
from photoflow.duplicates import HOW_KEEP_ALL, HOW_NOT_SAME, KIND_EXACT, KIND_LOOKALIKE, build_duplicates, dismiss
from photoflow.exit_codes import RunStatus
from photoflow.remove import delete_forever, remove_files, restore_files
from synthetic_media import jpeg_bytes
from test_consolidate import consolidate, duplicate_pair, high_heic
from test_place import (  # noqa: F401  (the fixtures `config` and `catalog` ride along)
    RecordingSink,
    catalog,
    config,
    copies,
    dates,
    place,
    stage,
)


def lookalike_setup(config, catalog):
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
    return keeper, small_one, small_two, group_id


def test_the_bulk_approval_of_exact_copies_never_reaches_into_a_look_alike_group(config, catalog):
    keeper, small_one, small_two, group_id = lookalike_setup(config, catalog)
    items = flatten_cells(build_browser(config, catalog).items)
    view = build_duplicates(items)
    [look] = view.lookalike
    # Owner: "Not the same photo" on the look-alike group.
    dismiss(catalog, RecordingSink(), kind=KIND_LOOKALIKE, file_ids=[m.file_id for m in look.members], how=HOW_NOT_SAME, who="t")
    view = build_duplicates(flatten_cells(build_browser(config, catalog).items))
    assert view.lookalike == ()
    [exact] = view.ready_exact
    assert {m.file_id for m in exact.members} == {small_one.id, small_two.id}
    # The one approval for every exact copy, as the GUI submits it.
    run_batch(config, BatchRequest(ACTION_CONSOLIDATE, (exact.keeper_id,), CONSOLIDATE_EXACT), catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    one = catalog.copy_by_id(small_one.id)
    two = catalog.copy_by_id(small_two.id)
    big = catalog.copy_by_id(keeper.id)
    # Expected: one copy of the small picture stays.
    assert catalog.is_placed(big), "the look-alike the owner kept apart is untouched"
    assert [catalog.is_placed(one), catalog.is_placed(two)].count(True) == 1, "exactly one copy of the small picture stays"


def test_keep_all_sticks_when_another_source_holds_a_waiting_copy(config, catalog):
    first, second = duplicate_pair(config, catalog)
    # A third copy of the same bytes, staged and marked a duplicate (what the
    # placement pass does for a cross-source copy).
    stage(config, catalog, {"Z": Path(first.path).read_bytes()}, account="secondary")
    third = copies(catalog, "secondary")[("Z", "original")]
    catalog.mark_duplicate(third.id, sha256=third.sha256, duplicate_of=first.id, library_path=first.path)
    view = build_duplicates(flatten_cells(build_browser(config, catalog).items))
    [group] = view.exact
    assert {m.file_id for m in group.members} == {first.id, second.id}
    dismiss(catalog, RecordingSink(), kind=KIND_EXACT, file_ids=[m.file_id for m in group.members], how=HOW_KEEP_ALL, who="t")
    after = build_duplicates(flatten_cells(build_browser(config, catalog).items))
    assert after.exact == (), f"Keep all did not stick: {[(g.signature) for g in after.exact]}"


def test_a_waiting_copy_of_a_picture_consolidated_away_is_not_filed_afterwards(config, catalog):
    keeper, small_one, small_two, group_id = lookalike_setup(config, catalog)
    # Make the secondary copy a *waiting* copy instead of a placed one is hard;
    # stage a fresh secondary copy of the small bytes and mark it a duplicate
    # of small_one, as the placement pass does for a local-source pair.
    stage(config, catalog, {"S": Path(small_one.path).read_bytes()}, filenames={"S": "IMG_S.JPG"}, account="secondary")
    dates(config, catalog, account="secondary")
    waiting = copies(catalog, "secondary")[("S", "original")]
    catalog.mark_duplicate(waiting.id, sha256=waiting.sha256, duplicate_of=small_one.id, library_path=small_one.path)
    status, _, _ = consolidate(config, catalog, f"v{group_id}", keeper.id)
    assert status is RunStatus.OK
    assert catalog.is_set_aside(catalog.copy_by_id(small_one.id))
    report, _sink, _ = place(config, catalog, account="secondary")
    assert report.released == 0
    w = catalog.copy_by_id(waiting.id)
    assert not catalog.is_placed(w), "the picture the owner consolidated away is back in the library"


def test_deleting_one_extra_copy_for_good_still_lets_the_others_be_put_back(config, catalog):
    data = high_heic()
    stage(config, catalog, {"A": data})
    stage(config, catalog, {"A": data, "B": data}, account="secondary")
    dates(config, catalog)
    dates(config, catalog, account="secondary")
    place(config, catalog)
    place(config, catalog, account="secondary")
    first = copies(catalog)[("A", "original")]
    s_a = copies(catalog, "secondary")[("A", "original")]
    s_b = copies(catalog, "secondary")[("B", "original")]
    assert all(catalog.is_placed(c) for c in (first, s_a, s_b))
    status, _, _ = consolidate(config, catalog, f"d{first.sha256[:12]}", first.id)
    assert status is RunStatus.OK
    sink = RecordingSink()
    d = delete_forever(config, file_ids=[s_a.id], catalog=catalog, sink=sink, stream=io.StringIO())
    assert d.deleted == [s_a.id]
    r = restore_files(config, file_ids=[s_b.id], catalog=catalog, sink=sink, stream=io.StringIO())
    assert r.restored == [s_b.id], f"the remaining copy cannot be put back: {r.refused}"


def test_a_removal_whose_original_could_not_be_deleted_yet_is_still_a_removal_with_a_way_back(config, catalog, monkeypatch):
    stage(config, catalog, {"A": high_heic()})
    dates(config, catalog)
    place(config, catalog)
    a = copies(catalog)[("A", "original")]
    real = place_mod._delete_source
    calls = {"n": 0}

    def flaky(source, sha256, dest):
        calls["n"] += 1
        if calls["n"] == 1:
            raise place_mod.DeleteFailed("file in use by another process")
        return real(source, sha256, dest)

    monkeypatch.setattr(place_mod, "_delete_source", flaky)
    rep = remove_files(config, [a.id], catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    assert catalog.owner_removed_copy_of(a.sha256) is not None, "another source's copy of it is held back meanwhile"
    # Next command recovers the open move.
    r = restore_files(config, file_ids=[a.id], catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    now = catalog.copy_by_id(a.id)
    assert rep.removed == [a.id] and rep.failed == []
    assert r.restored == [a.id] and catalog.is_placed(now) and Path(now.path).is_file()


def test_a_copy_that_joins_a_consolidated_group_later_can_be_removed_too(config, catalog):
    first, second = duplicate_pair(config, catalog)
    status, _, _ = consolidate(config, catalog, f"d{first.sha256[:12]}", first.id)
    assert status is RunStatus.OK
    delete_forever(config, file_ids=[second.id], catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    # A new copy of the same bytes arrives and is placed.
    stage(config, catalog, {"N": Path(first.path).read_bytes()}, account="secondary")
    dates(config, catalog, account="secondary")
    place(config, catalog, account="secondary")
    new = copies(catalog, "secondary")[("N", "original")]
    assert catalog.is_placed(catalog.copy_by_id(new.id))
    view = build_duplicates(flatten_cells(build_browser(config, catalog).items))
    [group] = view.ready_exact
    rep = run_batch(config, BatchRequest(ACTION_CONSOLIDATE, (group.keeper_id,), CONSOLIDATE_EXACT), catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    assert catalog.is_set_aside(catalog.copy_by_id(new.id)), "the offered group cannot be acted on"


def test_a_removed_look_alike_does_not_hold_the_rest_of_its_group_up(config, catalog):
    big = high_heic()
    small = jpeg_bytes(None)
    mid = jpeg_bytes(None, extra_segments=b"\xff\xfe\x00\x05mid")
    stage(config, catalog, {"A": big, "B": small, "C": mid}, filenames={"B": "IMG_B.JPG", "C": "IMG_C.JPG"})
    dates(config, catalog)
    place(config, catalog)
    a, b, c = (copies(catalog)[(k, "original")] for k in "ABC")
    assert a.sha256 != b.sha256 != c.sha256
    members = [
        VariantMemberRow(sha256=x.sha256, group_id=0, file_id=x.id, distance=d, width=w, height=h, format=f, byte_size=x.byte_size)
        for x, d, w, h, f in ((a, 0, 4032, 3024, "HEIC"), (b, 3, 1024, 768, "JPEG"), (c, 4, 800, 600, "JPEG"))
    ]
    [gid] = catalog.replace_variant_groups(dissolved=[], groups=[(None, a.sha256, a.id, 6, members)], settled=[])
    remove_files(config, [c.id], catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    view = build_duplicates(flatten_cells(build_browser(config, catalog).items))
    [look] = view.lookalike
    assert {m.file_id for m in look.members} == {a.id, b.id} and not look.blocked
    status, _, _ = consolidate(config, catalog, look.ref, look.keeper_id)
    assert status is RunStatus.OK
    assert catalog.is_set_aside(catalog.copy_by_id(b.id)) and catalog.is_placed(catalog.copy_by_id(a.id))


def test_a_look_alike_deleted_for_good_is_not_filed_again_from_another_source(config, catalog):
    keeper, small_one, small_two, group_id = lookalike_setup(config, catalog)
    stage(config, catalog, {"S": Path(small_one.path).read_bytes()}, filenames={"S": "IMG_S.JPG"}, account="secondary")
    dates(config, catalog, account="secondary")
    waiting = copies(catalog, "secondary")[("S", "original")]
    catalog.mark_duplicate(waiting.id, sha256=waiting.sha256, duplicate_of=small_one.id, library_path=small_one.path)
    status, _, _ = consolidate(config, catalog, f"v{group_id}", keeper.id)
    assert status is RunStatus.OK
    aside = [c.id for c in (catalog.copy_by_id(small_one.id), catalog.copy_by_id(small_two.id)) if catalog.is_set_aside(c)]
    assert small_one.id in aside
    report = delete_forever(config, file_ids=aside, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    assert sorted(report.deleted) == sorted(aside)

    placed, _sink, _ = place(config, catalog, account="secondary")

    assert placed.released == 0
    assert not catalog.is_placed(catalog.copy_by_id(waiting.id)), "the version the owner deleted is back in the library"


def test_bytes_the_kept_copy_also_holds_are_not_called_removed_when_an_exact_extra_is_deleted(config, catalog):
    first, second = duplicate_pair(config, catalog)
    consolidate(config, catalog, f"d{first.sha256[:12]}", first.id)
    delete_forever(config, file_ids=[second.id], catalog=catalog, sink=RecordingSink(), stream=io.StringIO())

    assert catalog.owner_removed_copy_of(first.sha256, exclude_file_id=first.id) is None
