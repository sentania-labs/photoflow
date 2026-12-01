"""`photoflow.browser` and the grid's view model, with a hundred thousand rows. No Qt.

Two layers. `build_browser` is run against a synthetic catalog so the
rows, their order (newest month first, undated last) and their marks are
stated from the catalog API. Then `GridModel` is loaded with 100,000
synthetic items and measured: the work of laying out, of asking what is
in view and of jumping to a month must be bounded by the viewport and
the number of months, never by the number of files. The timings are
printed with `-s` and recorded in the slice's result.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from photoflow import cli
from photoflow.browser import BrowserFilter, BrowserIndex, BrowserItem, apply_filter, build_browser, group_items, month_label
from photoflow.catalog import PLACEMENT_DONE, Catalog, DateRow, ReviewRow, VerifyResultRow
from photoflow.gui.browser_model import CELL_SIZE, HEADER_HEIGHT, MARGIN, SPACING, Cell, GridModel, Header, SelectionModel
from photoflow.icloud.adapter import AccountRef
from photoflow.local import LocalSourceRef

#: Measurements the result reports; filled by the big-model test.
TIMINGS: dict[str, float] = {}


def make_config(tmp_path: Path) -> cli.Config:
    return cli.Config(
        accounts=(AccountRef(name="personal", apple_id="p@example.invalid", session_dir=tmp_path / "s1"),),
        period=cli.PeriodConfig(timezone="America/Chicago", book_year_start_month=4, book_year_start_day=1, default="last-month"),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog.sqlite",
        audit_log_dir=tmp_path / "audit",
        library_root=tmp_path / "library",
        local_sources=(LocalSourceRef(name="exports", path=tmp_path / "source"),),
    )


def record(catalog: Catalog, path: str, sha: str, *, account: str = "personal", role: str = "original"):
    catalog.record(sha256=sha * 64, path=path, account=account, asset_id=Path(path).stem, byte_size=1, role=role)
    copy = catalog.copy_for_path(path)
    assert copy is not None
    return copy


def decide(catalog: Catalog, copy, chosen: str, *, sha: str | None = None) -> None:
    catalog.record_dates([
        DateRow(file_id=copy.id, sha256=sha or copy.sha256, confidence="high", chosen=chosen, source="exif", candidates_json="[]")
    ])


def place(catalog: Catalog, copy, chosen: str, dest: str) -> None:
    placement_id = catalog.start_placement(
        file_id=copy.id, sha256=copy.sha256, source_path=copy.path, dest_path=dest, reason="high", chosen=chosen
    )
    catalog.record_placed(placement_id, file_id=copy.id, dest_path=dest)
    catalog.set_placement_state(placement_id, PLACEMENT_DONE)


# ----------------------------------------------------------------------
# build_browser
# ----------------------------------------------------------------------


def test_the_rows_are_every_file_newest_month_first_with_their_marks(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        placed = record(catalog, "/staging/personal/a.jpg", "a")
        place(catalog, placed, "2025-04-12T14:03:00", "/library/2025/04/a-aaaaaaaa.jpg")
        newest = record(catalog, "/staging/personal/b.heic", "b")
        decide(catalog, newest, "2026-10-01T23:30:00+00:00")  # 18:30 in Chicago, still October
        held = record(catalog, "/staging/personal/c.jpg", "c")
        decide(catalog, held, "2025-04-30T10:00:00")
        catalog.hold_for_review(ReviewRow(file_id=held.id, sha256=held.sha256, reason="low", confidence="low", candidates_json="[]"))
        video = record(catalog, "/staging/personal/d.mov", "d", role="complement")
        decide(catalog, video, "2026-01-01T00:00:00")
        dup = record(catalog, "/staging/exports/a.jpg", "a", account="exports")
        decide(catalog, dup, "2025-04-12T14:03:00")
        catalog.mark_duplicate(dup.id, sha256=dup.sha256, duplicate_of=placed.id, library_path=placed.path)
        undated = record(catalog, "/staging/exports/scan.png", "e", account="exports")
        stale = record(catalog, "/staging/exports/old.jpg", "f", account="exports")
        decide(catalog, stale, "2020-01-01T00:00:00", sha="9" * 64)  # decided from other bytes: undated now
        boundary = record(catalog, "/staging/personal/g.jpg", "g")
        decide(catalog, boundary, "2025-05-01T03:30:00+00:00")  # April 30, 22:30 in Chicago

        index = build_browser(config, catalog)

    assert isinstance(index, BrowserIndex) and index.timezone == "America/Chicago"
    assert index.thumbnails_root == tmp_path / "Thumbnails"
    assert (index.total, index.matched, len(index)) == (8, 8, 7), "eight rows, one duplicate group folded"
    assert index.years == ("2026", "2025") and not index.filter.active
    by_name = {item.name: item for item in index.items}
    assert [item.name for item in index.items] == [
        "b.heic",       # October 2026
        "d.mov",        # January 2026
        "g.jpg",        # April 2025, the instant read in Chicago
        "c.jpg",        # April 2025
        "a-aaaaaaaa.jpg",  # April 2025, the placed copy leads its group; a.jpg is folded in
        "old.jpg",      # no current decision (newer row first among the undated)
        "scan.png",     # no date
    ]
    assert [(item.year, item.month) for item in index.items[:2]] == [("2026", "10"), ("2026", "01")]
    assert all((item.year, item.month) == ("2025", "04") for item in index.items[2:5])
    assert all(item.year is None and item.month is None for item in index.items[5:])
    lead = by_name["a-aaaaaaaa.jpg"]
    assert lead.placed and lead.path == "/library/2025/04/a-aaaaaaaa.jpg"
    assert lead.group_size == 2 and [m.name for m in lead.members] == ["a.jpg"] and lead.copies == 2
    [folded] = lead.members
    assert not by_name["b.heic"].placed
    assert by_name["c.jpg"].needs_review and not folded.needs_review
    assert folded.duplicate and not by_name["c.jpg"].duplicate and folded.in_duplicate_group and lead.in_duplicate_group
    assert by_name["d.mov"].video and not by_name["b.heic"].video
    assert by_name["d.mov"].media == "video" and by_name["b.heic"].media == "photo", "a complement with no still is a plain video"
    assert folded.account == "exports" and folded.sha256 == "a" * 64
    assert by_name["b.heic"].chosen == "2026-10-01T23:30:00+00:00"
    assert by_name["b.heic"].confidence == "high" and by_name["scan.png"].confidence is None
    assert by_name["old.jpg"].confidence is None, "a decision made from other bytes is no decision"
    assert month_label("2026", "10") == "October 2026" and month_label(None, None) == "No date"


def hold(catalog: Catalog, copy, reason: str = "low") -> None:
    catalog.hold_for_review(
        ReviewRow(
            file_id=copy.id, sha256=copy.sha256, reason=reason, confidence=reason if reason != "ambiguous" else "low",
            candidates_json='[{"source": "exif", "key": "DateTimeOriginal", "value": "2025-04-12T14:03:00"}]',
        )
    )


def filtered_catalog(tmp_path: Path):
    """A catalog with one of everything the filters name. Returns (config, names by role)."""
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        placed = record(catalog, "/staging/personal/placed.jpg", "a")
        place(catalog, placed, "2025-04-12T14:03:00", "/library/2025/04/placed-aaaaaaaa.jpg")
        decide(catalog, placed, "2025-04-12T14:03:00")
        staged = record(catalog, "/staging/personal/staged.heic", "b")
        decide(catalog, staged, "2026-10-01T18:30:00")
        held = record(catalog, "/staging/personal/held.jpg", "c")
        catalog.record_dates([DateRow(file_id=held.id, sha256=held.sha256, confidence="low", chosen="2025-03-30T10:00:00", source="mtime", candidates_json="[]")])
        hold(catalog, held, "low")
        conflict = record(catalog, "/staging/personal/conflict.jpg", "d")
        catalog.record_dates([DateRow(file_id=conflict.id, sha256=conflict.sha256, confidence="conflict", chosen=None, source=None, candidates_json="[]")])
        hold(catalog, conflict, "conflict")
        medium = record(catalog, "/staging/exports/medium.png", "e", account="exports")
        catalog.record_dates([DateRow(file_id=medium.id, sha256=medium.sha256, confidence="medium", chosen="2024-12-25T09:00:00", source="exif", candidates_json="[]")])
        video = record(catalog, "/staging/exports/clip.mov", "f", account="exports")
        decide(catalog, video, "2026-09-09T09:00:00")
        still = record(catalog, "/staging/personal/IMG_0100.HEIC", "g")
        decide(catalog, still, "2026-10-05T12:00:00")
        half = record(catalog, "/staging/personal/IMG_0100.MOV", "h", role="complement")
        catalog.record_dates([DateRow(file_id=half.id, sha256=half.sha256, confidence="high", chosen="2026-10-05T12:00:00", source="still", candidates_json="[]", paired_with=still.id)])
        dup = record(catalog, "/staging/exports/placed.jpg", "a", account="exports")
        decide(catalog, dup, "2025-04-12T14:03:00")
        catalog.mark_duplicate(dup.id, sha256=dup.sha256, duplicate_of=placed.id, library_path=placed.path)
        damaged = record(catalog, "/staging/personal/gone.jpg", "i")
        decide(catalog, damaged, "2023-07-04T12:00:00")
        catalog.record_verify_results([
            VerifyResultRow(file_id=damaged.id, sha256=damaged.sha256, verify_class="missing", reason="file_missing", run_id=1),
            VerifyResultRow(file_id=staged.id, sha256=staged.sha256, verify_class="ok", reason="hash_match", run_id=1),
        ])
        undated = record(catalog, "/staging/exports/scan.png", "j", account="exports")
    return config


def names(index: BrowserIndex) -> list[str]:
    return [item.name for item in index.items]


def test_each_filter_alone_narrows_the_rows_from_the_catalog(tmp_path: Path) -> None:
    config = filtered_catalog(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        everything = build_browser(config, catalog)
        assert everything.total == 11 and everything.matched == 11
        assert len(everything) == 9, "the Live Photo pair and the duplicate group fold into one cell each"
        assert everything.years == ("2026", "2025", "2024", "2023")

        year = build_browser(config, catalog, BrowserFilter(year="2026"))
        assert year.months == everything.months and {y for y, _m, _n in year.months} == {"2026", "2025", "2024", "2023"}
        assert names(year) == ["IMG_0100.HEIC", "staged.heic", "clip.mov"] and year.matched == 4 and year.total == 11
        month = build_browser(config, catalog, BrowserFilter(year="2026", month="09"))
        assert names(month) == ["clip.mov"]
        any_year_month = build_browser(config, catalog, BrowserFilter(month="04"))
        assert names(any_year_month) == ["placed-aaaaaaaa.jpg"] and any_year_month.matched == 2

        photos = build_browser(config, catalog, BrowserFilter(media="photo"))
        assert "IMG_0100.HEIC" not in names(photos) and "clip.mov" not in names(photos) and "staged.heic" in names(photos)
        videos = build_browser(config, catalog, BrowserFilter(media="video"))
        assert names(videos) == ["clip.mov"], "a Live Photo's half is not a video"
        live = build_browser(config, catalog, BrowserFilter(media="live"))
        assert names(live) == ["IMG_0100.HEIC"] and live.matched == 2 and live.items[0].live
        assert live.items[0].pair is not None and live.items[0].pair.name == "IMG_0100.MOV"

        exports = build_browser(config, catalog, BrowserFilter(source="exports"))
        assert names(exports) == ["clip.mov", "placed.jpg", "medium.png", "scan.png"]
        assert exports.items[1].duplicate and exports.items[1].group_size == 1, "the library copy is another source: the staged copy stands alone"

        placed = build_browser(config, catalog, BrowserFilter(state="placed"))
        assert names(placed) == ["placed-aaaaaaaa.jpg"] and placed.items[0].group_size == 1
        staging = build_browser(config, catalog, BrowserFilter(state="staging"))
        assert "placed-aaaaaaaa.jpg" not in names(staging) and staging.matched == 10
        review = build_browser(config, catalog, BrowserFilter(state="needs_review"))
        assert names(review) == ["held.jpg", "conflict.jpg"]
        duplicates = build_browser(config, catalog, BrowserFilter(state="duplicate"))
        assert names(duplicates) == ["placed-aaaaaaaa.jpg"] and duplicates.matched == 2 and duplicates.items[0].group_size == 2
        damaged = build_browser(config, catalog, BrowserFilter(state="damaged"))
        assert names(damaged) == ["gone.jpg"] and damaged.items[0].verify_class == "missing"

        for confidence, expected in (("high", 7), ("medium", 1), ("low", 1), ("conflict", 1)):
            result = build_browser(config, catalog, BrowserFilter(confidence=confidence))
            assert result.matched == expected, (confidence, names(result))
        assert names(build_browser(config, catalog, BrowserFilter(confidence="conflict"))) == ["conflict.jpg"]

        name = build_browser(config, catalog, BrowserFilter(name="PLACED"))
        assert names(name) == ["placed-aaaaaaaa.jpg"] and name.matched == 2, "case-insensitive, both copies match"
        assert names(build_browser(config, catalog, BrowserFilter(name="  img_0100  "))) == ["IMG_0100.HEIC"]
        assert build_browser(config, catalog, BrowserFilter(name="nothing-like-this")).matched == 0


def test_filters_combine_and_the_chips_name_each_one(tmp_path: Path) -> None:
    config = filtered_catalog(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        combined = BrowserFilter(year="2025", source="personal", state="needs_review")
        result = build_browser(config, catalog, combined)
        assert names(result) == ["held.jpg"] and result.filter == combined
        assert build_browser(config, catalog, BrowserFilter(year="2025", source="exports", state="needs_review")).matched == 0
        assert names(build_browser(config, catalog, BrowserFilter(source="exports", confidence="high", media="video"))) == ["clip.mov"]
        assert names(build_browser(config, catalog, BrowserFilter(state="duplicate", name="placed", source="exports"))) == ["placed.jpg"]

    assert combined.chips() == (("year", "Year 2025"), ("source", "Source personal"), ("state", "Needs Review"))
    assert combined.without("source") == BrowserFilter(year="2025", state="needs_review")
    assert combined.without("year").year is None
    full = BrowserFilter(year="2026", month="10", media="live", source="personal", state="placed", confidence="high", name=" IMG ")
    assert full.chips() == (
        ("month", "October 2026"),
        ("media", "Live Photo"),
        ("source", "Source personal"),
        ("state", "Placed"),
        ("confidence", "Date high"),
        ("name", "Name contains 'IMG'"),
    )
    assert full.without("month") == BrowserFilter(media="live", source="personal", state="placed", confidence="high", name=" IMG ")
    assert full.without("name").name == "" and full.without("confidence").confidence is None
    assert full.without("nothing") == full
    assert BrowserFilter(month="04").chips() == (("month", "Month April"),) and BrowserFilter(month="04").without("month") == BrowserFilter()
    assert not BrowserFilter().active and not BrowserFilter(name="   ").active and BrowserFilter(name="x").active
    assert apply_filter([], BrowserFilter(name="x")) == []


def test_grouping_folds_pairs_and_duplicate_groups_and_the_model_expands_them() -> None:
    still = _item(0, "2026", "10")
    half = BrowserItem(**{**still.__dict__, "file_id": 2, "name": "IMG_000000.MOV", "path": "/s/IMG_000000.MOV", "video": True,
                          "role": "complement", "media": "live", "sha256": "h" * 64})
    still = BrowserItem(**{**still.__dict__, "media": "live", "name": "IMG_000000.HEIC", "video": False})
    lone_half = BrowserItem(**{**half.__dict__, "file_id": 3, "asset_id": "other", "paired_with": 99, "sha256": "k" * 64, "name": "lone.MOV"})
    copy_a = BrowserItem(**{**_item(10, "2026", "09").__dict__, "sha256": "d" * 64, "copies": 3, "name": "a.jpg", "placed": False})
    copy_b = BrowserItem(**{**_item(11, "2026", "09").__dict__, "sha256": "d" * 64, "copies": 3, "placed": True, "name": "b.jpg"})
    copy_c = BrowserItem(**{**_item(12, "2026", "08").__dict__, "sha256": "d" * 64, "copies": 3, "name": "c.jpg", "placed": False})
    plain = _item(20, "2026", "08")

    grouped = group_items([still, half, lone_half, copy_a, copy_b, copy_c, plain])
    assert [item.name for item in grouped] == ["IMG_000000.HEIC", "lone.MOV", "b.jpg", "IMG_000020.jpg"]
    assert grouped[0].live and grouped[0].pair == half and grouped[0].group_size == 1
    assert not grouped[1].live, "a half whose still is not present stays its own cell"
    lead = grouped[2]
    assert lead.name == "b.jpg" and lead.group_size == 3, "the library copy leads, at the first copy's position"
    assert [m.name for m in lead.members] == ["a.jpg", "c.jpg"]

    model = GridModel(grouped)
    model.layout(1000)
    assert len(model) == 4 and [s.label for s in model.sections] == ["October 2026", "September 2026", "August 2026"]
    assert model.toggle_group(0) is False, "a pair is one cell, not a group"
    assert model.toggle_group(2) is True and model.is_expanded(12) and model.expanded == frozenset({12})
    shown = [item.name for item in model.items]
    assert shown == ["IMG_000000.HEIC", "lone.MOV", "b.jpg", "a.jpg", "c.jpg", "IMG_000020.jpg"]
    assert [item.member_of for item in model.items[3:5]] == [12, 12]
    assert model.item(4).month == "09", "a member sits in its group's section whatever its own date"
    assert [s.count for s in model.sections] == [2, 3, 1]
    assert model.index_of(13) == 4 and model.index_of(11) == 3
    assert model.toggle_group(4) is False and not model.expanded, "toggling a member collapses its group"
    assert [item.name for item in model.items] == ["IMG_000000.HEIC", "lone.MOV", "b.jpg", "IMG_000020.jpg"]
    model.toggle_group(2)
    model.replace(grouped)
    assert not model.expanded, "a new read collapses everything"


def test_a_group_whose_copies_sit_in_different_months_keeps_the_sections_in_order() -> None:
    """The reviewer's case: the library copy leads from its own month; nothing repeats a header."""
    staged_copy = BrowserItem(**{**_item(0, "2025", "01").__dict__, "sha256": "s" * 64, "copies": 2, "placed": False, "name": "staged.jpg"})
    january = _item(1, "2025", "01")
    march = _item(2, "2024", "03")
    library_copy = BrowserItem(**{**_item(3, "2024", "03").__dict__, "sha256": "s" * 64, "copies": 2, "placed": True, "name": "library.jpg"})
    grouped = group_items([staged_copy, january, march, library_copy])
    assert [item.name for item in grouped] == ["IMG_000001.jpg", "IMG_000002.jpg", "library.jpg"]
    lead = grouped[2]
    assert (lead.year, lead.month, lead.group_size) == ("2024", "03", 2) and [m.name for m in lead.members] == ["staged.jpg"]

    model = GridModel(grouped)
    model.layout(1000)
    assert [(s.label, s.start, s.count) for s in model.sections] == [("January 2025", 0, 1), ("March 2024", 1, 2)]
    assert model.toggle_group(2) is True
    assert [(s.label, s.start, s.count) for s in model.sections] == [("January 2025", 0, 1), ("March 2024", 1, 3)]
    assert [item.name for item in model.items] == ["IMG_000001.jpg", "IMG_000002.jpg", "library.jpg", "staged.jpg"]
    assert (model.item(3).year, model.item(3).month, model.item(3).member_of) == ("2024", "03", library_copy.file_id)

    # No library copy: the first copy in order leads, from where it sits.
    unplaced = group_items([staged_copy, january, march, BrowserItem(**{**library_copy.__dict__, "placed": False})])
    assert [item.name for item in unplaced] == ["staged.jpg", "IMG_000001.jpg", "IMG_000002.jpg"]
    assert unplaced[0].group_size == 2 and unplaced[0].year == "2025"


def test_a_hundred_thousand_rows_filter_and_group_within_budget() -> None:
    items = synthetic_items(100_000)
    for n in range(0, 100_000, 50):
        items[n] = BrowserItem(**{**items[n].__dict__, "sha256": items[n + 1].sha256, "copies": 2})
        items[n + 1] = BrowserItem(**{**items[n + 1].__dict__, "copies": 2})
    for n in range(2, 100_000, 50):
        items[n] = BrowserItem(**{**items[n].__dict__, "media": "live"})
        items[n + 1] = BrowserItem(**{**items[n + 1].__dict__, "media": "live", "video": True, "paired_with": items[n].file_id})

    started = time.perf_counter()
    kept = apply_filter(items, BrowserFilter(year="2025", source="personal", name="IMG"))
    TIMINGS["filter_100k_ms"] = (time.perf_counter() - started) * 1000
    assert kept and all(item.year == "2025" and item.account == "personal" for item in kept)

    started = time.perf_counter()
    grouped = group_items(items)
    TIMINGS["group_100k_ms"] = (time.perf_counter() - started) * 1000
    assert len(grouped) == 100_000 - 2 * 2000, "every pair and every two-copy group is one cell"
    assert sum(item.group_size for item in grouped) + sum(1 for item in grouped if item.pair is not None) == 100_000

    started = time.perf_counter()
    model = GridModel(grouped)
    model.layout(1000)
    model.toggle_group(next(i for i, item in enumerate(grouped) if item.members))
    TIMINGS["layout_and_expand_100k_ms"] = (time.perf_counter() - started) * 1000

    assert TIMINGS["filter_100k_ms"] < 500, TIMINGS
    assert TIMINGS["group_100k_ms"] < 1000, TIMINGS
    assert TIMINGS["layout_and_expand_100k_ms"] < 2000, TIMINGS


def test_a_hundred_thousand_row_catalog_reads_filters_and_groups_within_budget(tmp_path: Path) -> None:
    """The whole worker-side read against a real catalog: query, items, filter, grouping."""
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        catalog.conn.execute("BEGIN")
        catalog.conn.executemany(
            "INSERT INTO files (sha256, account, asset_id, role, dest_path, byte_size, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (f"{n // 2 if n % 50 == 1 else n:064x}", "personal" if n % 3 else "exports", f"A{n}", "original",
                 f"/staging/p/IMG_{n:06d}.{'MOV' if n % 11 == 0 else 'JPG'}", 1000, "2026-01-01T00:00:00")
                for n in range(100_000)
            ],
        )
        catalog.conn.executemany(
            "INSERT INTO dates (file_id, sha256, confidence, chosen, source, candidates_json, decided_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (n + 1, f"{n // 2 if n % 50 == 1 else n:064x}", ("high", "medium", "low", "conflict")[n % 4],
                 f"20{n % 20 + 6:02d}-{n % 12 + 1:02d}-15T12:00:00", "exif", "[]", "x")
                for n in range(100_000)
            ],
        )
        catalog.conn.execute("COMMIT")
        started = time.perf_counter()
        whole = build_browser(config, catalog)
        TIMINGS["catalog_read_100k_ms"] = (time.perf_counter() - started) * 1000
        started = time.perf_counter()
        narrowed = build_browser(config, catalog, BrowserFilter(year="2018", confidence="high", source="personal", media="photo"))
        TIMINGS["catalog_filtered_read_100k_ms"] = (time.perf_counter() - started) * 1000
    assert whole.total == 100_000 and whole.matched == 100_000 and len(whole) < 100_000
    assert 0 < narrowed.matched < 5_000 and narrowed.total == 100_000
    assert TIMINGS["catalog_read_100k_ms"] < 5000, TIMINGS
    assert TIMINGS["catalog_filtered_read_100k_ms"] < 5000, TIMINGS


def test_an_empty_catalog_gives_an_empty_index(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        index = build_browser(config, catalog)
    assert len(index) == 0 and index.items == ()
    model = GridModel(index.items)
    assert model.sections == [] and model.content_height == 2 * MARGIN
    assert list(model.visible(0, 500)) == [] and model.index_at(10, 10) is None


# ----------------------------------------------------------------------
# GridModel
# ----------------------------------------------------------------------


def synthetic_items(count: int, *, months: int = 240, undated_every: int = 1000) -> list[BrowserItem]:
    """`count` items spread over `months` months, newest first, a few undated at the end."""
    start = datetime(2026, 10, 1, tzinfo=UTC)
    dated: list[BrowserItem] = []
    undated: list[BrowserItem] = []
    for n in range(count):
        if undated_every and n % undated_every == 0:
            undated.append(_item(n, None, None))
            continue
        month_offset = (n * 7) % months
        year = start.year - (start.month - 1 - month_offset < 0) * ((month_offset - start.month) // 12 + 1)
        moment = start - timedelta(days=30 * month_offset)
        dated.append(_item(n, f"{moment.year:04d}", f"{moment.month:02d}"))
    dated.sort(key=lambda item: (item.year, item.month), reverse=True)
    return dated + undated


def _item(n: int, year: str | None, month: str | None) -> BrowserItem:
    return BrowserItem(
        file_id=n + 1,
        account="personal" if n % 3 else "exports",
        path=f"/library/{year}/{month}/IMG_{n:06d}.jpg" if year else f"/staging/personal/IMG_{n:06d}.jpg",
        name=f"IMG_{n:06d}.jpg",
        sha256=f"{n:064x}",
        chosen=f"{year}-{month}-15T12:00:00" if year else None,
        year=year,
        month=month,
        placed=year is not None,
        needs_review=n % 97 == 0,
        duplicate=n % 89 == 0,
        video=n % 11 == 0,
    )


def test_a_hundred_thousand_rows_lay_out_and_the_visible_set_is_bounded() -> None:
    items = synthetic_items(100_000)
    assert len(items) == 100_000

    started = time.perf_counter()
    model = GridModel(items)
    model.layout(1000)
    TIMINGS["replace_and_layout_ms"] = (time.perf_counter() - started) * 1000

    sections = model.sections
    assert 200 <= len(sections) <= 241 and sections[-1].label == "No date"
    assert sections[0].label.endswith("2026") and sum(section.count for section in sections) == 100_000
    assert model.columns == (1000 - 2 * MARGIN + SPACING) // (CELL_SIZE + SPACING)
    expected_height = 2 * MARGIN + sum(
        HEADER_HEIGHT + SPACING + -(-section.count // model.columns) * (CELL_SIZE + SPACING) for section in sections
    )
    assert model.content_height == expected_height

    viewport = 800
    worst_visible = 0.0
    most_cells = 0
    for scroll in (0, 5_000, model.content_height // 2, model.content_height - viewport):
        started = time.perf_counter()
        entries = list(model.visible(scroll, viewport, 1000))
        worst_visible = max(worst_visible, (time.perf_counter() - started) * 1000)
        cells = [entry for entry in entries if isinstance(entry, Cell)]
        headers = [entry for entry in entries if isinstance(entry, Header)]
        most_cells = max(most_cells, len(cells))
        assert cells, f"nothing in view at {scroll}"
        rows_that_fit = viewport // (CELL_SIZE + SPACING) + 2
        assert len(cells) <= rows_that_fit * model.columns, "only the cells that fit are materialised"
        for cell in cells:
            assert cell.y + cell.size > scroll and cell.y < scroll + viewport, "every cell returned intersects the viewport"
            assert model.cell_rect(cell.index)[:2] == (cell.x, cell.y)
            assert model.index_at(cell.x + 3, cell.y + 3) == cell.index
            assert model.index_at(cell.x + cell.size + 1, cell.y + 3) in (None, cell.index + 1)
        for header in headers:
            assert header.y + header.height > scroll and header.y < scroll + viewport
    TIMINGS["visible_worst_ms"] = worst_visible
    TIMINGS["visible_most_cells"] = most_cells
    assert most_cells < 100, "a viewport of 800 pixels never materialises a hundred cells"

    # The whole model answers from one bisection: well under a frame.
    assert TIMINGS["visible_worst_ms"] < 50, TIMINGS
    assert TIMINGS["replace_and_layout_ms"] < 2000, TIMINGS


def test_month_jump_scrolls_to_the_section_header_and_scroll_position_names_the_section() -> None:
    items = synthetic_items(100_000)
    model = GridModel(items)
    model.layout(1000)
    sections = model.sections

    started = time.perf_counter()
    tops = [model.section_top(index) for index in range(len(sections))]
    TIMINGS["jump_all_sections_ms"] = (time.perf_counter() - started) * 1000
    assert tops == sorted(tops) and tops[0] == MARGIN
    assert TIMINGS["jump_all_sections_ms"] < 50

    middle = len(sections) // 2
    top = model.section_top(middle)
    entries = list(model.visible(top, 800, 1000))
    assert isinstance(entries[0], Header) and entries[0].section == middle and entries[0].label == sections[middle].label
    first_cell = next(entry for entry in entries if isinstance(entry, Cell))
    assert first_cell.index == sections[middle].start, "the jump lands on the month's first cell"
    assert model.section_at(top) == middle and model.section_at(top + 5) == middle
    assert model.section_at(model.section_top(middle + 1) - 1) == middle
    assert model.section_of(sections[middle].start) == middle
    assert model.section_of(sections[middle].end - 1) == middle
    assert model.index_of(items[sections[middle].start].file_id) == sections[middle].start
    assert model.section_top(10_000) == tops[-1] and model.section_top(-5) == tops[0], "clamped"


def test_the_layout_follows_the_width_and_never_drops_below_one_column() -> None:
    model = GridModel(synthetic_items(500, months=3, undated_every=0))
    model.layout(10)
    assert model.columns == 1
    # Three columns need three cells and two gaps inside the margins.
    exact = 3 * CELL_SIZE + 2 * SPACING + 2 * MARGIN
    model.layout(exact - 1)
    assert model.columns == 2
    model.layout(exact)
    assert model.columns == 3
    rect = model.cell_rect(4)
    assert rect == (MARGIN + (CELL_SIZE + SPACING), MARGIN + HEADER_HEIGHT + SPACING + (CELL_SIZE + SPACING), CELL_SIZE, CELL_SIZE)
    assert model.index_at(MARGIN - 1, rect[1]) is None, "left of the first column"
    assert model.index_at(rect[0], MARGIN + 3) is None, "on the header"


def test_the_corrected_filter_keeps_the_files_whose_date_the_owner_corrected(tmp_path: Path) -> None:
    from photoflow.browser import STATE_CORRECTED, STATE_LABELS, STATES
    from photoflow.catalog import DATE_SOURCE_OWNER

    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        corrected = record(catalog, "/staging/personal/a.jpg", "a")
        place(catalog, corrected, "2025-04-12T14:03:00", "/library/2025/04/a-aaaaaaaa.jpg")
        decide(catalog, corrected, "2025-04-12T14:03:00")
        plain = record(catalog, "/staging/personal/b.jpg", "b")
        place(catalog, plain, "2025-04-12T14:03:00", "/library/2025/04/b-bbbbbbbb.jpg")
        decide(catalog, plain, "2025-04-12T14:03:00")
        old = catalog.date_for(corrected.id)
        new = DateRow(file_id=corrected.id, sha256=corrected.sha256, confidence="high", chosen="2023-01-05T10:00:00", source=DATE_SOURCE_OWNER, candidates_json="[]")
        catalog.record_correction(file_id=corrected.id, chosen=new.chosen, how="set", replaced=[(old, new)])
        whole = build_browser(config, catalog)
        narrowed = build_browser(config, catalog, BrowserFilter(state=STATE_CORRECTED))
    assert STATE_CORRECTED in STATES and STATE_LABELS[STATE_CORRECTED] == "Corrected by you"
    assert [(item.file_id, item.corrected, item.year, item.month) for item in whole.items] == [
        (plain.id, False, "2025", "04"), (corrected.id, True, "2023", "01"),
    ]
    assert [item.file_id for item in narrowed.items] == [corrected.id] and (narrowed.matched, narrowed.total) == (1, 2)
    assert narrowed.filter.chips() == (("state", "Corrected by you"),)
    assert apply_filter(whole.items, BrowserFilter(state=STATE_CORRECTED, year="2025")) == []


def test_the_kind_filter_keeps_the_files_of_one_kind_or_every_screenshot_and_document(tmp_path: Path) -> None:
    from photoflow.browser import KIND_FILTER_LABELS, KIND_FILTERS, KIND_NOT_PHOTO

    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        shot = record(catalog, "/staging/personal/IMG_0001.PNG", "a")
        scan = record(catalog, "/staging/exports/scan.jpg", "b", account="exports")
        photo = record(catalog, "/staging/personal/IMG_0002.HEIC", "c")
        odd = record(catalog, "/staging/personal/image.png", "d")
        unjudged = record(catalog, "/staging/personal/IMG_0003.HEIC", "e")
        for copy, chosen in ((shot, "2025-04-12T14:03:00"), (scan, "2025-04-11T14:03:00"), (photo, "2025-04-10T14:03:00"), (odd, "2025-03-01T00:00:00")):
            decide(catalog, copy, chosen)
        catalog.record_classifications([
            (shot.id, shot.sha256, "screenshot", "medium", []),
            (scan.id, scan.sha256, "document", "low", []),
            (photo.id, photo.sha256, "unknown", "low", []),
            (odd.id, odd.sha256, "unknown", "low", []),
        ])
        catalog.set_owner_kind(photo.id, "photo")
        whole = build_browser(config, catalog)
        assert [(item.file_id, item.kind) for item in whole.items] == [
            (shot.id, "screenshot"), (scan.id, "document"), (photo.id, "photo"), (odd.id, "unknown"), (unjudged.id, None),
        ]
        by_kind = {kind: [item.file_id for item in build_browser(config, catalog, BrowserFilter(kind=kind)).items] for kind in KIND_FILTERS}
        assert by_kind == {
            "photo": [photo.id], "screenshot": [shot.id], "document": [scan.id], "unknown": [odd.id],
            KIND_NOT_PHOTO: [shot.id, scan.id],
        }
        narrowed = build_browser(config, catalog, BrowserFilter(kind=KIND_NOT_PHOTO, source="exports"))
        assert [item.file_id for item in narrowed.items] == [scan.id] and (narrowed.matched, narrowed.total) == (1, 5)
        assert narrowed.filter.chips() == (("source", "Source exports"), ("kind", "Screenshots and documents"))
        assert narrowed.filter.without("kind") == BrowserFilter(source="exports")
    assert KIND_FILTER_LABELS["screenshot"] == "Screenshots" and "kind" in BrowserFilter.FIELDS
    assert apply_filter(whole.items, BrowserFilter(kind="document", year="2024")) == []


# ----------------------------------------------------------------------
# Slice 14: the selection model, the reason filter, the candidate sources
# ----------------------------------------------------------------------


def _cells(count: int, **overrides) -> list[BrowserItem]:
    return [
        BrowserItem(
            file_id=n, account="personal", path=f"/x/{n}.jpg", name=f"{n}.jpg", sha256=f"{n:064x}", chosen=None,
            year="2026", month="01", placed=False, needs_review=True, duplicate=False, video=False, **overrides,
        )
        for n in range(1, count + 1)
    ]


def test_the_selection_model_does_click_ctrl_click_and_shift_click_over_the_rows_it_is_given() -> None:
    from photoflow.gui.browser_model import SelectionModel

    items = _cells(10)
    selection = SelectionModel()
    assert len(selection) == 0 and selection.primary is None and selection.ordered == ()

    selection.click(items, 2)
    assert selection.ids == {3} and selection.primary == 3 and selection.anchor == 3
    selection.extend(items, 6)
    assert selection.ordered == (3, 4, 5, 6, 7) and selection.primary == 7 and selection.anchor == 3, "the anchor stays on the click"
    selection.extend(items, 0)
    assert selection.ordered == (1, 2, 3), "a shift-click the other way replaces the range"
    selection.toggle(items, 8)
    assert selection.ordered == (1, 2, 3, 9) and selection.primary == 9 and selection.anchor == 9
    selection.extend(items, 9, add=True)
    assert selection.ordered == (1, 2, 3, 9, 10), "ctrl-shift adds the range from the new anchor"
    selection.toggle(items, 8)
    assert selection.ordered == (1, 2, 3, 10) and selection.primary == 10, "removing the primary hands it to the last selected"
    assert 10 in selection and 9 not in selection
    assert [item.file_id for item in selection.items_of(items)] == [1, 2, 3, 10], "grid order, not selection order"

    # A range across filtered rows: the model is handed the rows the filter kept, so the range cannot reach past them.
    kept = [item for item in items if item.file_id % 2 == 0]
    selection.click(kept, 0)
    selection.extend(kept, 3)
    assert selection.ordered == (2, 4, 6, 8)
    selection.select_all(kept)
    assert selection.ordered == (2, 4, 6, 8, 10) and selection.primary == 8, "select all is the filter's rows; the primary stays"
    selection.clear()
    selection.select_all(kept)
    assert selection.primary == 2, "with no primary, the first shown"
    selection.select_all([])
    assert len(selection) == 0 and selection.primary is None

    # No anchor yet: a shift-click ranges from the first row.
    fresh = SelectionModel()
    fresh.extend(items, 2)
    assert fresh.ordered == (1, 2, 3)

    # set_ids selects what is shown and reports how many it found; prune drops what a new read no longer shows.
    assert fresh.set_ids(items, [4, 99, 2]) == 2 and fresh.ordered == (2, 4) and fresh.primary == 2
    fresh.prune(kept[1:])
    assert fresh.ordered == (4,) and fresh.primary == 4
    fresh.prune([])
    assert len(fresh) == 0 and fresh.primary is None and fresh.anchor is None
    fresh.click(items, 0)
    fresh.clear()
    assert len(fresh) == 0 and fresh.anchor is None


def test_the_reason_filter_matches_held_files_by_their_hold_reason_and_has_a_chip() -> None:
    items = _cells(3)
    items[0] = BrowserItem(**{**items[0].__dict__, "review_reason": "conflict"})
    items[1] = BrowserItem(**{**items[1].__dict__, "review_reason": "low"})
    items[2] = BrowserItem(**{**items[2].__dict__, "review_reason": "conflict", "needs_review": False, "placed": True})
    chosen = BrowserFilter(reason="conflict")
    assert chosen.active and chosen.chips() == (("reason", "Held conflict"),)
    assert [item.file_id for item in apply_filter(items, chosen)] == [1], "a placed file with an old hold reason is not held"
    assert BrowserFilter(state="needs_review", reason="low").chips() == (("state", "Needs Review"), ("reason", "Held low"))
    assert BrowserFilter(state="needs_review", reason="low").without("reason") == BrowserFilter(state="needs_review")
    assert "reason" in BrowserFilter.FIELDS


def test_build_browser_carries_the_hold_reason_and_the_candidates_a_batch_accept_reads(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        held = record(catalog, str(config.staging_root / "personal" / "held.jpg"), "a")
        catalog.hold_for_review(ReviewRow(
            file_id=held.id, sha256=held.sha256, reason="conflict", confidence="conflict",
            candidates_json='[{"source": "exif", "key": "DateTimeOriginal", "value": "2025-04-12T14:03:00"}, {"source": "icloud_asset_date", "key": "asset_date", "value": "2025-05-01T00:00:00+00:00"}]',
        ))
        answered = record(catalog, str(config.staging_root / "personal" / "answered.jpg"), "b")
        catalog.hold_for_review(ReviewRow(file_id=answered.id, sha256=answered.sha256, reason="low", confidence="low", candidates_json='[{"source": "filename", "key": "name", "value": "2025-01-01T00:00:00"}]'))
        catalog.resolve_review(answered.id, date="2025-01-01T00:00:00", how="set")
        library = record(catalog, str(config.staging_root / "personal" / "lib.jpg"), "c")
        dest = (config.library_root / "2025" / "04" / "lib.jpg").as_posix()
        place(catalog, library, "2025-04-12T14:03:00", dest)
        catalog.record_dates([DateRow(file_id=library.id, sha256=library.sha256, confidence="high", chosen="2025-04-12T14:03:00", source="exif", candidates_json='[{"source": "exif", "key": "DateTimeOriginal", "value": "2025-04-12T14:03:00"}]')])
        plain = record(catalog, str(config.staging_root / "personal" / "plain.jpg"), "d")
        index = build_browser(config, catalog)
        by_id = {item.file_id: item for item in index.items}
        assert by_id[held.id].review_reason == "conflict" and by_id[held.id].candidate_sources() == ("exif", "icloud_asset_date")
        assert by_id[answered.id].review_reason is None and not by_id[answered.id].needs_review, "an answered hold has no reason to filter by"
        assert by_id[library.id].review_reason is None and by_id[library.id].candidate_sources() == ("exif",), "a placed file offers its decision's candidates"
        assert by_id[plain.id].review_reason is None and by_id[plain.id].candidates_json is None and by_id[plain.id].candidate_sources() == ()
        assert [item.file_id for item in build_browser(config, catalog, BrowserFilter(reason="conflict")).items] == [held.id]


def test_all_items_lists_every_file_the_filter_kept_with_the_folded_ones_and_select_all_takes_them() -> None:
    """Peer review of slice 14's second commit: a file inside a collapsed group is in the filter's result."""
    from photoflow.gui.browser_model import flatten_items

    copy_a = BrowserItem(**{**_item(10, "2026", "09").__dict__, "sha256": "d" * 64, "copies": 3, "name": "a.jpg", "placed": False})
    copy_b = BrowserItem(**{**_item(11, "2026", "09").__dict__, "sha256": "d" * 64, "copies": 3, "placed": True, "name": "b.jpg"})
    copy_c = BrowserItem(**{**_item(12, "2026", "08").__dict__, "sha256": "d" * 64, "copies": 3, "name": "c.jpg", "placed": False})
    plain = _item(20, "2026", "08")
    grouped = group_items([copy_a, copy_b, copy_c, plain])
    assert [item.file_id for item in grouped] == [12, 21]
    assert [item.file_id for item in flatten_items(grouped)] == [12, 11, 13, 21], "each cell, then what folded into it"

    model = GridModel(grouped)
    assert [item.file_id for item in model.items] == [12, 21]
    assert [item.file_id for item in model.all_items] == [12, 11, 13, 21]
    selection = SelectionModel()
    selection.select_all(model.all_items)
    assert selection.ordered == (12, 11, 13, 21) and selection.primary == 12
    assert selection.set_ids(model.all_items, [13, 21]) == 2 and selection.ordered == (13, 21)
    assert [item.file_id for item in selection.items_of(model.all_items)] == [13, 21]
    model.toggle_group(0)
    assert [item.file_id for item in model.all_items] == [12, 11, 13, 21], "expanding changes the cells, not the filter's result"
    selection.prune(model.all_items)
    assert selection.ordered == (13, 21)


def test_the_item_carries_the_recorded_size_and_the_hashed_pixel_size(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        hashed = record(catalog, "/staging/personal/a.jpg", "a")
        decide(catalog, hashed, "2025-04-12T14:03:00")
        catalog.record_perceptual_hash(file_id=hashed.id, sha256=hashed.sha256, phash=7, width=4000, height=3000)
        plain = record(catalog, "/staging/personal/b.jpg", "b")
        decide(catalog, plain, "2025-04-13T14:03:00")
        by_name = {item.name: item for item in build_browser(config, catalog).items}
    assert (by_name["a.jpg"].width, by_name["a.jpg"].height) == (4000, 3000)
    assert (by_name["b.jpg"].width, by_name["b.jpg"].height) == (None, None)
    assert by_name["a.jpg"].byte_size == hashed.byte_size
