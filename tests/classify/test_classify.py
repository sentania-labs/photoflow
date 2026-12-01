"""`photoflow.classify`: the rules, the pass, the owner's word and the counts, on synthetic fixtures. No Qt.

Every file here is built in the test: a PNG drawn by Pillow at an iPhone's
screen size with no camera facts, a Pillow-drawn JPEG given a synthetic
EXIF segment with a maker note, a camera model and a GPS position
(`tests/synthetic_media.py`), the same EXIF in a PNG's `eXIf` chunk at the
same screen size (the negative condition of the PNG rule), a white page
with a text block at A4 proportions, a grey picture named like a receipt,
a square PNG that says nothing, and a video. No real photo and no AI
provider. The catalog is built through the `Catalog` API and the thumbnail
cache through the real thumbnail pass, and the classify pass is driven as
the function and as `photoflow classify` through `main` against the JSONL
audit log, with the originals gone, since the pass reads the cache only.
"""

from __future__ import annotations

import hashlib
import io
import json
import struct
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from photoflow import cli
from photoflow.browser import KIND_NOT_PHOTO, BrowserFilter, build_browser
from photoflow.catalog import RUN_COMPLETE, RUN_INCOMPLETE, RUN_KIND_CLASSIFY, Catalog
from photoflow.classify import (
    CONFIDENCE_HIGH,
    CONFIDENCE_LOW,
    CONFIDENCE_MEDIUM,
    DEVICE_SCREENS,
    KIND_DOCUMENT,
    KIND_PHOTO,
    KIND_SCREENSHOT,
    KIND_UNKNOWN,
    KINDS,
    OUTCOME_JUDGED,
    OUTCOME_PRESENT,
    OUTCOME_SKIPPED,
    SKIP_NO_FACTS,
    SKIP_NO_THUMBNAIL,
    SKIP_VIDEO,
    ClassifyError,
    FileFacts,
    border_light,
    confidence_for,
    container_of,
    device_screens_for,
    judge,
    parse_screen,
    rule_name,
    rules_key,
    run_classify,
    set_owner_kind,
    summary_line,
)
from photoflow.dashboard import build_dashboard
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.icloud.adapter import AccountRef
from photoflow.inspector import build_inspector
from photoflow.local import LocalSourceRef
from photoflow.metadata import camera_facts_of, read_metadata
from photoflow.thumbnails import CachedFacts, ThumbnailCache, run_thumbnails, thumbnails_root_for
from synthetic_media import heic_bytes, tiff_bytes


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def emit(self, event: str, fields) -> None:
        self.events.append((event, dict(fields)))

    def of(self, event: str) -> list[dict]:
        return [fields for name, fields in self.events if name == event]


def make_config(tmp_path: Path, **overrides) -> cli.Config:
    fields = dict(
        accounts=(AccountRef(name="personal", apple_id="p@example.invalid", session_dir=tmp_path / "s1"),),
        period=cli.PeriodConfig(timezone="America/Chicago", book_year_start_month=4, book_year_start_day=1, default="last-month"),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog" / "photoflow.sqlite",
        audit_log_dir=tmp_path / "logs",
        library_root=tmp_path / "library",
        local_sources=(LocalSourceRef(name="exports", path=tmp_path / "source"),),
    )
    fields.update(overrides)
    return cli.Config(**fields)


# ----------------------------------------------------------------------
# The fixtures, drawn in the test
# ----------------------------------------------------------------------


def picture(width: int, height: int, *, background=(60, 90, 140), seed: int = 0) -> Image.Image:
    """A scene with structure: a sky, a sun and a house, never white at the edges."""
    image = Image.new("RGB", (width, height), background)
    draw = ImageDraw.Draw(image)
    draw.rectangle([0, height * 2 // 3, width, height], fill=(40 + seed, 120, 50))
    draw.ellipse([width // 8, height // 8, width // 3, height // 3 + height // 8], fill=(250, 220, 60))
    draw.rectangle([width // 2, height // 2, width * 3 // 4, height * 2 // 3], fill=(160, 70, 40))
    return image


def page(width: int, height: int) -> Image.Image:
    """A white page with a grey block of 'text' in the middle: what a flatbed scanner gives."""
    image = Image.new("RGB", (width, height), (252, 252, 250))
    draw = ImageDraw.Draw(image)
    for line in range(12):
        top = height // 6 + line * (height // 20)
        draw.rectangle([width // 6, top, width * 5 // 6, top + height // 50], fill=(70, 70, 70))
    return image


def encode(image: Image.Image, fmt: str = "JPEG", *, exif: bytes | None = None) -> bytes:
    out = io.BytesIO()
    extra: dict = {"quality": 88} if fmt == "JPEG" else {}
    if exif is not None:
        extra["exif"] = exif  # a PNG gets an `eXIf` chunk, a JPEG an APP1 segment
    image.save(out, format=fmt, **extra)
    return out.getvalue()


def with_exif(jpeg: bytes, tiff: bytes) -> bytes:
    """A Pillow JPEG with a synthetic APP1 Exif segment spliced in after the SOI marker."""
    assert jpeg[:2] == b"\xff\xd8"
    payload = b"Exif\x00\x00" + tiff
    return jpeg[:2] + b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload + jpeg[2:]


CAMERA_TIFF = tiff_bytes(
    datetime_original="2025:04:12 14:03:00", content_identifier="7D3B1F2A-0000-0000-0000-000000000001",
    make="Apple", model="iPhone 13", gps=True,
)
SCREENSHOT = encode(picture(1170, 2532, background=(30, 30, 40)), "PNG")
#: The same screen size and container with the camera's EXIF in an `eXIf`
#: chunk: the PNG rule must read the facts, not infer their absence.
CAMERA_PNG = encode(picture(1170, 2532, background=(30, 30, 40)), "PNG", exif=CAMERA_TIFF)
CAMERA = with_exif(encode(picture(1600, 1200)), CAMERA_TIFF)
SCAN = encode(page(1240, 1754))
RECEIPT = encode(picture(800, 600, background=(120, 120, 120), seed=5))
SQUARE = encode(picture(1000, 1000, background=(90, 90, 90), seed=9), "PNG")
VIDEO = b"\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00qt  " + b"\x00" * 64


def stage(catalog: Catalog, path: Path, data: bytes, *, account: str = "personal", asset: str | None = None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    sha256 = hashlib.sha256(data).hexdigest()
    catalog.record(sha256=sha256, path=str(path), account=account, asset_id=asset or path.stem, byte_size=len(data))
    copy = catalog.copy_for_path(str(path))
    assert copy is not None and copy.id is not None
    return copy


def thumbnails(config: cli.Config, catalog: Catalog) -> None:
    for name in config.source_names():
        run_thumbnails(config, account_name=name, sink=RecordingSink(), catalog=catalog, stream=io.StringIO())


def classify(config: cli.Config, catalog: Catalog, account: str = "personal"):
    sink = RecordingSink()
    report = run_classify(config, account_name=account, sink=sink, catalog=catalog, stream=io.StringIO())
    return report, sink


def stage_five(config: cli.Config, catalog: Catalog) -> dict:
    staging = config.staging_root / "personal"
    return {
        "screenshot": stage(catalog, staging / "IMG_0005.PNG", SCREENSHOT),
        "camera": stage(catalog, staging / "IMG_0001.JPG", CAMERA),
        "scan": stage(catalog, staging / "page.jpg", SCAN),
        "receipt": stage(catalog, staging / "Receipt 2024-03-02.jpg", RECEIPT),
        "square": stage(catalog, staging / "image.png", SQUARE),
    }


def rules_of(record: dict) -> list[str]:
    return [item["rule"] for item in record["evidence"]]


# ----------------------------------------------------------------------
# The rules, as pure functions
# ----------------------------------------------------------------------


def test_each_spec_fixture_gets_its_kind_from_the_rules_with_the_evidence_named() -> None:
    shot = judge(FileFacts("IMG_0005.PNG", "png", 1170, 2532, border_light=0.1, overall_light=0.2))
    assert (shot.kind, shot.confidence) == (KIND_SCREENSHOT, CONFIDENCE_MEDIUM)
    assert [(e.rule, e.kind, e.points) for e in shot.evidence] == [
        ("device_screen", KIND_SCREENSHOT, 3), ("png_without_camera", KIND_SCREENSHOT, 2), ("name", KIND_PHOTO, 1),
    ]
    assert shot.evidence[0].detail == "1170x2532 is the screen of iPhone 12, 13, 14"
    assert shot.scores == {KIND_PHOTO: 1, KIND_SCREENSHOT: 5, KIND_DOCUMENT: 0}

    camera = judge(FileFacts("IMG_0001.JPG", "jpeg", 4032, 3024, "Apple", "iPhone 13", True, True, 0.05, 0.1))
    assert (camera.kind, camera.confidence) == (KIND_PHOTO, CONFIDENCE_HIGH)
    assert [e.rule for e in camera.evidence] == ["camera_model", "maker_note", "gps", "name"]
    assert camera.evidence[0].detail == "camera model Apple iPhone 13"

    scan = judge(FileFacts("page.jpg", "jpeg", 2480, 3508, border_light=0.96, overall_light=0.88))
    assert (scan.kind, scan.confidence) == (KIND_DOCUMENT, CONFIDENCE_MEDIUM)
    assert [(e.rule, e.points) for e in scan.evidence] == [("paper_aspect", 1), ("white_border", 4)]
    assert scan.evidence[0].detail == "aspect 1.415 is A-series page"
    assert scan.evidence[1].detail == "96% of the thumbnail's edge is near white, 88% of the whole"

    receipt = judge(FileFacts("Receipt 2024-03-02.jpg", "jpeg", 800, 600, border_light=0.1, overall_light=0.3))
    assert (receipt.kind, receipt.confidence) == (KIND_DOCUMENT, CONFIDENCE_LOW)
    assert [(e.rule, e.detail) for e in receipt.evidence] == [("name", "name 'Receipt 2024-03-02' says scan, receipt or document")]

    square = judge(FileFacts("image.png", "png", 1000, 1000, border_light=0.2, overall_light=0.3))
    assert (square.kind, square.confidence) == (KIND_UNKNOWN, CONFIDENCE_LOW)
    assert [e.rule for e in square.evidence] == ["png_without_camera"], "two points is not a judgement"

    # Nothing known at all: unknown, with no evidence to show.
    assert judge(FileFacts("x.bin")).kind == KIND_UNKNOWN and judge(FileFacts("x.bin")).evidence == ()


def test_the_rules_hold_at_their_edges() -> None:
    # A light-mode screenshot is mostly white; the border rule is recorded and not counted.
    light = judge(FileFacts("IMG_0009.PNG", "png", 1170, 2532, border_light=0.9, overall_light=0.95))
    assert light.kind == KIND_SCREENSHOT and light.scores[KIND_DOCUMENT] == 0
    border = next(e for e in light.evidence if e.rule == "white_border")
    assert border.points == 0 and border.detail.endswith("not counted, the size is a device screen")
    # The same page at a size that is not a screen counts in full.
    assert judge(FileFacts("page.png", "png", 1200, 1700, border_light=0.9, overall_light=0.95)).kind == KIND_DOCUMENT
    # A JPEG export at 1080p is two points, not a judgement; a JPEG screenshot by name is.
    assert judge(FileFacts("IMG_2222.jpg", "jpeg", 1920, 1080)).kind == KIND_UNKNOWN
    android = judge(FileFacts("Screenshot_20240501-102233.jpg", "jpeg", 1080, 2400))
    assert (android.kind, android.confidence) == (KIND_SCREENSHOT, CONFIDENCE_MEDIUM)
    mac = judge(FileFacts("Screen Shot 2024-05-01 at 10.22.33 AM.png", "png", 2880, 1800))
    assert (mac.kind, mac.confidence) == (KIND_SCREENSHOT, CONFIDENCE_HIGH)
    # Conflicting evidence stays unknown: a camera JPEG named like a scan is three against six.
    mixed = judge(FileFacts("Scan 0001.jpg", "jpeg", 4032, 3024, "Apple", "iPhone 13", True, True))
    assert mixed.kind == KIND_PHOTO, "the camera facts outweigh the name"
    tie = judge(FileFacts("Receipt.png", "png", 1000, 1500, border_light=0.1, overall_light=0.1))
    assert tie.kind == KIND_UNKNOWN and tie.scores == {KIND_PHOTO: 0, KIND_SCREENSHOT: 2, KIND_DOCUMENT: 3}, "a lead of one is no lead"
    heic = judge(FileFacts("IMG_0003.HEIC", "heif", 4032, 3024, "Apple", "iPhone 13", True, False))
    assert heic.kind == KIND_PHOTO and [e.rule for e in heic.evidence] == ["camera_model", "maker_note", "heif_container", "name"]
    strip = judge(FileFacts("till.jpg", "jpeg", 600, 2400, border_light=0.85, overall_light=0.7))
    assert strip.kind == KIND_DOCUMENT and strip.evidence[0].detail == "aspect 4.00 is a receipt-like strip"
    # Either orientation matches a screen; a screen from the config is named as such.
    landscape = judge(FileFacts("shot.png", "png", 2532, 1170))
    assert landscape.evidence[0].rule == "device_screen"
    custom = judge(FileFacts("image.png", "png", 1000, 1000), DEVICE_SCREENS + ((1000, 1000, "a screen named in the config"),))
    assert custom.kind == KIND_SCREENSHOT and custom.evidence[0].detail == "1000x1000 is the screen of a screen named in the config"
    assert (confidence_for(6, 4), confidence_for(6, 3), confidence_for(4, 2), confidence_for(3, 3)) == ("high", "medium", "medium", "low")


def test_the_name_rule_reads_tokens_prefixes_and_the_screenshot_tools_stamp() -> None:
    def kind_of(name: str):
        found = rule_name(FileFacts(name))
        return (found.kind, found.points) if found is not None else None

    assert kind_of("Screenshot 2024-05-01 102233.png") == (KIND_SCREENSHOT, 3)
    assert kind_of("Screenshot_20240501-102233_Chrome.jpg") == (KIND_SCREENSHOT, 3)
    assert kind_of("Screen Shot 2024-05-01 at 10.22.33 AM.png") == (KIND_SCREENSHOT, 3)
    assert kind_of("Clip 2024-05-01 at 10.22.33.png") == (KIND_SCREENSHOT, 2), "the macOS stamp alone"
    assert kind_of("Scan0001.jpg") == (KIND_DOCUMENT, 3) and kind_of("Scan 2024-03-02.pdf.jpg") == (KIND_DOCUMENT, 3)
    assert kind_of("CamScanner 05-01-2024 10.22.jpg") == (KIND_DOCUMENT, 3) and kind_of("invoice-4411.png") == (KIND_DOCUMENT, 3)
    assert kind_of("doc01.jpg") == (KIND_DOCUMENT, 3)
    assert kind_of("IMG_0001.JPG") == (KIND_PHOTO, 1) and kind_of("PXL_20240501_102233.jpg") == (KIND_PHOTO, 1)
    assert kind_of("DSC_0042.NEF") == (KIND_PHOTO, 1) and kind_of("P1010042.JPG") == (KIND_PHOTO, 1)
    assert kind_of("20240501_102233.jpg") is None, "a Samsung camera name is not a screenshot tool's stamp"
    assert kind_of("doctor visit.jpg") is None and kind_of("image.png") is None


def test_the_border_rule_reads_the_thumbnail_and_the_container_comes_from_the_bytes() -> None:
    edge, whole = border_light(encode(page(256, 362)))
    assert edge > 0.95 and 0.7 < whole < 0.95
    dark_edge, dark_whole = border_light(encode(picture(256, 192)))
    assert dark_edge < 0.05 and dark_whole < 0.2
    with pytest.raises(ValueError):
        border_light(b"not a picture")
    assert container_of(SCREENSHOT[:16], "x.bin") == "png" and container_of(CAMERA[:16], "x") == "jpeg"
    assert container_of(heic_bytes(None)[:16], "x") == "heif" and container_of(VIDEO[:16], "x") == "heif"
    assert container_of(b"", "IMG_0001.HEIC") == "heif" and container_of(b"", "a.PNG") == "png" and container_of(b"", "a.xyz") == "unknown"
    assert parse_screen("1170x2532") == (1170, 2532) and parse_screen(" 2532 X 1170 ") == (2532, 1170)
    with pytest.raises(ValueError):
        parse_screen("wide")


def test_the_metadata_reader_reports_the_camera_facts_from_a_jpeg_a_heic_and_a_cut_prefix() -> None:
    full = read_metadata(CAMERA)
    assert (full.camera_make, full.camera_model, full.has_maker_note, full.has_gps) == ("Apple", "iPhone 13", True, True)
    assert full.has_camera_facts and full.content_identifier == "7D3B1F2A-0000-0000-0000-000000000001"
    prefix = read_metadata(CAMERA[:4096])
    assert (prefix.camera_make, prefix.has_gps) == ("Apple", True), "the header is all the facts need"
    plain = read_metadata(encode(picture(64, 48)))
    assert not plain.has_camera_facts and plain.camera_model is None
    heic = read_metadata(heic_bytes(tiff_bytes(make="Apple", model="iPhone 15 Pro", content_identifier="X")))
    assert (heic.camera_make, heic.camera_model, heic.has_maker_note, heic.has_gps) == ("Apple", "iPhone 15 Pro", True, False)
    gps_only = read_metadata(heic_bytes(tiff_bytes(gps=True)))
    assert (gps_only.camera_model, gps_only.has_maker_note, gps_only.has_gps) == (None, False, True)
    assert read_metadata(SCREENSHOT).container == "unknown" and not read_metadata(SCREENSHOT).has_camera_facts


def test_camera_facts_of_reads_a_png_exif_chunk_and_reports_absence_only_when_the_chunk_is_absent() -> None:
    assert CAMERA_PNG[:8] == b"\x89PNG\r\n\x1a\n" and b"eXIf" in CAMERA_PNG
    png = camera_facts_of(CAMERA_PNG)
    assert (png.make, png.model, png.has_maker_note, png.has_gps) == ("Apple", "iPhone 13", True, True)
    plain = camera_facts_of(SCREENSHOT)
    assert (plain.make, plain.model, plain.has_maker_note, plain.has_gps) == (None, None, False, False)
    jpeg = camera_facts_of(CAMERA)
    assert (jpeg.make, jpeg.has_gps) == ("Apple", True)
    heic = camera_facts_of(heic_bytes(tiff_bytes(make="Apple", model="iPhone 15 Pro", content_identifier="X")))
    assert (heic.model, heic.has_maker_note) == ("iPhone 15 Pro", True)
    assert camera_facts_of(b"") == camera_facts_of(b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x04eXIf") == camera_facts_of(VIDEO)
    assert read_metadata(CAMERA_PNG).container == "unknown", "the dates pass still does not read PNG"


# ----------------------------------------------------------------------
# The pass
# ----------------------------------------------------------------------


def test_the_pass_judges_the_five_fixtures_skips_a_video_and_resumes(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        files = stage_five(config, catalog)
        video = stage(catalog, config.staging_root / "personal" / "IMG_0009.MOV", VIDEO)
        thumbnails(config, catalog)
        # The pass reads the thumbnail cache and nothing else: with every
        # original gone it judges the same.
        for copy in catalog.copies_for_account("personal"):
            Path(copy.path).unlink()
        report, sink = classify(config, catalog)
        assert report.status is RunStatus.OK and report.exit_code is ExitCode.OK
        assert (report.files, report.judged, report.present, report.skipped) == (6, 5, 0, 1)
        assert report.skipped_by_reason == {SKIP_VIDEO: 1}
        assert report.kinds == {KIND_SCREENSHOT: 1, KIND_PHOTO: 1, KIND_DOCUMENT: 2, KIND_UNKNOWN: 1}
        by_id = {item["file_id"]: item for item in sink.of("classify.item")}
        shot = by_id[files["screenshot"].id]
        assert (shot["outcome"], shot["kind"], shot["confidence"]) == (OUTCOME_JUDGED, KIND_SCREENSHOT, CONFIDENCE_MEDIUM)
        assert rules_of(shot) == ["device_screen", "png_without_camera", "name"] and (shot["width"], shot["height"], shot["container"]) == (1170, 2532, "png")
        camera = by_id[files["camera"].id]
        assert (camera["kind"], camera["confidence"]) == (KIND_PHOTO, CONFIDENCE_HIGH)
        assert rules_of(camera) == ["camera_model", "maker_note", "gps", "name"]
        scan = by_id[files["scan"].id]
        assert (scan["kind"], scan["confidence"]) == (KIND_DOCUMENT, CONFIDENCE_MEDIUM) and rules_of(scan) == ["paper_aspect", "white_border"]
        receipt = by_id[files["receipt"].id]
        assert (receipt["kind"], receipt["confidence"]) == (KIND_DOCUMENT, CONFIDENCE_LOW) and rules_of(receipt) == ["name"]
        square = by_id[files["square"].id]
        assert (square["kind"], square["confidence"]) == (KIND_UNKNOWN, CONFIDENCE_LOW)
        assert (by_id[video.id]["outcome"], by_id[video.id]["reason"]) == (OUTCOME_SKIPPED, SKIP_VIDEO)
        assert all("ts" not in item for item in sink.of("classify.item")), "the sink adds the stamp, not the pass"
        assert [name for name, _ in sink.events][0] == "classify.started" and [name for name, _ in sink.events][-1] == "classify.finished"
        run = catalog.last_run("personal", RUN_KIND_CLASSIFY)
        assert run.status == RUN_COMPLETE and run.counts["judged"] == 5 and run.counts["kinds"][KIND_DOCUMENT] == 2
        assert catalog.classification_for(files["scan"].id).evidence[1]["rule"] == "white_border"
        assert catalog.kind_counts() == {KIND_SCREENSHOT: 1, KIND_PHOTO: 1, KIND_DOCUMENT: 2, KIND_UNKNOWN: 1}

        # The second pass judges nothing: every row is present.
        again, sink2 = classify(config, catalog)
        assert (again.judged, again.present, again.skipped) == (0, 5, 1)
        assert {item["outcome"] for item in sink2.of("classify.item") if item["file_id"] != video.id} == {OUTCOME_PRESENT}
        assert again.kinds == report.kinds
        assert summary_line(again) == (
            "classify personal: ok; 6 file(s), 0 judged, 5 present, 1 skipped (video 1); "
            "kinds: photo 1, screenshot 1, document 2, unknown 1"
        )


def test_a_file_with_no_thumbnail_waits_and_a_changed_file_is_judged_again(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        shot = stage(catalog, config.staging_root / "personal" / "IMG_0005.PNG", SCREENSHOT)
        report, sink = classify(config, catalog)
        assert report.status is RunStatus.INCOMPLETE and report.exit_code is ExitCode.INCOMPLETE
        assert report.skipped_by_reason == {SKIP_NO_THUMBNAIL: 1} and "photoflow thumbnails" in report.message
        assert catalog.last_run("personal", RUN_KIND_CLASSIFY).status == RUN_INCOMPLETE
        assert catalog.classification_for(shot.id) is None
        thumbnails(config, catalog)
        report, _ = classify(config, catalog)
        assert report.status is RunStatus.OK and report.judged == 1
        first = catalog.classification_for(shot.id)
        assert first.kind == KIND_SCREENSHOT and first.sha256 == shot.sha256

        # Other bytes at the same path: a new judgement from the new picture.
        changed = stage(catalog, Path(shot.path), CAMERA, asset=shot.asset_id)
        assert changed.id == shot.id and changed.sha256 != shot.sha256
        report, _ = classify(config, catalog)
        assert report.skipped_by_reason == {SKIP_NO_THUMBNAIL: 1}, "the new bytes have no thumbnail yet"
        thumbnails(config, catalog)
        report, sink = classify(config, catalog)
        assert (report.judged, report.present) == (1, 0)
        row = catalog.classification_for(shot.id)
        assert (row.kind, row.sha256) == (KIND_PHOTO, changed.sha256) and row.thumbnail_key == f"{shot.id}-{changed.sha256[:16]}"
        # A file that left the catalog takes its row with it on the next pass.
        catalog.conn.execute("DELETE FROM files WHERE id = ?", (shot.id,))
        classify(config, catalog)
        assert catalog.classification_for(shot.id) is None


def test_a_png_with_camera_exif_keeps_its_camera_evidence_and_is_not_a_screenshot(tmp_path: Path) -> None:
    """The PNG rule checks the facts: a camera's EXIF in an `eXIf` chunk is read through the cache."""
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        camera_png = stage(catalog, config.staging_root / "personal" / "IMG_1000.PNG", CAMERA_PNG)
        shot = stage(catalog, config.staging_root / "personal" / "IMG_0005.PNG", SCREENSHOT)
        thumbnails(config, catalog)
        cache = ThumbnailCache(thumbnails_root_for(config))
        assert cache.facts(camera_png.id, camera_png.sha256) == CachedFacts(
            container="png", width=1170, height=2532, camera_make="Apple", camera_model="iPhone 13",
            has_maker_note=True, has_gps=True, latitude=41.875, longitude=-41.875,
        )
        assert cache.facts(shot.id, shot.sha256) == CachedFacts(container="png", width=1170, height=2532)
        report, sink = classify(config, catalog)
        by_id = {item["file_id"]: item for item in sink.of("classify.item")}
        judged = by_id[camera_png.id]
        assert rules_of(judged) == ["device_screen", "camera_model", "maker_note", "gps", "name"]
        assert "png_without_camera" not in rules_of(judged)
        assert judged["kind"] == KIND_PHOTO and judged["kind"] != KIND_SCREENSHOT
        assert any(e["detail"] == "camera model Apple iPhone 13" for e in judged["evidence"])
        assert rules_of(by_id[shot.id]) == ["device_screen", "png_without_camera", "name"]
        assert by_id[shot.id]["kind"] == KIND_SCREENSHOT


def test_an_entry_with_no_facts_sidecar_waits_for_the_thumbnail_pass_to_complete_it(tmp_path: Path) -> None:
    """A cache made before slice 13 has pictures and no facts: the pass skips, the next thumbnail pass fills in."""
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        shot = stage(catalog, config.staging_root / "personal" / "IMG_0005.PNG", SCREENSHOT)
        thumbnails(config, catalog)
        cache = ThumbnailCache(thumbnails_root_for(config))
        cache.facts_path(shot.id, shot.sha256).unlink()
        report, sink = classify(config, catalog)
        assert report.status is RunStatus.INCOMPLETE and report.skipped_by_reason == {SKIP_NO_FACTS: 1}
        assert "photoflow thumbnails" in report.message and catalog.classification_for(shot.id) is None
        item = sink.of("classify.item")[0]
        assert (item["outcome"], item["reason"]) == (OUTCOME_SKIPPED, SKIP_NO_FACTS)
        thumbnails(config, catalog)
        assert cache.facts(shot.id, shot.sha256) is not None
        report, _ = classify(config, catalog)
        assert report.status is RunStatus.OK and report.judged == 1
        assert catalog.classification_for(shot.id).kind == KIND_SCREENSHOT


def test_the_owner_wins_before_during_and_after_a_pass(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    sink = RecordingSink()
    stream = io.StringIO()
    with Catalog(config.catalog_path) as catalog:
        files = stage_five(config, catalog)
        square, shot = files["square"], files["screenshot"]
        # Before any pass: the word is recorded on a row of its own.
        assert set_owner_kind(config, file_id=square.id, kind="Document", catalog=catalog, sink=sink, stream=stream) is RunStatus.OK
        spoken = catalog.classification_for(square.id)
        assert (spoken.kind, spoken.owner_kind, spoken.effective_kind, spoken.judged) == (KIND_UNKNOWN, KIND_DOCUMENT, KIND_DOCUMENT, False)
        assert build_inspector(config, catalog, square.id).kind == KIND_DOCUMENT
        assert stream.getvalue().splitlines()[-1] == f"classify set {square.id}: document (your word; the pass judged unknown, low). Nothing moves."
        [owner] = sink.of("classify.owner")
        assert (owner["file_id"], owner["owner_kind_before"], owner["owner_kind"], owner["judged_kind"]) == (square.id, None, "document", "unknown")

        thumbnails(config, catalog)
        report, items = classify(config, catalog)
        assert report.owner_kinds == 1 and report.kinds[KIND_DOCUMENT] == 3, "the square counts as the owner's document"
        judged = next(item for item in items.of("classify.item") if item["file_id"] == square.id)
        assert (judged["kind"], judged["owner_kind"]) == (KIND_UNKNOWN, KIND_DOCUMENT), "the audit line carries both words"
        row = catalog.classification_for(square.id)
        assert (row.kind, row.owner_kind, row.effective_kind) == (KIND_UNKNOWN, KIND_DOCUMENT, KIND_DOCUMENT) and row.evidence
        assert row.judged and row.sha256 == square.sha256, "the pass judged the bytes and kept the owner's word"

        # Over a judgement: the pass judged screenshot, the owner says photo, a rerun keeps the owner's word.
        set_owner_kind(config, file_id=shot.id, kind=KIND_PHOTO, catalog=catalog, sink=sink, stream=stream)
        report, _ = classify(config, catalog)
        assert report.present == 5 and report.owner_kinds == 2
        assert catalog.classification_for(shot.id).effective_kind == KIND_PHOTO
        assert catalog.kind_counts() == {KIND_PHOTO: 2, KIND_DOCUMENT: 3}
        # The word survives a change of bytes and the re-judgement.
        stage(catalog, Path(shot.path), SQUARE, asset=shot.asset_id)
        thumbnails(config, catalog)
        classify(config, catalog)
        kept = catalog.classification_for(shot.id)
        assert (kept.kind, kept.owner_kind) == (KIND_UNKNOWN, KIND_PHOTO)
        # Withdrawn with `auto`: the pass's judgement shows again.
        set_owner_kind(config, file_id=shot.id, kind="auto", catalog=catalog, sink=sink, stream=stream)
        assert catalog.classification_for(shot.id).owner_kind is None
        assert stream.getvalue().splitlines()[-1].startswith(f"classify set {shot.id}: your word withdrawn; the file shows the pass's judgement, unknown (low)")
        assert sink.of("classify.owner")[-1]["owner_kind"] is None and sink.of("classify.owner")[-1]["owner_kind_before"] == KIND_PHOTO

        # Refusals change nothing.
        with pytest.raises(ClassifyError, match="is not a kind"):
            set_owner_kind(config, file_id=shot.id, kind="meme", catalog=catalog, sink=sink, stream=stream)
        with pytest.raises(ClassifyError, match="no file 999"):
            set_owner_kind(config, file_id=999, kind=KIND_PHOTO, catalog=catalog, sink=sink, stream=stream)
        assert len(sink.of("classify.owner")) == 3


def test_an_interrupted_pass_closes_its_run_row_and_keeps_the_batches_before_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from photoflow import classify as module

    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        files = stage_five(config, catalog)
        thumbnails(config, catalog)
        monkeypatch.setattr(module, "JUDGEMENT_BATCH", 2)
        seen: list[int] = []
        real = module.judge

        def judge_then_stop(facts, screens=DEVICE_SCREENS):
            seen.append(1)
            if len(seen) == 4:
                raise KeyboardInterrupt
            return real(facts, screens)

        monkeypatch.setattr(module, "judge", judge_then_stop)
        with pytest.raises(KeyboardInterrupt):
            classify(config, catalog)
        run = catalog.last_run("personal", RUN_KIND_CLASSIFY)
        assert run.status == RUN_INCOMPLETE and run.counts == {"interrupted": True}
        assert len(catalog.classification_rows()) == 2, "the first batch was committed, the half batch was not"
        monkeypatch.setattr(module, "judge", real)
        report, _ = classify(config, catalog)
        assert (report.judged, report.present) == (3, 2) and len(catalog.classification_rows()) == 5
        assert catalog.classification_for(files["camera"].id).kind == KIND_PHOTO


def test_the_config_table_adds_screens_and_is_validated(tmp_path: Path) -> None:
    assert device_screens_for(make_config(tmp_path)) == DEVICE_SCREENS
    extended = device_screens_for(make_config(tmp_path, classify=cli.ClassifyConfig(device_screens=((1000, 1000),))))
    assert extended[-1] == (1000, 1000, "a screen named in the config") and len(extended) == len(DEVICE_SCREENS) + 1

    def load(table: str) -> cli.Config:
        root = tmp_path.as_posix()
        (tmp_path / "config.toml").write_text(
            f"""
{table}
[paths]
staging_root = "{root}/staging"
catalog = "{root}/catalog/photoflow.sqlite"
audit_log_dir = "{root}/logs"

[period]
timezone = "America/Chicago"

[[accounts]]
name = "personal"
apple_id = "p@example.invalid"
session_dir = "{root}/sessions/personal"
""",
            encoding="utf-8",
        )
        return cli.load_config(tmp_path / "config.toml")

    assert load("").classify == cli.ClassifyConfig()
    assert load("[classify]\n").classify.device_screens == ()
    assert load('[classify]\ndevice_screens = ["1000x1000", "2000 X 1500"]\n').classify.device_screens == ((1000, 1000), (2000, 1500))
    with pytest.raises(cli.ConfigError, match=r"\[classify\] must be a table"):
        load("classify = 3\n")
    with pytest.raises(cli.ConfigError, match="list of \"WIDTHxHEIGHT\" strings"):
        load("[classify]\ndevice_screens = [1000]\n")
    with pytest.raises(cli.ConfigError, match="is not WIDTHxHEIGHT"):
        load('[classify]\ndevice_screens = ["wide"]\n')

    # The square is unknown under the built-in table. Naming its size in the
    # config afterwards reaches it on the next pass: the row was judged
    # under other rule inputs, so it is not `present`.
    plain = make_config(tmp_path)
    with Catalog(plain.catalog_path) as catalog:
        square = stage(catalog, plain.staging_root / "personal" / "image.png", SQUARE)
        shot = stage(catalog, plain.staging_root / "personal" / "IMG_0005.PNG", SCREENSHOT)
        thumbnails(plain, catalog)
        first, _ = classify(plain, catalog)
        before = catalog.classification_for(square.id)
        assert first.judged == 2 and before.kind == KIND_UNKNOWN and before.rules == rules_key(DEVICE_SCREENS)
    config = make_config(tmp_path, classify=cli.ClassifyConfig(device_screens=((1000, 1000),)))
    with Catalog(config.catalog_path) as catalog:
        report, _ = classify(config, catalog)
        assert (report.judged, report.present) == (2, 0), "every row was made under the old screen table"
        row = catalog.classification_for(square.id)
        assert row.kind == KIND_SCREENSHOT and row.evidence[0]["detail"] == "1000x1000 is the screen of a screen named in the config"
        assert row.rules == rules_key(device_screens_for(config)) != before.rules
        assert catalog.classification_for(shot.id).kind == KIND_SCREENSHOT
        again, _ = classify(config, catalog)
        assert (again.judged, again.present) == (0, 2), "the same inputs: present, as before"
    assert rules_key(DEVICE_SCREENS).startswith("v2:") and rules_key(tuple(reversed(DEVICE_SCREENS))) == rules_key(DEVICE_SCREENS)


def test_stopping_mid_pass_returns_after_the_current_file_and_a_rerun_finishes_the_rest_once(tmp_path: Path) -> None:
    from stop_helpers import StopAfter

    from photoflow.catalog import RUN_STOPPED

    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        for n in range(5):
            stage(catalog, config.staging_root / "personal" / f"IMG_000{n}.JPG", encode(picture(400 + n, 300, seed=n)))
        thumbnails(config, catalog)

        stopper = StopAfter(RecordingSink(), "classify.item", 2)
        with stopper.running():
            report = run_classify(config, account_name="personal", sink=stopper, catalog=catalog, stream=io.StringIO())
        assert report.status is RunStatus.STOPPED and report.judged == 2
        assert len(stopper.of("classify.item")) == 2, "it returned after the file it was on"
        run = catalog.last_run("personal", RUN_KIND_CLASSIFY)
        assert run.finished and run.status == RUN_STOPPED
        assert len(catalog.classification_rows()) == 2, "what was judged before the stop was written"

        rerun, _ = classify(config, catalog)
        assert rerun.status is RunStatus.OK and rerun.judged == 3 and rerun.present == 2
        assert len(catalog.classification_rows()) == 5, "one judgement per file, none twice"
        assert catalog.last_run("personal", RUN_KIND_CLASSIFY).status == RUN_COMPLETE
        again, _ = classify(config, catalog)
        assert again.judged == 0 and again.present == 5


# ----------------------------------------------------------------------
# Through main, and what the views read
# ----------------------------------------------------------------------


def write_config(tmp_path: Path) -> Path:
    root = tmp_path.as_posix()
    (tmp_path / "config.toml").write_text(
        f"""
[paths]
staging_root = "{root}/staging"
catalog = "{root}/catalog/photoflow.sqlite"
audit_log_dir = "{root}/logs"

[period]
timezone = "America/Chicago"

[[accounts]]
name = "personal"
apple_id = "p@example.invalid"
session_dir = "{root}/sessions/personal"

[[local_sources]]
name = "exports"
path = "{root}/source"
""",
        encoding="utf-8",
    )
    return tmp_path / "config.toml"


def test_the_classify_subcommand_through_main_against_the_audit_log(tmp_path: Path) -> None:
    config_path = write_config(tmp_path)
    config = cli.load_config(config_path)
    with Catalog(config.catalog_path) as catalog:
        shot = stage(catalog, config.staging_root / "personal" / "IMG_0005.PNG", SCREENSHOT)
        stage(catalog, config.staging_root / "exports" / "page.jpg", SCAN, account="exports")
    assert cli.main(["--config", str(config_path), "thumbnails"], stream=io.StringIO()) == 0

    stream = io.StringIO()
    code = cli.main(["--config", str(config_path), "classify"], stream=stream)
    assert code == 0, stream.getvalue()
    lines = stream.getvalue().splitlines()
    assert lines[0] == "classify personal: ok; 1 file(s), 1 judged, 0 present, 0 skipped; kinds: photo 0, screenshot 1, document 0, unknown 0"
    assert lines[1] == "classify exports: ok; 1 file(s), 1 judged, 0 present, 0 skipped; kinds: photo 0, screenshot 0, document 1, unknown 0"
    records = [json.loads(line) for line in (config.audit_log_dir / "photoflow.jsonl").read_text(encoding="utf-8").splitlines()]
    events = [r["event"] for r in records if r["event"].startswith("classify.")]
    assert events == ["classify.started", "classify.item", "classify.finished"] * 2
    item = next(r for r in records if r["event"] == "classify.item")
    assert item["kind"] == KIND_SCREENSHOT and item["evidence"][0]["rule"] == "device_screen" and "ts" in item and "run_id" in item
    assert not any("https://" in json.dumps(r) for r in records)

    # The owner's word, a rerun that judges nothing, and the refusals.
    stream = io.StringIO()
    assert cli.main(["--config", str(config_path), "classify", "set", str(shot.id), "document"], stream=stream) == 0
    assert stream.getvalue().strip() == f"classify set {shot.id}: document (your word; the pass judged screenshot, medium). Nothing moves."
    stream = io.StringIO()
    assert cli.main(["--config", str(config_path), "classify", "--account", "personal"], stream=stream) == 0
    assert stream.getvalue().startswith("classify personal: ok; 1 file(s), 0 judged, 1 present, 0 skipped; kinds: photo 0, screenshot 0, document 1, unknown 0 (owner's word on 1)")
    stream = io.StringIO()
    assert cli.main(["--config", str(config_path), "classify", "set", str(shot.id), "meme"], stream=stream) == int(ExitCode.CONFIG_ERROR)
    assert "is not a kind" in stream.getvalue()
    assert cli.main(["--config", str(config_path), "classify", "set", "999", "photo"], stream=io.StringIO()) == int(ExitCode.CONFIG_ERROR)
    assert cli.main(["--config", str(config_path), "classify", "--account", "nobody"], stream=io.StringIO()) == int(ExitCode.CONFIG_ERROR)
    records = [json.loads(line) for line in (config.audit_log_dir / "photoflow.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["owner_kind"] for r in records if r["event"] == "classify.owner"] == ["document"]


def test_the_browser_filters_by_kind_the_dashboard_counts_and_the_inspector_shows_the_evidence(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        files = stage_five(config, catalog)
        thumbnails(config, catalog)
        classify(config, catalog)

        index = build_browser(config, catalog)
        kinds = {item.name: item.kind for item in index.items}
        assert kinds == {
            "IMG_0005.PNG": KIND_SCREENSHOT, "IMG_0001.JPG": KIND_PHOTO, "page.jpg": KIND_DOCUMENT,
            "Receipt 2024-03-02.jpg": KIND_DOCUMENT, "image.png": KIND_UNKNOWN,
        }
        not_photos = build_browser(config, catalog, BrowserFilter(kind=KIND_NOT_PHOTO))
        assert sorted(item.name for item in not_photos.items) == ["IMG_0005.PNG", "Receipt 2024-03-02.jpg", "page.jpg"]
        assert (not_photos.matched, not_photos.total) == (3, 5) and not_photos.filter.chips() == (("kind", "Screenshots and documents"),)
        assert [item.name for item in build_browser(config, catalog, BrowserFilter(kind=KIND_SCREENSHOT)).items] == ["IMG_0005.PNG"]

        dashboard = build_dashboard(config, catalog)
        assert dashboard.kinds == {KIND_SCREENSHOT: 1, KIND_PHOTO: 1, KIND_DOCUMENT: 2, KIND_UNKNOWN: 1} and dashboard.not_photos == 3
        assert dashboard.problems == 0

        facts = build_inspector(config, catalog, files["scan"].id)
        lines = dict(facts.lines())
        assert lines["Kind"] == "document (medium)"
        evidence = [value for label, value in facts.lines() if label == "Kind evidence"]
        assert evidence[0] == "aspect 1.415 is A-series page (+1 document, rule paper_aspect)"
        assert "% of the thumbnail's edge is near white" in evidence[1] and evidence[1].endswith("(+4 document, rule white_border)")
        camera = build_inspector(config, catalog, files["camera"].id)
        assert dict(camera.lines())["Kind"] == "photo (high)"
        assert [value for label, value in camera.lines() if label == "Kind evidence"][0] == "camera model Apple iPhone 13 (+2 photo, rule camera_model)"
        assert camera.kind_item.kind == KIND_PHOTO and camera.kind_item.owner_kind is None
        assert KINDS == ("photo", "screenshot", "document", "unknown")
