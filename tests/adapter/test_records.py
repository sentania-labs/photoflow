"""Projection from Apple's raw CloudKit records.

All fixtures are synthetic. Nothing here came from a real account.
"""

from __future__ import annotations

from datetime import UTC, datetime

from photoflow.icloud.fake import make_record_pair
from photoflow.icloud.records import project_asset


def test_a_well_formed_record_projects_completely() -> None:
    taken = datetime(2025, 4, 12, 15, 30, tzinfo=UTC)
    added = datetime(2025, 4, 12, 16, 0, tzinfo=UTC)
    master, asset = make_record_pair(
        "ASSET1", filename="IMG_4821.HEIC", asset_date=taken, added_date=added, byte_size=2048
    )
    observation = project_asset(master, asset)
    assert observation.asset_id == "ASSET1"
    assert observation.filename == "IMG_4821.HEIC"
    assert observation.byte_size == 2048
    assert observation.asset_date_utc == taken
    assert observation.added_date_utc == added
    assert observation.asset_date_source == "assetDate"
    assert observation.defects == ()
    assert observation.is_downloadable is True


def test_plain_string_filenames_are_accepted_too() -> None:
    master, asset = make_record_pair(
        "ASSET1", filename="IMG_1.JPG", filename_encoding="STRING", asset_date=datetime.now(UTC)
    )
    assert project_asset(master, asset).filename == "IMG_1.JPG"


def test_a_missing_asset_date_is_none_and_never_an_epoch() -> None:
    # This is the whole point of projecting ourselves. Upstream's accessor
    # (services/photos.py:859-867) would hand back a naive
    # datetime.fromtimestamp(0) here, which is indistinguishable from a photo
    # genuinely taken in 1970 and cannot be compared against an aware bound.
    master, asset = make_record_pair("ASSET1", asset_date=None)
    observation = project_asset(master, asset)
    assert observation.asset_date_utc is None
    assert observation.asset_date_source == "missing"
    assert any("assetDate" in defect for defect in observation.defects)


def test_an_unreadable_asset_date_is_distinguished_from_a_missing_one() -> None:
    master, asset = make_record_pair("ASSET1", asset_date=datetime.now(UTC))
    asset["fields"]["assetDate"] = {"value": "not-a-number", "type": "TIMESTAMP"}
    observation = project_asset(master, asset)
    assert observation.asset_date_utc is None
    assert observation.asset_date_source == "unreadable"


def test_a_missing_added_date_does_not_raise() -> None:
    # Upstream's added_date property has no guard at all
    # (services/photos.py:869-874), so a missing addedDate raises out of a
    # property and kills the enumeration generator. Here it is just absent.
    master, asset = make_record_pair("ASSET1", asset_date=datetime.now(UTC), added_date=None)
    assert project_asset(master, asset).added_date_utc is None


def test_a_record_with_no_original_version_is_kept_and_marked() -> None:
    master, asset = make_record_pair("ASSET1", asset_date=datetime.now(UTC), url=None, byte_size=None)
    observation = project_asset(master, asset)
    assert observation.is_downloadable is False
    assert "master.resOriginalRes" in observation.defects


def test_an_empty_record_pair_still_projects() -> None:
    # Total by construction: a record photoflow cannot read is a fact about
    # the corpus, not a crash mid-enumeration.
    observation = project_asset({}, {})
    assert observation.asset_id == "<unknown>"
    assert observation.filename is None
    assert len(observation.defects) >= 3


def test_undecodable_filenames_are_a_defect_not_an_exception() -> None:
    master, asset = make_record_pair("ASSET1", asset_date=datetime.now(UTC))
    master["fields"]["filenameEnc"] = {"value": "!!!not base64!!!", "type": "ENCRYPTED_BYTES"}
    observation = project_asset(master, asset)
    assert observation.filename is None
    assert any("filenameEnc" in defect for defect in observation.defects)


def test_video_complement_presence_is_recorded_for_phase_1b() -> None:
    # SPEC section 5 asks how reliable Live Photo pairing is on the real
    # corpus. Whether the master carries a video complement is that
    # measurement, and it costs nothing to record.
    with_it, asset = make_record_pair(
        "ASSET1", asset_date=datetime.now(UTC), with_video_complement=True
    )
    without_it, asset2 = make_record_pair("ASSET2", asset_date=datetime.now(UTC))
    assert project_asset(with_it, asset).has_video_complement is True
    assert project_asset(without_it, asset2).has_video_complement is False


def test_audit_fields_never_carry_the_signed_download_url() -> None:
    # A CloudKit download URL is a fetchable capability for the asset. It is
    # credential-bearing and must not reach a log line.
    master, asset = make_record_pair(
        "ASSET1", asset_date=datetime.now(UTC), url="https://example.invalid/secret-token"
    )
    observation = project_asset(master, asset)
    fields = observation.audit_fields()
    assert "original_url" not in fields
    assert "secret-token" not in repr(fields)


def test_the_video_complement_is_projected_with_its_own_download_url() -> None:
    # Finding 1: presence alone is not enough. Phase 1b measures Content
    # Identifier pairing and orphan rates against sidecars that exist on disk,
    # and the download path cannot stage a file it has no URL for.
    master, asset = make_record_pair(
        "ASSET1",
        asset_date=datetime.now(UTC),
        with_video_complement=True,
        complement_url="https://example.invalid/mov",
        complement_size=99,
    )
    observation = project_asset(master, asset)
    complement = observation.video_complement
    assert complement is not None
    assert complement.url == "https://example.invalid/mov"
    assert complement.byte_size == 99
    assert complement.file_type == "com.apple.quicktime-movie"
    assert complement.is_downloadable is True
    assert observation.has_video_complement is True


def test_a_complement_present_but_unfetchable_is_a_defect_not_an_absence() -> None:
    # A still that claims a complement photoflow could not fetch is a
    # different Phase 1b finding from a still that never had one. Collapsing
    # the two would hide the orphan case the pairing analysis looks for.
    master, asset = make_record_pair(
        "ASSET1",
        asset_date=datetime.now(UTC),
        with_video_complement=True,
        complement_url=None,
    )
    observation = project_asset(master, asset)
    assert observation.has_video_complement is True
    assert observation.video_complement.is_downloadable is False
    assert any("VidComplRes.downloadURL" in defect for defect in observation.defects)


def test_an_ordinary_photo_records_no_complement_and_no_defect() -> None:
    master, asset = make_record_pair("ASSET1", asset_date=datetime.now(UTC))
    observation = project_asset(master, asset)
    assert observation.video_complement is None
    assert observation.has_video_complement is False
    assert observation.defects == ()


def test_audit_fields_never_carry_the_complement_download_url() -> None:
    master, asset = make_record_pair(
        "ASSET1",
        asset_date=datetime.now(UTC),
        with_video_complement=True,
        complement_url="https://example.invalid/secret-complement-token",
    )
    fields = project_asset(master, asset).audit_fields()
    assert "secret-complement-token" not in repr(fields)
    assert fields["complement_file_type"] == "com.apple.quicktime-movie"
