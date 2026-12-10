"""`photoflow.duplicates`: the groups the workspace shows, the bulk approval, and "leave these alone".

Built on real placed files: two accounts holding the same bytes make a set
of exact copies; a variant group recorded in the catalog makes a
look-alike group.
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from photoflow.batch import ACTION_CONSOLIDATE, BatchRequest, run_batch
from photoflow.browser import STATE_DUPLICATE, BrowserFilter, build_browser, flatten_cells
from photoflow.catalog import ALBUM_KIND_USER
from photoflow.duplicates import (
    HOW_KEEP_ALL,
    HOW_NOT_SAME,
    KIND_EXACT,
    KIND_LOOKALIKE,
    apply_dismissals,
    build_duplicates,
    dismiss,
    exact_signature,
    lookalike_signature,
)
from photoflow.remove import removed_view
from test_consolidate import consolidate, duplicate_pair, undo
from test_place import (  # noqa: F401  (the fixtures `config` and `catalog` ride along)
    AGREEING_EXIF,
    RecordingSink,
    catalog,
    config,
    copies,
    dates,
    heic_bytes,
    place,
    stage,
    tiff_bytes,
)


def picture(marker: str) -> bytes:
    return heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF, content_identifier=marker))


def items(config, catalog):
    return flatten_cells(build_browser(config, catalog).items)


def two_exact_groups(config, catalog):
    """Two different photos, each held by both accounts. Returns ((a1, a2), (b1, b2))."""
    for account in ("primary", "secondary"):
        stage(config, catalog, {"A": picture("one"), "B": picture("two")}, account=account)
        dates(config, catalog, account=account)
        place(config, catalog, account=account)
    first, second = copies(catalog), copies(catalog, "secondary")
    return (first[("A", "original")], second[("A", "original")]), (first[("B", "original")], second[("B", "original")])


def test_exact_copies_are_one_group_with_the_oldest_library_copy_suggested(config, catalog) -> None:
    first, second = duplicate_pair(config, catalog)

    view = build_duplicates(build_browser(config, catalog).items)

    assert view.lookalike == () and len(view.exact) == 1
    [group] = view.exact
    assert group.kind == KIND_EXACT and group.ref == f"d{first.sha256}"
    assert [member.file_id for member in group.members] == [first.id, second.id]
    assert group.keeper_id == first.id and group.extra == 1 and not group.blocked
    assert group.reclaim_bytes == second.byte_size
    assert group.signature == exact_signature(first.sha256, [first.id, second.id])
    assert "Identical" in group.reason
    assert ("From", ("primary", "secondary")) in group.differences
    assert view.ready_exact == (group,) and view.exact_extra == 1 and view.exact_bytes == second.byte_size


def test_one_approval_removes_every_extra_exact_copy_and_keeps_one_of_each(config, catalog) -> None:
    (a1, a2), (b1, b2) = two_exact_groups(config, catalog)
    view = build_duplicates(items(config, catalog))
    assert len(view.ready_exact) == 2 and view.exact_extra == 2

    sink = RecordingSink()
    report = run_batch(
        config, BatchRequest(ACTION_CONSOLIDATE, tuple(group.lead_id for group in view.ready_exact), None),
        catalog=catalog, sink=sink, stream=io.StringIO(),
    )

    assert report.ok and report.applied == 2
    for keeper, extra in ((a1, a2), (b1, b2)):
        assert catalog.is_placed(catalog.copy_by_id(keeper.id)) and catalog.is_set_aside(catalog.copy_by_id(extra.id))
    after = build_browser(config, catalog)
    assert build_duplicates(after.items).groups == 0 and after.queue_counts["duplicates"] == 0
    assert after.total == 2 and after.removed == 2
    # The kept copy is no longer marked a duplicate once its twin is in Removed.
    assert build_browser(config, catalog, BrowserFilter(state=STATE_DUPLICATE)).items == ()
    assert {group.kind for group in removed_view(config, catalog).groups} == {"consolidation"}


def test_the_kept_copy_takes_the_albums_of_the_copy_that_leaves(config, catalog) -> None:
    first, second = duplicate_pair(config, catalog)
    album = catalog.create_album("Lake trip", ALBUM_KIND_USER)
    catalog.add_album_member(album.id, second.id)
    sink = RecordingSink()

    consolidate(config, catalog, f"d{first.sha256[:12]}", first.id, sink=sink)

    assert catalog.in_album(album.id, first.id), "the picture stays in the album when one file of it leaves"
    assert catalog.in_album(album.id, second.id), "and the removed copy keeps its own membership for a put back"
    [carried] = sink.of("consolidate.albums_carried")
    assert carried["keeper_file_id"] == first.id and carried["album_ids"] == [album.id]
    undo(config, catalog, f"d{first.sha256[:12]}")
    assert catalog.in_album(album.id, first.id) and catalog.in_album(album.id, second.id)


def test_keep_all_takes_a_set_of_exact_copies_out_of_the_duplicates_until_it_changes(config, catalog) -> None:
    first, second = duplicate_pair(config, catalog)
    sink = RecordingSink()

    signature = dismiss(catalog, sink, kind=KIND_EXACT, file_ids=[first.id, second.id], how=HOW_KEEP_ALL, who="owner")

    assert signature == exact_signature(first.sha256, [first.id, second.id])
    index = build_browser(config, catalog)
    assert build_duplicates(index.items).groups == 0 and index.queue_counts["duplicates"] == 0
    assert all(item.kept_apart for item in flatten_cells(index.items))
    assert build_browser(config, catalog, BrowserFilter(state=STATE_DUPLICATE)).items == ()
    assert index.total == 2, "both copies are still in the photos"
    assert sink.of("duplicates.dismissed")[0]["how"] == HOW_KEEP_ALL

    # A third copy of the same bytes is a new group: it is offered again.
    stage(config, catalog, {"A2": Path(first.path).read_bytes()})
    dates(config, catalog)
    place(config, catalog)
    again = build_duplicates(build_browser(config, catalog).items)
    assert len(again.exact) == 1 and len(again.exact[0].members) == 3

    assert catalog.undismiss_duplicate_group(signature) and not catalog.undismiss_duplicate_group(signature)


def test_not_the_same_photo_takes_a_look_alike_group_apart(config, catalog) -> None:
    from dataclasses import replace

    stage(config, catalog, {"A": picture("one"), "B": picture("two")})
    dates(config, catalog)
    place(config, catalog)
    one, two = copies(catalog)[("A", "original")], copies(catalog)[("B", "original")]
    plain = flatten_cells(build_browser(config, catalog).items)
    grouped = [replace(item, variant_group=7, variant_keeper=item.file_id == one.id, width=4000 if item.file_id == one.id else 2000, height=3000 if item.file_id == one.id else 1500) for item in plain]

    view = build_duplicates(grouped)
    [group] = view.lookalike
    assert group.kind == KIND_LOOKALIKE and group.ref == "v7" and group.keeper_id == one.id
    assert group.members[0].file_id == one.id and group.reason == "The same picture at different sizes"
    assert ("Size", ("4000 x 3000", "2000 x 1500")) in group.differences
    assert group.signature == lookalike_signature([one.sha256, two.sha256])

    signature = dismiss(catalog, RecordingSink(), kind=KIND_LOOKALIKE, file_ids=[one.id, two.id], how=HOW_NOT_SAME, who="owner")
    assert signature == group.signature
    apart = apply_dismissals(grouped, catalog.dismissed_duplicate_groups())
    assert [item.variant_group for item in apart] == [None, None]
    assert build_duplicates(apart).groups == 0


def test_a_dismissal_that_is_not_a_group_is_refused(config, catalog) -> None:
    first, second = duplicate_pair(config, catalog)
    sink = RecordingSink()
    for kwargs, words in (
        ({"kind": KIND_EXACT, "file_ids": [first.id], "how": HOW_KEEP_ALL}, "at least two"),
        ({"kind": KIND_EXACT, "file_ids": [first.id, 9999], "how": HOW_KEEP_ALL}, "at least two"),
        ({"kind": KIND_LOOKALIKE, "file_ids": [first.id, second.id], "how": HOW_NOT_SAME}, "exact copies, not look-alikes"),
        ({"kind": "other", "file_ids": [first.id, second.id], "how": HOW_KEEP_ALL}, "not a duplicate decision"),
        ({"kind": KIND_EXACT, "file_ids": [first.id, second.id], "how": "whatever"}, "not a duplicate decision"),
    ):
        with pytest.raises(ValueError, match=words):
            dismiss(catalog, sink, who="owner", **kwargs)
    assert catalog.dismissed_duplicate_groups() == {} and sink.of("duplicates.dismissed") == []
