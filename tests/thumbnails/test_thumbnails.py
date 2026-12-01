"""`photoflow.thumbnails`: the cache and the pass, on synthetic images. No Qt.

Every image here is drawn by Pillow in the test (a coloured rectangle, a
rotated one with an EXIF orientation), never a real photo. The catalog is
built straight through the `Catalog` API, so each test states exactly
which rows get which entries, and the pass is driven both as the function
and as `photoflow thumbnails` through `main` against the JSONL audit log.
"""

from __future__ import annotations

import hashlib
import io
import json
from dataclasses import replace
from pathlib import Path

import pytest
from PIL import Image

from photoflow import cli
from photoflow.catalog import RUN_COMPLETE, RUN_INCOMPLETE, RUN_KIND_THUMBNAILS, Catalog
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.icloud.adapter import AccountRef
from photoflow.local import LocalSourceRef
from photoflow.thumbnails import (
    GRID_EDGE,
    HEIC_SUPPORTED,
    LOOKUP_ABSENT,
    LOOKUP_PLACEHOLDER,
    OUTCOME_GENERATED,
    OUTCOME_MISSING,
    OUTCOME_PLACEHOLDER,
    OUTCOME_PRESENT,
    PLACEHOLDER_UNREADABLE,
    PLACEHOLDER_UNSUPPORTED,
    PLACEHOLDER_VIDEO,
    PREVIEW_EDGE,
    SIZE_GRID,
    SIZE_PREVIEW,
    CachedFacts,
    ThumbnailCache,
    ThumbnailError,
    cache_key,
    media_kind,
    render_thumbnails,
    run_thumbnails,
    thumbnail_batch,
    thumbnails_root_for,
)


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


def picture(width: int, height: int, colour=(40, 120, 200), *, fmt: str = "JPEG", orientation: int | None = None) -> bytes:
    image = Image.new("RGB", (width, height), colour)
    out = io.BytesIO()
    if orientation is not None:
        exif = Image.Exif()
        exif[0x0112] = orientation
        image.save(out, format=fmt, exif=exif.tobytes())
    else:
        image.save(out, format=fmt)
    return out.getvalue()


def stage(catalog: Catalog, path: Path, data: bytes, *, account: str = "personal", asset: str | None = None, role: str = "original"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    sha256 = hashlib.sha256(data).hexdigest()
    catalog.record(
        sha256=sha256, path=str(path), account=account, asset_id=asset or path.stem, byte_size=len(data), role=role
    )
    copy = catalog.copy_for_path(str(path))
    assert copy is not None and copy.id is not None
    return copy


def size_of(path: Path) -> tuple[int, int]:
    with Image.open(path) as image:
        return image.size


# ----------------------------------------------------------------------
# The cache
# ----------------------------------------------------------------------


def test_render_fits_the_long_edge_and_never_upscales() -> None:
    preview, grid = render_thumbnails(picture(4000, 3000))
    with Image.open(io.BytesIO(preview)) as image:
        assert image.size == (PREVIEW_EDGE, 960) and image.format == "JPEG"
    with Image.open(io.BytesIO(grid)) as image:
        assert image.size == (GRID_EDGE, 192) and image.format == "JPEG"

    preview, grid = render_thumbnails(picture(100, 300, fmt="PNG"))
    with Image.open(io.BytesIO(preview)) as image:
        assert image.size == (100, 300), "a small original keeps its size"
    with Image.open(io.BytesIO(grid)) as image:
        assert image.size == (85, GRID_EDGE)


def test_render_honours_the_exif_orientation() -> None:
    # Orientation 6 is "rotate 90 clockwise": a landscape file that is a
    # portrait picture. The thumbnail must be the picture, not the file.
    preview, _ = render_thumbnails(picture(400, 200, orientation=6))
    with Image.open(io.BytesIO(preview)) as image:
        assert image.size == (200, 400)


def test_render_rejects_bytes_that_are_not_a_picture() -> None:
    with pytest.raises(ThumbnailError):
        render_thumbnails(b"not a picture at all")


def test_generate_writes_both_sizes_keyed_by_id_and_hash(tmp_path: Path) -> None:
    cache = ThumbnailCache(tmp_path / "Thumbnails")
    source = tmp_path / "IMG_0001.JPG"
    data = picture(1600, 1200)
    source.write_bytes(data)
    sha256 = hashlib.sha256(data).hexdigest()

    assert cache.lookup(7, sha256).status == LOOKUP_ABSENT
    outcome = cache.generate(7, sha256, source)

    assert outcome.outcome == OUTCOME_GENERATED
    key = cache_key(7, sha256)
    assert key == f"7-{sha256[:16]}"
    grid = cache.lookup(7, sha256, SIZE_GRID)
    preview = cache.lookup(7, sha256, SIZE_PREVIEW)
    assert grid.ready and grid.path == tmp_path / "Thumbnails" / "grid" / f"{key}.jpg"
    assert preview.ready and preview.path == tmp_path / "Thumbnails" / "preview" / f"{key}.jpg"
    assert size_of(grid.path) == (GRID_EDGE, 192)
    assert size_of(preview.path) == (PREVIEW_EDGE, 960)
    assert not list((tmp_path / "Thumbnails").rglob("*.partial")), "installed through a rename, no partial left"
    assert cache.has(7, sha256)
    assert cache.generate(7, sha256, source).outcome == OUTCOME_PRESENT, "a second call does nothing"


def test_generate_writes_the_facts_sidecar_and_completes_an_entry_made_without_one(tmp_path: Path, monkeypatch) -> None:
    """Slice 13: the facts the classify pass reads come from the bytes the thumbnail pass already read."""
    import photoflow.thumbnails as module

    cache = ThumbnailCache(tmp_path / "Thumbnails")
    source = tmp_path / "IMG_0001.JPG"
    data = picture(1600, 1200, orientation=6)
    source.write_bytes(data)
    sha256 = hashlib.sha256(data).hexdigest()
    assert cache.facts(7, sha256) is None
    assert cache.generate(7, sha256, source).outcome == OUTCOME_GENERATED

    facts = cache.facts(7, sha256)
    assert facts == CachedFacts(container="jpeg", width=1600, height=1200), "the size as stored, no camera facts"
    assert cache.facts_path(7, sha256) == tmp_path / "Thumbnails" / "facts" / f"{cache_key(7, sha256)}.json"
    assert CachedFacts.from_json(facts.to_json()) == facts
    with pytest.raises(ValueError):
        CachedFacts.from_json("[]")

    # An entry from before the sidecar existed: the next generate writes
    # the facts from the bytes and leaves the pictures as they are.
    cache.facts_path(7, sha256).unlink()
    assert not cache.has(7, sha256)
    monkeypatch.setattr(module, "render_thumbnails", lambda data: (_ for _ in ()).throw(AssertionError("rendered again")))
    outcome = cache.generate(7, sha256, source)
    assert (outcome.outcome, outcome.message) == (OUTCOME_GENERATED, "facts added to an existing entry")
    assert cache.has(7, sha256) and cache.facts(7, sha256) == facts
    assert cache.generate(7, sha256, source).outcome == OUTCOME_PRESENT

    # A placeholder for bytes Pillow rejects carries facts too (the
    # container from the bytes, no size), and a video's marker needs none.
    bad = tmp_path / "bad.png"
    bad.write_bytes(b"\x89PNG\r\n\x1a\nnot really")
    bad_hash = hashlib.sha256(bad.read_bytes()).hexdigest()
    monkeypatch.undo()
    assert cache.generate(8, bad_hash, bad).outcome == OUTCOME_PLACEHOLDER
    assert cache.facts(8, bad_hash) == CachedFacts(container="png") and cache.has(8, bad_hash)
    movie = tmp_path / "clip.mov"
    movie.write_bytes(b"\x00\x00\x00\x14ftypqt  " + b"\x00" * 16)
    movie_hash = hashlib.sha256(movie.read_bytes()).hexdigest()
    assert cache.generate(9, movie_hash, movie).reason == PLACEHOLDER_VIDEO
    assert cache.facts(9, movie_hash) is None and cache.has(9, movie_hash)


def test_a_file_whose_bytes_changed_misses_the_cache_and_invalidate_removes_the_old_entry(tmp_path: Path) -> None:
    cache = ThumbnailCache(tmp_path / "Thumbnails")
    source = tmp_path / "IMG_0001.JPG"
    old = picture(800, 600)
    source.write_bytes(old)
    old_hash = hashlib.sha256(old).hexdigest()
    assert cache.generate(7, old_hash, source).outcome == OUTCOME_GENERATED

    new = picture(800, 600, (200, 30, 30))
    source.write_bytes(new)
    new_hash = hashlib.sha256(new).hexdigest()
    assert cache.lookup(7, new_hash).status == LOOKUP_ABSENT, "keyed by the hash, so new bytes miss"
    assert cache.generate(7, new_hash, source).outcome == OUTCOME_GENERATED
    assert cache.index() == {7: {old_hash[:16], new_hash[:16]}}

    removed = cache.invalidate(7, new_hash)

    assert removed == 3, "the old grid and preview entries and the facts sidecar"
    assert cache.index() == {7: {new_hash[:16]}}
    assert cache.lookup(7, new_hash).ready and cache.lookup(7, old_hash).status == LOOKUP_ABSENT
    assert cache.invalidate(7, new_hash) == 0


def test_bytes_that_are_not_the_catalogs_get_no_entry(tmp_path: Path) -> None:
    cache = ThumbnailCache(tmp_path / "Thumbnails")
    source = tmp_path / "IMG_0001.JPG"
    source.write_bytes(picture(800, 600))

    outcome = cache.generate(7, "0" * 64, source)

    assert outcome.outcome == OUTCOME_MISSING and outcome.reason == "hash_mismatch"
    assert cache.index() == {}, "nothing filed under a hash the bytes do not have"


def test_a_missing_file_is_missing_not_a_placeholder(tmp_path: Path) -> None:
    cache = ThumbnailCache(tmp_path / "Thumbnails")
    outcome = cache.generate(7, "0" * 64, tmp_path / "gone.jpg")
    assert outcome.outcome == OUTCOME_MISSING and outcome.reason == "file_missing"
    assert cache.lookup(7, "0" * 64).status == LOOKUP_ABSENT, "tried again next time"


def test_a_bad_file_gets_a_placeholder_that_is_not_retried(tmp_path: Path) -> None:
    cache = ThumbnailCache(tmp_path / "Thumbnails")
    source = tmp_path / "IMG_0001.JPG"
    data = b"\xff\xd8\xff" + b"garbage" * 100
    source.write_bytes(data)
    sha256 = hashlib.sha256(data).hexdigest()

    outcome = cache.generate(7, sha256, source)

    assert outcome.outcome == OUTCOME_PLACEHOLDER and outcome.reason == PLACEHOLDER_UNREADABLE
    assert outcome.message, "the decoder's words are carried"
    lookup = cache.lookup(7, sha256)
    assert lookup.status == LOOKUP_PLACEHOLDER and lookup.reason == PLACEHOLDER_UNREADABLE
    assert cache.lookup(7, sha256, SIZE_PREVIEW).status == LOOKUP_PLACEHOLDER
    assert cache.has(7, sha256)
    assert cache.generate(7, sha256, source).outcome == OUTCOME_PRESENT


def test_a_video_gets_the_generic_poster_placeholder(tmp_path: Path) -> None:
    cache = ThumbnailCache(tmp_path / "Thumbnails")
    source = tmp_path / "IMG_0001.MOV"
    source.write_bytes(b"\x00\x00\x00\x14ftypqt  ")
    sha256 = hashlib.sha256(source.read_bytes()).hexdigest()
    assert media_kind(source) == "video"

    outcome = cache.generate(7, sha256, source)

    assert outcome.outcome == OUTCOME_PLACEHOLDER and outcome.reason == PLACEHOLDER_VIDEO
    assert cache.lookup(7, sha256).reason == PLACEHOLDER_VIDEO
    assert cache.generate(7, "f" * 64, tmp_path / "missing.mov").outcome == OUTCOME_MISSING


def test_heic_is_decoded_when_the_decoder_is_here_and_a_placeholder_otherwise(tmp_path: Path) -> None:
    cache = ThumbnailCache(tmp_path / "Thumbnails")
    source = tmp_path / "IMG_0001.HEIC"
    if HEIC_SUPPORTED:
        # pi-heif only decodes, so the HEIC is a small synthetic file (a flat
        # 640x480 green picture) written once by an encoder and kept in
        # tests/fixtures.
        data = (Path(__file__).resolve().parents[1] / "fixtures" / "thumb_640x480.heic").read_bytes()
    else:
        data = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic" + b"\x00" * 64
    source.write_bytes(data)
    sha256 = hashlib.sha256(data).hexdigest()

    outcome = cache.generate(7, sha256, source)

    if HEIC_SUPPORTED:
        assert outcome.outcome == OUTCOME_GENERATED
        assert size_of(cache.lookup(7, sha256).path) == (GRID_EDGE, 192)
    else:
        assert outcome.outcome == OUTCOME_PLACEHOLDER and outcome.reason == PLACEHOLDER_UNSUPPORTED
        assert cache.lookup(7, sha256).reason == PLACEHOLDER_UNSUPPORTED


def test_a_write_error_is_one_missing_item_not_a_failed_pass(tmp_path: Path, monkeypatch) -> None:
    cache = ThumbnailCache(tmp_path / "Thumbnails")
    source = tmp_path / "IMG_0001.JPG"
    data = picture(50, 50)
    source.write_bytes(data)
    sha256 = hashlib.sha256(data).hexdigest()
    monkeypatch.setattr(ThumbnailCache, "_install", lambda self, dest, blob: (_ for _ in ()).throw(OSError(28, "No space left")))

    outcome = cache.generate(7, sha256, source)

    assert outcome.outcome == OUTCOME_MISSING and outcome.reason == "write_failed"
    assert "No space left" in outcome.message
    assert cache.lookup(7, sha256).status == LOOKUP_ABSENT
    bad = tmp_path / "bad.jpg"
    bad.write_bytes(b"nope")
    assert cache.generate(8, hashlib.sha256(b"nope").hexdigest(), bad).reason == "write_failed", "a placeholder write too"


def test_an_unsupported_marker_is_retried_once_a_decoder_is_here(tmp_path: Path, monkeypatch) -> None:
    import photoflow.thumbnails as module

    cache = ThumbnailCache(tmp_path / "Thumbnails")
    cache.write_placeholder(7, "a" * 64, PLACEHOLDER_UNSUPPORTED)
    monkeypatch.setattr(module, "HEIC_SUPPORTED", False)
    assert not cache.has(7, "a" * 64), "a marker with no facts sidecar is not settled (slice 13)"
    cache.write_facts(7, "a" * 64, CachedFacts(container="heif"))
    assert cache.has(7, "a" * 64) and cache.lookup(7, "a" * 64).reason == PLACEHOLDER_UNSUPPORTED
    monkeypatch.setattr(module, "HEIC_SUPPORTED", True)
    assert not cache.has(7, "a" * 64), "a build with the decoder makes the entry on the next pass"
    assert cache.lookup(7, "a" * 64).status == LOOKUP_ABSENT


def test_the_default_root_is_beside_the_catalog_and_the_key_is_read_from_config(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    assert thumbnails_root_for(config) == tmp_path / "catalog" / "Thumbnails"
    assert thumbnails_root_for(replace(config, thumbnails_root=tmp_path / "elsewhere")) == tmp_path / "elsewhere"

    base = f"""
[paths]
staging_root = "{tmp_path.as_posix()}/staging"
catalog = "{tmp_path.as_posix()}/catalog/photoflow.sqlite"
audit_log_dir = "{tmp_path.as_posix()}/logs"
{{extra}}
[period]
timezone = "America/Chicago"
[[accounts]]
name = "personal"
apple_id = "p@example.invalid"
session_dir = "{tmp_path.as_posix()}/sessions/personal"
"""
    path = tmp_path / "config.toml"
    path.write_text(base.format(extra=""), encoding="utf-8")
    assert cli.load_config(path).thumbnails_root is None, "absent means the documented default"
    path.write_text(base.format(extra=f'thumbnails_root = "{tmp_path.as_posix()}/thumbs"'), encoding="utf-8")
    assert cli.load_config(path).thumbnails_root == tmp_path / "thumbs"
    for bad in ('thumbnails_root = ""', f'thumbnails_root = "{tmp_path.as_posix()}/staging/thumbs"'):
        path.write_text(base.format(extra=bad), encoding="utf-8")
        with pytest.raises(cli.ConfigError):
            cli.load_config(path)
    # The default is checked too: a catalog inside the library would put the cache there.
    path.write_text(
        base.format(extra="").replace(f'catalog = "{tmp_path.as_posix()}/catalog/photoflow.sqlite"', f'catalog = "{tmp_path.as_posix()}/library/photoflow.sqlite"'),
        encoding="utf-8",
    )
    with pytest.raises(cli.ConfigError, match="default thumbnails folder"):
        cli.load_config(path)


# ----------------------------------------------------------------------
# The pass
# ----------------------------------------------------------------------


def test_the_pass_generates_every_recorded_file_once_and_is_resumable(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    sink = RecordingSink()
    out = io.StringIO()
    with Catalog(config.catalog_path) as catalog:
        first = stage(catalog, config.staging_root / "personal" / "IMG_0001.JPG", picture(800, 600))
        second = stage(catalog, config.staging_root / "personal" / "IMG_0002.JPG", picture(600, 800, (9, 9, 9)))
        stage(catalog, config.staging_root / "exports" / "scan.png", picture(300, 300, fmt="PNG"), account="exports")

        report = run_thumbnails(config, account_name="personal", sink=sink, catalog=catalog, stream=out)

        assert report.status is RunStatus.OK and report.exit_code is ExitCode.OK
        assert (report.files, report.generated, report.present, report.placeholder, report.missing) == (2, 2, 0, 0, 0)
        run = catalog.last_run("personal", RUN_KIND_THUMBNAILS)
        assert run.status == RUN_COMPLETE and run.counts == report.counts()
        assert catalog.last_run("exports", RUN_KIND_THUMBNAILS) is None, "one source at a time"
        items = sink.of("thumbnails.item")
        assert [(i["file_id"], i["outcome"]) for i in items] == [(first.id, "generated"), (second.id, "generated")]
        assert items[0]["kind"] == "image" and items[0]["sha256"] == first.sha256
        assert [e for e, _ in sink.events] == ["thumbnails.started", "thumbnails.item", "thumbnails.item", "thumbnails.finished"]
        assert sink.of("thumbnails.started")[0]["thumbnails_root"] == str(tmp_path / "catalog" / "Thumbnails")
        assert out.getvalue().startswith("thumbnails personal: ok; 2 file(s), 2 generated, 0 present")

        # A third file appears; the rerun generates it and skips the two.
        third = stage(catalog, config.staging_root / "personal" / "IMG_0003.JPG", picture(640, 480, (1, 2, 3)))
        sink.events.clear()
        again = run_thumbnails(config, account_name="personal", sink=sink, catalog=catalog, stream=out)

        assert (again.files, again.generated, again.present) == (3, 1, 2)
        assert [(i["file_id"], i["outcome"]) for i in sink.of("thumbnails.item")] == [
            (first.id, "present"), (second.id, "present"), (third.id, "generated"),
        ]
        cache = ThumbnailCache(thumbnails_root_for(config))
        for copy in (first, second, third):
            assert cache.lookup(copy.id, copy.sha256, SIZE_GRID).ready
            assert cache.lookup(copy.id, copy.sha256, SIZE_PREVIEW).ready


def test_the_pass_replaces_a_stale_entry_when_the_catalog_hash_moved(tmp_path: Path) -> None:
    """A repair re-staged other bytes under the same row: the old entry goes, a new one comes."""
    config = make_config(tmp_path)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        path = config.staging_root / "personal" / "IMG_0001.JPG"
        copy = stage(catalog, path, picture(800, 600))
        run_thumbnails(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO())
        cache = ThumbnailCache(thumbnails_root_for(config))
        old_key = cache_key(copy.id, copy.sha256)

        new = picture(800, 600, (250, 250, 0))
        path.write_bytes(new)
        new_hash = hashlib.sha256(new).hexdigest()
        catalog.conn.execute("UPDATE files SET sha256 = ? WHERE id = ?", (new_hash, copy.id))
        sink.events.clear()

        report = run_thumbnails(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO())

        assert (report.generated, report.invalidated) == (1, 3), "the old grid, preview and facts"
        assert sink.of("thumbnails.invalidated") == [
            {"account": "personal", "file_id": copy.id, "path": str(path), "entries": 3}
        ]
        assert not (cache.folder(SIZE_GRID) / f"{old_key}.jpg").exists()
        assert cache.lookup(copy.id, new_hash).ready
        assert sink.of("thumbnails.finished")[0]["invalidated"] == 3


def test_a_bad_file_and_a_missing_file_each_get_their_audit_line(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    sink = RecordingSink()
    out = io.StringIO()
    with Catalog(config.catalog_path) as catalog:
        bad = stage(catalog, config.staging_root / "personal" / "IMG_0001.JPG", b"\xff\xd8" + b"nope" * 50)
        gone = stage(catalog, config.staging_root / "personal" / "IMG_0002.JPG", picture(10, 10))
        Path(gone.path).unlink()
        video = stage(catalog, config.staging_root / "personal" / "IMG_0003.MOV", b"\x00\x00\x00\x14ftypqt  ", role="complement")
        good = stage(catalog, config.staging_root / "personal" / "IMG_0004.JPG", picture(50, 40))

        report = run_thumbnails(config, account_name="personal", sink=sink, catalog=catalog, stream=out)

        assert report.status is RunStatus.INCOMPLETE and report.exit_code is ExitCode.INCOMPLETE
        assert (report.files, report.generated, report.placeholder, report.missing) == (4, 1, 2, 1)
        assert report.message == "1 file(s) could not be read and have no thumbnail. Run: photoflow verify --account personal"
        assert catalog.last_run("personal", RUN_KIND_THUMBNAILS).status == RUN_INCOMPLETE
        by_id = {i["file_id"]: i for i in sink.of("thumbnails.item")}
        assert (by_id[bad.id]["outcome"], by_id[bad.id]["reason"]) == ("placeholder", "unreadable")
        assert by_id[bad.id]["message"]
        assert (by_id[gone.id]["outcome"], by_id[gone.id]["reason"]) == ("missing", "file_missing")
        assert (by_id[video.id]["outcome"], by_id[video.id]["reason"], by_id[video.id]["kind"]) == ("placeholder", "video", "video")
        assert by_id[video.id]["role"] == "complement"
        assert by_id[good.id]["outcome"] == "generated"
        assert "1 missing" in out.getvalue() and "photoflow verify --account personal" in out.getvalue()

        # The rerun retries the missing file only; the placeholders stand.
        Path(gone.path).write_bytes(picture(10, 10))
        sink.events.clear()
        again = run_thumbnails(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO())
        assert again.status is RunStatus.OK
        assert (again.generated, again.present, again.missing) == (1, 3, 0)


def test_an_interrupt_mid_pass_closes_the_row_incomplete_and_the_rerun_finishes(tmp_path: Path, monkeypatch) -> None:
    config = make_config(tmp_path)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        for n in range(3):
            stage(catalog, config.staging_root / "personal" / f"IMG_000{n}.JPG", picture(20 + n, 20))
        real = ThumbnailCache.generate
        calls = []

        def interrupting(self, file_id, sha256, source):
            calls.append(file_id)
            if len(calls) == 2:
                raise KeyboardInterrupt
            return real(self, file_id, sha256, source)

        monkeypatch.setattr(ThumbnailCache, "generate", interrupting)
        with pytest.raises(KeyboardInterrupt):
            run_thumbnails(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO())
        row = catalog.last_run("personal", RUN_KIND_THUMBNAILS)
        assert row.finished and row.status == RUN_INCOMPLETE and row.counts == {"interrupted": True}
        assert len(sink.of("thumbnails.item")) == 1, "the line for the first file was written before the interrupt"

        monkeypatch.setattr(ThumbnailCache, "generate", real)
        report = run_thumbnails(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO())
        assert (report.generated, report.present) == (2, 1)
        assert catalog.last_run("personal", RUN_KIND_THUMBNAILS).status == RUN_COMPLETE


def test_a_crash_mid_pass_closes_the_row_failed(tmp_path: Path, monkeypatch) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        stage(catalog, config.staging_root / "personal" / "IMG_0001.JPG", picture(20, 20))
        monkeypatch.setattr(ThumbnailCache, "generate", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk")))
        with pytest.raises(RuntimeError):
            run_thumbnails(config, account_name="personal", sink=RecordingSink(), catalog=catalog, stream=io.StringIO())
        row = catalog.last_run("personal", RUN_KIND_THUMBNAILS)
        assert row.status == "failed" and row.counts == {"crashed": True}


# ----------------------------------------------------------------------
# The engine's batch
# ----------------------------------------------------------------------


def test_a_batch_stops_at_its_limit_reports_the_rest_and_writes_no_run_row(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        copies = [
            stage(catalog, config.staging_root / "personal" / f"IMG_000{n}.JPG", picture(30 + n, 20)) for n in range(3)
        ]
        copies.append(stage(catalog, config.staging_root / "exports" / "a.png", picture(12, 12, fmt="PNG"), account="exports"))

        first = thumbnail_batch(config, catalog=catalog, sink=sink, limit=2)

        assert (first.generated, first.remaining, first.done) == (2, 2, False)
        assert first.file_ids == (copies[0].id, copies[1].id) and first.cursor == copies[1].id
        assert catalog.last_run("personal", RUN_KIND_THUMBNAILS) is None, "a batch is not a run"
        assert [i["outcome"] for i in sink.of("thumbnails.item")] == ["generated", "generated"]

        second = thumbnail_batch(config, catalog=catalog, sink=sink, limit=10, after_id=first.cursor)
        assert (second.generated, second.present, second.remaining) == (2, 0, 0)
        assert second.file_ids == (copies[2].id, copies[3].id), "every source, in id order, after the cursor"
        assert second.cursor == copies[3].id
        assert len(sink.of("thumbnails.item")) == 4, "no line for a row the batch skipped as present"

        third = thumbnail_batch(config, catalog=catalog, sink=sink, limit=10)
        assert (third.generated, third.present, third.remaining, third.done) == (0, 4, 0, True)
        assert third.file_ids == () and third.cursor == copies[3].id
        assert len(sink.of("thumbnails.item")) == 4, "present rows are silent in a batch"


def test_a_chain_of_batches_walks_missing_files_once_and_reaches_the_good_ones(tmp_path: Path) -> None:
    """The review's reproduction: thirty missing rows ahead of five good ones must not stall the chain."""
    config = make_config(tmp_path)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        gone = [stage(catalog, config.staging_root / "personal" / f"GONE_{n:03d}.JPG", picture(10, 10, (n, 0, 0))) for n in range(30)]
        for copy in gone:
            Path(copy.path).unlink()
        good = [stage(catalog, config.staging_root / "personal" / f"GOOD_{n}.JPG", picture(40, 30, (0, n, 0))) for n in range(5)]

        reports = []
        after_id = 0
        for _ in range(10):
            report = thumbnail_batch(config, catalog=catalog, sink=sink, limit=24, after_id=after_id)
            reports.append(report)
            after_id = report.cursor
            if report.done:
                break

        assert [(r.missing, r.generated, r.remaining) for r in reports] == [(24, 0, 11), (6, 5, 0)]
        assert [i["outcome"] for i in sink.of("thumbnails.item")].count("missing") == 30, "each missing row tried once"
        cache = ThumbnailCache(thumbnails_root_for(config))
        assert all(cache.lookup(copy.id, copy.sha256).ready for copy in good)


def test_a_chain_of_batches_completes_entries_whose_preview_is_gone(tmp_path: Path) -> None:
    """The review's reproduction: a grid entry alone is not a complete entry, and the chain must not stop on it."""
    config = make_config(tmp_path)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        copies = [
            stage(catalog, config.staging_root / "personal" / f"IMG_000{n}.JPG", picture(30 + n, 20)) for n in range(3)
        ]
        cache = ThumbnailCache(thumbnails_root_for(config))
        full = thumbnail_batch(config, catalog=catalog, sink=sink, limit=10)
        assert full.generated == 3 and full.remaining == 0
        for copy in copies:
            cache.path_for(copy.id, copy.sha256, SIZE_PREVIEW).unlink()
            assert not cache.has(copy.id, copy.sha256)

        reports = []
        after_id = 0
        for _ in range(10):
            report = thumbnail_batch(config, catalog=catalog, sink=sink, limit=1, after_id=after_id)
            reports.append(report)
            after_id = report.cursor
            if report.done:
                break

        assert [(r.generated, r.remaining) for r in reports] == [(1, 2), (1, 1), (1, 0)]
        assert all(cache.has(copy.id, copy.sha256) for copy in copies), "both sizes back for every row"
        assert all(cache.lookup(copy.id, copy.sha256, SIZE_PREVIEW).ready for copy in copies)


def test_a_batch_counts_a_marker_the_decoder_can_now_improve_on_as_work_left(tmp_path: Path, monkeypatch) -> None:
    import photoflow.thumbnails as module

    config = make_config(tmp_path)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        first = stage(catalog, config.staging_root / "personal" / "IMG_0001.JPG", picture(30, 20))
        heic = stage(catalog, config.staging_root / "personal" / "IMG_0002.HEIC", b"not a heic")
        cache = ThumbnailCache(thumbnails_root_for(config))
        cache.write_placeholder(heic.id, heic.sha256, PLACEHOLDER_UNSUPPORTED)
        cache.write_facts(heic.id, heic.sha256, CachedFacts(container="heif"))

        monkeypatch.setattr(module, "HEIC_SUPPORTED", False)
        settled = thumbnail_batch(config, catalog=catalog, sink=sink, limit=1)
        assert (settled.generated, settled.present, settled.remaining) == (1, 1, 0), "a settled marker is visited as present"

        monkeypatch.setattr(module, "HEIC_SUPPORTED", True)
        cache.path_for(first.id, first.sha256, SIZE_GRID).unlink()
        retry = thumbnail_batch(config, catalog=catalog, sink=sink, limit=1)
        assert (retry.generated, retry.remaining) == (1, 1), "the marker this build can improve on is still ahead"
        retry_rest = thumbnail_batch(config, catalog=catalog, sink=sink, limit=1, after_id=retry.cursor)
        assert retry_rest.present == 0 and retry_rest.remaining == 0
        assert [i["file_id"] for i in sink.of("thumbnails.item")][-1] == heic.id, "the marker row was tried"


def test_a_batch_for_named_files_visits_them_in_the_order_given(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        copies = [
            stage(catalog, config.staging_root / "personal" / f"IMG_000{n}.JPG", picture(30 + n, 20)) for n in range(3)
        ]
        wanted = [copies[2].id, copies[0].id, 99999]

        report = thumbnail_batch(config, catalog=catalog, sink=sink, limit=1, file_ids=wanted)

        assert report.file_ids == (copies[2].id,) and report.generated == 1 and report.cursor == 0
        assert report.remaining == 1, "the one named file the limit left; the unknown id is not a file"
        rest = thumbnail_batch(config, catalog=catalog, sink=sink, limit=5, file_ids=[copies[0].id, copies[2].id])
        assert rest.file_ids == (copies[0].id, copies[2].id) and rest.remaining == 0
        assert rest.present == 1, "a named row already present is reported so its cell repaints"
        assert len(sink.of("thumbnails.item")) == 2, "and gets no audit line"
        cache = ThumbnailCache(thumbnails_root_for(config))
        assert cache.lookup(copies[1].id, copies[1].sha256).status == LOOKUP_ABSENT, "not asked for, not made"


# ----------------------------------------------------------------------
# Stop
# ----------------------------------------------------------------------


def test_stopping_mid_pass_returns_after_the_current_file_and_a_rerun_finishes_the_rest_once(tmp_path: Path) -> None:
    from stop_helpers import StopAfter

    from photoflow.catalog import RUN_STOPPED

    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        for n in range(5):
            stage(catalog, config.staging_root / "personal" / f"IMG_000{n}.JPG", picture(30 + n, 20))
        cache = ThumbnailCache(thumbnails_root_for(config))

        stopper = StopAfter(RecordingSink(), "thumbnails.item", 2)
        with stopper.running():
            report = run_thumbnails(config, account_name="personal", sink=stopper, catalog=catalog, stream=io.StringIO())
        assert report.status is RunStatus.STOPPED and report.generated == 2 and report.files == 2
        assert len(stopper.of("thumbnails.item")) == 2, "it returned after the file it was on"
        run = catalog.last_run("personal", RUN_KIND_THUMBNAILS)
        assert run.finished and run.status == RUN_STOPPED
        assert len(cache.index()) == 2, "the finished entries are whole and nothing else was started"

        rerun = RecordingSink()
        report = run_thumbnails(config, account_name="personal", sink=rerun, catalog=catalog, stream=io.StringIO())
        assert report.status is RunStatus.OK and report.generated == 3 and report.present == 2
        assert len(cache.index()) == 5, "one entry per file, none twice"
        assert catalog.last_run("personal", RUN_KIND_THUMBNAILS).status == RUN_COMPLETE

        again = run_thumbnails(config, account_name="personal", sink=RecordingSink(), catalog=catalog, stream=io.StringIO())
        assert again.generated == 0 and again.present == 5


def test_a_stopped_batch_reports_what_is_left_and_chains_nothing_it_did_not_do(tmp_path: Path) -> None:
    from stop_helpers import StopAfter

    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        for n in range(4):
            stage(catalog, config.staging_root / "personal" / f"IMG_000{n}.JPG", picture(30 + n, 20))
        stopper = StopAfter(RecordingSink(), "thumbnails.item", 1)
        with stopper.running():
            report = thumbnail_batch(config, catalog=catalog, sink=stopper, limit=10)
        assert report.generated == 1 and report.remaining == 3 and report.cursor > 0
        rest = thumbnail_batch(config, catalog=catalog, sink=RecordingSink(), limit=10, after_id=report.cursor)
        assert rest.generated == 3 and rest.remaining == 0


# ----------------------------------------------------------------------
# Through main
# ----------------------------------------------------------------------


def test_the_thumbnails_subcommand_through_main_against_the_audit_log(tmp_path: Path) -> None:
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
    config = cli.load_config(tmp_path / "config.toml")
    with Catalog(config.catalog_path) as catalog:
        stage(catalog, config.staging_root / "personal" / "IMG_0001.JPG", picture(90, 60))
        stage(catalog, config.staging_root / "exports" / "scan.jpg", picture(60, 90), account="exports")

    stream = io.StringIO()
    code = cli.main(["--config", str(tmp_path / "config.toml"), "thumbnails"], stream=stream)

    assert code == 0, stream.getvalue()
    lines = stream.getvalue().splitlines()
    assert lines[0].startswith("thumbnails personal: ok; 1 file(s), 1 generated")
    assert lines[1].startswith("thumbnails exports: ok; 1 file(s), 1 generated")
    records = [json.loads(line) for line in (config.audit_log_dir / "photoflow.jsonl").read_text(encoding="utf-8").splitlines()]
    events = [r["event"] for r in records if r["event"].startswith("thumbnails.")]
    assert events == ["thumbnails.started", "thumbnails.item", "thumbnails.finished"] * 2
    items = [r for r in records if r["event"] == "thumbnails.item"]
    assert [(r["account"], r["outcome"]) for r in items] == [("personal", "generated"), ("exports", "generated")]
    assert all("ts" in r and "run_id" in r for r in items)
    assert sorted(p.name for p in (tmp_path / "catalog" / "Thumbnails").iterdir()) == ["facts", "grid", "preview"]

    # One source only, and a rerun generating nothing.
    stream = io.StringIO()
    assert cli.main(["--config", str(tmp_path / "config.toml"), "thumbnails", "--account", "exports"], stream=stream) == 0
    assert stream.getvalue().startswith("thumbnails exports: ok; 1 file(s), 0 generated, 1 present")
    stream = io.StringIO()
    assert cli.main(["--config", str(tmp_path / "config.toml"), "thumbnails", "--account", "nobody"], stream=stream) == int(ExitCode.CONFIG_ERROR)
    assert "no account or local source named 'nobody'" in stream.getvalue()
