"""`photoflow.metadata`: the reader and the decision, on bytes built here."""

from __future__ import annotations

from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest

from photoflow.metadata import (
    is_ambiguous_zone,
    AGREE,
    AMBIGUOUS,
    DISAGREE,
    CONFIDENCE_CONFLICT,
    CONFIDENCE_HIGH,
    CONFIDENCE_LOW,
    CONFIDENCE_MEDIUM,
    CONFIDENCE_NONE,
    DateCandidate,
    DateDecision,
    candidates_from_metadata,
    decide_date,
    filename_candidate,
    compare,
    pair_live_photo,
    read_metadata,
)
from synthetic_media import apple_maker_note, heic_bytes, jpeg_bytes, mov_bytes, tiff_bytes

# ----------------------------------------------------------------------
# Reading
# ----------------------------------------------------------------------


@pytest.mark.parametrize("order", [">", "<"])
def test_jpeg_exif_dates_offsets_and_the_apple_content_identifier(order: str) -> None:
    tiff = tiff_bytes(
        datetime_original="2025:04:12 07:00:00",
        offset_original="-05:00",
        create_date="2025:04:12 07:00:01",
        offset_digitized="-05:00",
        datetime="2025:04:13 09:00:00",
        offset="+02:00",
        content_identifier="E6D4A1F0-0000-4000-8000-000000000001",
        order=order,
    )
    meta = read_metadata(jpeg_bytes(tiff))
    assert meta.container == "jpeg"
    assert meta.exif == {
        "DateTimeOriginal": "2025:04:12 07:00:00",
        "OffsetTimeOriginal": "-05:00",
        "CreateDate": "2025:04:12 07:00:01",
        "OffsetTimeDigitized": "-05:00",
        "DateTime": "2025:04:13 09:00:00",
        "OffsetTime": "+02:00",
    }
    assert meta.content_identifier == "E6D4A1F0-0000-4000-8000-000000000001"
    assert meta.defects == ()
    values = [(c.source, c.key, c.value) for c in candidates_from_metadata(meta)]
    assert values == [
        ("exif", "DateTimeOriginal", "2025-04-12T07:00:00-05:00"),
        ("exif", "CreateDate", "2025-04-12T07:00:01-05:00"),
        ("exif", "DateTime", "2025-04-13T09:00:00+02:00"),
    ]


def test_heic_exif_item_is_found_through_meta_iinf_and_iloc() -> None:
    tiff = tiff_bytes(datetime_original="2024:12:25 18:30:00", content_identifier="CID-HEIC")
    meta = read_metadata(heic_bytes(tiff))
    assert meta.container == "heif"
    assert meta.exif["DateTimeOriginal"] == "2024:12:25 18:30:00"
    assert meta.content_identifier == "CID-HEIC"
    # Without an offset tag the candidate is a naive wall clock, as the file said.
    [candidate] = candidates_from_metadata(meta)
    assert candidate.value == "2024-12-25T18:30:00" and not candidate.offset_known


def test_quicktime_creationdate_mvhd_and_content_identifier() -> None:
    # 2025-04-12T12:00:00Z is 3827304000 seconds after 1904-01-01.
    data = mov_bytes(
        creationdate="2025-04-12T07:00:00-0500",
        content_identifier="CID-MOV",
        mvhd_seconds=3827304000,
    )
    meta = read_metadata(data)
    assert meta.container == "quicktime"
    assert meta.quicktime == {
        "mvhd": "2025-04-12T12:00:00+00:00",
        "creationdate": "2025-04-12T07:00:00-0500",
    }
    assert meta.content_identifier == "CID-MOV"
    values = [(c.key, c.value) for c in candidates_from_metadata(meta)]
    assert values == [
        ("creationdate", "2025-04-12T07:00:00-05:00"),
        ("mvhd", "2025-04-12T12:00:00+00:00"),
    ]


def test_mp4_style_meta_and_the_classic_day_atom_are_read_too() -> None:
    data = mov_bytes(
        creationdate="2025-04-12T07:00:00-05:00",
        day="2025-04-12T07:00:00-0500",
        mp4_style_meta=True,
        brand=b"mp42",
    )
    meta = read_metadata(data)
    assert meta.quicktime["creationdate"] == "2025-04-12T07:00:00-05:00"
    assert meta.quicktime["day"] == "2025-04-12T07:00:00-0500"
    assert "mvhd" not in meta.quicktime  # zero in the file means unset


def test_missing_tags_and_sentinels_yield_no_candidates_not_an_error() -> None:
    assert candidates_from_metadata(read_metadata(jpeg_bytes(None))) == []
    sentinel = tiff_bytes(datetime_original="0000:00:00 00:00:00", create_date="    :  :     :  :  ")
    assert candidates_from_metadata(read_metadata(jpeg_bytes(sentinel))) == []
    meta = read_metadata(heic_bytes(None))
    assert meta.container == "heif" and meta.exif == {} and "no EXIF item" in meta.defects
    meta = read_metadata(mov_bytes())
    assert meta.quicktime == {} and meta.content_identifier is None


def test_a_non_apple_maker_note_yields_no_content_identifier() -> None:
    tiff = tiff_bytes(datetime_original="2025:04:12 07:00:00", maker_note=b"Canon\x00" + b"\x00" * 20)
    meta = read_metadata(jpeg_bytes(tiff))
    assert meta.content_identifier is None
    assert meta.exif["DateTimeOriginal"] == "2025:04:12 07:00:00"


@pytest.mark.parametrize("cut", [3, 10, 40, 100])
def test_truncated_and_garbage_files_never_raise(cut: int) -> None:
    tiff = tiff_bytes(datetime_original="2025:04:12 07:00:00", content_identifier="CID")
    for whole in (jpeg_bytes(tiff), heic_bytes(tiff), mov_bytes(creationdate="2025-04-12T07:00:00-0500")):
        meta = read_metadata(whole[:cut])
        assert meta.container in {"jpeg", "heif", "quicktime", "unknown"}
    meta = read_metadata(b"\x00\x01\x02 not a photo at all " * 10)
    assert meta.container == "unknown" and meta.defects == ("unrecognised container",)
    assert read_metadata(b"") == read_metadata(b"") and read_metadata(b"").container == "unknown"


def test_apple_maker_note_builder_round_trips_both_byte_orders() -> None:
    for order in (">", "<"):
        tiff = tiff_bytes(datetime_original="2025:01:01 00:00:00", maker_note=apple_maker_note("ABC", order=order))
        assert read_metadata(jpeg_bytes(tiff)).content_identifier == "ABC"


# ----------------------------------------------------------------------
# Filename
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "name, expected",
    [
        ("IMG_20250412_140322.HEIC", "2025-04-12T14:03:22"),
        ("2025-04-12 14.03.22.jpg", "2025-04-12T14:03:22"),
        ("PXL_20250412_190322123.jpg", "2025-04-12T19:03:22"),
        ("Screenshot 2025-04-12 at 14.03.22.png", "2025-04-12T14:03:22"),
        ("20250412.mov", "2025-04-12T00:00:00"),
        ("IMG_0001.HEIC", None),
        ("DSC_19891231.jpg", None),  # before 1990
        ("holiday_20251399.jpg", None),  # month 13
        ("", None),
        (None, None),
    ],
)
def test_filename_candidates(name: str | None, expected: str | None) -> None:
    candidate = filename_candidate(name)
    if expected is None:
        assert candidate is None
    else:
        assert candidate is not None
        assert candidate.source == "filename" and candidate.value == expected


# ----------------------------------------------------------------------
# Deciding
# ----------------------------------------------------------------------


def exif(value: str, key: str = "DateTimeOriginal") -> DateCandidate:
    return DateCandidate("exif", key, value)


def qt(value: str, key: str = "creationdate") -> DateCandidate:
    return DateCandidate("quicktime", key, value)


def icloud(value: str) -> DateCandidate:
    return DateCandidate("icloud_asset_date", "asset_date", value)


def fs(value: str) -> DateCandidate:
    return DateCandidate("filesystem", "mtime", value)


def named(value: str) -> DateCandidate:
    return DateCandidate("filename", "pattern", value)


def test_two_trustworthy_sources_that_agree_are_high_and_the_better_one_is_chosen() -> None:
    decision = decide_date([icloud("2025-04-12T12:00:30+00:00"), exif("2025-04-12T07:00:00-05:00"), fs("2026-01-01T00:00:00+00:00")])
    assert decision.confidence == CONFIDENCE_HIGH
    assert decision.source == "exif" and decision.chosen == "2025-04-12T07:00:00-05:00"
    # Every candidate is kept, in source order, for the review page.
    assert [c.source for c in decision.candidates] == ["exif", "icloud_asset_date", "filesystem"]


CHICAGO = ZoneInfo("America/Chicago")


def test_a_naive_wall_clock_agrees_with_an_instant_only_in_the_configured_zone() -> None:
    # EXIF without OffsetTime, iCloud in UTC: 07:00 in Chicago (CDT) is 12:00Z.
    decision = decide_date([exif("2025-04-12T07:00:00"), icloud("2025-04-12T12:00:00+00:00")], zone=CHICAGO)
    assert decision.confidence == CONFIDENCE_HIGH
    assert decision.chosen == "2025-04-12T07:00:00"  # written as the source carried it
    # In January Chicago is CST: the same wall clock agrees one hour later.
    assert decide_date([exif("2025-01-12T07:00:00"), icloud("2025-01-12T13:00:00+00:00")], zone=CHICAGO).confidence == CONFIDENCE_HIGH
    assert decide_date([exif("2025-01-12T07:00:00"), icloud("2025-01-12T12:00:00+00:00")], zone=CHICAGO).confidence == CONFIDENCE_MEDIUM


def test_a_naive_wall_clock_that_only_some_other_zone_would_reconcile_is_medium_not_high() -> None:
    # The reviewer's case: a wall clock of April 12 at 00:30 against an
    # instant of April 11 at 18:30 Chicago. Only an offset of +01:00 fits.
    # That is possible agreement, not agreement: medium, never high, and
    # the note says why so the review page can show it.
    decision = decide_date([exif("2025-04-12T00:30:00"), icloud("2025-04-11T18:30:00-05:00")], zone=CHICAGO)
    assert decision.confidence == CONFIDENCE_MEDIUM
    assert decision.source == "exif" and decision.chosen == "2025-04-12T00:30:00"
    assert "no timezone" in decision.note and "other than the configured timezone" in decision.note
    # Without a configured zone there is no evidence to agree on at all.
    assert decide_date([exif("2025-04-12T07:00:00"), icloud("2025-04-12T12:00:00+00:00")]).confidence == CONFIDENCE_MEDIUM
    # Off by 7 minutes under every offset: a conflict, not a guess.
    decision = decide_date([exif("2025-04-12T07:07:00"), icloud("2025-04-12T12:00:00+00:00")], zone=CHICAGO)
    assert decision.confidence == CONFIDENCE_CONFLICT
    # A day apart beyond any zone: a conflict.
    assert decide_date([exif("2025-04-13T07:00:00"), icloud("2025-04-12T12:00:00+00:00")], zone=CHICAGO).confidence == CONFIDENCE_CONFLICT


def test_an_ambiguous_wall_clock_does_not_hide_a_confirmed_agreement() -> None:
    # QuickTime and iCloud agree as instants; the naive EXIF only fits under
    # some other zone. The confirmed pair carries the decision: high on the
    # quicktime date, not on the unverified wall clock.
    decision = decide_date(
        [exif("2025-04-12T00:30:00"), qt("2025-04-11T18:30:00-05:00"), icloud("2025-04-11T23:30:10+00:00")],
        zone=CHICAGO,
    )
    assert decision.confidence == CONFIDENCE_HIGH
    assert decision.source == "quicktime" and decision.chosen == "2025-04-11T18:30:00-05:00"


def test_compare_names_its_three_answers() -> None:
    tol = timedelta(seconds=120)
    assert compare(exif("2025-04-12T07:00:00-05:00"), icloud("2025-04-12T12:00:00+00:00"), tol) == AGREE
    assert compare(exif("2025-04-12T07:00:00"), icloud("2025-04-12T12:00:00+00:00"), tol) == AMBIGUOUS
    assert compare(exif("2025-04-12T07:00:00"), icloud("2025-04-12T12:00:00+00:00"), tol, zone=CHICAGO) == AGREE
    assert compare(exif("2025-04-12T07:00:00"), icloud("2025-04-12T12:00:00+00:00"), tol, zone=ZoneInfo("Europe/Paris")) == AMBIGUOUS
    assert compare(exif("2025-04-12T07:07:00"), icloud("2025-04-12T12:00:00+00:00"), tol, zone=CHICAGO) == DISAGREE
    assert compare(exif("not a date"), icloud("2025-04-12T12:00:00+00:00"), tol) == DISAGREE


def test_one_trustworthy_source_is_medium() -> None:
    decision = decide_date([qt("2025-04-12T07:00:00-05:00"), fs("2026-01-01T00:00:00+00:00")])
    assert decision.confidence == CONFIDENCE_MEDIUM
    assert decision.source == "quicktime" and decision.chosen == "2025-04-12T07:00:00-05:00"


def test_trustworthy_sources_beyond_the_tolerance_are_a_conflict_with_nothing_chosen() -> None:
    decision = decide_date([exif("2024-01-01T10:00:00-05:00"), icloud("2025-04-12T12:00:00+00:00")])
    assert decision.confidence == CONFIDENCE_CONFLICT
    assert decision.chosen is None and decision.source is None
    assert {c.source for c in decision.candidates} == {"exif", "icloud_asset_date"}
    assert "disagree" in decision.note


def test_the_tolerance_is_the_line() -> None:
    a, b = exif("2025-04-12T07:00:00-05:00"), qt("2025-04-12T07:01:59-05:00")
    assert decide_date([a, b]).confidence == CONFIDENCE_HIGH
    assert decide_date([a, b], tolerance=timedelta(seconds=60)).confidence == CONFIDENCE_CONFLICT
    assert decide_date([a, b], tolerance=timedelta(seconds=119)).confidence == CONFIDENCE_HIGH


def test_only_a_sources_primary_key_is_compared() -> None:
    # A scan: DateTimeOriginal is the photo, CreateDate is the scan. Not a conflict.
    decision = decide_date([exif("2001-06-01T12:00:00"), exif("2025-04-12T07:00:00", key="CreateDate")])
    assert decision.confidence == CONFIDENCE_MEDIUM and decision.chosen == "2001-06-01T12:00:00"
    # But the secondary key is still in the candidates.
    assert len(decision.candidates) == 2


def test_filename_beats_filesystem_and_both_are_low() -> None:
    decision = decide_date([fs("2026-01-01T00:00:00+00:00"), named("2025-04-12T14:03:22")])
    assert decision.confidence == CONFIDENCE_LOW and decision.source == "filename"
    decision = decide_date([fs("2026-01-01T00:00:00+00:00")])
    assert decision.confidence == CONFIDENCE_LOW and decision.source == "filesystem"
    assert decide_date([]).confidence == CONFIDENCE_NONE


def test_candidates_round_trip_through_json() -> None:
    decision = decide_date([exif("2025-04-12T07:00:00-05:00"), fs("2026-01-01T00:00:00+00:00")])
    assert DateDecision.candidates_from_json(decision.candidates_json()) == decision.candidates
    assert DateDecision.candidates_from_json(None) == ()
    assert DateDecision.candidates_from_json("not json") == ()


# ----------------------------------------------------------------------
# Live Photo pairing
# ----------------------------------------------------------------------


def test_a_pair_with_the_same_identifier_shares_the_stills_decision() -> None:
    still = decide_date([exif("2025-04-12T07:00:00-05:00"), icloud("2025-04-12T12:00:00+00:00")], content_identifier="CID")
    video = decide_date([qt("2025-04-12T06:59:58-05:00")], content_identifier="CID")
    assert video.confidence == CONFIDENCE_MEDIUM
    new_still, new_video = pair_live_photo(still, video, still_file_id=7)
    assert new_still == still
    assert new_video.confidence == CONFIDENCE_HIGH
    assert new_video.source == "exif" and new_video.chosen == still.chosen
    assert new_video.paired_with == 7
    assert new_video.candidates == video.candidates  # its own evidence stays visible


def test_a_pair_whose_halves_disagree_is_a_conflict_on_both() -> None:
    still = decide_date([exif("2025-04-12T07:00:00-05:00")], content_identifier="CID")
    video = decide_date([qt("2023-04-12T07:00:00-05:00")], content_identifier="CID")
    new_still, new_video = pair_live_photo(still, video, still_file_id=7)
    assert new_still.confidence == CONFIDENCE_CONFLICT and new_still.chosen is None
    assert new_video.confidence == CONFIDENCE_CONFLICT and new_video.chosen is None
    assert new_video.paired_with == 7
    assert "halves disagree" in new_still.note


def test_a_still_in_conflict_puts_its_video_half_in_conflict() -> None:
    still = decide_date([exif("2024-01-01T07:00:00-05:00"), icloud("2025-04-12T12:00:00+00:00")], content_identifier="CID")
    video = decide_date([qt("2025-04-12T06:59:58-05:00")], content_identifier="CID")
    _, new_video = pair_live_photo(still, video, still_file_id=1)
    assert new_video.confidence == CONFIDENCE_CONFLICT and new_video.paired_with == 1


def test_a_video_whose_zone_is_merely_ambiguous_against_the_still_is_not_a_conflict() -> None:
    # The still's chosen wall clock has no offset; the video's instant fits
    # it only under some other zone. Not a disagreement: the video shares
    # the still's decision, as the spec says, and nothing is promoted.
    still = decide_date([exif("2025-04-12T00:30:00")], content_identifier="CID")
    video = decide_date([qt("2025-04-11T18:30:00-05:00")], content_identifier="CID")
    new_still, new_video = pair_live_photo(still, video, still_file_id=3, zone=CHICAGO)
    assert new_still == still and new_video.confidence == CONFIDENCE_MEDIUM
    assert new_video.chosen == still.chosen and new_video.paired_with == 3


def test_an_ambiguous_video_against_a_high_still_whose_zone_is_confirmed_is_a_conflict() -> None:
    # The still's wall clock was confirmed in Chicago by the iCloud date, so
    # its zone is known; a video that only -07:00 would fit disagrees.
    still = decide_date([exif("2025-04-12T07:00:00"), icloud("2025-04-12T12:00:00+00:00")], content_identifier="CID", zone=CHICAGO)
    assert still.confidence == CONFIDENCE_HIGH
    video = decide_date([qt("2025-04-12T09:00:00-05:00")], content_identifier="CID")
    new_still, new_video = pair_live_photo(still, video, still_file_id=5, zone=CHICAGO)
    assert new_still.confidence == CONFIDENCE_CONFLICT and new_video.confidence == CONFIDENCE_CONFLICT
    # And one that fits in Chicago shares the still's decision.
    video = decide_date([qt("2025-04-12T07:00:01-05:00")], content_identifier="CID")
    _, new_video = pair_live_photo(still, video, still_file_id=5, zone=CHICAGO)
    assert new_video.confidence == CONFIDENCE_HIGH and new_video.paired_with == 5


def test_an_ambiguous_zone_still_passes_its_marker_to_the_video_half() -> None:
    # 00:30 with no offset against an iCloud instant of 23:30Z: only +01:00
    # reconciles them, so the still is the ambiguous-zone medium. The video
    # half that shares it must read as ambiguous too, or place would hold
    # the still and move the video.
    still = decide_date(
        [exif("2025-04-12T00:30:00"), icloud("2025-04-11T23:30:00+00:00")],
        content_identifier="CID", zone=CHICAGO,
    )
    assert is_ambiguous_zone(still.confidence, still.note)
    video = decide_date([qt("2025-04-11T23:30:00+00:00")], content_identifier="CID")
    _, new_video = pair_live_photo(still, video, still_file_id=7, zone=CHICAGO)
    assert new_video.confidence == CONFIDENCE_MEDIUM and new_video.paired_with == 7
    assert is_ambiguous_zone(new_video.confidence, new_video.note)
    assert new_video.note.startswith("Live Photo video half shares the still's decision")


def test_halves_without_a_matching_identifier_are_left_alone() -> None:
    still = decide_date([exif("2025-04-12T07:00:00-05:00")], content_identifier="CID-A")
    video = decide_date([qt("2023-04-12T07:00:00-05:00")], content_identifier="CID-B")
    assert pair_live_photo(still, video, still_file_id=1) == (still, video)
    bare = decide_date([qt("2023-04-12T07:00:00-05:00")])
    assert pair_live_photo(still, bare, still_file_id=1) == (still, bare)


def test_a_corrupt_iloc_item_count_does_not_spin() -> None:
    import struct
    import time

    from synthetic_media import box, fullbox

    # An iloc v2 claiming four billion items in a box that holds none.
    iloc = fullbox(b"iloc", bytes([0x44, 0x00]) + struct.pack(">I", 0xFFFFFFFF), version=2)
    infe = fullbox(b"infe", struct.pack(">HH", 2, 0) + b"Exif" + b"\x00", version=2)
    iinf = fullbox(b"iinf", struct.pack(">H", 1) + infe)
    meta = fullbox(b"meta", iinf + iloc)
    data = box(b"ftyp", b"heic" + b"\x00" * 4 + b"heic") + meta
    started = time.monotonic()
    meta_read = read_metadata(data)
    assert time.monotonic() - started < 2
    assert meta_read.container == "heif" and meta_read.exif == {}


@pytest.mark.parametrize("offset", ["Z", "z", " Z "])
def test_an_exif_offset_of_z_is_greenwich_time_not_a_missing_zone(offset: str) -> None:
    # iOS writes the single letter "Z" in every OffsetTime tag for UTC.
    meta = read_metadata(heic_bytes(tiff_bytes(
        datetime_original="2025:06:10 12:00:00", offset_original=offset,
        create_date="2025:06:10 12:00:01", offset_digitized=offset,
    )))
    values = [c.value for c in candidates_from_metadata(meta)]
    assert values == ["2025-06-10T12:00:00+00:00", "2025-06-10T12:00:01+00:00"]
    assert all(c.offset_known for c in candidates_from_metadata(meta))


@pytest.mark.parametrize(
    "raw", ["2025-06-10T12:00:00Z", "2025-06-10T12:00:00z", "2025-06-10T12:00:00+0000", "2025:06:10 12:00:00Z"]
)
def test_a_quicktime_date_with_a_trailing_z_or_a_zero_offset_is_utc(raw: str) -> None:
    from photoflow.metadata import _parse_iso_date

    assert _parse_iso_date(raw) == "2025-06-10T12:00:00+00:00"
