'The AI lane the documented contract: captions, search vectors and event ideas on a thread of their own. No Qt, no real provider.'

from __future__ import annotations

import io
import json
import threading
import time
from dataclasses import replace
from pathlib import Path

from photoflow import prepare, semantic
from photoflow.catalog import PREPARE_ACCOUNT, RUN_COMPLETE, RUN_INCOMPLETE, SUGGESTION_KIND_EVENT, SUGGESTION_KIND_TAG, Catalog
from photoflow.flight import Flight
from photoflow.prepare import PREPARE_SUGGEST_ACCOUNT, AiPreparation, Progress
from photoflow.providers import AiConfig, NoCredentialStore, grant_authorization
from photoflow.semantic import index_batch
from photoflow.stop import stopping_with
from prepare_helpers import ScriptedProvider, RecordingSink, ai_profile, dated, make_config


def lane(config, catalog, sink=None, provider=None, **kw) -> AiPreparation:
    return AiPreparation(config, catalog=catalog, sink=sink if sink is not None else RecordingSink(), opener=provider, **kw)


def rows(catalog: Catalog, kind: str, account: str = PREPARE_ACCOUNT):
    return list(reversed(catalog.runs_for(account, kind)))


def library_with_ai(tmp_path: Path, count: int, *, cloud: bool = False, thumbnails: bool = True, **dates):
    config = make_config(tmp_path, ai=True)
    if cloud:
        # A cloud profile is never chosen on its own: it is named for the tasks, and the gate then wants an authorization.
        named = {"caption": "spark", "embed": "spark", "suggest": "spark"}
        config = replace(config, ai=AiConfig(enabled=True, preferred=named))
    catalog = Catalog(config.catalog_path)
    copies = dated(catalog, config, count, make_thumbnails=thumbnails, **dates)
    ai_profile(catalog, RecordingSink(), cloud=cloud)
    return config, catalog, copies


def many_events(catalog: Catalog, config, days: int, per_day: int = 3) -> list:
    copies = []
    for day in range(1, days + 1):
        copies += dated(catalog, config, per_day, day=f"2026-09-{day:02d}", start=len(copies), make_thumbnails=True)
    return copies


# ----------------------------------------------------------------------
# Captions and embeddings, a few requests at a time
# ----------------------------------------------------------------------


def test_captions_go_out_a_few_at_a_time_and_every_answer_is_recorded_in_order(tmp_path: Path) -> None:
    config, catalog, copies = library_with_ai(tmp_path, 9)
    provider = ScriptedProvider(delay=0.05)
    sink = RecordingSink()
    flight = Flight(3)
    try:
        with catalog:
            report = index_batch(
                config, catalog=catalog, sink=sink, limit=24, credentials=NoCredentialStore(), opener=provider, flight=flight, plain=True
            )
            assert report.captioned == 9 and report.embedded == 9 and report.failed == 0 and not report.more
            assert provider.peak == 3 and flight.peak == 3, "three requests were out at the same moment, never a fourth"
            captioned = [fields["file_id"] for fields in sink.of("index.item") if fields["outcome"] == "captioned"]
            assert captioned == sorted(copy.id for copy in copies), "answers are read, recorded and logged in the order asked"
            assert len(catalog.ai_captions()) == 9 and len(catalog.ai_embeddings()) == 9
            assert [fields["task"] for fields in sink.of("ai.authorize")] == ["caption", "embed"], "the gate is asked once per task for the batch"
    finally:
        flight.close()


def test_a_flight_changes_how_fast_not_what_is_recorded(tmp_path: Path) -> None:
    results = []
    for width in (1, 4):
        config, catalog, _copies = library_with_ai(tmp_path / f"w{width}", 6)
        provider = ScriptedProvider(delay=0.03)
        flight = Flight(width)
        try:
            with catalog:
                index_batch(config, catalog=catalog, sink=RecordingSink(), limit=24, credentials=NoCredentialStore(), opener=provider, flight=flight)
                results.append((sorted(row.caption for row in catalog.ai_captions().values()), len(catalog.ai_embeddings()), provider.peak))
        finally:
            flight.close()
    assert results[0][:2] == results[1][:2] == (["two children on a beach"] * 6, 6)
    assert results[0][2] == 1 and results[1][2] == 4


def test_a_stop_while_requests_are_out_ends_the_batch_at_once_and_records_nothing_for_them(tmp_path: Path) -> None:
    config, setup, _copies = library_with_ai(tmp_path, 6)
    setup.close()
    provider = ScriptedProvider()
    provider.hold = threading.Event()
    stop = threading.Event()
    seen: set[int] = set()
    flight = Flight(3)
    answer: dict[str, object] = {}

    def run() -> None:
        # The batch's own thread opens its own connection, as the lane's coordinator does.
        with Catalog(config.catalog_path) as catalog, stopping_with(stop):
            answer["report"] = index_batch(
                config, catalog=catalog, sink=RecordingSink(), limit=24, credentials=NoCredentialStore(), opener=provider,
                flight=flight, seen=seen,
            )
            answer["captions"] = len(catalog.ai_captions())

    try:
        thread = threading.Thread(target=run)
        thread.start()
        deadline = time.monotonic() + 5
        while provider.active < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert provider.active == 3
        started = time.monotonic()
        stop.set()
        thread.join(5)
        assert not thread.is_alive() and time.monotonic() - started < 2, "the batch did not wait out the requests on the wire"
        report = answer["report"]
        assert report.interrupted and report.captioned == 0 and report.embedded == 0
        assert answer["captions"] == 0 and seen == set(), "nothing was recorded, and the photo in hand is taken again next time"
    finally:
        provider.hold.set()
        flight.close()


def test_a_failed_request_is_logged_by_its_class_and_never_by_the_providers_own_words(tmp_path: Path) -> None:
    words = "the vision model said SECRET-WORDS about your pictures"
    config, catalog, _copies = library_with_ai(tmp_path, 3)
    with catalog:
        console = RecordingSink()
        index_batch(
            config, catalog=catalog, sink=console, limit=24, credentials=NoCredentialStore(), opener=ScriptedProvider(status=500, error_text=words)
        )
        assert "SECRET-WORDS" in json.dumps(console.events), "the console's pass keeps the scrubbed words, as it always did"
        background = RecordingSink()
        report = index_batch(
            config, catalog=catalog, sink=background, limit=24, credentials=NoCredentialStore(),
            opener=ScriptedProvider(status=500, error_text=words), plain=True, seen=set(),
        )
        assert report.failed >= 1
        failures = [fields["message"] for fields in background.of("index.item") if fields["outcome"] == "failed"]
        assert failures and set(failures) == {"http_500"}
        assert "SECRET-WORDS" not in json.dumps(background.events)


def test_a_photo_with_no_thumbnail_yet_is_left_until_it_has_one_and_is_then_done_once(tmp_path: Path) -> None:
    config, catalog, copies = library_with_ai(tmp_path, 3, thumbnails=False)
    from photoflow.thumbnails import ThumbnailCache, thumbnails_root_for

    cache = ThumbnailCache(thumbnails_root_for(config))
    provider = ScriptedProvider()
    sink = RecordingSink()
    seen: set[int] = set()
    with catalog:
        cache.generate(copies[0].id, copies[0].sha256, copies[0].path)
        first = index_batch(
            config, catalog=catalog, sink=sink, limit=24, credentials=NoCredentialStore(), opener=provider, seen=seen, thumbnails_first=True
        )
        assert (first.files, first.captioned, first.embedded) == (1, 1, 1) and seen == {copies[0].id}
        assert not [fields for fields in sink.of("index.item") if fields["outcome"] == "skipped"], "waiting is not a skip"
        for copy in copies[1:]:
            cache.generate(copy.id, copy.sha256, copy.path)
        second = index_batch(
            config, catalog=catalog, sink=sink, limit=24, credentials=NoCredentialStore(), opener=provider, seen=seen, thumbnails_first=True
        )
        assert (second.files, second.captioned, second.embedded) == (2, 2, 2)
        assert provider.kinds().count("caption") == 3 and provider.kinds().count("embed") == 2, "each photo captioned once, never embedded twice"


# ----------------------------------------------------------------------
# The lane's sweep
# ----------------------------------------------------------------------


def test_with_ai_off_the_lane_asks_nothing_and_says_nothing_but_still_cuts_the_event_candidates(tmp_path: Path) -> None:
    config = make_config(tmp_path, ai=False)
    sink = RecordingSink()
    provider = ScriptedProvider()
    said: list[Progress] = []
    with Catalog(config.catalog_path) as catalog:
        dated(catalog, config, 4, make_thumbnails=True)
        prep = lane(config, catalog, sink, provider, on_progress=said.append)
        assert prep.sweep() is True
        assert provider.requests == [] and sink.of("ai.authorize") == []
        assert not [name for name in sink.names() if name.startswith(("index.", "suggest.refused", "suggest.failed"))]
        events = catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT)
        assert len(events) == 1 and events[0].text == "" and not events[0].provider, "one burst, unnamed"
        found = rows(catalog, "suggest", PREPARE_SUGGEST_ACCOUNT)
        assert len(found) == 1 and found[0].status == RUN_COMPLETE and found[0].counts["candidates"] == 1
        assert rows(catalog, "index") == []
        assert any(progress.stage == "suggest" for progress in said)
        before = len(sink.events)
        assert prep.sweep(retry=False) is True
        assert len(rows(catalog, "suggest", PREPARE_SUGGEST_ACCOUNT)) == 1 and len(sink.events) == before, "nothing changed: no new cut, no row, no line"


def test_the_candidates_wait_for_the_local_lane_and_are_cut_again_when_it_has_made_more_thumbnails(tmp_path: Path) -> None:
    config = make_config(tmp_path, ai=False)
    busy = {"local": True, "epoch": 0}
    with Catalog(config.catalog_path) as catalog:
        dated(catalog, config, 4, make_thumbnails=True)
        prep = lane(config, catalog, local_idle=lambda: not busy["local"], thumbnail_epoch=lambda: busy["epoch"])
        assert prep.sweep() is True
        assert catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT) == [], "the local lane is still making thumbnails: their positions are not in yet"
        busy["local"] = False
        assert prep.sweep(retry=False) is True
        assert len(catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT)) == 1
        assert prep.sweep(retry=False) is True and len(rows(catalog, "suggest", PREPARE_SUGGEST_ACCOUNT)) == 1
        busy["epoch"] = 7
        assert prep.sweep(retry=False) is True
        assert len(rows(catalog, "suggest", PREPARE_SUGGEST_ACCOUNT)) == 2, "more thumbnails, so the candidates are cut again"
        assert len(catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT)) == 1, "the same burst is the same suggestion"


def test_with_ai_on_the_lane_captions_then_names_and_tags_a_few_requests_at_a_time(tmp_path: Path) -> None:
    config = make_config(tmp_path, ai=True)
    sink = RecordingSink()
    provider = ScriptedProvider(delay=0.02)
    with Catalog(config.catalog_path) as catalog:
        many_events(catalog, config, 12)
        ai_profile(catalog, RecordingSink())
        prep = lane(config, catalog, sink, provider)
        try:
            assert prep.sweep() is True
        finally:
            prep.close()
        kinds = provider.kinds()
        assert kinds.count("caption") == 36 and kinds.count("names") == 2 and kinds.count("tags") == 3
        assert "caption" not in kinds[kinds.index("names") :], "no event is named before its photos are captioned"
        assert provider.peak == 3 and prep.flight.peak == 3, "three in flight, the cap"
        events = catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT)
        assert len(events) == 12 and all(row.text.startswith("Day ") and row.provider == "spark" for row in events)
        tags = catalog.ai_suggestions(kind=SUGGESTION_KIND_TAG)
        assert len(tags) == 72, "two tags on each of thirty-six photos, suggested and never applied"
        assert [fields["task"] for fields in sink.of("ai.authorize") if fields["task"] == "suggest"] == ["suggest"], "the gate was asked once for the round"
        named = [fields for fields in sink.of("suggest.item") if fields["outcome"] in ("named", "suggested")]
        assert len(named) == 12 + 72 and all("text" not in fields for fields in named), "the proposed words stay in the catalog, not the audit log"
        found = rows(catalog, "suggest", PREPARE_SUGGEST_ACCOUNT)
        assert len(found) == 1 and found[0].status == RUN_COMPLETE
        assert found[0].counts["events_named"] == 12 and found[0].counts["tags_suggested"] == 72 and found[0].counts["albums_suggested"] == 0
        assert [row.status for row in rows(catalog, "index")] == [RUN_COMPLETE]
        asked = len(provider.requests)
        assert prep.sweep(retry=False) is True and len(provider.requests) == asked, "nothing is asked twice"


def test_a_round_whose_requests_all_went_to_naming_events_still_goes_on_to_tag_the_photos(tmp_path: Path, monkeypatch) -> None:
    config = make_config(tmp_path, ai=True)
    provider = ScriptedProvider()
    monkeypatch.setattr(prepare._Suggest, "slice", 2)
    with Catalog(config.catalog_path) as catalog:
        many_events(catalog, config, 12)
        ai_profile(catalog, RecordingSink())
        prep = lane(config, catalog, RecordingSink(), provider)
        try:
            assert prep.sweep() is True
        finally:
            prep.close()
        assert provider.kinds().count("names") == 2, "the two requests of the first round went to naming the twelve events"
        assert len(catalog.ai_suggestions(kind=SUGGESTION_KIND_TAG)) == 72, "the photos are tagged in the rounds after it, not left for a later wake"


def test_a_question_the_model_could_not_answer_is_not_asked_again_until_a_setting_changes(tmp_path: Path) -> None:
    config = make_config(tmp_path, ai=True)
    changed = {"settings": False}

    def settings_changed() -> bool:
        flag, changed["settings"] = changed["settings"], False
        return flag

    class Quiet(ScriptedProvider):
        """Answers every question with valid JSON that names nothing and tags nothing."""

        def __call__(self, request, timeout):
            status, headers, raw = super().__call__(request, timeout)
            if self.requests[-1][0] in ("names", "tags"):
                body = json.loads(raw)
                kind = self.requests[-1][0]
                body["choices"][0]["message"]["content"] = json.dumps({"events": []} if kind == "names" else {"tags": []})
                raw = json.dumps(body).encode()
            return status, headers, raw

    provider = Quiet()
    with Catalog(config.catalog_path) as catalog:
        many_events(catalog, config, 2)
        ai_profile(catalog, RecordingSink())
        prep = lane(config, catalog, RecordingSink(), provider, settings=settings_changed)
        try:
            assert prep.sweep() is True
            first = [kind for kind in provider.kinds() if kind in ("names", "tags")]
            assert first.count("names") == 1 and first.count("tags") == 1
            assert prep.sweep(retry=False) is True
            assert [kind for kind in provider.kinds() if kind in ("names", "tags")] == first, "asked once, not on every wake"
            changed["settings"] = True
            assert prep.sweep(retry=False) is True
            assert [kind for kind in provider.kinds() if kind in ("names", "tags")] == first * 2, "an AI setting changed: asked again"
        finally:
            prep.close()


def test_a_gate_that_refuses_is_asked_again_only_after_a_wait_or_a_settings_change(tmp_path: Path) -> None:
    config, catalog, copies = library_with_ai(tmp_path, 4, cloud=True)
    clock = {"now": 1000.0}
    flag = {"settings": False}
    provider = ScriptedProvider()
    sink = RecordingSink()

    def settings_changed() -> bool:
        changed, flag["settings"] = flag["settings"], False
        return changed

    with catalog:
        profile = catalog.ai_profiles()[0]
        prep = lane(config, catalog, sink, provider, clock=lambda: clock["now"], settings=settings_changed)
        try:
            assert prep.sweep() is True
            assert provider.requests == [], "no authorization: nothing was sent"
            assert len(sink.of("index.refused")) == 2, "caption and embed refused, said once"
            assert len(sink.of("suggest.refused")) == 0, "naming waits behind the captions that are still to come, so it has not asked its own gate yet"
            assert rows(catalog, "index") == [], "nothing was done, so no row claims a pass ran"
            asked = len(sink.of("ai.authorize"))
            clock["now"] += 60
            assert prep.sweep(retry=False) is True
            assert len(sink.of("ai.authorize")) == asked, "a wake a minute later does not ask the gate again"
            # The owner authorizes: the settings wake makes the lane look again at once.
            grant_authorization(profile, "thumbnail", via="test", catalog=catalog, sink=RecordingSink())
            grant_authorization(profile, "metadata", via="test", catalog=catalog, sink=RecordingSink())
            flag["settings"] = True
            assert prep.sweep(retry=False) is True
            assert provider.kinds().count("caption") == 4 and len(catalog.ai_captions()) == 4
            assert [row.status for row in rows(catalog, "index")] == [RUN_COMPLETE]
        finally:
            prep.close()


def test_a_task_the_gate_refuses_is_held_on_its_own_while_the_other_task_goes_on_batch_after_batch(tmp_path: Path) -> None:
    config, catalog, copies = library_with_ai(tmp_path, 20, cloud=True)
    flag = {"settings": False}
    provider = ScriptedProvider()
    sink = RecordingSink()

    def settings_changed() -> bool:
        changed, flag["settings"] = flag["settings"], False
        return changed

    with catalog:
        profile = catalog.ai_profiles()[0]
        grant_authorization(profile, "metadata", via="test", catalog=catalog, sink=RecordingSink())
        prep = lane(config, catalog, sink, provider, settings=settings_changed)
        try:
            assert prep.sweep() is True
            assert len(catalog.ai_embeddings()) == 20, "every batch was embedded although the captions are refused"
            assert "caption" not in provider.kinds() and catalog.ai_captions() == {}
            asked = [fields["task"] for fields in sink.of("ai.authorize")]
            assert asked.count("caption") == 1 and len(sink.of("index.refused")) == 1, "the refused task was asked of the gate once, not once per batch"
            grant_authorization(profile, "thumbnail", via="test", catalog=catalog, sink=RecordingSink())
            flag["settings"] = True
            assert prep.sweep(retry=False) is True
            assert provider.kinds().count("caption") == 20 and len(catalog.ai_captions()) == 20, "an authorization change brings the captions back"
        finally:
            prep.close()


def test_a_refusal_is_waited_out_and_then_asked_again(tmp_path: Path) -> None:
    config, catalog, _copies = library_with_ai(tmp_path, 2, cloud=True)
    clock = {"now": 0.0}
    sink = RecordingSink()
    with catalog:
        prep = lane(config, catalog, sink, ScriptedProvider(), clock=lambda: clock["now"])
        try:
            prep.sweep()
            first = len(sink.of("ai.authorize"))
            assert first > 0
            clock["now"] = prepare.AI_REFUSED_SECONDS - 1
            prep.sweep(retry=False)
            assert len(sink.of("ai.authorize")) == first
            clock["now"] = prepare.AI_REFUSED_SECONDS + 1
            prep.sweep(retry=False)
            assert len(sink.of("ai.authorize")) == 2 * first, "asked again after the wait"
        finally:
            prep.close()


def test_three_requests_in_a_row_that_fail_leave_the_provider_alone_for_a_while(tmp_path: Path) -> None:
    config, catalog, _copies = library_with_ai(tmp_path, 8)
    clock = {"now": 0.0}
    provider = ScriptedProvider(status=503, error_text="busy, with its own words")
    sink = RecordingSink()
    with catalog:
        prep = lane(config, catalog, sink, provider, clock=lambda: clock["now"])
        try:
            assert prep.sweep() is True
            sent = len(provider.requests)
            captions = provider.kinds().count("caption")
            assert 3 <= captions <= 3 + prep.flight.width - 1, "three failures end the batch; at most the lookahead was already out"
            assert [row.status for row in rows(catalog, "index")] == [RUN_INCOMPLETE]
            assert "busy, with its own words" not in json.dumps(sink.events)
            prep.sweep(retry=False)
            assert len(provider.requests) == sent, "left alone: a dead endpoint is not hit on every wake"
            clock["now"] = prepare.AI_FAILED_SECONDS + 1
            prep.sweep(retry=False)
            assert len(provider.requests) > sent, "and tried again after the wait"
        finally:
            prep.close()


def test_a_stop_ends_the_lanes_sweep_within_a_request_and_the_next_sweep_finishes_without_repeating_any(tmp_path: Path) -> None:
    config, catalog, _copies = library_with_ai(tmp_path, 8)
    provider = ScriptedProvider(delay=0.05)
    stop = threading.Event()
    sink = RecordingSink()
    with catalog:
        prep = lane(config, catalog, sink, provider)
        try:
            timer = threading.Timer(0.12, stop.set)
            timer.start()
            with stopping_with(stop):
                assert prep.sweep() is False
            made = len(catalog.ai_captions())
            assert 0 < made < 8, "stopped part way, every caption already answered is kept"
            assert [row.status for row in rows(catalog, "index")] == ["stopped"]
            assert prep.sweep(retry=True) is True
            assert len(catalog.ai_captions()) == 8 and len(catalog.ai_embeddings()) == 8
            captioned = [fields["file_id"] for fields in sink.of("index.item") if fields["outcome"] == "captioned"]
            assert len(captioned) == len(set(captioned)) == 8, "no photo was captioned twice"
        finally:
            prep.close()


def test_the_lane_never_touches_what_the_local_lane_owns(tmp_path: Path) -> None:
    config, catalog, _copies = library_with_ai(tmp_path, 3, thumbnails=False)
    with catalog:
        prep = lane(config, catalog, RecordingSink(), ScriptedProvider())
        try:
            assert [stage.name for stage in prep.stages] == ["index", "suggest"]
            assert prep.sweep() is True
            assert len(catalog.runs_for(PREPARE_ACCOUNT, "albums")) == 0, "no book years"
            assert catalog.ai_captions() == {}, "and a photo with no thumbnail is left alone, not captioned from nothing"
            prep.serve()
        finally:
            prep.close()
        assert semantic.INDEX_BATCH == prepare.SLICE_INDEX


def test_the_lane_does_not_scan_the_library_folder_or_close_the_local_lanes_scan_row(tmp_path: Path) -> None:
    """Decisions 053 and 054: the folder scan and its run row are the local lane's. The AI lane walks nothing and closes nothing of it."""
    config, catalog, _copies = library_with_ai(tmp_path, 3)
    with catalog:
        scan_row = catalog.start_run(account=prepare.LIBRARY_SOURCE, period="library folder", kind="library")
        sink = RecordingSink()
        prep = lane(config, catalog, sink, ScriptedProvider())
        try:
            assert prep.look_at_library() is False
            assert prep.sweep() is True
            assert [fields for _name, fields in sink.events if fields.get("pass") == "library"] == [], "no scan was run or logged"
            row = catalog.last_run(prepare.LIBRARY_SOURCE, "library")
            assert row is not None and row.id == scan_row and row.status == RUN_INCOMPLETE and row.finished_at is None, (
                "a scan the local lane has open is left open"
            )
        finally:
            prep.close()


def test_events_are_not_named_while_captioning_is_on_hold_and_are_named_with_their_captions_once_it_recovers(tmp_path: Path) -> None:
    """External review: a name made from no caption is kept for good, so a temporary caption hold must not let naming go ahead."""
    config = make_config(tmp_path, ai=True)
    clock = {"now": 0.0}
    provider = ScriptedProvider()
    provider.fail_kinds = {"caption"}
    with Catalog(config.catalog_path) as catalog:
        dated(catalog, config, 6, make_thumbnails=True)
        ai_profile(catalog, RecordingSink())
        prep = lane(config, catalog, RecordingSink(), provider, clock=lambda: clock["now"])
        try:
            prep.sweep()
            assert provider.kinds().count("caption") >= 3 and "names" not in provider.kinds(), "captioning failed: no event is named from nothing"
            assert [row.text for row in catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT)] == [""], "the event is waiting, unnamed"
            clock["now"] += 10
            prep.sweep(retry=False)
            assert "names" not in provider.kinds(), "still on hold: still waiting"

            provider.fail_kinds = set()
            clock["now"] += prepare.AI_FAILED_SECONDS + 1
            prep.sweep(retry=True)
            kinds = provider.kinds()
            assert kinds.count("names") == 1 and kinds.index("names") > max(i for i, kind in enumerate(kinds) if kind == "caption")
            asked = next(texts[0] for kind, texts in provider.requests if kind == "names")
            assert "two children on a beach" in asked, "the name was asked for with the photos' captions"
            assert [row.text for row in catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT)] == ["Day 0"]
        finally:
            prep.close()


def test_a_caption_task_the_gate_refused_keeps_naming_waiting_while_the_search_vectors_go_on(tmp_path: Path) -> None:
    """Metadata is authorized, thumbnails are not: embeddings and the gate for names are open, captions are refused."""
    config, catalog, _copies = library_with_ai(tmp_path, 4, cloud=True)
    provider = ScriptedProvider()
    with catalog:
        profile = catalog.ai_profiles()[0]
        grant_authorization(profile, "metadata", via="test", catalog=catalog, sink=RecordingSink())
        prep = lane(config, catalog, RecordingSink(), provider)
        try:
            prep.sweep()
            assert provider.kinds().count("embed") >= 1 and len(catalog.ai_embeddings()) == 4, "the allowed task goes on"
            assert provider.kinds().count("caption") == 0 and "names" not in provider.kinds(), "captions are still to come: no name is made without them"
            grant_authorization(profile, "thumbnail", via="test", catalog=catalog, sink=RecordingSink())
            prep.forget_memory()
            prep.sweep(retry=True)
            assert provider.kinds().count("caption") == 4 and provider.kinds().count("names") == 1
        finally:
            prep.close()


def test_the_background_candidate_pass_logs_no_event_name_even_for_an_event_the_owner_decided(tmp_path: Path) -> None:
    """External review: a grown event is covered by the owner's decision, and the console line carried that decision's text."""
    from photoflow.suggest import accept_suggestion

    config = make_config(tmp_path, ai=False)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        dated(catalog, config, 4, make_thumbnails=True)
        epoch = {"n": 0}
        prep = lane(config, catalog, sink, ScriptedProvider(), thumbnail_epoch=lambda: epoch["n"])
        try:
            prep.sweep()
            event = catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT)[0]
            accept_suggestion(config, suggestion_id=event.id, catalog=catalog, sink=RecordingSink(), stream=io.StringIO(), name="Grandma's secret party")
            dated(catalog, config, 2, start=4, make_thumbnails=True)  # the burst grows: a new member set, a new key
            epoch["n"] += 1
            prep.sweep(retry=False)
        finally:
            prep.close()
        covered = [fields for fields in sink.of("suggest.item") if fields["outcome"] == "covered"]
        assert len(covered) == 1 and covered[0]["decided_state"] == "accepted" and "decided_text" not in covered[0]
        assert "Grandma" not in json.dumps(sink.events)


# ----------------------------------------------------------------------
# The consent gate holds for the whole round, not only at its start
# ----------------------------------------------------------------------


def revoking(config, profile_kind: str, *, on: str, count: int = 1, ai_off: bool = False):
    """A hook for `ScriptedProvider.on_request`: when the `count`th `on` request arrives, the owner revokes `profile_kind` from another connection."""

    def hook(kind: str, arrived: int) -> None:
        if kind != on or arrived != count:
            return
        with Catalog(config.catalog_path) as other:
            if ai_off:
                other.set_ai_enabled(False)
            else:
                from photoflow.providers import revoke_authorization

                revoke_authorization(other.ai_profiles()[0], profile_kind, via="test", catalog=other, sink=RecordingSink())

    return hook


def authorized_cloud_library(tmp_path: Path, count: int, *, events: bool = False):
    config, catalog, copies = library_with_ai(tmp_path, count, cloud=True) if not events else (None, None, None)
    if events:
        config = make_config(tmp_path, ai=True)
        config = replace(config, ai=AiConfig(enabled=True, preferred={"caption": "spark", "embed": "spark", "suggest": "spark"}))
        catalog = Catalog(config.catalog_path)
        copies = many_events(catalog, config, 12)
        ai_profile(catalog, RecordingSink(), cloud=True)
    profile = catalog.ai_profiles()[0]
    for kind in ("thumbnail", "metadata"):
        grant_authorization(profile, kind, via="test", catalog=catalog, sink=RecordingSink())
    return config, catalog, copies


def test_a_revocation_stops_the_captions_before_the_next_request_and_the_answers_out_are_not_recorded(tmp_path: Path) -> None:
    config, catalog, _copies = authorized_cloud_library(tmp_path, 9)
    provider = ScriptedProvider(delay=0.05)
    provider.on_request = revoking(config, "thumbnail", on="caption")
    sink = RecordingSink()
    with catalog:
        prep = lane(config, catalog, sink, provider)
        try:
            prep.sweep()
        finally:
            prep.close()
        assert 1 <= provider.kinds().count("caption") <= 3, "only the requests already out when it was revoked; none after"
        assert catalog.ai_captions() == {}, "and their answers were not recorded"
        assert [fields["task"] for fields in sink.of("index.refused")] == ["caption"], "the refusal is audited once"
        assert len(catalog.ai_embeddings()) == 9, "the task that is still authorized goes on"


def test_a_revocation_stops_the_embeddings_before_the_request_and_drops_an_answer_that_was_out(tmp_path: Path) -> None:
    config, catalog, _copies = authorized_cloud_library(tmp_path / "before", 6)
    provider = ScriptedProvider()
    provider.on_request = revoking(config, "metadata", on="caption")
    with catalog:
        prep = lane(config, catalog, RecordingSink(), provider)
        try:
            prep.sweep()
        finally:
            prep.close()
        assert "embed" not in provider.kinds(), "revoked while captions were out: the embeddings request never leaves"
        assert len(catalog.ai_captions()) == 6, "captions are a different authorization and go on"

    config, catalog, _copies = authorized_cloud_library(tmp_path / "during", 6)
    provider = ScriptedProvider()
    provider.on_request = revoking(config, "metadata", on="embed")
    with catalog:
        prep = lane(config, catalog, RecordingSink(), provider)
        try:
            prep.sweep()
        finally:
            prep.close()
        assert provider.kinds().count("embed") == 1 and catalog.ai_embeddings() == {}, "the answer that was out is not recorded"


def test_a_revocation_stops_the_naming_after_the_request_in_hand_and_the_tags_never_start(tmp_path: Path) -> None:
    config, catalog, _copies = authorized_cloud_library(tmp_path, 0, events=True)
    provider = ScriptedProvider()
    sink = RecordingSink()
    with catalog:
        prep = lane(config, catalog, sink, provider, in_flight=1)
        try:
            provider.on_request = revoking(config, "metadata", on="names")
            prep.sweep()
        finally:
            prep.close()
        assert provider.kinds().count("names") == 1, "the second naming request never left"
        assert "tags" not in provider.kinds()
        assert [row.text for row in catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT)] == [""] * 12, "the answer that was out is not recorded"
        assert len(sink.of("suggest.refused")) == 1


def test_a_revocation_stops_the_tags_after_the_request_in_hand_and_records_nothing_from_it(tmp_path: Path) -> None:
    config, catalog, _copies = authorized_cloud_library(tmp_path, 0, events=True)
    provider = ScriptedProvider()
    with catalog:
        prep = lane(config, catalog, RecordingSink(), provider, in_flight=1)
        try:
            provider.on_request = revoking(config, "metadata", on="tags")
            prep.sweep()
        finally:
            prep.close()
        assert provider.kinds().count("names") == 2 and provider.kinds().count("tags") == 1, "no tags request after the revocation"
        assert catalog.ai_suggestions(kind=SUGGESTION_KIND_TAG) == []


def test_switching_ai_off_while_a_round_runs_stops_every_task_before_its_next_request(tmp_path: Path) -> None:
    config, catalog, _copies = authorized_cloud_library(tmp_path, 9)
    provider = ScriptedProvider(delay=0.05)
    provider.on_request = revoking(config, "thumbnail", on="caption", ai_off=True)
    with catalog:
        prep = lane(config, catalog, RecordingSink(), provider)
        try:
            prep.sweep()
        finally:
            prep.close()
        assert provider.kinds().count("caption") <= 3 and "embed" not in provider.kinds() and "names" not in provider.kinds()
        assert catalog.ai_captions() == {} and catalog.ai_embeddings() == {}


def test_a_local_profile_is_not_stopped_by_the_recheck(tmp_path: Path) -> None:
    config, catalog, _copies = library_with_ai(tmp_path, 4)
    provider = ScriptedProvider()
    with catalog:
        prep = lane(config, catalog, RecordingSink(), provider)
        try:
            prep.sweep()
        finally:
            prep.close()
        assert len(catalog.ai_captions()) == 4 and len(catalog.ai_embeddings()) == 4
