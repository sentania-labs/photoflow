"""`[library] name_format`: the token template, its validation, and placement under it."""

from __future__ import annotations

import dataclasses
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from photoflow.cli import ConfigError, load_config
from photoflow.gui.config_writer import update_config_dict
from photoflow.naming import (
    DEFAULT_NAME_FORMAT,
    NAME_PRESETS,
    NameFormatError,
    has_id,
    ordinal_name,
    render_name,
    validate_name_format,
)
from photoflow.place import local_moment
from synthetic_media import heic_bytes, mov_bytes, tiff_bytes

from test_place import (  # noqa: F401  (fixtures and helpers)
    AGREEING_EXIF,
    AGREEING_QT,
    calculate_hash_bytes,
    catalog,
    config,
    copies,
    dates,
    high_heic,
    library_files,
    place,
    stage,
    write_config,
)

CHICAGO = ZoneInfo("America/Chicago")
MOMENT = datetime(2025, 7, 4, 14, 32, 9)


def named(config, fmt: str):
    return dataclasses.replace(config, name_format=fmt)


def render(fmt: str, **overrides) -> str:
    values = dict(stem="IMG_4821", source="primary", fingerprint="3fa91c2e", moment=MOMENT)
    values.update(overrides)
    return render_name(fmt, **values)


# ----------------------------------------------------------------------
# Tokens
# ----------------------------------------------------------------------


def test_the_default_is_the_old_stem_and_fingerprint_name() -> None:
    assert DEFAULT_NAME_FORMAT == "{stem}-{id}"
    assert render(DEFAULT_NAME_FORMAT) == "IMG_4821-3fa91c2e"
    assert NAME_PRESETS[0][1] == DEFAULT_NAME_FORMAT


def test_every_token_renders() -> None:
    assert render("{year}-{month}-{day}-{hour}-{minute}-{second}") == "2025-07-04-14-32-09"
    assert render("{date}_{time}") == "20250704_143209"
    assert render("{source}_{stem}_{id}") == "primary_IMG_4821_3fa91c2e"
    assert [render(fmt) for _, fmt in NAME_PRESETS] == [
        "IMG_4821-3fa91c2e",
        "20250704_143209_IMG_4821",
        "20250704_143209",
    ]


def test_the_result_is_sanitised_to_the_safe_character_set() -> None:
    assert render("{date} {time} {source}", source="Mom & Dad's phone") == "20250704_143209_Mom___Dad_s_phone"
    assert render("..{stem}..") == "IMG_4821"
    assert render("{date}:{time}") == "20250704_143209"


def test_a_date_only_value_reads_as_midnight() -> None:
    assert render("{date}_{time}", moment=local_moment("2025-07-04", CHICAGO)) == "20250704_000000"


# ----------------------------------------------------------------------
# Time zone and DST
# ----------------------------------------------------------------------


def test_an_instant_is_read_in_the_configured_zone_and_a_wall_clock_as_written() -> None:
    assert render("{date}_{time}", moment=local_moment("2025-07-04T19:32:09+00:00", CHICAGO)) == "20250704_143209"
    assert render("{date}_{time}", moment=local_moment("2025-07-04T19:32:09+00:00", ZoneInfo("Asia/Tokyo"))) == "20250705_043209"
    assert render("{date}_{time}", moment=local_moment("2025-07-04T14:32:09", CHICAGO)) == "20250704_143209"
    # 03:00 UTC on May 1 is 22:00 on April 30 in Chicago: the date token follows the folder.
    assert render("{date}_{time}", moment=local_moment("2025-05-01T03:00:00+00:00", CHICAGO)) == "20250430_220000"


def test_dst_spring_forward_skips_the_missing_hour() -> None:
    # 2025-03-09: 02:00 CST jumps to 03:00 CDT.
    before = local_moment("2025-03-09T07:59:59+00:00", CHICAGO)
    after = local_moment("2025-03-09T08:00:00+00:00", CHICAGO)
    assert render("{time}", moment=before) == "015959"
    assert render("{time}", moment=after) == "030000"


def test_dst_fall_back_repeats_a_wall_clock_so_two_instants_share_a_base_name() -> None:
    # 2025-11-02: 01:30 happens twice, 06:30 UTC (CDT) and 07:30 UTC (CST).
    first = render("{date}_{time}", moment=local_moment("2025-11-02T06:30:00+00:00", CHICAGO))
    second = render("{date}_{time}", moment=local_moment("2025-11-02T07:30:00+00:00", CHICAGO))
    assert first == second == "20251102_013000"
    # The identifier tells the two apart, deterministically.
    assert ordinal_name(first, "aaaa1111", ".jpg", 2, with_id=False) == "20251102_013000-aaaa1111.jpg"
    assert ordinal_name(second, "bbbb2222", ".jpg", 2, with_id=False) == "20251102_013000-bbbb2222.jpg"


def test_the_ordinal_ladder() -> None:
    assert [ordinal_name("b", "ff00ff00", ".jpg", n, with_id=True) for n in (1, 2, 3)] == ["b.jpg", "b-2.jpg", "b-3.jpg"]
    assert [ordinal_name("b", "ff00ff00", ".jpg", n, with_id=False) for n in (1, 2, 3, 4)] == [
        "b.jpg",
        "b-ff00ff00.jpg",
        "b-ff00ff00-2.jpg",
        "b-ff00ff00-3.jpg",
    ]


# ----------------------------------------------------------------------
# Validation
# ----------------------------------------------------------------------


@pytest.mark.parametrize("fmt", [fmt for _, fmt in NAME_PRESETS] + ["{source}-{date}-{id}", "{year}{month}{day}-{stem}"])
def test_good_formats_validate(fmt: str) -> None:
    assert validate_name_format(fmt) == fmt


@pytest.mark.parametrize(
    "fmt, why",
    [
        ("", "empty"),
        ("   ", "empty"),
        ("{date}/{time}", "separator"),
        ("{date}\\{time}", "separator"),
        ("{date}_{when}", "unknown"),
        ("{date}_{time", "brace"),
        ("{date}}", "brace"),
        ("photo", "token"),
        ("{date}" + "x" * 130, "longer"),
        ("{date}\n{time}", "control"),
    ],
)
def test_bad_formats_are_refused(fmt: str, why: str) -> None:
    with pytest.raises(NameFormatError, match=why):
        validate_name_format(fmt)


def test_config_loads_validates_and_defaults(tmp_path: Path) -> None:
    path = write_config(tmp_path)
    assert load_config(path).name_format == DEFAULT_NAME_FORMAT
    path.write_text(path.read_text() + '\n[library]\nname_format = "{date}_{time}"\n', encoding="utf-8")
    assert load_config(path).name_format == "{date}_{time}"
    path.write_text(path.read_text().replace("{date}_{time}", "{date}/{time}"), encoding="utf-8")
    with pytest.raises(ConfigError, match=r"\[library\] name_format"):
        load_config(path)


def test_the_writer_keeps_the_default_out_of_the_file_and_writes_a_choice(config) -> None:
    assert "library" not in update_config_dict({}, config)
    written = update_config_dict({}, named(config, "{date}_{time}"))
    assert written["library"] == {"name_format": "{date}_{time}"}
    back = update_config_dict({"library": {"name_format": "{date}_{time}"}}, config)
    assert back["library"] == {"name_format": DEFAULT_NAME_FORMAT}
    assert has_id(DEFAULT_NAME_FORMAT)


# ----------------------------------------------------------------------
# Placement under a format
# ----------------------------------------------------------------------


def test_a_date_time_and_original_name_format_names_the_placed_file(config, catalog) -> None:
    cfg = named(config, "{date}_{time}_{stem}")
    stage(cfg, catalog, {"A": high_heic()})
    dates(cfg, catalog)
    place(cfg, catalog)
    assert [p.relative_to(cfg.library_root).as_posix() for p in library_files(cfg)] == ["2025/04/20250412_070000_IMG_A.heic"]
    assert copies(catalog)[("A", "original")].path == library_files(cfg)[0].as_posix()


def test_a_format_without_the_id_appends_it_to_the_later_of_two_different_files(config, catalog) -> None:
    cfg = named(config, "{date}_{time}")
    first = high_heic("CID-A")
    second = high_heic("CID-B")
    stage(cfg, catalog, {"A": first, "B": second})
    dates(cfg, catalog)
    place(cfg, catalog)
    names = sorted(p.name for p in library_files(cfg))
    # The file with the lower hash keeps the plain name, whichever was downloaded first.
    low, high = sorted([("A", first), ("B", second)], key=lambda item: calculate_hash_bytes(item[1]))
    assert names == sorted(["20250412_070000.heic", f"20250412_070000-{calculate_hash_bytes(high[1])[:8]}.heic"])
    assert copies(catalog)[(low[0], "original")].path.endswith("/20250412_070000.heic")


def test_a_dry_run_previews_the_names_the_real_run_gives_colliding_files(config, catalog) -> None:
    cfg = named(config, "{date}_{time}")
    stage(cfg, catalog, {"A": high_heic("CID-A"), "B": high_heic("CID-B")})
    dates(cfg, catalog)
    _, preview, _ = place(cfg, catalog, dry_run=True)
    previewed = sorted(Path(f["dest_path"]).name for f in preview.of("place.item"))
    assert len(set(previewed)) == 2
    place(cfg, catalog)
    assert previewed == sorted(p.name for p in library_files(cfg))


def test_a_rerun_computes_the_same_names_and_makes_no_second_copy(config, catalog) -> None:
    cfg = named(config, "{date}_{time}")
    stage(cfg, catalog, {"A": high_heic("CID-A"), "B": high_heic("CID-B")})
    dates(cfg, catalog)
    place(cfg, catalog)
    before = library_files(cfg)
    report, sink, _ = place(cfg, catalog)
    assert report.placed == 0 and library_files(cfg) == before
    # A re-download of the same assets lands on the same library copies.
    stage(cfg, catalog, {"A": high_heic("CID-A"), "B": high_heic("CID-B")})
    dates(cfg, catalog)
    place(cfg, catalog)
    assert library_files(cfg) == before
    assert catalog.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 2


def test_collision_naming_is_deterministic_across_fresh_libraries(tmp_path: Path) -> None:
    results = []
    for run in ("one", "two"):
        root = tmp_path / run
        root.mkdir()
        cfg = named(load_config(write_config(root)), "{date}_{time}")
        with __import__("photoflow.catalog", fromlist=["Catalog"]).Catalog(cfg.catalog_path) as cat:
            stage(cfg, cat, {"A": high_heic("CID-A"), "B": high_heic("CID-B"), "C": high_heic("CID-C")})
            dates(cfg, cat)
            place(cfg, cat)
            results.append([p.name for p in library_files(cfg)])
    assert results[0] == results[1] and len(set(results[0])) == 3


def test_a_stranger_at_both_candidates_steps_to_the_id_ordinal(config, catalog) -> None:
    cfg = named(config, "{date}_{time}")
    data = high_heic()
    h8 = calculate_hash_bytes(data)[:8]
    folder = cfg.library_root / "2025" / "04"
    folder.mkdir(parents=True)
    (folder / "20250412_070000.heic").write_bytes(b"not ours")
    (folder / f"20250412_070000-{h8}.heic").write_bytes(b"not ours either")
    stage(cfg, catalog, {"A": data})
    dates(cfg, catalog)
    place(cfg, catalog)
    assert (folder / f"20250412_070000-{h8}-2.heic").read_bytes() == data
    assert (folder / "20250412_070000.heic").read_bytes() == b"not ours"


def test_live_photo_halves_share_one_name_under_a_custom_format(config, catalog) -> None:
    cfg = named(config, "{date}_{time}")
    still = high_heic("CID-1")
    video = mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-1")
    stage(cfg, catalog, {"A": still}, live={"A": video})
    dates(cfg, catalog)
    report, _, _ = place(cfg, catalog)
    assert report.placed == 2
    assert [p.name for p in library_files(cfg)] == ["20250412_070000.heic", "20250412_070000.mov"]


def test_two_live_photos_in_one_second_keep_each_pair_together(config, catalog) -> None:
    cfg = named(config, "{date}_{time}")
    stills = {"A": high_heic("CID-1"), "B": high_heic("CID-2")}
    videos = {
        "A": mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-1"),
        "B": mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-2"),
    }
    stage(cfg, catalog, stills, live=videos)
    dates(cfg, catalog)
    place(cfg, catalog)
    # The pair whose still hashes lower keeps the plain name, whichever was downloaded first.
    h8 = max(calculate_hash_bytes(still) for still in stills.values())[:8]
    assert sorted(p.name for p in library_files(cfg)) == sorted(
        ["20250412_070000.heic", "20250412_070000.mov", f"20250412_070000-{h8}.heic", f"20250412_070000-{h8}.mov"]
    )


def test_a_video_half_arriving_later_joins_a_still_that_needed_the_id(config, catalog) -> None:
    cfg = named(config, "{date}_{time}")
    first, second = high_heic("CID-1"), high_heic("CID-2")
    # B is the file with the higher hash, so it is the one that needs the id.
    (_, a), (b_cid, b) = sorted([("CID-1", first), ("CID-2", second)], key=lambda item: calculate_hash_bytes(item[1]))
    stage(cfg, catalog, {"A": a, "B": b})
    dates(cfg, catalog)
    place(cfg, catalog)
    video = mov_bytes(creationdate=AGREEING_QT, content_identifier=b_cid)
    stage(cfg, catalog, {"C": video}, filenames={"C": "IMG_B.MOV"})
    dates(cfg, catalog)
    place(cfg, catalog)
    h8 = calculate_hash_bytes(b)[:8]
    assert f"20250412_070000-{h8}.mov" in {p.name for p in library_files(cfg)}


def test_a_changed_format_renames_the_files_already_placed(config, catalog) -> None:
    stage(config, catalog, {"A": high_heic("CID-A")})
    dates(config, catalog)
    place(config, catalog)
    [old] = library_files(config)
    cfg = named(config, "{date}_{time}_{stem}")
    stage(cfg, catalog, {"B": high_heic("CID-B")})
    dates(cfg, catalog)
    place(cfg, catalog)
    names = sorted(p.name for p in library_files(cfg))
    assert old.name not in names and "20250412_070000_IMG_B.heic" in names and len(names) == 2
    assert all(name.startswith("20250412_") for name in names), names


# ----------------------------------------------------------------------
# Readers of library names
# ----------------------------------------------------------------------


def test_a_correction_moves_and_renames_under_a_custom_format(config, catalog) -> None:
    import io

    from photoflow.correct import correct_date
    from photoflow.exit_codes import RunStatus
    from test_place import RecordingSink

    cfg = named(config, "{date}_{time}_{stem}")
    stage(cfg, catalog, {"A": high_heic()})
    dates(cfg, catalog)
    place(cfg, catalog)
    file_id = copies(catalog)[("A", "original")].id
    status = correct_date(cfg, file_id=file_id, date_text="2025-03-30", catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    assert status == RunStatus.OK
    moved = Path(catalog.copy_by_id(file_id).path)
    assert moved.parent == cfg.library_root / "2025" / "03" and moved.name == "20250330_000000_IMG_A.heic"
    assert moved.is_file() and len(library_files(cfg)) == 1


def _correct(cfg, catalog, file_id: int, date_text: str):
    import io

    from photoflow.correct import correct_date
    from photoflow.exit_codes import RunStatus
    from test_place import RecordingSink

    status = correct_date(cfg, file_id=file_id, date_text=date_text, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    assert status == RunStatus.OK


def test_a_same_month_correction_renames_a_date_named_file_and_a_rerun_leaves_it(config, catalog) -> None:
    cfg = named(config, "{date}_{time}_{stem}")
    stage(cfg, catalog, {"A": high_heic()})
    dates(cfg, catalog)
    place(cfg, catalog)
    file_id = copies(catalog)[("A", "original")].id
    _correct(cfg, catalog, file_id, "2025-04-20")
    assert [p.relative_to(cfg.library_root).as_posix() for p in library_files(cfg)] == ["2025/04/20250420_000000_IMG_A.heic"]
    assert copies(catalog)[("A", "original")].path == library_files(cfg)[0].as_posix()
    before = library_files(cfg)
    report, _, _ = place(cfg, catalog)
    assert report.corrected == 0 and library_files(cfg) == before


def test_a_same_month_correction_keeps_a_live_photo_pair_under_one_name(config, catalog) -> None:
    cfg = named(config, "{date}_{time}")
    stage(
        cfg, catalog, {"A": high_heic("CID-1")},
        live={"A": mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-1")},
    )
    dates(cfg, catalog)
    place(cfg, catalog)
    _correct(cfg, catalog, copies(catalog)[("A", "original")].id, "2025-04-20")
    assert [p.relative_to(cfg.library_root).as_posix() for p in library_files(cfg)] == [
        "2025/04/20250420_000000.heic", "2025/04/20250420_000000.mov",
    ]


def test_a_same_month_correction_does_not_rename_under_the_default_format(config, catalog) -> None:
    stage(config, catalog, {"A": high_heic()})
    dates(config, catalog)
    place(config, catalog)
    before = library_files(config)
    _correct(config, catalog, copies(catalog)[("A", "original")].id, "2025-04-20")
    assert library_files(config) == before


def test_verify_finds_a_file_placed_under_a_custom_format_intact(config, catalog) -> None:
    import io

    from photoflow.cli import run_verify
    from photoflow.icloud.fake import FakeSource, make_record_pair
    from test_place import ASSET_DATE, RecordingSink

    cfg = named(config, "{date}_{time}")
    data = high_heic()
    stage(cfg, catalog, {"A": data})
    dates(cfg, catalog)
    place(cfg, catalog)
    record = make_record_pair("A", asset_date=ASSET_DATE, filename="IMG_A.HEIC", url="https://example.invalid/A", byte_size=len(data))
    sink = RecordingSink()
    report = run_verify(
        cfg, account_name="primary", repair=False, sink=sink, catalog=catalog,
        open_source=lambda **_: FakeSource([record], payloads={"https://example.invalid/A": data}),
        password_provider=lambda: "unused", stream=io.StringIO(),
    )
    assert report.exit_code == 0
    assert [p.name for p in library_files(cfg)] == ["20250412_070000.heic"]


# ----------------------------------------------------------------------
# Name safety: length and Windows device names
# ----------------------------------------------------------------------


def test_a_long_expansion_is_cut_deterministically_and_ends_on_the_id() -> None:
    stem = "x" * 90
    first = render("{stem}_{stem}_{stem}", stem=stem)
    again = render("{stem}_{stem}_{stem}", stem=stem)
    assert first == again and len(first) <= 200 and first.endswith("-3fa91c2e")
    other = render("{stem}_{stem}_{stem}", stem=stem, fingerprint="00112233")
    assert other != first and other.endswith("-00112233")
    assert render("{stem}", stem="y" * 205).endswith("-3fa91c2e")
    short = render("{stem}_{stem}", stem="x" * 90)
    assert short == "x" * 90 + "_" + "x" * 90


@pytest.mark.parametrize(
    "fmt, stem, expected",
    [
        ("{stem}", "CON", "CON_"),
        ("{stem}", "nul", "nul_"),
        ("{stem}", "com1", "com1_"),
        ("{stem}", "LPT9", "LPT9_"),
        ("CON.{year}", "IMG", "CON_.2025"),
        ("{stem}", "CONSOLE", "CONSOLE"),
        ("{stem}", "COM10", "COM10"),
        ("{stem}", "COM0", "COM0"),
        ("{source}.{stem}", "IMG", "primary.IMG"),
    ],
)
def test_windows_device_names_are_escaped(fmt: str, stem: str, expected: str) -> None:
    moment = datetime(2025, 7, 4, 14, 32, 9)
    assert render_name(fmt, stem=stem, source="primary", fingerprint="3fa91c2e", moment=moment) == expected


def test_a_name_never_ends_in_a_dot_or_space() -> None:
    assert render("{stem}. ", stem="IMG") == "IMG"
    assert render("{stem}  ..", stem="IMG") == "IMG"


def test_placement_survives_a_stem_repeated_past_the_component_limit(config, catalog) -> None:
    cfg = named(config, "{stem}_{stem}_{stem}")
    stage(cfg, catalog, {"A": high_heic()}, filenames={"A": "L" * 90 + ".HEIC"})
    dates(cfg, catalog)
    report, _, _ = place(cfg, catalog)
    assert report.placed == 1 and report.failed == 0
    [placed] = library_files(cfg)
    assert len(placed.name.encode()) <= 255 and placed.name.endswith(f"-{calculate_hash_bytes(placed.read_bytes())[:8]}.heic")
    # A rerun finds the same file and places nothing.
    report, _, _ = place(cfg, catalog)
    assert report.placed == 0 and library_files(cfg) == [placed]


def test_placement_escapes_a_device_name_stem(config, catalog) -> None:
    cfg = named(config, "{stem}")
    stage(cfg, catalog, {"A": high_heic()}, filenames={"A": "CON.HEIC"})
    dates(cfg, catalog)
    report, _, _ = place(cfg, catalog)
    assert report.placed == 1
    assert [p.name for p in library_files(cfg)] == ["CON_.heic"]


def _crashed_same_month_correction(cfg, catalog, monkeypatch):
    """A same-month correction whose decision is recorded but whose rename never ran."""
    import io

    from photoflow import correct
    from test_place import RecordingSink

    stage(cfg, catalog, {"A": high_heic()})
    dates(cfg, catalog)
    place(cfg, catalog)
    file_id = copies(catalog)[("A", "original")].id
    real = correct.replace_corrected
    monkeypatch.setattr(correct, "replace_corrected", lambda *a, **k: [])
    correct.correct_date(cfg, file_id=file_id, date_text="2025-04-20", catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    monkeypatch.setattr(correct, "replace_corrected", real)
    return file_id


def test_a_date_named_file_is_unsettled_until_its_name_follows_a_same_month_correction(config, catalog, monkeypatch) -> None:
    import io

    from photoflow.correct import is_settled, settle
    from photoflow.exit_codes import RunStatus
    from test_place import RecordingSink

    cfg = named(config, "{date}_{time}_{stem}")
    file_id = _crashed_same_month_correction(cfg, catalog, monkeypatch)
    zone = ZoneInfo("America/Chicago")
    stale = catalog.copy_by_id(file_id)
    assert Path(stale.path).name == "20250412_070000_IMG_A.heic"
    assert not is_settled(catalog, stale, zone=zone, name_format=cfg.name_format)
    # Under the default format the date is not in the name, so nothing is owed.
    assert is_settled(catalog, stale, zone=zone)

    status = settle(cfg, file_id=file_id, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    assert status == RunStatus.OK
    fresh = catalog.copy_by_id(file_id)
    assert Path(fresh.path).name == "20250420_000000_IMG_A.heic" and Path(fresh.path).is_file()
    assert is_settled(catalog, fresh, zone=zone, name_format=cfg.name_format)
    assert len(library_files(cfg)) == 1


def test_settle_reports_incomplete_when_the_same_month_rename_does_not_happen(config, catalog, monkeypatch) -> None:
    import io

    from photoflow import correct
    from photoflow.exit_codes import RunStatus
    from test_place import RecordingSink

    cfg = named(config, "{date}_{time}_{stem}")
    file_id = _crashed_same_month_correction(cfg, catalog, monkeypatch)
    monkeypatch.setattr(correct, "replace_corrected", lambda *a, **k: [])
    out = io.StringIO()
    assert correct.settle(cfg, file_id=file_id, catalog=catalog, sink=RecordingSink(), stream=out) == RunStatus.INCOMPLETE
    assert "did not finish" in out.getvalue()


def test_a_batch_rerun_finishes_a_same_month_rename_it_would_have_called_done(config, catalog, monkeypatch) -> None:
    from photoflow.batch import _finish_move
    from test_place import RecordingSink

    cfg = named(config, "{date}_{time}_{stem}")
    file_id = _crashed_same_month_correction(cfg, catalog, monkeypatch)
    item = _finish_move(cfg, catalog.copy_by_id(file_id), catalog=catalog, sink=RecordingSink())
    assert item.outcome != "failed", item
    assert Path(catalog.copy_by_id(file_id).path).name == "20250420_000000_IMG_A.heic"
