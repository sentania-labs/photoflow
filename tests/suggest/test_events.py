"""The queue bound, decisions, count guards and local-only picker, on synthetic data."""

import json
from dataclasses import asdict
from datetime import date, timedelta

import pytest
from test_suggest import make_config, placed

from photoflow.catalog import Catalog
from photoflow.events import Day, EventQuery, EventRequest, act, read_events, rebuild
from photoflow.places import nearby_town


def plant_days(catalog, count=40):
    for n in range(count):
        d = Day(
            (date(2026, 1, 1) + timedelta(days=n)).isoformat(),
            tuple(range(n * 20 + 1, n * 20 + 21)),
        )
        catalog.conn.execute(
            "INSERT INTO event_days VALUES (?, ?)", (d.day, json.dumps(asdict(d)))
        )
        catalog.conn.execute(
            "INSERT INTO event_occasions (key,days,reason,category,score) VALUES (?,?,? ,?,?)",
            (
                d.day,
                json.dumps([d.day]),
                "A big day",
                ["big", "trip", "people", "keep"][n % 4],
                count - n,
            ),
        )
    catalog.conn.execute("INSERT INTO event_settings VALUES ('ready','true')")


def test_initial_queue_is_varied_and_capped_and_refills_gradually(tmp_path):
    with Catalog(tmp_path / "c.sqlite") as c:
        plant_days(c, 3075)
        first = act(None, c, EventRequest("tick"), now=1000)
        assert len(first.occasions) == 14
        assert {o.category for o in first.occasions} == {
            "big",
            "trip",
            "people",
            "keep",
        }
        o = first.occasions[0]
        result = act(
            None, c, EventRequest("dismiss", keys=(o.key,), expected=o.ids), now=1001
        )
        assert len(result.occasions) == 13
        assert len(act(None, c, EventRequest("tick"), now=1050).occasions) == 13
        later = act(None, c, EventRequest("tick"), now=1062)
        assert len(later.occasions) == 14 and o.key not in {
            o.key for o in later.occasions
        }
        assert len(read_events(None, c).occasions) == 14
        restored = act(None, c, EventRequest("undo", token=result.undo), now=1070)
        assert len(restored.occasions) == 14
        assert o.key in {o.key for o in restored.occasions}


def test_name_join_exact_photos_and_undo_survives_reopen(tmp_path):
    path = tmp_path / "c.sqlite"
    with Catalog(path) as c:
        plant_days(c)
        v = act(None, c, EventRequest("tick"), now=1000)
        o = v.occasions[0]
        d = read_events(None, c, EventQuery(key=o.key)).neighbors[-1]
        expected = tuple(sorted(set(o.ids + d.ids)))
        with pytest.raises(ValueError, match="photos have changed"):
            act(
                None,
                c,
                EventRequest(
                    "name", keys=(o.key,), days=(d.day,), expected=o.ids, name="Picnic"
                ),
            )
        made = act(
            None,
            c,
            EventRequest(
                "name", keys=(o.key,), days=(d.day,), expected=expected, name="Picnic"
            ),
        )
        a = c.album_by_name("Picnic", "event")
        assert tuple(c.album_member_ids(a.id)) == expected
        assert len(read_events(None, c, EventQuery("saved")).occasions) == 1
        token = made.undo
    with Catalog(path) as c:
        act(None, c, EventRequest("undo", token=token))
        assert c.album_by_name("Picnic", "event") is None
        with pytest.raises(ValueError, match="already been undone"):
            act(None, c, EventRequest("undo", token=token))


def test_manual_day_and_remove_event_preserve_photos_and_undo(tmp_path):
    with Catalog(tmp_path / "c.sqlite") as c:
        plant_days(c)
        d = read_events(None, c, EventQuery("calendar", month="2026-01")).calendar[0]
        made = act(
            None,
            c,
            EventRequest(
                "name", days=(d.day,), expected=d.ids, name="Ordinary but special"
            ),
        )
        saved = read_events(None, c, EventQuery("saved")).occasions[0]
        removed = act(
            None, c, EventRequest("remove", keys=(saved.key,), expected=saved.ids)
        )
        assert c.albums("event") == []
        act(None, c, EventRequest("undo", token=removed.undo))
        assert tuple(c.album_member_ids(c.albums("event")[0].id)) == d.ids
        assert made.undo != removed.undo


@pytest.mark.parametrize("action", ["remove", "rename", "split"])
def test_undo_rejects_reused_album_name_without_losing_either_event(tmp_path, action):
    with Catalog(tmp_path / "catalog.sqlite") as c:
        plant_days(c, 3)
        days = read_events(None, c, EventQuery("calendar", month="2026-01")).calendar
        act(None, c, EventRequest("name", days=tuple(d.day for d in days[:2]),
                                 expected=tuple(i for d in days[:2] for i in d.ids), name="Picnic"))
        original = read_events(None, c, EventQuery("saved")).occasions[0]
        changed = act(None, c, EventRequest(action, keys=(original.key,),
                                           expected=original.ids, name="Old picnic"))
        act(None, c, EventRequest("name", days=(days[2].day,),
                                 expected=days[2].ids, name="Picnic"))
        newer = c.album_by_name("Picnic", "event")
        before = list(c.conn.iterdump())
        with pytest.raises(ValueError, match="name"):
            act(None, c, EventRequest("undo", token=changed.undo))
        assert list(c.conn.iterdump()) == before
        assert tuple(c.album_member_ids(newer.id)) == days[2].ids
        # A conflict must leave Undo usable after the newer event is renamed.
        saved = next(o for o in read_events(None, c, EventQuery("saved")).occasions
                     if o.album == newer.id)
        act(None, c, EventRequest("rename", keys=(saved.key,), expected=saved.ids,
                                 name="Later picnic"))
        act(None, c, EventRequest("undo", token=changed.undo))
        assert c.album_by_name("Picnic", "event").id == original.album
        assert tuple(c.album_member_ids(original.album)) == original.ids
        assert tuple(c.album_member_ids(newer.id)) == days[2].ids


@pytest.mark.parametrize("next_action", ["undo", "refill"])
def test_long_trip_split_survives_rebuild_with_hidden_days(tmp_path, next_action):
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as c:
        for offset in range(60):
            day = date(2026, 4, 1) + timedelta(days=offset)
            position = (41.88, -87.63) if offset < 40 else (39.74, -104.99)
            for n in range(3):
                placed(c, config, f"{offset}-{n}.jpg", f"{day}T12:{n:02}:00",
                       position=position)
        rebuild(config, c, now=1000)
        trip = next(o for o in read_events(config, c).occasions if len(o.days) == 20)
        split = act(config, c, EventRequest("split", keys=(trip.key,), expected=trip.ids), now=1001)
        assert len(split.occasions) == 14
        rebuild(config, c, now=1002)
        if next_action == "undo":
            act(config, c, EventRequest("undo", token=split.undo), now=1003)
            restored = read_events(config, c, EventQuery(key=trip.key)).selected
            assert restored.ids == trip.ids and len(restored.days) == 20
            return
        expected = {d.day for d in trip.days}
        seen = set()
        now = 1003
        for _ in range(40):
            queue = read_events(config, c).occasions
            assert len(queue) <= 14
            seen.update(o.key for o in queue if o.key in expected)
            if seen == expected or not queue:
                break
            occasion = queue[0]
            act(config, c, EventRequest("dismiss", keys=(occasion.key,), expected=occasion.ids), now=now)
            now += 61
            act(config, c, EventRequest("tick"), now=now)
        assert seen == expected


def test_word_removal_is_remembered_and_reversible(tmp_path):
    with Catalog(tmp_path / "c.sqlite") as c:
        row = c.record_ai_suggestion(kind="tag", key="tag:1:dog", text="dog", file_id=1)
        c.apply_generated_tag(row.id)
        result = act(None, c, EventRequest("word-remove", file_id=1, value="dog"))
        assert not c.tags_of_file(1) and c.ai_suggestion(row.id).state == "declined"
        act(None, c, EventRequest("undo", token=result.undo))
        assert (
            c.tags_of_file(1) == ("dog",)
            and c.ai_suggestion(row.id).state == "accepted"
        )


def test_v26_migration_creates_event_storage_and_applies_only_open_words(tmp_path):
    path = tmp_path / "c.sqlite"
    with Catalog(path) as c:
        row = c.record_ai_suggestion(
            kind="tag", key="tag:1:beach", text="beach", file_id=1
        )
        for table in ("event_days", "event_occasions", "event_settings", "event_undo"):
            c.conn.execute(f"DROP TABLE {table}")
        c.conn.execute("DELETE FROM schema_version WHERE version > 26")
        c.conn.execute("INSERT INTO schema_version VALUES (26)")
    with Catalog(path) as c:
        assert c.schema_version == 29
        assert c.tags_of_file(1) == ("beach",)
        assert c.ai_suggestion(row.id).state == "accepted"
        assert not read_events(None, c).ready
    assert path.with_name(path.name + ".bak-v26").exists()


def test_picker_uses_cached_locations_for_trips_and_keeps_ordinary_days_quiet(tmp_path):
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as c:
        for day in range(1, 13):
            position = (41.88, -87.63) if day < 10 else (39.74, -104.99)
            for n in range(3):
                placed(
                    c,
                    config,
                    f"{day}-{n}.jpg",
                    f"2026-06-{day:02}T12:{n:02}:00",
                    position=position,
                )
        rebuild(config, c, now=1000)
        view = read_events(config, c)
        assert len(view.occasions) == 1
        trip = view.occasions[0]
        assert len(trip.days) == 3 and trip.count == 9
        assert trip.days[0].place == "Near Denver"
        result = act(
            config,
            c,
            EventRequest("split", keys=(trip.key,), expected=trip.ids),
            now=1001,
        )
        assert len(result.occasions) == 3
        rebuild(config, c, now=1002)
        assert len(read_events(config, c).occasions) == 3
        day = result.occasions[0]
        named = act(
            config,
            c,
            EventRequest(
                "name", days=(day.days[0].day,), expected=day.ids, name="One day"
            ),
            now=1002,
        )
        assert [a.name for a in c.albums("event")] == ["One day"]
        act(config, c, EventRequest("undo", token=named.undo), now=1002)
        act(config, c, EventRequest("undo", token=result.undo), now=1003)
        assert len(read_events(config, c).occasions) == 1


def test_offline_towns_have_distance_limit_and_validate_coordinates():
    assert nearby_town(41.88, -87.63) == "Chicago"
    assert nearby_town(0, -140) is None
    assert nearby_town(91, 0) is None


def test_event_membership_changes_guard_selection_and_undo_preserves_bytes(tmp_path):
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as c:
        a = placed(c, config, "first.jpg", "2026-03-08T10:00:00")
        b = placed(c, config, "second.jpg", "2026-03-09T10:00:00")
        rebuild(config, c)
        act(
            config,
            c,
            EventRequest("name", days=("2026-03-08",), expected=(a,), name="Sunday"),
        )
        album = c.albums("event")[0]
        from pathlib import Path

        before = {i: Path(c.copy_by_id(i).path).read_bytes() for i in (a, b)}
        changed = act(
            config, c, EventRequest("members-add", token=album.id, expected=(b,))
        )
        assert c.album_member_ids(album.id) == [a, b]
        assert changed.message.startswith("Added 1 photo to Sunday.")
        act(config, c, EventRequest("undo", token=changed.undo))
        assert c.album_member_ids(album.id) == [a]
        with pytest.raises(ValueError, match="selected photos have changed"):
            act(
                config,
                c,
                EventRequest("members-remove", token=album.id, expected=(a, b)),
            )
        assert c.album_member_ids(album.id) == [a]
        removed = act(
            config, c, EventRequest("members-remove", token=album.id, expected=(a,))
        )
        assert c.album_member_ids(album.id) == []
        assert removed.message.startswith("Took 1 photo out of Sunday.")
        empty = read_events(config, c, EventQuery("saved")).occasions[0]
        renamed = act(
            config, c, EventRequest("rename", keys=(empty.key,), name="Empty Sunday")
        )
        assert c.album(album.id).name == "Empty Sunday"
        deleted = act(config, c, EventRequest("remove", keys=(empty.key,)))
        assert c.album(album.id) is None
        act(config, c, EventRequest("undo", token=deleted.undo))
        act(config, c, EventRequest("undo", token=renamed.undo))
        act(config, c, EventRequest("undo", token=removed.undo))
        assert c.album_member_ids(album.id) == [a]
        assert {i: Path(c.copy_by_id(i).path).read_bytes() for i in (a, b)} == before


def test_bulk_dismissal_is_one_recoverable_group(tmp_path):
    with Catalog(tmp_path / "c.sqlite") as c:
        plant_days(c)
        initial = act(None, c, EventRequest("tick"), now=1000)
        keys = tuple(o.key for o in initial.occasions)
        ids = tuple(sorted({i for o in initial.occasions for i in o.ids}))
        act(None, c, EventRequest("dismiss", keys=keys, expected=ids), now=1001)
        dismissed = read_events(None, c, EventQuery("dismissed"))
        assert len(dismissed.occasions) == 1
        group = dismissed.occasions[0]
        assert set(group.keys) == set(keys) and group.count == len(ids)
        restored = act(
            None,
            c,
            EventRequest("restore", keys=group.keys, expected=group.ids),
            now=1002,
        )
        assert len(restored.occasions) == 14


def test_saved_several_days_can_split_back_and_undo_restores_the_named_album(tmp_path):
    with Catalog(tmp_path / "catalog.sqlite") as c:
        plant_days(c, 2)
        days = read_events(None, c, EventQuery("calendar", month="2026-01")).calendar
        ids = tuple(i for d in days for i in d.ids)
        act(
            None,
            c,
            EventRequest(
                "name", days=tuple(d.day for d in days), expected=ids, name="Weekend"
            ),
        )
        saved = read_events(None, c, EventQuery("saved")).occasions[0]
        result = act(
            None, c, EventRequest("split", keys=(saved.key,), expected=saved.ids)
        )
        assert not c.albums("event")
        assert {o.key for o in result.occasions} == {d.day for d in days}
        act(None, c, EventRequest("undo", token=result.undo))
        restored = read_events(None, c, EventQuery("saved")).occasions[0]
        assert restored.name == "Weekend" and restored.ids == saved.ids


def test_name_refuses_new_photos_even_before_the_background_picker_refreshes(tmp_path):
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as c:
        a = placed(c, config, "before.jpg", "2026-03-08T10:00:00")
        rebuild(config, c)
        b = placed(c, config, "arrived.jpg", "2026-03-08T11:00:00")
        with pytest.raises(ValueError, match="photos have changed"):
            act(
                config,
                c,
                EventRequest(
                    "name", days=("2026-03-08",), expected=(a,), name="Sunday"
                ),
            )
        assert not c.albums("event")
        rebuild(config, c)
        act(
            config,
            c,
            EventRequest("name", days=("2026-03-08",), expected=(a, b), name="Sunday"),
        )
        assert c.album_member_ids(c.albums("event")[0].id) == [a, b]


def test_saved_event_remains_visible_if_its_days_leave_the_picker(tmp_path):
    with Catalog(tmp_path / "catalog.sqlite") as c:
        plant_days(c, 1)
        day = read_events(None, c, EventQuery("calendar", month="2026-01")).calendar[0]
        act(
            None,
            c,
            EventRequest(
                "name", days=(day.day,), expected=day.ids, name="Remember this"
            ),
        )
        c.conn.execute("DELETE FROM event_days")
        saved = read_events(None, c, EventQuery("saved")).occasions[0]
        assert saved.name == "Remember this" and saved.ids == day.ids
