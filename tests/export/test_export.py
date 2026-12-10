"""`photoflow.export`: the Shutterfly book-year export, the headless core (roadmap slice 22).

Every test builds a synthetic library (real JPEG and, where the decoder is
here, real HEIC bytes from a synthetic fixture file, placed through
the journal the way `place` leaves them) and runs the real `plan_export`
and `run_export`. Each run asserts that the library and staging trees are
byte-identical before and after.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import sqlite3
from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path

import pytest
from PIL import Image

from photoflow import cli, export
from photoflow.catalog import (
    ALBUM_KIND_EVENT,
    ALBUM_KIND_USER,
    PLACEMENT_DONE,
    PLACEMENT_REASON_SET_ASIDE,
    SCHEMA_VERSION,
    Catalog,
    DateRow,
    ExportFileRow,
    ReviewRow,
    VariantMemberRow,
)
from photoflow.cli import ConfigError, load_config, main
from photoflow.export import (
    CONVERSION_COPY,
    CONVERSION_HEIC_TO_JPEG,
    EXPORT_COMPLETE,
    EXPORT_FAILED,
    EXPORT_INCOMPLETE,
    MANIFEST_NOTICE,
    OUTCOME_FAILED,
    OUTCOME_PRESENT,
    OUTCOME_WRITTEN,
    ExportError,
    ExportOptions,
    ExportRefused,
    ExportSelection,
    carried_metadata,
    check_export_root,
    folder_name,
    plan_export,
    run_export,
    set_excluded,
)
from photoflow.icloud.adapter import AccountRef
from photoflow.thumbnails import HEIC_SUPPORTED

needs_heic = pytest.mark.skipif(not HEIC_SUPPORTED, reason="pi-heif is not importable here")
EXIF_SOURCE = '[{"source": "exif", "key": "DateTimeOriginal", "value": "2019-07-04T10:11:12"}]'


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def emit(self, event: str, fields: Mapping[str, object]) -> None:
        self.events.append((event, dict(fields)))

    def of(self, event: str) -> list[dict[str, object]]:
        return [fields for name, fields in self.events if name == event]


def make_config(tmp_path: Path) -> cli.Config:
    return cli.Config(
        accounts=(AccountRef(name="personal", apple_id="p@example.invalid", session_dir=tmp_path / "s1"),),
        period=cli.PeriodConfig(timezone="America/Chicago", book_year_start_month=4, book_year_start_day=1, default="last-month"),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog.sqlite",
        audit_log_dir=tmp_path / "audit",
        library_root=tmp_path / "library",
    )


def options(tmp_path: Path, **kwargs) -> ExportOptions:
    return ExportOptions(root=tmp_path / "Shutterfly export", **kwargs)


def exif_for(when: str = "2019:07:04 10:11:12", *, orientation: int | None = None, gps: bool = False) -> Image.Exif:
    exif = Image.Exif()
    exif[0x0110] = "iPhone"
    exif[0x0132] = when
    if orientation is not None:
        exif[0x0112] = orientation
    sub = exif.get_ifd(0x8769)
    sub[0x9003] = when
    sub[0x9004] = when
    if gps:
        block = exif.get_ifd(0x8825)
        block[1] = "N"
        block[2] = (41.0, 52.0, 30.0)
        block[3] = "W"
        block[4] = (87.0, 37.0, 15.0)
    return exif


def jpeg(seed: int, *, size: tuple[int, int] = (24, 16)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, (seed % 256, 80, 160)).save(out, format="JPEG", quality=90, exif=exif_for())
    return out.getvalue()


def heic() -> bytes:
    """A 64x32 synthetic HEIC: left half blue, right half red, EXIF orientation 6, capture dates and GPS.

    pi-heif only decodes, so the bytes come from a fixture file written once by an encoder.
    """
    return (Path(__file__).resolve().parents[1] / "fixtures" / "export_64x32_rot6_gps.heic").read_bytes()


def placed(
    catalog: Catalog,
    config: cli.Config,
    name: str,
    *,
    chosen: str = "2019-07-04T10:11:12",
    data: bytes | None = None,
    account: str = "personal",
    role: str = "original",
    asset: str | None = None,
    library_file: str | None = None,
) -> int:
    """A file in the library under its month with a high decision, through the journal as `place` leaves it.

    The library name is the default format's (`<stem>-<h8>.<ext>`, the suffix lower-cased) unless `library_file` gives one.
    """
    moment = datetime.fromisoformat(chosen)
    payload = data if data is not None else f"bytes of {name}".encode()
    sha = hashlib.sha256(payload).hexdigest()
    in_library = library_file or f"{Path(name).stem}-{sha[:8]}{Path(name).suffix.lower()}"
    dest = config.library_root / f"{moment.year:04d}" / f"{moment.month:02d}" / in_library
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(payload)
    staging = config.staging_root / account / name
    catalog.record(sha256=sha, path=str(staging), account=account, asset_id=asset or f"asset-{name}", byte_size=len(payload), role=role)
    copy = catalog.copy_for_path(str(staging))
    assert copy is not None and copy.id is not None
    placement_id = catalog.start_placement(file_id=copy.id, sha256=sha, source_path=str(staging), dest_path=dest.as_posix(), reason="high", chosen=chosen)
    catalog.record_placed(placement_id, file_id=copy.id, dest_path=dest.as_posix())
    catalog.set_placement_state(placement_id, PLACEMENT_DONE)
    catalog.record_dates([DateRow(file_id=copy.id, sha256=sha, confidence="high", chosen=chosen, source="exif", candidates_json=EXIF_SOURCE)])
    return copy.id


def staged(catalog: Catalog, config: cli.Config, name: str, *, chosen: str, confidence: str = "high") -> int:
    path = config.staging_root / "personal" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = f"staged {name}".encode()
    path.write_bytes(payload)
    sha = hashlib.sha256(payload).hexdigest()
    catalog.record(sha256=sha, path=str(path), account="personal", asset_id=f"asset-{name}", byte_size=len(payload))
    copy = catalog.copy_for_path(str(path))
    assert copy is not None and copy.id is not None
    catalog.record_dates([DateRow(file_id=copy.id, sha256=sha, confidence=confidence, chosen=chosen, source="exif", candidates_json=EXIF_SOURCE)])
    return copy.id


def set_aside(catalog: Catalog, config: cli.Config, file_id: int) -> None:
    """Move a placed file to the set-aside folder through the journal, as a consolidation does."""
    copy = catalog.copy_by_id(file_id)
    assert copy is not None
    source = Path(copy.path)
    dest = config.library_root / "set-aside" / "2026-10-25" / source.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(source.read_bytes())
    source.unlink()
    placement_id = catalog.start_placement(
        file_id=file_id, sha256=copy.sha256, source_path=copy.path, dest_path=dest.as_posix(), reason=PLACEMENT_REASON_SET_ASIDE, chosen="2019-07-04T10:11:12"
    )
    catalog.record_placed(placement_id, file_id=file_id, dest_path=dest.as_posix())
    catalog.set_placement_state(placement_id, PLACEMENT_DONE)


def snapshot(config: cli.Config) -> dict[str, str]:
    out: dict[str, str] = {}
    for root in (config.staging_root, config.library_root):
        if root.exists():
            for path in sorted(p for p in root.rglob("*")):
                out[path.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "dir"
    return out


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_year(catalog: Catalog, config: cli.Config) -> dict[str, int]:
    """One book year (April 2019 to March 2020) with a file of every exclusion class and two that go."""
    ids: dict[str, int] = {}
    ids["jpeg"] = placed(catalog, config, "IMG_0001.JPG", chosen="2019-07-04T10:11:12", data=jpeg(1))
    ids["late"] = placed(catalog, config, "IMG_0002.JPG", chosen="2020-03-31T23:30:00-05:00", data=jpeg(2))
    ids["screenshot"] = placed(catalog, config, "IMG_0003.PNG", chosen="2019-08-01T09:00:00")
    catalog.set_owner_kind(ids["screenshot"], "screenshot")
    ids["document"] = placed(catalog, config, "IMG_0004.JPG", chosen="2019-08-02T09:00:00")
    catalog.set_owner_kind(ids["document"], "document")
    ids["set_aside"] = placed(catalog, config, "IMG_0005.JPG", chosen="2019-08-03T09:00:00")
    set_aside(catalog, config, ids["set_aside"])
    ids["held"] = staged(catalog, config, "IMG_0006.JPG", chosen="2019-08-04T09:00:00", confidence="low")
    held_copy = catalog.copy_by_id(ids["held"])
    assert held_copy is not None
    catalog.hold_for_review(ReviewRow(file_id=ids["held"], sha256=held_copy.sha256, reason="low", confidence="low", candidates_json=EXIF_SOURCE))
    ids["owner"] = placed(catalog, config, "IMG_0007.JPG", chosen="2019-08-05T09:00:00")
    catalog.set_export_excluded(ids["owner"], True)
    ids["live_still"] = placed(catalog, config, "IMG_0008.JPG", chosen="2019-08-06T09:00:00", data=jpeg(8), asset="live-1")
    ids["live_video"] = placed(
        catalog, config, "IMG_0008.MOV", chosen="2019-08-06T09:00:00", role="complement", asset="live-1",
        library_file=f"IMG_0008-{hashlib.sha256(jpeg(8)).hexdigest()[:8]}.mov",
    )
    ids["staged_dup"] = staged(catalog, config, "IMG_0009.JPG", chosen="2019-08-07T09:00:00")
    dup_copy = catalog.copy_by_id(ids["staged_dup"])
    assert dup_copy is not None
    catalog.mark_duplicate(ids["staged_dup"], sha256=dup_copy.sha256, duplicate_of=ids["jpeg"], library_path="x")
    ids["same_bytes"] = placed(catalog, config, "IMG_0010.JPG", chosen="2019-09-01T09:00:00", data=jpeg(1), account="second")
    ids["keeper"] = placed(catalog, config, "IMG_0011.JPG", chosen="2019-10-01T09:00:00", data=jpeg(11))
    ids["variant"] = placed(catalog, config, "IMG_0011-small.JPG", chosen="2019-10-01T09:00:00", data=jpeg(12))
    keeper = catalog.copy_by_id(ids["keeper"])
    variant = catalog.copy_by_id(ids["variant"])
    assert keeper is not None and variant is not None
    members = [
        VariantMemberRow(sha256=keeper.sha256, group_id=0, file_id=ids["keeper"], distance=0, width=24, height=16, format="JPEG", byte_size=1),
        VariantMemberRow(sha256=variant.sha256, group_id=0, file_id=ids["variant"], distance=2, width=12, height=8, format="JPEG", byte_size=1),
    ]
    catalog.replace_variant_groups(dissolved=[], groups=[(None, keeper.sha256, ids["keeper"], 2, members)], settled=[])
    ids["unplaced"] = staged(catalog, config, "IMG_0012.JPG", chosen="2019-11-01T09:00:00")
    ids["next_year"] = placed(catalog, config, "IMG_0013.JPG", chosen="2020-04-01T09:00:00")
    ids["last_year"] = placed(catalog, config, "IMG_0014.JPG", chosen="2019-03-31T09:00:00")
    return ids


# ----------------------------------------------------------------------
# The plan
# ----------------------------------------------------------------------


def test_the_plan_lists_what_goes_and_every_exclusion_class_with_its_reason_and_writes_nothing(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        ids = build_year(catalog, config)
        before = snapshot(config)
        plan = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        going = {item.file_id for item in plan.items}
        assert going == {ids["jpeg"], ids["late"], ids["live_still"], ids["keeper"]}
        reasons = {item.file_id: item.reason for item in plan.excluded}
        assert reasons == {
            ids["screenshot"]: "screenshot",
            ids["document"]: "document",
            ids["set_aside"]: "set_aside",
            ids["held"]: "needs_review",
            ids["owner"]: "owner_excluded",
            ids["live_video"]: "live_photo_video",
            ids["staged_dup"]: "duplicate",
            ids["same_bytes"]: "duplicate",
            ids["variant"]: "variant_not_keeper",
            ids["unplaced"]: "not_in_library",
        }
        assert ids["next_year"] not in going | set(reasons) and ids["last_year"] not in going | set(reasons)
        assert plan.folders == [("Book year 2019-2020", "Book year 2019-2020")]
        assert plan.total_bytes == sum(int(catalog.copy_by_id(i).byte_size or 0) for i in going)  # type: ignore[union-attr]
        counts = plan.counts()
        assert counts["chosen"] == 4 and counts["excluded"] == 10 and counts["excluded_by_reason"]["duplicate"] == 2
        stream = io.StringIO()
        export.print_plan(plan, stream)
        text = stream.getvalue()
        assert "Book year 2019-2020/ (Book year 2019-2020): 4 to export, 10 excluded" in text
        assert f"out  #{ids['screenshot']} screenshot: a screenshot" in text
        assert "Nothing has been written." in text
    assert not (tmp_path / "Shutterfly export").exists()
    assert snapshot(config) == before


def test_the_late_march_photo_is_in_the_year_its_folder_says_and_named_like_the_library(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        ids = build_year(catalog, config)
        plan = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        by_id = {item.file_id: item for item in plan.items}
        late = by_id[ids["late"]]
        copy = catalog.copy_by_id(ids["late"])
        assert copy is not None
        assert late.relative == f"Book year 2019-2020/2020-03/IMG_0002-{copy.sha256[:8]}.jpg"
        assert late.conversion == CONVERSION_COPY
        assert [item.file_id for item in plan.items] == [ids["jpeg"], ids["live_still"], ids["keeper"], ids["late"]], "by capture date"
        again = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        assert [item.dest_path for item in again.items] == [item.dest_path for item in plan.items], "the same plan names every file the same way"


def test_names_are_collision_free_in_plan_order_and_past_a_name_another_export_wrote(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        a = placed(catalog, config, "A.JPG", chosen="2019-07-04T10:00:00", data=jpeg(1), library_file="IMG_0001-abcdef12.jpg")
        b = placed(catalog, config, "B.JPG", chosen="2019-07-05T10:00:00", data=jpeg(2), library_file="img_0001-abcdef12.jpg")
        c = placed(catalog, config, "C.JPG", chosen="2019-07-06T10:00:00", data=jpeg(3), library_file="IMG_0001-abcdef12.JPG")
        # Every file wants one name: the ordinal steps in plan order, case-folded.
        plan = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        names = [item.dest_path.name for item in plan.items]
        assert names == ["IMG_0001-abcdef12.jpg", "img_0001-abcdef12-2.jpg", "IMG_0001-abcdef12-3.JPG"]
        # A name an earlier export wrote from other bytes is not reused.
        first = plan.items[0]
        catalog.record_export_file(
            ExportFileRow(export_id=1, file_id=99, source_path="x", source_sha256="f" * 64, dest_path=first.dest_path.as_posix(), dest_sha256="0" * 64,
                          conversion=CONVERSION_COPY, capture_date=None, came_from="old", outcome=OUTCOME_WRITTEN)
        )
        moved = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        assert [item.dest_path.name for item in moved.items] == ["IMG_0001-abcdef12-2.jpg", "img_0001-abcdef12-3.jpg", "IMG_0001-abcdef12-4.JPG"]
        assert {item.file_id for item in moved.items} == {a, b, c}


def test_the_export_copy_carries_the_name_the_file_has_in_the_library_under_any_name_format(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        old = placed(catalog, config, "IMG_0001.JPG", chosen="2019-07-04T10:11:12", data=jpeg(1))
        custom = placed(
            catalog, config, "IMG_0002.JPG", chosen="2019-07-05T10:11:12", data=jpeg(2), library_file="20190705_101112_IMG_0002.jpg"
        )
        tied = placed(
            catalog, config, "IMG_0003.JPG", chosen="2019-07-06T10:11:12", data=jpeg(3), library_file="20190706_101112-3fa91c2e.jpg"
        )
        plan = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        by_id = {item.file_id: item for item in plan.items}
        for file_id in (old, custom, tied):
            copy = catalog.copy_by_id(file_id)
            assert copy is not None
            assert by_id[file_id].dest_path.name == Path(copy.path).name
        assert by_id[custom].relative == "Book year 2019-2020/2019-07/20190705_101112_IMG_0002.jpg"
        run_export(plan, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
        assert sorted(p.name for p in (tmp_path / "Shutterfly export" / "Book year 2019-2020" / "2019-07").glob("*.jpg")) == sorted(
            [Path(catalog.copy_by_id(i).path).name for i in (old, custom, tied)]  # type: ignore[union-attr]
        )


def test_folder_names_are_ones_windows_accepts() -> None:
    assert folder_name('Trip: "Hawaii" / 2019?') == "Trip_ _Hawaii_ _ 2019_"
    assert folder_name("CON") == "_CON"
    assert folder_name("Beach. ") == "Beach"
    assert folder_name("  ") == "Export"


# ----------------------------------------------------------------------
# Refusals
# ----------------------------------------------------------------------


def test_an_export_root_inside_or_around_the_library_or_staging_is_refused_and_nothing_is_written(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        build_year(catalog, config)
        before = snapshot(config)
        for root in (
            config.library_root,
            config.library_root / "exports",
            config.staging_root / "out",
            tmp_path,
            tmp_path / "library" / ".." / "library" / "x",
        ):
            with pytest.raises(ExportRefused, match="neither inside the other"):
                plan_export(ExportSelection(book_year=2019), ExportOptions(root=root), config=config, catalog=catalog)
        plan = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        plan.options = ExportOptions(root=config.library_root / "exports")
        sink = RecordingSink()
        with pytest.raises(ExportRefused):
            run_export(plan, catalog=catalog, sink=sink, stream=io.StringIO())
        assert sink.of("export.refused") and catalog.exports() == []
    assert snapshot(config) == before
    assert not (config.library_root / "exports").exists()
    with pytest.raises(ExportRefused):
        check_export_root(tmp_path / "a", library_root=tmp_path / "a" / "lib", staging_root=tmp_path / "s")


def test_a_selection_that_names_nothing_or_an_unknown_album_is_refused(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        with pytest.raises(ExportError, match="book year or at least one album"):
            plan_export(ExportSelection(), options(tmp_path), config=config, catalog=catalog)
        with pytest.raises(ExportError, match="no album named"):
            plan_export(ExportSelection(albums=("Nope",)), options(tmp_path), config=config, catalog=catalog)
        with pytest.raises(ExportError, match="ends before it starts"):
            plan_export(ExportSelection(book_year=2019, date_from=date(2019, 9, 1), date_to=date(2019, 8, 1)), options(tmp_path), config=config, catalog=catalog)


# ----------------------------------------------------------------------
# The run
# ----------------------------------------------------------------------


def test_the_run_copies_byte_for_byte_writes_the_manifest_and_history_and_leaves_the_library_unchanged(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        ids = build_year(catalog, config)
        before = snapshot(config)
        plan = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        sink = RecordingSink()
        stream = io.StringIO()
        report = run_export(plan, catalog=catalog, sink=sink, stream=stream)
        assert report.outcome == EXPORT_COMPLETE and report.exit_code == 0
        assert report.count(OUTCOME_WRITTEN) == 4
        for item in plan.items:
            assert item.dest_path.is_file() and sha(item.dest_path) == item.source_sha256
            assert not item.dest_path.with_name(item.dest_path.name + ".partial").exists()
        folder = tmp_path / "Shutterfly export" / "Book year 2019-2020"
        assert sorted(p.name for p in folder.iterdir()) == ["2019-07", "2019-08", "2019-10", "2020-03", "manifest.csv", "manifest.json"]
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["notice"] == MANIFEST_NOTICE and "does not prove" in manifest["notice"]
        assert manifest["export_id"] == report.export_id
        entries = {entry["file_id"]: entry for entry in manifest["files"]}
        assert set(entries) == {item.file_id for item in plan.items}
        jpeg_item = next(item for item in plan.items if item.file_id == ids["jpeg"])
        assert entries[ids["jpeg"]] == {
            "file_id": ids["jpeg"],
            "source_path": jpeg_item.source_path,
            "source_sha256": jpeg_item.source_sha256,
            "dest_path": jpeg_item.relative,
            "dest_sha256": jpeg_item.source_sha256,
            "conversion": "copy",
            "capture_date": "2019-07-04T10:11:12",
            "came_from": "Book year 2019-2020",
            "outcome": "written",
        }
        assert {e["file_id"]: e["reason"] for e in manifest["excluded"]}[ids["variant"]] == "variant_not_keeper"
        lines = (folder / "manifest.csv").read_text(encoding="utf-8").splitlines()
        assert lines[0] == f"# {MANIFEST_NOTICE}"
        rows = list(csv.DictReader(lines[1:]))
        assert len(rows) == 4 and {row["dest_sha256"] for row in rows} == {item.source_sha256 for item in plan.items}
        assert rows[0]["source_path"] and rows[0]["came_from"] == "Book year 2019-2020"
        history = catalog.exports()
        assert len(history) == 1
        row = history[0]
        assert row.outcome == EXPORT_COMPLETE and row.root == (tmp_path / "Shutterfly export").as_posix()
        assert row.selection["book_year"] == 2019 and row.options["include_live_video"] is False
        assert row.counts["written"] == 4 and row.counts["excluded"] == 10 and row.finished_at
        assert [line["outcome"] for line in sink.of("export.file")] == ["written"] * 4
        assert sink.of("export.started") and sink.of("export.finished")[0]["outcome"] == EXPORT_COMPLETE
        assert "does not prove an upload" in stream.getvalue()
    assert snapshot(config) == before, "the library and staging trees are byte-identical"


def test_a_rerun_skips_what_is_present_and_finishes_an_interrupted_run(tmp_path: Path, monkeypatch) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        build_year(catalog, config)
        before = snapshot(config)
        plan = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        real = export._export_one
        calls = {"n": 0}

        def dies_on_the_third(item, plan_, catalog_):
            calls["n"] += 1
            if calls["n"] == 3:
                raise KeyboardInterrupt
            return real(item, plan_, catalog_)

        monkeypatch.setattr(export, "_export_one", dies_on_the_third)
        with pytest.raises(KeyboardInterrupt):
            run_export(plan, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
        monkeypatch.setattr(export, "_export_one", real)
        assert catalog.exports()[0].outcome == EXPORT_FAILED
        done = [item.dest_path for item in plan.items[:2]]
        stamps = {path: path.stat().st_mtime_ns for path in done}
        rerun = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        assert [item.dest_path for item in rerun.items] == [item.dest_path for item in plan.items]
        report = run_export(rerun, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
        assert [r.outcome for r in report.results] == [OUTCOME_PRESENT, OUTCOME_PRESENT, OUTCOME_WRITTEN, OUTCOME_WRITTEN]
        assert all(path.stat().st_mtime_ns == stamps[path] for path in done), "a present file is not rewritten"
        # A destination edited after the export is the owner's: it is kept and the file goes to the next ordinal.
        edited = plan.items[0].dest_path
        edited.write_bytes(b"not the photo")
        third_plan = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        moved = third_plan.items[0].dest_path
        assert moved.name == edited.stem + "-2" + edited.suffix
        third = run_export(third_plan, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
        assert [r.outcome for r in third.results] == [OUTCOME_WRITTEN, OUTCOME_PRESENT, OUTCOME_PRESENT, OUTCOME_PRESENT]
        assert not third.results[0].replaced and sha(moved) == plan.items[0].source_sha256
        assert edited.read_bytes() == b"not the photo"
        assert [row.outcome for row in catalog.exports()] == [EXPORT_COMPLETE, EXPORT_COMPLETE, EXPORT_FAILED]
        manifest = json.loads((tmp_path / "Shutterfly export" / "Book year 2019-2020" / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["export_id"] == third.export_id and len(manifest["files"]) == 4
    assert snapshot(config) == before


def test_a_file_that_cannot_be_exported_fails_alone_and_the_run_is_incomplete(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        a = placed(catalog, config, "A.JPG", chosen="2019-07-04T10:00:00", data=jpeg(1))
        b = placed(catalog, config, "B.JPG", chosen="2019-07-05T10:00:00", data=jpeg(2))
        plan = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        # The library file changed after the plan was made.
        copy = catalog.copy_by_id(a)
        assert copy is not None
        source = Path(copy.path)
        original = source.read_bytes()
        source.write_bytes(b"changed")
        report = run_export(plan, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
        source.write_bytes(original)
        assert [r.outcome for r in report.results] == [OUTCOME_FAILED, OUTCOME_WRITTEN]
        assert "changed since the plan" in report.results[0].error
        assert not plan.items[0].dest_path.exists() and not plan.items[0].dest_path.with_name(plan.items[0].dest_path.name + ".partial").exists()
        assert report.outcome == EXPORT_INCOMPLETE and int(report.exit_code) == 3
        assert [row.file_id for row in catalog.export_files(report.export_id)] == [b]


def test_a_missing_library_file_is_excluded_by_the_plan(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        a = placed(catalog, config, "A.JPG", chosen="2019-07-04T10:00:00")
        copy = catalog.copy_by_id(a)
        assert copy is not None
        Path(copy.path).unlink()
        plan = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        assert [(e.file_id, e.reason) for e in plan.excluded] == [(a, "missing_on_disk")]


def test_live_photo_video_halves_go_only_when_asked_and_keep_the_stills_name(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        ids = build_year(catalog, config)
        still = catalog.copy_by_id(ids["live_still"])
        assert still is not None
        video = catalog.copy_by_id(ids["live_video"])
        assert video is not None
        catalog.record_dates([DateRow(file_id=ids["live_video"], sha256=video.sha256, confidence="high", chosen="2019-08-06T09:00:00", source="exif", candidates_json=EXIF_SOURCE, paired_with=ids["live_still"])])
        plan = plan_export(ExportSelection(book_year=2019), options(tmp_path, include_live_video=True), config=config, catalog=catalog)
        by_id = {item.file_id: item for item in plan.items}
        assert ids["live_video"] in by_id
        assert by_id[ids["live_video"]].dest_path.name == f"IMG_0008-{still.sha256[:8]}.mov"
        assert by_id[ids["live_still"]].dest_path.name == f"IMG_0008-{still.sha256[:8]}.jpg"


# ----------------------------------------------------------------------
# HEIC to JPEG
# ----------------------------------------------------------------------


@needs_heic
def test_a_heic_becomes_a_jpeg_with_its_dates_orientation_and_gps_read_back(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    data = heic()
    with Catalog(config.catalog_path) as catalog:
        file_id = placed(catalog, config, "IMG_0100.HEIC", chosen="2019-07-04T10:11:12", data=data)
        before = snapshot(config)
        plan = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        (item,) = plan.items
        source_sha = hashlib.sha256(data).hexdigest()
        assert item.conversion == CONVERSION_HEIC_TO_JPEG and item.dest_path.name == f"IMG_0100-{source_sha[:8]}.jpg"
        report = run_export(plan, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
        assert report.outcome == EXPORT_COMPLETE
        with Image.open(item.dest_path) as written:
            assert written.format == "JPEG"
            exif = written.getexif()
            assert exif.get_ifd(0x8769)[0x9003] == "2019:07:04 10:11:12"
            assert exif[0x0132] == "2019:07:04 10:11:12"
            gps = exif.get_ifd(0x8825)
            assert gps[1] == "N" and tuple(float(v) for v in gps[2]) == (41.0, 52.0, 30.0)
            assert gps[3] == "W" and tuple(float(v) for v in gps[4]) == (87.0, 37.0, 15.0)
            # Orientation 6 on a 64x32 picture: the pixels are turned upright
            # and the tag says 1, so the JPEG shows as the HEIC did.
            assert written.size == (32, 64) and exif.get(0x0112, 1) == 1
            top = written.convert("RGB").getpixel((16, 4))
            assert top[2] > 150 and top[0] < 100, "the left half of the sideways picture is now the top"
        with Image.open(io.BytesIO(data)) as source:
            assert carried_metadata(source.getexif()) == carried_metadata(Image.open(item.dest_path).getexif())
        (row,) = catalog.export_files(report.export_id)
        assert row.conversion == CONVERSION_HEIC_TO_JPEG and row.source_sha256 == source_sha and row.dest_sha256 == sha(item.dest_path)
        manifest = json.loads((tmp_path / "Shutterfly export" / "Book year 2019-2020" / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["files"][0]["conversion"] == "heic_to_jpeg" and manifest["files"][0]["source_sha256"] == source_sha
        # A rerun finds the converted file by the hash this export recorded.
        stamp = item.dest_path.stat().st_mtime_ns
        again = run_export(plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog), catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
        assert [r.outcome for r in again.results] == [OUTCOME_PRESENT] and item.dest_path.stat().st_mtime_ns == stamp
        assert file_id == row.file_id
    assert snapshot(config) == before


def test_without_a_heic_decoder_the_conversion_fails_with_the_reason_and_writes_nothing(tmp_path: Path, monkeypatch) -> None:
    import photoflow.thumbnails as thumbnails

    monkeypatch.setattr(thumbnails, "HEIC_SUPPORTED", False)
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        placed(catalog, config, "IMG_0100.HEIC", chosen="2019-07-04T10:11:12", data=b"\x00\x00\x00\x18ftypheic not really")
        plan = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        report = run_export(plan, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
        assert report.results[0].outcome == OUTCOME_FAILED and "no HEIC decoder" in report.results[0].error
        assert not plan.items[0].dest_path.exists() and report.outcome == EXPORT_INCOMPLETE


# ----------------------------------------------------------------------
# Albums and events
# ----------------------------------------------------------------------


def test_albums_and_events_export_into_their_own_folders_once_each_and_cut_by_a_book_year_and_dates(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        a = placed(catalog, config, "A.JPG", chosen="2019-07-04T10:00:00", data=jpeg(1))
        b = placed(catalog, config, "B.JPG", chosen="2019-07-05T10:00:00", data=jpeg(2))
        c = placed(catalog, config, "C.JPG", chosen="2021-01-01T10:00:00", data=jpeg(3))
        shot = placed(catalog, config, "D.PNG", chosen="2019-07-06T10:00:00")
        catalog.set_owner_kind(shot, "screenshot")
        trip = catalog.create_album("Trip: Hawaii", ALBUM_KIND_USER)
        party = catalog.create_album("Birthday party", ALBUM_KIND_EVENT)
        for file_id in (a, c, shot):
            catalog.add_album_member(trip.id, file_id)
        for file_id in (a, b):
            catalog.add_album_member(party.id, file_id)
        before = snapshot(config)
        plan = plan_export(ExportSelection(albums=("Trip: Hawaii", f"#{party.id}")), options(tmp_path), config=config, catalog=catalog)
        assert plan.folders == [("Trip_ Hawaii", "Trip: Hawaii"), ("Birthday party", "Birthday party")]
        assert [(item.file_id, item.folder) for item in plan.items] == [(a, "Trip_ Hawaii"), (c, "Trip_ Hawaii"), (b, "Birthday party")]
        assert [(e.file_id, e.reason, e.came_from) for e in plan.excluded] == [(shot, "screenshot", "Trip: Hawaii")]
        report = run_export(plan, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
        assert report.outcome == EXPORT_COMPLETE
        root = tmp_path / "Shutterfly export"
        for folder, came_from, count in (("Trip_ Hawaii", "Trip: Hawaii", 2), ("Birthday party", "Birthday party", 1)):
            manifest = json.loads((root / folder / "manifest.json").read_text(encoding="utf-8"))
            assert manifest["came_from"] == came_from and len(manifest["files"]) == count
            assert all(entry["came_from"] == came_from for entry in manifest["files"])
        cut = plan_export(ExportSelection(book_year=2019, albums=("Trip: Hawaii",)), options(tmp_path), config=config, catalog=catalog)
        assert [item.file_id for item in cut.items] == [a]
        ranged = plan_export(ExportSelection(albums=(f"#{party.id}",), date_from=date(2019, 7, 5), date_to=date(2019, 7, 5)), options(tmp_path), config=config, catalog=catalog)
        assert [item.file_id for item in ranged.items] == [b]
    assert snapshot(config) == before


# ----------------------------------------------------------------------
# The owner's flag, the schema
# ----------------------------------------------------------------------


def test_exclude_and_include_set_the_flag_audited_and_refuse_an_unknown_id_changing_nothing(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        a = placed(catalog, config, "A.JPG", chosen="2019-07-04T10:00:00")
        sink = RecordingSink()
        stream = io.StringIO()
        assert set_excluded([a, a], True, catalog=catalog, sink=sink, stream=stream) == 1
        assert catalog.export_excluded_ids() == {a}
        assert set_excluded([a], True, catalog=catalog, sink=sink, stream=stream) == 0
        assert "(already)" in stream.getvalue()
        with pytest.raises(ExportError, match="no file with id 999"):
            set_excluded([a, 999], False, catalog=catalog, sink=sink, stream=stream)
        assert catalog.export_excluded_ids() == {a}
        assert set_excluded([a], False, catalog=catalog, sink=sink, stream=stream) == 1
        assert catalog.export_excluded_ids() == set()
        assert [(e["file_id"], e["excluded"], e["changed"]) for e in sink.of("export.exclusion")] == [(a, True, True), (a, True, False), (a, False, True)]


def test_a_fresh_catalog_has_the_export_tables_and_a_v17_catalog_is_migrated_with_a_backup(tmp_path: Path) -> None:
    db = tmp_path / "catalog.sqlite"
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION == 28
    raw = sqlite3.connect(db)
    for table in ("person_faces", "people", "faces", "face_scans", "exports", "export_files", "export_exclusions"):
        raw.execute(f"DROP TABLE {table}")
    for table in ("ai_connection_models", "ai_connections", "ai_preferences", "ai_settings"):
        raw.execute(f"DROP TABLE {table}")
    raw.execute("DELETE FROM schema_version")
    raw.execute("INSERT INTO schema_version (version) VALUES (17)")
    raw.commit()
    raw.close()
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION and catalog.exports() == [] and catalog.export_excluded_ids() == set()
    backup = tmp_path / "catalog.sqlite.bak-v17"
    old = sqlite3.connect(backup)
    assert old.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 17
    assert "exports" not in {row[0] for row in old.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    old.close()


# ----------------------------------------------------------------------
# The config and the console
# ----------------------------------------------------------------------

CONFIG_TEMPLATE = """
[paths]
staging_root = "{root}/staging"
catalog = "{root}/catalog.sqlite"
audit_log_dir = "{root}/logs"
library_root = "{root}/library"
{export}
[period]
timezone = "America/Chicago"
default = "last-month"
[library]
book_year_start = "04-01"
[[accounts]]
name = "personal"
apple_id = "someone@example.invalid"
session_dir = "{root}/sessions/personal"
"""


def write_config(tmp_path: Path, export_line: str = "") -> Path:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TEMPLATE.format(root=tmp_path.as_posix(), export=export_line), encoding="utf-8")
    return path


def test_the_export_root_is_optional_with_a_default_beside_staging_and_refused_inside_the_library(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path))
    assert config.export_root is None and export.export_root_for(config) == tmp_path / "Shutterfly export"
    given = load_config(write_config(tmp_path, f'export_root = "{tmp_path.as_posix()}/books"'))
    assert export.export_root_for(given) == tmp_path / "books"
    for line in (f'export_root = "{tmp_path.as_posix()}/library/books"', f'export_root = "{tmp_path.as_posix()}/staging"', 'export_root = ""'):
        with pytest.raises(ConfigError, match="export_root"):
            load_config(write_config(tmp_path, line))
    example = Path(__file__).resolve().parents[2] / "config" / "config.example.toml"
    assert load_config(example).export_root is not None


def test_the_export_subcommands_through_main(tmp_path: Path) -> None:
    config_path = write_config(tmp_path)
    config = load_config(config_path)
    with Catalog(config.catalog_path) as catalog:
        a = placed(catalog, config, "A.JPG", chosen="2019-07-04T10:00:00", data=jpeg(1))
        b = placed(catalog, config, "B.JPG", chosen="2019-07-05T10:00:00", data=jpeg(2))
    before = snapshot(config)

    def run(*argv: str) -> tuple[int, str]:
        stream = io.StringIO()
        code = main(["--log-level", "detailed", "--config", str(config_path), *argv], stream=stream)
        return code, stream.getvalue()

    code, text = run("export", "history")
    assert code == 0 and "no exports yet" in text
    code, text = run("export", "exclude", "--ids", str(b))
    assert code == 0 and f"#{b} left out of exports" in text
    code, text = run("export", "plan", "--book-year", "2019")
    assert code == 0 and "1 file to export" in text and f"out  #{b} owner_excluded" in text
    assert not (tmp_path / "Shutterfly export").exists()
    code, text = run("export", "include", "--ids", str(b))
    assert code == 0 and "back in exports" in text
    code, text = run("export", "run", "--book-year", "2019")
    assert code == 0 and "2 written, 0 already present, 0 failed" in text
    code, text = run("export", "run", "--book-year", "2019")
    assert code == 0 and "0 written, 2 already present" in text
    code, text = run("export", "history")
    assert code == 0 and text.count("complete: book year 2019") == 2 and ("CST" in text or "CDT" in text)
    code, text = run("export", "plan")
    assert code == 1 and "needs a book year" in text
    code, text = run("export", "exclude", "--ids", "999")
    assert code == 1 and "no file with id 999" in text
    code, text = run("export", "plan", "--book-year", "2019", "--from", "July 4")
    assert code == 1 and "YYYY-MM-DD" in text
    audit = "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "logs").rglob("*.jsonl"))
    events = [json.loads(line) for line in audit.splitlines() if line.strip()]
    outcomes = [e["outcome"] for e in events if e["event"] == "export.file"]
    assert outcomes == ["written", "written", "present", "present"]
    assert [e["file_id"] for e in events if e["event"] == "export.exclusion"] == [b, b]
    assert snapshot(config) == before
    assert a != b


def test_sync_never_exports(tmp_path: Path) -> None:
    import photoflow.sync as sync

    source = Path(sync.__file__).read_text(encoding="utf-8")
    assert "photoflow.export" not in source and "run_export" not in source and "plan_export" not in source


def test_a_local_sources_live_photo_video_half_is_known_by_its_pairing_and_left_out(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        still = placed(catalog, config, "IMG_0100.JPG", chosen="2019-07-04T10:00:00", data=jpeg(1), account="onedrive")
        video = placed(catalog, config, "IMG_0100.MOV", chosen="2019-07-04T10:00:00", account="onedrive")
        copy = catalog.copy_by_id(video)
        assert copy is not None and copy.role == "original"
        catalog.record_dates([DateRow(file_id=video, sha256=copy.sha256, confidence="high", chosen="2019-07-04T10:00:00", source="exif", candidates_json=EXIF_SOURCE, paired_with=still)])
        plan = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        assert [item.file_id for item in plan.items] == [still]
        assert [(e.file_id, e.reason) for e in plan.excluded] == [(video, "live_photo_video")]
        asked = plan_export(ExportSelection(book_year=2019), options(tmp_path, include_live_video=True), config=config, catalog=catalog)
        assert {item.file_id for item in asked.items} == {still, video}


def test_a_file_marked_unwanted_after_an_export_is_removed_from_the_folder_by_the_next_run(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        a = placed(catalog, config, "A.JPG", chosen="2019-07-04T10:00:00", data=jpeg(1), library_file="IMG_0001-abcdef12.jpg")
        b = placed(catalog, config, "B.JPG", chosen="2019-07-05T10:00:00", data=jpeg(2), library_file="img_0001-abcdef12.jpg")
        c = placed(catalog, config, "C.JPG", chosen="2019-07-06T10:00:00", data=jpeg(3), library_file="IMG_0001-abcdef12.JPG")
        before = snapshot(config)
        first = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        run_export(first, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
        dest = {item.file_id: item.dest_path for item in first.items}
        catalog.set_export_excluded(b, True)
        catalog.set_export_excluded(c, True)
        # The owner edited c's export copy by hand: it is no longer what PhotoFlow wrote, so it is kept.
        dest[c].write_bytes(b"edited by hand")
        stray = dest[a].parent / "notes.txt"
        stray.write_text("mine", encoding="utf-8")
        plan = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        assert [s.dest_path for s in plan.stale] == [dest[b], dest[c]]
        stream = io.StringIO()
        export.print_plan(plan, stream)
        assert "the run removes it" in stream.getvalue() and "2 files from an earlier export to remove" in stream.getvalue()
        sink = RecordingSink()
        report = run_export(plan, catalog=catalog, sink=sink, stream=io.StringIO())
        assert [(s.dest_path, outcome) for s, outcome in report.removed] == [(dest[b], "removed"), (dest[c], "kept")]
        assert not dest[b].exists() and dest[c].read_bytes() == b"edited by hand" and stray.exists() and dest[a].exists()
        assert [e["outcome"] for e in sink.of("export.file") if e.get("stale")] == ["removed", "kept"]
        manifest = json.loads((tmp_path / "Shutterfly export" / "Book year 2019-2020" / "manifest.json").read_text(encoding="utf-8"))
        assert [entry["file_id"] for entry in manifest["files"]] == [a]
        assert report.counts()["removed"] == 1
        again = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        assert [s.dest_path for s in again.stale] == [dest[c]], "only the kept file is still listed"
    assert snapshot(config) == before


def test_a_link_at_a_temporary_name_never_writes_through_into_the_library(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        placed(catalog, config, "A.JPG", chosen="2019-07-04T10:00:00", data=jpeg(1))
        b = placed(catalog, config, "B.JPG", chosen="2019-07-05T10:00:00", data=jpeg(2))
        before = snapshot(config)
        plan = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        first, second = plan.items
        b_path = Path(next(item.source_path for item in plan.items if item.file_id == b))
        first.dest_path.parent.mkdir(parents=True, exist_ok=True)
        # A symlink at A's temporary name and a hard link at B's, both to B's library file.
        first.dest_path.with_name(first.dest_path.name + ".partial").symlink_to(b_path)
        (second.dest_path.with_name(second.dest_path.name + ".partial")).hardlink_to(b_path)
        folder = tmp_path / "Shutterfly export" / "Book year 2019-2020"
        (folder / "manifest.json.partial").symlink_to(b_path)
        report = run_export(plan, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
        assert report.outcome == EXPORT_COMPLETE and report.count(OUTCOME_WRITTEN) == 2
        assert all(sha(item.dest_path) == item.source_sha256 for item in plan.items)
        assert json.loads((folder / "manifest.json").read_text(encoding="utf-8"))["export_id"] == report.export_id
    assert snapshot(config) == before, "the library file behind the links is unchanged"


def test_a_file_no_export_wrote_at_a_planned_name_is_kept_and_the_next_ordinal_is_used(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        placed(catalog, config, "A.JPG", chosen="2019-07-04T10:00:00", data=jpeg(1))
        before = snapshot(config)
        first = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        taken = first.items[0].dest_path
        taken.parent.mkdir(parents=True, exist_ok=True)
        taken.write_bytes(b"the owner's own file")
        plan = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        dest = plan.items[0].dest_path
        assert dest != taken and dest.name == taken.stem + "-2" + taken.suffix
        report = run_export(plan, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
        assert report.outcome == EXPORT_COMPLETE
        assert taken.read_bytes() == b"the owner's own file" and sha(dest) == plan.items[0].source_sha256
        # A rerun keeps the name it wrote and finds it present.
        again = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        assert again.items[0].dest_path == dest
        assert [r.outcome for r in run_export(again, catalog=catalog, sink=RecordingSink(), stream=io.StringIO()).results] == [OUTCOME_PRESENT]
        # A file put at the name between plan and run is kept and that file fails.
        late = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        dest.unlink()
        catalog.conn.execute("DELETE FROM export_files")
        dest.write_bytes(b"arrived after the plan")
        result = run_export(late, catalog=catalog, sink=RecordingSink(), stream=io.StringIO()).results[0]
        assert result.outcome == "failed" and dest.read_bytes() == b"arrived after the plan"
    assert snapshot(config) == before


def test_a_run_that_exports_nothing_still_writes_this_generations_manifest(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        a = placed(catalog, config, "A.JPG", chosen="2019-07-04T10:00:00", data=jpeg(1))
        b = placed(catalog, config, "B.JPG", chosen="2019-07-05T10:00:00", data=jpeg(2))
        folder = tmp_path / "Shutterfly export" / "Book year 2019-2020"
        run_export(plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog), catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
        catalog.set_export_excluded(a, True)
        catalog.set_export_excluded(b, True)
        report = run_export(plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog), catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
        assert report.outcome == EXPORT_COMPLETE and report.counts()["removed"] == 2
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["export_id"] == report.export_id and manifest["files"] == []
        assert sorted(e["file_id"] for e in manifest["excluded"]) == [a, b]
        lines = (folder / "manifest.csv").read_text(encoding="utf-8").splitlines()
        assert lines[0] == f"# {MANIFEST_NOTICE}" and len(lines) == 2
    # A first export with every file excluded has its manifest too.
    other = tmp_path / "second"
    other.mkdir()
    config2 = make_config(other)
    with Catalog(config2.catalog_path) as catalog:
        c = placed(catalog, config2, "C.JPG", chosen="2019-07-04T10:00:00", data=jpeg(3))
        catalog.set_export_excluded(c, True)
        report = run_export(plan_export(ExportSelection(book_year=2019), options(other), config=config2, catalog=catalog), catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
        manifest = json.loads((other / "Shutterfly export" / "Book year 2019-2020" / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["export_id"] == report.export_id and [e["file_id"] for e in manifest["excluded"]] == [c]


def test_stop_during_export_keeps_verified_copy_audit_and_manifest(tmp_path, monkeypatch):
    from threading import Event
    from photoflow import export as module
    from photoflow.stop import stopping_with
    flag = Event()
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        build_year(catalog, config)
        before = snapshot(config)
        plan = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        original = module._copy_bytes

        def stop_inside(*args, **kwargs):
            original(*args, **kwargs)
            flag.set()

        monkeypatch.setattr(module, "_copy_bytes", stop_inside)
        sink = RecordingSink()
        with stopping_with(flag):
            report = run_export(plan, catalog=catalog, sink=sink, stream=io.StringIO())
        assert report.outcome == "stopped"
        assert len(report.results) == 1
        item = report.results[0].item
        assert sha(item.dest_path) == item.source_sha256
        assert len(catalog.export_files(report.export_id)) == 1
        assert not list(plan.root.rglob("*.partial"))
        assert list(plan.root.rglob("manifest.json"))
        assert snapshot(config) == before
        assert any(name == "export.file" for name, _ in sink.events)
        monkeypatch.setattr(module, "_copy_bytes", original)
        resumed = run_export(plan, catalog=catalog, sink=sink, stream=io.StringIO())
        assert resumed.outcome == EXPORT_COMPLETE
        assert resumed.count(OUTCOME_PRESENT) == 1


def test_the_export_screen_state_is_built_from_a_real_config_and_catalog(tmp_path: Path) -> None:
    from photoflow.gui.export_model import build_export_state

    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        build_year(catalog, config)
        state = build_export_state(config, catalog)
        elsewhere = build_export_state(config, catalog, override_root=tmp_path / "elsewhere")

    assert state.state == "normal"
    assert state.root == export.export_root_for(config)
    assert [by["year"] for by in state.book_years] == [2020, 2019, 2018]
    assert state.selected_book_year == 2020
    assert state.plan is not None and state.plan.items
    assert elsewhere.state == "normal" and elsewhere.root == tmp_path / "elsewhere"


def test_a_plan_that_cannot_be_worked_out_is_explained_not_shown_as_an_empty_selection(tmp_path: Path, monkeypatch) -> None:
    from photoflow.gui import export_model as screen

    def refuse(*args, **kwargs):
        raise ExportRefused("the library folder is unreadable")

    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        build_year(catalog, config)
        monkeypatch.setattr(screen, "plan_export", refuse)
        state = screen.build_export_state(config, catalog)

    assert state.state == "normal" and state.plan is None
    assert state.plan_error == "This photo book could not be worked out. Try another choice."
    assert "unreadable" not in state.plan_error and "export" not in state.plan_error.lower()


def test_earlier_exports_show_their_size_and_the_book_year_words_follow_the_configured_start(tmp_path: Path) -> None:
    from dataclasses import replace

    from photoflow.gui.export_model import build_export_state

    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        build_year(catalog, config)
        plan = plan_export(ExportSelection(book_year=2019), options(tmp_path), config=config, catalog=catalog)
        run_export(plan, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
        state = build_export_state(config, catalog, override_root=tmp_path / "Shutterfly export")
        calendar = build_export_state(
            replace(config, period=replace(config.period, book_year_start_month=1, book_year_start_day=1)), catalog
        )

    assert state.history and state.history[0]["summary"] == "4 photos"
    assert {by["year"]: by["words"] for by in state.book_years}[2019] == "April 2019 to March 2020"
    assert {by["year"]: by["words"] for by in calendar.book_years}[2019] == "January 2019 to December 2019"


def test_the_pickers_choices_survive_an_unusable_folder(tmp_path: Path) -> None:
    from photoflow.gui.export_model import build_export_state

    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        state = build_export_state(
            config,
            catalog,
            selected_mode="albums",
            selected_album_names=["Lake"],
            leave_out_screenshots=False,
            convert_heic=False,
            override_root=config.library_root / "inside",
        )
        empty = build_export_state(config, catalog, selected_mode="albums", include_live_video=True)

    assert state.state == "folder_error"
    assert state.selected_mode == "albums" and state.selected_album_names == ["Lake"]
    assert state.leave_out_screenshots is False and state.convert_heic is False
    assert empty.state == "empty" and empty.selected_mode == "albums" and empty.include_live_video is True
