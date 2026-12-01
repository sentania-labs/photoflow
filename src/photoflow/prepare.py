'Getting photos ready in the background, apart from a check the documented contract. No Qt, no threads.'

from __future__ import annotations

import hashlib
import io
import sqlite3
import time
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from photoflow import classify, faces, semantic, suggest, thumbnails, variants, verify
from photoflow.library_scan import run_library_scan
from photoflow.albums import rebuild_book_years
from photoflow.catalog import (
    LIBRARY_SOURCE,
    PREPARE_ACCOUNT,
    RUN_COMPLETE,
    RUN_FAILED,
    RUN_INCOMPLETE,
    RUN_KIND_CLASSIFY,
    RUN_KIND_FACES,
    RUN_KIND_INDEX,
    RUN_KIND_LIBRARY,
    RUN_KIND_SUGGEST,
    RUN_KIND_THUMBNAILS,
    RUN_KIND_VARIANTS,
    RUN_KIND_VERIFY,
    RUN_STOPPED,
    SUGGESTION_KIND_EVENT,
    SUGGESTION_SUGGESTED,
    Catalog,
    CopyRecord,
)
from photoflow.exit_codes import RunStatus
from photoflow.flight import Flight
from photoflow.icloud.ports import AuditSink
from photoflow.pool import SERIAL, Pool
from photoflow.providers import effective_ai_config
from photoflow.stop import stop_requested

__all__ = [
    "AI_IN_FLIGHT",
    "CATEGORY_CATALOG",
    "CATEGORY_CATALOG_BUSY",
    "CATEGORY_DISK",
    "CATEGORY_ERROR",
    "CATEGORY_UNAVAILABLE",
    "LANE_AI",
    "LANE_LOCAL",
    "PREPARE_ACCOUNT",
    "PREPARE_SCOPE",
    "PREPARE_SUGGEST_ACCOUNT",
    "STAGES",
    "STAGE_ALBUMS",
    "STAGE_CLASSIFY",
    "STAGE_FACES",
    "STAGE_INDEX",
    "STAGE_LIBRARY",
    "STAGE_SUGGEST",
    "STAGE_THUMBNAILS",
    "STAGE_VARIANTS",
    "STAGE_VERIFY",
    "STATE_IDLE",
    "STATE_PAUSED",
    "STATE_WORKING",
    "VERIFY_EVERY",
    "VERIFY_SWEEP_LIMIT",
    "AiPreparation",
    "Foreground",
    "Preparation",
    "Progress",
]

#: The `runs.period` text of a background pass. The rows are filed under
#: `catalog.PREPARE_ACCOUNT`.
PREPARE_SCOPE = "background preparation"
#: The account the AI lane's suggestion rows are filed under. Not `PREPARE_ACCOUNT`: the Suggestions page's own
#: run rows are kind `suggest` under `library`, and a lane that starts must close only the rows of its own.
PREPARE_SUGGEST_ACCOUNT = "background suggestions"

LANE_LOCAL = "local"
LANE_AI = "ai"

STAGE_LIBRARY = "library"
STAGE_ALBUMS = "albums"
STAGE_THUMBNAILS = "thumbnails"
STAGE_CLASSIFY = "classify"
STAGE_VARIANTS = "variants"
STAGE_FACES = "faces"
STAGE_INDEX = "index"
STAGE_SUGGEST = "suggest"
STAGE_VERIFY = "verify"
#: The passes, in the order a round takes them (the local lane's, then the AI lane's two, then the slow check).
STAGES = (
    STAGE_LIBRARY,
    STAGE_ALBUMS,
    STAGE_THUMBNAILS,
    STAGE_CLASSIFY,
    STAGE_VARIANTS,
    STAGE_FACES,
    STAGE_INDEX,
    STAGE_SUGGEST,
    STAGE_VERIFY,
)

STATE_IDLE = "idle"
STATE_WORKING = "working"
STATE_PAUSED = "paused"

#: Why a pass was closed `failed`. A fixed list: the audit log and the help
#: report carry one of these words and never an exception's own text.
CATEGORY_CATALOG_BUSY = "catalog_busy"
CATEGORY_CATALOG = "catalog_error"
CATEGORY_DISK = "disk_error"
CATEGORY_UNAVAILABLE = "unavailable"
CATEGORY_ERROR = "error"

#: Files one pass takes before the next pass gets its turn. Small for the
#: slow passes, so a thumbnail someone scrolled to is never further away
#: than one of these; larger for the two that only read the cache.
SLICE_THUMBNAILS = 16
SLICE_CLASSIFY = 200
SLICE_VARIANTS = 200
SLICE_FACES = 8
#: A batch of the AI lane: files per gate decision for the index, requests per gate decision for the suggestions.
SLICE_INDEX = semantic.INDEX_BATCH
SLICE_SUGGEST = suggest.ROUND_REQUESTS
SLICE_VERIFY = 8
#: Rows read per query while a pass looks for its next files.
SCAN_PAGE = 500

#: How long a file's last check stands before the slow re-hash looks at it
#: again, and how many files one sweep re-hashes at most. Together they make
#: the "rotating slice": a sweep takes the files longest unchecked, a few
#: hundred at a time, and a library comes round about weekly.
VERIFY_EVERY = timedelta(days=7)
VERIFY_SWEEP_LIMIT = 400

#: How often the global regrouping steps (look-alike groups, people) run
#: while their pass is still catching up behind the thumbnails. They run
#: once more when the pass has nothing left.
REGROUP_EVERY_SECONDS = 600.0
#: How long the loop waits between looks while a job that moves library
#: files holds it.
HOLD_SECONDS = 0.2

#: Provider requests the AI lane keeps in flight the documented contract: between `flight.MIN_IN_FLIGHT` and `flight.MAX_IN_FLIGHT`, never above.
AI_IN_FLIGHT = 3
#: How long the AI lane leaves a task alone after the gate refused it, and after three requests in a row failed. Either
#: ends sooner when an AI setting or authorization changes: the two things that could make the answer different.
AI_REFUSED_SECONDS = 1800.0
AI_FAILED_SECONDS = 300.0


@dataclass(frozen=True)
class Foreground:
    """What the window's own worker is doing, as far as the background has to care.

    `checking`: a check, a download or an import is running, so files in
    the waiting folder are about to be moved. `moving`: a job that moves
    or rewrites files already in the library is running (a date
    correction, a consolidation, a repair), so no original is opened until
    it ends. `faces` and `verifying`: the person started that same pass
    themselves, so the background leaves it to them. `busy`: something the
    person asked for is running or waiting its turn, so the helpers drop to
    one and leave the rest of the machine to it.
    """

    checking: bool = False
    moving: bool = False
    faces: bool = False
    verifying: bool = False
    busy: bool = False


@dataclass(frozen=True)
class Progress:
    """What Home's one line shows. `stage` is one of `STAGES`, empty when there is nothing to say."""

    state: str = STATE_IDLE
    stage: str = ""
    done: int = 0
    total: int = 0

    @property
    def active(self) -> bool:
        """There is a line to show: work in hand, or a pause the person can end."""
        return self.state == STATE_PAUSED or (self.state == STATE_WORKING and bool(self.stage))


def _category(exc: BaseException) -> str:
    if isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc).lower():
        return CATEGORY_CATALOG_BUSY
    if isinstance(exc, sqlite3.Error):
        return CATEGORY_CATALOG
    if isinstance(exc, OSError):
        return CATEGORY_DISK
    if isinstance(exc, faces.FacesError):
        return CATEGORY_UNAVAILABLE
    return CATEGORY_ERROR


def _numeric(counts: dict[str, object]) -> dict[str, int]:
    return {key: value for key, value in counts.items() if isinstance(value, int) and not isinstance(value, bool)}


class _Stage:
    """One pass as the loop sees it: what is left, the next few files, the work, and its run row."""

    name = ""
    kind = ""
    #: The `runs.account` this pass's rows are filed under.
    account = PREPARE_ACCOUNT
    slice = 1
    #: Whether this pass opens an original (and so must leave the waiting folder alone during a check).
    opens_originals = False
    #: Whether a file needs its thumbnail entry before this pass can take it.
    needs_thumbnail = False

    def __init__(self, prep: "Preparation") -> None:
        self.prep = prep
        self.run_id: int | None = None
        self.failed = ""
        #: File id to the sha256 this pass settled it under without writing a row. Kept while the window is open.
        self.settled: dict[int, str] = {}
        #: Files that could not be done yet in this sweep. Offered again by the next full sweep.
        self.deferred: set[int] = set()
        #: Pending files waiting for their thumbnail, and the ones whose thumbnail has since been made.
        self.waiting: set[int] = set()
        self.ready: deque[int] = deque()
        self.cursor: int | None = None
        self.scanned = False
        self.pending = 0
        self.total = 0
        self.changed = False
        self.report: object = None
        #: The AI lane's: asked nothing of the provider before this time (it refused, or kept failing).
        self.held_until = 0.0

    # -- what a pass says about itself ------------------------------------

    def hold(self, seconds: float) -> None:
        """Ask nothing of the provider for this long (the gate said no, or three requests in a row failed)."""
        self.held_until = self.prep.clock() + seconds

    def held(self) -> bool:
        return self.prep.clock() < self.held_until

    def forget(self) -> None:
        """An AI setting or authorization changed: what this pass remembered about the provider no longer holds."""
        self.held_until = 0.0

    def release_in(self) -> float | None:
        """Seconds until the earliest hold of this pass ends, None when none is running."""
        left = self.held_until - self.prep.clock()
        return left if left > 0 else None

    def available(self) -> bool:
        """Whether this pass can run at all right now (AI on, a provider chosen, no check in the way)."""
        return True

    def new_report(self) -> object:
        return None

    def count(self) -> tuple[int, int]:
        """`(files still to do, files this pass covers)`, for the progress line."""
        return 0, 0

    def fetch(self, before_id: int | None, limit: int) -> list[CopyRecord]:
        return []

    def work(self, copies: list[CopyRecord]) -> bool:
        """Do these files. True when a stop request cut the page short."""
        return False

    def wrap_up(self, *, final: bool) -> None:
        """The pass's global step (grouping), after its files. `final` when the pass has nothing left."""

    def counts(self) -> dict[str, object]:
        counts = getattr(self.report, "counts", None)
        return dict(counts()) if callable(counts) else {}

    def unfinished(self) -> bool:
        """Files this sweep could not settle: the row closes `incomplete`."""
        return bool(self.deferred or self.waiting)

    # -- the loop's side ----------------------------------------------------

    def begin(self, *, retry: bool) -> None:
        """Start a sweep: look from the newest file again, and with `retry` offer the deferred files again."""
        self.cursor = None
        self.scanned = False
        self.waiting.clear()
        self.ready.clear()
        self.failed = ""
        if retry:
            self.deferred.clear()
        if self.report is None:
            self.report = self.new_report()

    def recount(self) -> None:
        pending, total = self.count()
        known = sum(1 for file_id in self.settled if file_id not in self.deferred)
        self.pending = max(0, pending - known)
        self.total = total

    def _eligible(self, copy: CopyRecord, foreground: Foreground) -> bool:
        assert copy.id is not None
        if self.settled.get(copy.id) == copy.sha256 or copy.id in self.deferred:
            return False
        self.settled.pop(copy.id, None)
        if self.opens_originals and foreground.checking and self.prep.in_waiting_folder(copy):
            # A check is about to move this file. It is taken when the check ends.
            self.deferred.add(copy.id)
            return False
        if self.needs_thumbnail and not self.prep.view.listed(copy):
            self.waiting.add(copy.id)
            return False
        return True

    def take(self, limit: int, foreground: Foreground) -> list[CopyRecord]:
        """The next files to work on: the ones whose thumbnail just arrived, then on down the catalog."""
        taken: list[CopyRecord] = []
        while self.ready and len(taken) < limit:
            copy = self.prep.catalog.copy_by_id(self.ready.popleft())
            if copy is not None and self._eligible(copy, foreground):
                taken.append(copy)
        while not self.scanned and len(taken) < limit:
            rows = self.fetch(self.cursor, SCAN_PAGE)
            for copy in rows:
                if len(taken) >= limit:
                    # The rest of this page is read again next round, from the last row looked at.
                    break
                self.cursor = copy.id
                if self._eligible(copy, foreground):
                    taken.append(copy)
            else:
                if len(rows) < SCAN_PAGE:
                    self.scanned = True
        return taken

    def thumbnails_made(self, file_ids: Iterable[int]) -> None:
        """These files have their thumbnail now: the ones this pass was waiting on are next in line."""
        for file_id in file_ids:
            if file_id in self.waiting or file_id in self.deferred:
                self.waiting.discard(file_id)
                self.deferred.discard(file_id)
                self.ready.append(file_id)

    def caught_up(self) -> bool:
        """Nothing left for this sweep, and nothing still to come from the thumbnail pass."""
        if not self.scanned or self.ready:
            return False
        thumbs = self.prep.thumbnail_stage
        return not self.waiting or (thumbs.scanned and not thumbs.ready) or bool(thumbs.failed)

    def round(self, foreground: Foreground) -> bool:
        """One turn. True when it did some work."""
        if self.failed or not self.available():
            return False
        copies = self.take(self.slice, foreground)
        if not copies:
            self.wrap_up(final=self.caught_up())
            return False
        self.prep.open_run(self)
        self.prep.say(self)
        stopped = self.work(copies)
        if stopped:
            self.recount()
        else:
            self.pending = max(0, self.pending - sum(1 for copy in copies if copy.id not in self.deferred))
        self.prep.say(self)
        return True


class _Thumbnails(_Stage):
    name = STAGE_THUMBNAILS
    kind = RUN_KIND_THUMBNAILS
    slice = SLICE_THUMBNAILS
    opens_originals = True

    def new_report(self) -> object:
        return thumbnails._Counts()

    def count(self) -> tuple[int, int]:
        prep = self.prep
        return thumbnails.pending(prep.catalog, prep.accounts, prep.view), prep.catalog.file_count(prep.accounts)

    def fetch(self, before_id: int | None, limit: int) -> list[CopyRecord]:
        return thumbnails.next_pending(self.prep.catalog, self.prep.accounts, before_id=before_id, limit=limit)

    def _eligible(self, copy: CopyRecord, foreground: Foreground) -> bool:
        if self.prep.view.settled(copy):
            return False
        return super()._eligible(copy, foreground)

    def work(self, copies: list[CopyRecord], *, announce: bool = True) -> bool:
        prep = self.prep
        counts = self.report
        counts.stopped = False
        touched, retry = thumbnails.prepare_page(
            copies, cache=prep.cache, view=prep.view, sink=prep.sink, counts=counts, pool=prep.pool
        )
        self.deferred.update(retry)
        made = [file_id for file_id in touched if file_id not in retry]
        if made:
            prep.thumbnails_made(made, announce=announce)
        return bool(counts.stopped)

    def counts(self) -> dict[str, object]:
        counts = self.report.as_dict()
        counts.pop("remaining", None)
        return counts

    def unfinished(self) -> bool:
        return bool(self.deferred)


class _Classify(_Stage):
    name = STAGE_CLASSIFY
    kind = RUN_KIND_CLASSIFY
    slice = SLICE_CLASSIFY
    needs_thumbnail = True

    def new_report(self) -> object:
        return classify.ClassifyReport(status=RunStatus.OK, account=PREPARE_ACCOUNT)

    def count(self) -> tuple[int, int]:
        prep = self.prep
        return (
            classify.pending(prep.config, prep.catalog, prep.accounts),
            prep.catalog.file_count(prep.accounts, skip_suffixes=thumbnails.VIDEO_SUFFIXES),
        )

    def fetch(self, before_id: int | None, limit: int) -> list[CopyRecord]:
        return classify.next_pending(self.prep.config, self.prep.catalog, self.prep.accounts, before_id=before_id, limit=limit)

    def work(self, copies: list[CopyRecord]) -> bool:
        prep = self.prep
        judged = self.report.judged
        retry, stopped = classify.classify_page(
            prep.config, copies, catalog=prep.catalog, sink=prep.sink, report=self.report, pool=prep.pool
        )
        self.deferred.update(retry)
        self.changed = self.changed or self.report.judged > judged
        return stopped


class _Variants(_Stage):
    name = STAGE_VARIANTS
    kind = RUN_KIND_VARIANTS
    slice = SLICE_VARIANTS
    needs_thumbnail = True
    #: The hashing reads each original's header for its pixel size.
    opens_originals = True

    def __init__(self, prep: "Preparation") -> None:
        super().__init__(prep)
        self.grouped_at: float | None = None
        self.hashed_since_grouping = False

    def new_report(self) -> object:
        return variants.VariantsReport(status=RunStatus.OK, account=PREPARE_ACCOUNT)

    def count(self) -> tuple[int, int]:
        prep = self.prep
        return (
            variants.pending(prep.config, prep.catalog, prep.accounts),
            prep.catalog.file_count(prep.accounts, skip_suffixes=thumbnails.VIDEO_SUFFIXES),
        )

    def fetch(self, before_id: int | None, limit: int) -> list[CopyRecord]:
        return variants.next_pending(self.prep.config, self.prep.catalog, self.prep.accounts, before_id=before_id, limit=limit)

    def work(self, copies: list[CopyRecord]) -> bool:
        prep = self.prep
        hashed = self.report.hashed
        settled, retry, stopped = variants.hash_page(
            prep.config, copies, catalog=prep.catalog, sink=prep.sink, report=self.report, pool=prep.pool
        )
        by_id = {copy.id: copy for copy in copies}
        for file_id in settled:
            self.settled[file_id] = by_id[file_id].sha256
        self.deferred.update(retry)
        self.hashed_since_grouping = self.hashed_since_grouping or self.report.hashed > hashed
        return stopped

    def wrap_up(self, *, final: bool) -> None:
        """Group what was hashed: when the hashing has nothing left, and every so often while it is catching up.

        A date decision or a move into the library marks a file's hash
        pending again (the one link from filing to this pass), so the
        grouping also runs when nothing was hashed but something is pending.
        """
        prep = self.prep
        if final:
            if self.grouped_at is not None and not self.hashed_since_grouping and not prep.catalog.has_pending_hashes():
                return
        elif not self.hashed_since_grouping or (
            self.grouped_at is not None and prep.clock() - self.grouped_at < REGROUP_EVERY_SECONDS
        ):
            return
        if not prep.catalog.has_pending_hashes():
            self.grouped_at = prep.clock()
            self.hashed_since_grouping = False
            return
        prep.open_run(self)
        written = self.report.groups_written + self.report.groups_dissolved
        if variants.regroup(prep.config, catalog=prep.catalog, sink=prep.sink, report=self.report):
            self.grouped_at = prep.clock()
            self.hashed_since_grouping = False
            self.report.groups = len(prep.catalog.variant_member_counts())
            self.changed = self.changed or self.report.groups_written + self.report.groups_dissolved > written


class _Faces(_Stage):
    name = STAGE_FACES
    kind = RUN_KIND_FACES
    slice = SLICE_FACES
    needs_thumbnail = True

    def __init__(self, prep: "Preparation") -> None:
        super().__init__(prep)
        self.engine: faces.FaceEngine | None = None
        self.engine_score: float | None = None
        #: The thread cap the engine was built with (None: a test's own engine, or none built yet).
        self.engine_threads: int | None = None
        self.grouped_at: float | None = None
        self.usable = False
        self.refused = False

    def begin(self, *, retry: bool) -> None:
        super().begin(retry=retry)
        self.refused = False
        self.usable = self._usable()

    def unfinished(self) -> bool:
        return self.refused or super().unfinished()

    def _usable(self) -> bool:
        """AI on, a faces provider chosen, and the models and runtime here. Quiet when not: nothing runs, nothing is logged."""
        prep = self.prep
        ai = prep.config.ai
        if ai is None or not getattr(ai, "enabled", False):
            return False
        try:
            if faces.faces_provider(ai, prep.catalog).profile is None:
                return False
            settings = faces.faces_config_for(prep.config)
            if prep.face_engine is not None:
                self.engine = prep.face_engine
            else:
                self._tune(settings.min_score)
        except faces.FacesError:
            return False
        except Exception:  # noqa: BLE001 - a broken profile table is "no provider"; the People page says why
            return False
        return True

    def _tune(self, min_score: float) -> None:
        """Build the engine for the thread cap that holds now: the face pass's own, and one thread while a check runs.

        The ONNX runtime has a thread pool of its own and the cap is fixed
        when its session is made, so the engine is made again when the cap
        changes (a check began, or ended) rather than left to take every
        core from the work around it. Two small sessions: cheap to remake.
        """
        want = max(1, int(self.prep.face_threads(self.prep.foreground())))
        if self.engine is None or self.engine_score != min_score or self.engine_threads != want:
            self.engine = faces.OnnxFaceEngine(min_score=min_score, threads=want)
            self.engine_score, self.engine_threads = min_score, want

    def available(self) -> bool:
        return self.usable and self.engine is not None and not self.prep.foreground().faces

    def new_report(self) -> object:
        return faces.FacesReport(status=RunStatus.OK, account=PREPARE_ACCOUNT)

    def count(self) -> tuple[int, int]:
        prep = self.prep
        if not self.usable or self.engine is None:
            return 0, 0
        return (
            faces.pending(prep.catalog, prep.accounts, self.engine),
            prep.catalog.file_count(prep.accounts, skip_suffixes=thumbnails.VIDEO_SUFFIXES),
        )

    def fetch(self, before_id: int | None, limit: int) -> list[CopyRecord]:
        assert self.engine is not None
        return faces.next_pending(self.prep.catalog, self.prep.accounts, self.engine, before_id=before_id, limit=limit)

    def work(self, copies: list[CopyRecord]) -> bool:
        prep = self.prep
        if prep.face_engine is None:
            try:
                self._tune(faces.faces_config_for(prep.config).min_score)
            except faces.FacesError:
                self.usable = False
                self.refused = True
                return False
        # The gate is asked here, once for every page of files.
        try:
            session = faces.open_session(
                prep.config, catalog=prep.catalog, sink=prep.sink, engine=self.engine, credentials=prep.credentials, opener=prep.opener
            )
        except faces.FacesError:
            # Refused (no authorization, no key): the gate's own audit line says so.
            # Nothing is scanned until a sweep after the settings change.
            self.usable = False
            self.refused = True
            return False
        report = self.report
        report.provider, report.model, report.version = session.engine.provider, session.engine.model, session.engine.version
        report.locality = session.decision.locality
        scanned = report.scanned
        settled, retry, stopped = faces.scan_page(session, copies, catalog=prep.catalog, sink=prep.sink, report=report)
        by_id = {copy.id: copy for copy in copies}
        for file_id in settled:
            self.settled[file_id] = by_id[file_id].sha256
        self.deferred.update(retry)
        if report.scanned > scanned:
            self.changed = True
        return stopped

    def wrap_up(self, *, final: bool) -> None:
        """Work out the units and the questions again (`faces.match_faces`): when the catalog says they are stale.

        Stale is the catalog's word, not this connection's memory: a face
        was found (here, by the console, or by an earlier window that was
        closed before its matching), or the owner took something back on
        the People page. So nothing is owed to remembering what this
        window scanned, and a matching another connection asked for is
        picked up too. While the scanning is still catching up the
        matching runs every so often rather than after every page of
        files; once nothing is left to scan it runs as soon as it is
        stale. It compares every unnamed face with every other, so it is
        never run when the People page opens, only here.
        """
        prep = self.prep
        if not prep.catalog.face_match_state().stale:
            return
        if not final and self.grouped_at is not None and prep.clock() - self.grouped_at < REGROUP_EVERY_SECONDS:
            return
        if stop_requested():
            return
        prep.open_run(self)

        def between_blocks() -> bool:
            # The matching can take tens of seconds on a big library: a thumbnail someone is looking at does not wait for it.
            prep._serve_requests()
            return stop_requested()

        matching = faces.match_faces(prep.catalog, faces.faces_config_for(prep.config), prep.sink, should_stop=between_blocks)
        if matching.stopped:
            return
        self.report.unnamed, self.report.units, self.report.questions = matching.faces, matching.units, matching.questions
        self.grouped_at = prep.clock()
        self.changed = True


class _Index(_Stage):
    """Captions and embeddings. The pass picks its own files (`semantic.index_batch`): which ones depends on the gate.

    The AI lane's first pass. It takes a photo once its thumbnail exists
    (`thumbnails_first`), puts a few caption requests out at once
    (`prep.flight`), and logs a fixed word for a failure, never the
    provider's own. A gate that refused the batch is not asked again for
    `AI_REFUSED_SECONDS`, and three requests in a row that failed leave the
    provider alone for `AI_FAILED_SECONDS`; an AI setting changing ends
    either at once.
    """

    name = STAGE_INDEX
    kind = RUN_KIND_INDEX
    slice = SLICE_INDEX

    def __init__(self, prep: "Preparation") -> None:
        super().__init__(prep)
        self.seen: set[int] = set()
        self.done = False
        self.incomplete = False
        self.task_held_until: dict[str, float] = {}

    def forget(self) -> None:
        super().forget()
        self.seen = set()
        self.task_held_until = {}

    def captions_held(self) -> bool:
        """Captioning is on hold for a while (the whole pass, or the caption task alone): captions are still to come."""
        return self.held() or self.task_held_until.get("caption", 0.0) > self.prep.clock()

    def release_in(self) -> float | None:
        now = self.prep.clock()
        lefts = [left for left in (super().release_in(), *(until - now for until in self.task_held_until.values())) if left is not None and left > 0]
        return min(lefts) if lefts else None

    def begin(self, *, retry: bool) -> None:
        super().begin(retry=retry)
        self.done = False
        self.incomplete = False
        if retry:
            self.seen = set()

    def new_report(self) -> object:
        return semantic.IndexReport(status=RunStatus.OK, account=PREPARE_ACCOUNT)

    def enabled(self) -> bool:
        ai = self.prep.config.ai
        return ai is not None and bool(getattr(ai, "enabled", False)) and not self.held()

    def available(self) -> bool:
        return self.enabled()

    def count(self) -> tuple[int, int]:
        prep = self.prep
        if not self.enabled():
            return 0, 0
        return semantic.pending(prep.config, prep.catalog), prep.catalog.file_count(prep.accounts)

    def unfinished(self) -> bool:
        return self.incomplete

    def round(self, foreground: Foreground) -> bool:
        prep = self.prep
        if self.failed or self.done or not self.available():
            return False
        if self.run_id is not None or self.pending > 0:
            prep.say(self)
        # Asked through the gate inside, once for this batch of files. A photo with no thumbnail yet is left until it
        # has one (`thumbnails_first`): the local lane is busy, or a running check is about to move the file. Once the
        # local lane has nothing in hand, a photo that still has none cannot get one and is embedded from its words.
        now = prep.clock()
        batch = semantic.index_batch(
            prep.config, catalog=prep.catalog, sink=prep.sink, limit=self.slice, credentials=prep.credentials,
            seen=self.seen, flight=prep.flight, plain=True, thumbnails_first=True,
            thumbnail_pass_idle=prep.local_idle(),
            leave=(lambda item: prep.path_in_waiting_folder(item.path)) if foreground.checking else None,
            skip=[name for name, until in self.task_held_until.items() if now < until],
            **({"opener": prep.opener} if prep.opener is not None else {}),
        )
        worked = bool(batch.files)
        if worked:
            prep.open_run(self)
            report = self.report
            report.files += batch.files
            report.captioned += batch.captioned
            report.embedded += batch.embedded
            report.present += batch.present
            report.skipped += batch.skipped
            report.failed += batch.failed
            report.refused += batch.refused
            for reason, count in batch.skipped_by_reason.items():
                report.skipped_by_reason[reason] = report.skipped_by_reason.get(reason, 0) + count
            report.caption_profile = batch.caption_profile or report.caption_profile
            report.caption_model = batch.caption_model or report.caption_model
            report.embed_profile = batch.embed_profile or report.embed_profile
            report.embed_model = batch.embed_model or report.embed_model
            self.changed = self.changed or batch.captioned > 0
        self.incomplete = self.incomplete or batch.stopped or batch.failed > 0 or batch.refused > 0
        if batch.refused:
            until = prep.clock() + AI_REFUSED_SECONDS
            for name in batch.refused_tasks:
                self.task_held_until[name] = until
            if not batch.caption_profile and not batch.embed_profile:
                self.held_until = until
        elif batch.stopped or (batch.failed and not batch.captioned and not batch.embedded):
            self.hold(AI_FAILED_SECONDS)
        if batch.interrupted or not batch.more:
            self.done = not batch.interrupted
        self.pending = batch.remaining if batch.more else 0
        if worked:
            prep.say(self)
        return worked and not self.done and not batch.interrupted


class _Suggest(_Stage):
    """Event ideas: the candidates from time and place (no AI), then names and tags behind the gate (AI on only).

    The AI lane's second pass. The candidates are cut when the local lane
    has caught up with what it was doing (a thumbnail carries the photo's
    position) and the dates or the thumbnails changed since the last cut;
    the cut is idempotent and moves nothing. Names and tags wait for the
    search words (`_Index`): a name proposed before the photos were
    captioned is a worse name that is never asked for again. Each round is
    one gate decision and at most `slice` requests, a few in flight at
    once. Broader album suggestions remain available through the console.
    """

    name = STAGE_SUGGEST
    kind = RUN_KIND_SUGGEST
    account = PREPARE_SUGGEST_ACCOUNT
    slice = SLICE_SUGGEST

    def __init__(self, prep: "Preparation") -> None:
        super().__init__(prep)
        self.asked = suggest.Asked()
        self.scope: suggest.Scope | None = None
        #: What the candidates were last cut from, and what a cut now would be cut from.
        self.cut_from: str | None = None
        self.cut_now: str | None = None
        self.asking_done = False
        self.incomplete = False

    def begin(self, *, retry: bool) -> None:
        super().begin(retry=retry)
        self.scope = None
        self.cut_now = None
        self.asking_done = False
        self.incomplete = False

    def forget(self) -> None:
        super().forget()
        self.asked.forget()

    def new_report(self) -> object:
        return suggest.SuggestReport()

    def count(self) -> tuple[int, int]:
        rows = self.prep.catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT, state=SUGGESTION_SUGGESTED)
        return sum(1 for row in rows if not row.text), len(rows)

    def unfinished(self) -> bool:
        return self.incomplete

    def _ai_on(self) -> bool:
        ai = self.prep.config.ai
        return ai is not None and bool(getattr(ai, "enabled", False))

    def _key(self) -> str:
        """What a cut of the candidates would be made from: the dates, the thumbnails made so far and the cutting rules."""
        if self.cut_now is None:
            settings = suggest._suggest_config(self.prep.config)
            dates = self.prep.catalog.book_year_dates()
            seed = repr((settings, self.prep.thumbnail_epoch(), dates))
            self.cut_now = hashlib.sha256(seed.encode("utf-8")).hexdigest()
        return self.cut_now

    def _scope(self) -> suggest.Scope:
        if self.scope is None:
            self.scope = suggest.build_scope(self.prep.config, catalog=self.prep.catalog, sink=self.prep.sink)
        return self.scope

    def _cut_due(self, foreground: Foreground) -> bool:
        # Behind the local lane: its thumbnails carry the positions, and a library file mid-move is not opened.
        return self.prep.local_idle() and not foreground.moving and self._key() != self.cut_from

    def _asking_ready(self) -> bool:
        index = self.prep.index_stage
        # Behind the captions: a name made from no caption is kept for good, so a caption wait that is only
        # temporary (a refusal, a run of failures) is not a reason to go ahead without them.
        return self._ai_on() and not self.held() and not self.asking_done and index.done and not index.captions_held()

    def round(self, foreground: Foreground) -> bool:
        if self.failed:
            return False
        worked = False
        if self._cut_due(foreground):
            worked = self._cut() or worked
        if self._asking_ready():
            worked = self._ask() or worked
        return worked

    def _cut(self) -> bool:
        prep = self.prep
        report = self.report
        prep.open_run(self)
        prep.say(self)
        self.scope = None
        scope = self._scope()
        before = (report.events_new, report.events_dropped)
        suggest.record_event_candidates(scope, catalog=prep.catalog, sink=prep.sink, report=report)
        from photoflow.events import rebuild
        rebuild(prep.config, prep.catalog)
        self.cut_from = self._key()
        self.changed = self.changed or (report.events_new, report.events_dropped) != before
        return True

    def _ask(self) -> bool:
        prep = self.prep
        report = self.report
        outcome = suggest.ask_round(
            prep.config, self._scope(), catalog=prep.catalog, sink=prep.sink, report=report, asked=self.asked,
            credentials=prep.credentials, flight=prep.flight, limit=self.slice,
            **({"opener": prep.opener} if prep.opener is not None else {}),
        )
        if outcome.refused:
            self.hold(AI_REFUSED_SECONDS)
            self.incomplete = True
            self.asking_done = True
            return False
        if outcome.stopped or outcome.failed:
            self.hold(AI_FAILED_SECONDS)
            self.incomplete = True
        if outcome.interrupted or outcome.stopped or not outcome.more:
            self.asking_done = True
        if not outcome.asked:
            return False
        prep.open_run(self)
        self.changed = self.changed or report.events_named > 0 or report.tags_suggested > 0
        self.pending, self.total = self.count()
        prep.say(self)
        return not self.asking_done


class _Verify(_Stage):
    """The slow re-hash, a few files at a time, the longest unchecked first. Never during a check."""

    name = STAGE_VERIFY
    kind = RUN_KIND_VERIFY
    slice = SLICE_VERIFY
    opens_originals = True

    def __init__(self, prep: "Preparation") -> None:
        super().__init__(prep)
        self.taken = 0

    def begin(self, *, retry: bool) -> None:
        super().begin(retry=retry)
        self.taken = 0

    def new_report(self) -> object:
        return verify.VerifyReport(status=RunStatus.OK)

    def _cutoff(self) -> str:
        return (self.prep.now() - VERIFY_EVERY).isoformat(timespec="seconds")

    def available(self) -> bool:
        foreground = self.prep.foreground()
        return not (foreground.checking or foreground.moving or foreground.verifying)

    def count(self) -> tuple[int, int]:
        prep = self.prep
        return verify.pending(prep.catalog, prep.accounts, checked_before=self._cutoff()), prep.catalog.file_count(prep.accounts)

    def due(self) -> bool:
        """Whether a sweep would find a file to check (the idle look asks)."""
        if not self.available():
            return False
        pending, _total = self.count()
        return pending > len(self.settled)

    def take(self, limit: int, foreground: Foreground) -> list[CopyRecord]:
        left = min(limit, VERIFY_SWEEP_LIMIT - self.taken)
        if left <= 0:
            self.scanned = True
            return []
        # Files this pass leaves to the owner (set aside) never get a row, so they are read past here.
        rows = verify.next_pending(
            self.prep.catalog, self.prep.accounts, checked_before=self._cutoff(), limit=left + len(self.settled) + len(self.deferred)
        )
        taken = [copy for copy in rows if self._eligible(copy, foreground)][:left]
        if not taken:
            self.scanned = True
        return taken

    def work(self, copies: list[CopyRecord]) -> bool:
        prep = self.prep
        assert self.run_id is not None
        report = self.report
        damaged = report.missing + report.modified

        def moving() -> bool:
            foreground = prep.foreground()
            return foreground.checking or foreground.moving or foreground.verifying

        left, stopped = verify.verify_page(copies, catalog=prep.catalog, sink=prep.sink, run_id=self.run_id, report=report, moving=moving)
        by_id = {copy.id: copy for copy in copies}
        for file_id in left:
            self.settled[file_id] = by_id[file_id].sha256
        self.taken += len(copies)
        self.changed = self.changed or report.missing + report.modified > damaged
        return stopped

    def counts(self) -> dict[str, object]:
        report = self.report
        return {
            "checked": report.checked, "ok": report.ok, "missing": report.missing, "modified": report.modified,
            "set_aside": report.set_aside, "repair": False, "background": True,
        }

    def unfinished(self) -> bool:
        return False


def _face_threads(foreground: Foreground) -> int:
    """The face pass's ONNX thread cap now: its own cap, and one thread while a check is running and a click matters."""
    return 1 if foreground.checking else faces.thread_cap()


class Preparation:
    """The stages and the loop over them, for one thread and its own catalog connection. See the module docstring.

    `foreground()` says what the window's worker is doing (`Foreground`).
    `tasks(preparation)` runs whatever a person has asked for by name (find
    faces, find event ideas) and is called between any two pages of any
    pass, ahead of the rest of the sweep. `requests()` hands over, and forgets, the file ids someone scrolled to:
    their thumbnails are made before anything else, between any two pages
    of any pass. `on_progress` gets a `Progress` whenever the line on Home
    would change; `on_thumbnails` the ids whose entries were just made;
    `rescan()` is asked between rounds and answers None, or whether to
    offer the deferred files again, when something woke the loop while it
    was already sweeping (a check ended): the sweep then looks from the
    newest file again instead of ending first. `workers` is how many
    helpers the local lane may use at most (`photoflow.pool.default_workers`
    when None); `pool` is for a test that brings its own.
    """

    def __init__(
        self,
        config,
        *,
        catalog: Catalog,
        sink: AuditSink,
        credentials=None,
        foreground: Callable[[], Foreground] = Foreground,
        requests: Callable[[], Sequence[int]] = tuple,
        tasks: Callable[[Preparation], None] = lambda preparation: None,
        rescan: Callable[[], bool | None] = lambda: None,
        on_progress: Callable[[Progress], None] = lambda progress: None,
        on_thumbnails: Callable[[tuple[int, ...]], None] = lambda file_ids: None,
        face_engine=None,
        face_threads: Callable[[Foreground], int] | None = None,
        opener=None,
        workers: int | None = None,
        pool: Pool | None = None,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._base_config = config
        self.config = config
        self.catalog = catalog
        self.sink = sink
        self.credentials = credentials
        self.foreground = foreground
        self.requests = requests
        self.tasks = tasks
        self.rescan = rescan
        self.on_progress = on_progress
        self.on_thumbnails = on_thumbnails
        self.face_engine = face_engine
        #: How many threads the ONNX runtime may use for the face pass right now (`faces.thread_cap`, and one during a check).
        self.face_threads = face_threads or _face_threads
        self.opener = opener
        self.clock = clock
        self.now = now
        self.sleep = sleep
        # Every source, and the library folder's own files (`LIBRARY_SOURCE`): a photo the owner copied in
        # by hand is prepared like any other.
        self.accounts: list[str] = [*config.source_names(), LIBRARY_SOURCE]
        self.cache = thumbnails.ThumbnailCache(thumbnails.thumbnails_root_for(config))
        self.view = thumbnails.CacheView(self.cache)
        self.pool = pool if pool is not None else Pool(workers, width=self._helpers_now)
        self.progress = Progress()
        self.changed = False
        self._staging = Path(config.staging_root)
        self._book_years: str | None = None
        #: Whether the last look at the library folder found something to record.
        self.library_changed = False
        self._data_version: int | None = None
        self._started = False
        self.thumbnail_stage = _Thumbnails(self)
        self.verify_stage = _Verify(self)
        self.stages: tuple[_Stage, ...] = self._make_stages()

    def _make_stages(self) -> tuple[_Stage, ...]:
        """The passes of this lane, in the order a round takes them."""
        return (self.thumbnail_stage, _Classify(self), _Variants(self), _Faces(self), self.verify_stage)

    # -- the helpers ---------------------------------------------------------

    def _helpers_now(self) -> int:
        """How many helpers may be at work right now: one while a check runs or the person is waiting on something."""
        foreground = self.foreground()
        if foreground.checking or foreground.busy:
            return 1
        return self.pool.workers

    def effective_config(self):
        """The configuration as a request run on this thread sees it: the AI settings as the catalog's profiles make them."""
        return replace(self._base_config, ai=effective_ai_config(self._base_config.ai, self.catalog))

    def close(self) -> None:
        """End the helper threads, after the files they are on. Safe to call twice."""
        self.pool.close()

    # -- what the stages ask of the loop -----------------------------------

    def in_waiting_folder(self, copy: CopyRecord) -> bool:
        return self.path_in_waiting_folder(copy.path)

    def path_in_waiting_folder(self, path: str) -> bool:
        try:
            Path(path).relative_to(self._staging)
        except ValueError:
            return False
        return True

    def hold_release_in(self) -> float | None:
        """Seconds until the earliest hold of any pass ends (the AI lane's refusal and failure waits), None when none is running."""
        lefts = [left for left in (stage.release_in() for stage in self.stages) if left is not None]
        return min(lefts) if lefts else None

    def thumbnails_made(self, file_ids: Sequence[int], *, announce: bool = True) -> None:
        for stage in self.stages:
            if stage.needs_thumbnail:
                stage.thumbnails_made(file_ids)
        if announce:
            self.on_thumbnails(tuple(file_ids))

    def open_run(self, stage: _Stage) -> None:
        if stage.run_id is None:
            stage.run_id = self.catalog.start_run(account=stage.account, period=PREPARE_SCOPE, kind=stage.kind)

    def say(self, stage: _Stage | None) -> None:
        """Tell Home how far `stage` is, or with None that there is nothing left to say."""
        if stage is None:
            progress = Progress()
        else:
            total = max(stage.total, 0)
            progress = Progress(STATE_WORKING, stage.name, max(0, min(total, total - stage.pending)), total)
        if progress != self.progress:
            self.progress = progress
            self.on_progress(progress)

    # -- the idle look ------------------------------------------------------

    def data_version(self) -> int:
        """SQLite's counter of changes other connections have committed: unchanged means nobody else wrote."""
        return int(self.catalog.conn.execute("PRAGMA data_version").fetchone()[0])

    def something_changed(self) -> bool:
        """Whether another connection has written the catalog since the last sweep began."""
        return self._data_version is None or self.data_version() != self._data_version

    def verify_due(self) -> bool:
        return self.verify_stage.due()

    # -- the sweep ----------------------------------------------------------

    def start(self) -> None:
        """Once per connection: close the rows a force-closed window left open."""
        if self._started:
            return
        self._started = True
        kinds: dict[str, list[str]] = {}
        for stage in self.stages:
            kinds.setdefault(stage.account, []).append(stage.kind)
        closed = sum(self.catalog.close_abandoned_runs(account, found) for account, found in kinds.items())
        if closed:
            self.sink.emit("prepare.abandoned_runs_closed", {"runs": closed})
        self._close_abandoned_library_runs()

    def _close_abandoned_library_runs(self) -> None:
        """A scan of the library folder cut off by a force close leaves its row open too (the local lane's to close)."""
        self.catalog.close_abandoned_runs(LIBRARY_SOURCE, [RUN_KIND_LIBRARY])

    def _begin(self, *, retry: bool) -> None:
        self._data_version = self.data_version()
        self.config = replace(self._base_config, ai=effective_ai_config(self._base_config.ai, self.catalog))
        self.view.refresh()
        self.catalog.drop_stale_classifications()
        self.catalog.drop_stale_perceptual_hashes()
        for stage in self.stages:
            stage.begin(retry=retry)

    def _library_now(self) -> bool:
        """Look at the library folder itself, before anything else, so what the owner copied in is seen first.

        The scan (`photoflow.library_scan`) reads names, sizes and dates and
        hashes only what is new or changed; it adopts new photos where they
        sit, follows moves and edits, and hides what was deleted by hand. It
        needs no account and never calls iCloud, and it is not held up by a
        check (it leaves files a move is still making alone). It writes its
        own run row, like the book years. False when a stop request ended
        the wait or the walk; True otherwise. A scan that fails is reported
        by category and the other passes go on.
        """
        if stop_requested() or not self._hold():
            return False
        progress = Progress(STATE_WORKING, STAGE_LIBRARY, 0, 0)
        if progress != self.progress:
            self.progress = progress
            self.on_progress(progress)
        try:
            report = run_library_scan(
                self.config, sink=self.sink, catalog=self.catalog, stream=io.StringIO(), keep_quiet_run=False
            )
        except Exception as exc:  # noqa: BLE001 - the folder is looked at again by the next sweep; the other passes go on
            self.sink.emit("prepare.pass", {"pass": STAGE_LIBRARY, "status": RUN_FAILED, "category": _category(exc)})
            return True
        self.library_changed = bool(
            report.new or report.moved or report.edited or report.removed or report.returned
            or report.mismatches_new or report.mismatches_cleared
        )
        if self.library_changed:
            self.changed = True
        return not stop_requested()

    def look_at_library(self) -> bool:
        """The idle look at the folder: scan it alone and say whether it changed anything (a sweep should follow)."""
        self.start()
        self.library_changed = False
        self._begin_config()
        self._library_now()
        changed, self.library_changed = self.library_changed, False
        if not changed:
            self.say(None)
        return changed

    def _begin_config(self) -> None:
        self.config = replace(self._base_config, ai=effective_ai_config(self._base_config.ai, self.catalog))

    def _removals_now(self) -> None:
        """Erase the face data whose thirty days are up the documented contract. Runs whether or not AI is on: it is the owner's deletion."""
        try:
            moment = datetime.now(UTC).isoformat(timespec="seconds")
            if any(row.erase_after <= moment for row in self.catalog.removals()):
                if faces.erase_due_removals(self.config, catalog=self.catalog, sink=self.sink):
                    self.changed = True
        except Exception as exc:  # noqa: BLE001 - tried again by the next sweep; the other passes go on
            self.sink.emit("prepare.pass", {"pass": "face_removals", "status": RUN_FAILED, "category": _category(exc)})

    def _book_years_now(self) -> None:
        """The book year albums, when a date changed since the last look. Catalog only; moves no file."""
        dates = self.catalog.book_year_dates()
        digest = hashlib.sha256(repr((self.config.book_year_start, self.config.period.timezone, dates)).encode("utf-8")).hexdigest()
        if digest == self._book_years:
            return
        progress = Progress(STATE_WORKING, STAGE_ALBUMS, 0, 0)
        if progress != self.progress:
            self.progress = progress
            self.on_progress(progress)
        try:
            report = rebuild_book_years(self.config, catalog=self.catalog, sink=self.sink, stream=io.StringIO())
        except Exception as exc:  # noqa: BLE001 - the albums are rebuilt by the next sweep; the other passes go on
            self.sink.emit("prepare.pass", {"pass": STAGE_ALBUMS, "status": RUN_FAILED, "category": _category(exc)})
            return
        self._book_years = digest
        if report.albums_created or report.albums_removed or report.albums_respanned or report.members_added or report.members_removed:
            self.changed = True

    def _serve_requests(self) -> None:
        """Thumbnails someone is looking at, ahead of everything else.

        Every cell asked for is answered, made or not, so a screen waiting
        on one never waits for ever: a file that is not on disk, or that a
        check is about to move, stays a placeholder for now and its cell is
        repainted again when a later sweep does make it.
        """
        wanted = list(dict.fromkeys(int(file_id) for file_id in self.requests()))
        if not wanted:
            return
        stage = self.thumbnail_stage
        foreground = self.foreground()
        copies = []
        for file_id in wanted:
            copy = self.catalog.copy_by_id(file_id)
            if copy is None or self.view.settled(copy):
                continue
            if not (foreground.checking and self.in_waiting_folder(copy)):
                # A file a check is about to move waits for the check to end, like any other.
                copies.append(copy)
        if copies and not stage.failed:
            self.open_run(stage)
            try:
                stage.work(copies, announce=False)
            except Exception as exc:  # noqa: BLE001
                self._fail(stage, exc)
        self.on_thumbnails(tuple(wanted))

    def serve(self) -> None:
        """Only the thumbnails someone scrolled to, with no sweep around them (the loop was idle or paused)."""
        self.start()
        stage = self.thumbnail_stage
        if stage.report is None:
            stage.report = stage.new_report()
        try:
            self._serve_requests()
        finally:
            self._close_runs(stopped=False)

    def _hold(self) -> bool:
        """Wait while a job that moves library files runs. False when a stop request ended the wait."""
        while self.foreground().moving:
            if stop_requested():
                return False
            self.sleep(HOLD_SECONDS)
        return not stop_requested()

    def _fail(self, stage: _Stage, exc: BaseException) -> None:
        stage.failed = _category(exc)

    def sweep(self, *, retry: bool = True, verify_only: bool = False, scanned: bool = False) -> bool:
        """Round after round until every pass says "nothing". False when a stop request ended it first.

        `retry` offers again the files an earlier sweep could not do yet.
        `verify_only` is the idle look that found nothing changed but files
        due their slow check: only that pass runs. `scanned` says the idle
        look has just been through the library folder, so this sweep does
        not walk it again.
        """
        self.start()
        self._begin(retry=retry)
        finished = False
        try:
            if not verify_only:
                if not scanned and not self._library_now():
                    return False
                self._book_years_now()
                self._removals_now()
            for stage in self.stages:
                stage.recount()
            while True:
                again = self.rescan()
                if again is not None:
                    # Something woke the loop mid-sweep: look from the newest file again.
                    self._begin(retry=again)
                    verify_only = False
                    if not self._library_now():
                        return False
                    self._book_years_now()
                    self._removals_now()
                    for stage in self.stages:
                        stage.recount()
                worked = False
                for stage in self.stages:
                    if stop_requested() or not self._hold():
                        return False
                    self.tasks(self)
                    self._serve_requests()
                    if verify_only and stage is not self.verify_stage:
                        continue
                    try:
                        worked = stage.round(self.foreground()) or worked
                    except Exception as exc:  # noqa: BLE001 - one pass breaking must not end the others
                        self._fail(stage, exc)
                    if stop_requested():
                        return False
                if not worked:
                    finished = True
                    return True
        finally:
            self._close_runs(stopped=not finished)
            if finished:
                self.say(None)

    def _close_runs(self, *, stopped: bool) -> None:
        for stage in self.stages:
            self.changed = self.changed or stage.changed
            stage.changed = False
            if stage.run_id is None:
                if stage.failed:
                    self.sink.emit("prepare.pass", {"pass": stage.name, "status": RUN_FAILED, "category": stage.failed})
                    stage.failed = ""
                continue
            counts = stage.counts()
            if stage.failed:
                status = RUN_FAILED
                counts = {**counts, "crashed": True, "category": stage.failed}
            elif stopped:
                status = RUN_STOPPED
            elif stage.unfinished():
                status = RUN_INCOMPLETE
            else:
                status = RUN_COMPLETE
            try:
                self.catalog.finish_run(stage.run_id, status=status, counts=counts)
            except sqlite3.Error:
                # Left open; `start` closes it as abandoned next time.
                pass
            fields: dict[str, object] = {"pass": stage.name, "status": status, "run_row": stage.run_id, "counts": _numeric(counts)}
            if stage.failed:
                fields["category"] = stage.failed
            self.sink.emit("prepare.pass", fields)
            stage.run_id = None
            stage.report = None
            stage.failed = ""

    def take_changed(self) -> bool:
        """Whether a sweep changed something the screens show, since this was last asked."""
        changed, self.changed = self.changed, False
        return changed


class AiPreparation(Preparation):
    """The AI lane: captions, embeddings, event ideas. A coordinator thread and a catalog connection of its own the documented contract.

    Same loop, same run rows, same stop and rescan contract as the local
    lane (`Preparation`); other stages and none of the local lane's
    housekeeping (no book years, no look at the thumbnail folder's
    listing, no waiting-folder rule: the lane reads grid thumbnails and the
    catalog, and writes nothing an original depends on). It overlaps the
    local lane and starts on a photo as soon as its thumbnail exists.

    `flight` is the lane's few request threads; with none given the lane
    makes its own, `in_flight` wide, and `close` ends them. `local_idle()`
    says whether the local lane is between sweeps and `thumbnail_epoch()`
    how many thumbnails it has made so far: together they say when the
    event candidates, which read the positions the thumbnails carry, are
    worth cutting. `settings()` answers, and forgets, whether an AI
    setting or authorization changed since it was last asked: the lane then
    drops what it remembered of the provider (a refusal it was waiting out,
    the questions it had already put) before it looks again.
    """

    lane = LANE_AI

    def __init__(
        self,
        config,
        *,
        catalog: Catalog,
        sink: AuditSink,
        flight: Flight | None = None,
        in_flight: int = AI_IN_FLIGHT,
        local_idle: Callable[[], bool] = lambda: True,
        thumbnail_epoch: Callable[[], int] = lambda: 0,
        settings: Callable[[], bool] = lambda: False,
        **kw,
    ) -> None:
        self._own_flight = flight is None
        self.flight = flight if flight is not None else Flight(in_flight)
        self.local_idle = local_idle
        self.thumbnail_epoch = thumbnail_epoch
        self.settings = settings
        # No picture is opened here: the helpers of the documented contract belong to the local lane.
        kw.setdefault("pool", SERIAL)
        super().__init__(config, catalog=catalog, sink=sink, **kw)

    def _make_stages(self) -> tuple[_Stage, ...]:
        self.index_stage = _Index(self)
        self.suggest_stage = _Suggest(self)
        return (self.index_stage, self.suggest_stage)

    def close(self) -> None:
        """End the lane's request threads (the thread that owns this lane calls it as it ends)."""
        if self._own_flight:
            self.flight.close()
        super().close()

    # -- what the AI lane does not do ----------------------------------------

    def _book_years_now(self) -> None:
        """The book years are the local lane's."""

    def _removals_now(self) -> None:
        """Erasing removed face data is the local lane's."""

    def _library_now(self) -> bool:
        """The library folder scan is the local lane's: this lane never walks the folder, and never closes a scan's row."""
        return not stop_requested()

    def _close_abandoned_library_runs(self) -> None:
        """A scan row open under this catalog belongs to the local lane, which may be in the middle of it."""

    def look_at_library(self) -> bool:
        return False

    def serve(self) -> None:
        """No thumbnail is ever asked of this lane: it only closes the rows a force-closed window left open."""
        self.start()

    def verify_due(self) -> bool:
        return False

    def ai_on(self) -> bool:
        ai = self.config.ai
        return ai is not None and bool(getattr(ai, "enabled", False))

    def forget_memory(self) -> None:
        for stage in self.stages:
            stage.forget()

    def _begin(self, *, retry: bool) -> None:
        self._data_version = self.data_version()
        self.config = replace(self._base_config, ai=effective_ai_config(self._base_config.ai, self.catalog))
        if self.settings():
            self.forget_memory()
        for stage in self.stages:
            stage.begin(retry=retry)
