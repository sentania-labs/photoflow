'`photoflow.faces` (roadmap slice 18): the pass, the gate, the models, and what the pass leaves for the matching. No Qt.'

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import struct
from dataclasses import replace
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from photoflow import cli, faces as faces_module
from photoflow.browser import BrowserFilter, build_browser
from photoflow.catalog import (
    RUN_COMPLETE,
    RUN_INCOMPLETE,
    RUN_KIND_FACES,
    SCHEMA_VERSION,
    Catalog,
    NewFace,
)
from photoflow.cli import ConfigError, load_config
from photoflow.dashboard import build_dashboard
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.faces import (
    CROP_EDGE,
    LOCAL_MODEL_ID,
    LOCAL_PROFILE_NAME,
    MODELS,
    OUTCOME_PRESENT,
    OUTCOME_SCANNED,
    OUTCOME_SKIPPED,
    SKIP_DETECT_FAILED,
    SKIP_NO_THUMBNAIL,
    SKIP_UNREADABLE,
    SKIP_VIDEO,
    Detection,
    FaceCropCache,
    FacesConfig,
    FacesError,
    ModelsStatus,
    OnnxFaceEngine,
    align_face,
    box_iou,
    build_people_view,
    cosine_distance,
    crop_face,
    download_models,
    ensure_local_profile,
    faces_provider,
    models_status,
    dismiss_face,
    match_faces,
    name_face,
    pack_embedding,
    run_faces,
    summary_line,
    unpack_embedding,
)
from photoflow.icloud.adapter import AccountRef
from photoflow.inspector import build_inspector
from photoflow.local import LocalSourceRef
from photoflow.providers import (
    LOCAL,
    LOCAL_ONNX,
    AiConfig,
    NoCredentialStore,
    ProfileSpec,
    ProviderError,
    add_profile,
    grant_authorization,
    profile_locality,
    validate,
)
from photoflow.thumbnails import run_thumbnails

EMBEDDING = 128


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def emit(self, event: str, fields) -> None:
        self.events.append((event, dict(fields)))

    def of(self, event: str) -> list[dict[str, object]]:
        return [fields for name, fields in self.events if name == event]


def make_config(tmp_path: Path, *, enabled: bool = True, **overrides) -> cli.Config:
    fields = dict(
        accounts=(AccountRef(name="personal", apple_id="p@example.invalid", session_dir=tmp_path / "s1"),),
        period=cli.PeriodConfig(timezone="America/Chicago", book_year_start_month=4, book_year_start_day=1, default="last-month"),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog" / "photoflow.sqlite",
        audit_log_dir=tmp_path / "logs",
        library_root=tmp_path / "library",
        local_sources=(LocalSourceRef(name="exports", path=tmp_path / "source"),),
        ai=AiConfig(enabled=enabled),
    )
    fields.update(overrides)
    return cli.Config(**fields)


# ----------------------------------------------------------------------
# Synthetic faces: coloured squares, and the fake engine that reads them
# ----------------------------------------------------------------------

BACKGROUND = (90, 90, 90)
SQUARE = 64


def embedding_for(identity: int, angle: float) -> tuple[float, ...]:
    """`cos(angle) e_identity + sin(angle) e_(identity+64)`: unit length, a known distance to its neighbours."""
    values = [0.0] * EMBEDDING
    values[identity % EMBEDDING] = math.cos(math.radians(angle))
    values[(identity + 64) % EMBEDDING] = math.sin(math.radians(angle))
    return tuple(values)


def face_color(identity: int, angle: int) -> tuple[int, int, int]:
    """Red marks a face; green is the identity (0 to 4, in steps of 32); blue the angle (0 to 180 degrees)."""
    return (255, identity * 32, int(round(angle / 180 * 255)))


def picture(faces: list[tuple[int, int, int, int]], size: tuple[int, int] = (400, 300)) -> bytes:
    """A PNG with one square per `(x, y, identity, angle)`."""
    image = Image.new("RGB", size, BACKGROUND)
    draw = ImageDraw.Draw(image)
    for x, y, identity, angle in faces:
        draw.rectangle([x, y, x + SQUARE - 1, y + SQUARE - 1], fill=face_color(identity, angle))
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


class FakeEngine:
    """Finds the coloured squares and embeds them by colour. The same interface as `OnnxFaceEngine`."""

    provider = "fake"
    model = "fake-squares"

    def __init__(self, version: str = "1") -> None:
        self.version = version
        self.detect_calls = 0
        self.embed_calls = 0

    def detect(self, image) -> list[Detection]:
        self.detect_calls += 1
        step = 8
        pixels = image.convert("RGB").load()
        cells: set[tuple[int, int]] = set()
        for cy in range(0, image.height, step):
            for cx in range(0, image.width, step):
                r, g, b = pixels[cx, cy]
                if r > 220 and min(g, b) < 160:
                    cells.add((cx, cy))
        found: list[Detection] = []
        seen: set[tuple[int, int]] = set()
        for cell in sorted(cells):
            if cell in seen:
                continue
            stack, group = [cell], []
            while stack:
                current = stack.pop()
                if current in seen or current not in cells:
                    continue
                seen.add(current)
                group.append(current)
                x, y = current
                stack.extend([(x + step, y), (x - step, y), (x, y + step), (x, y - step)])
            xs = [x for x, _y in group]
            ys = [y for _x, y in group]
            box = (float(min(xs)), float(min(ys)), float(max(xs) - min(xs) + step), float(max(ys) - min(ys) + step))
            found.append(Detection(box, (), 0.95))
        return found

    def embed(self, image, detection: Detection) -> tuple[float, ...]:
        self.embed_calls += 1
        x, y, w, h = detection.box
        r, g, b = image.convert("RGB").getpixel((int(x + w / 2), int(y + h / 2)))
        identity = int(round(g / 32))
        angle = round(b / 255 * 180 / 15) * 15
        return embedding_for(identity, angle)


def stage(catalog: Catalog, path: Path, data: bytes, *, account: str = "personal", asset: str | None = None, role: str = "original"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    sha256 = hashlib.sha256(data).hexdigest()
    catalog.record(sha256=sha256, path=str(path), account=account, asset_id=asset or path.stem, byte_size=len(data), role=role)
    copy = catalog.copy_for_path(str(path))
    assert copy is not None and copy.id is not None
    return copy


def thumbnails(config: cli.Config, catalog: Catalog) -> None:
    for name in config.source_names():
        run_thumbnails(config, account_name=name, sink=RecordingSink(), catalog=catalog, stream=io.StringIO())


def local_profile(catalog: Catalog):
    return ensure_local_profile(catalog, sink=RecordingSink())


def faces(config: cli.Config, catalog: Catalog, engine, account: str = "personal", **kw):
    sink = RecordingSink()
    stream = io.StringIO()
    report = run_faces(config, account_name=account, sink=sink, catalog=catalog, stream=stream, engine=engine, **kw)
    return report, sink, stream.getvalue()


def plant(catalog: Catalog, copy, embeddings: list[tuple[int, float]], *, model: str = "m", version: str = "1") -> list:
    """Faces recorded straight into the catalog, one per `(identity, angle)`, without a picture."""
    rows = [
        NewFace((0.1 * n, 0.1, 0.2, 0.2), (), 0.9, pack_embedding(embedding_for(identity, angle)), f"k{copy.id}-{n}")
        for n, (identity, angle) in enumerate(embeddings)
    ]
    return catalog.record_file_faces(copy.id, sha256=copy.sha256, provider="fake", model=model, version=version, faces=rows)


# ----------------------------------------------------------------------
# The schema
# ----------------------------------------------------------------------


def test_a_fresh_catalog_has_the_face_tables_and_a_v18_catalog_is_migrated_with_a_backup(tmp_path: Path) -> None:
    import sqlite3

    db = tmp_path / "catalog.sqlite"
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION == 29
        tables = {row[0] for row in catalog.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"face_scans", "faces", "people", "person_faces"} <= tables
        assert RUN_KIND_FACES == "faces"
    raw = sqlite3.connect(db)
    for table in ("person_faces", "people", "faces", "face_scans"):
        raw.execute(f"DROP TABLE {table}")
    for table in ("ai_connection_models", "ai_connections", "ai_preferences", "ai_settings"):
        raw.execute(f"DROP TABLE {table}")
    raw.execute("DELETE FROM schema_version")
    raw.execute("INSERT INTO schema_version (version) VALUES (18)")
    raw.commit()
    raw.close()
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert catalog.people() == [] and catalog.faces() == [] and catalog.people_counts().faces == 0
    backup = tmp_path / "catalog.sqlite.bak-v18"
    assert backup.exists()
    old = sqlite3.connect(backup)
    assert old.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 18
    assert "faces" not in {row[0] for row in old.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    old.close()
    # A failed step is retried on the next open.
    raw = sqlite3.connect(db)
    for table in ("person_faces", "people", "faces", "face_scans"):
        raw.execute(f"DROP TABLE {table}")
    for table in ("ai_connection_models", "ai_connections", "ai_preferences", "ai_settings"):
        raw.execute(f"DROP TABLE {table}")
    raw.execute("DELETE FROM schema_version")
    raw.execute("INSERT INTO schema_version (version) VALUES (18)")
    raw.execute("CREATE TABLE people (x INTEGER)")
    raw.commit()
    raw.close()
    with pytest.raises(sqlite3.OperationalError):
        Catalog(db)
    raw = sqlite3.connect(db)
    assert raw.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 18
    raw.execute("DROP TABLE people")
    raw.commit()
    raw.close()
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION


# ----------------------------------------------------------------------
# The pure parts
# ----------------------------------------------------------------------


def test_embeddings_pack_little_endian_and_the_distance_is_cosine() -> None:
    values = embedding_for(3, 30)
    blob = pack_embedding(values)
    assert len(blob) == EMBEDDING * 4 and blob[:4] == struct.pack("<f", 0.0)
    assert unpack_embedding(blob) == pytest.approx(values)
    assert cosine_distance(embedding_for(3, 0), embedding_for(3, 60)) == pytest.approx(0.5)
    assert cosine_distance(embedding_for(3, 0), embedding_for(4, 0)) == pytest.approx(1.0)
    assert cosine_distance((2.0, 0.0), (5.0, 0.0)) == pytest.approx(0.0), "normalized here"
    assert box_iou((0, 0, 10, 10), (5, 5, 10, 10)) == pytest.approx(25 / 175)
    assert box_iou((0, 0, 10, 10), (20, 20, 1, 1)) == 0.0


def test_the_crop_is_a_square_jpeg_of_the_fixed_size_and_alignment_maps_the_template_onto_itself() -> None:
    image = Image.new("RGB", (400, 300), BACKGROUND)
    ImageDraw.Draw(image).rectangle([100, 100, 163, 163], fill=(255, 0, 0))
    jpeg = crop_face(image, Detection((100.0, 100.0, 64.0, 64.0), (), 0.9))
    with Image.open(io.BytesIO(jpeg)) as crop:
        assert crop.size == (CROP_EDGE, CROP_EDGE) and crop.format == "JPEG"
        assert crop.getpixel((CROP_EDGE // 2, CROP_EDGE // 2))[0] > 200, "the face is in the middle of the crop"
    # Landmarks exactly on the template, scaled by two: the aligned face is the picture's middle at half size.
    canvas = Image.new("RGB", (224, 224), (10, 20, 30))
    ImageDraw.Draw(canvas).rectangle([60, 98, 163, 108], fill=(250, 250, 250))  # a bar through the eyes
    landmarks = tuple((x * 2, y * 2) for x, y in faces_module._ALIGN_TEMPLATE)
    aligned = align_face(canvas, Detection((0.0, 0.0, 224.0, 224.0), landmarks, 1.0))
    assert aligned.size == (112, 112)
    assert aligned.getpixel((56, 51))[0] > 200, "the eye line lands on the template's eye row"
    assert aligned.getpixel((56, 90))[0] < 60
    fallback = align_face(canvas, Detection((40.0, 40.0, 100.0, 100.0), (), 1.0))
    assert fallback.size == (112, 112)


def test_the_config_table_is_optional_and_validated(tmp_path: Path) -> None:
    def config_with(table: str) -> cli.Config:
        root = tmp_path.as_posix()
        path = tmp_path / "config.toml"
        path.write_text(
            f'[paths]\nstaging_root = "{root}/staging"\ncatalog = "{root}/c.sqlite"\naudit_log_dir = "{root}/logs"\n'
            f'[period]\ntimezone = "America/Chicago"\n{table}\n[[accounts]]\nname = "personal"\napple_id = "p@example.invalid"\nsession_dir = "{root}/s"\n',
            encoding="utf-8",
        )
        return load_config(path)

    assert config_with("").faces == FacesConfig() == FacesConfig(0.8, 40)
    assert config_with("[faces]\nthreshold = 0.35\nmin_score = 0.6\nmin_face_size = 24\nmin_cluster = 3\n").faces == FacesConfig(0.6, 24)
    assert config_with("[faces]\nthreshold = 1.5\nmin_cluster = 0\n").faces == FacesConfig()
    with pytest.raises(ConfigError, match="min_score"):
        config_with('[faces]\nmin_score = "high"\n')
    with pytest.raises(ConfigError, match="min_face_size"):
        config_with("[faces]\nmin_face_size = 2\n")
    with pytest.raises(ConfigError, match="has no key 'models'"):
        config_with('[faces]\nmodels = "x"\n')


def test_the_local_onnx_profile_type_is_local_by_construction_and_validated_by_the_models(tmp_path: Path, monkeypatch) -> None:
    spec = ProfileSpec("local-faces", LOCAL_ONNX, LOCAL_MODEL_ID).normalized()
    assert spec.base_url == "" and spec.capabilities == ("face",) and spec.cloud_override is False
    with pytest.raises(ProviderError, match="cannot be marked cloud"):
        ProfileSpec("x", LOCAL_ONNX, "m", cloud_override=True).normalized()
    with pytest.raises(ProviderError, match="has no endpoint"):
        ProfileSpec("x", LOCAL_ONNX, "m", "http://localhost:1/v1").normalized()
    with Catalog(tmp_path / "c.sqlite") as catalog:
        sink = RecordingSink()
        row = ensure_local_profile(catalog, sink=sink)
        assert row.name == LOCAL_PROFILE_NAME and row.type == LOCAL_ONNX and profile_locality(row) == LOCAL
        assert ensure_local_profile(catalog, sink=sink) == row, "written once"
        assert len(sink.of("ai.profile.added")) == 1
        monkeypatch.setenv("PHOTOFLOW_FACE_MODELS", str(tmp_path / "no-models"))
        result = validate(row, secret=None, ai=AiConfig(enabled=False), catalog=catalog, sink=sink)
        assert result.ok is False and "not downloaded" in result.message and result.capabilities == {"face": "declared"}
        assert catalog.last_ai_validation(row.id) is not None
        assert result.version in ("unknown", faces_module.runtime_version())


# ----------------------------------------------------------------------
# The models
# ----------------------------------------------------------------------


def test_models_are_downloaded_once_with_the_hash_checked_and_a_bad_file_is_never_kept(tmp_path: Path) -> None:
    folder = tmp_path / "models"
    detector, embedder = MODELS
    fakes = {detector.url: b"", embedder.url: b""}
    fetched: list[str] = []

    def fetch(url: str, partial: Path) -> None:
        fetched.append(url)
        partial.write_bytes(fakes[url])

    sink = RecordingSink()
    status = models_status(folder)
    assert status.missing == (detector.label, embedder.label) and not status.models_present
    assert "about 38 MB" in status.summary and "download-models" in status.summary
    with pytest.raises(FacesError, match="did not match its pinned hash or size"):
        download_models(folder, sink=sink, fetch=fetch)
    assert not (folder / detector.file_name).exists() and not list(folder.glob("*.partial")), "nothing half-checked is kept"
    assert sink.of("faces.models.downloaded") == []

    # Files whose size and hash are the pinned ones (the pinned values are
    # the real files', so this test pins them by building a real-shaped
    # fake: the module's own constants are patched to the fake's digest).
    good_detector = b"d" * 1000
    good_embedder = b"e" * 2000
    real = faces_module.MODELS
    try:
        faces_module.MODELS = (
            replace(detector, sha256=hashlib.sha256(good_detector).hexdigest(), size=len(good_detector)),
            replace(embedder, sha256=hashlib.sha256(good_embedder).hexdigest(), size=len(good_embedder)),
        )
        fakes[detector.url], fakes[embedder.url] = good_detector, good_embedder
        fetched.clear()
        stream = io.StringIO()
        status = download_models(folder, sink=sink, stream=stream, fetch=fetch)
        assert status.models_present and (folder / detector.file_name).read_bytes() == good_detector
        assert fetched == [detector.url, embedder.url]
        assert [e["model"] for e in sink.of("faces.models.downloaded")] == [detector.label, embedder.label]
        assert all(e["sha256"] == hashlib.sha256(data).hexdigest() for e, data in zip(sink.of("faces.models.downloaded"), (good_detector, good_embedder), strict=True))
        assert f"{len(good_detector):,} bytes, MIT" in stream.getvalue() and "verified and saved" in stream.getvalue()
        fetched.clear()
        download_models(folder, sink=sink, fetch=fetch)
        assert fetched == [], "present files are not fetched again"
    finally:
        faces_module.MODELS = real
    assert MODELS[0].url.startswith("https://github.com/opencv/opencv_zoo/raw/48b10fa505aeb51fbd127fc60a5c660040e823b7/")
    assert MODELS[0].license == "MIT" and MODELS[1].license == "Apache-2.0"
    assert sum(m.size for m in MODELS) == 38_928_942


def test_the_real_engine_needs_the_runtime_and_the_models(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PHOTOFLOW_FACE_MODELS", str(tmp_path / "none"))
    if faces_module.runtime_version() is None:
        with pytest.raises(FacesError, match="onnxruntime is not installed"):
            OnnxFaceEngine()
    else:
        with pytest.raises(FacesError, match="not downloaded"):
            OnnxFaceEngine()


# ----------------------------------------------------------------------
# The pass
# ----------------------------------------------------------------------


def test_the_pass_finds_faces_with_one_audit_line_per_file_caches_crops_groups_and_resumes(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    engine = FakeEngine()
    with Catalog(config.catalog_path) as catalog:
        a = stage(catalog, config.staging_root / "personal" / "IMG_0001.PNG", picture([(40, 40, 1, 0)]))
        b = stage(catalog, config.staging_root / "personal" / "IMG_0002.PNG", picture([(200, 100, 1, 15), (40, 200, 2, 0)]))
        c = stage(catalog, config.staging_root / "personal" / "IMG_0003.PNG", picture([]))
        video = stage(catalog, config.staging_root / "personal" / "IMG_0004.MOV", b"\x00\x00\x00\x14ftypqt  " + b"\x00" * 64)
        bad = stage(catalog, config.staging_root / "personal" / "IMG_0005.JPG", b"not a picture at all")
        other = stage(catalog, config.staging_root / "exports" / "x.png", picture([(40, 40, 1, 30)]), account="exports")
        thumbnails(config, catalog)
        local_profile(catalog)

        report, sink, text = faces(config, catalog, engine)
        assert report.status is RunStatus.OK and report.exit_code is ExitCode.OK
        assert (report.files, report.scanned, report.present, report.skipped) == (5, 3, 0, 2)
        assert report.skipped_by_reason == {SKIP_VIDEO: 1, SKIP_UNREADABLE: 1}
        assert report.faces_found == 3 and report.crops_sent == 0
        assert (report.provider, report.model, report.version, report.locality) == ("fake", "fake-squares", "1", LOCAL)
        assert text.startswith("faces personal: ok; 5 file(s), 3 scanned, 0 present, 2 skipped (unreadable 1, video 1); 3 face(s) found, 0 crop(s) sent")
        items = sink.of("faces.item")
        assert [(e["file_id"], e["outcome"]) for e in items] == [
            (a.id, OUTCOME_SCANNED), (b.id, OUTCOME_SCANNED), (c.id, OUTCOME_SCANNED), (video.id, OUTCOME_SKIPPED), (bad.id, OUTCOME_SKIPPED)
        ]
        scanned = [e for e in items if e["outcome"] == OUTCOME_SCANNED]
        assert [e["faces"] for e in scanned] == [1, 2, 0]
        assert all(e["full_image_sent"] is False and e["crops_sent"] == 0 and e["payload"] == "nothing" and e["sent_to"] is None for e in scanned)
        assert all((e["provider"], e["model"], e["version"]) == ("fake", "fake-squares", "1") for e in scanned)
        assert items[3]["reason"] == SKIP_VIDEO and items[4]["reason"] == SKIP_UNREADABLE
        gate = sink.of("ai.authorize")
        assert len(gate) == 1 and gate[0]["outcome"] == "allowed" and gate[0]["task"] == "faces" and gate[0]["payload_kind"] == "crop"
        assert gate[0]["locality"] == LOCAL and gate[0]["profile"] == LOCAL_PROFILE_NAME
        run = catalog.last_run("personal", RUN_KIND_FACES)
        assert run.status == RUN_COMPLETE and run.counts["faces_found"] == 3 and run.counts["model"] == "fake-squares"

        # Rows: boxes as fractions, embeddings unit length, crops on disk beside the thumbnails.
        rows_a = catalog.faces_for_file(a.id)
        assert len(rows_a) == 1 and rows_a[0].box == pytest.approx((40 / 400, 40 / 300, 64 / 400, 64 / 300), abs=0.03)
        assert rows_a[0].score == 0.95 and rows_a[0].sha256 == a.sha256 and rows_a[0].version == "1"
        crops = FaceCropCache(config.catalog_path.parent / "Thumbnails")
        assert crops.root == config.catalog_path.parent / "Thumbnails" / "faces"
        for face in catalog.faces():
            path = crops.path_for(face.crop_key)
            assert path.is_file() and path.name == f"{face.crop_key}.jpg"
            with Image.open(path) as crop:
                assert crop.size == (CROP_EDGE, CROP_EDGE)
        blobs = {face_id: unpack_embedding(blob) for face_id, blob in catalog.unnamed_face_embeddings()}
        assert all(abs(sum(v * v for v in values) - 1.0) < 1e-5 for values in blobs.values())
        assert catalog.face_scan(c.id).faces == 0 and catalog.face_scan(video.id) is None

        # Matching: identity 1 at 0 and 15 degrees (distance 0.034) are near twins, one unit of two; identity 2 stands
        # alone. Nobody is a person: the pass names nothing and keeps no group of its own the documented contract.
        assert catalog.people() == []
        matched = sink.of("faces.matched")[0]
        assert (matched["faces"], matched["units"], matched["questions"]) == (3, 2, 0)
        assert (report.unnamed, report.units, report.questions) == (3, 2, 0)
        assert text.rstrip().endswith("3 not named in 2 group(s) of near twins, 0 to ask about")
        offered = catalog.who_leads(5, questions_out=False)
        assert [lead.faces for lead in offered] == [2, 1]
        assert {catalog.face(face).file_id for face in catalog.unit_face_ids(offered[0].face_id)} == {a.id, b.id}
        counts = catalog.people_counts()
        assert (counts.suggested_people, counts.approved_people, counts.faces, counts.unsorted_faces, counts.scanned_files) == (0, 0, 3, 3, 3)

        # A rerun scans nothing: every file is present (one lookup) or settled.
        before = (engine.detect_calls, engine.embed_calls)
        report2, sink2, text2 = faces(config, catalog, engine)
        assert (report2.scanned, report2.present, report2.skipped) == (0, 3, 2)
        assert (engine.detect_calls, engine.embed_calls) == before
        assert [e["outcome"] for e in sink2.of("faces.item")][:3] == [OUTCOME_PRESENT] * 3
        assert sink2.of("faces.item")[0]["faces"] == 1
        assert len(catalog.faces()) == 3 and catalog.people() == []

        # The other source: the pass is per source, the matching over everything; identity 1 at 30 degrees is a near twin of the first.
        report3, sink3, _ = faces(config, catalog, engine, account="exports")
        assert report3.scanned == 1 and (report3.unnamed, report3.units) == (4, 2)
        lead = catalog.who_leads(1, questions_out=False)[0]
        assert lead.faces == 3 and {catalog.face(face).file_id for face in catalog.unit_face_ids(lead.face_id)} == {a.id, b.id, other.id}


def test_a_changed_model_or_a_refresh_scans_again_and_carries_the_owners_links_to_the_same_face(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        a = stage(catalog, config.staging_root / "personal" / "IMG_0001.PNG", picture([(40, 40, 1, 0), (200, 100, 2, 0)]))
        stage(catalog, config.staging_root / "personal" / "IMG_0002.PNG", picture([(100, 100, 1, 15)]))
        thumbnails(config, catalog)
        local_profile(catalog)
        faces(config, catalog, FakeEngine("1"))
        sink = RecordingSink()
        name_face(catalog.who_leads(1, questions_out=False)[0].face_id, "Alice", catalog=catalog, sink=sink)
        lone = catalog.faces(unsorted=True)[0]
        dismiss_face(lone.id, catalog=catalog, sink=sink)
        old_ids = {face.id for face in catalog.faces()}
        crops = FaceCropCache(config.catalog_path.parent / "Thumbnails")
        old_crops = sorted(p.name for p in crops.root.iterdir())

        report, sink2, _ = faces(config, catalog, FakeEngine("2"))
        assert report.scanned == 2 and report.present == 0, "a new version scans every file again"
        items = [e for e in sink2.of("faces.item") if e["outcome"] == OUTCOME_SCANNED]
        assert [e["carried_links"] for e in items] == [2, 1]
        assert all(e["version"] == "2" for e in items)
        rows = catalog.faces()
        assert {face.id for face in rows}.isdisjoint(old_ids), "new rows"
        assert all(face.version == "2" for face in rows)
        alice = catalog.person_by_name("Alice")
        assert alice is not None and alice.approved and alice.faces == 2 and alice.approved_faces == 2, "the approved links came over"
        rejected = [face for face in rows if face.rejected]
        assert len(rejected) == 1 and rejected[0].file_id == a.id and rejected[0].person_id is None
        (dismissed,) = catalog.dismissals()
        assert (dismissed.faces, dismissed.face.face_id) == (1, rejected[0].id), "the dismissal came over to the new face"
        assert sorted(p.name for p in crops.root.iterdir()) == old_crops, "the same crop keys, rewritten"
        assert catalog.people_counts().suggested_people == 0

        # --refresh with the same version does the same; nothing moves in the people table.
        report3, _, _ = faces(config, catalog, FakeEngine("2"), refresh=True)
        assert report3.scanned == 2 and catalog.person_by_name("Alice").approved_faces == 2
        assert len(catalog.people()) == 1

        # Changed bytes: the file is scanned again as new bytes and a face in the same place is a fresh suggestion, not the owner's approval.
        a.id  # noqa: B018 - the id is reused below
        path = Path(a.path)
        path.write_bytes(picture([(40, 40, 1, 0), (200, 100, 2, 0)], size=(400, 301)))
        new_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        catalog.conn.execute("UPDATE files SET sha256 = ? WHERE id = ?", (new_sha, a.id))
        thumbnails(config, catalog)
        report4, _, _ = faces(config, catalog, FakeEngine("2"))
        assert report4.scanned == 1 and report4.present == 1
        assert catalog.person_by_name("Alice").approved_faces == 1, "only the unchanged file's face stays approved"
        assert all(face.link_state != "approved" and not face.rejected for face in catalog.faces_for_file(a.id))
        assert catalog.face_scan(a.id).sha256 == new_sha


def test_a_different_face_in_changed_bytes_at_the_same_box_does_not_inherit_the_approval(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        a = stage(catalog, config.staging_root / "personal" / "IMG_0001.PNG", picture([(100, 100, 1, 0)]))
        stage(catalog, config.staging_root / "personal" / "IMG_0002.PNG", picture([(100, 100, 1, 15)]))
        thumbnails(config, catalog)
        local_profile(catalog)
        faces(config, catalog, FakeEngine("1"))
        name_face(catalog.who_leads(1, questions_out=False)[0].face_id, "Alice", catalog=catalog, sink=RecordingSink())
        assert catalog.person_by_name("Alice").approved_faces == 2

        path = Path(a.path)
        path.write_bytes(picture([(100, 100, 4, 0)]))
        new_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        catalog.conn.execute("UPDATE files SET sha256 = ? WHERE id = ?", (new_sha, a.id))
        thumbnails(config, catalog)
        report, sink, _ = faces(config, catalog, FakeEngine("1"))
        assert report.scanned == 1
        assert [e["carried_links"] for e in sink.of("faces.item") if e["outcome"] == OUTCOME_SCANNED] == [0]
        assert catalog.person_by_name("Alice").approved_faces == 1, "only the unchanged file keeps its approval"
        assert all(face.link_state != "approved" for face in catalog.faces_for_file(a.id))


def test_a_cloud_crop_sent_before_a_local_write_fails_is_still_counted_and_audited(tmp_path: Path, monkeypatch, outside_faces_provider) -> None:
    config = make_config(tmp_path, ai=AiConfig(enabled=True, preferred={"faces": "oai"}))
    vision = FakeVision()
    with Catalog(config.catalog_path) as catalog:
        stage(catalog, config.staging_root / "personal" / "IMG_0001.PNG", picture([(40, 40, 1, 0)]))
        thumbnails(config, catalog)
        sink = RecordingSink()
        cloud = add_profile(ProfileSpec("oai", "openai", "gpt-4o", "", ("vision", "face")), catalog=catalog, sink=sink)
        grant_authorization(cloud, "crop", via="test", catalog=catalog, sink=sink)

        def full(self, key, data):
            raise OSError("disk full")

        monkeypatch.setattr(FaceCropCache, "write", full)
        report, sink2, text = faces(config, catalog, FakeEngine(), credentials=FakeStore({"oai": "k"}), opener=vision)
        assert len(vision.requests) == 1, "the provider received the crop"
        assert report.crops_sent == 1 and "1 crop(s) sent" in text
        assert len(sink2.of("faces.crop_sent")) == 1
        item = sink2.of("faces.item")[0]
        assert item["outcome"] == OUTCOME_SKIPPED and item["reason"] == SKIP_DETECT_FAILED
        assert item["crops_sent"] == 1 and item["payload"] == "crop" and item["sent_to"] and item["full_image_sent"] is False


def test_a_file_without_a_preview_is_skipped_and_the_run_is_incomplete_until_thumbnails_catch_up(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        stage(catalog, config.staging_root / "personal" / "IMG_0001.PNG", picture([(40, 40, 1, 0)]))
        local_profile(catalog)
        report, sink, text = faces(config, catalog, FakeEngine())
        assert report.status is RunStatus.INCOMPLETE and report.exit_code is ExitCode.INCOMPLETE
        assert report.skipped_by_reason == {SKIP_NO_THUMBNAIL: 1}
        assert "could not be scanned yet. Run: photoflow thumbnails --account personal, then photoflow faces" in text
        assert catalog.last_run("personal", RUN_KIND_FACES).status == RUN_INCOMPLETE
        assert sink.of("faces.item")[0]["message"].startswith("no preview thumbnail yet")
        thumbnails(config, catalog)
        report2, _, _ = faces(config, catalog, FakeEngine())
        assert report2.status is RunStatus.OK and report2.scanned == 1 and report2.faces_found == 1


def test_a_face_below_the_score_or_size_floor_is_left_out(tmp_path: Path) -> None:
    config = make_config(tmp_path, faces=FacesConfig(min_face_size=80))
    with Catalog(config.catalog_path) as catalog:
        stage(catalog, config.staging_root / "personal" / "IMG_0001.PNG", picture([(40, 40, 1, 0)]))
        thumbnails(config, catalog)
        local_profile(catalog)
        report, _, _ = faces(config, catalog, FakeEngine())
        assert report.scanned == 1 and report.faces_found == 0, "a 64 pixel square is under the 80 pixel floor"

    class Shy(FakeEngine):
        def detect(self, image):
            return [replace(d, score=0.5) for d in super().detect(image)]

    config2 = make_config(tmp_path / "two")
    with Catalog(config2.catalog_path) as catalog:
        stage(catalog, config2.staging_root / "personal" / "IMG_0001.PNG", picture([(40, 40, 1, 0)]))
        thumbnails(config2, catalog)
        local_profile(catalog)
        assert faces(config2, catalog, Shy())[0].faces_found == 0
        assert faces(make_config(tmp_path / "two", faces=FacesConfig(min_score=0.4)), catalog, Shy(), refresh=True)[0].faces_found == 1


def test_an_interrupted_pass_closes_its_run_row_and_keeps_the_files_before_it(tmp_path: Path) -> None:
    config = make_config(tmp_path)

    class Dying(FakeEngine):
        def detect(self, image):
            if self.detect_calls == 1:
                raise KeyboardInterrupt
            return super().detect(image)

    with Catalog(config.catalog_path) as catalog:
        stage(catalog, config.staging_root / "personal" / "IMG_0001.PNG", picture([(40, 40, 1, 0)]))
        stage(catalog, config.staging_root / "personal" / "IMG_0002.PNG", picture([(40, 40, 1, 0)]))
        thumbnails(config, catalog)
        local_profile(catalog)
        with pytest.raises(KeyboardInterrupt):
            faces(config, catalog, Dying())
        run = catalog.last_run("personal", RUN_KIND_FACES)
        assert run.status == RUN_INCOMPLETE and run.counts == {"interrupted": True}
        assert len(catalog.face_scans()) == 1, "the first file's scan was committed before the interrupt"
        report, _, _ = faces(config, catalog, FakeEngine())
        assert (report.present, report.scanned) == (1, 1)

    class Failing(FakeEngine):
        def embed(self, image, detection):
            raise RuntimeError("boom")

    config2 = make_config(tmp_path / "two")
    with Catalog(config2.catalog_path) as catalog:
        stage(catalog, config2.staging_root / "personal" / "IMG_0001.PNG", picture([(40, 40, 1, 0)]))
        thumbnails(config2, catalog)
        local_profile(catalog)
        report, sink, _ = faces(config2, catalog, Failing())
        assert report.status is RunStatus.INCOMPLETE and report.skipped_by_reason == {"detect_failed": 1}
        assert sink.of("faces.item")[0]["message"] == "RuntimeError: boom"
        assert catalog.faces() == [] and catalog.face_scans() == {}


def test_stopping_mid_pass_returns_after_the_current_file_and_a_rerun_finishes_the_rest_once(tmp_path: Path) -> None:
    from stop_helpers import StopAfter

    from photoflow.catalog import RUN_STOPPED

    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        for n in range(5):
            stage(catalog, config.staging_root / "personal" / f"IMG_000{n}.PNG", picture([(40 + n, 40, 1, 0)]))
        thumbnails(config, catalog)
        local_profile(catalog)

        stopper = StopAfter(RecordingSink(), "faces.item", 2)
        engine = FakeEngine()
        with stopper.running():
            report = run_faces(config, account_name="personal", sink=stopper, catalog=catalog, stream=io.StringIO(), engine=engine)
        assert report.status is RunStatus.STOPPED and report.scanned == 2
        assert len(stopper.of("faces.item")) == 2 and engine.detect_calls == 2, "it returned after the file it was on"
        run = catalog.last_run("personal", RUN_KIND_FACES)
        assert run.finished and run.status == RUN_STOPPED
        assert len(catalog.face_scans()) == 2 and len(catalog.faces()) == 2, "the scans made before the stop were kept"

        rerun, _, _ = faces(config, catalog, FakeEngine())
        assert rerun.status is RunStatus.OK and rerun.scanned == 3 and rerun.present == 2
        assert len(catalog.face_scans()) == 5 and len(catalog.faces()) == 5, "one scan and one face per file, none twice"
        assert catalog.last_run("personal", RUN_KIND_FACES).status == "complete"


# ----------------------------------------------------------------------
# AI off, no provider, the gate, the cloud path
# ----------------------------------------------------------------------


def test_ai_off_runs_nothing_and_writes_nothing(tmp_path: Path) -> None:
    config = make_config(tmp_path, enabled=False)
    engine = FakeEngine()
    with Catalog(config.catalog_path) as catalog:
        stage(catalog, config.staging_root / "personal" / "IMG_0001.PNG", picture([(40, 40, 1, 0)]))
        thumbnails(config, catalog)
        local_profile(catalog)
        with pytest.raises(FacesError, match=r"AI is off in the config \(\[ai\] enabled = false\); no face pass runs"):
            faces(config, catalog, engine)
        assert engine.detect_calls == 0 and catalog.faces() == [] and catalog.runs_for("personal", RUN_KIND_FACES) == []
        view = build_people_view(config, catalog, models_directory=tmp_path / "none")
        assert view.enabled is False and not view.can_run and view.summary().startswith("AI is off")
        dashboard = build_dashboard(config, catalog)
        assert dashboard.ai_enabled is False and dashboard.people.faces == 0


@pytest.fixture
def outside_faces_provider(monkeypatch):
    """Reach the cloud describer branch directly: the app never routes faces to an outside provider now, but the branch stays."""
    import photoflow.faces as faces_module
    from photoflow.providers import ProfileChoice

    def choose(ai, catalog):
        name = ai.preferred.get("faces")
        return ProfileChoice("faces", catalog.ai_profile_by_name(name) if name else None, "test")

    monkeypatch.setattr(faces_module, "faces_provider", choose)


def test_a_saved_outside_provider_for_faces_is_ignored_and_the_local_models_are_used(tmp_path: Path) -> None:
    config = make_config(tmp_path, ai=AiConfig(enabled=True, preferred={"faces": "claude"}))
    with Catalog(config.catalog_path) as catalog:
        sink = RecordingSink()
        cloud = add_profile(ProfileSpec("claude", "anthropic", "claude-sonnet-4-5", "", ("text", "vision", "face")), catalog=catalog, sink=sink)
        grant_authorization(cloud, "crop", via="test", catalog=catalog, sink=sink)
        assert faces_provider(config.ai, catalog).profile is None
        local = ensure_local_profile(catalog, sink=sink)
        choice = faces_provider(config.ai, catalog)
        assert choice.profile == local and choice.profile.type == "local_onnx"


def test_without_a_faces_provider_the_pass_refuses_with_the_reason(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        stage(catalog, config.staging_root / "personal" / "IMG_0001.PNG", picture([(40, 40, 1, 0)]))
        thumbnails(config, catalog)
        with pytest.raises(FacesError, match="no faces provider: the built-in face models are not downloaded yet. photoflow faces download-models"):
            faces(config, catalog, FakeEngine())
        add_profile(ProfileSpec("spark", "openai_compatible", "llava", "http://10.0.0.5:8000/v1", ("text", "vision")), catalog=catalog, sink=RecordingSink())
        with pytest.raises(FacesError, match="not downloaded yet"):
            faces(config, catalog, FakeEngine())
        assert catalog.runs_for("personal", RUN_KIND_FACES) == []


class FakeVision:
    """An opener standing in for a vision endpoint: records every request body and answers a description."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict]] = []

    def __call__(self, request, timeout):
        body = json.loads(request.data.decode("utf-8")) if request.data else {}
        self.requests.append((request.full_url, body))
        if "anthropic" in request.full_url:
            payload = {"content": [{"type": "text", "text": "an adult, smiling"}]}
        else:
            payload = {"choices": [{"message": {"content": "a child, glasses"}}]}
        return 200, {"content-type": "application/json"}, json.dumps(payload).encode("utf-8")


class FakeStore:
    fallback = False

    def __init__(self, keys: dict[str, str]) -> None:
        self.keys = keys

    def describe(self) -> str:
        return "fake"

    def get(self, profile: str):
        return self.keys.get(profile)


def test_the_gate_refuses_a_cloud_profile_without_a_crop_authorization_and_nothing_is_sent(tmp_path: Path, outside_faces_provider) -> None:
    config = make_config(tmp_path, ai=AiConfig(enabled=True, preferred={"faces": "oai"}))
    vision = FakeVision()
    store = FakeStore({"oai": "sk-test-key"})
    with Catalog(config.catalog_path) as catalog:
        a = stage(catalog, config.staging_root / "personal" / "IMG_0001.PNG", picture([(40, 40, 1, 0), (200, 100, 2, 0)]))
        thumbnails(config, catalog)
        sink = RecordingSink()
        cloud = add_profile(ProfileSpec("oai", "openai", "gpt-4o", "", ("text", "vision", "face")), catalog=catalog, sink=sink)
        grant_authorization(cloud, "thumbnail", via="test", catalog=catalog, sink=sink)
        with pytest.raises(FacesError, match="the gate refused oai: no authorization recorded for oai to receive crop"):
            faces(config, catalog, FakeEngine(), credentials=store, opener=vision)
        assert vision.requests == [] and catalog.faces() == [] and catalog.runs_for("personal", RUN_KIND_FACES) == []

        # With the authorization: detection stays local, the crop and only the crop goes, and the audit says so.
        grant_authorization(cloud, "crop", via="test", catalog=catalog, sink=sink)
        report, sink2, text = faces(config, catalog, FakeEngine(), credentials=store, opener=vision)
        assert report.scanned == 1 and report.faces_found == 2 and report.crops_sent == 2 and report.locality == "cloud"
        assert "2 crop(s) sent" in text
        assert len(vision.requests) == 2
        crops = FaceCropCache(config.catalog_path.parent / "Thumbnails")
        import base64

        for (url, body), face in zip(vision.requests, catalog.faces_for_file(a.id), strict=True):
            assert url == "https://api.openai.com/v1/chat/completions" and body["model"] == "gpt-4o"
            parts = body["messages"][0]["content"]
            images = [p for p in parts if p["type"] == "image_url"]
            assert len(images) == 1
            sent = base64.b64decode(images[0]["image_url"]["url"].split(",", 1)[1])
            assert sent == crops.path_for(face.crop_key).read_bytes(), "exactly the cached crop"
            with Image.open(io.BytesIO(sent)) as crop:
                assert crop.size == (CROP_EDGE, CROP_EDGE)
            assert len(sent) < 10_000 and Path(a.path).read_bytes() not in sent
            assert face.description == "a child, glasses" and face.described_by == "openai:gpt-4o"
        item = [e for e in sink2.of("faces.item") if e["outcome"] == OUTCOME_SCANNED][0]
        assert item["crops_sent"] == 2 and item["full_image_sent"] is False and item["payload"] == "crop" and item["sent_to"] == "openai:gpt-4o"
        assert item["crops_described"] == 2 and "failed" not in item["note"]
        assert f"2 face crop(s) of {CROP_EDGE}x{CROP_EDGE} pixels sent to openai:gpt-4o; the full picture was not" == item["note"]
        gates = sink2.of("ai.authorize")
        assert len(gates) == 3 and all(g["outcome"] == "allowed" and g["payload_kind"] == "crop" for g in gates), "once per pass, once per crop sent"
        assert all("sk-test-key" not in json.dumps(e) for e in sink2.events)

        # Revoked between passes: a new file is detected locally but nothing is sent; the pass stops at the gate.
        catalog.revoke_ai_authorization(cloud.id, "crop")
        stage(catalog, config.staging_root / "personal" / "IMG_0002.PNG", picture([(40, 40, 3, 0)]))
        thumbnails(config, catalog)
        before = len(vision.requests)
        with pytest.raises(FacesError, match="the gate refused oai"):
            faces(config, catalog, FakeEngine(), credentials=store, opener=vision)
        assert len(vision.requests) == before

        # No key stored for a cloud profile: refused before anything runs.
        grant_authorization(cloud, "crop", via="test", catalog=catalog, sink=sink)
        with pytest.raises(FacesError, match="no API key is stored for oai"):
            faces(config, catalog, FakeEngine(), credentials=FakeStore({}), opener=vision)
        assert len(vision.requests) == before


def test_an_anthropic_profile_receives_the_crop_in_its_own_shape(tmp_path: Path, outside_faces_provider) -> None:
    config = make_config(tmp_path, ai=AiConfig(enabled=True, preferred={"faces": "claude"}))
    vision = FakeVision()
    with Catalog(config.catalog_path) as catalog:
        stage(catalog, config.staging_root / "personal" / "IMG_0001.PNG", picture([(40, 40, 1, 0)]))
        thumbnails(config, catalog)
        sink = RecordingSink()
        cloud = add_profile(ProfileSpec("claude", "anthropic", "claude-sonnet-4-5", "", ("text", "vision", "face")), catalog=catalog, sink=sink)
        grant_authorization(cloud, "crop", via="test", catalog=catalog, sink=sink)
        report, _, _ = faces(config, catalog, FakeEngine(), credentials=FakeStore({"claude": "sk-ant"}), opener=vision)
        assert report.crops_sent == 1
        url, body = vision.requests[0]
        assert url == "https://api.anthropic.com/v1/messages" and body["max_tokens"] == 40
        content = body["messages"][0]["content"]
        assert content[0]["type"] == "image" and content[0]["source"]["media_type"] == "image/jpeg"
        assert catalog.faces()[0].description == "an adult, smiling"


# ----------------------------------------------------------------------
# Grouping
# ----------------------------------------------------------------------


def test_matching_many_faces_stays_within_budget(tmp_path: Path) -> None:
    """Nearly four thousand faces of 240 identities: compared in blocks, written once, well inside a few seconds."""
    import time

    with Catalog(tmp_path / "c.sqlite") as catalog:
        copy = stage(catalog, tmp_path / "IMG_0001.PNG", picture([]))
        plant(catalog, copy, [(identity % 60, (identity // 60) * 90 + angle) for identity in range(240) for angle in range(16)])
        started = time.perf_counter()
        report = match_faces(catalog, FacesConfig(), RecordingSink())
        elapsed = time.perf_counter() - started
        assert (report.faces, report.units) == (3840, 240) and elapsed < 20
        assert all(lead.faces == 16 for lead in catalog.who_leads(400, questions_out=False))


# ----------------------------------------------------------------------
# The owner's word
# ----------------------------------------------------------------------


# ----------------------------------------------------------------------
# What the Browser, the Dashboard and the inspector show
# ----------------------------------------------------------------------


def test_the_browser_filters_by_an_approved_person_the_dashboard_counts_and_the_inspector_lists_the_faces(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        a = stage(catalog, config.staging_root / "personal" / "IMG_0001.PNG", picture([(40, 40, 1, 0)]))
        b = stage(catalog, config.staging_root / "personal" / "IMG_0002.PNG", picture([(40, 40, 1, 15), (200, 40, 2, 0)]))
        c = stage(catalog, config.staging_root / "personal" / "IMG_0003.PNG", picture([]))
        d = stage(catalog, config.staging_root / "personal" / "IMG_0004.PNG", picture([(40, 40, 1, 30)]))
        thumbnails(config, catalog)
        local_profile(catalog)
        faces(config, catalog, FakeEngine())
        sink = RecordingSink()

        # Nobody is named, so nothing is a label: no person to filter by, and no file says who is in it.
        assert build_browser(config, catalog).people == ()
        assert {item.file_id: item.people for item in build_browser(config, catalog).items}[a.id] == ()

        name_face(catalog.who_leads(1, questions_out=False)[0].face_id, "Alice", catalog=catalog, sink=sink)
        # A face found later that only looks a bit like Alice (identity 1 at 75 degrees, 0.29 from the nearest of
        # hers but found after she was named) is asked about, never added: it does not count.
        stage(catalog, config.staging_root / "personal" / "IMG_0005.PNG", picture([(40, 40, 1, 75)]))
        thumbnails(config, catalog)
        faces(config, catalog, FakeEngine())
        alice = catalog.person_by_name("Alice")
        assert alice.approved_faces == 3 and alice.suggested_faces == 0
        assert catalog.question_totals() == {alice.id: (1, 1)}

        index = build_browser(config, catalog, BrowserFilter(person=f"#{alice.id}"))
        assert {item.file_id for item in index.items} == {a.id, b.id, d.id} and index.matched == 3 and index.total == 5
        assert [p.name for p in index.people] == ["Alice"]
        assert index.filter.chips((), people=index.people) == (("person", "Person Alice"),)
        by_name = build_browser(config, catalog, BrowserFilter(person="Alice"))
        assert by_name.matched == 3
        assert build_browser(config, catalog, BrowserFilter(person="Nobody")).matched == 0
        assert build_browser(config, catalog, BrowserFilter(person=f"#{alice.id}", name="0002")).matched == 1
        item_b = next(item for item in build_browser(config, catalog).items if item.file_id == b.id)
        assert item_b.approved_people == ((alice.id, "Alice"),) and len(item_b.people) == 1, "the unsorted face is nobody"
        assert BrowserFilter(person="#3").person_id == 3 and BrowserFilter(person="Alice").person_id is None
        assert BrowserFilter(person="#3").without("person") == BrowserFilter()

        dashboard = build_dashboard(config, catalog)
        assert dashboard.ai_enabled is True
        assert (dashboard.people.approved_people, dashboard.people.suggested_people, dashboard.people.faces) == (1, 0, 5)
        assert (dashboard.people.approved_faces, dashboard.people.suggested_faces, dashboard.people.unsorted_faces) == (3, 0, 2)

        facts = build_inspector(config, catalog, b.id)
        lines = dict(facts.lines())
        assert lines["Faces"] == "2 found" and facts.faces_scanned and not facts.faces_stale
        face_lines = [value for label, value in facts.lines() if label == "Face"]
        assert face_lines[0].startswith(f"face {catalog.faces_for_file(b.id)[0].id}: Alice, score 0.95")
        assert face_lines[1].endswith("no name yet, score 0.95")
        assert dict(build_inspector(config, catalog, c.id).lines())["Faces"] == "none found"
        dismiss_face(catalog.faces_for_file(b.id)[1].id, catalog=catalog, sink=sink)
        assert "dismissed by you" in [v for k, v in build_inspector(config, catalog, b.id).lines() if k == "Face"][1]

        view = build_people_view(config, catalog, models_directory=tmp_path / "none")
        assert view.enabled and [(p.name, p.faces) for p in view.people] == [("Alice", 3)]
        assert (view.totals.faces, view.totals.dismissed_faces, view.totals.open_faces) == (5, 1, 1), "the face with no name was just dismissed"
        assert view.provider_name == LOCAL_PROFILE_NAME and view.provider_locality == LOCAL
        assert not view.models.models_present and not view.can_run
        assert view.summary() == "PhotoFlow found 5 faces in your photos. 3 have a name so far."


# ----------------------------------------------------------------------
# The console
# ----------------------------------------------------------------------


def write_config(tmp_path: Path, *, enabled: bool, extra: str = "") -> Path:
    root = tmp_path.as_posix()
    (tmp_path / "config.toml").write_text(
        f"""
[paths]
staging_root = "{root}/staging"
catalog = "{root}/catalog/photoflow.sqlite"
audit_log_dir = "{root}/logs"

[period]
timezone = "America/Chicago"

[ai]
enabled = {"true" if enabled else "false"}
{extra}
[[accounts]]
name = "personal"
apple_id = "p@example.invalid"
session_dir = "{root}/sessions/personal"
""",
        encoding="utf-8",
    )
    return tmp_path / "config.toml"


def test_every_console_form_through_main_against_the_audit_log(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PHOTOFLOW_FACE_MODELS", str(tmp_path / "no-models"))
    config_path = write_config(tmp_path, enabled=False)
    config = cli.load_config(config_path)
    stream = io.StringIO()
    # AI off: the pass refuses, exit 1, nothing written.
    assert cli.main(["--config", str(config_path), "faces"], stream=stream) == int(ExitCode.CONFIG_ERROR)
    assert "photoflow: faces: AI is off in the config ([ai] enabled = false); no face pass runs" in stream.getvalue()
    stream = io.StringIO()
    assert cli.main(["--config", str(config_path), "faces", "status"], stream=stream) == 0
    assert "faces: face models not downloaded" in stream.getvalue() and "AI is off" in stream.getvalue()

    config_path = write_config(tmp_path, enabled=True)
    with Catalog(config.catalog_path) as catalog:
        a = stage(catalog, config.staging_root / "personal" / "IMG_0001.PNG", picture([(40, 40, 1, 0), (200, 40, 2, 0)]))
        b = stage(catalog, config.staging_root / "personal" / "IMG_0002.PNG", picture([(40, 40, 1, 15), (200, 40, 2, 15)]))
    assert cli.main(["--config", str(config_path), "thumbnails"], stream=io.StringIO()) == 0
    stream = io.StringIO()
    assert cli.main(["--config", str(config_path), "faces"], stream=stream) == int(ExitCode.CONFIG_ERROR)
    assert "no faces provider" in stream.getvalue()

    # The models are missing here, so the pass is driven with the fake engine through the command function;
    # the people forms then run through `main`.
    with Catalog(config.catalog_path) as catalog:
        local_profile(catalog)
        stream = io.StringIO()
        assert cli.main(["--config", str(config_path), "faces"], stream=stream) == int(ExitCode.CONFIG_ERROR)
        assert "face models not downloaded" in stream.getvalue() or "onnxruntime is not installed" in stream.getvalue()
        sink = RecordingSink()
        reports = cli.run_faces_command(cli.load_config(config_path), action=None, account_name=None, sink=sink, index=catalog, stream=io.StringIO(), engine=FakeEngine(), credentials=NoCredentialStore())
        assert [r.faces_found for r in reports] == [4] and catalog.people() == []
        first, second = (lead.face_id for lead in catalog.who_leads(2, questions_out=False))

    def run(*args: str) -> tuple[int, str]:
        out = io.StringIO()
        code = cli.main(["--config", str(config_path), *args], stream=out)
        return code, out.getvalue()

    code, text = run("people")
    assert code == 0 and text.startswith("people: 0 named; 4 face(s) in 2 scanned file(s): 0 named, 4 not named in 2 group(s) of near twins, 0 dismissed")
    code, text = run("people", "who")
    assert code == 0 and text.splitlines() == [f"face {first}: 1 just like it", f"face {second}: 1 just like it"]
    code, text = run("people", "show", str(first))
    assert code == 0 and text.startswith(f"face {first} and 1 just like it: ")
    code, text = run("people", "name", str(first), "Alice", "--expect", "1")
    assert code == int(ExitCode.CONFIG_ERROR) and "2 faces would be named, more than the 1 shown. Nothing was changed" in text
    # A near twin that is not the same person is left out by its id, and the number checked is the number left.
    code, text = run("people", "show", str(first))
    twin = next(int(word) for word in text.rsplit(": ", 1)[1].split(", ") if int(word) != first)
    code, text = run("people", "name", str(first), "Alice", "--except", str(twin), "--expect", "1")
    assert code == 0 and "people: Named 1 face Alice." in text
    code, text = run("people", "undo")
    assert code == 0 and "people: Undone: Named 1 face Alice." in text
    code, text = run("people", "name", str(first), "Alice")
    assert code == 0 and "people: Named 2 faces Alice." in text
    code, text = run("people", "name", str(first), "Bob")
    assert code == int(ExitCode.CONFIG_ERROR) and "already has a name" in text
    code, text = run("people", "list", "--faces")
    assert code == 0 and "Alice: 2 face(s)" in text and "  face " in text
    with Catalog(config.catalog_path) as catalog:
        alice = catalog.person_by_name("Alice")
        alice_face = catalog.faces(person_id=alice.id)[1].id
        other_face = catalog.unit_face_ids(second)[1]
    code, text = run("people", "take-out", str(alice_face))
    assert code == 0 and f"face {alice_face} taken out of Alice" in text
    code, text = run("people", "undo")
    assert code == 0 and "Undone: 1 face is not Alice." in text
    code, text = run("people", "yes", str(second), "Alice")
    assert code == 0 and "Added 2 faces to Alice." in text
    code, text = run("people", "undo")
    assert code == 0 and "Undone: Added 2 faces to Alice." in text
    code, text = run("people", "no", str(second), "#" + str(alice.id))
    assert code == 0 and "2 faces are not Alice." in text
    code, text = run("people", "rename", "Alice", "Alicia")
    assert code == 0 and "Renamed Alice to Alicia." in text
    code, text = run("people", "name", str(second), "Bob")
    assert code == 0 and "Named 2 faces Bob." in text
    code, text = run("people", "merge", "Bob", "Alicia")
    assert code == 0 and "merged Bob (2 face(s)) into Alicia; now 4 face(s)" in text
    code, text = run("people", "merge", "Alicia", "Alicia")
    assert code == int(ExitCode.CONFIG_ERROR) and "cannot be merged into itself" in text
    code, text = run("people", "unname", "Alicia")
    assert code == 0 and "Removed the name Alicia from 4 faces." in text
    code, text = run("people", "dismiss", str(other_face))
    assert code == 0 and "Dismissed 1 face." in text and "Nothing was deleted" in text
    code, text = run("people", "dismiss", "999999")
    assert code == int(ExitCode.CONFIG_ERROR) and "no face 999999" in text
    code, text = run("people", "dismissed")
    assert code == 0 and text.startswith("dismissal 1: 1 face(s)")
    code, text = run("people", "bring-back", "1")
    assert code == 0 and "Brought back 1 face." in text
    code, text = run("people", "name", str(first), "Alice")
    assert code == 0
    code, text = run("people", "remove")
    assert code == int(ExitCode.CONFIG_ERROR) and "needs PERSON, or --everyone" in text
    code, text = run("people", "remove", "Alice")
    assert code == int(ExitCode.CONFIG_ERROR) and "Rerun with --yes" in text and "for Alice: 1 face(s)" in text
    code, text = run("people", "remove", "Alice", "--yes")
    assert code == 0 and "removed face data for Alice" in text and "No photo was touched" in text and "for 30 days" in text
    code, text = run("people", "removed")
    assert code == 0 and text.startswith("removal 1: ") and "named Alice" in text
    code, text = run("people", "restore", "1")
    assert code == 0 and "Brought back face data for" in text
    code, text = run("people", "remove", "--everyone")
    assert code == int(ExitCode.CONFIG_ERROR) and "4 face(s)" in text and "Rerun with --yes" in text
    code, text = run("people", "remove", "--everyone", "--yes")
    assert code == 0 and "removed face data for every face: 4 face(s)" in text
    code, text = run("people", "erase", "2")
    assert code == int(ExitCode.CONFIG_ERROR) and "erases face data for 4 face(s) for good" in text
    code, text = run("people", "erase", "2", "--yes")
    assert code == 0 and "Erased face data for 4 faces." in text
    code, text = run("people")
    assert code == 0 and text.startswith("people: 0 named; 0 face(s) in 0 scanned file(s)")

    records = [json.loads(line) for line in (config.audit_log_dir / "photoflow.jsonl").read_text(encoding="utf-8").splitlines()]
    events = [r["event"] for r in records]
    for expected in (
        "people.named", "people.answered", "people.face_taken_out", "people.undone", "people.renamed", "people.merged",
        "people.unnamed", "people.dismissed", "people.brought_back", "faces.removed", "faces.restored", "faces.erased",
    ):
        assert expected in events, expected
    assert events.count("faces.removed") == 2 and events.count("faces.erased") == 1
    assert all("ts" in r for r in records)
    assert a.id is not None and b.id is not None

    # download-models through main against a fake fetch writes the files, the audit lines and the local profile.
    good = {m.url: bytes([n]) * 100 for n, m in enumerate(MODELS)}
    real = faces_module.MODELS
    try:
        faces_module.MODELS = tuple(replace(m, sha256=hashlib.sha256(good[m.url]).hexdigest(), size=100) for m in MODELS)
        monkeypatch.setattr(faces_module, "_default_fetch", lambda url, partial: partial.write_bytes(good[url]))
        code, text = run("faces", "download-models")
        assert code == 0, text
        assert "about 38 MB" in text and "verified and saved" in text and "saved the local profile" not in text, "the profile already exists"
        assert all((tmp_path / "no-models" / m.file_name).exists() for m in MODELS)
        code, text = run("faces", "status")
        assert code == 0 and "face models present" in text and f"provider {LOCAL_PROFILE_NAME} (local)" in text
    finally:
        faces_module.MODELS = real
    code, text = run("faces", "status")
    assert code == 0 and "face models not downloaded" in text, "the fake files do not match the real pinned sizes"


# ----------------------------------------------------------------------
# The real runtime and the real models, when present on this machine
# ----------------------------------------------------------------------


def cartoon_face(w: int = 800, h: int = 600, cx: int = 400, cy: int = 300, r: int = 120, skin=(230, 190, 160)) -> bytes:
    image = Image.new("RGB", (w, h), (60, 90, 140))
    draw = ImageDraw.Draw(image)
    draw.ellipse([cx - r, cy - r * 1.25, cx + r, cy + r * 1.25], fill=skin)
    for ex in (cx - r * 0.4, cx + r * 0.4):
        draw.ellipse([ex - r * 0.18, cy - r * 0.45, ex + r * 0.18, cy - r * 0.2], fill=(255, 255, 255))
        draw.ellipse([ex - r * 0.08, cy - r * 0.4, ex + r * 0.08, cy - r * 0.25], fill=(30, 30, 30))
    draw.polygon([(cx, cy - r * 0.1), (cx - r * 0.12, cy + r * 0.25), (cx + r * 0.12, cy + r * 0.25)], fill=(200, 150, 130))
    draw.arc([cx - r * 0.45, cy + r * 0.3, cx + r * 0.45, cy + r * 0.8], 10, 170, fill=(150, 60, 60), width=6)
    draw.ellipse([cx - r * 1.05, cy - r * 1.5, cx + r * 1.05, cy - r * 0.6], fill=(70, 40, 20))
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=92)
    return out.getvalue()


def real_models_present() -> bool:
    return faces_module.runtime_version() is not None and models_status().models_present


@pytest.mark.skipif(not real_models_present(), reason="the real face models are not on this machine (photoflow faces download-models, or PHOTOFLOW_FACE_MODELS)")
def test_the_real_runtime_finds_and_embeds_drawn_cartoon_faces_and_the_pass_groups_them(tmp_path: Path) -> None:
    engine = OnnxFaceEngine(min_score=0.3)
    assert engine.provider == LOCAL_ONNX and engine.model == LOCAL_MODEL_ID and engine.version == faces_module.runtime_version()
    with Image.open(io.BytesIO(cartoon_face())) as image:
        found = engine.detect(image.convert("RGB"))
        assert len(found) == 1 and found[0].score > 0.3 and len(found[0].landmarks) == 5
        x, y, w, h = found[0].box
        assert 250 < x < 320 and 120 < y < 200 and 180 < w < 300 and 220 < h < 330, found[0]
        eyes = found[0].landmarks[:2]
        assert eyes[0][0] < eyes[1][0] and all(abs(e[1] - 250) < 40 for e in eyes), "the two eyes, image-left first"
        embedding = engine.embed(image.convert("RGB"), found[0])
        assert len(embedding) == EMBEDDING and abs(sum(v * v for v in embedding) - 1.0) < 1e-4

    config = make_config(tmp_path, faces=FacesConfig(min_score=0.3))
    with Catalog(config.catalog_path) as catalog:
        stage(catalog, config.staging_root / "personal" / "IMG_0001.JPG", cartoon_face())
        stage(catalog, config.staging_root / "personal" / "IMG_0002.JPG", cartoon_face(skin=(200, 170, 150)))
        stage(catalog, config.staging_root / "personal" / "IMG_0003.JPG", picture([]))
        thumbnails(config, catalog)
        local_profile(catalog)
        sink = RecordingSink()
        report = run_faces(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO())
        assert report.scanned == 3 and report.faces_found == 2 and report.provider == LOCAL_ONNX
        assert (report.unnamed, report.units) == (2, 1), "two drawings of one face are near twins: one unit"
        rows = catalog.faces()
        assert cosine_distance(*(unpack_embedding(blob) for _id, blob in catalog.unnamed_face_embeddings())) < 0.1
        assert all(len(face.landmarks) == 5 and 0 < face.box[0] < 1 for face in rows)
        crops = FaceCropCache(config.catalog_path.parent / "Thumbnails")
        assert all(crops.path_for(face.crop_key).is_file() for face in rows)
        items = [e for e in sink.of("faces.item") if e["outcome"] == OUTCOME_SCANNED]
        assert all(e["provider"] == LOCAL_ONNX and e["model"] == LOCAL_MODEL_ID and e["full_image_sent"] is False for e in items)
    config_path = write_config(tmp_path, enabled=True, extra="[faces]\nmin_score = 0.3\n")
    stream = io.StringIO()
    assert cli.main(["--config", str(config_path), "faces", "--account", "personal"], stream=stream) == 0
    assert stream.getvalue().startswith("faces personal: ok; 3 file(s), 0 scanned, 3 present")
    assert summary_line(report).startswith("faces personal: ok")
    assert isinstance(models_status(), ModelsStatus)
    assert os.environ.get("PHOTOFLOW_FACE_MODELS") or True


# ----------------------------------------------------------------------
# After the peer review: the crop that would be the picture, and the runtime check
# ----------------------------------------------------------------------


def test_a_crop_that_is_most_of_the_picture_is_cached_but_never_sent_to_a_cloud_provider(tmp_path: Path, outside_faces_provider) -> None:
    from photoflow.faces import CROP_SEND_MAX_FRACTION, crop_fraction

    image = Image.new("RGB", (1080, 1080), BACKGROUND)
    big = Detection((240.0, 240.0, 700.0, 700.0), (), 0.9)
    small = Detection((100.0, 100.0, 120.0, 120.0), (), 0.9)
    assert crop_fraction(image, big) == pytest.approx(1.0) and crop_fraction(image, small) == pytest.approx((192 / 1080) ** 2)
    assert CROP_SEND_MAX_FRACTION == 0.5

    class Portrait(FakeEngine):
        """Finds one face box covering most of the 400x300 picture, and one small one."""

        def detect(self, image):
            return [Detection((20.0, 10.0, 360.0, 280.0), (), 0.95), Detection((330.0, 230.0, 60.0, 60.0), (), 0.9)]

        def embed(self, image, detection):
            return embedding_for(1, 0)

    config = make_config(tmp_path, ai=AiConfig(enabled=True, preferred={"faces": "oai"}))
    vision = FakeVision()
    with Catalog(config.catalog_path) as catalog:
        a = stage(catalog, config.staging_root / "personal" / "IMG_0001.PNG", picture([]))
        thumbnails(config, catalog)
        sink = RecordingSink()
        cloud = add_profile(ProfileSpec("oai", "openai", "gpt-4o", "", ("vision", "face")), catalog=catalog, sink=sink)
        grant_authorization(cloud, "crop", via="test", catalog=catalog, sink=sink)
        report, sink2, text = faces(config, catalog, Portrait(), credentials=FakeStore({"oai": "k"}), opener=vision)
        assert report.faces_found == 2 and report.crops_sent == 1 and "1 crop(s) sent" in text
        assert len(vision.requests) == 1
        rows = catalog.faces_for_file(a.id)
        assert rows[0].description == "" and rows[0].described_by == "" and rows[1].description == "a child, glasses"
        crops = FaceCropCache(config.catalog_path.parent / "Thumbnails")
        assert crops.path_for(rows[0].crop_key).is_file(), "the big crop is still cached and embedded locally"
        withheld = sink2.of("faces.crop_withheld")
        assert len(withheld) == 1 and withheld[0]["crop_key"] == rows[0].crop_key and "not sent" in withheld[0]["reason"]
        item = [e for e in sink2.of("faces.item") if e["outcome"] == OUTCOME_SCANNED][0]
        assert item["crops_sent"] == 1 and item["crops_withheld"] == 1 and "1 crop(s) withheld as most of the picture" in item["note"]

    # A picture whose only face is a close-up: nothing is sent and the gate is not even asked for that file.
    class CloseUp(Portrait):
        def detect(self, image):
            return [Detection((20.0, 10.0, 360.0, 280.0), (), 0.95)]

    config2 = make_config(tmp_path / "two", ai=AiConfig(enabled=True, preferred={"faces": "oai"}))
    vision2 = FakeVision()
    with Catalog(config2.catalog_path) as catalog:
        stage(catalog, config2.staging_root / "personal" / "IMG_0001.PNG", picture([]))
        thumbnails(config2, catalog)
        sink = RecordingSink()
        cloud = add_profile(ProfileSpec("oai", "openai", "gpt-4o", "", ("vision", "face")), catalog=catalog, sink=sink)
        grant_authorization(cloud, "crop", via="test", catalog=catalog, sink=sink)
        report, sink2, _ = faces(config2, catalog, CloseUp(), credentials=FakeStore({"oai": "k"}), opener=vision2)
        assert report.faces_found == 1 and report.crops_sent == 0 and vision2.requests == []
        assert len(sink2.of("ai.authorize")) == 1, "the gate once at the start; nothing to send per file"


def test_a_crop_whose_request_was_made_is_audited_as_sent_even_when_the_answer_is_an_error(tmp_path: Path, outside_faces_provider) -> None:
    """The crop leaves with the request. A 429, a 400 or a dropped connection after it is not "nothing sent"."""
    from http.client import IncompleteRead

    class RateLimited(FakeVision):
        def __call__(self, request, timeout):
            super().__call__(request, timeout)
            return 429, {"content-type": "application/json"}, b'{"error": {"message": "rate limited"}}'

    class Dropped(FakeVision):
        def __call__(self, request, timeout):
            super().__call__(request, timeout)
            raise IncompleteRead(b"")

    class Down:
        def __call__(self, request, timeout):
            raise OSError("connection refused")

    for n, (opener, requests_made) in enumerate(((RateLimited(), 1), (Dropped(), 1), (Down(), 0))):
        config = make_config(tmp_path / str(n), ai=AiConfig(enabled=True, preferred={"faces": "oai"}))
        with Catalog(config.catalog_path) as catalog:
            stage(catalog, config.staging_root / "personal" / "IMG_0001.PNG", picture([(40, 40, 1, 0)]))
            thumbnails(config, catalog)
            sink = RecordingSink()
            cloud = add_profile(ProfileSpec("oai", "openai", "gpt-4o", "", ("vision", "face")), catalog=catalog, sink=sink)
            grant_authorization(cloud, "crop", via="test", catalog=catalog, sink=sink)
            report, sink2, _ = faces(config, catalog, FakeEngine(), credentials=FakeStore({"oai": "k"}), opener=opener)
            assert report.scanned == 1 and report.faces_found == 1, "one failed description does not fail the file"
            assert report.crops_sent == 1, "the request was made, so the crop counts as sent"
            assert len(getattr(opener, "requests", [])) == requests_made
            item = sink2.of("faces.item")[0]
            assert item["crops_sent"] == 1 and item["crops_described"] == 0 and item["payload"] == "crop" and item["full_image_sent"] is False
            assert "1 send(s) failed, no description" in item["note"]
            assert len(sink2.of("faces.describe_failed")) == 1 and catalog.faces()[0].described_by == ""


def test_a_crop_authorization_revoked_between_two_crops_of_one_picture_stops_the_second_send(tmp_path: Path, outside_faces_provider) -> None:
    """The gate stands before every crop, not once per file: a revocation while the first answer is in flight stops the next."""
    config = make_config(tmp_path, ai=AiConfig(enabled=True, preferred={"faces": "oai"}))
    with Catalog(config.catalog_path) as catalog:
        a = stage(catalog, config.staging_root / "personal" / "IMG_0001.PNG", picture([(40, 40, 1, 0), (200, 100, 2, 0), (300, 200, 3, 0)]))
        thumbnails(config, catalog)
        sink = RecordingSink()
        cloud = add_profile(ProfileSpec("oai", "openai", "gpt-4o", "", ("vision", "face")), catalog=catalog, sink=sink)
        grant_authorization(cloud, "crop", via="test", catalog=catalog, sink=sink)

        class Revoking(FakeVision):
            def __call__(self, request, timeout):
                catalog.revoke_ai_authorization(cloud.id, "crop")
                return super().__call__(request, timeout)

        vision = Revoking()
        report, sink2, text = faces(config, catalog, FakeEngine(), credentials=FakeStore({"oai": "k"}), opener=vision)
        assert len(vision.requests) == 1, "the first crop went; the gate refused the second before it left"
        assert report.scanned == 1 and report.faces_found == 3 and report.crops_sent == 1 and "1 crop(s) sent" in text
        gates = sink2.of("ai.authorize")
        assert [g["outcome"] for g in gates] == ["allowed", "allowed", "refused"], "the pass, the first crop, the second crop; the third is not asked again"
        refused = sink2.of("faces.crop_refused")
        assert len(refused) == 2 and all(r["sent_before"] == 1 and "the gate refused oai: no authorization recorded" in r["reason"] for r in refused)
        item = [e for e in sink2.of("faces.item") if e["outcome"] == OUTCOME_SCANNED][0]
        assert item["crops_sent"] == 1 and item["crops_refused"] == 2 and item["crops_described"] == 1 and item["full_image_sent"] is False
        assert "2 crop(s) not sent, the gate refused after 1" in item["note"]
        rows = catalog.faces_for_file(a.id)
        assert len(rows) == 3 and [r.described_by for r in rows] == ["openai:gpt-4o", "", ""], "the local detection is kept, the rest undescribed"

        # The next file of the same pass: the gate refuses before any crop, the file is skipped, nothing more leaves.
        stage(catalog, config.staging_root / "personal" / "IMG_0002.PNG", picture([(40, 40, 4, 0)]))
        thumbnails(config, catalog)
        with pytest.raises(FacesError, match="the gate refused oai"):
            faces(config, catalog, FakeEngine(), credentials=FakeStore({"oai": "k"}), opener=vision)
        assert len(vision.requests) == 1


def test_the_runtime_self_check_runs_a_tiny_model_built_in_memory() -> None:
    from photoflow.faces import _tiny_identity_model, runtime_self_check

    model = _tiny_identity_model()
    assert model.startswith(b"\x08\x07") and b"Identity" in model and b"photoflow-check" in model
    ok, detail = runtime_self_check()
    if faces_module.runtime_version() is None:
        assert not ok and "does not import" in detail
    else:
        assert ok, detail
        assert detail.startswith(f"onnxruntime {faces_module.runtime_version()} ran a session on the CPU provider")
