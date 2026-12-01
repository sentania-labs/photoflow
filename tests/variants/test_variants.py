"""`photoflow.variants`: the perceptual hash, the index, the grouping and the pass, on synthetic variants. No Qt.

Every picture here is drawn by Pillow in the test (a scene with a sun, a
hill and a house, so the hash has structure to read), never a real photo.
The variants are built from it: resized, re-encoded at a low quality,
converted to PNG, cropped a little; and a clearly different scene that
must not match. The catalog is built through the `Catalog` API and the
thumbnail cache through `ThumbnailCache`, so each test states which rows
get which hashes, and the pass is driven both as the function and as
`photoflow variants` through `main` against the JSONL audit log. The
grouping alone is measured at a hundred thousand synthetic hashes.
"""

from __future__ import annotations

import hashlib
import io
import json
import random
import time
from datetime import timedelta
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from photoflow import cli
from photoflow.browser import STATE_VARIANT, BrowserFilter, build_browser
from photoflow.catalog import (
    RUN_COMPLETE,
    RUN_INCOMPLETE,
    RUN_KIND_VARIANTS,
    Catalog,
    DateRow,
    PerceptualHashRow,
    VariantMemberRow,
)
from photoflow.dashboard import build_dashboard
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.gui.browser_model import GridModel
from photoflow.icloud.adapter import AccountRef
from photoflow.inspector import build_inspector
from photoflow.local import LocalSourceRef
from photoflow.thumbnails import ThumbnailCache, render_thumbnails, run_thumbnails, thumbnails_root_for
from photoflow.variants import (
    DEFAULT_MAX_DISTANCE,
    OUTCOME_HASHED,
    OUTCOME_PRESENT,
    OUTCOME_SKIPPED,
    SKIP_NO_THUMBNAIL,
    SKIP_UNREADABLE,
    SKIP_VIDEO,
    HashIndex,
    dates_agree,
    dhash,
    format_label,
    group_hashes,
    hamming,
    image_dimensions,
    run_variants,
    suggest_keeper,
)

#: Measurements the result reports; filled by the big grouping test.
TIMINGS: dict[str, float] = {}


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def emit(self, event: str, fields) -> None:
        self.events.append((event, dict(fields)))

    def of(self, event: str) -> list[dict[str, object]]:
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


def scene(width: int, height: int, *, seed: int = 0) -> Image.Image:
    """A picture with structure at several scales: a sky, a sun, a hill, a house."""
    image = Image.new("RGB", (width, height))
    draw = ImageDraw.Draw(image)
    for y in range(height):
        draw.line([(0, y), (width, y)], fill=(40 + y * 120 // height, 90 + y * 60 // height, 200 - y * 100 // height))
    if seed == 0:
        draw.ellipse([width * 0.1, height * 0.1, width * 0.3, height * 0.35], fill=(250, 220, 60))
        draw.polygon([(0, height), (width * 0.5, height * 0.45), (width, height)], fill=(40, 120, 50))
        draw.rectangle([width * 0.55, height * 0.5, width * 0.8, height * 0.8], fill=(160, 70, 40))
        draw.polygon([(width * 0.5, height * 0.5), (width * 0.675, height * 0.3), (width * 0.85, height * 0.5)], fill=(90, 30, 20))
    else:
        # A different picture: the sun on the other side, no hill, a tower.
        draw.ellipse([width * 0.7, height * 0.05, width * 0.95, height * 0.4], fill=(250, 240, 200))
        draw.rectangle([width * 0.1, height * 0.2, width * 0.25, height * 0.95], fill=(60, 60, 70))
        draw.rectangle([width * 0.3, height * 0.6, width * 0.95, height * 0.95], fill=(20, 40, 90))
    return image


def encode(image: Image.Image, fmt: str = "JPEG", quality: int = 90) -> bytes:
    out = io.BytesIO()
    if fmt == "JPEG":
        image.save(out, format=fmt, quality=quality)
    else:
        image.save(out, format=fmt)
    return out.getvalue()


ORIGINAL = scene(1600, 1200)
VARIANTS = {
    "resized": encode(ORIGINAL.resize((640, 480), Image.Resampling.LANCZOS)),
    "low quality": encode(ORIGINAL, quality=25),
    "png": encode(ORIGINAL.resize((800, 600), Image.Resampling.LANCZOS), fmt="PNG"),
    "cropped a little": encode(ORIGINAL.crop((48, 36, 1552, 1164))),
}
DIFFERENT = encode(scene(1600, 1200, seed=1))


def grid_hash(data: bytes) -> int:
    """The hash the pass would compute: from the grid thumbnail of these bytes."""
    _preview, grid = render_thumbnails(data)
    return dhash(grid)


#: The capture date every staged file and synthetic hash row carries unless
#: a test says otherwise: the date guard admits only dated files.
CAPTURED = "2025-04-12T14:03:00"


def stage(catalog: Catalog, path: Path, data: bytes, *, account: str = "personal", asset: str | None = None, role: str = "original",
          dated: bool = True):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    sha256 = hashlib.sha256(data).hexdigest()
    catalog.record(sha256=sha256, path=str(path), account=account, asset_id=asset or path.stem, byte_size=len(data), role=role)
    copy = catalog.copy_for_path(str(path))
    assert copy is not None and copy.id is not None
    if dated:
        decide(catalog, copy, CAPTURED)
    return copy


def decide(catalog: Catalog, copy, chosen: str | None, confidence: str = "high") -> None:
    catalog.record_dates(
        [DateRow(file_id=copy.id, sha256=copy.sha256, confidence=confidence, chosen=chosen, source="exif", candidates_json="[]")]
    )


def thumbnails(config: cli.Config, catalog: Catalog) -> None:
    for name in config.source_names():
        run_thumbnails(config, account_name=name, sink=RecordingSink(), catalog=catalog, stream=io.StringIO())


def variants(config: cli.Config, catalog: Catalog, account: str = "personal"):
    sink = RecordingSink()
    report = run_variants(config, account_name=account, sink=sink, catalog=catalog, stream=io.StringIO())
    return report, sink


def hash_row(n: int, value: int, *, pending: bool = True, chosen: str | None = CAPTURED, confidence: str | None = "high",
             width: int = 4000, height: int = 3000, path: str | None = None, size: int = 1000, sha: str | None = None) -> PerceptualHashRow:
    return PerceptualHashRow(
        file_id=n, sha256=sha or f"{n:064x}", phash=value, width=width, height=height, pending=pending,
        path=path or f"/staging/personal/IMG_{n:04d}.JPG", byte_size=size, chosen=chosen, confidence=confidence,
    )


# ----------------------------------------------------------------------
# The hash on synthetic variants
# ----------------------------------------------------------------------


def test_the_variants_hash_within_the_default_distance_and_a_different_picture_does_not() -> None:
    original = grid_hash(encode(ORIGINAL))
    distances = {name: hamming(grid_hash(data), original) for name, data in VARIANTS.items()}
    assert all(distance <= DEFAULT_MAX_DISTANCE for distance in distances.values()), distances
    assert distances["resized"] <= 1 and distances["png"] <= 1, "a resize and a format change barely move the hash"
    assert hamming(grid_hash(DIFFERENT), original) > DEFAULT_MAX_DISTANCE * 2, "a different picture is far away"
    assert 0 <= original < (1 << 64)


def test_the_hash_is_pure_and_rejects_bytes_that_are_not_a_picture() -> None:
    assert dhash(encode(ORIGINAL)) == dhash(encode(ORIGINAL))
    with pytest.raises(ValueError):
        dhash(b"not a picture at all")
    assert hamming(0, (1 << 64) - 1) == 64 and hamming(5, 5) == 0


def test_dimensions_and_format_come_from_the_original(tmp_path: Path) -> None:
    path = tmp_path / "IMG_0001.JPG"
    path.write_bytes(encode(ORIGINAL))
    assert image_dimensions(path) == (1600, 1200)
    assert image_dimensions(tmp_path / "missing.jpg") is None
    (tmp_path / "clip.mov").write_bytes(b"not a movie")
    assert image_dimensions(tmp_path / "clip.mov") is None
    assert [format_label(p) for p in ("a.jpg", "b.JPEG", "c.heic", "d.png", "e.tif", "f.dng", "noext")] == [
        "JPEG", "JPEG", "HEIC", "PNG", "TIFF", "DNG", "",
    ]


# ----------------------------------------------------------------------
# The index and the threshold edges
# ----------------------------------------------------------------------


def flip(value: int, *bits: int) -> int:
    for bit in bits:
        value ^= 1 << bit
    return value


def test_the_index_finds_exactly_the_hashes_within_the_distance_at_the_edges() -> None:
    base = 0x5A5A_C3C3_0F0F_9999
    index = HashIndex()
    index.add("same", base)
    index.add("six", flip(base, 0, 17, 34, 51, 5, 60))
    index.add("seven", flip(base, 0, 17, 34, 51, 5, 60, 30))
    index.add("one chunk", flip(base, 1, 2, 3, 4, 5, 6))
    index.add("far", base ^ ((1 << 64) - 1))
    assert index.near(base, 6) == [("same", 0), ("one chunk", 6), ("six", 6)], "nearest first, then by key"
    assert index.near(base, 7) == [("same", 0), ("one chunk", 6), ("six", 6), ("seven", 7)]
    assert index.near(base, 0) == [("same", 0)]
    assert index.near(base, 5) == [("same", 0)]
    assert len(index) == 5 and "six" in index and index.hash_of("same") == base


def test_the_index_agrees_with_brute_force_on_random_hashes() -> None:
    rng = random.Random(7)
    hashes = {f"h{n}": rng.getrandbits(64) for n in range(1500)}
    # Plant neighbours at every distance from 0 to 8 around a few seeds.
    for n in range(40):
        seed = hashes[f"h{n}"]
        for distance in range(0, 9):
            hashes[f"p{n}-{distance}"] = flip(seed, *rng.sample(range(64), distance))
    index = HashIndex()
    for key, value in hashes.items():
        index.add(key, value)
    for max_distance in (0, 3, 6, 7, 8, 12, 16):
        for n in range(0, 40, 5):
            query = hashes[f"h{n}"]
            expected = sorted(
                ((key, hamming(value, query)) for key, value in hashes.items() if hamming(value, query) <= max_distance),
                key=lambda item: (item[1], item[0]),
            )
            assert index.near(query, max_distance) == expected, (max_distance, n)


def test_group_hashes_joins_at_the_distance_and_not_one_bit_past_it() -> None:
    base = 0x1234_5678_9ABC_DEF0
    rows = [
        hash_row(1, base),
        hash_row(2, flip(base, 3, 20, 40, 63, 9, 50)),
        hash_row(3, flip(base, 1, 11, 21, 31, 41, 51, 61)),
    ]
    assert hamming(rows[0].phash, rows[2].phash) == 7 and hamming(rows[1].phash, rows[2].phash) == 13
    grouping = group_hashes(rows, [], max_distance=6)
    assert len(grouping.written) == 1 and [m.file_id for m in grouping.written[0].members] == [1, 2]
    assert grouping.pending == 3 and grouping.settled == [1, 2, 3]
    wider = group_hashes(rows, [], max_distance=7)
    assert [m.file_id for m in wider.written[0].members] == [1, 2, 3], "seven bits from the keeper joins through it"
    assert [m.distance for m in wider.written[0].members] == [0, 6, 7]
    none = group_hashes(rows, [], max_distance=0)
    assert none.written == [] and none.settled == [1, 2, 3], "nothing within zero bits, every row still settled"


# ----------------------------------------------------------------------
# The keeper and the date guard
# ----------------------------------------------------------------------


def member(n: int, *, width: int, height: int, fmt: str, size: int = 100) -> VariantMemberRow:
    return VariantMemberRow(sha256=f"{n:064x}", group_id=0, file_id=n, distance=0, width=width, height=height, format=fmt, byte_size=size)


def test_the_suggested_keeper_is_most_pixels_then_original_format_then_earliest() -> None:
    big_jpeg = member(5, width=4032, height=3024, fmt="JPEG")
    small_heic = member(1, width=2016, height=1512, fmt="HEIC")
    assert suggest_keeper([small_heic, big_jpeg]).file_id == 5, "pixels first"
    same_size_jpeg = member(2, width=4032, height=3024, fmt="JPEG")
    same_size_heic = member(9, width=4032, height=3024, fmt="HEIC")
    assert suggest_keeper([same_size_jpeg, same_size_heic]).file_id == 9, "then the original format"
    png = member(7, width=4032, height=3024, fmt="PNG")
    assert suggest_keeper([same_size_jpeg, png]).file_id == 7, "a lossless export over a JPEG"
    later = member(8, width=4032, height=3024, fmt="JPEG")
    assert suggest_keeper([later, same_size_jpeg]).file_id == 2, "then the earliest row"
    unknown = member(3, width=None, height=None, fmt="")
    assert suggest_keeper([unknown, same_size_jpeg]).file_id == 2, "unknown size counts as none"
    with pytest.raises(ValueError):
        suggest_keeper([])


def test_the_date_guard_refuses_trusted_dates_apart_and_ignores_file_dates() -> None:
    base = 0x0F0F_F0F0_AAAA_5555
    near = flip(base, 2)
    tolerance = timedelta(seconds=120)
    a = hash_row(1, base, chosen="2025-04-12T14:03:00", confidence="high")
    # Two trusted dates an hour apart: not one picture, whatever the hash says.
    far = hash_row(2, near, chosen="2025-04-12T15:03:00", confidence="high")
    assert not dates_agree(a, far, tolerance)
    assert group_hashes([a, far], [], tolerance=tolerance).written == []
    # Inside the tolerance: grouped. The tolerance is the slice 4 number, configurable.
    close = hash_row(3, near, chosen="2025-04-12T14:04:30", confidence="medium")
    assert dates_agree(a, close, tolerance)
    assert [m.file_id for m in group_hashes([a, close], [], tolerance=tolerance).written[0].members] == [1, 3]
    assert group_hashes([a, close], [], tolerance=timedelta(seconds=30)).written == []
    assert len(group_hashes([a, far], [], tolerance=timedelta(hours=2)).written) == 1
    # A low date is the file's modification time, not a capture date: it
    # cannot agree with anything, so the pair is refused however close the
    # hashes (the spec asks for the hash and the date together).
    export = hash_row(4, near, chosen="2030-01-01T00:00:00", confidence="low")
    assert not dates_agree(a, export, tolerance)
    assert group_hashes([a, export], [], tolerance=tolerance).written == [], "a low date joins no group"
    same_day_low = hash_row(7, near, chosen="2025-04-12T14:03:00", confidence="low")
    assert not dates_agree(a, same_day_low, tolerance), "even a low date that happens to match is not evidence"
    assert group_hashes([a, same_day_low], [], tolerance=tolerance).written == []
    # No date at all: the same answer, both ways and between two undated files.
    undated = hash_row(5, near, chosen=None, confidence=None)
    assert not dates_agree(a, undated, tolerance) and not dates_agree(undated, a, tolerance)
    assert not dates_agree(undated, hash_row(8, near, chosen=None, confidence=None), tolerance)
    assert group_hashes([a, undated], [], tolerance=tolerance).written == []
    assert group_hashes([undated, hash_row(8, near, chosen=None, confidence=None)], [], tolerance=tolerance).written == []
    # An undated file is still settled by the pass, so it is not re-examined every run.
    assert group_hashes([a, undated], [], tolerance=tolerance).settled == [1, 5]
    # A date the catalog holds in a shape the guard cannot read is no date.
    garbled = hash_row(9, near, chosen="yesterday", confidence="high")
    assert not dates_agree(a, garbled, tolerance)
    # An instant against a wall clock is read in the configured zone.
    from zoneinfo import ZoneInfo

    zone = ZoneInfo("America/Chicago")
    instant = hash_row(6, near, chosen="2025-04-12T19:03:30+00:00", confidence="high")
    assert dates_agree(a, instant, tolerance, zone), "14:03 Chicago is 19:03 UTC in April"
    assert not dates_agree(a, instant, tolerance, ZoneInfo("UTC"))
    assert not dates_agree(a, instant, tolerance, None), "no zone: a wall clock and an instant cannot be compared"
    grouping = group_hashes([a, far, close], [], tolerance=tolerance)
    assert grouping.candidates == 6 and grouping.refused == 4, "each pending row sees the other two; the hour apart is refused both ways"
    assert [m.file_id for m in grouping.written[0].members] == [1, 3]


# ----------------------------------------------------------------------
# The grouping: exact copies, incremental recompute
# ----------------------------------------------------------------------


def test_exact_copies_are_one_member_and_a_group_never_splits_them() -> None:
    base = 0xABCD_EF01_2345_6789
    copy_a = hash_row(1, base, sha="c" * 64, width=4000, height=3000)
    copy_b = hash_row(2, base, sha="c" * 64, width=4000, height=3000)
    export = hash_row(3, flip(base, 7, 8), width=1000, height=750, path="/staging/exports/a.jpg")
    grouping = group_hashes([copy_a, copy_b, export], [])
    [change] = grouping.written
    assert [m.sha256 for m in change.members] == ["c" * 64, f"{3:064x}"], "the two copies are one member"
    assert change.members[0].file_id == 1 and change.keeper.sha256 == "c" * 64 and change.members[1].distance == 2
    assert grouping.settled == [1, 2, 3]
    alone = group_hashes([copy_a, copy_b], [])
    assert alone.written == [], "exact copies alone are a duplicate group, not a variant group"


def test_groups_are_recomputed_for_new_or_changed_hashes_only(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    original = encode(ORIGINAL)
    with Catalog(config.catalog_path) as catalog:
        first = stage(catalog, config.staging_root / "personal" / "IMG_0001.JPG", original)
        second = stage(catalog, config.staging_root / "personal" / "IMG_0001-small.JPG", VARIANTS["resized"])
        other = stage(catalog, config.staging_root / "personal" / "IMG_0002.JPG", DIFFERENT)
        thumbnails(config, catalog)
        report, sink = variants(config, catalog)
        assert (report.hashed, report.grouped, report.groups_written, report.groups) == (3, 3, 1, 1)
        [group] = catalog.variant_groups()
        assert [m.file_id for m in group.members] == [first.id, second.id] and group.keeper_file_id == first.id
        assert [(e["action"], e["members"]) for e in sink.of("variants.group")] == [("created", [first.id, second.id])]
        assert all(row.pending is False for row in catalog.perceptual_hash_rows())

        # A rerun: every hash present, nothing pending, no group touched.
        report, sink = variants(config, catalog)
        assert (report.hashed, report.present, report.grouped, report.groups_written) == (0, 3, 0, 0)
        assert sink.of("variants.group") == [] and [e["outcome"] for e in sink.of("variants.item")] == [OUTCOME_PRESENT] * 3

        # A new export arrives: only it is pending, and the existing group is updated in place.
        third = stage(catalog, config.staging_root / "exports" / "IMG_0001.png", VARIANTS["png"], account="exports")
        thumbnails(config, catalog)
        report, sink = variants(config, catalog, "exports")
        assert (report.hashed, report.grouped, report.groups_written, report.groups) == (1, 1, 1, 1)
        [updated] = catalog.variant_groups()
        assert updated.id == group.id and [m.file_id for m in updated.members] == [first.id, second.id, third.id]
        assert [(e["action"], e["group_id"]) for e in sink.of("variants.group")] == [("updated", group.id)]

        # The small export's bytes change to a different picture: it is
        # hashed again under the new bytes and leaves the group.
        Path(second.path).write_bytes(DIFFERENT + b"\x00")
        catalog.conn.execute("UPDATE files SET sha256 = ? WHERE id = ?", (hashlib.sha256(DIFFERENT + b"\x00").hexdigest(), second.id))
        # New bytes count as undecided; `photoflow dates` would decide them again.
        decide(catalog, catalog.copy_for_path(second.path), CAPTURED)
        thumbnails(config, catalog)
        report, sink = variants(config, catalog)
        changed = [e for e in sink.of("variants.item") if e["file_id"] == second.id]
        assert [e["outcome"] for e in changed] == [OUTCOME_HASHED]
        regrouped = catalog.variant_group(group.id)
        assert regrouped is not None and [m.file_id for m in regrouped.members] == [first.id, third.id]
        # The different picture (two files of it now) forms its own group,
        # and the old one still has two members.
        assert report.groups_written == 2 and report.groups == 2
        assert [m.file_id for g in catalog.variant_groups() if g.id != group.id for m in g.members] == [second.id, other.id]

        # The png leaves the catalog: the group is down to one member and dissolves.
        catalog.conn.execute("DELETE FROM files WHERE id = ?", (third.id,))
        report, sink = variants(config, catalog, "exports")
        assert [e["action"] for e in sink.of("variants.group")] == ["dissolved"]
        assert report.groups_dissolved == 1 and report.groups == 1
        assert catalog.variant_group_of(first.sha256) is None and catalog.perceptual_hash_for(third.id) is None


# ----------------------------------------------------------------------
# The pass: skips, resume, audit lines, run row
# ----------------------------------------------------------------------


def test_files_with_no_thumbnail_are_skipped_with_a_reason_and_the_pass_resumes(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        picture = stage(catalog, config.staging_root / "personal" / "IMG_0001.JPG", encode(ORIGINAL))
        video = stage(catalog, config.staging_root / "personal" / "IMG_0002.MOV", b"\x00\x00\x00\x14ftypqt  ", role="complement")
        broken = stage(catalog, config.staging_root / "personal" / "IMG_0003.JPG", b"not a picture")
        later = stage(catalog, config.staging_root / "personal" / "IMG_0004.JPG", VARIANTS["low quality"])
        cache = ThumbnailCache(thumbnails_root_for(config))
        for copy in (picture, video, broken):
            cache.generate(copy.id, copy.sha256, copy.path)
        # `later` has no thumbnail yet: the pass has not reached it.
        report, sink = variants(config, catalog)
        assert report.status is RunStatus.INCOMPLETE and report.exit_code is ExitCode.INCOMPLETE
        assert (report.files, report.hashed, report.skipped) == (4, 1, 3)
        assert report.skipped_by_reason == {SKIP_VIDEO: 1, SKIP_UNREADABLE: 1, SKIP_NO_THUMBNAIL: 1}
        assert "photoflow thumbnails --account personal" in report.message
        items = {e["file_id"]: e for e in sink.of("variants.item")}
        assert items[picture.id]["outcome"] == OUTCOME_HASHED and len(items[picture.id]["phash"]) == 16
        assert (items[picture.id]["width"], items[picture.id]["height"]) == (1600, 1200)
        assert (items[video.id]["outcome"], items[video.id]["reason"]) == (OUTCOME_SKIPPED, SKIP_VIDEO)
        assert (items[broken.id]["outcome"], items[broken.id]["reason"]) == (OUTCOME_SKIPPED, SKIP_UNREADABLE)
        assert (items[later.id]["outcome"], items[later.id]["reason"]) == (OUTCOME_SKIPPED, SKIP_NO_THUMBNAIL)
        assert all("sha256" in e and "path" in e for e in items.values())
        run = catalog.last_run("personal", RUN_KIND_VARIANTS)
        assert run.status == RUN_INCOMPLETE and run.counts["skipped_by_reason"] == report.skipped_by_reason
        assert [e for e, _ in sink.events] == ["variants.started"] + ["variants.item"] * 4 + ["variants.finished"]
        assert sink.of("variants.started")[0]["max_distance"] == DEFAULT_MAX_DISTANCE
        assert sink.of("variants.started")[0]["tolerance_seconds"] == 120

        # The thumbnail arrives; the next pass hashes only that file and groups it.
        cache.generate(later.id, later.sha256, later.path)
        report, sink = variants(config, catalog)
        assert report.status is RunStatus.OK and (report.hashed, report.present, report.skipped) == (1, 1, 2)
        assert report.groups == 1 and [m.file_id for m in catalog.variant_groups()[0].members] == [picture.id, later.id]
        assert catalog.last_run("personal", RUN_KIND_VARIANTS).status == RUN_COMPLETE
        assert catalog.last_run("personal", RUN_KIND_VARIANTS).counts["groups"] == 1


def test_an_interrupted_pass_closes_its_run_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        stage(catalog, config.staging_root / "personal" / "IMG_0001.JPG", encode(ORIGINAL))
        thumbnails(config, catalog)

        def boom(*args, **kwargs):
            raise KeyboardInterrupt

        monkeypatch.setattr("photoflow.variants.dhash", boom)
        with pytest.raises(KeyboardInterrupt):
            run_variants(config, account_name="personal", sink=RecordingSink(), catalog=catalog, stream=io.StringIO())
        run = catalog.last_run("personal", RUN_KIND_VARIANTS)
        assert run.finished and run.status == RUN_INCOMPLETE and run.counts == {"interrupted": True}


def test_the_summary_line_and_the_config_distance(tmp_path: Path) -> None:
    config = make_config(tmp_path, variants=cli.VariantsConfig(max_distance=0))
    with Catalog(config.catalog_path) as catalog:
        stage(catalog, config.staging_root / "personal" / "IMG_0001.JPG", encode(ORIGINAL))
        stage(catalog, config.staging_root / "personal" / "IMG_0002.JPG", VARIANTS["low quality"])
        thumbnails(config, catalog)
        stream = io.StringIO()
        sink = RecordingSink()
        report = run_variants(config, account_name="personal", sink=sink, catalog=catalog, stream=stream)
        assert report.groups == 0, "within zero bits the re-encode is not the same hash"
        assert stream.getvalue().startswith("variants personal: ok; 2 file(s), 2 hashed, 0 present, 0 skipped; 2 grouped, 0 group(s) written")
        assert sink.of("variants.started")[0]["max_distance"] == 0


def test_the_config_table_is_optional_and_validated(tmp_path: Path) -> None:
    root = tmp_path.as_posix()
    base = f"""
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
"""
    (tmp_path / "config.toml").write_text(base, encoding="utf-8")
    assert cli.load_config(tmp_path / "config.toml").variants.max_distance == DEFAULT_MAX_DISTANCE
    (tmp_path / "config.toml").write_text(base + "\n[variants]\nmax_distance = 10\n", encoding="utf-8")
    assert cli.load_config(tmp_path / "config.toml").variants.max_distance == 10
    for bad in ("max_distance = 17", "max_distance = -1", 'max_distance = "6"', "max_distance = true"):
        (tmp_path / "config.toml").write_text(base + f"\n[variants]\n{bad}\n", encoding="utf-8")
        with pytest.raises(cli.ConfigError, match="max_distance"):
            cli.load_config(tmp_path / "config.toml")
    (tmp_path / "config.toml").write_text("variants = 6\n" + base, encoding="utf-8")
    with pytest.raises(cli.ConfigError, match="must be a table"):
        cli.load_config(tmp_path / "config.toml")


def test_stopping_mid_pass_returns_after_the_current_file_and_a_rerun_finishes_the_rest_once(tmp_path: Path) -> None:
    from stop_helpers import StopAfter

    from photoflow.catalog import RUN_STOPPED

    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        for n in range(5):
            stage(catalog, config.staging_root / "personal" / f"IMG_000{n}.JPG", encode(scene(1600, 1200, seed=n)))
        thumbnails(config, catalog)

        stopper = StopAfter(RecordingSink(), "variants.item", 2)
        with stopper.running():
            report = run_variants(config, account_name="personal", sink=stopper, catalog=catalog, stream=io.StringIO())
        assert report.status is RunStatus.STOPPED and report.hashed == 2
        assert len(stopper.of("variants.item")) == 2, "it returned after the file it was on"
        assert stopper.of("variants.group") == [], "and did not go on to group a partial set"
        run = catalog.last_run("personal", RUN_KIND_VARIANTS)
        assert run.finished and run.status == RUN_STOPPED
        assert len(catalog.perceptual_hash_rows()) == 2, "the hashes made before the stop were written"

        rerun, _ = variants(config, catalog)
        assert rerun.status is RunStatus.OK and rerun.hashed == 3 and rerun.present == 2
        assert len(catalog.perceptual_hash_rows()) == 5, "one hash per file, none twice"
        assert catalog.last_run("personal", RUN_KIND_VARIANTS).status == RUN_COMPLETE
        again, _ = variants(config, catalog)
        assert again.hashed == 0 and again.present == 5


def test_a_stop_that_arrives_during_the_grouping_writes_no_group_and_the_rerun_groups_once(tmp_path: Path) -> None:
    from stop_helpers import StopAfter

    from photoflow.catalog import RUN_STOPPED

    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        original = encode(scene(1600, 1200, seed=3))
        stage(catalog, config.staging_root / "personal" / "IMG_0001.JPG", original)
        stage(catalog, config.staging_root / "personal" / "IMG_0002.JPG", encode(scene(1600, 1200, seed=3), quality=40))
        thumbnails(config, catalog)

        stopper = StopAfter(RecordingSink(), "variants.item", 2)
        with stopper.running():
            report = run_variants(config, account_name="personal", sink=stopper, catalog=catalog, stream=io.StringIO())
        assert report.status is RunStatus.STOPPED and report.hashed == 2
        assert stopper.of("variants.group") == [] and catalog.variant_member_counts() == {}
        assert catalog.last_run("personal", RUN_KIND_VARIANTS).status == RUN_STOPPED

        rerun, sink = variants(config, catalog)
        assert rerun.status is RunStatus.OK and rerun.hashed == 0 and rerun.groups == 1
        assert len(sink.of("variants.group")) == 1
        again, sink = variants(config, catalog)
        assert again.groups == 1 and sink.of("variants.group") == [], "grouped once, not again"


# ----------------------------------------------------------------------
# A hundred thousand rows
# ----------------------------------------------------------------------


def test_a_hundred_thousand_hashes_group_within_budget() -> None:
    rng = random.Random(11)
    rows: list[PerceptualHashRow] = []
    for n in range(100_000):
        rows.append(hash_row(n + 1, rng.getrandbits(64), chosen="2025-04-12T14:03:00", confidence="high"))
    # Two thousand planted variants within three bits, one in fifty rows.
    for n in range(0, 100_000, 50):
        twin = rows[n + 1]
        rows[n + 1] = hash_row(
            twin.file_id, flip(rows[n].phash, n % 64, (n * 7 + 1) % 64), width=1024, height=768,
            chosen="2025-04-12T14:03:30", confidence="high",
        )
    started = time.perf_counter()
    first = group_hashes(rows, [])
    TIMINGS["group_first_pass_100k_ms"] = (time.perf_counter() - started) * 1000
    assert len(first.written) == 2000 and all(len(change.members) == 2 for change in first.written)
    assert all(change.keeper.file_id % 50 == 1 for change in first.written), "the 4000x3000 row is the keeper"
    assert len(first.settled) == 100_000

    # The incremental pass: the catalog's groups stand, ten new rows arrive.
    from photoflow.catalog import VariantGroupRow

    existing = [
        VariantGroupRow(id=k + 1, keeper_sha256=change.keeper.sha256, keeper_file_id=change.keeper.file_id, max_distance=6,
                        members=tuple(VariantMemberRow(**{**m.__dict__, "group_id": k + 1, "keeper": m.sha256 == change.keeper.sha256}) for m in change.members))
        for k, change in enumerate(first.written)
    ]
    settled = [hash_row(row.file_id, row.phash, pending=False, width=row.width, height=row.height, chosen=row.chosen, confidence=row.confidence) for row in rows]
    new = [hash_row(100_001 + k, flip(rows[k * 50].phash, 5), chosen="2025-04-12T14:03:10", confidence="high") for k in range(10)]
    started = time.perf_counter()
    second = group_hashes(settled + new, existing)
    TIMINGS["group_incremental_100k_ms"] = (time.perf_counter() - started) * 1000
    assert second.pending == 10 and len(second.written) == 10 and second.dissolved == []
    assert all(change.group_id is not None and len(change.members) == 3 for change in second.written)
    assert second.settled == [100_001 + k for k in range(10)]

    assert TIMINGS["group_first_pass_100k_ms"] < 30_000, TIMINGS
    assert TIMINGS["group_incremental_100k_ms"] < 3_000, TIMINGS


# ----------------------------------------------------------------------
# Through main, and what the Browser, the Dashboard and the inspector show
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


def test_the_variants_subcommand_through_main_against_the_audit_log(tmp_path: Path) -> None:
    config_path = write_config(tmp_path)
    config = cli.load_config(config_path)
    with Catalog(config.catalog_path) as catalog:
        stage(catalog, config.staging_root / "personal" / "IMG_0001.JPG", encode(ORIGINAL))
        stage(catalog, config.staging_root / "exports" / "IMG_0001.png", VARIANTS["png"], account="exports")
    assert cli.main(["--config", str(config_path), "thumbnails"], stream=io.StringIO()) == 0

    stream = io.StringIO()
    code = cli.main(["--config", str(config_path), "variants"], stream=stream)
    assert code == 0, stream.getvalue()
    lines = stream.getvalue().splitlines()
    assert lines[0].startswith("variants personal: ok; 1 file(s), 1 hashed, 0 present, 0 skipped; 1 grouped, 0 group(s) written")
    assert lines[1].startswith("variants exports: ok; 1 file(s), 1 hashed, 0 present, 0 skipped; 1 grouped, 1 group(s) written, 0 dissolved, 1 variant group(s)")
    records = [json.loads(line) for line in (config.audit_log_dir / "photoflow.jsonl").read_text(encoding="utf-8").splitlines()]
    events = [r["event"] for r in records if r["event"].startswith("variants.")]
    assert events == [
        "variants.started", "variants.item", "variants.finished",
        "variants.started", "variants.item", "variants.group", "variants.finished",
    ]
    group = next(r for r in records if r["event"] == "variants.group")
    assert group["action"] == "created" and len(group["members"]) == 2
    assert group["distances"][0] == 0 and all(d <= DEFAULT_MAX_DISTANCE for d in group["distances"])
    assert all("ts" in r and "run_id" in r for r in records if r["event"] == "variants.item")

    # One source only, a rerun hashing nothing, and an unknown source.
    stream = io.StringIO()
    assert cli.main(["--config", str(config_path), "variants", "--account", "exports"], stream=stream) == 0
    assert stream.getvalue().startswith("variants exports: ok; 1 file(s), 0 hashed, 1 present")
    assert cli.main(["--config", str(config_path), "variants", "--account", "nobody"], stream=io.StringIO()) == int(ExitCode.CONFIG_ERROR)


def test_the_browser_folds_a_variant_group_the_dashboard_counts_it_and_the_inspector_lists_the_evidence(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        original = stage(catalog, config.staging_root / "personal" / "IMG_0001.JPG", encode(ORIGINAL))
        export = stage(catalog, config.staging_root / "exports" / "IMG_0001-export.jpg", VARIANTS["resized"], account="exports")
        twin = stage(catalog, config.staging_root / "exports" / "IMG_0001-copy.jpg", VARIANTS["resized"], account="exports", asset="copy")
        other = stage(catalog, config.staging_root / "personal" / "IMG_0002.JPG", DIFFERENT)
        for copy in (original, export, twin, other):
            decide(catalog, copy, "2025-04-12T14:03:00")
        thumbnails(config, catalog)
        report, _ = variants(config, catalog)
        variants(config, catalog, "exports")
        [group] = catalog.variant_groups()
        assert [m.file_id for m in group.members] == [original.id, export.id] and group.keeper_file_id == original.id

        index = build_browser(config, catalog)
        names = [item.name for item in index.items]
        assert names == ["IMG_0002.JPG", "IMG_0001.JPG"], "the group is one cell, led by the keeper"
        lead = index.items[1]
        assert lead.variant_group == group.id and lead.variant_keeper and lead.variant_size == 2 and lead.is_group
        [folded] = lead.variants
        # The export's exact copy is folded first (the copy leads, being
        # first in the catalog's newest-first order), then the pair folds
        # into the keeper's cell as one variant.
        assert folded.name == "IMG_0001-copy.jpg" and folded.group_size == 2, "the export keeps its exact copy"
        assert [m.name for m in folded.members] == ["IMG_0001-export.jpg"]
        narrowed = build_browser(config, catalog, BrowserFilter(state=STATE_VARIANT))
        assert [item.name for item in narrowed.items] == ["IMG_0001.JPG"] and narrowed.matched == 3
        assert narrowed.filter.chips() == (("state", "Variants"),)
        # The filter can also leave the keeper out: the first present cell leads.
        by_source = build_browser(config, catalog, BrowserFilter(source="exports"))
        assert [item.name for item in by_source.items] == ["IMG_0001-copy.jpg"] and by_source.items[0].variants == ()
        assert by_source.items[0].in_variant_group and not by_source.items[0].variant_keeper

        model = GridModel(index.items)
        model.layout(1000)
        assert model.toggle_group(1) is True
        assert [item.name for item in model.items] == ["IMG_0002.JPG", "IMG_0001.JPG", "IMG_0001-copy.jpg"]
        assert model.item(2).member_of == original.id
        assert model.toggle_group(2) is True, "the export is a copy group of its own and expands under the group"
        assert [item.name for item in model.items] == ["IMG_0002.JPG", "IMG_0001.JPG", "IMG_0001-copy.jpg", "IMG_0001-export.jpg"]
        assert model.item(3).member_of == twin.id
        assert model.toggle_group(3) is False, "toggling the copy collapses the export's copies"
        assert len(model.items) == 3
        assert model.toggle_group(1) is False and len(model.items) == 2

        dashboard = build_dashboard(config, catalog)
        [card] = dashboard.variant_groups
        assert card.group_id == group.id and card.size == 2 and card.keeper_file_id == original.id
        assert card.members[0].keeper and card.members[0].evidence == f"1600x1200 JPEG, {_kb(original.path)}, distance 0"
        assert card.members[1].copies == (("exports", export.path), ("exports", twin.path))
        assert len(dashboard.duplicate_groups) == 1 and dashboard.problems == 2, "the duplicate and the Variants cards are buttons"

        facts = build_inspector(config, catalog, twin.id)
        lines = dict((label, value) for label, value in facts.lines() if label == "Variant group")
        assert lines["Variant group"] == f"group {group.id}: 2 pictures within 6 bits, suggested keeper file {original.id} (a suggestion; nothing moves)"
        members = [value for label, value in facts.lines() if label == "Variant"]
        assert members[0].startswith(f"file {original.id}, 1600x1200 JPEG") and members[0].endswith("[suggested keeper]")
        assert members[1].startswith(f"file {export.id}, 640x480 JPEG") and ", 2 copies: " in members[1] and members[1].endswith("(this file)")
        keeper_facts = build_inspector(config, catalog, original.id)
        assert "suggested keeper this file" in dict(keeper_facts.lines())["Variant group"]
        assert build_inspector(config, catalog, other.id).variant_group is None


def _kb(path: str) -> str:
    from photoflow.dashboard import format_bytes

    return format_bytes(Path(path).stat().st_size)


# ----------------------------------------------------------------------
# The peer review's cases: no bridging through an undated file, no stale links
# ----------------------------------------------------------------------


def test_an_undated_file_never_bridges_two_dated_pictures_the_guard_kept_apart() -> None:
    """Three black frames hash alike; the undated one joins neither and the years stay apart."""
    tolerance = timedelta(seconds=120)
    old = hash_row(1, 0, chosen="2019-01-01T12:00:00", confidence="high")
    undated = hash_row(2, 0, chosen=None, confidence=None)
    new = hash_row(3, 0, chosen="2024-06-01T12:00:00", confidence="high")
    grouping = group_hashes([old, undated, new], [], tolerance=tolerance)
    assert grouping.written == [], "no two of the three have dates that agree"
    assert grouping.candidates == 6 and grouping.refused == 6 and grouping.settled == [1, 2, 3]
    # A low (file) date in the middle is the same as no date.
    low = hash_row(2, 0, chosen="2021-01-01T12:00:00", confidence="low")
    assert group_hashes([old, low, new], [], tolerance=tolerance).written == []
    # The dated frames group with a dated match of their own; the undated one stays out.
    old_twin = hash_row(4, flip(0, 5), chosen="2019-01-01T12:00:30", confidence="high")
    grouping = group_hashes([old, undated, new, old_twin], [], tolerance=tolerance)
    assert [[m.file_id for m in change.members] for change in grouping.written] == [[1, 4]]
    # The owner's own answer to a review is a capture date too.
    answered = hash_row(5, 0, chosen="2019-01-01T12:00:30", confidence="review_set")
    accepted = hash_row(6, 0, chosen="2024-06-01T12:00:30", confidence="review_accepted")
    grouping = group_hashes([old, answered, new, accepted], [], tolerance=tolerance)
    assert [[m.file_id for m in change.members] for change in grouping.written] == [[1, 5], [3, 6]]


def test_a_file_dated_after_it_was_hashed_is_judged_again_on_the_next_pass(tmp_path: Path) -> None:
    """An export held with a low date joins no group; the owner's `review set` and the place run give it a capture date and the next pass groups it.

    The real flow, not a faked decision row: `photoflow review` never
    rewrites the `dates` row (it stays `low` as evidence), so the guard
    has to read the owner's answer from the review and the placement.
    """
    from photoflow.catalog import ReviewRow
    from photoflow.place import run_place

    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        original = stage(catalog, config.staging_root / "personal" / "IMG_0001.JPG", encode(ORIGINAL))
        export = stage(catalog, config.staging_root / "personal" / "IMG_0002.JPG", VARIANTS["low quality"], dated=False)
        thumbnails(config, catalog)
        report, _sink = variants(config, catalog)
        assert report.hashed == 2 and report.groups_written == 0, "the undated export is hashed but joins nothing"
        assert catalog.variant_groups() == []
        again, _sink = variants(config, catalog)
        assert again.hashed == 0 and again.grouped == 0, "both rows are settled; nothing to judge"

        # `photoflow dates` finds only the file's modification time: a low
        # decision, and the file is held for review. Still no group.
        decide(catalog, export, "2030-01-01T00:00:00", confidence="low")
        catalog.hold_for_review(
            ReviewRow(
                file_id=export.id, sha256=export.sha256, reason="low", confidence="low",
                candidates_json='[{"source": "file", "key": "mtime", "value": "2030-01-01T00:00:00"}]',
            )
        )
        report, _sink = variants(config, catalog)
        assert report.grouped == 1 and report.groups_written == 0 and catalog.variant_groups() == []
        [row] = [r for r in catalog.perceptual_hash_rows() if r.file_id == export.id]
        assert (row.chosen, row.confidence, row.pending) == ("2030-01-01T00:00:00", "low", False)

        # The owner answers: `photoflow review set <id> <date>`. The decision
        # row still says low; the guard reads the answer.
        status = cli.run_review_command(
            config, action="set", account_name=None, file_id=export.id, value="2025-04-12T14:03:20",
            sink=RecordingSink(), index=catalog, stream=io.StringIO(),
        )
        assert status is RunStatus.OK and catalog.date_for(export.id).confidence == "low"
        [row] = [r for r in catalog.perceptual_hash_rows() if r.file_id == export.id]
        assert (row.chosen, row.confidence, row.pending) == ("2025-04-12T14:03:20", "review_set", True)
        report, sink = variants(config, catalog)
        assert report.grouped == 1 and report.groups_written == 1
        [group] = catalog.variant_groups()
        assert sorted(m.file_id for m in group.members) == sorted([original.id, export.id])
        assert [e["action"] for e in sink.of("variants.group")] == ["created"]

        # The place run moves the file under the answered date; the group holds.
        place = run_place(config, account_name="personal", sink=RecordingSink(), catalog=catalog, stream=io.StringIO())
        assert place.placed >= 1
        assert catalog.placements_for_file(export.id)[-1].reason == "review_set"
        [row] = [r for r in catalog.perceptual_hash_rows() if r.file_id == export.id]
        assert (row.chosen, row.confidence) == ("2025-04-12T14:03:20", "review_set") and row.path.startswith(str(config.library_root))
        report, sink = variants(config, catalog)
        assert report.groups == 1 and report.groups_dissolved == 0
        [group] = catalog.variant_groups()
        assert sorted(m.file_id for m in group.members) == sorted([original.id, export.id])


def test_a_touched_group_is_judged_from_the_current_hashes_not_its_old_links() -> None:
    """A group chained through a middle member loses it: the ends, eight bits apart, do not stay together."""
    from photoflow.catalog import VariantGroupRow

    base = 0x00FF_00FF_00FF_00FF
    left = hash_row(1, base, pending=False)
    middle = hash_row(2, flip(base, 1, 2, 3, 4), pending=False)
    right = hash_row(3, flip(base, 1, 2, 3, 4, 5, 6, 7, 8), pending=False)
    assert hamming(left.phash, right.phash) == 8
    first = group_hashes([left, middle, right], [], only_pending=False)
    [change] = first.written
    assert [m.file_id for m in change.members] == [1, 2, 3]
    existing = [
        VariantGroupRow(
            id=1, keeper_sha256=change.keeper.sha256, keeper_file_id=change.keeper.file_id, max_distance=6,
            members=tuple(VariantMemberRow(**{**m.__dict__, "group_id": 1, "keeper": m.sha256 == change.keeper.sha256}) for m in change.members),
        )
    ]
    # The middle file's bytes change to something that matches nothing.
    changed = hash_row(2, (1 << 64) - 1, pending=True)
    second = group_hashes([left, changed, right], existing)
    assert second.written == [] and [c.group_id for c in second.dissolved] == [1], "the ends no longer match: the group dissolves"
    assert second.settled == [2]
    # The middle file leaves the catalog instead: the same answer.
    gone = group_hashes([left, right], existing)
    assert gone.written == [] and [c.group_id for c in gone.dissolved] == [1] and gone.settled == []
    # The middle file changes but still matches the left end: the group keeps its id with two members.
    still_near = hash_row(2, flip(base, 9), pending=True)
    third = group_hashes([left, still_near, right], existing)
    [kept] = third.written
    assert kept.group_id == 1 and [m.file_id for m in kept.members] == [1, 2] and third.dissolved == []
    # A pending file that matches a member of an untouched group pulls the whole group into the closure.
    newcomer = hash_row(4, flip(base, 1, 2, 3, 4, 9), pending=True)
    fourth = group_hashes([left, middle, right, newcomer], existing)
    [grown] = fourth.written
    assert grown.group_id == 1 and sorted(m.file_id for m in grown.members) == [1, 2, 3, 4] and fourth.settled == [4]


def test_hashes_are_written_in_batches_and_an_interrupted_pass_keeps_the_batches_before_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import photoflow.variants as module

    config = make_config(tmp_path)
    monkeypatch.setattr(module, "HASH_BATCH", 2)
    with Catalog(config.catalog_path) as catalog:
        copies = [stage(catalog, config.staging_root / "personal" / f"IMG_{n:04d}.JPG", encode(ORIGINAL.resize((400 + n, 300)))) for n in range(5)]
        thumbnails(config, catalog)
        commits: list[int] = []
        real = Catalog.record_perceptual_hashes

        def counting(self, rows):
            rows = list(rows)
            commits.append(len(rows))
            if len(commits) == 2:
                raise KeyboardInterrupt
            return real(self, rows)

        monkeypatch.setattr(Catalog, "record_perceptual_hashes", counting)
        with pytest.raises(KeyboardInterrupt):
            run_variants(config, account_name="personal", sink=RecordingSink(), catalog=catalog, stream=io.StringIO())
        assert commits == [2, 2], "two files per transaction; the second batch was cut short"
        assert [row.file_id for row in catalog.perceptual_hash_rows()] == [copies[0].id, copies[1].id], "the first batch survived"
        monkeypatch.setattr(Catalog, "record_perceptual_hashes", real)
        report, sink = variants(config, catalog)
        assert (report.present, report.hashed) == (2, 3) and len(catalog.perceptual_hash_rows()) == 5
