"""The bundled zone table and the GPS fallback, on invented coordinates.

Synthetic data only: the coordinates are made up, and the dates are written by
hand, so the assertions are about the lookup and the deciding rule rather than
about a particular photograph. The last tests are the end-to-end shape: files
staged for real through the offline fake and decided by the dates pass, one
with a GPS position in its bytes and one without.
"""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from synthetic_media import heic_bytes, jpeg_bytes, tiff_bytes

from photoflow.catalog import Catalog
from photoflow.cli import load_config, run_dates, run_download
from photoflow.coverage import CoverageRecord
from photoflow.icloud.fake import FakeSource, make_record_pair
from photoflow.metadata import (
    CONFIDENCE_CONFLICT,
    CONFIDENCE_HIGH,
    CONFIDENCE_MEDIUM,
    GPS_ZONE_NOTE,
    SOURCE_EXIF,
    SOURCE_ICLOUD,
    DateCandidate,
    decide_date,
    pair_live_photo,
    read_metadata,
)
from photoflow.place import year_month
from photoflow.zones import _hour_minutes, offset_for, zone_at

#: The position `synthetic_media` writes: 41°52′03″ N, 41°52′03″ W.
POSITION = (41.875, -41.875)

#: The iCloud asset date every staged record carries: noon UTC, 07:00 at -05.
ASSET_DATE = datetime(2025, 4, 12, 12, tzinfo=UTC)

CONFIG_TEMPLATE = """
[paths]
staging_root = "{root}/staging"
catalog = "{root}/catalog.sqlite"
audit_log_dir = "{root}/logs"

[period]
timezone = "America/Chicago"

[[accounts]]
name = "primary"
apple_id = "someone@example.invalid"
session_dir = "{root}/sessions/primary"
"""


# ----------------------------------------------------------------------
# The table itself
# ----------------------------------------------------------------------


def test_a_position_resolves_to_one_numbered_zone_and_its_offset():
    assert zone_at(0.0, 0.0) == "E13"
    assert offset_for("E13") == (0, "+00")
    # One hour of longitude is one band: 45E is +03, the world's 16th row.
    assert zone_at(10.0, 45.0) == "E16" and offset_for("E16") == (180, "+03")
    assert zone_at(-8.0, -75.0) == "E08" and offset_for("E08") == (-300, "-05")
    assert offset_for("E27", "2026-07-02T12:00:00+00:00") == (840, "+14")


def test_the_polar_caps_get_their_own_two_offsets():
    # Each cap's ladder is its own two hours, so the longitude picks one of
    # them: 0 and 120E are both nearest the north cap's -10, and the Atlantic
    # longitudes sit nearest the south cap's +00.
    assert zone_at(90.0, 0.0) == "P02" and offset_for("P02") == (-600, "-10")
    assert zone_at(89.0, 120.0) == "P02" and offset_for("P02") == (-600, "-10")
    assert zone_at(-90.0, 0.0) == "N01" and offset_for("N01") == (0, "+00")
    assert zone_at(-80.0, -30.0) == "N01" and offset_for("N01") == (0, "+00")
    # A cap's daylight column is its own: the north cap's rows become -09, -08.
    assert offset_for("P01", "2026-07-02T12:00:00+00:00") == (-540, "-09")
    assert offset_for("P02", "2026-07-02T12:00:00+00:00") == (-480, "-08")


def test_the_cap_boundaries_are_the_geometry_table_s_own():
    # 66.5 is where the table says each cap begins; 66.49 is still the world.
    # At -150 the world's ladder and the north cap's second row both answer
    # -10, so the two boxes meet with one number at the line between them.
    assert zone_at(66.5, -150.0) == "E03" and offset_for("E03") == (-600, "-10")
    assert zone_at(66.49, -150.0) == "E03"
    assert zone_at(67.0, -150.0) == "P02" and offset_for("P02") == offset_for("E03")
    # The south cap's ladder is +00 and +01, one per Atlantic station, and 20E
    # is nearest +01; the world's ladder there is +01 too, in its 14th band.
    assert zone_at(-66.5, 20.0) == "E14" and offset_for("E14") == (60, "+01")
    assert zone_at(-66.51, 20.0) == "N02" and offset_for("N02") == offset_for("E14")


def test_the_date_line_and_the_two_extremes_of_longitude_are_answered_once():
    # ±180 is one line, and its own whole-hour offsets: +12 just west of it and
    # -12 just east, so a position at either end gets one band, never both.
    assert zone_at(0.0, 180.0) == "E25" and offset_for("E25") == (720, "+12")
    assert zone_at(0.0, -180.0) == "E01" and offset_for("E01") == (-720, "-12")
    # Inside a cap, the longitude decides which of its two offsets answers: the
    # north cap's ladder is -11 and -10, so -180 takes the first and +180 the
    # second, one hour apart across the line.
    assert (zone_at(90.0, -180.0), zone_at(90.0, 180.0)) == ("P01", "P02")
    assert (offset_for("P01")[0], offset_for("P02")[0]) == (-660, -600)


def test_the_ocean_longitudes_answer_the_band_their_hour_names():
    # Open ocean, no town near them: the ladder answers all the same.
    assert zone_at(0.0, -150.0) == "E03"
    assert zone_at(-30.0, 30.0) == "E15"
    assert zone_at(10.0, -1.0) == "E13"  # one degree west of the meridian
    # 7.49E rounds to hour 0, 7.51E to hour 1, so the ladder's half-hour step
    # is where one band's row becomes the next one's.
    assert zone_at(10.0, 7.49) == "E13" and zone_at(10.0, 7.51) == "E14"


def test_an_out_of_range_pair_is_no_answer_rather_than_a_crash():
    assert zone_at(91.0, 0.0) is None
    assert zone_at(-91.0, 0.0) is None
    assert zone_at(0.0, 181.0) is None
    assert zone_at(0.0, -181.0) is None
    assert offset_for("E99") is None and offset_for("P05") is None
    assert offset_for("Mars/Olympus Mons") is None


def test_an_unreadable_instant_falls_back_to_the_standard_pair():
    assert offset_for("E14", "not-a-date") == (60, "+01")
    assert offset_for("E14", "") == (60, "+01")


# ----------------------------------------------------------------------
# The fallback in the deciding rule
# ----------------------------------------------------------------------


def _pair() -> list[DateCandidate]:
    """A wall clock from the camera and the instant iCloud stamped, one hour apart.

    The two are an hour apart, more than the two-minute tolerance, so the pair
    is the ambiguous case the position is asked about: only some other zone's
    reading reconciles 11:00 with 12:00Z.
    """
    return [
        DateCandidate(SOURCE_ICLOUD, "asset_date", "2026-02-02T12:00:00+00:00"),
        DateCandidate(SOURCE_EXIF, "DateTimeOriginal", "2026-02-02 11:00:00"),
    ]


def test_a_decision_the_configured_zone_settles_is_untouched_by_the_position():
    # Chicago in July is -05: 12:00 there is 17:00Z, so the configured zone
    # settles the pair at `high`. The position's own January-standard -06 would
    # read the same wall clock as 18:00Z and call it ambiguous, so a position
    # that overrode the configured zone would downgrade this file.
    candidates = [
        DateCandidate(SOURCE_ICLOUD, "asset_date", "2026-07-04T17:00:00+00:00"),
        DateCandidate(SOURCE_EXIF, "DateTimeOriginal", "2026-07-04 12:00:00"),
    ]
    chicago = ZoneInfo("America/Chicago")
    by_zone = decide_date(candidates, zone=chicago)
    by_position = decide_date(candidates, zone=chicago, position=(41.88, -87.63))
    assert by_zone.confidence == CONFIDENCE_HIGH
    assert by_position == by_zone
    assert GPS_ZONE_NOTE not in by_position.note


def test_a_position_that_reconciles_what_the_configured_zone_cannot_makes_it_agree():
    # 09:00 at the position's -03 is 12:00Z; the configured +00 reads it as
    # 09:00Z, three hours off, which is only the ambiguous case. The position
    # is the zone that settles it, so the pair is `high` and the note carries
    # the position's offset. Without the position it stays `medium`.
    assert zone_at(*POSITION) == "E10" and offset_for("E10") == (-180, "-03")
    candidates = [
        DateCandidate(SOURCE_ICLOUD, "asset_date", "2026-02-02T12:00:00+00:00"),
        DateCandidate(SOURCE_EXIF, "DateTimeOriginal", "2026-02-02 09:00:00"),
    ]
    configured = timezone(timedelta(hours=0), "+00")
    assert decide_date(candidates, zone=configured).confidence == CONFIDENCE_MEDIUM
    with_gps = decide_date(candidates, zone=configured, position=POSITION)
    assert with_gps.confidence == CONFIDENCE_HIGH
    assert with_gps.chosen == "2026-02-02 09:00:00"
    assert GPS_ZONE_NOTE in with_gps.note and with_gps.note.endswith("(-03)")


def test_a_position_reads_a_summer_photo_in_its_own_months_offset():
    # The north cap keeps -11 in January and -09 in July. A July pair that is
    # 09:00 at -09 against 18:00Z agrees only in the July column.
    assert zone_at(80.0, -165.0) == "P01"
    candidates = [
        DateCandidate(SOURCE_ICLOUD, "asset_date", "2026-07-02T18:00:00+00:00"),
        DateCandidate(SOURCE_EXIF, "DateTimeOriginal", "2026-07-02 09:00:00"),
    ]
    decision = decide_date(
        candidates, zone=timezone(timedelta(0), "+00"), position=(80.0, -165.0)
    )
    assert decision.confidence == CONFIDENCE_HIGH
    assert decision.note.endswith("(-09)")


def test_a_position_that_does_not_reconcile_the_pair_leaves_the_configured_decision():
    # 07:30 against 14:30Z: the configured -06 and the position's +09 both miss.
    candidates = [
        DateCandidate(SOURCE_ICLOUD, "asset_date", "2026-01-02T14:30:00+00:00"),
        DateCandidate(SOURCE_EXIF, "DateTimeOriginal", "2026-01-02 07:30:00"),
    ]
    configured = timezone(timedelta(hours=-6), "CST")
    by_zone = decide_date(candidates, zone=configured)
    by_position = decide_date(candidates, zone=configured, position=(35.68, 139.65))
    assert by_zone.confidence == CONFIDENCE_MEDIUM
    assert "agree only under an offset other than the configured timezone" in by_zone.note
    assert by_position == by_zone


def test_a_pair_no_offset_reconciles_stays_a_conflict_with_a_position():
    candidates = [
        DateCandidate(SOURCE_ICLOUD, "asset_date", "2026-02-02T12:00:00+00:00"),
        DateCandidate(SOURCE_EXIF, "DateTimeOriginal", "2026-02-02 09:07:00"),
    ]
    decision = decide_date(candidates, zone=timezone(timedelta(0), "+00"), position=POSITION)
    assert decision.confidence == CONFIDENCE_CONFLICT
    assert GPS_ZONE_NOTE not in decision.note


def test_a_position_abroad_files_the_photo_under_its_local_day():
    # A camera at 35.68N 139.65E keeps +09: 14:30Z is 23:30 there, still the 2nd.
    position = (35.68, 139.65)
    candidates = [
        DateCandidate(SOURCE_EXIF, "DateTimeOriginal", "2026-01-02 23:30:00"),
        DateCandidate(SOURCE_ICLOUD, "asset_date", "2026-01-02T14:30:00+00:00"),
    ]
    decision = decide_date(
        candidates, zone=timezone(timedelta(hours=-6), "CST"), position=position
    )
    assert decision.confidence == CONFIDENCE_HIGH and GPS_ZONE_NOTE in decision.note
    assert decision.chosen == "2026-01-02 23:30:00"
    assert offset_for("E22") == (540, "+09")
    # The folder follows the local day: read in the place's own zone, the wall
    # clock and the instant are both January 2.
    tokyo = timezone(timedelta(minutes=540), "+09")
    assert year_month(decision.chosen, tokyo) == ("2026", "01")
    assert year_month("2026-01-02T14:30:00+00:00", tokyo) == ("2026", "01")


def test_the_position_moves_a_day_across_the_local_midnight():
    # One instant, two readings of it. At 22:30Z a +03 camera has written 01:30
    # on the 3rd, and that is the day its own folder carries; a -12 camera at
    # the same instant has written 10:30 on the 2nd. The position is what tells
    # which of the two wall clocks is this file's, so the folder follows it.
    assert offset_for("E16") == (180, "+03") and offset_for("E01") == (-720, "-12")
    east = decide_date(
        [
            DateCandidate(SOURCE_ICLOUD, "asset_date", "2026-01-02T22:30:00+00:00"),
            DateCandidate(SOURCE_EXIF, "DateTimeOriginal", "2026-01-03 01:30:00"),
        ],
        zone=timezone(timedelta(0), "+00"),
        position=(41.0, 44.0),  # 44E rounds to the 3rd hour east
    )
    assert east.chosen == "2026-01-03 01:30:00"
    assert east.confidence == CONFIDENCE_HIGH and east.note.endswith("(+03)")
    assert year_month(east.chosen, timezone(timedelta(minutes=180), "+03")) == ("2026", "01")
    # The same instant one hour later has passed midnight in +03 and not in -12,
    # so the two bands number the day apart and each file keeps its own.
    later = "2026-01-02T23:30:00+00:00"
    assert year_month(later, timezone(timedelta(minutes=180), "+03")) == ("2026", "01")
    assert year_month(later, timezone(timedelta(minutes=-720), "-12")) == ("2026", "01")
    # The day number itself: 02:30 on the 3rd against 11:30 on the 2nd.
    assert year_month("2026-01-03 02:30:00", timezone(timedelta(minutes=180), "+03"))[-1] == "01"
    assert (
        datetime.fromisoformat("2026-01-02T23:30:00+00:00")
        .astimezone(timezone(timedelta(minutes=180), "+03"))
        .day
        == 3
    )
    assert (
        datetime.fromisoformat("2026-01-02T23:30:00+00:00")
        .astimezone(timezone(timedelta(minutes=-720), "-12"))
        .day
        == 2
    )


def test_a_position_outside_the_table_leaves_the_configured_zone_in_charge():
    decision = decide_date(_pair(), zone=timezone(timedelta(hours=0), "UTC"), position=(91.0, 0.0))
    assert "agree only under an offset other than the configured timezone" in decision.note
    assert GPS_ZONE_NOTE not in decision.note


def test_a_single_trusted_source_has_nothing_for_the_position_to_reconcile():
    candidates = [DateCandidate(SOURCE_EXIF, "DateTimeOriginal", "2026-02-02 11:00:00")]
    decision = decide_date(
        candidates, zone=timezone(timedelta(hours=0), "UTC"), position=(28.4, 84.1)
    )
    assert decision.confidence == CONFIDENCE_MEDIUM
    assert decision.chosen == "2026-02-02 11:00:00"
    assert decision.note == decide_date(candidates, zone=timezone(timedelta(hours=0), "UTC")).note


def test_a_candidate_that_already_carries_an_offset_is_untouched_by_the_position():
    candidates = [
        DateCandidate(SOURCE_EXIF, "DateTimeOriginal", "2026-02-02T11:00:00+06:00"),
        DateCandidate(SOURCE_ICLOUD, "asset_date", "2026-02-02T05:00:00+00:00"),
    ]
    decision = decide_date(
        candidates, zone=timezone(timedelta(hours=0), "UTC"), position=(28.4, 84.1)
    )
    assert decision.confidence == CONFIDENCE_HIGH
    assert "(+06)" not in decision.note, "the offset the file itself wrote is the answer"


def test_a_live_photo_whose_still_the_position_reconciled_is_not_a_conflict():
    # Configured -06; the still's 12:00 is 16:00Z only at the position's -04.
    # The video half carries the same iCloud instant, which the configured zone
    # alone cannot place against the still's wall clock.
    configured = timezone(timedelta(hours=-6), "CST")
    icloud = DateCandidate(SOURCE_ICLOUD, "asset_date", "2026-01-02T16:00:00+00:00")
    still = decide_date(
        [icloud, DateCandidate(SOURCE_EXIF, "DateTimeOriginal", "2026-01-02 12:00:00")],
        zone=configured,
        position=(10.0, -60.0),
        content_identifier="LIVE-1",
    )
    video = decide_date([icloud], zone=configured, content_identifier="LIVE-1")
    assert still.confidence == CONFIDENCE_HIGH and still.note.endswith("(-04)")
    new_still, new_video = pair_live_photo(still, video, still_file_id=1, zone=configured)
    assert new_still.confidence == CONFIDENCE_HIGH
    assert new_video.confidence == CONFIDENCE_HIGH
    assert new_video.chosen == still.chosen


# ----------------------------------------------------------------------
# The reader hands the position to the decider
# ----------------------------------------------------------------------


def test_the_reader_carries_the_position_the_bytes_written():
    tiff = tiff_bytes(datetime_original="2026:02:02 11:00:00", gps=True)
    meta = read_metadata(jpeg_bytes(tiff), filename="IMG_0001.HEIC")
    assert meta.has_gps and meta.latitude == 41.875 and meta.longitude == -41.875
    heic = read_metadata(heic_bytes(tiff))
    assert heic.latitude == meta.latitude and heic.longitude == meta.longitude


def test_a_file_with_no_gps_leaves_the_position_pair_none():
    meta = read_metadata(jpeg_bytes(tiff_bytes(datetime_original="2026-02-02 11:00:00")))
    assert not meta.has_gps and meta.latitude is None and meta.longitude is None


# ----------------------------------------------------------------------
# The pass, end to end
# ----------------------------------------------------------------------


def test_the_pass_leaves_a_photo_the_configured_zone_settles_alone(tmp_path) -> None:
    config, catalog = _stage_and_open(
        tmp_path,
        {"9001": jpeg_bytes(tiff_bytes(datetime_original="2025:04:12 07:00:00", gps=True))},
    )
    report, _log = _pass(config, catalog)
    assert report.status.value == "ok"
    row = _date_row(catalog, "9001")
    # 07:00 is the -05 (Chicago, April) reading of noon UTC, so the configured
    # zone settles it and the position is never consulted.
    assert row.chosen == "2025-04-12T07:00:00"
    assert row.confidence == "high"
    assert GPS_ZONE_NOTE not in row.note


def test_the_pass_uses_the_position_where_the_configured_zone_leaves_a_gap(
    tmp_path,
) -> None:
    config, catalog = _stage_and_open(
        tmp_path,
        {"9002": jpeg_bytes(tiff_bytes(datetime_original="2025:04:12 09:00:00", gps=True))},
    )
    report, _log = _pass(config, catalog)
    assert report.status.value == "ok"
    row = _date_row(catalog, "9002")
    # 09:00 is not the Chicago reading of 12:00Z but the -03 one the position
    # gives, which is the only reading that makes the pair agree.
    assert row.confidence == "high"
    assert GPS_ZONE_NOTE in row.note and row.note.endswith("(-03)")
    assert row.chosen == "2025-04-12T09:00:00"


def test_the_same_wall_clock_without_a_position_keeps_the_configured_zone_note(
    tmp_path,
) -> None:
    config, catalog = _stage_and_open(
        tmp_path, {"9003": jpeg_bytes(tiff_bytes(datetime_original="2025:04:12 11:00:00"))}
    )
    report, _log = _pass(config, catalog)
    assert report.status.value == "ok"
    row = _date_row(catalog, "9003")
    assert row.confidence == "medium"
    assert GPS_ZONE_NOTE not in row.note
    assert "other than the configured timezone" in row.note


def test_the_pass_answers_the_same_twice_over(tmp_path) -> None:
    config, catalog = _stage_and_open(
        tmp_path,
        {"9004": jpeg_bytes(tiff_bytes(datetime_original="2025:04:12 09:00:00", gps=True))},
    )
    first, _ = _pass(config, catalog)
    again, _ = _pass(config, catalog)
    assert first.status.value == again.status.value == "ok"
    assert _date_row(catalog, "9004").note.endswith("(-03)")


# ------------------------------------------------------------------
# Helpers for the pass tests: a real catalog, the offline fake, one file
# ------------------------------------------------------------------


class _Quiet:
    def emit(self, event, fields) -> None:  # noqa: ANN001 - the sink's own shape
        pass


def _stage_and_open(tmp_path, files: dict[str, bytes]):
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TEMPLATE.format(root=tmp_path.as_posix()), encoding="utf-8")
    config = load_config(path)
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    catalog = Catalog(config.catalog_path)
    records = [
        make_record_pair(
            asset_id,
            asset_date=ASSET_DATE,
            filename=f"IMG_{asset_id}.HEIC",
            url=f"https://example.invalid/{asset_id}",
            byte_size=len(data),
        )
        for asset_id, data in files.items()
    ]
    payloads = {f"https://example.invalid/{asset_id}": data for asset_id, data in files.items()}
    run_download(
        config,
        account_name="primary",
        period_spec="2025-04",
        limit=None,
        full_inventory=False,
        sink=_Quiet(),
        index=catalog,
        coverage=CoverageRecord(config.audit_log_dir / "coverage-primary.json"),
        open_source=lambda **_: FakeSource(records, payloads=payloads),
        password_provider=lambda: "unused",
        stream=io.StringIO(),
    )
    return config, catalog


def _pass(config, catalog):  # noqa: ANN001 - the two objects the helpers built
    stream = io.StringIO()
    report = run_dates(config, account_name="primary", sink=_Quiet(), catalog=catalog, stream=stream)
    return report, stream.getvalue()


def _date_row(catalog, asset_id: str):  # noqa: ANN001 - the catalog the helper built
    copy = next(c for c in catalog.copies_for_account("primary") if c.asset_id == asset_id)
    return catalog.current_date_for(copy)