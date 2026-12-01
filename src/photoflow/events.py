"""Local occasion picker, bounded persistent queue and reversible album decisions.

Only cached metadata is read. Neither the picker nor place lookup contacts a
provider or opens originals. Mutations run on the existing preparation lane.
"""

from __future__ import annotations

import json
import math
import time
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from statistics import median

from photoflow.catalog import Catalog
from photoflow.places import nearby_town
from photoflow.suggest import _instant, _zone, haversine_km
from photoflow.thumbnails import ThumbnailCache, thumbnails_root_for

QUEUE_LIMIT = 14
REFILL_SECONDS = 60


@dataclass(frozen=True)
class Day:
    day: str
    ids: tuple[int, ...]
    pictures: tuple[str, ...] = ()
    people: tuple[str, ...] = ()
    position: tuple[float, float] | None = None
    place: str = ""
    videos: int = 0
    start: str = ""
    end: str = ""
    reason: str = "An ordinary day. It can still be an event."


@dataclass(frozen=True)
class Occasion:
    key: str
    days: tuple[Day, ...]
    reason: str
    category: str = "day"
    name: str = ""
    album: int | None = None
    shown: float = 0
    guess: str = ""
    keys: tuple[str, ...] = ()

    @property
    def ids(self):
        return tuple(sorted({i for day in self.days for i in day.ids}))

    @property
    def count(self):
        return len(self.ids)

    @property
    def title(self):
        if self.name:
            return self.name
        first = date.fromisoformat(self.days[0].day)
        if len(self.days) == 1:
            return first.strftime("%A %d %B %Y")
        return f"{first:%d %B} to {date.fromisoformat(self.days[-1].day):%d %B %Y}"


@dataclass(frozen=True)
class EventQuery:
    view: str = "queue"
    key: str = ""
    month: str = ""
    offset: int = 0


@dataclass(frozen=True)
class EventRequest:
    action: str
    keys: tuple[str, ...] = ()
    days: tuple[str, ...] = ()
    expected: tuple[int, ...] = ()
    name: str = ""
    token: int | None = None
    file_id: int | None = None
    value: str = ""
    query: EventQuery = field(default_factory=EventQuery)

    @property
    def label(self):
        return "Update events"


@dataclass(frozen=True)
class EventsView:
    query: EventQuery
    occasions: tuple[Occasion, ...] = ()
    selected: Occasion | None = None
    neighbors: tuple[Day, ...] = ()
    calendar: tuple[Day, ...] = ()
    counts: dict = field(default_factory=dict)
    settings: dict = field(default_factory=dict)
    ready: bool = False
    message: str = ""
    undo: int | None = None


def _day(raw):
    data = json.loads(raw) if isinstance(raw, str) else raw
    for key in ("ids", "pictures", "people"):
        data[key] = tuple(data.get(key, ()))
    if data.get("position") is not None:
        data["position"] = tuple(data["position"])
    return Day(**data)


def settings(catalog):
    row = catalog.conn.execute(
        "SELECT value FROM event_settings WHERE key = 'picker'"
    ).fetchone()
    return (
        json.loads(row[0])
        if row
        else {"holidays": "US", "sensitivity": 3, "home": None}
    )


def _setting(catalog, key, default=None):
    row = catalog.conn.execute(
        "SELECT value FROM event_settings WHERE key = ?", (key,)
    ).fetchone()
    return json.loads(row[0]) if row else default


def _set(catalog, key, value):
    catalog.conn.execute(
        "INSERT OR REPLACE INTO event_settings VALUES (?, ?)", (key, json.dumps(value))
    )


def _holiday(d):
    fixed = {
        (1, 1): "New Year's Day",
        (7, 4): "Fourth of July",
        (10, 31): "Halloween",
        (12, 25): "Christmas",
    }
    if (d.month, d.day) in fixed:
        return fixed[d.month, d.day]
    if d.month == 11 and d.weekday() == 3 and 22 <= d.day <= 28:
        return "Thanksgiving"
    if d.weekday() == 6 and (
        (d.month == 5 and 8 <= d.day <= 14) or (d.month == 6 and 15 <= d.day <= 21)
    ):
        return "Mother's Day" if d.month == 5 else "Father's Day"
    # Gregorian Easter, Meeus/Jones/Butcher arithmetic.
    a, b, c = d.year % 19, d.year // 100, d.year % 100
    h = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    l = (32 + 2 * (b % 4) + 2 * (c // 4) - h - c % 4) % 7
    m = (a + 11 * h + 22 * l) // 451
    n = h + l - 7 * m + 114
    return "Easter" if (d.month, d.day) == (n // 31, n % 31 + 1) else ""


def _eligible_photos(config, catalog):
    from photoflow.browser import items_from_rows

    zone = _zone(config)
    for item in items_from_rows(catalog.browser_rows(), zone):
        if (
            not item.placed
            or item.set_aside
            or item.needs_review
            or item.kind in ("screenshot", "document")
        ):
            continue
        moment = _instant(item.chosen, zone)
        if moment is None:
            continue
        yield moment, item


def rebuild(config, catalog: Catalog, *, now=None):
    """Reconsider days in the background; preserve every owner decision and shown card."""
    now = time.time() if now is None else now
    opts = settings(catalog)
    cache = ThumbnailCache(thumbnails_root_for(config))
    groups = defaultdict(list)
    people = catalog.file_people_names()
    for moment, item in _eligible_photos(config, catalog):
        groups[moment.date().isoformat()].append((moment, item))
    days = []
    for key, pairs in sorted(groups.items()):
        pairs.sort(key=lambda p: (p[0], p[1].file_id))
        items = [p[1] for p in pairs]
        # Three locations spread across the day keep the first read bounded.
        # A day and home are always described as guesses, never exact boundaries.
        gps = []
        for index in sorted({0, len(items) // 2, len(items) - 1}):
            item = items[index]
            facts = cache.facts(item.file_id, item.sha256)
            if facts and facts.latitude is not None and facts.longitude is not None:
                gps.append((facts.latitude, facts.longitude))
        position = (
            (median(p[0] for p in gps), median(p[1] for p in gps)) if gps else None
        )
        town = nearby_town(*position) if position else None
        sample = sorted({round(i * (len(items) - 1) / 7) for i in range(8)})
        days.append(
            Day(
                key,
                tuple(i.file_id for i in items),
                tuple(
                    str(cache.path_for(items[i].file_id, items[i].sha256, "grid"))
                    for i in sample
                ),
                tuple(sorted({n for i in items for n in people.get(i.file_id, ())})),
                position,
                f"Near {town}" if town else "",
                sum(i.video for i in items),
                pairs[0][0].strftime("%I:%M %p"),
                pairs[-1][0].strftime("%I:%M %p"),
            )
        )
    usual = median(len(d.ids) for d in days) if days else 1
    homes = {}
    for year in {d.day[:4] for d in days}:
        located = [d for d in days if d.day.startswith(year) and d.position]
        bins = Counter(
            (round(d.position[0], 1), round(d.position[1], 1)) for d in located
        )
        if bins and bins.most_common(1)[0][1] >= 3:
            homes[year] = bins.most_common(1)[0][0]
    repeated = Counter(d.day[5:] for d in days if len(d.ids) >= usual * 2)
    chosen = []
    for d in days:
        home = opts.get("home") or homes.get(d.day[:4])
        away = bool(home and d.position and haversine_km(tuple(home), d.position) >= 80)
        holiday = (
            _holiday(date.fromisoformat(d.day)) if opts.get("holidays") == "US" else ""
        )
        category, reason = "", d.reason
        if away:
            category, reason = "trip", "PhotoFlow's guess: a day away from home"
        elif holiday and len(d.ids) >= max(6, usual * 1.5):
            category, reason = "keep", holiday
        elif repeated[d.day[5:]] >= 3 and len(d.ids) >= usual * 2:
            category, reason = (
                "keep",
                f"A busy day in several years on {date.fromisoformat(d.day):%d %B}",
            )
        elif len(d.ids) >= max(12, usual * opts.get("sensitivity", 3)):
            category = "people" if d.people else "big"
            reason = (
                ("A big day with " + ", ".join(d.people))
                if d.people
                else f"Far more photos than usual ({usual:g} in a day)"
            )
        elif d.people and len(d.ids) >= max(8, usual * 2):
            category, reason = "people", "A day with " + ", ".join(d.people)
        d = Day(**{**asdict(d), "reason": reason})
        chosen.append((d, category, math.log1p(len(d.ids) / max(usual, 1))))
    # Respect old answers even when the new grouping has a different identity.
    answered = set()
    legacy = []
    day_for = {i: d.day for d in days for i in d.ids}
    for row in catalog.ai_suggestions(kind="event"):
        if row.state in ("accepted", "declined"):
            answered.update(row.members)
            dates = sorted({day_for[i] for i in row.members if i in day_for})
            if dates:
                legacy.append(
                    (
                        f"legacy:{row.id}",
                        json.dumps(dates),
                        "An occasion answered earlier",
                        "day",
                        0,
                        "named" if row.state == "accepted" else "dismissed",
                        row.applied_album_id,
                    )
                )
    protected = set()
    for row in catalog.conn.execute(
        "SELECT days FROM event_occasions WHERE state != 'waiting' OR shown > 0"
    ):
        protected.update(json.loads(row[0]))
    candidates = []
    for d, category, score in chosen:
        if not category or d.day in protected or answered.intersection(d.ids):
            continue
        if category == "trip" and candidates and candidates[-1][1] == "trip":
            previous = candidates[-1][0][-1]
            if date.fromisoformat(d.day) - date.fromisoformat(
                previous.day
            ) == timedelta(days=1):
                candidates[-1][0].append(d)
                candidates[-1][2] += score
                continue
        candidates.append([[d], category, score])
    catalog.conn.execute("BEGIN IMMEDIATE")
    try:
        catalog.conn.execute("DELETE FROM event_days")
        catalog.conn.executemany(
            "INSERT INTO event_days VALUES (?, ?)",
            [(d.day, json.dumps(asdict(d))) for d, _, _ in chosen],
        )
        catalog.conn.executemany(
            "INSERT OR IGNORE INTO event_occasions (key,days,reason,category,score,state,album) VALUES (?,?,?,?,?,?,?)",
            legacy,
        )
        # Splitting is an owner's decision, including days waiting off screen.
        # Keep those rows stable so rebuilding also preserves the split's Undo.
        split_days = {
            day
            for row in catalog.conn.execute(
                "SELECT days FROM event_occasions WHERE state = 'split'"
            )
            for day in json.loads(row[0])
        }
        pending = catalog.conn.execute(
            "SELECT key FROM event_occasions WHERE state = 'waiting' AND shown = 0"
        ).fetchall()
        catalog.conn.executemany(
            "DELETE FROM event_occasions WHERE key = ?",
            [(row[0],) for row in pending if row[0] not in split_days],
        )
        for ds, category, score in candidates:
            key = ds[0].day + (":" + ds[-1].day if len(ds) > 1 else "")
            reason = (
                f"PhotoFlow's guess: these {len(ds)} days are one trip"
                if len(ds) > 1
                else ds[0].reason
            )
            catalog.conn.execute(
                "INSERT OR IGNORE INTO event_occasions (key, days, reason, category, score) VALUES (?, ?, ?, ?, ?)",
                (key, json.dumps([d.day for d in ds]), reason, category, score),
            )
        present_days = {d.day for d in days}
        for row in catalog.conn.execute(
            "SELECT key, days FROM event_occasions WHERE state = 'waiting'"
        ).fetchall():
            if not present_days.intersection(json.loads(row["days"])):
                catalog.conn.execute(
                    "DELETE FROM event_occasions WHERE key = ?", (row["key"],)
                )
        _set(catalog, "ready", True)
        _set(catalog, "homes", homes)
        _refill(catalog, now)
        catalog.conn.execute("COMMIT")
    except BaseException:
        catalog.conn.execute("ROLLBACK")
        raise


def _refill(catalog, now):
    count = catalog.conn.execute(
        "SELECT COUNT(*) FROM event_occasions WHERE state = 'waiting' AND shown > 0"
    ).fetchone()[0]
    last = _setting(catalog, "refilled")
    budget = (
        QUEUE_LIMIT
        if last is None
        else min(2, int(max(0, now - last) // REFILL_SECONDS))
    )
    budget = min(budget, QUEUE_LIMIT - count)
    categories = Counter(
        r[0]
        for r in catalog.conn.execute(
            "SELECT category FROM event_occasions WHERE state = 'waiting' AND shown > 0"
        )
    )
    for _ in range(budget):
        rows = catalog.conn.execute(
            "SELECT key, category, score FROM event_occasions WHERE state = 'waiting' AND shown = 0 ORDER BY score DESC, key DESC"
        ).fetchall()
        if not rows:
            break
        pick = max(rows, key=lambda r: r[2] / (1 + categories[r[1]]))
        catalog.conn.execute(
            "UPDATE event_occasions SET shown = ? WHERE key = ?", (now, pick[0])
        )
        categories[pick[1]] += 1
    if last is None:
        _set(catalog, "first_shown", now)
    if budget or last is None:
        _set(catalog, "refilled", now)


def _occasion(catalog, row):
    days = []
    for key in json.loads(row["days"]):
        found = catalog.conn.execute(
            "SELECT data FROM event_days WHERE day = ?", (key,)
        ).fetchone()
        if found:
            days.append(_day(found[0]))
    album = catalog.album(row["album"]) if row["album"] else None
    if not days and album:
        days = [Day(key, ()) for key in json.loads(row["days"])]
    if not days:
        return None
    if album:
        members = set(catalog.album_member_ids(album.id))
        days = [
            Day(**{**asdict(d), "ids": tuple(i for i in d.ids if i in members)})
            for d in days
        ]
        known = {i for d in days for i in d.ids}
        if members - known:
            days[0] = Day(
                **{
                    **asdict(days[0]),
                    "ids": tuple(sorted(set(days[0].ids) | (members - known))),
                }
            )
    guess = ""
    if days[0].ids and not album:
        found = catalog.conn.execute(
            "SELECT s.text FROM ai_suggestions s JOIN ai_suggestion_members m ON m.suggestion_id = s.id WHERE m.file_id = ? AND s.kind = 'event' AND s.state = 'suggested' AND s.text <> '' LIMIT 1",
            (days[0].ids[0],),
        ).fetchone()
        guess = found[0] if found else ""
    return Occasion(
        row["key"],
        tuple(days),
        row["reason"],
        row["category"],
        album.name if album else "",
        row["album"],
        row["shown"],
        guess,
    )


def read_events(config, catalog, query=None):
    query = query or EventQuery()
    states = {"queue": "waiting", "saved": "named", "dismissed": "dismissed"}
    state = states.get(query.view, "waiting")
    condition = " AND shown > 0" if state == "waiting" else ""
    limit = QUEUE_LIMIT if state == "waiting" else 24
    rows = catalog.conn.execute(
        f"SELECT * FROM event_occasions WHERE state = ?{condition} ORDER BY shown DESC, key DESC LIMIT ? OFFSET ?",
        (state, limit, max(0, query.offset)),
    ).fetchall()
    occasions = tuple(o for r in rows if (o := _occasion(catalog, r)))
    if state == "dismissed":
        by_key = {o.key: o for o in occasions}
        grouped = []
        for change in catalog.conn.execute(
            "SELECT id, after_json FROM event_undo WHERE undone = 0 ORDER BY id DESC LIMIT 100"
        ):
            snap = json.loads(change[1])
            keys = [r["key"] for r in snap.get("rows", ()) if r["state"] == "dismissed"]
            if len(keys) > 1 and all(k in by_key for k in keys):
                ds = {d.day: d for k in keys for d in by_key[k].days}
                grouped.append(
                    Occasion(
                        f"group:{change[0]}",
                        tuple(ds[k] for k in sorted(ds)),
                        f"{len(keys)} occasions set aside together",
                        "group",
                        keys=tuple(keys),
                    )
                )
                for key in keys:
                    del by_key[key]
        occasions = tuple(grouped) + tuple(by_key.values())
    selected = None
    neighbors = ()
    if query.key:
        if query.key.startswith("album:"):
            row = catalog.conn.execute(
                "SELECT * FROM event_occasions WHERE album = ?",
                (int(query.key.split(":")[1]),),
            ).fetchone()
        else:
            row = catalog.conn.execute(
                "SELECT * FROM event_occasions WHERE key = ?", (query.key,)
            ).fetchone()
        if row:
            selected = _occasion(catalog, row)
        elif len(query.key) == 10:
            day = catalog.conn.execute(
                "SELECT data FROM event_days WHERE day = ?", (query.key,)
            ).fetchone()
            if day:
                d = _day(day[0])
                selected = Occasion(d.day, (d,), d.reason)
        if selected:
            start = date.fromisoformat(selected.days[0].day) - timedelta(days=2)
            end = date.fromisoformat(selected.days[-1].day) + timedelta(days=2)
            neighbors = tuple(
                _day(r[0])
                for r in catalog.conn.execute(
                    "SELECT data FROM event_days WHERE day BETWEEN ? AND ? ORDER BY day",
                    (start.isoformat(), end.isoformat()),
                )
            )
    if query.key.startswith("group:"):
        selected = next((o for o in occasions if o.key == query.key), None)
    month = query.month or date.today().strftime("%Y-%m")
    calendar = (
        tuple(
            _day(r[0])
            for r in catalog.conn.execute(
                "SELECT data FROM event_days WHERE day LIKE ? ORDER BY day",
                (month + "-%",),
            )
        )
        if query.view == "calendar"
        else ()
    )
    counts = {
        r[0]: r[1]
        for r in catalog.conn.execute(
            "SELECT state, COUNT(*) FROM event_occasions WHERE state != 'waiting' OR shown > 0 GROUP BY state"
        )
    }
    return EventsView(
        query,
        occasions,
        selected,
        neighbors,
        calendar,
        counts,
        {
            **settings(catalog),
            "homes": _setting(catalog, "homes", {}),
            "first_shown": _setting(catalog, "first_shown", float("inf")),
            "years": [
                r[0]
                for r in catalog.conn.execute(
                    "SELECT DISTINCT substr(day,1,4) FROM event_days ORDER BY day DESC"
                )
            ],
        },
        bool(_setting(catalog, "ready", False)),
    )


def _snapshot(catalog, keys, album=None):
    rows = [
        dict(r)
        for key in keys
        for r in catalog.conn.execute(
            "SELECT * FROM event_occasions WHERE key = ?", (key,)
        )
    ]
    a = catalog.album(album) if album else None
    return {
        "keys": list(keys),
        "rows": rows,
        "album": asdict(a) if a else None,
        "members": catalog.album_member_ids(album) if a else [],
    }


def _restore(catalog, snap):
    a = snap["album"]
    if a:
        conflict = catalog.album_by_name(a["name"], a["kind"])
        if conflict and conflict.id != a["id"]:
            raise ValueError(
                "Another event now uses this name. Rename it before trying Undo again. Nothing was changed."
            )
    for key in snap["keys"]:
        catalog.conn.execute("DELETE FROM event_occasions WHERE key = ?", (key,))
    for row in snap["rows"]:
        catalog.conn.execute(
            "INSERT INTO event_occasions (key,days,reason,category,score,state,shown,album) VALUES (:key,:days,:reason,:category,:score,:state,:shown,:album)",
            row,
        )
    if a:
        catalog.conn.execute(
            "INSERT INTO albums (id,name,kind,created_at,note) VALUES (?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET name=excluded.name, kind=excluded.kind, "
            "created_at=excluded.created_at, note=excluded.note",
            (a["id"], a["name"], a["kind"], a["created_at"], a["note"]),
        )
        catalog.conn.execute("DELETE FROM album_members WHERE album_id = ?", (a["id"],))
        for file_id in snap["members"]:
            catalog.add_album_member(a["id"], file_id)


def act(config, catalog, request, *, now=None):
    """Apply exactly the pictured member set, atomically. Return a persistent Undo token."""
    from dataclasses import replace

    now = time.time() if now is None else now
    if request.action == "look":
        rebuild(config, catalog, now=now)
        return read_events(config, catalog, request.query)
    catalog.conn.execute("BEGIN IMMEDIATE")
    try:
        message, token = _act(catalog, request, now, config)
        catalog.conn.execute("COMMIT")
    except BaseException:
        catalog.conn.execute("ROLLBACK")
        raise
    return replace(
        read_events(config, catalog, request.query), message=message, undo=token
    )


def _act(catalog, req, now, config):
    if req.action == "tick":
        _refill(catalog, now)
        return "", None
    if req.action == "settings":
        opts = json.loads(req.value)
        if opts.get("holidays") not in ("US", "none") or opts.get(
            "sensitivity"
        ) not in (2, 3, 4):
            raise ValueError(
                "Choose the holiday calendar and how often to put days forward."
            )
        home = opts.get("home")
        if home is not None and not (
            len(home) == 2 and -90 <= home[0] <= 90 and -180 <= home[1] <= 180
        ):
            raise ValueError("Choose a day with a known location for home.")
        _set(catalog, "picker", opts)
        return "Event preferences saved.", None
    if req.action in ("members-add", "members-remove"):
        album = catalog.album(req.token)
        if album is None or album.kind != "event":
            raise ValueError("This event no longer exists.")
        ids = tuple(sorted(set(req.expected)))
        if not ids or any(catalog.copy_by_id(i) is None for i in ids):
            raise ValueError("The selected photos have changed. Select them again.")
        members = set(catalog.album_member_ids(album.id))
        if req.action == "members-remove" and not set(ids) <= members:
            raise ValueError("The selected photos have changed. Nothing was removed.")
        before = _snapshot(catalog, (), album.id)
        for file_id in ids:
            if req.action == "members-add":
                catalog.add_album_member(album.id, file_id)
            else:
                catalog.remove_album_member(album.id, file_id)
        after = _snapshot(catalog, (), album.id)
        token = catalog.conn.execute(
            "INSERT INTO event_undo (before_json,after_json) VALUES (?,?)",
            (json.dumps(before), json.dumps(after)),
        ).lastrowid
        verb = "Added" if req.action == "members-add" else "Took"
        direction = "to" if req.action == "members-add" else "out of"
        return (
            f"{verb} {len(ids):,} {'photo' if len(ids) == 1 else 'photos'} {direction} {album.name}. No photo was moved or changed.",
            token,
        )
    if req.action == "word-remove":
        tag = catalog.conn.execute(
            "SELECT * FROM tags WHERE file_id = ? AND tag = ?", (req.file_id, req.value)
        ).fetchone()
        if tag is None:
            raise ValueError("That word has already been removed.")
        before = {"tag": dict(tag)}
        catalog.remove_tag(req.file_id, req.value)
        if tag["suggestion_id"]:
            catalog.conn.execute(
                "UPDATE ai_suggestions SET state = 'declined' WHERE id = ?",
                (tag["suggestion_id"],),
            )
        token = catalog.conn.execute(
            "INSERT INTO event_undo (before_json,after_json) VALUES (?, '{}')",
            (json.dumps(before),),
        ).lastrowid
        return f'Took "{req.value}" off this photo.', token
    if req.action == "undo":
        row = catalog.conn.execute(
            "SELECT * FROM event_undo WHERE id = ? AND undone = 0", (req.token,)
        ).fetchone()
        if not row:
            raise ValueError("This change has already been undone.")
        before, after = json.loads(row["before_json"]), json.loads(row["after_json"])
        if "tag" in before:
            tag = before["tag"]
            if tag["tag"] in catalog.tags_of_file(tag["file_id"]):
                raise ValueError("That word has already been restored.")
            catalog.add_tag(
                tag["file_id"], tag["tag"], suggestion_id=tag["suggestion_id"]
            )
            if tag["suggestion_id"]:
                catalog.conn.execute(
                    "UPDATE ai_suggestions SET state = 'accepted' WHERE id = ?",
                    (tag["suggestion_id"],),
                )
            catalog.conn.execute(
                "UPDATE event_undo SET undone = 1 WHERE id = ?", (req.token,)
            )
            return "Restored the word on this photo.", None
        album = after["album"]["id"] if after["album"] else None
        if _snapshot(catalog, after["keys"], album) != after:
            raise ValueError(
                "This event has changed since then. Open it again before changing it."
            )
        if album and not before["album"]:
            catalog.conn.execute(
                "DELETE FROM album_members WHERE album_id = ?", (album,)
            )
            catalog.conn.execute("DELETE FROM albums WHERE id = ?", (album,))
        if (
            before["album"]
            and not after["album"]
            and catalog.album(before["album"]["id"])
        ):
            raise ValueError("Another album now uses this record. Nothing was changed.")
        _restore(catalog, before)
        catalog.conn.execute(
            "UPDATE event_undo SET undone = 1 WHERE id = ?", (req.token,)
        )
        _cap(catalog)
        return "Undone. No photo was changed.", None
    selected = []
    for key in req.keys:
        row = catalog.conn.execute(
            "SELECT * FROM event_occasions WHERE key = ?", (key,)
        ).fetchone()
        if row:
            selected.append(row)
    day_keys = set(req.days)
    for row in selected:
        day_keys.update(json.loads(row["days"]))
    days = [
        _day(r[0])
        for key in sorted(day_keys)
        for r in catalog.conn.execute(
            "SELECT data FROM event_days WHERE day = ?", (key,)
        )
    ]
    ids = tuple(sorted({i for d in days for i in d.ids}))
    if config is not None and req.action in ("name", "dismiss", "restore", "split"):
        current_ids = tuple(
            sorted(
                item.file_id
                for moment, item in _eligible_photos(config, catalog)
                if moment.date().isoformat() in day_keys
            )
        )
        if ids != current_ids:
            raise ValueError(
                "The photos have changed since this was shown. Choose Look again now before changing this occasion. Nothing was changed."
            )
    if (
        len(selected) == 1
        and selected[0]["album"]
        and req.action in ("rename", "remove")
    ):
        ids = tuple(catalog.album_member_ids(selected[0]["album"]))
    empty_album_action = (
        len(selected) == 1
        and selected[0]["album"]
        and req.action in ("rename", "remove")
    )
    if (not ids and not empty_album_action) or ids != tuple(sorted(set(req.expected))):
        raise ValueError(
            "The photos have changed since this was shown. Open the occasion again. Nothing was changed."
        )
    keys = list(req.keys)
    album_id = selected[0]["album"] if len(selected) == 1 else None
    if req.action == "name":
        if not req.name.strip():
            raise ValueError("Type a name first.")
        if any(r["state"] != "waiting" for r in selected):
            raise ValueError("This occasion has already been answered.")
        # Joining days also answers any other pending occasion that overlaps them.
        for row in catalog.conn.execute("SELECT * FROM event_occasions"):
            if row["state"] in ("split", "joined"):
                continue
            if set(json.loads(row["days"])).intersection(day_keys):
                if row["state"] in ("named", "dismissed"):
                    raise ValueError(
                        "One of these days already has an answer. Bring it back first."
                    )
                if not set(json.loads(row["days"])) <= day_keys:
                    raise ValueError(
                        "One of these days belongs to a trip. Split that trip into days first."
                    )
                if row["key"] not in keys:
                    keys.append(row["key"])
        key = "joined:" + ":".join(sorted(day_keys))
        if key not in keys:
            keys.append(key)
    elif req.action == "split":
        keys.extend(d.day for d in days if d.day not in keys)
    before = _snapshot(catalog, keys, album_id)
    if req.action == "name":
        album = catalog.create_album(
            req.name.strip(), "event", note=f"{days[0].day} to {days[-1].day}"
        )
        album_id = album.id
        for file_id in ids:
            catalog.add_album_member(album_id, file_id)
        for old in keys:
            catalog.conn.execute(
                "UPDATE event_occasions SET state = 'joined', shown = 0 WHERE key = ?",
                (old,),
            )
        catalog.conn.execute(
            "INSERT OR REPLACE INTO event_occasions (key,days,reason,category,score,state,album) VALUES (?,?,?,'day',0,'named',?)",
            (key, json.dumps(sorted(day_keys)), "Named by you", album_id),
        )
        message = f"Made the event {album.name} from {len(ids):,} photos. No photo was moved or changed."
    elif req.action in ("dismiss", "restore"):
        expected_state = "waiting" if req.action == "dismiss" else "dismissed"
        if len(selected) != len(req.keys) or any(
            r["state"] != expected_state for r in selected
        ):
            raise ValueError("These occasions have changed. Open the list again.")
        state = "dismissed" if req.action == "dismiss" else "waiting"
        for row in selected:
            catalog.conn.execute(
                "UPDATE event_occasions SET state = ?, shown = ? WHERE key = ?",
                (state, now if state == "waiting" else 0, row["key"]),
            )
        _cap(catalog, prefer=req.keys)
        subject = (
            "this occasion" if len(selected) == 1 else f"{len(selected)} occasions"
        )
        pronoun = "Its" if len(selected) == 1 else "Their"
        message = f"{'Stopped asking about' if state == 'dismissed' else 'Brought back'} {subject}. {pronoun} {len(ids):,} photos are untouched."
    elif req.action == "split":
        if (
            len(selected) != 1
            or selected[0]["state"] not in ("waiting", "named")
            or len(days) < 2
        ):
            raise ValueError("Open a trip to split it into days.")
        if album_id:
            if tuple(catalog.album_member_ids(album_id)) != ids:
                raise ValueError("The event's photos have changed. Open it again.")
            catalog.conn.execute(
                "DELETE FROM album_members WHERE album_id = ?", (album_id,)
            )
            catalog.conn.execute("DELETE FROM albums WHERE id = ?", (album_id,))
            album_id = None
        catalog.conn.execute(
            "UPDATE event_occasions SET state = 'split', shown = 0, album = NULL WHERE key = ?",
            (selected[0]["key"],),
        )
        for d in days:
            catalog.conn.execute(
                "INSERT OR REPLACE INTO event_occasions (key,days,reason,category,score,shown) VALUES (?,?,?,'day',1,?)",
                (d.day, json.dumps([d.day]), "A day from a possible trip", now),
            )
        _cap(catalog, prefer=[d.day for d in days])
        message = f"Split into {len(days)} days: {len(ids):,} photos. No photo was changed."
    elif req.action == "rename" and album_id:
        if not req.name.strip():
            raise ValueError("Type a name first.")
        catalog.rename_album(album_id, req.name.strip())
        message = f"Renamed the event {req.name.strip()}."
    elif req.action == "remove" and album_id:
        if tuple(catalog.album_member_ids(album_id)) != ids:
            raise ValueError("The event's photos have changed. Open it again.")
        catalog.conn.execute(
            "DELETE FROM album_members WHERE album_id = ?", (album_id,)
        )
        catalog.conn.execute("DELETE FROM albums WHERE id = ?", (album_id,))
        for row in selected:
            catalog.conn.execute(
                "UPDATE event_occasions SET state = 'dismissed', album = NULL WHERE key = ?",
                (row["key"],),
            )
        album_id = None
        message = f"Removed the event. Its {len(ids):,} photos stay."
    else:
        raise ValueError("This event action is not available.")
    _set(catalog, "refilled", now)
    after = _snapshot(catalog, keys, album_id)
    token = catalog.conn.execute(
        "INSERT INTO event_undo (before_json,after_json) VALUES (?,?)",
        (json.dumps(before), json.dumps(after)),
    ).lastrowid
    return message, token


def _cap(catalog, prefer=()):
    rows = catalog.conn.execute(
        "SELECT key FROM event_occasions WHERE state = 'waiting' AND shown > 0 ORDER BY shown, key"
    ).fetchall()
    ordered = sorted((r[0] for r in rows), key=lambda k: k not in prefer)
    for key in ordered[QUEUE_LIMIT:]:
        catalog.conn.execute(
            "UPDATE event_occasions SET shown = 0 WHERE key = ?", (key,)
        )
