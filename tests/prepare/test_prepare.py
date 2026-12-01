'`photoflow.prepare`: getting photos ready in the background, apart from a check the documented contract. No Qt, no threads.'

from __future__ import annotations

import io
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from photoflow import classify, faces, prepare, semantic, thumbnails, variants
from photoflow.catalog import (
    PREPARE_ACCOUNT,
    RUN_COMPLETE,
    RUN_FAILED,
    RUN_INCOMPLETE,
    RUN_STOPPED,
    Catalog,
    run_was_interrupted,
)
from photoflow.dashboard import build_dashboard
from photoflow.faces import ensure_local_profile
from photoflow.prepare import (
    CATEGORY_DISK,
    AiPreparation,
    STAGE_ALBUMS,
    STAGE_CLASSIFY,
    STAGE_LIBRARY,
    STAGE_THUMBNAILS,
    STAGE_VARIANTS,
    STAGE_VERIFY,
    STATE_WORKING,
    Foreground,
    Preparation,
    Progress,
)
from photoflow.stop import stopping_with
from photoflow.thumbnails import ThumbnailCache, thumbnails_root_for
from photoflow.verify import run_verify
from photoflow.providers import NoCredentialStore, ProfileSpec, add_profile
from prepare_helpers import FakeFaces, FakeProvider, RecordingSink, library, make_config, picture, stage
from stop_helpers import StopAfter

PASSES = ("thumbnails", "classify", "variants", "verify")


def rows(catalog: Catalog, kind: str):
    """The background's run rows of one kind, oldest first."""
    return list(reversed(catalog.runs_for(PREPARE_ACCOUNT, kind)))


def ids_of(sink, event: str) -> list[int]:
    return [int(fields["file_id"]) for fields in sink.of(event)]


def preparation(config, catalog, sink=None, **kw) -> Preparation:
    """One thread's worth of helpers: the order and counts here are exact. `test_prepare_parallel.py` runs the pool."""
    kw.setdefault("workers", 1)
    return Preparation(config, catalog=catalog, sink=sink if sink is not None else RecordingSink(), **kw)


def ai_lane(config, catalog, sink=None, **kw) -> AiPreparation:
    return AiPreparation(config, catalog=catalog, sink=sink if sink is not None else RecordingSink(), **kw)


# ----------------------------------------------------------------------
# A sweep with no check anywhere
# ----------------------------------------------------------------------


def test_a_sweep_prepares_every_photo_with_no_check_run_and_a_second_one_adds_nothing(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    sink = RecordingSink()
    said: list[Progress] = []
    made: list[int] = []
    with Catalog(config.catalog_path) as catalog:
        copies = library(catalog, config, 5)
        clip = stage(catalog, Path(config.library_root) / "2026/10/CLIP.MOV", b"a video, by its name")
        prep = preparation(config, catalog, sink, on_progress=said.append, on_thumbnails=made.extend)

        assert prep.sweep() is True

        cache = ThumbnailCache(thumbnails_root_for(config))
        assert all(cache.has(copy.id, copy.sha256) for copy in [*copies, clip]), "every file has its entry or its placeholder"
        assert all(catalog.classification_for(copy.id) is not None for copy in copies)
        assert all(catalog.perceptual_hash_for(copy.id) is not None for copy in copies)
        assert catalog.classification_for(clip.id) is None and catalog.perceptual_hash_for(clip.id) is None, "a video is neither judged nor hashed"
        assert all(catalog.verify_result_for(copy.id).verify_class == "ok" for copy in [*copies, clip])
        # One run row per pass for the sweep, each closed complete with what it did.
        for kind in PASSES:
            found = rows(catalog, kind)
            assert len(found) == 1 and found[0].status == RUN_COMPLETE and found[0].finished, kind
            assert found[0].period == "background preparation"
        assert rows(catalog, "thumbnails")[0].counts["generated"] == 5 and rows(catalog, "thumbnails")[0].counts["placeholder"] == 1
        assert rows(catalog, "classify")[0].counts["judged"] == 5
        assert rows(catalog, "variants")[0].counts["hashed"] == 5
        assert rows(catalog, "verify")[0].counts["checked"] == 6 and rows(catalog, "verify")[0].counts["ok"] == 6
        assert rows(catalog, "faces") == [] and rows(catalog, "index") == [], "AI is off: no AI pass ran and none left a row"
        assert len(catalog.runs_for(PREPARE_ACCOUNT, "albums")) == 1, "the book years were looked at first"
        assert sorted(made) == sorted(copy.id for copy in [*copies, clip])
        assert [fields["status"] for fields in sink.of("prepare.pass")] == [RUN_COMPLETE] * 4
        assert sink.of("ai.authorize") == []

        # The order the owner was told: the folder itself, book years, pictures, kinds, look-alikes, the slow check last.
        firsts = list(dict.fromkeys(progress.stage for progress in said if progress.stage))
        assert firsts == [STAGE_LIBRARY, STAGE_ALBUMS, STAGE_THUMBNAILS, STAGE_CLASSIFY, STAGE_VARIANTS, STAGE_VERIFY]
        assert said[-1] == Progress(), "nothing left to say when it is done"
        counted = [progress for progress in said if progress.stage == STAGE_THUMBNAILS]
        assert counted[0].state == STATE_WORKING and counted[0].total == 6 and counted[0].done == 0
        assert counted[-1].done == 6

        before = len(sink.events)
        runs_before = catalog.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        assert prep.sweep(retry=False) is True
        assert catalog.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == runs_before, "idempotent: nothing to do, no row"
        assert len(sink.events) == before, "and no audit line"


def test_photos_are_taken_newest_first(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        copies = library(catalog, config, 6)
        preparation(config, catalog, sink).sweep()
    newest_first = sorted((copy.id for copy in copies), reverse=True)
    for event in ("thumbnails.item", "classify.item", "variants.item"):
        assert ids_of(sink, event) == newest_first, event


def test_a_later_pass_takes_a_photo_as_soon_as_its_thumbnail_exists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No pass waits for the one before it to finish the library: new photos are finished first, the backlog follows."""
    monkeypatch.setattr(prepare._Thumbnails, "slice", 2)
    config = make_config(tmp_path)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        copies = library(catalog, config, 6)
        preparation(config, catalog, sink).sweep()
        assert len(rows(catalog, "classify")) == 1, "still one row for the pass, however many turns it took"
    order = [(name, int(fields["file_id"])) for name, fields in sink.events if name in ("thumbnails.item", "classify.item", "variants.item")]
    newest = [copies[-1].id, copies[-2].id]
    oldest = copies[0].id
    assert order.index(("classify.item", newest[0])) < order.index(("thumbnails.item", oldest))
    assert order.index(("variants.item", newest[1])) < order.index(("thumbnails.item", oldest))
    for event in ("thumbnails.item", "classify.item", "variants.item"):
        assert sorted(ids_of(sink, event)) == sorted(copy.id for copy in copies), "every photo exactly once"


def test_the_book_years_are_rebuilt_first_and_again_only_when_a_date_changed(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        library(catalog, config, 2)
        prep = preparation(config, catalog)
        prep.sweep()
        prep.sweep(retry=False)
        prep.sweep()
        assert len(catalog.runs_for(PREPARE_ACCOUNT, "albums")) == 1, "nothing changed: the albums are not rebuilt again"
        library(catalog, config, 1, start=2)
        prep.sweep()
        assert len(catalog.runs_for(PREPARE_ACCOUNT, "albums")) == 2


# ----------------------------------------------------------------------
# Stop, and picking up afterwards
# ----------------------------------------------------------------------


def test_a_stop_ends_the_sweep_within_a_photo_and_the_next_sweep_finishes_without_doing_anything_twice(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    inner = RecordingSink()
    stopper = StopAfter(inner, "thumbnails.item", 2)
    with Catalog(config.catalog_path) as catalog:
        copies = library(catalog, config, 6)
        prep = preparation(config, catalog, stopper)
        with stopper.running():
            assert prep.sweep() is False
        assert len(inner.of("thumbnails.item")) == 2, "it stopped after the photo it was on"
        assert inner.of("classify.item") == [], "and went on to nothing else"
        stopped = rows(catalog, "thumbnails")
        assert len(stopped) == 1 and stopped[0].status == RUN_STOPPED and stopped[0].finished
        assert not run_was_interrupted(stopped[0].counts) and stopped[0].counts["generated"] == 2
        assert prep.progress.stage == STAGE_THUMBNAILS and prep.progress.done == 2, "Home still knows how far it had got"

        assert prep.sweep() is True

        assert sorted(ids_of(inner, "thumbnails.item")) == sorted(copy.id for copy in copies), "each photo made once, none twice"
        assert len(ids_of(inner, "classify.item")) == 6 and len(ids_of(inner, "variants.item")) == 6
        assert [row.status for row in rows(catalog, "thumbnails")] == [RUN_STOPPED, RUN_COMPLETE]
        assert rows(catalog, "thumbnails")[1].counts["generated"] == 4
        assert catalog.conn.execute("SELECT COUNT(*) FROM classifications").fetchone()[0] == 6
        assert catalog.conn.execute("SELECT COUNT(*) FROM perceptual_hashes").fetchone()[0] == 6


def test_a_stop_asked_before_the_sweep_starts_does_no_work(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    sink = RecordingSink()
    flag = threading.Event()
    flag.set()
    with Catalog(config.catalog_path) as catalog:
        library(catalog, config, 3)
        with stopping_with(flag):
            assert preparation(config, catalog, sink).sweep() is False
        assert sink.of("thumbnails.item") == [] and rows(catalog, "thumbnails") == []


def test_rows_a_force_closed_window_left_open_are_closed_at_the_next_start(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        left = catalog.start_run(account=PREPARE_ACCOUNT, period="background preparation", kind="thumbnails")
        other = catalog.start_run(account="personal", period="every recorded file", kind="thumbnails")
        preparation(config, catalog, sink).sweep()
        closed = catalog.run(left)
        assert closed.finished and closed.status == RUN_INCOMPLETE and run_was_interrupted(closed.counts)
        assert not catalog.run(other).finished, "a source's own run is nobody else's to close"
        assert sink.of("prepare.abandoned_runs_closed") == [{"runs": 1}]


# ----------------------------------------------------------------------
# Out of a check's way
# ----------------------------------------------------------------------


def test_during_a_check_the_waiting_folder_is_left_alone_and_nothing_is_rehashed(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    sink = RecordingSink()
    state = {"checking": True}
    with Catalog(config.catalog_path) as catalog:
        filed = library(catalog, config, 2)
        waiting = [stage(catalog, Path(config.staging_root) / "personal" / f"NEW_{i}.JPG", picture(10 + i)) for i in range(2)]
        prep = preparation(config, catalog, sink, foreground=lambda: Foreground(checking=state["checking"]))

        assert prep.sweep() is True, "it runs while the check runs, on what the check is not about to move"

        assert sorted(ids_of(sink, "thumbnails.item")) == sorted(copy.id for copy in filed)
        assert sorted(ids_of(sink, "variants.item")) == sorted(copy.id for copy in filed)
        assert sink.of("verify.item") == [] and rows(catalog, "verify") == [], "the slow re-hash never runs during a check"
        assert rows(catalog, "thumbnails")[0].status == RUN_INCOMPLETE, "the row says there is more to come"
        cache = ThumbnailCache(thumbnails_root_for(config))
        assert not any(cache.has(copy.id, copy.sha256) for copy in waiting)

        # The check ends, in whatever state: the engine wakes a fresh sweep, which takes what it left.
        state["checking"] = False
        assert prep.sweep(retry=True) is True
        assert all(cache.has(copy.id, copy.sha256) for copy in waiting)
        assert sorted(ids_of(sink, "thumbnails.item")) == sorted(copy.id for copy in [*filed, *waiting]), "the first two are not made again"
        assert len(sink.of("verify.item")) == 4
        assert rows(catalog, "thumbnails")[-1].status == RUN_COMPLETE


def test_a_thumbnail_someone_scrolled_to_in_the_waiting_folder_also_waits_for_the_check(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    sink = RecordingSink()
    told: list[tuple[int, ...]] = []
    with Catalog(config.catalog_path) as catalog:
        new = stage(catalog, Path(config.staging_root) / "personal" / "NEW.JPG", picture(1))
        asked = [[new.id]]
        prep = preparation(
            config, catalog, sink, foreground=lambda: Foreground(checking=True),
            requests=lambda: asked.pop() if asked else (), on_thumbnails=told.append,
        )
        prep.sweep()
    assert sink.of("thumbnails.item") == [], "not made while the check may be moving it"
    assert told == [(new.id,)], "but the cell is answered, so nothing waits on it"


def test_a_job_that_moves_library_files_holds_the_loop_until_it_ends(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    sink = RecordingSink()
    naps: list[float] = []

    def foreground() -> Foreground:
        return Foreground(moving=len(naps) < 3)

    def nap(seconds: float) -> None:
        assert sink.of("thumbnails.item") == [], "no original is opened while the job runs"
        naps.append(seconds)

    with Catalog(config.catalog_path) as catalog:
        library(catalog, config, 2)
        assert preparation(config, catalog, sink, foreground=foreground, sleep=nap).sweep() is True
    assert len(naps) == 3 and len(sink.of("thumbnails.item")) == 2


def test_a_photo_whose_file_is_not_on_disk_is_tried_again_and_never_settled(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        here = library(catalog, config, 1)[0]
        path = Path(config.library_root) / "2026/10/LATER.JPG"
        gone = stage(catalog, path, picture(7), write=False)
        prep = preparation(config, catalog, sink)

        prep.sweep()

        outcomes = {int(f["file_id"]): f["outcome"] for f in sink.of("thumbnails.item")}
        assert outcomes == {here.id: "generated", gone.id: "missing"}
        first = rows(catalog, "thumbnails")[0]
        assert first.status == RUN_INCOMPLETE and first.counts["missing"] == 1
        assert not ThumbnailCache(thumbnails_root_for(config)).has(gone.id, gone.sha256), "no marker: it is not settled"
        assert ids_of(sink, "classify.item") == [here.id], "nothing is judged from a thumbnail that does not exist"

        # A look that found nothing new does not ask about it again (no line every few minutes).
        prep.sweep(retry=False)
        assert len(sink.of("thumbnails.item")) == 2

        # The file arrives (a check filed it, a repair put it back): the next full sweep takes it.
        path.write_bytes(picture(7))
        prep.sweep(retry=True)
        assert ThumbnailCache(thumbnails_root_for(config)).has(gone.id, gone.sha256)
        assert sorted(ids_of(sink, "classify.item")) == sorted([here.id, gone.id])


# ----------------------------------------------------------------------
# What wakes it mid-way
# ----------------------------------------------------------------------


def test_a_thumbnail_someone_scrolled_to_is_made_before_everything_else(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    sink = RecordingSink()
    told: list[tuple[int, ...]] = []
    with Catalog(config.catalog_path) as catalog:
        copies = library(catalog, config, 6)
        oldest = copies[0].id
        asked = [[oldest, oldest, 999_999]]
        prep = preparation(config, catalog, sink, requests=lambda: asked.pop() if asked else (), on_thumbnails=told.append)
        prep.sweep()
        assert len(rows(catalog, "thumbnails")) == 1
    assert ids_of(sink, "thumbnails.item")[0] == oldest, "ahead of the newest-first walk"
    assert ids_of(sink, "thumbnails.item").count(oldest) == 1
    assert told[0] == (oldest, 999_999), "every cell asked for is answered, even one the catalog no longer has"


def test_serving_a_scrolled_to_thumbnail_needs_no_sweep_and_repaints_one_already_made(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    sink = RecordingSink()
    told: list[tuple[int, ...]] = []
    with Catalog(config.catalog_path) as catalog:
        first, second = library(catalog, config, 2)
        asked: list[list[int]] = [[first.id]]
        prep = preparation(config, catalog, sink, requests=lambda: asked.pop() if asked else (), on_thumbnails=told.append)

        prep.serve()

        assert ids_of(sink, "thumbnails.item") == [first.id] and told == [(first.id,)]
        assert [row.status for row in rows(catalog, "thumbnails")] == [RUN_COMPLETE]
        assert sink.of("classify.item") == [], "only the thumbnail: the rest is the sweep's"
        asked.append([first.id])
        prep.serve()
        assert told == [(first.id,), (first.id,)] and len(sink.of("thumbnails.item")) == 1, "already made: repainted, not remade"
        assert len(rows(catalog, "thumbnails")) == 1
        assert not ThumbnailCache(thumbnails_root_for(config)).has(second.id, second.sha256)


def test_a_wake_mid_sweep_takes_in_the_photos_that_arrived_without_ending_the_sweep_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(prepare._Thumbnails, "slice", 2)
    config = make_config(tmp_path)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        copies = library(catalog, config, 4)
        arrived: list = []

        def rescan():
            # A check ended while the first photos were being prepared, and left two more.
            if len(sink.of("thumbnails.item")) >= 2 and not arrived:
                arrived.extend(library(catalog, config, 2, start=4))
                return True
            return None

        preparation(config, catalog, sink, rescan=rescan).sweep()

        everything = sorted(copy.id for copy in [*copies, *arrived])
        assert sorted(ids_of(sink, "thumbnails.item")) == everything and sorted(ids_of(sink, "classify.item")) == everything
        assert ids_of(sink, "thumbnails.item")[2] == arrived[-1].id, "the new arrivals go to the front"
        for kind in ("thumbnails", "classify", "variants"):
            assert [row.status for row in rows(catalog, kind)] == [RUN_COMPLETE], kind
        assert len(catalog.runs_for(PREPARE_ACCOUNT, "albums")) == 2, "the book years are looked at again for the new photos"


# ----------------------------------------------------------------------
# The AI passes and the gate
# ----------------------------------------------------------------------


def never(*_a, **_k):
    raise AssertionError("no AI pass may run")


def test_with_ai_off_no_face_or_index_pass_runs_and_the_gate_is_never_asked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(faces, "open_session", never)
    monkeypatch.setattr(semantic, "index_batch", never)
    config = make_config(tmp_path, ai=False)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        ensure_local_profile(catalog, sink=RecordingSink())
        library(catalog, config, 3)
        assert preparation(config, catalog, sink, face_engine=FakeFaces()).sweep() is True
        assert rows(catalog, "faces") == [] and rows(catalog, "index") == []
    assert sink.of("ai.authorize") == [] and sink.of("faces.item") == [] and sink.of("index.item") == []
    assert not any(fields["pass"] in ("faces", "index") for fields in sink.of("prepare.pass")), "skipped silently, not reported as failed"


def test_ai_turned_off_in_the_app_wins_over_the_config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(faces, "open_session", never)
    monkeypatch.setattr(semantic, "index_batch", never)
    config = make_config(tmp_path, ai=True)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        ensure_local_profile(catalog, sink=RecordingSink())
        catalog.set_ai_enabled(False)
        library(catalog, config, 2)
        assert preparation(config, catalog, sink, face_engine=FakeFaces()).sweep() is True
    assert sink.of("ai.authorize") == []


def test_with_ai_on_faces_are_scanned_and_the_gate_is_asked_for_every_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(prepare._Faces, "slice", 2)
    config = make_config(tmp_path, ai=True)
    sink = RecordingSink()
    engine = FakeFaces()
    with Catalog(config.catalog_path) as catalog:
        ensure_local_profile(catalog, sink=RecordingSink())
        copies = library(catalog, config, 5)
        clip = stage(catalog, Path(config.library_root) / "2026/10/CLIP.MOV", b"a video, by its name")
        prep = preparation(config, catalog, sink, face_engine=engine)

        assert prep.sweep() is True

        scans = catalog.face_scans()
        assert sorted(scans) == sorted(copy.id for copy in copies) and clip.id not in scans
        assert all((scan.provider, scan.model, scan.version) == ("fake", "fake-one-face", "1") for scan in scans.values())
        asked = [fields for fields in sink.of("ai.authorize") if fields["task"] == "faces"]
        assert len(asked) == 3 and all(fields["outcome"] == "allowed" and fields["payload_kind"] == "crop" for fields in asked), "five photos, two to a page"
        found = rows(catalog, "faces")
        assert len(found) == 1 and found[0].status == RUN_COMPLETE
        assert found[0].counts["scanned"] == 5 and found[0].counts["faces_found"] == 5 and found[0].counts["provider"] == "fake"
        assert len(sink.of("faces.matched")) == 1, "the faces are matched once, after the scans"
        assert (found[0].counts["unnamed"], found[0].counts["units"], found[0].counts["questions"]) == (5, 1, 0)
        assert catalog.people() == [], "the same face five times is one unit to offer, never a person of PhotoFlow's own"
        assert [lead.faces for lead in catalog.who_leads(5, questions_out=False)] == [5] and not catalog.face_match_state().stale
        assert engine.detected == 5

        before = len(sink.events)
        assert prep.sweep() is True
        assert engine.detected == 5 and len(rows(catalog, "faces")) == 1, "nothing is scanned twice"
        assert [name for name, _f in sink.events[before:] if name.startswith(("faces.", "ai."))] == []


def test_a_gate_that_refuses_the_face_pass_scans_nothing_and_is_not_a_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_a, **_k):
        raise faces.FacesError("the gate refused cloud-faces: no authorization recorded")

    monkeypatch.setattr(faces, "open_session", refuse)
    config = make_config(tmp_path, ai=True)
    sink = RecordingSink()
    engine = FakeFaces()
    with Catalog(config.catalog_path) as catalog:
        ensure_local_profile(catalog, sink=RecordingSink())
        library(catalog, config, 3)
        assert preparation(config, catalog, sink, face_engine=engine).sweep() is True
        assert catalog.face_scans() == {} and engine.detected == 0
        assert [row.status for row in rows(catalog, "faces")] == [RUN_INCOMPLETE], "the row says the pass has work it was not allowed to do"
        assert [row.status for row in rows(catalog, "classify")] == [RUN_COMPLETE]
    assert not any(fields.get("status") == RUN_FAILED for fields in sink.of("prepare.pass"))


def test_the_index_pass_goes_through_the_gate_batch_by_batch_until_it_says_no_more(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict] = []
    answers = [
        semantic.IndexBatchReport(files=8, captioned=8, embedded=8, remaining=5, more=True),
        semantic.IndexBatchReport(files=5, captioned=4, embedded=5, skipped=1, skipped_by_reason={"video": 1}, remaining=0, more=False),
    ]

    def fake_batch(config, *, catalog, sink, limit, credentials, seen, **kw):
        calls.append({"limit": limit, "seen": seen, "enabled": config.ai.enabled})
        return answers[len(calls) - 1] if len(calls) <= len(answers) else semantic.IndexBatchReport()

    monkeypatch.setattr(semantic, "index_batch", fake_batch)
    config = make_config(tmp_path, ai=True)
    said: list[Progress] = []
    with Catalog(config.catalog_path) as catalog:
        library(catalog, config, 2)
        prep = ai_lane(config, catalog, on_progress=said.append)
        assert prep.sweep() is True
        found = rows(catalog, "index")
        assert len(found) == 1 and found[0].status == RUN_COMPLETE
        assert found[0].counts["files"] == 13 and found[0].counts["captioned"] == 12 and found[0].counts["embedded"] == 13
        assert found[0].counts["skipped_by_reason"] == {"video": 1}
    assert len(calls) == 2 and all(call["limit"] == prepare.SLICE_INDEX and call["enabled"] for call in calls)
    assert calls[0]["seen"] is calls[1]["seen"], "the same memory of handled files across the batches of one sweep"
    assert any(progress.stage == "index" for progress in said)


def test_an_index_batch_the_gate_refused_leaves_the_row_incomplete_and_asks_no_more_this_sweep(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def refused(config, **kw):
        calls.append(1)
        return semantic.IndexBatchReport(refused=1, stopped=True, message="nothing indexed")

    monkeypatch.setattr(semantic, "index_batch", refused)
    config = make_config(tmp_path, ai=True)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        library(catalog, config, 1)
        assert ai_lane(config, catalog, sink).sweep() is True
        assert rows(catalog, "index") == [], "nothing was done, so no row claims a pass ran"
    assert calls == [1]
    assert not any(fields.get("status") == RUN_FAILED for fields in sink.of("prepare.pass"))


@pytest.fixture
def provider():
    server = FakeProvider()
    yield server
    server.stop()


def _with_a_local_caption_and_embedding_profile(catalog: Catalog, provider) -> None:
    add_profile(
        ProfileSpec("spark", "openai_compatible", "fake-vision", provider.base_url, ("text", "vision", "embeddings")),
        catalog=catalog, sink=RecordingSink(),
    )


def _index_outcomes(sink) -> dict[int, list[str]]:
    by_file: dict[int, list[str]] = {}
    for fields in sink.of("index.item"):
        by_file.setdefault(int(fields["file_id"]), []).append(str(fields["outcome"]))
    return by_file


def _make_thumbnails(config, copies) -> None:
    cache = ThumbnailCache(thumbnails_root_for(config))
    for copy in copies:
        cache.generate(copy.id, copy.sha256, copy.path)


def test_a_photo_is_indexed_once_with_its_caption_however_long_its_thumbnail_took(tmp_path: Path, provider) -> None:
    """The external review's case, now on the AI lane: the lane takes a photo once its thumbnail exists, so none is embedded twice.

    Indexed before its thumbnail existed, a photo was embedded without a
    caption, marked handled, and never captioned in that sweep. The AI lane
    leaves a photo with no thumbnail alone, so every photo is captioned and
    embedded exactly once, whenever its thumbnail turns up.
    """
    config = make_config(tmp_path, ai=True)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        _with_a_local_caption_and_embedding_profile(catalog, provider)
        copies = library(catalog, config, 6)
        # The local lane is still making thumbnails (`local_idle` is False): a photo with none is merely waiting for it.
        prep = ai_lane(config, catalog, sink, credentials=NoCredentialStore(), local_idle=lambda: False)
        try:
            assert prep.sweep() is True
            assert provider.captions == 0 and provider.embedded == [] and _index_outcomes(sink) == {}, "no thumbnail yet: nothing is done, nothing skipped"

            _make_thumbnails(config, copies[3:])
            assert prep.sweep(retry=False) is True
            assert sorted(catalog.current_captions()) == sorted(copy.id for copy in copies[3:])

            _make_thumbnails(config, copies[:3])
            assert prep.sweep(retry=False) is True
        finally:
            prep.close()

        assert sorted(catalog.current_captions()) == sorted(copy.id for copy in copies), "every photo has its caption"
        assert provider.captions == 6
        assert len(provider.embedded) == 6 and all("a drawn picture" in text for text in provider.embedded), "embedded once, with the caption in the text"
        assert _index_outcomes(sink) == {copy.id: ["captioned", "embedded"] for copy in copies}
        assert not any(fields.get("reason") == "no_thumbnail" for fields in sink.of("index.item"))


def test_a_photo_whose_thumbnail_arrives_late_is_taken_by_the_index_then(tmp_path: Path, provider) -> None:
    """A file not on disk has no thumbnail and is left alone. When its thumbnail is made after all, the lane captions it once."""
    config = make_config(tmp_path, ai=True)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        _with_a_local_caption_and_embedding_profile(catalog, provider)
        path = Path(config.library_root) / "2026/10/LATER.JPG"
        late = stage(catalog, path, picture(7), write=False)
        busy = {"local": True}
        prep = ai_lane(config, catalog, sink, credentials=NoCredentialStore(), local_idle=lambda: not busy["local"])
        try:
            prep.sweep()
            assert catalog.current_captions() == {} and _index_outcomes(sink) == {}

            # The file turns up and someone scrolls to it: its thumbnail is made on the spot.
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(picture(7))
            _make_thumbnails(config, [late])

            # The next look is not a retry of anything, and still the index takes it.
            prep.sweep(retry=False)
        finally:
            prep.close()
        assert late.id in catalog.current_captions()
        assert _index_outcomes(sink)[late.id] == ["captioned", "embedded"]
        assert "a drawn picture" in provider.embedded[-1]


def test_during_a_check_the_index_leaves_the_photos_the_check_is_about_to_move(tmp_path: Path, provider) -> None:
    """The photos still in the waiting folder have no thumbnail (the local lane leaves them for the check), so the AI lane leaves them too."""
    config = make_config(tmp_path, ai=True)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        _with_a_local_caption_and_embedding_profile(catalog, provider)
        filed = library(catalog, config, 2)
        waiting = [stage(catalog, Path(config.staging_root) / "personal" / f"NEW_{i}.JPG", picture(10 + i)) for i in range(2)]
        _make_thumbnails(config, filed)
        state = {"checking": True}
        # The local lane has nothing in hand (a check is running and it leaves the waiting folder alone): no thumbnail is coming for them.
        prep = ai_lane(
            config, catalog, sink, credentials=NoCredentialStore(), foreground=lambda: Foreground(checking=state["checking"])
        )
        try:
            prep.sweep()
            assert sorted(_index_outcomes(sink)) == sorted(copy.id for copy in filed), "the filed photos are indexed while the check runs"
            assert len(provider.embedded) == 2

            # The check ends: the photos are filed, the local lane makes their thumbnails, the AI lane takes them.
            state["checking"] = False
            _make_thumbnails(config, waiting)
            prep.sweep(retry=False)
        finally:
            prep.close()
        assert _index_outcomes(sink) == {copy.id: ["captioned", "embedded"] for copy in [*filed, *waiting]}, "each once, with its caption"
        assert provider.captions == 4 and len(provider.embedded) == 4


def test_a_photo_the_thumbnail_pass_could_not_make_an_entry_for_is_still_embedded_from_its_words(tmp_path: Path, provider) -> None:
    """the documented contract, review: a file missing from disk gets no thumbnail and none is coming. It is embedded, with no caption, as before."""
    config = make_config(tmp_path, ai=True)
    sink = RecordingSink()
    busy = {"local": True}
    with Catalog(config.catalog_path) as catalog:
        _with_a_local_caption_and_embedding_profile(catalog, provider)
        gone = stage(catalog, Path(config.library_root) / "2026/10/GONE.JPG", picture(3), write=False)
        fine = library(catalog, config, 1, start=5)[0]
        _make_thumbnails(config, [fine])
        prep = ai_lane(config, catalog, sink, credentials=NoCredentialStore(), local_idle=lambda: not busy["local"])
        try:
            prep.sweep()
            assert sorted(_index_outcomes(sink)) == [fine.id], "the local lane is still at work: a photo with no thumbnail yet waits"
            busy["local"] = False
            prep.sweep(retry=False)
        finally:
            prep.close()
        assert _index_outcomes(sink)[gone.id] == ["skipped", "embedded"], "its pass has settled with no entry possible: its words are embedded"
        assert gone.id not in catalog.current_captions() and fine.id in catalog.current_captions()
        assert provider.captions == 1 and len(provider.embedded) == 2


def test_faces_scanned_by_a_window_that_closed_before_matching_are_matched_by_the_next(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The scans stay recorded and the catalog says the matching is owed, so nothing is scanned again to bring it back."""
    monkeypatch.setattr(prepare._Faces, "slice", 2)
    config = make_config(tmp_path, ai=True)
    inner = RecordingSink()
    stopper = StopAfter(inner, "faces.item", 4)
    engine = FakeFaces()
    with Catalog(config.catalog_path) as catalog:
        ensure_local_profile(catalog, sink=RecordingSink())
        library(catalog, config, 4)
        with stopper.running():
            assert preparation(config, catalog, stopper, face_engine=engine).sweep() is False
        assert len(catalog.face_scans()) == 4 and engine.detected == 4, "every photo was scanned"
        assert inner.of("faces.matched") == [] and catalog.who_leads(5, questions_out=False) == [], "and the window closed before the faces were matched"
        assert catalog.people_counts().unsorted_faces == 4 and catalog.face_match_state().stale

        # The next window: a new loop on a new connection, with no memory of having scanned anything.
        later = RecordingSink()
        fresh = preparation(config, catalog, later, face_engine=engine)
        assert fresh.sweep() is True

        assert engine.detected == 4 and later.of("faces.item") == [], "nothing is scanned again"
        assert len(later.of("faces.matched")) == 1 and catalog.people() == [], "the matching that was owed is done, and names nobody"
        assert [lead.faces for lead in catalog.who_leads(5, questions_out=False)] == [4] and not catalog.face_match_state().stale
        owed = rows(catalog, "faces")[-1]
        assert owed.status == RUN_COMPLETE and (owed.counts["unnamed"], owed.counts["units"]) == (4, 1) and owed.counts["scanned"] == 0
        assert fresh.take_changed() is True, "the People screen is told to read again"

        assert fresh.sweep() is True
        assert len(later.of("faces.matched")) == 1, "once, not on every sweep"

        # Something the owner took back on the People page owes a matching too, with nothing scanned.
        catalog.mark_faces_stale()
        assert fresh.sweep() is True
        assert len(later.of("faces.matched")) == 2 and engine.detected == 4 and not catalog.face_match_state().stale


# ----------------------------------------------------------------------
# The slow check: a few files at a time, the longest unchecked first
# ----------------------------------------------------------------------


def test_the_slow_check_takes_a_bounded_slice_per_sweep_and_comes_round_after_a_week(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(prepare, "VERIFY_SWEEP_LIMIT", 3)
    monkeypatch.setattr(prepare._Verify, "slice", 2)
    config = make_config(tmp_path)
    sink = RecordingSink()
    # From the real clock: the catalog stamps each check with it, and the week is measured against that stamp.
    clock = {"now": datetime.now(UTC)}
    with Catalog(config.catalog_path) as catalog:
        copies = library(catalog, config, 5)
        prep = preparation(config, catalog, sink, now=lambda: clock["now"])

        prep.sweep()
        assert ids_of(sink, "verify.item") == [copy.id for copy in copies[:3]], "three per sweep, the never checked first"
        assert prep.verify_due() is True

        prep.sweep(retry=False, verify_only=True)
        assert ids_of(sink, "verify.item") == [copy.id for copy in copies]
        assert prep.verify_due() is False
        assert [row.counts["checked"] for row in rows(catalog, "verify")] == [3, 2]
        assert all(row.status == RUN_COMPLETE and row.counts["background"] is True for row in rows(catalog, "verify"))

        prep.sweep(retry=False, verify_only=True)
        assert len(sink.of("verify.item")) == 5, "nothing is due again inside the week"
        clock["now"] += prepare.VERIFY_EVERY + timedelta(hours=1)
        assert prep.verify_due() is True
        prep.sweep(retry=False, verify_only=True)
        assert len(sink.of("verify.item")) == 8, "a week on, the first slice comes round again"
        assert len(sink.of("thumbnails.item")) == 5, "a verify-only look runs no other pass"


def test_what_the_slow_check_finds_reaches_home_once_and_a_full_check_takes_it_over(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    sink = RecordingSink()
    # From the real clock: the catalog stamps each check with it, and the week is measured against that stamp.
    clock = {"now": datetime.now(UTC)}
    with Catalog(config.catalog_path) as catalog:
        copies = library(catalog, config, 3)
        prep = preparation(config, catalog, sink, now=lambda: clock["now"])
        prep.sweep()
        assert catalog.verify_findings_by(PREPARE_ACCOUNT) == {}

        Path(copies[1].path).unlink()
        clock["now"] += prepare.VERIFY_EVERY + timedelta(hours=1)
        prep.take_changed()
        prep.sweep(retry=False, verify_only=True)

        assert catalog.verify_result_for(copies[1].id).verify_class == "missing"
        assert catalog.verify_findings_by(PREPARE_ACCOUNT) == {"personal": {"missing": 1}}
        assert prep.take_changed() is True, "Home is told to read again"
        card = next(card for card in build_dashboard(config, catalog).verify if card.source == "personal")
        assert (card.missing, card.modified, card.outstanding) == (1, 0, 1), "with no full check ever run, the background's word stands"

        # The owner presses "Check my photos": the full check finds the same file and owns the count from here.
        run_verify(config, account_name="personal", repair=False, sink=RecordingSink(), catalog=catalog, stream=io.StringIO())
        assert catalog.verify_findings_by(PREPARE_ACCOUNT) == {}
        card = next(card for card in build_dashboard(config, catalog).verify if card.source == "personal")
        assert (card.missing, card.outstanding) == (1, 1), "counted once, not twice"

        # A week on the background looks again and finds the same damage: still one, still the full check's.
        clock["now"] += prepare.VERIFY_EVERY + timedelta(hours=1)
        prep.sweep(retry=False, verify_only=True)
        assert catalog.verify_findings_by(PREPARE_ACCOUNT) == {}
        card = next(card for card in build_dashboard(config, catalog).verify if card.source == "personal")
        assert (card.missing, card.outstanding) == (1, 1)


def test_the_slow_check_does_not_run_while_the_owner_runs_the_full_one(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        library(catalog, config, 2)
        prep = preparation(config, catalog, sink, foreground=lambda: Foreground(verifying=True))
        prep.sweep()
        assert sink.of("verify.item") == [] and prep.verify_due() is False
        assert len(sink.of("thumbnails.item")) == 2, "the rest of the preparation goes on"


# ----------------------------------------------------------------------
# A pass that breaks
# ----------------------------------------------------------------------


def test_a_pass_that_breaks_is_closed_failed_with_a_fixed_word_and_the_other_passes_go_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "C:/Example/someone/Pictures/private-name.jpg could not be read"
    real = classify.classify_page
    state = {"break": True}

    def broken(config, copies, **kw):
        if state["break"]:
            raise OSError(secret)
        return real(config, copies, **kw)

    monkeypatch.setattr(classify, "classify_page", broken)
    config = make_config(tmp_path)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        library(catalog, config, 3)
        prep = preparation(config, catalog, sink)

        assert prep.sweep() is True, "the sweep itself finished: one pass did not"

        failed = rows(catalog, "classify")
        assert len(failed) == 1 and failed[0].status == RUN_FAILED and failed[0].finished
        assert failed[0].counts["crashed"] is True and failed[0].counts["category"] == CATEGORY_DISK
        assert [row.status for row in rows(catalog, "thumbnails")] == [RUN_COMPLETE]
        assert [row.status for row in rows(catalog, "variants")] == [RUN_COMPLETE]
        assert len(sink.of("variants.item")) == 3 and len(sink.of("verify.item")) == 3
        word = [fields for fields in sink.of("prepare.pass") if fields["pass"] == "classify"]
        assert word == [{"pass": "classify", "status": RUN_FAILED, "run_row": failed[0].id, "counts": word[0]["counts"], "category": CATEGORY_DISK}]
        assert secret not in repr(sink.events) and "private-name" not in repr(failed[0].counts), "a fixed word, never the exception's own text"

        # The next sweep tries the pass again and it works: nothing is lost by the failure.
        state["break"] = False
        assert prep.sweep() is True
        assert [row.status for row in rows(catalog, "classify")] == [RUN_FAILED, RUN_COMPLETE]
        assert catalog.conn.execute("SELECT COUNT(*) FROM classifications").fetchone()[0] == 3


def test_failures_are_named_from_a_fixed_list() -> None:
    import sqlite3

    assert prepare._category(sqlite3.OperationalError("database is locked")) == prepare.CATEGORY_CATALOG_BUSY
    assert prepare._category(sqlite3.DatabaseError("malformed")) == prepare.CATEGORY_CATALOG
    assert prepare._category(PermissionError("denied")) == prepare.CATEGORY_DISK
    assert prepare._category(faces.FacesError("models missing")) == prepare.CATEGORY_UNAVAILABLE
    assert prepare._category(ValueError("anything else")) == prepare.CATEGORY_ERROR


# ----------------------------------------------------------------------
# Each pass's own word on what is pending
# ----------------------------------------------------------------------


def test_each_pass_counts_and_pages_its_own_pending_files(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    accounts = config.source_names()
    with Catalog(config.catalog_path) as catalog:
        copies = library(catalog, config, 5)
        clip = stage(catalog, Path(config.library_root) / "2026/10/CLIP.mov", b"a video, by its name")
        stage(catalog, tmp_path / "elsewhere" / "OTHER.JPG", picture(50), account="not-configured")
        cache = ThumbnailCache(thumbnails_root_for(config))
        view = thumbnails.CacheView(cache)
        view.refresh()
        newest_first = sorted((copy.id for copy in copies), reverse=True)

        assert catalog.file_count(accounts) == 6 and catalog.file_count(accounts, skip_suffixes=thumbnails.VIDEO_SUFFIXES) == 5
        assert thumbnails.pending(catalog, accounts, view) == 6
        assert classify.pending(config, catalog, accounts) == 5 and variants.pending(config, catalog, accounts) == 5, "a video is never pending"
        page = classify.next_pending(config, catalog, accounts, before_id=None, limit=2)
        assert [copy.id for copy in page] == newest_first[:2]
        page = classify.next_pending(config, catalog, accounts, before_id=page[-1].id, limit=10)
        assert [copy.id for copy in page] == newest_first[2:], "a keyset page: the next one starts below the last id"
        assert [copy.id for copy in thumbnails.next_pending(catalog, accounts, before_id=None, limit=3)] == [clip.id, *newest_first[:2]]
        assert catalog.pending_count("classify", [], ("x",)) == 0, "no source configured: nothing is pending"

        Preparation(config, catalog=catalog, sink=RecordingSink()).sweep()
        view.refresh()
        assert thumbnails.pending(catalog, accounts, view) == 0
        assert classify.pending(config, catalog, accounts) == 0 and variants.pending(config, catalog, accounts) == 0
        assert classify.next_pending(config, catalog, accounts, before_id=None, limit=10) == []

        # Bytes that change make the file pending again for every pass, with nothing recorded to say so.
        changed = copies[2]
        catalog.conn.execute("UPDATE files SET sha256 = ? WHERE id = ?", ("f" * 64, changed.id))
        assert classify.pending(config, catalog, accounts) == 1 and variants.pending(config, catalog, accounts) == 1
        assert [copy.id for copy in variants.next_pending(config, catalog, accounts, before_id=None, limit=10)] == [changed.id]
        view.refresh()
        assert thumbnails.pending(catalog, accounts, view) == 1


def test_a_change_to_the_classify_rules_makes_every_picture_pending_again(tmp_path: Path) -> None:
    from dataclasses import replace

    config = make_config(tmp_path)
    accounts = config.source_names()
    with Catalog(config.catalog_path) as catalog:
        library(catalog, config, 3)
        Preparation(config, catalog=catalog, sink=RecordingSink()).sweep()
        assert classify.pending(config, catalog, accounts) == 0
        other = replace(config, classify=replace(config.classify, device_screens=(*config.classify.device_screens, (1234, 2345))))
        assert classify.rules_key(classify.device_screens_for(other)) != classify.rules_key(classify.device_screens_for(config))
        assert classify.pending(other, catalog, accounts) == 3


def test_a_request_is_run_between_two_pages_and_ahead_of_the_rest_of_the_sweep(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    sink = RecordingSink()
    seen: list[tuple[int, int]] = []
    asked = {"once": False}

    with Catalog(config.catalog_path) as catalog:
        library(catalog, config, 40)

        def tasks(prep) -> None:
            if not asked["once"] and len(sink.of("thumbnails.item")) >= 16:
                asked["once"] = True
                seen.append((len(sink.of("thumbnails.item")), len(sink.of("classify.item"))))

        prep = preparation(config, catalog, sink, tasks=tasks)
        assert prep.sweep() is True

    assert seen and seen[0][0] == 16 and seen[0][1] < 40, "taken after the first page of thumbnails, long before the sweep was done"
    assert len(sink.of("classify.item")) == 40
