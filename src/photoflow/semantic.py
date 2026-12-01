"""The semantic index: captions and embeddings behind the slice 17 gate, and the query embedding. No Qt.

Roadmap slice 19, steering spec sections 7.1 and 7.4. Two AI tasks, both
through `photoflow.providers.authorize` before a byte leaves the process:

* **Captions** (`authorize(profile, "caption", "thumbnail")`). The grid
  thumbnail (`thumbnails.SIZE_GRID`, long edge 256 pixels) is what is
  sent, never the original: a vision model is asked for one short
  sentence about it. The answer is stored in `ai_captions` with the
  profile's name, provider type, model and the version the server
  reported, keyed by the file's current bytes, so a changed file is
  captioned again and "refresh" is one flag. A video has no thumbnail to
  send and is skipped with that reason.
* **Embeddings** (`authorize(profile, "embed", "metadata")`). The text
  embedded is the caption, when there is one, and the file's catalog words
  (its name, its albums, the approved people in it, its kind, its source,
  its month). The text itself is stored beside the vector, so a new album
  name or a fresh caption is seen as a change and the file is embedded
  again; a vector made by another model is stale too, because vectors of
  two models cannot be compared. Without a caption profile the catalog
  words alone are embedded, which already gives a search over names and
  people a little meaning.

`index_batch` is the unit: at most `limit` files that need something,
captions one request each and embeddings `EMBED_BATCH` to a request, one
`index.item` audit line per file, the gate asked once per task per batch
(a revoked authorization is seen within one batch). The Browser's engine
chains batches at the lowest priority after the thumbnail pass, which is
how the index is built off the UI thread; `run_index` is the console's
and the sync's pass, batch after batch under one run row of kind `index`,
resumable because every batch writes its rows before the next starts.
A gate refusal ends that task for the pass with one `index.refused` line
and a message naming the command that would authorize it; nothing is
retried on its own. With `[ai] enabled = false` the pass does nothing and
says so, and the sync step still finishes.

`embed_query` is the search's one call at query time: the owner's plain
words, embedded through the same gate, by the same profile and model the
index was built with. `forget_index` deletes every caption and vector
and is audited; the thumbnails and everything else stay.

Nothing here reaches past the profile's own origin: the transport is
`providers._Http`, which refuses any other URL and follows no redirect,
and every server-controlled string is scrubbed of the key before it is
stored or shown.
"""

from __future__ import annotations

import base64
import re
import urllib.error
from collections.abc import Callable, Collection, Sequence
from concurrent.futures import Future
from dataclasses import dataclass, field
from http.client import HTTPException
from typing import Any, TextIO
from zoneinfo import ZoneInfo

from photoflow import __version__
from photoflow.catalog import (
    RUN_COMPLETE,
    RUN_FAILED,
    RUN_INCOMPLETE,
    RUN_KIND_INDEX,
    RUN_STOPPED,
    AiProfileRow,
    Catalog,
)
from photoflow.exit_codes import ExitCode, RunStatus, exit_code_for
from photoflow.flight import Flight, settle
from photoflow.icloud.ports import AuditSink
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
from photoflow.search import MONTH_NAMES, pack_vector
from photoflow.stop import stop_requested
from photoflow.thumbnails import LOOKUP_PLACEHOLDER, LOOKUP_READY, SIZE_GRID, ThumbnailCache, thumbnails_root_for

__all__ = [
    "CAPTION_BATCH",
    "CAPTION_MAX_TOKENS",
    "CAPTION_PROMPT",
    "EMBED_BATCH",
    "INDEX_BATCH",
    "INDEX_SCOPE",
    "MAX_CONSECUTIVE_FAILURES",
    "OUTCOME_CAPTIONED",
    "OUTCOME_EMBEDDED",
    "OUTCOME_FAILED",
    "OUTCOME_PRESENT",
    "OUTCOME_SKIPPED",
    "EmbedAnswer",
    "IndexBatchReport",
    "IndexReport",
    "catalog_words",
    "embed_query",
    "error_category",
    "forget_index",
    "index_batch",
    "pending",
    "run_index",
    "summary_line",
]

#: What the vision model is asked. One sentence, so the caption fits a cell's reason line and an embedding.
CAPTION_PROMPT = (
    "Describe this photograph in one short sentence for a family photo library: who or what is in it, "
    "the setting and what is happening. Plain words, no preamble, no quotation marks."
)
CAPTION_MAX_TOKENS = 60
#: How many files one `index_batch` takes at most (the GUI's unit and `run_index`'s stride).
INDEX_BATCH = 24
#: Files per caption gate decision (each caption is its own request).
CAPTION_BATCH = INDEX_BATCH
#: Texts per embeddings request.
EMBED_BATCH = 32
#: After this many requests in a row fail, the batch stops and says so rather than looping on a dead endpoint.
MAX_CONSECUTIVE_FAILURES = 3
#: The run row's `period` column for the index pass.
INDEX_SCOPE = "every recorded file"
#: How long a caption or embedding request may take.
REQUEST_TIMEOUT = 120.0
#: The longest caption kept, in characters.
CAPTION_LIMIT = 300

OUTCOME_CAPTIONED = "captioned"
OUTCOME_EMBEDDED = "embedded"
OUTCOME_PRESENT = "present"
OUTCOME_SKIPPED = "skipped"
OUTCOME_FAILED = "failed"

SKIP_VIDEO = "video"
SKIP_NO_THUMBNAIL = "no_thumbnail"
SKIP_PLACEHOLDER = "placeholder"
SKIP_NO_PROFILE = "no_profile"
SKIP_NO_ENDPOINT = "no_embeddings_endpoint"

_WHITESPACE_RE = re.compile(r"\s+")


# ----------------------------------------------------------------------
# Reports
# ----------------------------------------------------------------------


@dataclass
class IndexBatchReport:
    """What one batch did. `more` says whether another batch has work; `stopped` that it ended on failures or refusals."""

    files: int = 0
    captioned: int = 0
    embedded: int = 0
    present: int = 0
    skipped: int = 0
    skipped_by_reason: dict[str, int] = field(default_factory=dict)
    failed: int = 0
    refused: int = 0
    #: The tasks (caption, embed) the gate refused in this batch.
    refused_tasks: list[str] = field(default_factory=list)
    remaining: int = 0
    more: bool = False
    stopped: bool = False
    #: A stop request (Stop, or the window closing) ended the batch between files.
    #: `stopped` is different: the batch ended on failures or refusals.
    interrupted: bool = False
    #: Files that need work but were left for later because the caller said so (`hold`).
    held: int = 0
    message: str = ""
    caption_profile: str = ""
    caption_model: str = ""
    embed_profile: str = ""
    embed_model: str = ""

    def add_skip(self, reason: str) -> None:
        self.skipped += 1
        self.skipped_by_reason[reason] = self.skipped_by_reason.get(reason, 0) + 1


@dataclass
class IndexReport:
    """The numeric outcome of one `photoflow index` pass, as the run row carries it."""

    status: RunStatus
    account: str = ""
    files: int = 0
    captioned: int = 0
    embedded: int = 0
    present: int = 0
    skipped: int = 0
    skipped_by_reason: dict[str, int] = field(default_factory=dict)
    failed: int = 0
    refused: int = 0
    batches: int = 0
    message: str = ""
    caption_profile: str = ""
    caption_model: str = ""
    embed_profile: str = ""
    embed_model: str = ""

    @property
    def exit_code(self) -> ExitCode:
        return exit_code_for(self.status)

    def counts(self) -> dict[str, object]:
        return {
            "files": self.files,
            "captioned": self.captioned,
            "embedded": self.embedded,
            "present": self.present,
            "skipped": self.skipped,
            "skipped_by_reason": dict(self.skipped_by_reason),
            "failed": self.failed,
            "refused": self.refused,
            "batches": self.batches,
            "caption_profile": self.caption_profile,
            "caption_model": self.caption_model,
            "embed_profile": self.embed_profile,
            "embed_model": self.embed_model,
        }

    def absorb(self, batch: IndexBatchReport) -> None:
        self.files += batch.files
        self.captioned += batch.captioned
        self.embedded += batch.embedded
        self.present += batch.present
        self.skipped += batch.skipped
        for reason, count in batch.skipped_by_reason.items():
            self.skipped_by_reason[reason] = self.skipped_by_reason.get(reason, 0) + count
        self.failed += batch.failed
        self.refused += batch.refused
        self.batches += 1
        self.caption_profile = batch.caption_profile or self.caption_profile
        self.caption_model = batch.caption_model or self.caption_model
        self.embed_profile = batch.embed_profile or self.embed_profile
        self.embed_model = batch.embed_model or self.embed_model


@dataclass(frozen=True)
class EmbedAnswer:
    """What embedding the owner's words came to: a vector and the model, or None and the reason."""

    vector: tuple[float, ...] | None
    model: str | None
    profile: str | None
    note: str


# ----------------------------------------------------------------------
# The text a file is embedded as
# ----------------------------------------------------------------------


def catalog_words(item, people: Sequence[str] = (), caption: str | None = None) -> str:
    """The one line embedded for a file: its caption, then every catalog word that says what or when it is."""
    parts: list[str] = []
    if caption:
        parts.append(caption.strip())
    facts: list[str] = [item.name]
    if item.year and item.month:
        try:
            facts.append(f"{MONTH_NAMES[int(item.month) - 1]} {item.year}")
        except (ValueError, IndexError):
            facts.append(f"{item.year}-{item.month}")
    facts.extend(item.album_names)
    facts.extend(getattr(item, "tags", ()))
    facts.extend(people)
    if item.kind:
        facts.append(item.kind)
    if item.media == "video" or item.video:
        facts.append("video")
    facts.append(f"source {item.account}")
    parts.append("; ".join(part for part in facts if part))
    return " | ".join(parts)


# ----------------------------------------------------------------------
# The requests
# ----------------------------------------------------------------------


def _clean_caption(text: str) -> str:
    caption = _WHITESPACE_RE.sub(" ", str(text or "")).strip().strip("\"'").strip()
    if len(caption) > CAPTION_LIMIT:
        caption = caption[: CAPTION_LIMIT - 1].rstrip() + "…"
    return caption


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict) and part.get("type", "text") == "text")
    return ""


def _caption_request(http: _Http, profile: AiProfileRow, base: str, jpeg: bytes) -> tuple[str | None, str]:
    """One caption from the grid thumbnail. `(caption, error)`; an error is a scrubbed message."""
    encoded = base64.b64encode(jpeg).decode("ascii")
    try:
        if profile.type == "anthropic":
            status, _headers, parsed = http.call(
                "POST",
                f"{base}/v1/messages",
                {
                    "model": profile.model,
                    "max_tokens": CAPTION_MAX_TOKENS,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": encoded}},
                                {"type": "text", "text": CAPTION_PROMPT},
                            ],
                        }
                    ],
                },
            )
            if status == 200 and isinstance(parsed, dict):
                return _clean_caption(_content_text(parsed.get("content"))), ""
        else:
            status, _headers, parsed = http.call(
                "POST",
                f"{base}/chat/completions",
                {
                    "model": profile.model,
                    "max_tokens": CAPTION_MAX_TOKENS,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": CAPTION_PROMPT},
                                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{encoded}"}},
                            ],
                        }
                    ],
                },
            )
            if status == 200 and isinstance(parsed, dict):
                choices = parsed.get("choices")
                if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                    message = choices[0].get("message") or {}
                    return _clean_caption(_content_text(message.get("content") if isinstance(message, dict) else "")), ""
                return None, "the answer had no choices"
    except (urllib.error.URLError, HTTPException, OSError, ValueError) as exc:
        return None, scrub(f"request failed ({getattr(exc, 'reason', None) or exc})", http.secret)
    return None, scrub(f"HTTP {status} {_error_text(parsed)}".strip(), http.secret)


def _embeddings_request(http: _Http, profile: AiProfileRow, base: str, texts: Sequence[str]) -> tuple[list[list[float]] | None, str]:
    """Vectors for `texts`, in order. `(vectors, error)`."""
    if profile.type == "anthropic":
        return None, "anthropic has no embeddings endpoint"
    try:
        status, _headers, parsed = http.call("POST", f"{base}/embeddings", {"model": profile.model, "input": list(texts)})
    except (urllib.error.URLError, HTTPException, OSError, ValueError) as exc:
        return None, scrub(f"request failed ({getattr(exc, 'reason', None) or exc})", http.secret)
    if status != 200 or not isinstance(parsed, dict):
        return None, scrub(f"HTTP {status} {_error_text(parsed)}".strip(), http.secret)
    data = parsed.get("data")
    if not isinstance(data, list) or len(data) != len(texts):
        return None, f"the answer held {len(data) if isinstance(data, list) else 'no'} embedding(s) for {len(texts)} text(s)"
    ordered: list[list[float] | None] = [None] * len(texts)
    for position, entry in enumerate(data):
        if not isinstance(entry, dict) or not isinstance(entry.get("embedding"), list):
            return None, "an embedding in the answer was not a list of numbers"
        index = entry.get("index", position)
        try:
            index = int(index)
            vector = [float(v) for v in entry["embedding"]]
        except (TypeError, ValueError):
            return None, "an embedding in the answer was not a list of numbers"
        if not (0 <= index < len(texts)) or not vector:
            return None, "an embedding in the answer was out of place or empty"
        ordered[index] = vector
    if any(vector is None for vector in ordered):
        return None, "the answer skipped a text"
    return [vector for vector in ordered if vector is not None], ""


def error_category(error: str) -> str:
    """A failed request as one fixed word: the audit log of the background lane carries this and never the provider's own text.

    `error` is what `_caption_request` and `_embeddings_request` return,
    already scrubbed of the key. It can still hold whatever the server
    chose to say, so the background lane (`plain=True`) logs only the
    class of the failure: the HTTP status, a transport failure, or an
    answer that was not what was asked for.
    """
    text = error.strip()
    if text.startswith("HTTP "):
        status = text[5:].split(" ", 1)[0]
        return f"http_{status}" if status.isdigit() else "http_error"
    if text.startswith("request failed"):
        return "request_failed"
    if "no embeddings endpoint" in text:
        return "no_embeddings_endpoint"
    return "bad_answer"


def _version_of(catalog: Catalog, profile: AiProfileRow) -> str:
    row = catalog.last_ai_validation(profile.id)
    return row.version if row is not None and row.version else "unknown"


def _secret_for(credentials: CredentialStore | None, profile: AiProfileRow) -> str | None:
    if credentials is None:
        return None
    try:
        return credentials.get(profile.name)
    except Exception:  # noqa: BLE001 - a damaged store is "no key"; the request then fails and says so
        return None


# ----------------------------------------------------------------------
# The query embedding
# ----------------------------------------------------------------------


def embed_query(
    text: str,
    *,
    config,
    catalog: Catalog,
    sink: AuditSink,
    credentials: CredentialStore | None = None,
    opener: Opener = _default_opener,
    timeout: float = DEFAULT_TIMEOUT,
) -> EmbedAnswer:
    """Embed the owner's plain words through the gate, by the `embed` task's profile. Never retried; the note says why not."""
    ai = getattr(config, "ai", None)
    if ai is None or not ai.enabled:
        return EmbedAnswer(None, None, None, "AI is off ([ai] enabled = false); baseline words only")
    choice = choose_profile("embed", ai=ai, catalog=catalog)
    if choice.profile is None:
        return EmbedAnswer(None, None, None, f"no embeddings profile ({choice.reason}); baseline words only")
    profile = choice.profile
    decision = authorize(profile, "embed", "metadata", ai=ai, catalog=catalog, sink=sink)
    if not decision.allowed:
        return EmbedAnswer(None, profile.model, profile.name, f"refused: {decision.reason}; baseline words only")
    http = _Http(profile, _secret_for(credentials, profile), opener, timeout)
    vectors, error = _embeddings_request(http, profile, profile.base_url.rstrip("/"), [text])
    if vectors is None:
        return EmbedAnswer(None, profile.model, profile.name, f"{profile.name} did not embed the words: {error}; baseline words only")
    return EmbedAnswer(tuple(vectors[0]), profile.model, profile.name, "")


# ----------------------------------------------------------------------
# The index pass
# ----------------------------------------------------------------------


@dataclass
class _Task:
    """One of the two tasks as a batch sees it: the profile, its gate decision and its transport."""

    name: str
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


def _task(
    name: str, payload_kind: str, *, ai, catalog: Catalog, sink: AuditSink, credentials, opener, timeout: float
) -> _Task:
    choice = choose_profile(name, ai=ai, catalog=catalog)
    if choice.profile is None:
        return _Task(name, None, choice.reason)
    profile = choice.profile
    decision = authorize(profile, name, payload_kind, ai=ai, catalog=catalog, sink=sink)
    task = _Task(name, profile, choice.reason, decision=decision)
    if decision.allowed:
        task.http = _Http(profile, _secret_for(credentials, profile), opener, timeout)
        task.version = _version_of(catalog, profile)
    return task


def pending(config, catalog: Catalog) -> int:
    """About how many files still want a caption or an embedding. 0 with AI off.

    An estimate from the catalog's counts, for the progress line only:
    which files a batch takes is decided by `index_batch`, file by file,
    because it depends on the profiles, the gate and the text each file
    would be embedded with.
    """
    ai = getattr(config, "ai", None)
    if ai is None or not ai.enabled:
        return 0
    counts = catalog.ai_index_counts()
    return max(0, counts.files - counts.embedded)


def index_batch(
    config,
    *,
    catalog: Catalog,
    sink: AuditSink,
    limit: int = INDEX_BATCH,
    account_name: str | None = None,
    credentials: CredentialStore | None = None,
    opener: Opener = _default_opener,
    timeout: float = REQUEST_TIMEOUT,
    refresh: bool = False,
    seen: set[int] | None = None,
    report_present: bool = False,
    hold: Collection[int] = (),
    flight: Flight | None = None,
    plain: bool = False,
    thumbnails_first: bool = False,
    thumbnail_pass_idle: bool = False,
    leave: Callable[[Any], bool] | None = None,
    skip: Collection[str] = (),
) -> IndexBatchReport:
    """Caption and embed at most `limit` files that need it. See the module docstring.

    `hold` names file ids to leave alone for now (the background
    preparation passes the files whose thumbnail a running check is keeping
    it from making): they are not taken, not marked handled and not
    counted as remaining, only counted in `held`, so they are embedded once,
    with their caption, when the thumbnail exists.

    `account_name` narrows to one source (the sync's per-source step);
    None is every file. `refresh` makes every caption and vector again.
    `seen` (the caller's set across batches) holds file ids this pass
    already handled, so a file whose request failed is not taken again
    by the next batch of the same pass. `report_present` (the console's
    and the sync's pass) counts every file that needs nothing and gives it
    its `index.item` line, once; the Browser's background chain leaves
    them quiet, because it runs on every read.

    The background lane the documented contract adds three things, all off for the
    console. `flight` puts up to its width of caption requests out at once:
    the next files' requests are sent while the answer to the first is
    awaited, and the coordinator (this function, on its own thread) reads
    the answers in order and is the only one that writes the catalog or the
    audit log; a width of one, or no flight, is the serial pass. A stop
    request ends the wait at once and records nothing for a request still
    out. `plain` keeps a provider's own words and an exception's text out of
    the audit log: a failure is logged as a fixed category
    (`error_category`). `thumbnails_first` leaves out a photo whose grid
    thumbnail does not exist yet, instead of embedding its catalog words now
    and again once its caption exists: it is taken as soon as the thumbnail
    is there (a placeholder counts as there, and so does a video, which has
    none to wait for). With `thumbnail_pass_idle` (the pass that makes the
    thumbnails has nothing in hand) a photo that still has no entry has none
    to wait for: its file is missing, fails its hash check or could not be
    written, so it is embedded from its catalog words without a caption, as
    the console does. `leave(item)` names photos to leave alone even then
    (the ones a running check is about to move, which have no thumbnail yet
    and will). `skip` names tasks the caller holds after a refusal:
    they are not asked of the gate again and are left alone, while the other
    task goes on.
    """
    from photoflow.browser import items_from_rows

    report = IndexBatchReport()
    ai = getattr(config, "ai", None)
    if ai is None or not ai.enabled:
        report.message = "AI is off ([ai] enabled = false); nothing indexed"
        return report

    caption_task = (
        _Task("caption", None, "held after a refusal")
        if "caption" in skip
        else _task("caption", "thumbnail", ai=ai, catalog=catalog, sink=sink, credentials=credentials, opener=opener, timeout=timeout)
    )
    embed_task = (
        _Task("embed", None, "held after a refusal")
        if "embed" in skip
        else _task("embed", "metadata", ai=ai, catalog=catalog, sink=sink, credentials=credentials, opener=opener, timeout=timeout)
    )
    for task in (caption_task, embed_task):
        if task.refused:
            assert task.profile is not None and task.decision is not None
            report.refused += 1
            report.refused_tasks.append(task.name)
            sink.emit(
                "index.refused",
                {"task": task.name, "profile": task.profile.name, "payload_kind": task.decision.payload_kind, "reason": task.decision.reason},
            )
    if caption_task.allowed:
        assert caption_task.profile is not None
        report.caption_profile, report.caption_model = caption_task.profile.name, caption_task.profile.model
    if embed_task.allowed:
        assert embed_task.profile is not None
        report.embed_profile, report.embed_model = embed_task.profile.name, embed_task.profile.model
    if not caption_task.allowed and not embed_task.allowed:
        # Refused by the gate: the pass is incomplete and says so. Merely no
        # profile for either task: nothing to do, which is not a failure.
        report.stopped = report.refused > 0
        report.message = _nothing_allowed_message(caption_task, embed_task)
        return report

    zone = _zone(getattr(getattr(config, "period", None), "timezone", None))
    rows = catalog.browser_rows()
    if account_name is not None:
        rows = [row for row in rows if row.account == account_name]
    items = sorted(items_from_rows(rows, zone), key=lambda item: item.file_id)
    captions = catalog.ai_captions()
    embeddings = catalog.ai_embeddings()
    people = catalog.file_people_names()
    cache = ThumbnailCache(thumbnails_root_for(config))
    handled = seen if seen is not None else set()

    def caption_needed(item) -> bool:
        if not caption_task.allowed or item.video:
            return False
        row = captions.get(item.file_id)
        assert caption_task.profile is not None
        if refresh or row is None or row.sha256 != item.sha256:
            return refresh or row is None or row.sha256 != item.sha256
        # Slice 21: a caption the owner accepted from a comparison is his
        # choice, whatever model this pass is configured with; only a
        # refresh he asks for makes it again.
        if row.accepted:
            return False
        return row.model != caption_task.profile.model

    def caption_possible(item) -> bool:
        """There is a grid thumbnail to send. A placeholder or an absent entry is settled until the cache changes.

        Without this a file the cache cannot picture would be pending
        forever, and every new chain would take the same files first.
        """
        return cache.lookup(item.file_id, item.sha256, SIZE_GRID).status == LOOKUP_READY

    def current_caption(item) -> str | None:
        row = captions.get(item.file_id)
        return row.caption if row is not None and row.sha256 == item.sha256 else None

    def embed_text(item, caption: str | None) -> str:
        return catalog_words(item, people.get(item.file_id, ()), caption)

    def embed_needed(item, text: str) -> bool:
        if not embed_task.allowed:
            return False
        row = embeddings.get(item.file_id)
        assert embed_task.profile is not None
        return refresh or row is None or row.sha256 != item.sha256 or row.model != embed_task.profile.model or row.text != text

    def waiting_for_thumbnail(item) -> bool:
        """`thumbnails_first`: the photo has no grid entry yet (not even a placeholder), so it is not this pass's turn."""
        if not thumbnails_first or item.video:
            return False
        if cache.lookup(item.file_id, item.sha256, SIZE_GRID).status in (LOOKUP_READY, LOOKUP_PLACEHOLDER):
            return False
        # No entry. Either it is still to come (the pass is busy, or a check is about to move the file), or none can be made.
        return not thumbnail_pass_idle or (leave is not None and leave(item))

    pending = []
    for item in items:
        if item.file_id in handled or waiting_for_thumbnail(item):
            continue
        if (caption_needed(item) and caption_possible(item)) or embed_needed(item, embed_text(item, current_caption(item))):
            if item.file_id in hold:
                report.held += 1
                continue
            pending.append(item)
        elif report_present:
            handled.add(item.file_id)
            report.files += 1
            report.present += 1
            _emit_item(sink, item, OUTCOME_PRESENT)
    taken, rest = pending[:limit], pending[limit:]
    report.remaining = len(rest)
    report.more = bool(rest)
    if not taken:
        report.message = "the index is complete for every file this pass can reach"
        return report

    failures = 0
    to_embed: list[tuple[Any, str, str | None]] = []
    stopped = False
    interrupted = False
    send = flight.submit if flight is not None else Flight(1).submit
    width = flight.width if flight is not None else 1

    def said(error: str) -> str:
        """What the audit line says of a failure: the provider's scrubbed words for the console, one fixed word for the background."""
        return error_category(error) if plain else error

    def open_for(task: _Task, payload_kind: str) -> bool:
        """Ask the gate again, silently, before a request leaves and before an answer is recorded.

        The gate was asked once for the batch. A revocation (or AI switched
        off) while the batch runs takes effect before the next request is
        sent; a request already out finishes, and its answer is dropped. The
        refusal is audited once, through `authorize`.
        """
        if not task.allowed:
            return False
        assert task.profile is not None
        if gate_still_open(task.profile, payload_kind, ai=ai, catalog=catalog):
            return True
        task.decision = authorize(task.profile, task.name, payload_kind, ai=effective_ai_config(ai, catalog), catalog=catalog, sink=sink)
        if task.refused:
            assert task.decision is not None
            report.refused += 1
            report.refused_tasks.append(task.name)
            sink.emit(
                "index.refused",
                {"task": task.name, "profile": task.profile.name, "payload_kind": task.decision.payload_kind, "reason": task.decision.reason},
            )
        return task.allowed

    def flush_embeddings() -> None:
        nonlocal failures, stopped, interrupted
        if not to_embed or not embed_task.allowed:
            return
        assert embed_task.profile is not None and embed_task.http is not None
        profile = embed_task.profile
        for start in range(0, len(to_embed), EMBED_BATCH):
            group = to_embed[start : start + EMBED_BATCH]
            if not open_for(embed_task, "metadata"):
                to_embed.clear()
                return
            ok, answer = settle(
                send(_embeddings_request, embed_task.http, profile, profile.base_url.rstrip("/"), [text for _item, text, _c in group])
            )
            if not ok:
                # A stop request while the answer was out: nothing of this group is recorded, the files are taken next run.
                interrupted = True
                return
            if not open_for(embed_task, "metadata"):
                # Revoked while the request was out: its answer is not recorded.
                to_embed.clear()
                return
            vectors, error = answer
            if vectors is None:
                failures += 1
                for item, _text, _caption in group:
                    report.failed += 1
                    _emit_item(sink, item, OUTCOME_FAILED, task="embed", message=said(error))
                report.message = f"embed: {profile.name} answered {error}"
                if failures >= MAX_CONSECUTIVE_FAILURES or error == "anthropic has no embeddings endpoint":
                    stopped = True
                continue
            failures = 0
            catalog.record_ai_embeddings(
                (item.file_id, item.sha256, text, pack_vector(vector), len(vector), profile.name, profile.type, profile.model, embed_task.version)
                for (item, text, _caption), vector in zip(group, vectors, strict=True)
            )
            for (item, text, caption), vector in zip(group, vectors, strict=True):
                report.embedded += 1
                _emit_item(sink, item, OUTCOME_EMBEDDED, task="embed", model=profile.model, dims=len(vector), text_chars=len(text))
        to_embed.clear()

    #: Caption requests already out, by file id: the bytes sent and the future that will hold the answer.
    sent: dict[int, tuple[bytes, Future]] = {}

    def send_caption(item, lookup, *, loud: bool) -> tuple[bytes, Future] | None:
        """Put this photo's caption request out. None when its thumbnail cannot be read (said, with `loud`)."""
        assert caption_task.profile is not None and caption_task.http is not None
        if not open_for(caption_task, "thumbnail"):
            return None
        try:
            jpeg = lookup.path.read_bytes()
        except OSError as exc:
            if loud:
                report.add_skip(SKIP_NO_THUMBNAIL)
                _emit_item(
                    sink, item, OUTCOME_SKIPPED, task="caption", reason=SKIP_NO_THUMBNAIL,
                    message="disk_error" if plain else f"{type(exc).__name__}: {exc}",
                )
            return None
        profile = caption_task.profile
        return jpeg, send(_caption_request, caption_task.http, profile, profile.base_url.rstrip("/"), jpeg)

    def send_ahead(position: int) -> None:
        """The requests of the photos after this one, so their answers are on the way while this one is awaited."""
        for item in taken[position + 1 : position + width]:
            if item.file_id in sent or not caption_needed(item):
                continue
            lookup = cache.lookup(item.file_id, item.sha256, SIZE_GRID)
            if lookup.status != LOOKUP_READY or lookup.path is None:
                continue
            entry = send_caption(item, lookup, loud=False)
            if entry is not None:
                sent[item.file_id] = entry

    try:
        for position, item in enumerate(taken):
            if stopped:
                break
            if stop_requested():
                # Between files: every caption already made is recorded, and the
                # files not reached are not marked handled, so the next run takes them.
                interrupted = True
                break
            handled.add(item.file_id)
            report.files += 1
            caption = current_caption(item)
            did_something = False
            if caption_task.allowed and item.video and caption is None:
                report.add_skip(SKIP_VIDEO)
                _emit_item(sink, item, OUTCOME_SKIPPED, task="caption", reason=SKIP_VIDEO, message="a video has no thumbnail to send")
            elif caption_needed(item):
                assert caption_task.profile is not None and caption_task.http is not None
                lookup = cache.lookup(item.file_id, item.sha256, SIZE_GRID)
                if lookup.status == LOOKUP_PLACEHOLDER:
                    report.add_skip(SKIP_PLACEHOLDER)
                    _emit_item(sink, item, OUTCOME_SKIPPED, task="caption", reason=SKIP_PLACEHOLDER, message=f"the thumbnail cache holds a {lookup.reason} placeholder")
                elif lookup.status != LOOKUP_READY or lookup.path is None:
                    report.add_skip(SKIP_NO_THUMBNAIL)
                    _emit_item(sink, item, OUTCOME_SKIPPED, task="caption", reason=SKIP_NO_THUMBNAIL, message="no grid thumbnail yet; run photoflow thumbnails")
                else:
                    entry = sent.pop(item.file_id, None) or send_caption(item, lookup, loud=True)
                    if entry is not None:
                        jpeg, future = entry
                        send_ahead(position)
                        ok, answer = settle(future)
                        if not ok:
                            # A stop request while the answer was out: this photo is not handled, the next run takes it.
                            handled.discard(item.file_id)
                            report.files -= 1
                            interrupted = True
                            break
                        text, error = answer
                        profile = caption_task.profile
                        if not open_for(caption_task, "thumbnail"):
                            pass  # revoked while the request was out: its answer is not recorded
                        elif text is None:
                            failures += 1
                            report.failed += 1
                            _emit_item(sink, item, OUTCOME_FAILED, task="caption", message=said(error))
                            report.message = f"caption: {profile.name} answered {error}"
                            if failures >= MAX_CONSECUTIVE_FAILURES:
                                stopped = True
                        else:
                            failures = 0
                            did_something = True
                            caption = text
                            catalog.record_ai_caption(
                                item.file_id, sha256=item.sha256, caption=text, provider=profile.name, provider_type=profile.type,
                                model=profile.model, version=caption_task.version,
                            )
                            report.captioned += 1
                            # The caption itself stays in the catalog, where "Forget AI index"
                            # can delete it; the audit line keeps the outcome and the provenance.
                            _emit_item(sink, item, OUTCOME_CAPTIONED, task="caption", model=profile.model, caption_chars=len(text), thumbnail_bytes=len(jpeg))
            text = embed_text(item, caption)
            if embed_needed(item, text):
                to_embed.append((item, text, caption))
                did_something = True
                if len(to_embed) >= EMBED_BATCH:
                    flush_embeddings()
                    if interrupted:
                        break
            elif not did_something:
                report.present += 1
                _emit_item(sink, item, OUTCOME_PRESENT)
    finally:
        # Requests not read are not awaited: a stop, or three failures in a row, leaves the rest out and unrecorded.
        for _jpeg, future in sent.values():
            future.cancel()
    if interrupted:
        # No further request goes out after a stop request. The embeddings
        # still queued are made next run: the captions they come from are saved.
        report.interrupted = True
        report.more = False
        return report
    # The embeddings queued so far go out even when the captions stopped:
    # the embedding request is its own, and every taken file gets its line.
    flush_embeddings()
    if interrupted:
        report.interrupted = True
        report.more = False
        return report
    if stopped:
        report.stopped = True
        report.more = False
    elif not report.message:
        bits = []
        if not caption_task.allowed:
            bits.append(f"captions not made: {_task_reason(caption_task)}")
        if not embed_task.allowed:
            bits.append(f"embeddings not made: {_task_reason(embed_task)}")
        report.message = "; ".join(bits)
    return report


def _task_reason(task: _Task) -> str:
    if task.profile is None:
        return task.reason
    if task.decision is not None and not task.decision.allowed:
        return f"refused for {task.profile.name}: {task.decision.reason}"
    return ""


def _nothing_allowed_message(caption_task: _Task, embed_task: _Task) -> str:
    return "nothing indexed: " + "; ".join(f"{task.name}: {_task_reason(task)}" for task in (caption_task, embed_task))


def _emit_item(sink: AuditSink, item, outcome: str, **fields: object) -> None:
    record: dict[str, object] = {
        "account": item.account,
        "file_id": item.file_id,
        "path": item.path,
        "sha256": item.sha256,
        "outcome": outcome,
    }
    record.update(fields)
    sink.emit("index.item", record)


def run_index(
    config,
    *,
    account_name: str,
    sink: AuditSink,
    catalog: Catalog,
    stream: TextIO,
    refresh: bool = False,
    credentials: CredentialStore | None = None,
    opener: Opener = _default_opener,
    timeout: float = REQUEST_TIMEOUT,
    batch: int = INDEX_BATCH,
) -> IndexReport:
    """The pass over one source, batch after batch, under one run row. The console's and the sync's form.

    `config` is `photoflow.cli.Config`, typed loosely so this module does
    not import the CLI. Resumable: a file whose caption and vector are
    current is one dictionary lookup, and every batch is written before
    the next starts. The run row is opened before the first batch and
    closed from the outcome, or as interrupted or failed if the process
    escapes, the contract the other passes keep.
    """
    account = config.source(account_name)
    run_id = catalog.start_run(account=account.name, period=INDEX_SCOPE, kind=RUN_KIND_INDEX)
    sink.emit(
        "index.started",
        {"account": account.name, "photoflow_version": __version__, "refresh": refresh, "run_row": run_id, "ai_enabled": bool(getattr(config.ai, "enabled", False))},
    )
    try:
        report = IndexReport(status=RunStatus.OK, account=account.name)
        catalog.drop_stale_ai_index()
        seen: set[int] = set()
        while True:
            result = index_batch(
                config, catalog=catalog, sink=sink, limit=batch, account_name=account.name, credentials=credentials,
                opener=opener, timeout=timeout, refresh=refresh, seen=seen, report_present=True,
            )
            report.absorb(result)
            if result.message:
                report.message = result.message
            if result.interrupted:
                report.status = RunStatus.STOPPED
                report.message = "Stopped after the current photo. Run it again to continue."
                break
            if result.stopped:
                report.status = RunStatus.INCOMPLETE
                break
            if not result.more:
                break
        if report.refused and report.status is RunStatus.OK:
            report.status = RunStatus.INCOMPLETE
        if report.failed and report.status is RunStatus.OK:
            report.status = RunStatus.INCOMPLETE
        return _finish(sink, report, stream, catalog, run_id)
    except BaseException as exc:
        closed = catalog.run(run_id)
        if closed is not None and not closed.finished:
            interrupted = isinstance(exc, (KeyboardInterrupt, SystemExit))
            catalog.finish_run(
                run_id,
                status=RUN_INCOMPLETE if interrupted else RUN_FAILED,
                counts={"interrupted": True} if interrupted else {"crashed": True},
            )
        raise


def _finish(sink: AuditSink, report: IndexReport, stream: TextIO, catalog: Catalog, run_id: int) -> IndexReport:
    status = RUN_STOPPED if report.status is RunStatus.STOPPED else RUN_COMPLETE if report.status is RunStatus.OK else RUN_INCOMPLETE
    catalog.finish_run(run_id, status=status, counts=report.counts())
    sink.emit(
        "index.finished",
        {"account": report.account, "status": report.status, "exit_code": int(report.exit_code), "message": report.message, **report.counts()},
    )
    print(summary_line(report), file=stream)
    return report


def summary_line(report: IndexReport) -> str:
    skipped = ""
    if report.skipped_by_reason:
        skipped = " (" + ", ".join(f"{reason} {count}" for reason, count in sorted(report.skipped_by_reason.items())) + ")"
    who = []
    if report.caption_profile:
        who.append(f"captions by {report.caption_profile} ({report.caption_model})")
    if report.embed_profile:
        who.append(f"embeddings by {report.embed_profile} ({report.embed_model})")
    line = (
        f"index {report.account}: {report.status}; {report.files} file(s) looked at in {report.batches} batch(es), "
        f"{report.captioned} captioned, {report.embedded} embedded, {report.present} present, {report.skipped} skipped{skipped}, "
        f"{report.failed} failed, {report.refused} task(s) refused by the gate"
    )
    if who:
        line += "; " + ", ".join(who)
    if report.message:
        line += f". {report.message}"
    return line


def forget_index(*, catalog: Catalog, sink: AuditSink, stream: TextIO | None = None, via: str = "cli") -> tuple[int, int]:
    """Delete every caption and every vector, audited. The thumbnails, the profiles and the authorizations stay."""
    captions, embeddings = catalog.forget_ai_index()
    sink.emit("index.forgotten", {"captions": captions, "embeddings": embeddings, "via": via})
    if stream is not None:
        print(f"index: forgot {captions} caption(s) and {embeddings} embedding(s); the catalog holds no AI index now", file=stream)
    return captions, embeddings


def _zone(name: str | None):
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError):
        return None

