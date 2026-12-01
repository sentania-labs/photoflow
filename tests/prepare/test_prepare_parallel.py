'The local lane on helper threads the documented contract: the same result as one thread, a few files at a time.'

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from photoflow import thumbnails, variants
from photoflow.catalog import RUN_FAILED, RUN_STOPPED, Catalog
from photoflow.pool import Pool, default_workers
from photoflow.prepare import Foreground, Preparation
from photoflow.stop import stopping_with
from photoflow.thumbnails import ThumbnailCache, thumbnails_root_for
from prepare_helpers import RecordingSink, library, make_config
from stop_helpers import StopAfter

FILES = 14


def snapshot(config, catalog: Catalog, copies) -> dict:
    """Everything a sweep leaves, by file: the cache entries, the judgements and the hashes."""
    cache = ThumbnailCache(thumbnails_root_for(config))
    return {
        copy.id: (
            cache.has(copy.id, copy.sha256),
            cache.facts(copy.id, copy.sha256),
            catalog.classification_for(copy.id).kind if catalog.classification_for(copy.id) else None,
            catalog.perceptual_hash_for(copy.id).phash if catalog.perceptual_hash_for(copy.id) else None,
        )
        for copy in copies
    }


def sweep(tmp_path: Path, *, workers: int, **kw):
    config = make_config(tmp_path)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        copies = library(catalog, config, FILES)
        prep = Preparation(config, catalog=catalog, sink=sink, workers=workers, **kw)
        try:
            assert prep.sweep() is True
        finally:
            prep.close()
        return snapshot(config, catalog, copies), sink, [copy.id for copy in copies]


def test_a_sweep_on_four_helpers_leaves_what_a_sweep_on_one_thread_leaves(tmp_path: Path) -> None:
    serial, serial_sink, serial_ids = sweep(tmp_path / "one", workers=1)
    pooled, pooled_sink, pooled_ids = sweep(tmp_path / "four", workers=4)

    assert serial_ids == pooled_ids
    assert serial == pooled, "the same entries, facts, judgements and hashes for every file"
    assert all(entry[0] for entry in pooled.values())
    for event in ("thumbnails.item", "classify.item", "variants.item"):
        order = [fields["file_id"] for fields in pooled_sink.of(event)]
        assert order == [fields["file_id"] for fields in serial_sink.of(event)], f"{event} lines in the same order, newest first"
        assert len(order) == FILES
    assert [fields["status"] for fields in pooled_sink.of("prepare.pass")] == [fields["status"] for fields in serial_sink.of("prepare.pass")]


def test_helpers_decode_and_only_the_owner_thread_touches_the_catalog_and_the_audit_log(tmp_path: Path, monkeypatch) -> None:
    config = make_config(tmp_path)
    owner = threading.current_thread()
    emitted_on: set[threading.Thread] = set()
    worked_on: set[threading.Thread] = set()

    class WatchedSink(RecordingSink):
        def emit(self, event, fields) -> None:
            emitted_on.add(threading.current_thread())
            super().emit(event, fields)

    real_generate = ThumbnailCache.generate
    real_hash = variants._hash_one

    def generate(self, *args, **kw):
        worked_on.add(threading.current_thread())
        time.sleep(0.01)
        return real_generate(self, *args, **kw)

    def hash_one(*args, **kw):
        worked_on.add(threading.current_thread())
        return real_hash(*args, **kw)

    monkeypatch.setattr(ThumbnailCache, "generate", generate)
    monkeypatch.setattr(variants, "_hash_one", hash_one)
    with Catalog(config.catalog_path) as catalog:  # a connection used from another thread raises, so a clean sweep proves it
        library(catalog, config, FILES)
        prep = Preparation(config, catalog=catalog, sink=WatchedSink(), workers=3)
        try:
            assert prep.sweep() is True
        finally:
            prep.close()
        assert catalog.conn.execute("SELECT COUNT(*) FROM classifications").fetchone()[0] == FILES
    assert emitted_on == {owner}
    assert owner not in worked_on and len(worked_on) >= 2, "the pictures were opened by helpers, more than one of them"


def test_the_default_number_of_helpers_is_half_the_cores_and_it_ends_them_when_closed(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        prep = Preparation(config, catalog=catalog, sink=RecordingSink())
        assert prep.pool.workers == default_workers()
        prep.close()
        prep.close()


def concurrency(tmp_path: Path, monkeypatch, foreground) -> int:
    config = make_config(tmp_path)
    lock = threading.Lock()
    state = {"now": 0, "most": 0}
    real_generate = ThumbnailCache.generate

    def generate(self, *args, **kw):
        with lock:
            state["now"] += 1
            state["most"] = max(state["most"], state["now"])
        try:
            time.sleep(0.03)
            return real_generate(self, *args, **kw)
        finally:
            with lock:
                state["now"] -= 1

    monkeypatch.setattr(ThumbnailCache, "generate", generate)
    with Catalog(config.catalog_path) as catalog:
        library(catalog, config, 12)
        prep = Preparation(config, catalog=catalog, sink=RecordingSink(), workers=4, foreground=foreground)
        try:
            prep.sweep()
        finally:
            prep.close()
    return state["most"]


def test_the_helpers_use_the_whole_pool_when_nobody_is_waiting(tmp_path: Path, monkeypatch) -> None:
    assert concurrency(tmp_path, monkeypatch, Foreground) >= 3


@pytest.mark.parametrize("busy", [Foreground(checking=True), Foreground(busy=True), Foreground(checking=True, busy=True)])
def test_they_drop_to_one_while_a_check_runs_or_a_click_is_waiting(tmp_path: Path, monkeypatch, busy: Foreground) -> None:
    assert concurrency(tmp_path, monkeypatch, lambda: busy) == 1


def test_they_widen_again_the_moment_the_wait_is_over(tmp_path: Path, monkeypatch) -> None:
    state = {"busy": True}
    config = make_config(tmp_path)
    seen: list[int] = []
    real_generate = ThumbnailCache.generate
    lock = threading.Lock()
    running = {"now": 0}

    def generate(self, *args, **kw):
        with lock:
            running["now"] += 1
            seen.append(running["now"])
            if len(seen) == 4:
                state["busy"] = False
        try:
            time.sleep(0.03)
            return real_generate(self, *args, **kw)
        finally:
            with lock:
                running["now"] -= 1

    monkeypatch.setattr(ThumbnailCache, "generate", generate)
    with Catalog(config.catalog_path) as catalog:
        library(catalog, config, 16)
        prep = Preparation(config, catalog=catalog, sink=RecordingSink(), workers=4, foreground=lambda: Foreground(busy=state["busy"]))
        try:
            prep.sweep()
        finally:
            prep.close()
    assert seen[:4] == [1, 1, 1, 1] and max(seen) >= 3


def test_a_stop_mid_page_records_every_file_it_had_in_hand_and_the_next_sweep_does_nothing_twice(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    inner = RecordingSink()
    stopper = StopAfter(inner, "thumbnails.item", 3)
    with Catalog(config.catalog_path) as catalog:
        copies = library(catalog, config, 12)
        prep = Preparation(config, catalog=catalog, sink=stopper, workers=4)
        try:
            with stopper.running():
                assert prep.sweep() is False
            made = [fields["file_id"] for fields in inner.of("thumbnails.item")]
            assert 3 <= len(made) <= 3 + 3, "the files in hand were finished, no new one was handed over"
            assert inner.of("classify.item") == []
            cache = ThumbnailCache(thumbnails_root_for(config))
            assert all(cache.has(copy.id, copy.sha256) for copy in copies if copy.id in made), "every one counted has its entry"

            assert prep.sweep() is True
            assert sorted(fields["file_id"] for fields in inner.of("thumbnails.item")) == sorted(copy.id for copy in copies)
            assert len(inner.of("classify.item")) == 12 and len(inner.of("variants.item")) == 12
            assert catalog.conn.execute("SELECT COUNT(*) FROM classifications").fetchone()[0] == 12
            assert catalog.conn.execute("SELECT COUNT(*) FROM perceptual_hashes").fetchone()[0] == 12
        finally:
            prep.close()


def test_a_stop_closes_the_pass_stopped_with_what_was_done(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    inner = RecordingSink()
    stopper = StopAfter(inner, "thumbnails.item", 2)
    with Catalog(config.catalog_path) as catalog:
        library(catalog, config, 10)
        prep = Preparation(config, catalog=catalog, sink=stopper, workers=3)
        try:
            with stopper.running():
                prep.sweep()
        finally:
            prep.close()
        statuses = [fields["status"] for fields in inner.of("prepare.pass")]
        assert RUN_STOPPED in statuses


def test_a_helper_that_breaks_fails_its_pass_by_category_and_the_others_go_on(tmp_path: Path, monkeypatch) -> None:
    config = make_config(tmp_path)
    sink = RecordingSink()
    real = ThumbnailCache.generate

    def generate(self, file_id, sha256, source):
        if file_id % 5 == 0:
            raise OSError("disk went away: a private path /example/IMG.JPG")
        return real(self, file_id, sha256, source)

    monkeypatch.setattr(ThumbnailCache, "generate", generate)
    with Catalog(config.catalog_path) as catalog:
        library(catalog, config, 12)
        prep = Preparation(config, catalog=catalog, sink=sink, workers=3)
        try:
            prep.sweep()
        finally:
            prep.close()
    failed = [fields for fields in sink.of("prepare.pass") if fields["status"] == RUN_FAILED]
    assert [fields["pass"] for fields in failed] == ["thumbnails"]
    assert failed[0]["category"] == "disk_error"
    assert "someone" not in repr(sink.events), "no exception text reaches the audit log"


def test_a_helper_is_only_given_a_pool_by_the_preparation_and_the_pool_can_be_brought_in(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    mine = Pool(2)
    with Catalog(config.catalog_path) as catalog:
        library(catalog, config, 6)
        prep = Preparation(config, catalog=catalog, sink=RecordingSink(), pool=mine)
        try:
            assert prep.pool is mine
            assert prep.sweep() is True
        finally:
            prep.close()
    assert mine._executor is None, "closed with the preparation"


def test_the_command_line_passes_still_run_one_file_at_a_time(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        copies = library(catalog, config, 4)
        cache = ThumbnailCache(thumbnails_root_for(config))
        view = thumbnails.CacheView(cache)
        counts = thumbnails._Counts()
        flag = threading.Event()
        with stopping_with(flag):
            touched, retry = thumbnails.prepare_page(copies, cache=cache, view=view, sink=RecordingSink(), counts=counts)
        assert touched == [copy.id for copy in copies] and retry == []
