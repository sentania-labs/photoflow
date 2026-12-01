"""Event name and album suggestions, plus quiet search words. No Qt.

The Events page uses `events.py` for its day picker, bounded queue and Undo.
The raw burst functions here remain the naming input and legacy CLI interface.
Generated tags are applied automatically.

Roadmap slice 20, steering spec sections 7.1 ("Event grouping and naming
suggestions", "Suggested tags and albums", "Photos from our vacation") and
7.4 (AI results stored locally with provider, model and version, refreshable,
never applied on their own). Three layers, each one the owner can stop at:

* **Event candidates, with no AI at all** (`cluster_events`). Every placed
  file with a chosen date, in time order, is cut into bursts: a new
  candidate starts where the gap to the previous file is longer than
  `[suggest] event_gap_hours` (4 by default), or where both files carry a
  GPS position in the facts sidecar the thumbnail pass wrote and the two
  positions are further apart than `[suggest] event_distance_km` (25 by
  default). A burst of fewer than `[suggest] min_event_files` (3) is not a
  candidate. Each candidate is one `ai_suggestions` row of kind `event`
  with no name, no provider and no model: its start, end, count and
  location words (the GPS centroid, when there is one) are its evidence.
  With `[ai] enabled = false` that is where a run ends, and the owner can
  still accept a candidate with a name he types.
* **Names, tags and albums from a text model, behind the slice 17 gate**
  (`run_suggest`). The `suggest` task's profile is asked once per run
  through `authorize(profile, "suggest", "metadata")`; a refusal is one
  `suggest.refused` audit line, a message naming the command that would
  authorize it, and nothing sent. What is sent is text only: dates and
  times, counts, the captions slice 19 stored and the
  approved people's names. Never a file name, never image bytes. Each
  unnamed event gets a proposed name (`EVENT_BATCH` events a request);
  each captioned photo gets up to `MAX_TAGS` tags (`TAG_BATCH` photos a
  request); the library's events and months, summarised, get album
  proposals ("Christmas 2019", "Beach trips") whose members are the
  union of the events and months the model named. Every answer is JSON
  the model is asked for; an answer that is not is counted as a failure,
  logged, and the run goes on; three failures in a row end it.
* **The owner's answer** (`accept_suggestion`, `decline_suggestion`).
  Events and albums require a name or an answer; tags apply quietly.
  Accepting an event makes an album of kind
  `event` (slice 16 tables) with the members, under the model's name or
  the one the owner typed; accepting a tag writes one `tags` row for the
  file; accepting an album makes one of the owner's albums with the
  members (or adds them to his album of that name). Declining records the
  decline, and a declined suggestion is recognised by its `key` on every
  later run and never shown again. `refresh_suggestions` drops the open
  suggestions and runs again; with `include_declined` the declined ones
  may come back too, which is the one way a decline is undone.
  `forget_suggestions` deletes the open rows and nothing else; accepted
  albums and tags are the owner's now and stay.

Every row carries kind, target, text, confidence (when the model gave
one), provider, model, version, time, state and the evidence it was made
from. A run never overwrites a decided row: `Catalog.record_ai_suggestion`
leaves an accepted or declined key as it is. A later run by another
profile or model replaces the open rows' text and provenance, so
suggestions are refreshable per provider and model without losing a
decision.

The transport is `providers._Http`, which refuses any URL off the
profile's own origin and follows no redirect; every server string is
scrubbed of the key before it is stored or shown.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import urllib.error
from collections.abc import Iterable, Iterator, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass, field
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
from typing import Any, TextIO
from zoneinfo import ZoneInfo

from photoflow import __version__
from photoflow.albums import AlbumError, ensure_user_album
from photoflow.catalog import (
    ALBUM_KIND_EVENT,
    RUN_COMPLETE,
    RUN_FAILED,
    RUN_INCOMPLETE,
    RUN_KIND_SUGGEST,
    RUN_STOPPED,
    SUGGESTION_ACCEPTED,
    SUGGESTION_DECLINED,
    SUGGESTION_KIND_ALBUM,
    SUGGESTION_KIND_EVENT,
    SUGGESTION_KIND_TAG,
    SUGGESTION_SUGGESTED,
    AiProfileRow,
    AiSuggestionRow,
    AlbumRow,
    Catalog,
    CatalogConflict,
)
from photoflow.exit_codes import ExitCode, RunStatus, exit_code_for
from photoflow.flight import Flight, settle
from photoflow.icloud.ports import AuditSink
from photoflow.metadata import camera_facts_of
from photoflow.providers import (
    DEFAULT_TIMEOUT,
    CredentialStore,
    GateDecision,
    Opener,
    _default_opener,
    _error_text,
    _Http,
    authorize,
    choose_profile,
    effective_ai_config,
    gate_still_open,
    scrub,
)
from photoflow.search import MONTH_NAMES
from photoflow.semantic import error_category
from photoflow.stop import stop_requested
from photoflow.thumbnails import CachedFacts, ThumbnailCache, thumbnails_root_for

__all__ = [
    "ALBUM_EVENTS_LIMIT",
    "ROUND_REQUESTS",
    "Asked",
    "Scope",
    "SuggestRound",
    "ask_round",
    "build_scope",
    "record_event_candidates",
    "DEFAULT_DISTANCE_KM",
    "DEFAULT_GAP_HOURS",
    "DEFAULT_MIN_FILES",
    "EVENT_BATCH",
    "MAX_CONSECUTIVE_FAILURES",
    "MAX_TAGS",
    "SUGGEST_RUN_ACCOUNT",
    "TAG_BATCH",
    "EventCandidate",
    "SuggestConfig",
    "SuggestError",
    "SuggestReport",
    "accept_suggestion",
    "cluster_events",
    "decline_suggestion",
    "event_key",
    "forget_suggestions",
    "format_suggestions",
    "haversine_km",
    "location_words",
    "normalize_tag",
    "parse_json_answer",
    "refresh_suggestions",
    "run_suggest",
    "summary_line",
]

#: `[suggest] event_gap_hours` when the table is absent.
DEFAULT_GAP_HOURS = 4.0
#: `[suggest] event_distance_km` when the table is absent.
DEFAULT_DISTANCE_KM = 25.0
#: `[suggest] min_event_files` when the table is absent.
DEFAULT_MIN_FILES = 3
#: Events per naming request, photos per tag request.
EVENT_BATCH = 10
TAG_BATCH = 16
#: Tags kept per photo at most, and the longest tag kept.
MAX_TAGS = 5
TAG_LIMIT = 40
#: The longest proposed name kept.
NAME_LIMIT = 80
#: Captions sent per event in the naming request, and per month in the album request.
CAPTIONS_PER_EVENT = 8
CAPTIONS_PER_MONTH = 4
#: The largest events (by count) the album request describes; the rest are summarised by month only.
ALBUM_EVENTS_LIMIT = 60
#: After this many requests in a row fail, the run stops and says so rather than looping on a dead endpoint.
MAX_CONSECUTIVE_FAILURES = 3
#: How long one request may take.
REQUEST_TIMEOUT = 120.0
MAX_TOKENS_NAMES = 600
MAX_TOKENS_TAGS = 900
MAX_TOKENS_ALBUMS = 1200
#: The `runs.account` a run's row is filed under: not a source, so no source card counts it.
SUGGEST_RUN_ACCOUNT = "library"
SUGGEST_SCOPE = "every placed file"

_WHITESPACE_RE = re.compile(r"\s+")
_FENCE_RE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")
_TAG_CLEAN_RE = re.compile(r"[^\w\s&'-]+")


class SuggestError(Exception):
    """A request that changes nothing: no such suggestion, one already decided, an event with no name yet."""


# ----------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class SuggestConfig:
    """`[suggest]`: how the event candidates are cut. Every key has a default; the table may be omitted."""

    event_gap_hours: float = DEFAULT_GAP_HOURS
    event_distance_km: float = DEFAULT_DISTANCE_KM
    min_event_files: int = DEFAULT_MIN_FILES


# ----------------------------------------------------------------------
# Event candidates from time and place
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class EventCandidate:
    """One burst of placed files close in time and, when known, in place."""

    file_ids: tuple[int, ...]
    start: datetime
    end: datetime
    #: The centroid of the members' GPS positions, when any member has one.
    latitude: float | None = None
    longitude: float | None = None
    #: How many members carried a position.
    positioned: int = 0

    @property
    def count(self) -> int:
        return len(self.file_ids)

    @property
    def key(self) -> str:
        return event_key(self.file_ids)

    @property
    def location(self) -> str:
        return location_words(self.latitude, self.longitude)

    def evidence(self) -> dict[str, object]:
        return {
            "start": self.start.isoformat(timespec="minutes"),
            "end": self.end.isoformat(timespec="minutes"),
            "count": self.count,
            "location": self.location,
            "positioned": self.positioned,
        }


def event_key(file_ids: Iterable[int]) -> str:
    """The identity of an event candidate: a digest of its member set, so the same burst is the same suggestion on every run."""
    digest = hashlib.sha256(",".join(str(int(i)) for i in sorted(set(file_ids))).encode()).hexdigest()
    return f"event:{digest[:16]}"


def tag_key(file_id: int, tag: str) -> str:
    return f"tag:{int(file_id)}:{normalize_tag(tag)}"


def album_key(name: str) -> str:
    return f"album:{_WHITESPACE_RE.sub(' ', name).strip().lower()}"


def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    """The great-circle distance between two (latitude, longitude) pairs, in kilometres."""
    lat1, lon1 = math.radians(a[0]), math.radians(a[1])
    lat2, lon2 = math.radians(b[0]), math.radians(b[1])
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371.0088 * math.asin(math.sqrt(min(1.0, h)))


def location_words(latitude: float | None, longitude: float | None) -> str:
    """`41.88N 87.63W`: the words a position becomes. Empty when there is none."""
    if latitude is None or longitude is None:
        return ""
    ns = "N" if latitude >= 0 else "S"
    ew = "E" if longitude >= 0 else "W"
    return f"{abs(latitude):.2f}{ns} {abs(longitude):.2f}{ew}"


def _instant(chosen: str | None, zone) -> datetime | None:
    if not chosen:
        return None
    try:
        moment = datetime.fromisoformat(chosen)
    except ValueError:
        return None
    if moment.tzinfo is not None:
        return moment.astimezone(zone) if zone is not None else moment
    return moment.replace(tzinfo=zone) if zone is not None else moment


def cluster_events(
    items: Sequence[Any],
    zone,
    *,
    positions: Mapping[int, tuple[float, float]] | None = None,
    gap_hours: float = DEFAULT_GAP_HOURS,
    distance_km: float = DEFAULT_DISTANCE_KM,
    min_files: int = DEFAULT_MIN_FILES,
) -> list[EventCandidate]:
    """Cut the placed, dated items into bursts. See the module docstring.

    `items` are `browser.items_from_rows`; only placed ones that are not
    set aside or held, with a chosen date, take part. `positions` maps a
    file id to its (latitude, longitude). A new burst starts at a gap
    longer than `gap_hours`, or when this file and the last positioned
    file of the burst are further apart than `distance_km`.
    """
    positions = positions or {}
    timed: list[tuple[datetime, Any]] = []
    for item in items:
        if not item.placed or item.set_aside or item.needs_review:
            continue
        moment = _instant(item.chosen, zone)
        if moment is None:
            continue
        timed.append((moment, item))
    timed.sort(key=lambda pair: (pair[0], pair[1].file_id))
    bursts: list[list[tuple[datetime, Any]]] = []
    last_position: tuple[float, float] | None = None
    for moment, item in timed:
        position = positions.get(item.file_id)
        if bursts:
            previous_moment = bursts[-1][-1][0]
            far = (
                position is not None
                and last_position is not None
                and haversine_km(position, last_position) > distance_km
            )
            if (moment - previous_moment).total_seconds() > gap_hours * 3600.0 or far:
                bursts.append([])
                last_position = None
        else:
            bursts.append([])
        bursts[-1].append((moment, item))
        if position is not None:
            last_position = position
    out: list[EventCandidate] = []
    for burst in bursts:
        if len(burst) < max(1, int(min_files)):
            continue
        ids = tuple(sorted(item.file_id for _moment, item in burst))
        known = [positions[file_id] for file_id in ids if file_id in positions]
        latitude = longitude = None
        if known:
            latitude = sum(lat for lat, _lon in known) / len(known)
            longitude = sum(lon for _lat, lon in known) / len(known)
        out.append(
            EventCandidate(
                file_ids=ids, start=burst[0][0], end=burst[-1][0], latitude=latitude, longitude=longitude, positioned=len(known)
            )
        )
    return out


# ----------------------------------------------------------------------
# Reports
# ----------------------------------------------------------------------


@dataclass
class SuggestReport:
    """The numeric outcome of one `photoflow suggest run`, as the run row carries it."""

    status: RunStatus = RunStatus.OK
    candidates: int = 0
    events_new: int = 0
    events_kept: int = 0
    events_dropped: int = 0
    #: Candidates whose members the owner already decided on as an event (accepted or declined): not suggested again.
    events_covered: int = 0
    events_named: int = 0
    tags_suggested: int = 0
    photos_tagged: int = 0
    albums_suggested: int = 0
    requests: int = 0
    failed: int = 0
    #: Entries of a well-formed answer that had the wrong shape, skipped and audited (`suggest.malformed`).
    malformed: int = 0
    refused: int = 0
    message: str = ""
    profile: str = ""
    model: str = ""

    @property
    def exit_code(self) -> ExitCode:
        return exit_code_for(self.status)

    def counts(self) -> dict[str, object]:
        return {
            "candidates": self.candidates,
            "events_new": self.events_new,
            "events_kept": self.events_kept,
            "events_dropped": self.events_dropped,
            "events_covered": self.events_covered,
            "events_named": self.events_named,
            "tags_suggested": self.tags_suggested,
            "photos_tagged": self.photos_tagged,
            "albums_suggested": self.albums_suggested,
            "requests": self.requests,
            "failed": self.failed,
            "malformed": self.malformed,
            "refused": self.refused,
            "profile": self.profile,
            "model": self.model,
        }


def summary_line(report: SuggestReport) -> str:
    line = (
        f"suggest: {report.status}; {report.candidates} event candidate(s) from time and place "
        f"({report.events_new} new, {report.events_kept} kept, {report.events_dropped} dropped"
        f"{f', {report.events_covered} covered by your decisions' if report.events_covered else ''}), "
        f"{report.events_named} named, {report.tags_suggested} tag(s) over {report.photos_tagged} photo(s), "
        f"{report.albums_suggested} album(s) suggested; {report.requests} request(s), {report.failed} failed, "
        f"{report.refused} refused by the gate"
        + (f", {report.malformed} malformed entry(ies) skipped" if report.malformed else "")
    )
    if report.profile:
        line += f"; by {report.profile} ({report.model})"
    if report.message:
        line += f". {report.message}"
    return line


# ----------------------------------------------------------------------
# The requests
# ----------------------------------------------------------------------


def parse_json_answer(text: str) -> dict | None:
    """The JSON object in a model's answer, fences and prose around it tolerated; None when there is none."""
    body = _FENCE_RE.sub("", str(text or "").strip()).strip()
    start, end = body.find("{"), body.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(body[start : end + 1])
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict) and part.get("type", "text") == "text")
    return ""


def _chat_request(http: _Http, profile: AiProfileRow, base: str, prompt: str, max_tokens: int) -> tuple[str | None, str]:
    """One text completion. `(text, error)`; an error is a scrubbed message."""
    try:
        if profile.type == "anthropic":
            status, _headers, parsed = http.call(
                "POST",
                f"{base}/v1/messages",
                {"model": profile.model, "max_tokens": max_tokens, "messages": [{"role": "user", "content": prompt}]},
            )
            if status == 200 and isinstance(parsed, dict):
                return _content_text(parsed.get("content")), ""
        else:
            status, _headers, parsed = http.call(
                "POST",
                f"{base}/chat/completions",
                {"model": profile.model, "max_tokens": max_tokens, "messages": [{"role": "user", "content": prompt}]},
            )
            if status == 200 and isinstance(parsed, dict):
                choices = parsed.get("choices")
                if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                    message = choices[0].get("message") or {}
                    return _content_text(message.get("content") if isinstance(message, dict) else ""), ""
                return None, "the answer had no choices"
    except (urllib.error.URLError, HTTPException, OSError, ValueError) as exc:
        return None, scrub(f"request failed ({getattr(exc, 'reason', None) or exc})", http.secret)
    return None, scrub(f"HTTP {status} {_error_text(parsed)}".strip(), http.secret)


def _clean_name(text: object) -> str:
    name = _WHITESPACE_RE.sub(" ", str(text or "")).strip().strip("\"'").strip()
    return name[:NAME_LIMIT].rstrip()


def normalize_tag(text: object) -> str:
    """A tag as stored: lower case, one space between words, letters, digits, `&`, `'` and `-` only."""
    tag = _TAG_CLEAN_RE.sub(" ", str(text or "").lower())
    tag = _WHITESPACE_RE.sub(" ", tag).strip(" -")
    return tag[:TAG_LIMIT].rstrip()


def _list_field(answer: Mapping[str, object], name: str) -> list | None:
    """A list-valued field of a model's answer; a missing field is an empty list, any other shape is None (malformed)."""
    value = answer.get(name)
    if value is None:
        return []
    return value if isinstance(value, list) else None


def _confidence(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return max(0.0, min(1.0, number))


def _span(start: datetime, end: datetime) -> str:
    first = f"{MONTH_NAMES[start.month - 1]} {start.day}, {start.year}"
    if start.date() == end.date():
        return f"{first} {start:%H:%M} to {end:%H:%M}"
    return f"{first} to {MONTH_NAMES[end.month - 1]} {end.day}, {end.year}"


def _names_prompt(events: Sequence[dict]) -> str:
    return (
        "You name events in a family photo library. For each event below, propose one short name a person would "
        "give it (two to six words, such as \"Beach day at the lake\" or \"Christmas morning\"), from its dates, its "
        "place and the captions of some of its photos. Answer with JSON only, no prose: "
        '{"events": [{"index": 0, "name": "...", "confidence": 0.0 to 1.0}, ...]}. '
        "Use the index given. Omit an event you cannot name.\n\n"
        + json.dumps({"events": list(events)}, ensure_ascii=False)
    )


def _tags_prompt(photos: Sequence[dict]) -> str:
    return (
        f"You tag photos in a family photo library. For each photo below, propose up to {MAX_TAGS} short tags "
        "(one or two words each, lower case, such as \"beach\", \"birthday\", \"dog\", \"hiking\") from its caption, "
        "its date and the people in it. Answer with JSON only, no prose: "
        '{"tags": [{"id": 0, "tags": ["...", "..."]}, ...]}. Use the id given. Omit a photo you cannot tag.\n\n'
        + json.dumps({"photos": list(photos)}, ensure_ascii=False)
    )


def _albums_prompt(events: Sequence[dict], months: Sequence[dict]) -> str:
    """The albums question. The owner's existing album names stay on the machine: a proposal that matches one is dropped locally."""
    return (
        "You propose albums for a family photo library from a summary of its events and months. An album gathers "
        "photos a person would want together, such as \"Christmas 2019\" (one month, one occasion) or \"Beach trips\" "
        "(several events over the years). Name each album with two to five words and list the events (by index) and "
        "months (as YYYY-MM) it gathers. Propose at most ten. "
        "Answer with JSON only, no prose: "
        '{"albums": [{"name": "...", "events": [0, 3], "months": ["2019-12"], "confidence": 0.0 to 1.0}, ...]}.\n\n'
        + json.dumps({"events": list(events), "months": list(months)}, ensure_ascii=False)
    )


# ----------------------------------------------------------------------
# The run
# ----------------------------------------------------------------------


@dataclass
class _Task:
    profile: AiProfileRow | None
    reason: str
    decision: GateDecision | None = None
    http: _Http | None = None
    version: str = "unknown"

    @property
    def allowed(self) -> bool:
        return self.profile is not None and self.decision is not None and self.decision.allowed

    @property
    def refused(self) -> bool:
        return self.profile is not None and self.decision is not None and not self.decision.allowed


def _secret_for(credentials: CredentialStore | None, profile: AiProfileRow) -> str | None:
    if credentials is None:
        return None
    try:
        return credentials.get(profile.name)
    except Exception:  # noqa: BLE001 - a damaged store is "no key"; the request then fails and says so
        return None


def _version_of(catalog: Catalog, profile: AiProfileRow) -> str:
    row = catalog.last_ai_validation(profile.id)
    return row.version if row is not None and row.version else "unknown"


def _positions(config, catalog: Catalog, items: Sequence[Any], sink: AuditSink) -> dict[int, tuple[float, float]]:
    """Every placed file's GPS position from its facts sidecar, the sidecar written once from the bytes when it predates slice 20."""
    cache = ThumbnailCache(thumbnails_root_for(config))
    out: dict[int, tuple[float, float]] = {}
    upgraded = 0
    for item in items:
        if not item.placed or item.video:
            continue
        facts = cache.facts(item.file_id, item.sha256)
        if facts is not None and not facts.gps_read and facts.has_gps:
            copy = catalog.copy_by_id(item.file_id)
            if copy is not None:
                try:
                    data = Path(copy.path).read_bytes()
                except OSError:
                    data = None
                if data is not None and hashlib.sha256(data).hexdigest() == item.sha256:
                    camera = camera_facts_of(data)
                    facts = CachedFacts(
                        container=facts.container, width=facts.width, height=facts.height, camera_make=facts.camera_make,
                        camera_model=facts.camera_model, has_maker_note=facts.has_maker_note, has_gps=camera.has_gps,
                        latitude=camera.latitude, longitude=camera.longitude,
                    )
                    try:
                        cache.write_facts(item.file_id, item.sha256, facts)
                        upgraded += 1
                    except OSError:
                        pass
        if facts is not None and facts.latitude is not None and facts.longitude is not None:
            out[item.file_id] = (facts.latitude, facts.longitude)
    if upgraded:
        sink.emit("suggest.facts_upgraded", {"files": upgraded})
    return out


def _zone(config):
    name = getattr(getattr(config, "period", None), "timezone", None)
    try:
        return ZoneInfo(name) if name else None
    except (KeyError, ValueError):
        return None


def _suggest_config(config) -> SuggestConfig:
    found = getattr(config, "suggest", None)
    return found if isinstance(found, SuggestConfig) else SuggestConfig()


def run_suggest(
    config,
    *,
    catalog: Catalog,
    sink: AuditSink,
    stream: TextIO,
    credentials: CredentialStore | None = None,
    opener: Opener = _default_opener,
    timeout: float = REQUEST_TIMEOUT,
    refresh: bool = False,
) -> SuggestReport:
    """`photoflow suggest run`: the candidates, then the names, tags and albums behind the gate. See the module docstring.

    `config` is `photoflow.cli.Config`, typed loosely. `refresh` asks the
    model again for every open event's name and every captioned photo's
    tags, whatever was asked before. One run row of kind `suggest` under
    account `library`.
    """
    from photoflow.browser import items_from_rows

    ai = getattr(config, "ai", None)
    settings = _suggest_config(config)
    report = SuggestReport()
    run_id = catalog.start_run(account=SUGGEST_RUN_ACCOUNT, period=SUGGEST_SCOPE, kind=RUN_KIND_SUGGEST)
    sink.emit(
        "suggest.started",
        {
            "photoflow_version": __version__, "refresh": refresh, "run_row": run_id,
            "ai_enabled": bool(getattr(ai, "enabled", False)), "gap_hours": settings.event_gap_hours,
            "distance_km": settings.event_distance_km, "min_files": settings.min_event_files,
        },
    )
    try:
        zone = _zone(config)
        items = items_from_rows(catalog.browser_rows(), zone)
        by_id = {item.file_id: item for item in items}
        positions = _positions(config, catalog, items, sink)
        candidates = cluster_events(
            items, zone, positions=positions, gap_hours=settings.event_gap_hours,
            distance_km=settings.event_distance_km, min_files=settings.min_event_files,
        )
        report.candidates = len(candidates)
        _record_candidates(catalog, sink, candidates, report)
        if ai is None or not ai.enabled:
            report.message = "AI is off ([ai] enabled = false); the event candidates are unnamed and no tag or album was asked for"
            return _finish(sink, report, stream, catalog, run_id)
        task = _task(ai=ai, catalog=catalog, sink=sink, credentials=credentials, opener=opener, timeout=timeout)
        if task.refused:
            assert task.profile is not None and task.decision is not None
            report.refused = 1
            report.status = RunStatus.INCOMPLETE
            sink.emit(
                "suggest.refused",
                {"task": "suggest", "profile": task.profile.name, "payload_kind": task.decision.payload_kind, "reason": task.decision.reason},
            )
            report.message = f"nothing asked: refused for {task.profile.name}: {task.decision.reason}"
            return _finish(sink, report, stream, catalog, run_id)
        if not task.allowed:
            report.message = f"nothing asked: {task.reason}"
            return _finish(sink, report, stream, catalog, run_id)
        assert task.profile is not None
        report.profile, report.model = task.profile.name, task.profile.model
        captions = catalog.current_captions()
        people = catalog.file_people_names()
        state = _RunState(task=task, catalog=catalog, sink=sink, report=report, captions=captions, people=people, by_id=by_id, zone=zone)
        _name_events(state, candidates, refresh=refresh)
        if not state.halted():
            _tag_photos(state, items, refresh=refresh)
        if not state.halted():
            _suggest_albums(state, candidates, refresh=refresh)
        if state.interrupted:
            report.status = RunStatus.STOPPED
            report.message = "Stopped after the current request. Run it again to continue."
        elif state.stopped:
            report.status = RunStatus.INCOMPLETE
        elif report.failed and report.status is RunStatus.OK:
            report.status = RunStatus.INCOMPLETE
        return _finish(sink, report, stream, catalog, run_id)
    except BaseException as exc:
        closed = catalog.run(run_id)
        if closed is not None and not closed.finished:
            interrupted = isinstance(exc, (KeyboardInterrupt, SystemExit))
            catalog.finish_run(
                run_id, status=RUN_INCOMPLETE if interrupted else RUN_FAILED,
                counts={"interrupted": True} if interrupted else {"crashed": True},
            )
        raise


# ----------------------------------------------------------------------
# The background lane the documented contract: the same candidates and the same asking, in small steps
# ----------------------------------------------------------------------

#: Requests one background round of asking makes at most. The gate is asked once for the round.
ROUND_REQUESTS = 6


@dataclass
class Asked:
    """What the background lane has already put to the suggest profile, for as long as the window is open.

    A model that answered a question without a usable name or tag is not
    asked the same question again on the next wake: that would spend a
    request on every wake for ever. The memory is dropped when the profile
    or model changes, and when an AI setting or authorization changes
    (`forget`), the two things that could make the answer different.
    """

    profile: str = ""
    model: str = ""
    events: set[str] = field(default_factory=set)
    photos: set[int] = field(default_factory=set)

    def for_profile(self, profile: AiProfileRow) -> None:
        if (self.profile, self.model) != (profile.name, profile.model):
            self.forget()
            self.profile, self.model = profile.name, profile.model

    def forget(self) -> None:
        self.events.clear()
        self.photos.clear()


@dataclass(frozen=True)
class Scope:
    """The catalog's placed files, read once, and the event candidates cut from them."""

    items: tuple[Any, ...]
    by_id: Mapping[int, Any]
    candidates: tuple[EventCandidate, ...]
    zone: object


def build_scope(config, *, catalog: Catalog, sink: AuditSink) -> Scope:
    """Every placed file and its event candidates, as `run_suggest` works them out. No AI, nothing sent."""
    from photoflow.browser import items_from_rows

    settings = _suggest_config(config)
    zone = _zone(config)
    items = items_from_rows(catalog.browser_rows(), zone)
    positions = _positions(config, catalog, items, sink)
    candidates = cluster_events(
        items, zone, positions=positions, gap_hours=settings.event_gap_hours,
        distance_km=settings.event_distance_km, min_files=settings.min_event_files,
    )
    return Scope(tuple(items), {item.file_id: item for item in items}, tuple(candidates), zone)


def record_event_candidates(scope: Scope, *, catalog: Catalog, sink: AuditSink, report: SuggestReport) -> None:
    """The cheap pass that needs no AI: one unnamed `event` row for every burst (`_record_candidates`). Idempotent.

    Background: the audit log carries no name, neither a model's nor one the owner typed.
    """
    report.candidates = len(scope.candidates)
    _record_candidates(catalog, sink, scope.candidates, report, plain=True)


@dataclass
class SuggestRound:
    """What one background round of asking did. `more`: open events or captioned photos are still left to ask about."""

    asked: bool = False
    more: bool = False
    #: The gate said no for the suggest profile (said once in the audit log). Nothing was sent.
    refused: bool = False
    #: Three requests in a row failed: the round stopped rather than loop on a dead endpoint.
    stopped: bool = False
    #: The last request of the round failed: the provider is not answering well, and the caller leaves it alone for a while.
    failed: bool = False
    #: A stop request ended the round between requests.
    interrupted: bool = False


def ask_round(
    config,
    scope: Scope,
    *,
    catalog: Catalog,
    sink: AuditSink,
    report: SuggestReport,
    asked: Asked,
    credentials: CredentialStore | None = None,
    opener: Opener = _default_opener,
    timeout: float = REQUEST_TIMEOUT,
    flight: Flight | None = None,
    limit: int = ROUND_REQUESTS,
) -> SuggestRound:
    """Name the open events and tag the captioned photos, at most `limit` requests, behind the gate. Silent with AI off.

    The same questions `run_suggest` asks, a few at a time, with the same
    gate (asked here, once for the round), the same refresh rules (an
    event with a name from this model is not asked again; a photo this
    model tagged is not asked again) and the same rule that nothing
    applies on its own. Album proposals are left to the Suggestions page's
    Run button: they are one broad question that a model can answer with
    nothing a person wants, and asking it on every wake would spend a
    request each time. The audit log carries no provider text here.
    """
    outcome = SuggestRound()
    ai = getattr(config, "ai", None)
    if ai is None or not ai.enabled:
        return outcome
    task = _task(ai=ai, catalog=catalog, sink=sink, credentials=credentials, opener=opener, timeout=timeout)
    if task.refused:
        assert task.profile is not None and task.decision is not None
        report.refused += 1
        sink.emit(
            "suggest.refused",
            {"task": "suggest", "profile": task.profile.name, "payload_kind": task.decision.payload_kind, "reason": task.decision.reason},
        )
        outcome.refused = True
        return outcome
    if not task.allowed:
        return outcome
    assert task.profile is not None
    report.profile, report.model = task.profile.name, task.profile.model
    asked.for_profile(task.profile)
    state = _RunState(
        task=task, catalog=catalog, sink=sink, report=report, captions=catalog.current_captions(), people=catalog.file_people_names(),
        by_id=scope.by_id, zone=scope.zone, flight=flight, plain=True, ai=ai,
    )
    before = report.requests
    more_events = _name_events(state, scope.candidates, refresh=False, limit=limit, asked=asked)
    left = limit - (report.requests - before)
    more_photos = left <= 0 and not state.halted()
    if left > 0 and not state.halted():
        more_photos = _tag_photos(state, scope.items, refresh=False, limit=left, asked=asked)
    outcome.asked = report.requests > before
    outcome.interrupted = state.interrupted
    outcome.refused = state.revoked
    outcome.stopped = state.stopped and not state.interrupted and not state.revoked
    outcome.failed = state.failures > 0
    outcome.more = (more_events or more_photos) and not state.stopped
    return outcome


def _finish(sink: AuditSink, report: SuggestReport, stream: TextIO, catalog: Catalog, run_id: int) -> SuggestReport:
    status = RUN_STOPPED if report.status is RunStatus.STOPPED else RUN_COMPLETE if report.status is RunStatus.OK else RUN_INCOMPLETE
    catalog.finish_run(run_id, status=status, counts=report.counts())
    sink.emit("suggest.finished", {"status": report.status, "exit_code": int(report.exit_code), "message": report.message, **report.counts()})
    print(summary_line(report), file=stream)
    return report


def _task(*, ai, catalog: Catalog, sink: AuditSink, credentials, opener, timeout: float) -> _Task:
    choice = choose_profile("suggest", ai=ai, catalog=catalog)
    if choice.profile is None:
        return _Task(None, choice.reason)
    profile = choice.profile
    decision = authorize(profile, "suggest", "metadata", ai=ai, catalog=catalog, sink=sink)
    task = _Task(profile, choice.reason, decision=decision)
    if decision.allowed:
        task.http = _Http(profile, _secret_for(credentials, profile), opener, timeout)
        task.version = _version_of(catalog, profile)
    return task


def _covering_decision(candidate: EventCandidate, decided: Sequence[AiSuggestionRow]) -> AiSuggestionRow | None:
    """The accepted or declined event this burst is a later version of, if any.

    A burst grows when a late photo lands inside it (a second account, an
    incremental download), which changes its member set and so its key.
    The owner's decision on the burst stands: when at least half of a
    decided event's members, or half of the candidate's, are shared, the
    candidate is that event and is not suggested again.
    """
    members = set(candidate.file_ids)
    for row in decided:
        theirs = set(row.members)
        if not theirs:
            continue
        shared = len(members & theirs)
        if shared and (shared * 2 >= len(theirs) or shared * 2 >= len(members)):
            return row
    return None


def _record_candidates(
    catalog: Catalog, sink: AuditSink, candidates: Sequence[EventCandidate], report: SuggestReport, *, plain: bool = False
) -> None:
    """One `event` row per candidate; open rows for bursts that no longer exist are dropped; decided rows are left alone.

    A candidate that is a grown version of an event the owner accepted or
    declined is covered by that decision and gets no row (`_covering_decision`).
    """
    wanted = {candidate.key: candidate for candidate in candidates}
    for row in catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT, state=SUGGESTION_SUGGESTED):
        if row.key not in wanted:
            catalog.delete_ai_suggestion(row.id)
            report.events_dropped += 1
            sink.emit("suggest.item", {"id": row.id, "kind": SUGGESTION_KIND_EVENT, "key": row.key, "outcome": "dropped", "members": len(row.members)})
    decided = [row for row in catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT) if row.state != SUGGESTION_SUGGESTED]
    for candidate in candidates:
        existing = catalog.ai_suggestion_by_key(candidate.key)
        if existing is not None:
            report.events_kept += 1
            continue
        covering = _covering_decision(candidate, decided)
        if covering is not None:
            report.events_covered += 1
            sink.emit(
                "suggest.item",
                {"kind": SUGGESTION_KIND_EVENT, "key": candidate.key, "outcome": "covered", "members": candidate.count,
                 "decided_id": covering.id, "decided_state": covering.state, **({} if plain else {"decided_text": covering.text})},
            )
            continue
        row = catalog.record_ai_suggestion(
            kind=SUGGESTION_KIND_EVENT, key=candidate.key, text="", members=candidate.file_ids, evidence=candidate.evidence()
        )
        report.events_new += 1
        sink.emit(
            "suggest.item",
            {"id": row.id, "kind": SUGGESTION_KIND_EVENT, "key": row.key, "outcome": "candidate", "members": candidate.count, **candidate.evidence()},
        )


@dataclass
class _RunState:
    task: _Task
    catalog: Catalog
    sink: AuditSink
    report: SuggestReport
    captions: Mapping[int, str]
    people: Mapping[int, tuple[str, ...]]
    by_id: Mapping[int, Any]
    zone: object
    failures: int = 0
    stopped: bool = False
    #: A stop request (Stop, or the window closing) ended the run between requests.
    #: `stopped` alone means it ended on failures.
    interrupted: bool = False
    #: The background lane the documented contract: requests go out through this flight, up to its width at once,
    #: and the audit log carries no provider text (a failure is a fixed category; a proposed name or tag stays in the catalog).
    flight: Flight | None = None
    plain: bool = False
    #: The background lane asks the gate again before each request and before each answer is recorded: the AI settings
    #: in force when the round began. None for a console run, which keeps the one decision it asked for.
    ai: Any = None
    revoked: bool = False

    def _gate_closed(self) -> bool:
        """Silently ask the gate again. A revocation, a removed profile or AI switched off ends the round before the next request."""
        if self.ai is None or gate_still_open(self.profile, "metadata", ai=self.ai, catalog=self.catalog):
            return False
        if not self.revoked:
            self.revoked = self.stopped = True
            decision = authorize(
                self.profile, "suggest", "metadata", ai=effective_ai_config(self.ai, self.catalog), catalog=self.catalog, sink=self.sink
            )
            self.report.refused += 1
            self.sink.emit(
                "suggest.refused",
                {"task": "suggest", "profile": self.profile.name, "payload_kind": decision.payload_kind, "reason": decision.reason},
            )
        return True

    def halted(self) -> bool:
        """True once the run must send nothing more: it failed too often, or a stop was asked for."""
        if not self.stopped and stop_requested():
            self.stopped = True
            self.interrupted = True
        return self.stopped

    @property
    def profile(self) -> AiProfileRow:
        assert self.task.profile is not None
        return self.task.profile

    def ask(self, prompt: str, max_tokens: int, what: str) -> dict | None:
        """One request, parsed; None (and the failure counted) when it failed or was not JSON."""
        assert self.task.http is not None
        if self.halted():
            return None
        self.report.requests += 1
        text, error = _chat_request(self.task.http, self.profile, self.profile.base_url.rstrip("/"), prompt, max_tokens)
        return self._answered(text, error, what)

    def ask_many(self, specs: Sequence[tuple[str, int, str]]) -> Iterator[dict | None]:
        """The answers to these `(prompt, max_tokens, what)` requests, in order, with up to the flight's width of them out at once.

        Each answer is what `ask` would have returned. The next requests
        are sent before this one's answer is read, so a few provider waits
        overlap; the answers are still read, counted and acted on one at a
        time by the caller's thread, and a request not yet read when the
        run halts (a stop, three failures in a row) is dropped. Ends early,
        yielding nothing more, when the run halts.
        """
        assert self.task.http is not None
        send = self.flight.submit if self.flight is not None else Flight(1).submit
        width = self.flight.width if self.flight is not None else 1
        base = self.profile.base_url.rstrip("/")
        out: dict[int, Future] = {}
        try:
            for position, (_prompt, _max_tokens, what) in enumerate(specs):
                if self.halted() or self._gate_closed():
                    return
                for ahead in range(position, min(len(specs), position + width)):
                    if ahead not in out:
                        if self._gate_closed():
                            return
                        out[ahead] = send(_chat_request, self.task.http, self.profile, base, specs[ahead][0], specs[ahead][1])
                ok, answer = settle(out.pop(position))
                if not ok:
                    # A stop request while the answer was out: nothing of it is recorded, the next run asks again.
                    self.stopped = self.interrupted = True
                    return
                if self._gate_closed():
                    # Revoked while the request was out: its answer is not recorded.
                    return
                self.report.requests += 1
                text, error = answer
                yield self._answered(text, error, what)
        finally:
            for future in out.values():
                future.cancel()

    def _answered(self, text: str | None, error: str, what: str) -> dict | None:
        parsed = parse_json_answer(text) if text is not None else None
        if parsed is None:
            self.failures += 1
            self.report.failed += 1
            reason = error or "the answer was not the JSON asked for"
            shown = (error_category(error) if error else "bad_answer") if self.plain else reason
            self.sink.emit("suggest.failed", {"what": what, "profile": self.profile.name, "model": self.profile.model, "reason": shown})
            self.report.message = f"{what}: {self.profile.name} answered {reason}"
            if self.failures >= MAX_CONSECUTIVE_FAILURES:
                self.stopped = True
            return None
        self.failures = 0
        return parsed

    def malformed(self, what: str, reason: str) -> None:
        """A well-formed JSON answer with an entry of the wrong shape: audited and skipped, never a crash and never a stop."""
        self.report.malformed += 1
        self.sink.emit("suggest.malformed", {"what": what, "profile": self.profile.name, "model": self.profile.model, "reason": reason})

    def provenance(self) -> dict[str, str]:
        return {
            "provider": self.profile.name, "provider_type": self.profile.type, "model": self.profile.model, "version": self.task.version,
        }

    def caption_sample(self, file_ids: Iterable[int], limit: int) -> list[str]:
        out: list[str] = []
        for file_id in file_ids:
            caption = self.captions.get(file_id)
            if caption and caption not in out:
                out.append(caption)
            if len(out) >= limit:
                break
        return out

    def people_of(self, file_ids: Iterable[int]) -> list[str]:
        names: list[str] = []
        for file_id in file_ids:
            for name in self.people.get(file_id, ()):
                if name not in names:
                    names.append(name)
        return names


def _name_events(
    state: _RunState, candidates: Sequence[EventCandidate], *, refresh: bool, limit: int | None = None, asked: "Asked | None" = None
) -> bool:
    """A proposed name for every open event that has none (every open event, with `refresh`).

    `limit` caps the requests of this call (the background lane asks a few
    at a time and comes back); `asked` is that lane's memory of events it
    already put to this model, so one the model answered without a usable
    name is not asked about again until the settings change. Returns
    whether open events are still left to ask about.
    """
    by_key = {candidate.key: candidate for candidate in candidates}
    pending: list[tuple[AiSuggestionRow, EventCandidate]] = []
    for row in state.catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT, state=SUGGESTION_SUGGESTED):
        candidate = by_key.get(row.key)
        if candidate is None:
            continue
        if row.text and not refresh and row.model == state.profile.model and row.provider == state.profile.name:
            continue
        if asked is not None and row.key in asked.events:
            continue
        pending.append((row, candidate))
    pending.sort(key=lambda pair: pair[1].start)
    groups = [pending[start : start + EVENT_BATCH] for start in range(0, len(pending), EVENT_BATCH)]
    more = limit is not None and len(groups) > limit
    if limit is not None:
        groups = groups[:limit]
    described_groups = [
        [
            {
                "index": i,
                "start": candidate.start.isoformat(timespec="minutes"),
                "end": candidate.end.isoformat(timespec="minutes"),
                "photos": candidate.count,
                "location": "unknown",
                "people": state.people_of(candidate.file_ids),
                "captions": state.caption_sample(candidate.file_ids, CAPTIONS_PER_EVENT),
            }
            for i, (_row, candidate) in enumerate(group)
        ]
        for group in groups
    ]
    specs = [(_names_prompt(described), MAX_TOKENS_NAMES, "event names") for described in described_groups]
    for group, described, parsed in zip(groups, described_groups, state.ask_many(specs), strict=False):
        if parsed is None:
            continue
        if asked is not None:
            asked.events.update(row.key for row, _candidate in group)
        answers = parsed.get("events")
        if not isinstance(answers, list):
            continue
        for answer in answers:
            if not isinstance(answer, dict):
                continue
            try:
                index = int(answer.get("index"))
            except (TypeError, ValueError, OverflowError):
                continue
            name = _clean_name(answer.get("name"))
            if not (0 <= index < len(group)) or not name:
                continue
            row, candidate = group[index]
            evidence = {**candidate.evidence(), "captions_sent": len(described[index]["captions"]), "people_sent": len(described[index]["people"])}
            updated = state.catalog.record_ai_suggestion(
                kind=SUGGESTION_KIND_EVENT, key=row.key, text=name, members=candidate.file_ids, confidence=_confidence(answer.get("confidence")),
                evidence=evidence, **state.provenance(),
            )
            if updated.state != SUGGESTION_SUGGESTED:
                continue
            state.report.events_named += 1
            state.sink.emit(
                "suggest.item",
                {"id": updated.id, "kind": SUGGESTION_KIND_EVENT, "key": updated.key, "outcome": "named",
                 **({} if state.plain else {"text": name}),
                 "confidence": updated.confidence, "members": candidate.count, **state.provenance()},
            )
    return more


def _tag_photos(
    state: _RunState, items: Sequence[Any], *, refresh: bool, limit: int | None = None, asked: "Asked | None" = None
) -> bool:
    """Up to `MAX_TAGS` tags for every placed, captioned photo this model has not been asked about.

    `limit` and `asked` are the background lane's, as for `_name_events`.
    Returns whether captioned photos are still left to ask about.
    """
    done: set[int] = set()
    if not refresh:
        for row in state.catalog.ai_suggestions(kind=SUGGESTION_KIND_TAG):
            if row.file_id is not None and row.model == state.profile.model and row.provider == state.profile.name:
                done.add(row.file_id)
    if asked is not None:
        done |= asked.photos
    accepted = state.catalog.file_tags()
    pending = [
        item for item in sorted(items, key=lambda item: item.file_id)
        if item.placed and not item.set_aside and not item.needs_review and not item.video
        and item.file_id in state.captions and item.file_id not in done
    ]
    groups = [pending[start : start + TAG_BATCH] for start in range(0, len(pending), TAG_BATCH)]
    more = limit is not None and len(groups) > limit
    if limit is not None:
        groups = groups[:limit]
    described_groups = [
        [
            {
                "id": i,
                "date": _month_words(item),
                "caption": state.captions[item.file_id],
                "people": list(state.people.get(item.file_id, ())),
            }
            for i, item in enumerate(group)
        ]
        for group in groups
    ]
    specs = [(_tags_prompt(described), MAX_TOKENS_TAGS, "tags") for described in described_groups]
    for group, described, parsed in zip(groups, described_groups, state.ask_many(specs), strict=False):
        if parsed is None:
            continue
        if asked is not None:
            asked.photos.update(item.file_id for item in group)
        answers = parsed.get("tags")
        if not isinstance(answers, list):
            continue
        for answer in answers:
            if not isinstance(answer, dict):
                continue
            try:
                index = int(answer.get("id"))
            except (TypeError, ValueError, OverflowError):
                continue
            if not (0 <= index < len(group)) or not isinstance(answer.get("tags"), list):
                continue
            item = group[index]
            kept: list[str] = []
            for raw in answer["tags"]:
                tag = normalize_tag(raw)
                if tag and tag not in kept and tag not in accepted.get(item.file_id, ()):
                    kept.append(tag)
                if len(kept) >= MAX_TAGS:
                    break
            if not kept:
                continue
            state.report.photos_tagged += 1
            for tag in kept:
                row = state.catalog.record_ai_suggestion(
                    kind=SUGGESTION_KIND_TAG, key=tag_key(item.file_id, tag), text=tag, file_id=item.file_id,
                    evidence={"caption": state.captions[item.file_id], "date": described[index]["date"], "people_sent": len(described[index]["people"])},
                    **state.provenance(),
                )
                if row.state != SUGGESTION_SUGGESTED:
                    continue
                state.catalog.apply_generated_tag(row.id)
                state.report.tags_suggested += 1
                state.sink.emit(
                    "suggest.item",
                    {"id": row.id, "kind": SUGGESTION_KIND_TAG, "key": row.key, "outcome": "suggested",
                     **({} if state.plain else {"text": tag}),
                     "file_id": item.file_id, "account": item.account, "path": item.path, **state.provenance()},
                )
    return more


def _month_words(item) -> str:
    if item.year and item.month:
        try:
            return f"{MONTH_NAMES[int(item.month) - 1]} {item.year}"
        except (ValueError, IndexError):
            return f"{item.year}-{item.month}"
    return "unknown date"


def _suggest_albums(state: _RunState, candidates: Sequence[EventCandidate], *, refresh: bool) -> None:
    """Album proposals over the library's events and months, their members the union of what the model named.

    Asked once per provider and model: while this model's album proposals
    are open the question is not repeated; a refresh asks again.
    """
    if not candidates and not state.by_id:
        return
    if not refresh and any(
        row.provider == state.profile.name and row.model == state.profile.model
        for row in state.catalog.ai_suggestions(kind=SUGGESTION_KIND_ALBUM, state=SUGGESTION_SUGGESTED)
    ):
        return
    # Only names a model proposed are sent back as context. An accepted
    # event's name may be one the owner typed, which never leaves the machine.
    names: dict[str, str] = {}
    for row in state.catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT, state=SUGGESTION_SUGGESTED):
        if row.text and row.provider:
            names[row.key] = row.text
    largest = sorted(candidates, key=lambda c: (-c.count, c.start))[:ALBUM_EVENTS_LIMIT]
    largest.sort(key=lambda c: c.start)
    events = [
        {
            "index": i, "name": names.get(candidate.key, "unnamed"), "start": candidate.start.date().isoformat(),
            "end": candidate.end.date().isoformat(), "photos": candidate.count, "location": "unknown",
            "people": state.people_of(candidate.file_ids), "captions": state.caption_sample(candidate.file_ids, CAPTIONS_PER_EVENT // 2),
        }
        for i, candidate in enumerate(largest)
    ]
    by_month: dict[str, list[int]] = {}
    for item in state.by_id.values():
        if item.placed and not item.set_aside and not item.needs_review and item.year and item.month:
            by_month.setdefault(f"{item.year}-{item.month}", []).append(item.file_id)
    months = [
        {"month": month, "photos": len(ids), "people": state.people_of(ids), "captions": state.caption_sample(ids, CAPTIONS_PER_MONTH)}
        for month, ids in sorted(by_month.items())
    ]
    if not events and not months:
        return
    parsed = state.ask(_albums_prompt(events, months), MAX_TOKENS_ALBUMS, "albums")
    if parsed is None:
        return
    answers = parsed.get("albums")
    if not isinstance(answers, list):
        state.malformed("albums", "the answer's albums was not a list")
        return
    lowered = {album.name.lower() for album in state.catalog.albums() if not album.book_year}
    for answer in answers:
        if not isinstance(answer, dict):
            state.malformed("albums", "an album entry was not an object")
            continue
        name = _clean_name(answer.get("name"))
        if not name or name.lower() in lowered:
            continue
        event_values = _list_field(answer, "events")
        month_values = _list_field(answer, "months")
        if event_values is None or month_values is None:
            state.malformed("albums", f"album {name!r}: events and months must be lists")
            continue
        members: set[int] = set()
        used_events: list[int] = []
        used_months: list[str] = []
        for value in event_values:
            try:
                index = int(value)
            except (TypeError, ValueError, OverflowError):
                continue
            if 0 <= index < len(largest):
                members.update(largest[index].file_ids)
                used_events.append(index)
        for value in month_values:
            month = str(value).strip()
            if month in by_month:
                members.update(by_month[month])
                used_months.append(month)
        if len(members) < 2:
            continue
        row = state.catalog.record_ai_suggestion(
            kind=SUGGESTION_KIND_ALBUM, key=album_key(name), text=name, members=sorted(members),
            confidence=_confidence(answer.get("confidence")),
            evidence={"events": [names.get(largest[i].key, "") or _span(largest[i].start, largest[i].end) for i in used_events], "months": used_months, "count": len(members)},
            **state.provenance(),
        )
        if row.state != SUGGESTION_SUGGESTED:
            continue
        lowered.add(name.lower())
        state.report.albums_suggested += 1
        state.sink.emit(
            "suggest.item",
            {"id": row.id, "kind": SUGGESTION_KIND_ALBUM, "key": row.key, "outcome": "suggested", "text": name,
             "members": len(members), "confidence": row.confidence, **state.provenance()},
        )


# ----------------------------------------------------------------------
# The owner's answer
# ----------------------------------------------------------------------


def _row(catalog: Catalog, suggestion_id: int) -> AiSuggestionRow:
    row = catalog.ai_suggestion(int(suggestion_id))
    if row is None:
        raise SuggestError(f"no suggestion with id {suggestion_id}; photoflow suggest list shows them")
    return row


def _open(row: AiSuggestionRow) -> None:
    if row.state == SUGGESTION_ACCEPTED:
        raise SuggestError(f"suggestion {row.id} was already accepted on {row.decided_at}")
    if row.state == SUGGESTION_DECLINED:
        raise SuggestError(f"suggestion {row.id} was declined on {row.decided_at}; photoflow suggest refresh --declined would offer it again")


def _fields(row: AiSuggestionRow) -> dict[str, object]:
    return {
        "id": row.id, "kind": row.kind, "key": row.key, "text": row.text, "file_id": row.file_id, "members": len(row.members),
        "provider": row.provider, "model": row.model, "version": row.version, "confidence": row.confidence,
    }


def _event_name(catalog: Catalog, name: str, row: AiSuggestionRow) -> str:
    """The event album's name: the name, then the name with the start date, then a counter, until one is free."""
    taken = {album.name for album in catalog.albums(ALBUM_KIND_EVENT)}
    if name not in taken:
        return name
    start = str(row.evidence.get("start", ""))[:10]
    dated = f"{name} ({start})" if start else name
    if dated not in taken:
        return dated
    n = 2
    while f"{dated} ({n})" in taken:
        n += 1
    return f"{dated} ({n})"


def accept_suggestion(
    config, *, suggestion_id: int, catalog: Catalog, sink: AuditSink, stream: TextIO, name: str | None = None, via: str = "cli"
) -> AiSuggestionRow:
    """Apply one suggestion: an event album, a tag row, or one of the owner's albums. Refuses a decided row with the reason.

    One transaction: the album or tag and the row's new state land
    together, so an interruption leaves the suggestion open and nothing
    applied, never an album without its decision.
    """
    row = _row(catalog, suggestion_id)
    _open(row)
    catalog.conn.execute("BEGIN IMMEDIATE")
    try:
        decided = _apply(config, row, catalog=catalog, sink=sink, stream=stream, name=name, via=via)
        catalog.conn.execute("COMMIT")
    except BaseException:
        catalog.conn.execute("ROLLBACK")
        raise
    return decided


def _apply(config, row: AiSuggestionRow, *, catalog: Catalog, sink: AuditSink, stream: TextIO, name: str | None, via: str) -> AiSuggestionRow:
    members = [file_id for file_id in row.members if catalog.copy_by_id(file_id) is not None]
    typed = _clean_name(name) if name else ""
    if row.kind == SUGGESTION_KIND_EVENT:
        text = typed or row.text
        if not text:
            raise SuggestError(f"event suggestion {row.id} has no name yet; accept it with --name, or run suggest with AI on to have one proposed")
        if not members:
            raise SuggestError(f"event suggestion {row.id} has no members left in the catalog")
        album_name = _event_name(catalog, text, row)
        start, end = str(row.evidence.get("start", ""))[:16], str(row.evidence.get("end", ""))[:16]
        note = f"{start} to {end}, {len(members)} file(s); suggested by {row.made_by}" + (", named by you" if typed else "")
        try:
            album = catalog.create_album(album_name, ALBUM_KIND_EVENT, note=note)
        except CatalogConflict as exc:  # pragma: no cover - the name was just checked
            raise SuggestError(str(exc)) from exc
        for file_id in members:
            catalog.add_album_member(album.id, file_id)
        if typed:
            catalog.rename_ai_suggestion(row.id, text)
        decided = catalog.decide_ai_suggestion(row.id, SUGGESTION_ACCEPTED, applied_album_id=album.id)
        assert decided is not None
        sink.emit("album.created", {"album_id": album.id, "album": album.name, "kind": album.kind, "note": note})
        sink.emit("suggest.accepted", {**_fields(decided), "via": via, "album_id": album.id, "album": album.name, "named_by_owner": bool(typed)})
        print(f"suggest accept: event {row.id} is now album {album.id} {album.name!r} with {len(members)} file(s); nothing moves", file=stream)
        return decided
    if row.kind == SUGGESTION_KIND_TAG:
        if row.file_id is None or catalog.copy_by_id(row.file_id) is None:
            raise SuggestError(f"tag suggestion {row.id} names a file the catalog no longer has")
        tag = normalize_tag(typed or row.text)
        if not tag:
            raise SuggestError(f"tag suggestion {row.id} has no tag text")
        written = catalog.add_tag(row.file_id, tag, suggestion_id=row.id)
        if typed:
            catalog.rename_ai_suggestion(row.id, tag)
        decided = catalog.decide_ai_suggestion(row.id, SUGGESTION_ACCEPTED)
        assert decided is not None
        sink.emit("suggest.accepted", {**_fields(decided), "via": via, "written": written})
        print(f"suggest accept: file {row.file_id} is tagged {tag!r}" + ("" if written else " (it already was)"), file=stream)
        return decided
    if row.kind == SUGGESTION_KIND_ALBUM:
        text = typed or row.text
        if not text:
            raise SuggestError(f"album suggestion {row.id} has no name")
        if not members:
            raise SuggestError(f"album suggestion {row.id} has no members left in the catalog")
        try:
            album, created = ensure_user_album(text, catalog=catalog, sink=sink, stream=stream)
        except AlbumError as exc:
            raise SuggestError(str(exc)) from exc
        added = sum(1 for file_id in members if catalog.add_album_member(album.id, file_id))
        if typed:
            catalog.rename_ai_suggestion(row.id, text)
        decided = catalog.decide_ai_suggestion(row.id, SUGGESTION_ACCEPTED, applied_album_id=album.id)
        assert decided is not None
        sink.emit("suggest.accepted", {**_fields(decided), "via": via, "album_id": album.id, "album": album.name, "created": created, "added": added})
        print(
            f"suggest accept: album {row.id} {album.name!r} {'created' if created else 'existed'}, {added} file(s) added; nothing moves",
            file=stream,
        )
        return decided
    raise SuggestError(f"suggestion {row.id} has an unknown kind {row.kind!r}")  # pragma: no cover


def decline_suggestion(config, *, suggestion_id: int, catalog: Catalog, sink: AuditSink, stream: TextIO, via: str = "cli") -> AiSuggestionRow:
    """Record the owner's no. The row stays, and its key is never suggested again unless he refreshes with the declined included."""
    row = _row(catalog, suggestion_id)
    _open(row)
    decided = catalog.decide_ai_suggestion(row.id, SUGGESTION_DECLINED)
    assert decided is not None
    sink.emit("suggest.declined", {**_fields(decided), "via": via})
    print(f"suggest decline: {row.kind} {row.id} {row.text!r} declined; it will not be suggested again", file=stream)
    return decided


def refresh_scope(config, catalog: Catalog) -> tuple[str, str] | None:
    """The provider and model a refresh is about: the suggest task's chosen profile, or None with AI off or no profile."""
    ai = getattr(config, "ai", None)
    if ai is None or not ai.enabled:
        return None
    choice = choose_profile("suggest", ai=ai, catalog=catalog)
    if choice.profile is None:
        return None
    return choice.profile.name, choice.profile.model


def refresh_suggestions(
    config, *, catalog: Catalog, sink: AuditSink, stream: TextIO, include_declined: bool = False, credentials=None,
    opener: Opener = _default_opener, timeout: float = REQUEST_TIMEOUT, via: str = "cli",
) -> SuggestReport:
    """Drop this provider and model's open suggestions (and its declined ones when asked) and run again.

    The scope is the suggest task's chosen profile (`refresh_scope`), plus
    the unnamed event candidates, which no model made. Another provider's
    or model's rows, and every accepted row, are left as they are.
    """
    states = [SUGGESTION_SUGGESTED] + ([SUGGESTION_DECLINED] if include_declined else [])
    scope = refresh_scope(config, catalog)
    deleted = catalog.delete_ai_suggestions(states, provider="", model="")
    if scope is not None:
        deleted += catalog.delete_ai_suggestions(states, provider=scope[0], model=scope[1])
    provider, model = scope if scope is not None else ("", "")
    sink.emit("suggest.refreshed", {"deleted": deleted, "include_declined": include_declined, "provider": provider, "model": model, "via": via})
    scoped = f" of {provider} ({model})" if scope is not None else ""
    print(f"suggest refresh: {deleted} suggestion(s){scoped} dropped" + (", declined included" if include_declined else "") + "; running again", file=stream)
    return run_suggest(config, catalog=catalog, sink=sink, stream=stream, credentials=credentials, opener=opener, timeout=timeout, refresh=True)


def forget_suggestions(*, catalog: Catalog, sink: AuditSink, stream: TextIO | None = None, via: str = "cli") -> int:
    """`Forget AI suggestions`: every open suggestion deleted, audited. Accepted albums and tags, and the declines, stay."""
    deleted = catalog.delete_ai_suggestions([SUGGESTION_SUGGESTED])
    sink.emit("suggest.forgotten", {"deleted": deleted, "via": via})
    if stream is not None:
        print(f"suggest: forgot {deleted} open suggestion(s); accepted albums and tags stay", file=stream)
    return deleted


# ----------------------------------------------------------------------
# Listing
# ----------------------------------------------------------------------


def describe(row: AiSuggestionRow) -> str:
    """One line's worth: what the suggestion proposes, for the console and the page."""
    if row.kind == SUGGESTION_KIND_EVENT:
        start, end = str(row.evidence.get("start", ""))[:16], str(row.evidence.get("end", ""))[:16]
        where = f" near {row.evidence['location']}" if row.evidence.get("location") else ""
        name = row.text or "(unnamed; give a name to accept)"
        return f"{name}: {len(row.members)} file(s), {start} to {end}{where}"
    if row.kind == SUGGESTION_KIND_TAG:
        return f"{row.text!r} on file {row.file_id}" + (f" (caption: {row.evidence['caption']})" if row.evidence.get("caption") else "")
    gathered = ", ".join(str(e) for e in (row.evidence.get("events") or []) if e) or ", ".join(row.evidence.get("months") or [])
    return f"{row.text}: {len(row.members)} file(s)" + (f" from {gathered}" if gathered else "")


def format_suggestions(rows: Sequence[AiSuggestionRow]) -> list[str]:
    """`photoflow suggest list`: one line per suggestion with its id, kind, state, text, who made it and when."""
    if not rows:
        return ["no suggestions; photoflow suggest run makes the event candidates (and, with AI on, names, tags and albums)"]
    out: list[str] = []
    for row in rows:
        confidence = f" {row.confidence:.2f}" if row.confidence is not None else ""
        out.append(f"  {row.id:>5}  {row.kind:<5}  {row.state:<9}  {describe(row)}  [{row.made_by}{confidence}, {row.created_at}]")
    return out


def events_of_file(albums: Iterable[AlbumRow]) -> list[str]:
    """The event albums among a file's albums, by name (the inspector's Events line)."""
    return [album.name for album in albums if album.kind == ALBUM_KIND_EVENT]
