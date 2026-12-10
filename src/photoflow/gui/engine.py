'The serialized run engine: one worker thread, one job at a time. No Qt.'

from __future__ import annotations

import contextlib
import heapq
import itertools
import queue
import sqlite3
import threading
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

import io

from photoflow import batch, browser, cli, dashboard, faces, inspector, mismatch, providers, semantic, thumbnails
# `cli.build_sink` and `cli.build_index` load these two by name on the worker.
# Imported here, on the importing thread, so the worker never makes their first
# import: that raced the UI thread's garbage collection inside PySide's import
# hook and segfaulted CI.
from photoflow import audit as _audit  # noqa: F401
from photoflow.catalog import Catalog
from photoflow.stop import stopping_with
from photoflow.gui import compare_model, export_model, library_model, mismatch_model, suggestions_model
from photoflow.exit_codes import ExitCode, RunStatus, exit_code_for
from photoflow.gui.names import person_name
from photoflow.gui.preparer import Preparer, Task
from photoflow.gui.prompts import PromptBroker
from photoflow.gui.reader import Reader
from photoflow.gui.sinks import CallbackSink, FanOutSink, LineStream
from photoflow.prepare import STAGE_FACES, STAGE_SUGGEST, Foreground, Preparation, Progress
from photoflow.runtime import default_config_path
from photoflow.schedule import next_run_time

__all__ = [
    "JobKind",
    "Job",
    "JobResult",
    "RunEngine",
    "EngineCallbacks",
    "Work",
    "EVERY_SOURCE",
    "INDEX_BATCH",
    "THUMBNAIL_BATCH",
    "PRIORITY_NORMAL",
    "PRIORITY_ON_DEMAND",
    "PRIORITY_BACKGROUND",
]

#: How many files one thumbnail batch generates before giving the worker
#: back. Small, because a batch is the longest a queued import waits.
THUMBNAIL_BATCH = 4
#: Files per semantic index batch (`JobKind.INDEX`), the chain's stride.
INDEX_BATCH = semantic.INDEX_BATCH

#: The queue's lanes, lowest number first. Every job but a thumbnail batch
#: is `PRIORITY_NORMAL`; a batch for cells scrolled into view is
#: `PRIORITY_ON_DEMAND`; the pass over whatever is still missing is
#: `PRIORITY_BACKGROUND`, behind everything.
PRIORITY_NORMAL = 0
PRIORITY_ON_DEMAND = 1
PRIORITY_BACKGROUND = 2


class JobKind:
    'What the worker can be asked to do. A closed set.'

    AUTH_STATUS = "auth-status"
    AUTH = "auth"
    DOWNLOAD = "download"
    SYNC = "sync"
    IMPORT_LOCAL = "import-local"
    #: Slice 8, the Dashboard tab. `VERIFY` is `photoflow verify` for one
    #: source, with `Job.repair` for `--repair`; `REVIEW_SET` and
    #: `REVIEW_ACCEPT` are `photoflow review set` and `accept` for one held
    #: file; `DASHBOARD` reads every card's numbers (`photoflow.dashboard`)
    #: and returns them in `JobResult.payload`. All four go through this
    #: worker because the catalog connection lives here: a dashboard query
    #: on the UI thread would be a second writer-capable connection racing
    #: a running import, and a review action from the UI thread would be
    #: the sqlite3 thread check firing.
    VERIFY = "verify"
    REVIEW_SET = "review-set"
    REVIEW_ACCEPT = "review-accept"
    DASHBOARD = "dashboard"
    #: `LOCAL_REPAIR` restores one missing file from another recorded copy of
    #: the same hash (`photoflow.local_repair`), on this worker for the same reason.
    LOCAL_REPAIR = "local-repair"
    #: Slice 9, the Browser tab. `BROWSER` reads every file's place, date
    #: and marks (`photoflow.browser.build_browser`) and returns the index
    #: in `JobResult.payload`; `THUMBNAILS` is one batch of
    #: `photoflow.thumbnails.thumbnail_batch` (the cells in `Job.file_ids`,
    #: or whatever is still missing when None), at the lowest priority,
    #: returning its `BatchReport` and re-queued by the loop while the
    #: report says more is left.
    BROWSER = "browser"
    THUMBNAILS = "thumbnails"
    #: Slice 10, the inspector pane. `INSPECT` reads everything the catalog
    #: and the audit log know about one file (`photoflow.inspector.
    #: build_inspector`, `Job.file_id`) and returns the facts in
    #: `JobResult.payload`. A read like the browser's: no run row, no
    #: audit line, nothing on disk touched. The `BROWSER` job carries
    #: `Job.filter` (`photoflow.browser.BrowserFilter`) so a filter change
    #: is one more read on the worker, never a query on the UI thread.
    INSPECT = "inspect"
    #: Slice 12, the correction workflow. `REVIEW_UNDO` is `photoflow review
    #: undo` for one corrected file (`Job.file_id`); `REVIEW_SET` and
    #: `REVIEW_ACCEPT` on a placed file are the correction itself, decided
    #: by the same `cli.run_review_command` the console uses.
    REVIEW_UNDO = "review-undo"
    #: Slice 13, the owner's kind. `CLASSIFY_SET` is `photoflow classify set
    #: ID KIND` for one file (`Job.file_id`, `Job.value` the kind or `auto`),
    #: through the same `cli.run_classify_command` the console uses. The
    #: catalog row changes; no file moves.
    CLASSIFY_SET = "classify-set"
    #: Slice 14, batch review. `BATCH` is `photoflow.batch.run_batch` over
    #: `Job.batch` (a `BatchRequest`: one answer, many file ids), each file
    #: through the same single action the kinds above use, on this worker
    #: and its catalog connection; the `BatchReport` comes back in
    #: `JobResult.payload`, with the refused files and their reasons.
    BATCH = "batch"
    #: Slice 15, consolidation. `CONSOLIDATE` is `photoflow consolidate
    #: --group G --keep ID` for one group (`Job.value` the group id,
    #: `Job.file_id` the keeper); `CONSOLIDATE_UNDO` is `photoflow
    #: consolidate undo G` (`Job.value` the group id, `Job.file_id` the
    #: inspected file, for the pane). Both through the same
    #: `cli.run_consolidate_command` the console uses, on this worker.
    #: Nothing is deleted; the moves are journaled.
    CONSOLIDATE = "consolidate"
    CONSOLIDATE_UNDO = "consolidate-undo"
    EXPORT_EXCLUSION = "export-exclusion"
    #: Slice 17, the Providers page. `AI_STATUS` reads every profile, its
    #: locality, validation and authorizations and the per-task choice
    #: (`photoflow.providers.build_ai_status`) into `JobResult.payload`;
    #: `AI_ACTION` is one of the console's `photoflow ai` actions over
    #: `Job.ai` (a `photoflow.gui.providers_model.AiRequest`: add, set-key,
    #: remove, validate, authorize, revoke) through the same
    #: `cli.run_ai_command`, on this worker, and returns the refreshed
    #: status as its payload. A key rides in the request to the worker and
    #: nowhere else: not in the label, not in a log line, not in the audit.
    AI_STATUS = "ai-status"
    AI_ACTION = "ai-action"
    #: Slice 18, the People page. `PEOPLE` reads every person, its faces and
    #: the models' state (`photoflow.faces.build_people_view`) into
    #: `JobResult.payload`, a query like the dashboard's; `PEOPLE_ACTION` is
    #: one of the console's `photoflow people` or `photoflow faces` actions
    #: over `Job.people` (a `photoflow.gui.people_model.PeopleRequest`:
    #: name, approve, merge, split, reject, forget, download-models, scan)
    #: through the same `cli.run_people_command` and `cli.run_faces_command`,
    #: on this worker, returning the refreshed view as its payload.
    PEOPLE = "people"
    PEOPLE_ACTION = "people-action"
    #: Slice 19, the semantic index. `INDEX` is one batch of
    #: `photoflow.semantic.index_batch` (at most `Job.limit` files captioned
    #: and embedded through the gate), at the lowest priority like a
    #: thumbnail batch, returning its `IndexBatchReport` and re-queued by
    #: the loop while the report says more is left; the Browser starts the
    #: chain once the thumbnail pass has nothing left, because captions
    #: need the thumbnails. `INDEX_FORGET` is `photoflow index forget`
    #: through `cli.run_index_command`: every caption and vector deleted,
    #: audited.
    INDEX = "index"
    INDEX_FORGET = "index-forget"
    #: Slice 20, the Suggestions page. `SUGGEST_LIST` reads one screenful of
    #: suggestions and the counts of all of them
    #: (`photoflow.gui.suggestions_model.build_suggestions`, over
    #: `Job.suggest_query` when the page says which rows it wants) into
    #: `JobResult.payload`, a query like the dashboard's; `SUGGEST_ACTION`
    #: is one of the console's `photoflow suggest` actions over `Job.suggest`
    #: (a `SuggestRequest`: run, refresh, accept, decline, forget) through
    #: the same `cli.run_suggest_command`, on this worker, and returns the
    #: same read afterwards as its payload (over the request's `query`, the
    #: rows the page had open). The bulk accept and decline go through
    #: `BATCH` with the slice 20 actions.
    SUGGEST_LIST = "suggest-list"
    SUGGEST_ACTION = "suggest-action"
    #: Slice 21, the Compare page. `COMPARE_READ` reads the profiles with
    #: their eligibility for a task, the open event candidates and one run's
    #: table (`photoflow.gui.compare_model.build_compare`) into
    #: `JobResult.payload`, a query; `COMPARE_ACTION` is one of the console's
    #: `photoflow compare` actions over `Job.compare` (a `CompareRequest`:
    #: run, accept, decline, forget) through the same `cli.run_compare_command`,
    #: on this worker, and returns the refreshed read as its payload. `run`
    #: is the one action that contacts anyone: each named profile in turn,
    #: only when the gate allows.
    COMPARE_READ = "compare-read"
    COMPARE_ACTION = "compare-action"

    #: The wrong-folder screens (`photoflow.mismatch`). `MISMATCH_LIST` reads
    #: the photos the owner put in a folder that does not match their date,
    #: a query like the dashboard's; `MISMATCH_ACTION` is one click over
    #: `Job.mismatch` (a `photoflow.gui.mismatch_model.MismatchRequest`: move,
    #: leave, mention again) on this worker and its catalog connection, and
    #: returns the refreshed list. Only a move touches a file, by the
    #: journalled copy-verify-delete path, and only on the owner's click.
    MISMATCH_LIST = "mismatch-list"
    MISMATCH_ACTION = "mismatch-action"

    #: Slice 22, Shutterfly export. EXPORT is run_export over Job.export (an
    #: ExportPlan), on this worker thread and its catalog connection.
    EXPORT = "export"
    #: The Export screen's read: `Job.export_state` names the picker's
    #: choices, the payload is the `ExportViewState` to draw. A read like the
    #: dashboard's, so the plan is worked out here and not on the UI thread.
    EXPORT_STATE = "export-state"

    #: Removed and Duplicates (`photoflow.remove`, `photoflow.duplicates`).
    #: `REMOVED_LIST` reads what sits in Removed and, per group, where else
    #: those bytes exist: a query. `REMOVED_ACTION` is one owner click over
    #: `Job.removed` (a `photoflow.gui.library_model.RemovedRequest`: remove,
    #: restore, delete, or leave a duplicate group alone) and returns the
    #: refreshed list. Remove and restore are journaled moves; delete acts
    #: only on files already in Removed, each checked first.
    REMOVED_LIST = "removed-list"
    REMOVED_ACTION = "removed-action"
    #: The videos folder (`photoflow.videos`). `VIDEOS_STATE` answers what a
    #: videos folder would move (`Job.videos`, a `VideosRequest` with no
    #: action): a query. `VIDEOS_ACTION` moves the videos the saved settings
    #: ask for, puts some back, or marks Home's notice read.
    VIDEOS_STATE = "videos-state"
    VIDEOS_ACTION = "videos-action"
    #: The folder layout and file names (`photoflow.reorganize`).
    #: `LAYOUT_STATE` answers what a layout would move, what is still owed
    #: and which earlier layouts there are (`Job.layout`, a `LayoutRequest`
    #: with no action): a query. `LAYOUT_ACTION` reorganizes the library to
    #: follow the saved settings; it stops after the file it is on.
    LAYOUT_STATE = "layout-state"
    LAYOUT_ACTION = "layout-action"

    ALL = frozenset(
        {
            SYNC, IMPORT_LOCAL, AUTH_STATUS, AUTH, DOWNLOAD, VERIFY, LOCAL_REPAIR, REVIEW_SET, REVIEW_ACCEPT, REVIEW_UNDO, CLASSIFY_SET,
            DASHBOARD, BROWSER, THUMBNAILS, INSPECT, BATCH, CONSOLIDATE, CONSOLIDATE_UNDO, AI_STATUS, AI_ACTION,
            PEOPLE, PEOPLE_ACTION,
            INDEX, INDEX_FORGET, SUGGEST_LIST, SUGGEST_ACTION, COMPARE_READ, COMPARE_ACTION, EXPORT, EXPORT_STATE,
            EXPORT_EXCLUSION, MISMATCH_LIST, MISMATCH_ACTION,
            REMOVED_LIST, REMOVED_ACTION, VIDEOS_STATE, VIDEOS_ACTION, LAYOUT_STATE, LAYOUT_ACTION,
        }
    )
    #: The two consolidation actions from the inspector.
    CONSOLIDATION = frozenset({CONSOLIDATE, CONSOLIDATE_UNDO})
    #: The three review actions: an answer for a held file or a correction
    #: of a placed one, and the undo.
    REVIEW = frozenset({REVIEW_SET, REVIEW_ACCEPT, REVIEW_UNDO})

    #: The kinds that may prompt a human. `AUTH_STATUS` is absent on purpose:
    #: its whole value is that it never prompts, and passing it a provider
    #: would quietly destroy that property. `VERIFY` is present because a
    #: repair re-stages through the account's session and may need a code;
    #: a check-only verify is given the providers and never consults them.
    PROMPTING = frozenset({AUTH, DOWNLOAD, VERIFY})

    #: The kinds that read the catalog and change nothing: the Accounts tab
    #: does not log their completion, and the Dashboard does not refresh
    #: itself again when one of them finishes.
    QUERIES = frozenset(
        {
            DASHBOARD, BROWSER, INSPECT, AI_STATUS, PEOPLE, SUGGEST_LIST, COMPARE_READ, EXPORT_STATE, MISMATCH_LIST,
            REMOVED_LIST, VIDEOS_STATE, LAYOUT_STATE,
        }
    )

    #: The kinds that run behind everything else. A thumbnail batch writes
    #: the cache folder and no catalog row, so nothing on the Dashboard or
    #: in the Browser's rows changes when one finishes: the tabs treat it
    #: like a query for refresh purposes and the Accounts log skips it.
    BACKGROUND = frozenset({THUMBNAILS, INDEX})

    #: The kinds that honour a cooperative stop (`RunEngine.request_stop`): they stop after the
    #: file they are on, never in the middle of one.
    STOPPABLE = frozenset({SYNC, DOWNLOAD, IMPORT_LOCAL, EXPORT, LAYOUT_ACTION})

    #: The kinds whose work is a pass over the library that looks for a stop
    #: request between files (thumbnails, the semantic index, a verify, a
    #: faces scan, suggestions). The Stop button does not offer them, but
    #: closing the window (`RunEngine.stop_for_close`) reaches them, so closing
    #: during any of them returns within a file, never after a whole pass.
    PASSES = frozenset(
        {THUMBNAILS, INDEX, VERIFY, PEOPLE_ACTION, SUGGEST_ACTION, MISMATCH_ACTION, REMOVED_ACTION, VIDEOS_ACTION}
    )

    #: Every kind that closing the window asks to stop.
    STOPPED_BY_CLOSE = STOPPABLE | PASSES

    #: the documented contract, what the background preparation is told about the job
    #: in hand. `GETTING`: photos are arriving in the waiting folder and
    #: about to be filed, so the preparation leaves that folder alone and
    #: does not run its slow check. `MOVING`: files already in the library
    #: are being moved or rewritten (a `VERIFY` only with repair), so it
    #: opens no original until the job ends.
    GETTING = frozenset({SYNC, DOWNLOAD, IMPORT_LOCAL})
    MOVING = REVIEW | CONSOLIDATION | frozenset({BATCH, LOCAL_REPAIR, MISMATCH_ACTION, REMOVED_ACTION, VIDEOS_ACTION, LAYOUT_ACTION})

    #: What finishing a job of this kind does not do: trigger a refresh of
    #: the catalog-reading tabs, or write a line in the activity log. (Which
    #: kinds never grey a button is `LEAVES_HOME_ALONE`, below.)
    QUIET = QUERIES | BACKGROUND

    #: The kinds that never grey Home: a read for a tab (and the quick look
    #: at whether an account is signed in), a quick forget that only deletes
    #: rows, and the background batches. They do not start or end the
    #: engine's idle state and Home never hears them start, so a button is
    #: disabled only while work of its own kind (a check, a date change, a
    #: sign-in, an export) is in hand or waiting.
    LEAVES_HOME_ALONE = QUERIES | BACKGROUND | frozenset({AUTH_STATUS, INDEX_FORGET})

    #: The kinds whose end changes nothing the background preparation
    #: prepares. The end of any other job, in any state, wakes it.
    LEAVES_PREPARATION_ASLEEP = QUIET | frozenset({AUTH, AUTH_STATUS, EXPORT, EXPORT_STATE, EXPORT_EXCLUSION, COMPARE_ACTION})


#: The `Job.account` of a job that belongs to no one source (the dashboard
#: query). The same value the catalog files a sync row under.
EVERY_SOURCE = "*"


@dataclass(frozen=True)
class Job:
    kind: str
    account: str
    period: str | None = None
    limit: int | None = None
    #: `VERIFY`: re-stage what the walk finds missing or modified.
    repair: bool = False
    #: `REVIEW_SET` and `REVIEW_ACCEPT`: the held file, and the date or the
    #: `source:key` of the candidate the owner chose.
    file_id: int | None = None
    value: str | None = None
    #: `THUMBNAILS`: the files to make entries for, in the order the grid
    #: wants them (the cells in view). None means whatever is still
    #: missing, in catalog order. `limit` is the batch size.
    file_ids: tuple[int, ...] | None = None
    #: `THUMBNAILS` without `file_ids`: start after this `files.id`, the
    #: cursor the previous batch of the chain reported.
    after_id: int = 0
    #: `BROWSER`: the `photoflow.browser.BrowserFilter` to apply, None for
    #: the whole collection.
    filter: object = None
    #: `BATCH`: the `photoflow.batch.BatchRequest` to run.
    batch: object = None
    #: `AI_ACTION`: the `photoflow.gui.providers_model.AiRequest` to run.
    ai: object = None
    #: `PEOPLE_ACTION`: the `photoflow.gui.people_model.PeopleRequest` to run.
    #: `PEOPLE`: optionally the `photoflow.faces.PeopleQuery` saying what the page has open.
    people: object = None
    #: `INDEX`: queued by the engine itself as the next batch of a chain, so
    #: the files the earlier batches handled stay handled.
    chained: bool = False
    #: `SUGGEST_ACTION`: the `photoflow.gui.suggestions_model.SuggestRequest` to run.
    suggest: object = None
    #: `SUGGEST_LIST`: optionally the `photoflow.gui.suggestions_model.SuggestQuery` saying which rows the page wants
    #: (its filters, how many, and below which row). None reads the first screenful of what is waiting.
    suggest_query: object = None
    #: `COMPARE_ACTION`: the `photoflow.gui.compare_model.CompareRequest` to run;
    #: `COMPARE_READ`: optionally a `CompareRequest` naming the run to show.
    compare: object = None
    #: `EXPORT`: the `photoflow.export.ExportPlan` to run.
    export: object = None
    #: `EXPORT_STATE`: the `photoflow.gui.export_model.ExportStateRequest` to read.
    export_state: object = None
    #: `MISMATCH_ACTION`: the `photoflow.gui.mismatch_model.MismatchRequest` to run.
    mismatch: object = None
    #: `REMOVED_ACTION`: the `photoflow.gui.library_model.RemovedRequest` to run.
    removed: object = None
    #: `VIDEOS_STATE` and `VIDEOS_ACTION`: the `photoflow.gui.library_model.VideosRequest`.
    videos: object = None
    #: `LAYOUT_STATE` and `LAYOUT_ACTION`: the `photoflow.gui.library_model.LayoutRequest`.
    layout: object = None
    stop: object = field(default_factory=threading.Event, compare=False, repr=False)

    def __post_init__(self) -> None:
        if self.kind not in JobKind.ALL:
            raise ValueError(f"unknown job kind {self.kind!r}")
        if self.kind == JobKind.PEOPLE_ACTION and self.people is None:
            raise ValueError(f"{self.kind} needs a people request")
        if self.people is not None and self.kind not in (JobKind.PEOPLE_ACTION, JobKind.PEOPLE):
            raise ValueError(f"{self.kind} takes no people request")
        if self.kind == JobKind.AI_ACTION and self.ai is None:
            raise ValueError(f"{self.kind} needs an AI request")
        if self.ai is not None and self.kind != JobKind.AI_ACTION:
            raise ValueError(f"{self.kind} takes no AI request")
        if self.kind == JobKind.SUGGEST_ACTION and self.suggest is None:
            raise ValueError(f"{self.kind} needs a suggest request")
        if self.suggest is not None and self.kind != JobKind.SUGGEST_ACTION:
            raise ValueError(f"{self.kind} takes no suggest request")
        if self.suggest_query is not None and self.kind != JobKind.SUGGEST_LIST:
            raise ValueError(f"{self.kind} takes no suggest query")
        if self.kind == JobKind.COMPARE_ACTION and self.compare is None:
            raise ValueError(f"{self.kind} needs a compare request")
        if self.compare is not None and self.kind not in (JobKind.COMPARE_ACTION, JobKind.COMPARE_READ):
            raise ValueError(f"{self.kind} takes no compare request")
        if self.kind == JobKind.EXPORT and self.export is None:
            raise ValueError(f"{self.kind} needs an export plan")
        if self.export is not None and self.kind != JobKind.EXPORT:
            raise ValueError(f"{self.kind} takes no export plan")
        if self.kind == JobKind.EXPORT_STATE and self.export_state is None:
            raise ValueError(f"{self.kind} needs an export state request")
        if self.export_state is not None and self.kind != JobKind.EXPORT_STATE:
            raise ValueError(f"{self.kind} takes no export state request")
        if self.kind == JobKind.MISMATCH_ACTION and self.mismatch is None:
            raise ValueError(f"{self.kind} needs a wrong-folder request")
        if self.mismatch is not None and self.kind != JobKind.MISMATCH_ACTION:
            raise ValueError(f"{self.kind} takes no wrong-folder request")
        if self.kind == JobKind.REMOVED_ACTION and self.removed is None:
            raise ValueError(f"{self.kind} needs a removed request")
        if self.removed is not None and self.kind != JobKind.REMOVED_ACTION:
            raise ValueError(f"{self.kind} takes no removed request")
        if self.kind in (JobKind.VIDEOS_STATE, JobKind.VIDEOS_ACTION) and self.videos is None:
            raise ValueError(f"{self.kind} needs a videos request")
        if self.videos is not None and self.kind not in (JobKind.VIDEOS_STATE, JobKind.VIDEOS_ACTION):
            raise ValueError(f"{self.kind} takes no videos request")
        if self.kind in (JobKind.LAYOUT_STATE, JobKind.LAYOUT_ACTION) and self.layout is None:
            raise ValueError(f"{self.kind} needs a layout request")
        if self.layout is not None and self.kind not in (JobKind.LAYOUT_STATE, JobKind.LAYOUT_ACTION):
            raise ValueError(f"{self.kind} takes no layout request")
        if self.kind == JobKind.BATCH and self.batch is None:
            raise ValueError(f"{self.kind} needs a batch request")
        if self.batch is not None and self.kind != JobKind.BATCH:
            raise ValueError(f"{self.kind} takes no batch request")
        if self.kind in (JobKind.REVIEW_SET, JobKind.REVIEW_ACCEPT, JobKind.CLASSIFY_SET, JobKind.LOCAL_REPAIR) and (
            self.file_id is None or self.value is None
        ):
            raise ValueError(f"{self.kind} needs a file id and a value")
        if self.kind in (JobKind.INSPECT, JobKind.REVIEW_UNDO) and self.file_id is None:
            raise ValueError(f"{self.kind} needs a file id")
        if self.kind == JobKind.CONSOLIDATE and (self.file_id is None or not self.value):
            raise ValueError(f"{self.kind} needs the keeper's file id and the group id")
        if self.kind == JobKind.CONSOLIDATE_UNDO and not self.value:
            raise ValueError(f"{self.kind} needs the group id")
        if self.file_ids is not None and self.kind not in (JobKind.THUMBNAILS, JobKind.EXPORT_EXCLUSION):
            raise ValueError(f"{self.kind} takes no file ids")
        if self.kind == JobKind.EXPORT_EXCLUSION and (not self.file_ids or self.value not in ("exclude", "include")):
            raise ValueError("export exclusion needs selected file ids and an action")
        if self.kind == JobKind.INDEX and self.account != EVERY_SOURCE and not self.account:
            raise ValueError(f"{self.kind} needs a source or {EVERY_SOURCE!r}")
        if self.filter is not None and self.kind != JobKind.BROWSER:
            raise ValueError(f"{self.kind} takes no filter")
        if self.chained and self.kind != JobKind.INDEX:
            raise ValueError(f"{self.kind} is never chained")

    @property
    def priority(self) -> int:
        """Which lane this job waits in. See `PRIORITY_NORMAL` and friends."""
        if self.kind == JobKind.INDEX:
            return PRIORITY_BACKGROUND
        if self.kind != JobKind.THUMBNAILS:
            return PRIORITY_NORMAL
        return PRIORITY_ON_DEMAND if self.file_ids is not None else PRIORITY_BACKGROUND

    @property
    def label(self) -> str:
        if self.kind == JobKind.SYNC:
            return "Sync now"
        if self.kind == JobKind.IMPORT_LOCAL:
            return f"Import {self.account}"
        if self.kind == JobKind.DOWNLOAD:
            return f"download {self.account} ({self.period or 'default period'})"
        if self.kind == JobKind.AUTH_STATUS:
            return f"session check {self.account}"
        if self.kind == JobKind.LOCAL_REPAIR:
            return "Repair photo from local copy"
        if self.kind == JobKind.VERIFY:
            return f"verify {self.account}" + (" with repair" if self.repair else "")
        if self.kind == JobKind.REVIEW_SET:
            return f"review set {self.file_id} {self.value}"
        if self.kind == JobKind.REVIEW_ACCEPT:
            return f"review accept {self.file_id} {self.value}"
        if self.kind == JobKind.REVIEW_UNDO:
            return f"review undo {self.file_id}"
        if self.kind == JobKind.CLASSIFY_SET:
            return f"classify set {self.file_id} {self.value}"
        if self.kind == JobKind.BATCH:
            return getattr(self.batch, "label", "batch")
        if self.kind == JobKind.EXPORT_EXCLUSION:
            return "Update export choices"
        if self.kind == JobKind.CONSOLIDATE:
            return f"consolidate {self.value} keeping file {self.file_id}"
        if self.kind == JobKind.CONSOLIDATE_UNDO:
            return f"consolidate undo {self.value}"
        if self.kind == JobKind.DASHBOARD:
            return "refresh dashboard"
        if self.kind == JobKind.AI_STATUS:
            return "read AI providers"
        if self.kind == JobKind.AI_ACTION:
            return getattr(self.ai, "label", "ai action")
        if self.kind == JobKind.PEOPLE:
            return "read people"
        if self.kind == JobKind.PEOPLE_ACTION:
            return getattr(self.people, "label", "people action")
        if self.kind == JobKind.BROWSER:
            return "read browser" + (" (filtered)" if self.filter is not None and getattr(self.filter, "active", False) else "")
        if self.kind == JobKind.INSPECT:
            return f"inspect {self.file_id}"
        if self.kind == JobKind.INDEX:
            scope = "every source" if self.account == EVERY_SOURCE else self.account
            return f"index batch ({scope})"
        if self.kind == JobKind.INDEX_FORGET:
            return "index forget"
        if self.kind == JobKind.SUGGEST_LIST:
            return "read suggestions"
        if self.kind == JobKind.SUGGEST_ACTION:
            return getattr(self.suggest, "label", "suggest action")
        if self.kind == JobKind.MISMATCH_LIST:
            return "read photos in the wrong folder"
        if self.kind == JobKind.MISMATCH_ACTION:
            return getattr(self.mismatch, "label", "wrong-folder action")
        if self.kind == JobKind.REMOVED_LIST:
            return "read removed photos"
        if self.kind == JobKind.REMOVED_ACTION:
            return getattr(self.removed, "text", "removed action")
        if self.kind == JobKind.VIDEOS_STATE:
            return "read videos"
        if self.kind == JobKind.VIDEOS_ACTION:
            return getattr(self.videos, "text", "videos action")
        if self.kind == JobKind.LAYOUT_STATE:
            return "read folder layout"
        if self.kind == JobKind.LAYOUT_ACTION:
            return getattr(self.layout, "text", "layout action")
        if self.kind == JobKind.COMPARE_READ:
            return "read comparisons"
        if self.kind == JobKind.EXPORT_STATE:
            return "read export"
        if self.kind == JobKind.COMPARE_ACTION:
            return getattr(self.compare, "label", "compare action")
        if self.kind == JobKind.THUMBNAILS:
            if self.file_ids is not None:
                return f"thumbnails for {len(self.file_ids)} file(s) in view"
            scope = "every source" if self.account == EVERY_SOURCE else self.account
            return f"thumbnails batch ({scope})"
        return f"sign in {self.account}"


@dataclass(frozen=True)
class Work:
    """One thing a person asked for that is running or waiting its turn (`RunEngine.work`)."""

    job: Job
    #: Not started yet: it is behind something else in the queue.
    waiting: bool = False
    #: Taken by the background preparation, on its thread, and not by the window's worker.
    handed: bool = False


#: The keys the preparation knows a handed-over request by (`photoflow.gui.preparer.Task.key`).
TASK_FACES = "faces"
TASK_FACE_MODELS = "face-models"
TASK_SUGGEST = "suggest"
TASK_SUGGEST_REFRESH = "suggest-refresh"


@dataclass(frozen=True)
class JobResult:
    job: Job
    status: RunStatus
    exit_code: ExitCode
    message: str = ""
    detail: str = ""
    #: What a query job read: a `photoflow.dashboard.Dashboard` for
    #: `DASHBOARD`, a `photoflow.browser.BrowserIndex` for `BROWSER`, the
    #: `photoflow.thumbnails.BatchReport` for `THUMBNAILS`, a
    #: `photoflow.inspector.InspectorFacts` for `INSPECT`, and the
    #: `photoflow.batch.BatchReport` for `BATCH` (which acts, and reports
    #: per file). None for every other job that acts rather than reads.
    payload: object = None

    @property
    def ok(self) -> bool:
        return self.exit_code == ExitCode.OK


@dataclass
class EngineCallbacks:
    """Everything the engine tells the outside world.

    Plain callables rather than Qt signals, so the engine is testable with no
    QApplication. Every one of these fires on the *worker* thread; the Qt
    shim's job is to marshal them onto the UI thread.
    """

    on_job_started: Callable[[Job], None] = lambda job: None
    on_job_finished: Callable[[JobResult], None] = lambda result: None
    on_line: Callable[[str], None] = lambda line: None
    on_audit: Callable[[str, dict], None] = lambda event, fields: None
    on_idle_changed: Callable[[bool], None] = lambda idle: None
    on_queue_changed: Callable[[int], None] = lambda depth: None
    #: the documented contract: what a person asked for that is running or waiting just
    #: changed (`RunEngine.work`). Fires on whichever thread caused it: the
    #: caller's on a submit, the worker's or the preparation's otherwise.
    on_work_changed: Callable[[], None] = lambda: None
    #: the documented contract. These three fire on the preparer's thread, not the
    #: worker's: how far the background preparation is (`photoflow.prepare.
    #: Progress`), the file ids whose thumbnails were just made, and "a
    #: sweep changed something the screens show" (once per sweep).
    on_preparation: Callable[[Progress], None] = lambda progress: None
    on_thumbnails: Callable[[tuple], None] = lambda file_ids: None
    on_prepared: Callable[[], None] = lambda: None


@dataclass
class _Components:
    """The core's collaborators, built once on the worker thread."""

    sink: object
    index: object
    coverage: object
    real_sink: object = field(default=None)


class RunEngine:
    """Owns the worker thread and the job queue.

    `submit` is called from the UI thread and never blocks. `close` is called
    from the UI thread and blocks until the current job reaches its natural
    end, which is the "warns and waits at a safe boundary" behavior the documented contract required. the documented contract adds a separate cooperative Stop request.
    """

    #: Sentinel that tells the worker loop to stop. A distinct object rather
    #: than `None`, so a bug that queues `None` fails loudly instead of
    #: silently shutting the engine down.
    _STOP = object()

    def __init__(
        self,
        config: cli.Config,
        broker: PromptBroker,
        callbacks: EngineCallbacks | None = None,
        *,
        run_auth: Callable[..., RunStatus] | None = None,
        run_download: Callable[..., object] | None = None,
        run_organize: Callable[..., object] | None = None,
        run_verify: Callable[..., list] | None = None,
        run_review: Callable[..., RunStatus] | None = None,
        run_classify: Callable[..., object] | None = None,
        run_batch: Callable[..., object] | None = None,
        run_consolidate: Callable[..., RunStatus] | None = None,
        build_dashboard: Callable[..., object] | None = None,
        build_browser: Callable[..., object] | None = None,
        thumbnail_batch: Callable[..., object] | None = None,
        build_inspector: Callable[..., object] | None = None,
        next_run: Callable[[], str | None] | None = None,
        run_ai: Callable[..., RunStatus] | None = None,
        build_ai_status: Callable[..., object] | None = None,
        build_credentials: Callable[..., object] | None = None,
        run_people: Callable[..., RunStatus] | None = None,
        run_faces: Callable[..., object] | None = None,
        build_people: Callable[..., object] | None = None,
        index_batch: Callable[..., object] | None = None,
        run_index: Callable[..., object] | None = None,
        run_suggest: Callable[..., object] | None = None,
        build_suggestions: Callable[..., object] | None = None,
        run_compare: Callable[..., object] | None = None,
        build_compare: Callable[..., object] | None = None,
        build_export_state: Callable[..., object] | None = None,
        preparer: Preparer | None = None,
        reader: Reader | None = None,
    ) -> None:
        self._config = config
        self._broker = broker
        self._callbacks = callbacks or EngineCallbacks()

        # Injected so the tests drive the engine without touching the real
        # core, and so this slice does not have to be rebuilt when the seam
        # slice lands. Defaults are the real functions.
        self._run_auth = run_auth or cli.run_auth
        self._run_download = run_download or cli.run_download
        self._run_organize = run_organize or organize_staged
        self._run_verify = run_verify or cli.run_verify_command
        self._run_review = run_review or cli.run_review_command
        self._run_classify = run_classify or cli.run_classify_command
        self._run_batch = run_batch or batch.run_batch
        self._run_consolidate = run_consolidate or cli.run_consolidate_command
        self._build_dashboard = build_dashboard or dashboard.build_dashboard
        self._build_browser = build_browser or browser.build_browser
        self._thumbnail_batch = thumbnail_batch or thumbnails.thumbnail_batch
        self._build_inspector = build_inspector or inspector.build_inspector
        self._run_ai = run_ai or cli.run_ai_command
        self._build_ai_status = build_ai_status or providers.build_ai_status
        self._build_credentials = build_credentials or cli.build_credentials
        self._run_people = run_people or cli.run_people_command
        self._run_faces = run_faces or cli.run_faces_command
        self._build_people = build_people or faces.build_people_view
        self._index_batch = index_batch or semantic.index_batch
        self._run_index = run_index or cli.run_index_command
        self._run_suggest = run_suggest or cli.run_suggest_command
        self._build_suggestions = build_suggestions or suggestions_model.build_suggestions
        self._run_compare = run_compare or cli.run_compare_command
        self._build_compare = build_compare or compare_model.build_compare
        self._build_export_state = build_export_state or export_model.build_export_state
        self._credentials: object | None = None
        # The Task Scheduler query (`schtasks`, Windows only). Off Windows it
        # answers None without running anything; here because it is a
        # subprocess and belongs off the UI thread with the catalog reads.
        self._next_run = next_run or next_run_time

        # One queue, ordered by (priority, arrival). Arrival is a counter
        # rather than a timestamp so two jobs queued in the same tick keep
        # their order, and so a job is never compared with another job.
        self._queue: queue.PriorityQueue = queue.PriorityQueue()
        self._arrivals = itertools.count()
        self._components: _Components | None = None
        self._components_config: cli.Config | None = None
        self._credentials_config: cli.Config | None = None
        self._closing = threading.Event()
        self._stop_for_close = False
        #: Slice 19: the file ids the running index chain has handled, so a
        #: file whose request failed is not taken again by the next batch of
        #: the same chain and the files behind it get their turn. A fresh
        #: (unchained) INDEX job starts the set over.
        self._index_seen: set[int] = set()
        self._lock = threading.Lock()
        self.settings_lock = threading.Lock()
        self._catalog_switching = False
        self._outstanding = 0
        self._passes: dict[str, int] = {}
        #: the documented contract: the jobs a person asked for that are queued or running here, oldest first,
        #: and the ones the preparation took, by its key for them. `work()` reads both.
        self._asked: list[Job] = []
        self._handed: dict[str, Job] = {}
        #: the documented contract: the page reads' own thread and read-only connection, and the catalog file this
        #: worker has opened (and so brought up to date). Reads go to the reader only for that file.
        self.reader = reader or Reader()
        self._catalog_opened: Path | None = None
        self._reader_credentials: object | None = None
        self._reader_credentials_config: cli.Config | None = None
        self._pending_config: cli.Config | None = None
        self._current: Job | None = None
        # Idle means no job a person asked for is running or queued. A
        # thumbnail batch is not one, and neither is a read for a tab: they
        # never flip this (`JobKind.LEAVES_HOME_ALONE`), so the tabs'
        # buttons stay live through a chain of batches and a click queues
        # ahead of the next one. `busy` and `current_job` still tell the
        # truth about the worker; `close` still waits for a running batch.
        self._idle = True
        # the documented contract: the background preparation. Built here, started only
        # when the window asks (`start_preparation`), so an engine made for a
        # test or the self-test opens no second connection by itself.
        self.preparer = preparer or Preparer(
            foreground=self._foreground,
            on_progress=lambda progress: self._callbacks.on_preparation(progress),
            on_thumbnails=lambda file_ids: self._callbacks.on_thumbnails(file_ids),
            on_changed=lambda: self._callbacks.on_prepared(),
            build_credentials=self._build_credentials,
        )
        self._preparing = False
        self._preparation_held = 0
        self._switch_waits_for_preparation = False
        self._thread = threading.Thread(
            target=self._loop, name="photoflow-runner", daemon=True
        )
        self._thread.start()

    # -- the UI thread's interface -----------------------------------------

    @property
    def current_job(self) -> Job | None:
        with self._lock:
            return self._current

    @property
    def busy(self) -> bool:
        return self.current_job is not None

    @property
    def writing(self) -> bool:
        """Is a job that writes the catalog or files running? Queries and background batches are not."""
        job = self.current_job
        return job is not None and job.kind not in JobKind.QUIET

    def pending(self) -> int:
        return self._queue.qsize()

    def work(self) -> tuple[Work, ...]:
        """What a person asked for that is running or waiting its turn, the running first the documented contract.

        A read for a page and a background batch are left out: they hold
        nothing, so no button waits for them. A request the preparation
        took ("find faces", the face model download, a run of event ideas)
        is in it for as long as the preparation says it is waiting or
        running there. What collides with what is not decided here:
        `photoflow.gui.collisions`.
        """
        with self._lock:
            current = self._current
            asked = list(self._asked)
            handed = list(self._handed.items())
        keys = getattr(self.preparer, "task_keys", frozenset)() if handed else frozenset()
        running = [Work(job, handed=True) for key, job in handed if key in keys]
        if current is not None and current.kind not in JobKind.QUIET:
            running.append(Work(current))
        return (*running, *(Work(job, waiting=True) for job in asked if job is not current))

    def set_config(self, config) -> None:
        self._config = config

    def submit(self, job: Job) -> bool:
        """Queue a job. Returns False if the engine is closing.

        Never blocks, so a click cannot freeze the window, and never runs the
        job on the calling thread.
        """
        with self._lock:
            if self._closing.is_set() or self._catalog_switching:
                return False
            if self._to_reader_locked(job):
                return True
        if self._to_preparer(job):
            self._callbacks.on_work_changed()
            return True
        with self._lock:
            if self._closing.is_set() or self._catalog_switching:
                return False
            self._outstanding += 1
            pass_kind = self._pass_kind(job)
            if pass_kind is not None:
                self._passes[pass_kind] = self._passes.get(pass_kind, 0) + 1
            if job.kind not in JobKind.QUIET:
                self._asked.append(job)
            self._queue.put((job.priority, next(self._arrivals), job))
        self._callbacks.on_queue_changed(self._queue.qsize())
        if job.kind not in JobKind.QUIET:
            self._callbacks.on_work_changed()
        return True

    def begin_catalog_switch(self) -> bool:
        """Reserve a drained worker until the catalog change has been applied.

        Background batches (thumbnails, AI indexing) are regenerable caches, so
        a request drops the queued ones and tells a running one not to chain
        another; only work a person asked for holds the switch back.
        """
        with self._lock:
            if self._catalog_switching:
                return False
            with self._queue.mutex:
                kept = []
                dropped = 0
                for entry in self._queue.queue:
                    if entry[2] is self._STOP or self._pass_kind(entry[2]) is None:
                        kept.append(entry)
                    else:
                        dropped += 1
                        self._release_pass_locked(entry[2])
                if dropped:
                    heapq.heapify(kept)
                    self._queue.queue[:] = kept
                    self._queue.unfinished_tasks -= dropped
                    self._outstanding -= dropped
            current = self._current
            if current is not None and self._pass_kind(current) is not None:
                current.stop.set()
            reserved = not (self._outstanding or current is not None)
            if reserved:
                self._catalog_switching = True
            self._switch_waits_for_preparation = False
        if dropped:
            self._callbacks.on_queue_changed(self._queue.qsize())
        if reserved and not self.hold_preparation():
            # the documented contract: the records cannot move while the preparation's own
            # connection is open. It is asked to stop after the file it is on;
            # one that has not come back yet is the only thing still in the way.
            with self._lock:
                self._catalog_switching = False
                self._switch_waits_for_preparation = True
            return False
        return reserved

    @staticmethod
    def _pass_kind(job: Job) -> str | None:
        """The whole-library background pass a job belongs to, if it does."""
        if job.kind == JobKind.INDEX or (job.kind == JobKind.THUMBNAILS and job.file_ids is None):
            return job.kind
        return None

    def _release_pass_locked(self, job: Job) -> None:
        pass_kind = self._pass_kind(job)
        if pass_kind is not None:
            self._passes[pass_kind] = self._passes.get(pass_kind, 0) - 1

    def has_background_pass(self, kind: str) -> bool:
        """Is a whole-library thumbnail or index pass queued or running?"""
        with self._lock:
            return self._passes.get(kind, 0) > 0

    def catalog_switch_wait(self) -> str:
        """Plain words for what still holds back a move of PhotoFlow's records."""
        names = {
            JobKind.SYNC: "check",
            JobKind.DOWNLOAD: "download",
            JobKind.IMPORT_LOCAL: "import",
            JobKind.EXPORT: "photo book",
        }
        with self._lock:
            current = self._current
            preparing = self._switch_waits_for_preparation
        if preparing and current is None:
            return "Photo preparation is pausing so PhotoFlow's records can move. Try again in a moment."
        if current is None:
            what = "queued tasks"
        elif current.kind in JobKind.BACKGROUND:
            what = "photo preparation"
        else:
            what = f"the current {names[current.kind]}" if current.kind in names else "the current task"
        return f"Finishing {what} before PhotoFlow's records can move. Try again when it is done."

    def end_catalog_switch(self) -> None:
        with self._lock:
            self._catalog_switching = False
        self.release_preparation()

    # -- the background preparation the documented contract ---------------------------

    def _foreground(self) -> Foreground:
        """What this worker is doing, for the preparation. Called on the preparer's thread."""
        with self._lock:
            job = self._current
        # Something the person asked for runs, or waits its turn: the preparation's helpers drop to one.
        busy = (job is not None and job.kind not in JobKind.BACKGROUND) or self._normal_pending()
        if job is None:
            return Foreground(busy=busy)
        return Foreground(
            checking=job.kind in JobKind.GETTING,
            moving=job.kind in JobKind.MOVING or (job.kind == JobKind.VERIFY and job.repair),
            faces=job.kind == JobKind.PEOPLE_ACTION,
            verifying=job.kind == JobKind.VERIFY,
            busy=busy,
        )

    def _to_preparer(self, job: Job) -> bool:
        """Hand "find faces" and the suggestions actions to the preparation instead of queueing them here.

        They are the person asking the background to do something now, not
        work for the window's own worker, so they grey nothing and wait
        behind nothing but the page of photos in hand: the preparation's
        thread takes them at its next page boundary, ahead of the rest of
        its sweep, with its own connection, and the answer reaches the page
        as any job's would. A request still waiting when the window closes
        or PhotoFlow's records move is answered "not run". False when the
        preparation is not running (a window that has not started it, a
        records move in progress): the job is queued as always.
        """
        if not self._preparing or self._preparation_held > 0:
            return False
        if job.kind == JobKind.PEOPLE_ACTION and job.people.action == "scan":
            return self._hand(job, self._faces_task(job), STAGE_FACES, TASK_FACES)
        if job.kind == JobKind.PEOPLE_ACTION and job.people.action == "download-models":
            # the documented contract: the download writes two files in PhotoFlow's own folder and one
            # row for the local face profile. It touches no photo and no person, so it does
            # not wait behind the dates being filed on the window's worker. The person's
            # Pause is not about it: they asked for it just now.
            return self._hand(job, self._faces_task(job, honour_pause=False), "", TASK_FACE_MODELS)
        if job.kind == JobKind.SUGGEST_ACTION:
            # Every suggestions action takes the same lane as "Run", in the order asked: a Forget (or an
            # accept or decline) must not run on the window's worker while a Run is still waiting on a
            # provider, or the late answer would write back what was just forgotten.
            action = job.suggest.action
            contacts = action in ("run", "refresh")
            key = {"run": TASK_SUGGEST, "refresh": TASK_SUGGEST_REFRESH}.get(action, "")
            return self._hand(job, self._suggest_task(job), STAGE_SUGGEST if contacts else "", key)
        return False

    def _hand(self, job: Job, run: Callable[[Preparation], JobResult], stage: str, key: str) -> bool:
        """Give a request to the preparation, and remember it under its key so `work()` can say it is in hand."""
        if not self.preparer.request(self._task_for(job, run, stage, key)):
            return False
        if key:
            with self._lock:
                # The same key again while one is waiting is the same request (the preparation
                # keeps the first); whichever job is named here, it holds the same things.
                self._handed[key] = job
        return True

    def _task_for(self, job: Job, run: Callable[[Preparation], JobResult], stage: str, key: str) -> Task:
        return Task(
            run=run,
            done=self._task_finished,
            stage=stage,
            key=key,
            dropped=self._task_dropped,
            cancel=lambda: JobResult(
                job=job,
                status=RunStatus.STOPPED,
                exit_code=exit_code_for(RunStatus.STOPPED),
                message="Not run: PhotoFlow was closing or changing something first. Ask again when it is back.",
            ),
        )

    def _as_result(self, job: Job, work: Callable[[LineStream], JobResult]) -> JobResult:
        stream = LineStream(self._callbacks.on_line)
        try:
            return work(stream)
        except Exception as exc:  # noqa: BLE001 - reported, never fatal
            return JobResult(
                job=job,
                status=RunStatus.CONFIG_ERROR,
                exit_code=ExitCode.CONFIG_ERROR,
                message=f"{job.label} failed: {exc}",
                detail=traceback.format_exc(),
            )
        finally:
            stream.flush()

    def _to_reader_locked(self, job: Job) -> bool:
        """Give a page's read to the reader's thread instead of this queue. Called with `_lock` held.

        the documented contract. The read changes nothing, so it waits for nothing: not
        for the dates being filed here, and not for a face search holding
        the preparation's lane. It is taken only when this worker has
        already opened the catalog the read is for (so the file exists and
        its schema is this version's); otherwise, False, and the read is a
        job on this queue as before. It is counted like a queued job until
        its answer has reached the window, so a move of PhotoFlow's records
        still waits for it, and the reader's connection is closed before
        that answer is given.
        """
        if job.kind not in self._PAGE_READS:
            return False
        config = self._pending_config if self._pending_config is not None else self._config
        if self._catalog_opened is None or self._catalog_opened != Path(config.catalog_path):
            return False

        def read(catalog: Catalog) -> JobResult:
            from photoflow.providers import effective_ai_config

            effective = replace(config, ai=effective_ai_config(config.ai, catalog))
            return self._page_read(job, effective, catalog, lambda: self._reader_credential_store(config))

        def answer(outcome: object) -> None:
            if _needs_to_write(outcome) and self._back_to_the_worker(job):
                return
            if not isinstance(outcome, JobResult):
                outcome = JobResult(
                    job=job,
                    status=RunStatus.CONFIG_ERROR,
                    exit_code=ExitCode.CONFIG_ERROR,
                    message=f"{job.label} failed: {outcome}",
                    detail="".join(traceback.format_exception(outcome)) if isinstance(outcome, BaseException) else "",
                )
            self._callbacks.on_job_finished(outcome)

        if not self.reader.submit(config.catalog_path, read, answer):
            return False
        self._outstanding += 1
        return True

    def _back_to_the_worker(self, job: Job) -> bool:
        """A read the reader could not do without writing: queue it here after all. Called on the reader's thread.

        The one known case is the AI page's read on a catalog whose
        connections have not been grouped yet, a one-time step that writes.
        This worker does it with its own connection, in its turn, as it
        always did; the reads after that one are read-only again. The job
        is already counted (`_to_reader_locked`). False when the engine is
        closing: the read is answered as failed instead.
        """
        with self._lock:
            if self._closing.is_set():
                return False
            self._queue.put((job.priority, next(self._arrivals), job))
        self._callbacks.on_queue_changed(self._queue.qsize())
        return True

    def _reader_credential_store(self, config: cli.Config) -> object:
        """The credential store as the reader's thread resolved it. Called on that thread only; asked only whether a key exists."""
        if self._reader_credentials is None or self._reader_credentials_config is not config:
            self._reader_credentials_config = config
            self._reader_credentials = self._build_credentials(config)
        return self._reader_credentials

    def _suggest_task(self, job: Job) -> Callable[[Preparation], JobResult]:
        def run(preparation: Preparation) -> JobResult:
            return self._as_result(
                job,
                lambda stream: self._suggest_action(
                    job, config=preparation.effective_config(), sink=preparation.sink, index=preparation.catalog,
                    stream=stream, credentials=preparation.credentials,
                ),
            )

        return run

    def _faces_task(self, job: Job, *, honour_pause: bool = True) -> Callable[[Preparation], JobResult]:
        """"Find faces" or the model download: the same action, the same refusals and the same refreshed view as the job it replaces, on the preparation's thread.

        The person's own Pause is not lifted for a scan: while preparation
        is paused the answer says so and nothing is scanned.
        """

        def run(preparation: Preparation) -> JobResult:
            if honour_pause and self.preparer.paused:
                return JobResult(
                    job=job,
                    status=RunStatus.INCOMPLETE,
                    exit_code=ExitCode.INCOMPLETE,
                    message="Getting photos ready is paused, so no faces were looked for. Press Resume on Home, then try again.",
                )
            return self._as_result(
                job,
                lambda stream: self._people_action(
                    job, config=preparation.effective_config(), sink=preparation.sink, index=preparation.catalog,
                    stream=stream, credentials=preparation.credentials,
                ),
            )

        return run

    def _task_dropped(self) -> None:
        self._callbacks.on_work_changed()

    def _task_finished(self, outcome: object) -> None:
        if isinstance(outcome, JobResult):
            # Counted here, when there is an answer on its way to the window, and not when the request
            # was handed over: the preparation takes a second request under a key it already has as the
            # same request and answers once, so a count per request would never come back down. Each
            # answer is acknowledged once (`acknowledge_result`), which is what a move of PhotoFlow's
            # records waits for.
            with self._lock:
                self._outstanding += 1
            self._callbacks.on_job_finished(outcome)
        # The preparation has already let go of the request's key, so `work()` no longer names it.
        self._callbacks.on_work_changed()

    def _preparation_config(self) -> cli.Config:
        with self._lock:
            return self._pending_config if self._pending_config is not None else self._config

    @property
    def preparing(self) -> bool:
        """The window asked for background preparation (`start_preparation`); it may be paused, idle or held."""
        return self._preparing

    def start_preparation(self) -> None:
        """Begin getting photos ready in the background. The window calls this once, at launch."""
        with self._lock:
            if self._closing.is_set():
                return
            self._preparing = True
            held = self._preparation_held > 0
        if not held:
            self.preparer.start(self._preparation_config())

    def hold_preparation(self) -> bool:
        """Stop the preparation and wait for its connection to close, until `release_preparation`.

        For a change the preparation must not be running through: a move of
        PhotoFlow's records, a settings change that moves a folder. True
        when it is stopped (or was never started). False when it did not
        come back in time; nothing is held then, and it is running again.
        """
        with self._lock:
            self._preparation_held += 1
        if self.preparer.stop():
            return True
        self.release_preparation()
        return False

    def release_preparation(self) -> None:
        """The change `hold_preparation` waited for is done: prepare again, for the config now in force."""
        with self._lock:
            if self._preparation_held > 0:
                self._preparation_held -= 1
            start = self._preparing and self._preparation_held == 0 and not self._closing.is_set()
        if start:
            self.preparer.start(self._preparation_config())

    def wake_preparation(self) -> None:
        """Look again at once, without offering the files that could not be done before: the window came back to the front."""
        if self._preparing:
            self.preparer.wake(retry=False)

    def pause_preparation(self) -> None:
        self.preparer.pause()

    def resume_preparation(self) -> None:
        self.preparer.resume()

    def request_thumbnails(self, file_ids) -> bool:
        """Thumbnails for cells someone scrolled to, made ahead of everything else the preparation has to do."""
        return self.preparer.request_thumbnails(tuple(int(file_id) for file_id in file_ids))

    def acknowledge_result(self) -> None:
        with self._lock:
            self._outstanding -= 1

    def submit_all(self, jobs: list[Job]) -> int:
        """"Run All", which is N queued jobs and still one worker."""
        return sum(1 for job in jobs if self.submit(job))

    def reconfigure(self, new_config: cli.Config) -> None:
        """Adopt a new configuration. The worker rebuilds its collaborators on its next job.

        While a job runs the reference is only recorded, and the worker adopts
        it before the next job, so a running job never sees its configuration
        change. With no job running it is adopted at once. The catalog connection
        belongs to the worker thread (module docstring): the worker is the one
        that closes the old one, when it next notices the config is not the one
        its collaborators were built from.
        """
        with self._lock:
            if self._current is None:
                self._config = new_config
                self._pending_config = None
            else:
                self._pending_config = new_config
            restart = self._preparing and self._preparation_held == 0 and not self._closing.is_set()
        if restart:
            # the documented contract: the preparation's connection and folders belong to the
            # old config. It stops after the file it is on and starts again on the
            # new one. Inside `hold_preparation` the release does the restart.
            self.preparer.stop()
            self.preparer.start(new_config)

    def close(self, timeout: float | None = None) -> bool:
        'Stop accepting work, cancel outstanding prompts, drain, and join.'
        self._closing.set()
        # the documented contract: the preparation is told first, so it winds down while
        # the worker finishes, and joined last. It ends after the file it is
        # on; what it had not reached is picked up by the next launch.
        self.preparer.request_stop()
        self._broker.shutdown()
        # In the normal lane, behind the normal jobs already queued and
        # ahead of every thumbnail batch: closing the window finishes the
        # runs a person asked for and abandons the cache work, which the
        # next launch picks up where it stopped.
        self._queue.put((PRIORITY_NORMAL, next(self._arrivals), self._STOP))
        self._thread.join(timeout)
        joined = not self._thread.is_alive()
        # The reader takes nothing more (`_closing`), and a read is short: it finishes the one in hand.
        self.reader.close(timeout)
        if joined:
            # It writes no original and its catalog writes are whole
            # statements, so a preparation that has still not come back does
            # not hold the close: only the worker's job can.
            self.preparer.stop()
        return joined

    # -- the worker thread -------------------------------------------------

    def _loop(self) -> None:
        while True:
            _priority, _arrival, job = self._queue.get()
            if job is self._STOP:
                return
            writes = job.kind not in JobKind.QUIET
            if writes:
                self.settings_lock.acquire()
            with self._lock:
                if self._pending_config is not None:
                    self._config = self._pending_config
                    self._pending_config = None
                self._current = job
                if self._stop_for_close and job.kind in JobKind.STOPPED_BY_CLOSE:
                    job.stop.set()
            if job.kind not in JobKind.LEAVES_HOME_ALONE:
                self._set_idle(False)
                self._callbacks.on_job_started(job)
            if writes:
                # It was waiting and now runs: the line under a greyed button says so.
                self._callbacks.on_work_changed()
            try:
                with stopping_with(job.stop):
                    result = self._execute(job)
            except Exception as exc:  # noqa: BLE001 - reported, never fatal
                # A crash in one job must not kill the worker thread. If it
                # did, the window would stay open with every button live and
                # nothing behind them, which is worse than a reported failure.
                result = JobResult(
                    job=job,
                    status=RunStatus.CONFIG_ERROR,
                    exit_code=ExitCode.CONFIG_ERROR,
                    message=f"{job.label} failed: {exc}",
                    detail=traceback.format_exc(),
                )
            finally:
                with self._lock:
                    self._current = None
                    if writes:
                        # By identity: two jobs asking the same thing are equal, and only this one ended.
                        self._asked = [asked for asked in self._asked if asked is not job]
                if writes:
                    self.settings_lock.release()
            self._chain_thumbnails(result)
            with self._lock:
                self._release_pass_locked(job)
            self._callbacks.on_job_finished(result)
            if writes:
                self._callbacks.on_work_changed()
            if job.kind == JobKind.AI_ACTION:
                # the documented contract: an AI setting or authorization changed (a profile, a key, a
                # grant, the switch itself). The AI lane forgets what it was waiting out.
                self.preparer.settings_changed()
            elif job.kind not in JobKind.LEAVES_PREPARATION_ASLEEP:
                # the documented contract: a check, an import or an answer came to its end, in
                # whatever state. Whatever it left is prepared now.
                self.preparer.wake(retry=True)
            self._callbacks.on_queue_changed(self._queue.qsize())
            if not self._normal_pending(asked_for=True):
                self._set_idle(True)

    def _set_idle(self, idle: bool) -> None:
        if idle != self._idle:
            self._idle = idle
            self._callbacks.on_idle_changed(idle)

    def _normal_pending(self, *, asked_for: bool = False) -> bool:
        """Is a job other than a thumbnail batch waiting in the queue?

        `asked_for` leaves out the reads and quick jobs that never grey Home
        (`JobKind.LEAVES_HOME_ALONE`): the engine is idle for Home when only
        those are waiting.
        """
        with self._queue.mutex:
            return any(
                priority == PRIORITY_NORMAL
                and entry is not self._STOP
                and not (asked_for and entry.kind in JobKind.LEAVES_HOME_ALONE)
                for priority, _n, entry in self._queue.queue
            )

    def _chain_thumbnails(self, result: JobResult) -> None:
        """Queue the next batch while the last one says more is left.

        Behind anything queued meanwhile, by the priority. A batch that
        failed is not chained: the reason is reported once, and the next
        read of the Browser asks again rather than looping on a broken
        cache folder.
        """
        job = result.job
        if job.stop.is_set() and self._pass_kind(job) is not None:
            return
        if job.kind == JobKind.INDEX:
            # Slice 19: the index chain, the same shape. A batch that stopped
            # (refused, or failures in a row) says `more` is False and ends it.
            if result.ok and not self._closing.is_set() and getattr(result.payload, "more", False):
                self.submit(replace(job, chained=True))
            return
        if job.kind != JobKind.THUMBNAILS or not result.ok or self._closing.is_set():
            return
        report = result.payload
        remaining = getattr(report, "remaining", 0) or 0
        if remaining <= 0:
            return
        if job.file_ids is None:
            self.submit(replace(job, after_id=int(getattr(report, "cursor", 0) or 0)))
            return
        touched = set(getattr(report, "file_ids", ()) or ())
        left = tuple(file_id for file_id in job.file_ids if file_id not in touched)
        if left:
            self.submit(replace(job, file_ids=left))

    def _build_components(self) -> _Components:
        """Build the core's collaborators, on this thread, once.

        See the module docstring for why "on this thread" is a correctness
        requirement rather than a convenience.
        """
        if self._components is not None and self._components_config is not self._config:
            for stale in (self._components.index, self._components.real_sink):
                with contextlib.suppress(Exception):
                    stale.close()
            self._components = None
        if self._components is None:
            self._components_config = self._config
            real_sink = cli.build_sink(self._config)
            gui_sink = CallbackSink(
                lambda event, fields: self._callbacks.on_audit(event, dict(fields))
            )
            self._components = _Components(
                # Two arguments, not one list, and the split is the point.
                # The durable log is what makes a run auditable, so its
                # failure propagates and kills the job at the next audit
                # point rather than letting the download go on installing
                # files and writing catalog rows unrecorded. The GUI is a
                # spectator and its failure is reported, never fatal.
                sink=FanOutSink(
                    (real_sink,),
                    (gui_sink,),
                    on_error=self._on_listener_error,
                ),
                index=cli.build_index(self._config),
                coverage=cli.build_coverage(self._config),
                real_sink=real_sink,
            )
            # the documented contract: this catalog file now exists at this version's schema, so the reader may
            # open it read-only. A stand-in index (a test's) is not a file anyone else can open.
            opened = Path(self._config.catalog_path) if isinstance(self._components.index, Catalog) else None
            with self._lock:
                self._catalog_opened = opened
        return self._components

    def _credential_store(self) -> object:
        """The OS keyring, or the encrypted-file fallback, resolved once on this thread."""
        if self._credentials is None or self._credentials_config is not self._config:
            self._credentials_config = self._config
            self._credentials = self._build_credentials(self._config)
        return self._credentials

    def _on_listener_error(self, sink: object, exc: BaseException) -> None:
        """An optional listener threw. Say so, and carry on.

        Goes to `on_line` rather than back through the audit sink, which
        would be asking the fan-out to report its own fan-out failure. The
        durable trail is unaffected by this event by construction: it was
        already written before any listener ran.
        """
        self._callbacks.on_line(f"note: a GUI log listener failed ({exc}). The run continues.")

    def request_stop(self) -> bool:
        with self._lock:
            job = self._current
            if job is None or job.kind not in JobKind.STOPPABLE:
                return False
            job.stop.set()
            return True

    def stop_for_close(self) -> None:
        """The window is closing: stop the running job after its file, and every stoppable job queued behind it.

        The same cooperative stop as `request_stop`, so a copy is still never cut off or left
        unverified; a queued job starts already stopped and ends at its first boundary. It also
        reaches the library passes (`JobKind.PASSES`) that Stop does not offer, so no pass
        holds the close for longer than the file it is on.
        """
        with self._lock:
            self._stop_for_close = True
            job = self._current
            if job is not None and job.kind in JobKind.STOPPED_BY_CLOSE:
                job.stop.set()
        self.preparer.request_stop()

    def stop_running_pass(self) -> None:
        """The window is closing while a background pass runs: end that pass after its file.

        A thumbnail or index batch is not worth a question, so closing does not ask one,
        and it asks nothing of the jobs queued behind it either: those finish as they did
        (`close` runs them). Only the batch in hand is told to stop, so closing does not
        wait out a pass that can run for hours.
        """
        with self._lock:
            job = self._current
            if job is not None and job.kind in JobKind.PASSES:
                job.stop.set()
        self.preparer.request_stop()

    def _people_action(self, job: Job, *, config, sink, index, stream, credentials) -> JobResult:
        """One people or faces action to its `JobResult`, on whichever thread and connection the caller owns."""
        request = job.people
        action = request.action
        refusal = ""
        try:
            if action in ("download-models", "scan", "refresh"):
                outcome = self._run_faces(
                    config,
                    action="download-models" if action == "download-models" else None,
                    account_name=None,
                    refresh=action == "refresh",
                    sink=sink,
                    index=index,
                    stream=stream,
                    credentials=credentials,
                )
                if isinstance(outcome, list):
                    status = max((report.status for report in outcome), key=lambda value: int(exit_code_for(value)), default=RunStatus.OK)
                else:
                    status = outcome
            else:
                try:
                    status = self._run_people(
                        config,
                        action=action,
                        person=getattr(request, "person", None),
                        name=getattr(request, "name", None),
                        target=getattr(request, "target", None),
                        face_id=getattr(request, "face_id", None),
                        all_people=bool(getattr(request, "all_people", False)),
                        yes=True,
                        face_ids=getattr(request, "face_ids", None),
                        exclude_ids=getattr(request, "exclude_ids", None),
                        expect=getattr(request, "expect", None),
                        record_id=getattr(request, "record_id", None),
                        sink=sink,
                        index=index,
                        stream=stream,
                        interactive=False,
                    )
                except cli.ConfigError as exc:
                    # A refusal changes nothing the documented contract: the page says why in the owner's
                    # words and draws what is really there now, which is what the person needs
                    # after "more faces than the number shown".
                    refusal = str(exc).removeprefix("people: ")
                    status = RunStatus.CONFIG_ERROR
        finally:
            stream.flush()
        payload = self._people_view(config, index, getattr(request, "query", None))
        return JobResult(job=job, status=status, exit_code=exit_code_for(status), message=refusal, payload=payload)

    def _people_view(self, config, index, query: object):
        """The People page's value for what it has open (`query`, a `photoflow.faces.PeopleQuery`, or None for the page itself)."""
        if query is None:
            return self._build_people(config, index)
        return self._build_people(config, index, query=query)

    def _suggest_action(self, job: Job, *, config, sink, index, stream, credentials) -> JobResult:
        """One suggestions action to its `JobResult`, on whichever thread and connection the caller owns."""
        request = job.suggest
        from photoflow.events import EventRequest, act
        if isinstance(request, EventRequest):
            payload = act(config, index, request)
            sink.emit("events.action", {"action": request.action, "photos": len(request.expected)})
            return JobResult(job=job, status=RunStatus.OK, exit_code=0, payload=payload)
        status = self._run_suggest(
            config,
            action=request.action,
            ids=getattr(request, "ids", None),
            name=getattr(request, "name", None),
            include_declined=bool(getattr(request, "include_declined", False)),
            sink=sink,
            index=index,
            stream=stream,
            credentials=credentials,
            via="page",
        )
        stream.flush()
        status = status if isinstance(status, RunStatus) else getattr(status, "status", RunStatus.OK)
        payload = self._suggestions(config, index, getattr(request, "query", None))
        return JobResult(job=job, status=status, exit_code=exit_code_for(status), payload=payload)

    def _suggestions(self, config, index, query: object):
        """The Suggestions page's read. With no query (and for a builder that takes none): the first screenful of what is waiting."""
        from photoflow.events import EventQuery, read_events
        if isinstance(query, EventQuery):
            return read_events(config, index, query)
        if query is None:
            return self._build_suggestions(config, index)
        return self._build_suggestions(config, index, query)

    #: the documented contract: the reads whose page waits on them to offer its buttons. They change nothing, so
    #: they run on the reader's thread and read-only connection (`_to_reader_locked`) rather than wait
    #: behind the jobs on the window's worker; here on the worker only until it has opened the catalog.
    _PAGE_READS = frozenset({JobKind.AI_STATUS, JobKind.PEOPLE, JobKind.SUGGEST_LIST, JobKind.COMPARE_READ})

    def _page_read(self, job: Job, config, index, credentials: Callable[[], object]) -> JobResult:
        """One page's read, on whichever thread and connection the caller owns. The credential store is asked only whether a key exists."""
        if job.kind == JobKind.AI_STATUS:
            payload = self._build_ai_status(ai=config.ai, catalog=index, credentials=credentials())
        elif job.kind == JobKind.PEOPLE:
            payload = self._people_view(config, index, job.people)
        elif job.kind == JobKind.SUGGEST_LIST:
            payload = self._suggestions(config, index, job.suggest_query)
        else:
            payload = self._build_compare(config, index, credentials=credentials(), run_id=getattr(job.compare, "run_id", None))
        return JobResult(job=job, status=RunStatus.OK, exit_code=ExitCode.OK, payload=payload)

    def _execute(self, job: Job) -> JobResult:
        components = self._build_components()
        from photoflow.providers import effective_ai_config

        if isinstance(components.index, Catalog):
            effective_ai = effective_ai_config(self._config.ai, components.index)
            if effective_ai != self._config.ai:
                self._config = replace(self._config, ai=effective_ai)
        stream = LineStream(self._callbacks.on_line)

        if job.kind == JobKind.SYNC:
            from photoflow.sync import run_sync
            report = run_sync(
                replace(self._config, period=replace(self._config.period, default=job.period)) if job.period else self._config,
                dry_run=False, sink=components.sink,
                catalog=components.index, coverage=components.coverage, stream=stream,
                manual=True,  # the scheduled task runs the CLI; a GUI sync is a person's, and never moves the since-last-sync anchor
            )
            stream.flush()
            status = {"stopped": RunStatus.STOPPED, "complete": RunStatus.OK}.get(report.status, RunStatus.INCOMPLETE)
            return JobResult(job, status, report.exit_code, report.plain_line(name_of=person_name), payload=report)

        if job.kind == JobKind.IMPORT_LOCAL:
            from photoflow.local import run_import_local
            report = run_import_local(self._config, source_name=job.account, sink=components.sink,
                                      catalog=components.index, stream=stream)
            stream.flush()
            return JobResult(job, report.status, report.exit_code, report.message)

        if job.kind == JobKind.AUTH_STATUS:
            # No providers, on purpose. This is the non-prompting path, and
            # handing it a provider would make it prompting.
            status = self._run_auth(
                self._config,
                account_name=job.account,
                status_only=True,
                sink=components.sink,
                stream=stream,
                interactive=False,
            )
            stream.flush()
            return JobResult(job=job, status=status, exit_code=exit_code_for(status))

        if job.kind == JobKind.AUTH:
            status = self._run_auth(
                self._config,
                account_name=job.account,
                status_only=False,
                sink=components.sink,
                password_provider=self._broker.password_provider_for(job.account),
                code_prompt=self._broker.code_prompt_for(job.account),
                stream=stream,
                # Explicitly False. The pinned contract is that an explicitly
                # passed provider is used regardless of the tty check, which is
                # what lets a windowed binary with no tty authenticate at all.
                interactive=False,
            )
            stream.flush()
            return JobResult(job=job, status=status, exit_code=exit_code_for(status))

        if job.kind == JobKind.DASHBOARD:
            # A read, not a run: no run row, no audit line, nothing on disk
            # touched. The catalog connection is the worker's, which is why
            # the read happens here rather than on the UI thread.
            payload = self._build_dashboard(
                self._config, components.index, next_run=self._next_run()
            )
            return JobResult(
                job=job, status=RunStatus.OK, exit_code=ExitCode.OK, payload=payload
            )

        if job.kind in self._PAGE_READS:
            return self._page_read(job, self._config, components.index, self._credential_store)

        if job.kind == JobKind.PEOPLE_ACTION:
            # Slice 18: one `photoflow people` or `photoflow faces` action
            # through the console's own function, on this catalog
            # connection. A refusal raises `ConfigError`, reported as a
            # failed job with the reason; the payload is always the
            # refreshed view so the page re-renders either way. (A `scan`
            # asked for while the window is preparing photos goes to the
            # preparation's thread instead: `_to_preparer`.)
            return self._people_action(
                job, config=self._config, sink=components.sink, index=components.index, stream=stream,
                credentials=self._credential_store(),
            )

        if job.kind == JobKind.AI_ACTION:
            # Slice 17: one `photoflow ai` action through the console's own
            # function, on this catalog connection. A key the dialog took
            # reaches `run_ai_command` as its stdin and nowhere else. The
            # authorization dialog already showed the wording, so `yes` is
            # the owner's click. A refusal raises `ConfigError`, reported as
            # a failed job with the reason; the payload is always the
            # refreshed status so the page re-renders either way.
            request = job.ai
            if request.action == "check-connection":
                from photoflow.providers import list_connection_models

                connection = next((c for c in components.index.ai_connections() if c[0] == request.connection_id), None)
                if connection is None:
                    raise ValueError("This connection no longer exists")
                profile = components.index.ai_profile(connection[2][0][0])
                if profile is None:
                    raise ValueError("This connection no longer exists")
                listing = list_connection_models(profile.type, profile.base_url, self._credential_store().get(profile.name))
                messages = {"connected": f"Connected. {len(listing.models)} models available.",
                            "bad_key": "The key was not accepted.", "unreachable": "Can't reach this service.",
                            "unavailable": "This service could not list its models."}
                result_status = RunStatus.OK if listing.state == "connected" else RunStatus.INCOMPLETE
                for profile_id, _, _ in connection[2]:
                    row = components.index.ai_profile(profile_id)
                    if row is not None:
                        components.index.record_ai_validation(row.id, ok=listing.state == "connected", provider_type=row.type,
                                                              model=row.model, version=listing.version or "unknown",
                                                              capabilities={}, message=messages[listing.state])
                components.sink.emit("ai.connection.checked", {"connection": connection[1], "ok": listing.state == "connected"})
                payload = self._build_ai_status(ai=self._config.ai, catalog=components.index, credentials=self._credential_store())
                return JobResult(job=job, status=result_status, exit_code=exit_code_for(result_status),
                                 message=messages[listing.state], payload=payload)
            if request.action in ("add-connection", "permissions", "edit-models"):
                from photoflow.providers import save_connection, set_connection_permissions, update_connection_models

                if request.action == "add-connection":
                    draft = request.connection
                    try:
                        save_connection(name=draft.name, provider_type=draft.provider_type, base_url=draft.base_url,
                                        cloud_override=draft.cloud_override,
                                        models=[(m.identifier, m.name, m.capabilities) for m in draft.models],
                                        routes=draft.routes, permissions=draft.permissions, secret=draft.secret,
                                        catalog=components.index, credentials=self._credential_store(), sink=components.sink,
                                        connection_id=request.connection_id, checked=getattr(draft, "checked", False),
                                        version=getattr(draft, "version", ""))
                    finally:
                        draft.secret = ""
                elif request.action == "permissions":
                    set_connection_permissions(request.connection_id, dict(request.permission_changes),
                                               catalog=components.index, sink=components.sink)
                else:
                    update_connection_models(request.connection_id, request.model_edits, ai=self._config.ai,
                                             catalog=components.index, credentials=self._credential_store(), sink=components.sink)
                self._config = replace(self._config, ai=effective_ai_config(self._config.ai, components.index))
                payload = self._build_ai_status(ai=self._config.ai, catalog=components.index, credentials=self._credential_store())
                return JobResult(job=job, status=RunStatus.OK, exit_code=exit_code_for(RunStatus.OK), payload=payload)
            if request.action == "settings":
                from photoflow.providers import TASK_CAPABILITY

                index = components.index
                for task, name in request.routes:
                    profile = index.ai_profile_by_name(name) if name else None
                    if task not in TASK_CAPABILITY or (name and (profile is None or TASK_CAPABILITY[task] not in profile.capabilities)):
                        raise ValueError("The selected model is no longer available for this job")
                index.conn.execute("BEGIN IMMEDIATE")
                try:
                    for task, name in request.routes:
                        index.set_ai_preference(task, name)
                    if request.enabled is not None:
                        index.set_ai_enabled(request.enabled)
                    index.conn.execute("COMMIT")
                except BaseException:
                    index.conn.execute("ROLLBACK")
                    raise
                self._config = replace(self._config, ai=effective_ai_config(self._config.ai, index))
                components.sink.emit("ai.settings.changed", {"tasks": [task for task, _ in request.routes], "enabled": request.enabled})
                payload = self._build_ai_status(ai=self._config.ai, catalog=index, credentials=self._credential_store())
                return JobResult(job=job, status=RunStatus.OK, exit_code=exit_code_for(RunStatus.OK), payload=payload)
            secret = getattr(request, "secret", None)
            status = self._run_ai(
                self._config,
                action=request.action,
                name=request.name,
                provider_type=getattr(request, "provider_type", None),
                model=getattr(request, "model", None),
                base_url=getattr(request, "base_url", None),
                capabilities=getattr(request, "capabilities", None),
                cloud=bool(getattr(request, "cloud", False)),
                key_stdin=bool(secret),
                kind=getattr(request, "kind", None),
                yes=True,
                sink=components.sink,
                index=components.index,
                stream=stream,
                credentials=self._credential_store(),
                interactive=False,
                stdin=io.StringIO(f"{secret}\n") if secret else None,
            )
            stream.flush()
            payload = self._build_ai_status(ai=self._config.ai, catalog=components.index, credentials=self._credential_store())
            return JobResult(job=job, status=status, exit_code=exit_code_for(status), payload=payload)

        if job.kind == JobKind.BROWSER:
            # A read like the dashboard's: no run row, no audit line. The
            # filter rides along so narrowing the grid is this same read.
            if job.filter is not None:
                # Slice 19: a filter with a query may embed the words through
                # the gate, which audits; the sink and the credential store
                # ride along for that one call and nothing else.
                payload = self._build_browser(
                    self._config, components.index, job.filter, sink=components.sink, credentials=self._credential_store()
                )
            else:
                payload = self._build_browser(self._config, components.index)
            return JobResult(
                job=job, status=RunStatus.OK, exit_code=ExitCode.OK, payload=payload
            )

        if job.kind == JobKind.INSPECT:
            # One file's facts from the catalog and its audit lines from the
            # log the sink appends to. Reading the log here, on the worker,
            # is what keeps a large log off the UI thread; the sink flushes
            # every line it writes, so what is read is complete.
            payload = self._build_inspector(
                self._config,
                components.index,
                job.file_id,
                audit_path=self._config.audit_log_dir / cli.AUDIT_LOG_NAME,
            )
            return JobResult(
                job=job, status=RunStatus.OK, exit_code=ExitCode.OK, payload=payload
            )

        if job.kind == JobKind.INDEX:
            # Slice 19: one batch of the semantic index, through the gate,
            # on the worker because it reads the catalog, writes the two
            # index tables and the audit log. With AI off it does nothing
            # and reports no more work.
            if not job.chained:
                self._index_seen = set()
            report = self._index_batch(
                self._config,
                catalog=components.index,
                sink=components.sink,
                limit=job.limit or INDEX_BATCH,
                account_name=None if job.account == EVERY_SOURCE else job.account,
                credentials=self._credential_store(),
                seen=self._index_seen,
            )
            return JobResult(job=job, status=RunStatus.OK, exit_code=ExitCode.OK, payload=report)

        if job.kind == JobKind.SUGGEST_ACTION:
            # Slice 20: one `photoflow suggest` action through the console's
            # own function, on this catalog connection. `run` and `refresh`
            # are the only actions that contact anyone, and only the suggest
            # task's profile, only when the gate allows. A refusal raises
            # `ConfigError`, reported as a failed job; the payload is always
            # the refreshed list so the page re-renders either way. (A `run`
            # asked for while the window is preparing photos goes to the
            # preparation's thread instead: `_to_preparer`.)
            return self._suggest_action(
                job, config=self._config, sink=components.sink, index=components.index, stream=stream,
                credentials=self._credential_store(),
            )

        if job.kind == JobKind.MISMATCH_LIST:
            # A read like the dashboard's: the catalog alone, nothing written,
            # no file touched.
            payload = mismatch_model.MismatchResult(view=mismatch.build_mismatch_view(self._config, components.index))
            return JobResult(job=job, status=RunStatus.OK, exit_code=ExitCode.OK, payload=payload)

        if job.kind == JobKind.MISMATCH_ACTION:
            # One owner click. Move is the only thing that touches a file, by
            # the placement journal, and each photo is re-judged first so a
            # stale screen cannot move one that was fixed meanwhile.
            request = job.mismatch
            ids = tuple(request.ids)
            moved = failed = skipped = 0
            status = RunStatus.OK
            if request.action == mismatch_model.MOVE:
                report = mismatch.move_mismatched(self._config, components.index, components.sink, ids)
                moved, failed, skipped = report.moved, report.failed, report.skipped
                if report.failed:
                    status = RunStatus.INCOMPLETE
                elif report.stopped:
                    status = RunStatus.STOPPED
            elif request.action == mismatch_model.LEAVE:
                mismatch.leave_here(self._config, components.index, ids)
            elif request.action == mismatch_model.MENTION_AGAIN:
                mismatch.mention_again(self._config, components.index, ids)
            payload = mismatch_model.MismatchResult(
                view=mismatch.build_mismatch_view(self._config, components.index),
                action=request.action, moved=moved, failed=failed, skipped=skipped,
            )
            return JobResult(job=job, status=status, exit_code=exit_code_for(status), payload=payload)

        if job.kind == JobKind.REMOVED_LIST:
            # A read: the catalog alone, nothing written, no file touched.
            return JobResult(job=job, status=RunStatus.OK, exit_code=ExitCode.OK,
                             payload=_removed_result(self._config, components.index))

        if job.kind == JobKind.REMOVED_ACTION:
            payload, status = _removed_action(self._config, components.index, components.sink, job.removed, stream)
            stream.flush()
            return JobResult(job=job, status=status, exit_code=exit_code_for(status),
                             message=library_model.removed_words(payload), payload=payload)

        if job.kind == JobKind.VIDEOS_STATE:
            return JobResult(job=job, status=RunStatus.OK, exit_code=ExitCode.OK,
                             payload=_videos_state(self._config, components.index, job.videos))

        if job.kind == JobKind.VIDEOS_ACTION:
            payload, status = _videos_action(self._config, components.index, components.sink, job.videos, stream)
            stream.flush()
            return JobResult(job=job, status=status, exit_code=exit_code_for(status),
                             message=library_model.videos_result_words(payload), payload=payload)

        if job.kind == JobKind.LAYOUT_STATE:
            return JobResult(job=job, status=RunStatus.OK, exit_code=ExitCode.OK,
                             payload=_layout_state(self._config, components.index, job.layout))

        if job.kind == JobKind.LAYOUT_ACTION:
            payload, status = _layout_action(self._config, components.index, components.sink, stream)
            stream.flush()
            return JobResult(job=job, status=status, exit_code=exit_code_for(status),
                             message=library_model.layout_result_words(payload), payload=payload)

        if job.kind == JobKind.COMPARE_ACTION:
            # Slice 21: one `photoflow compare` action through the console's
            # own function, on this catalog connection. `run` contacts each
            # named profile in turn, only when the gate allows; a refusal is
            # a cell in the table, not a failed job. A bad request raises
            # `ConfigError`, reported as a failed job; the payload is always
            # the refreshed read so the page re-renders either way.
            request = job.compare
            outcome = self._run_compare(
                self._config,
                action=request.action,
                task=getattr(request, "task", None),
                profiles=getattr(request, "profiles", None),
                ids=getattr(request, "ids", None),
                run_id=getattr(request, "run_id", None),
                max_tokens=getattr(request, "max_tokens", None),
                logprobs=bool(getattr(request, "logprobs", True)),
                sink=components.sink,
                index=components.index,
                stream=stream,
                credentials=self._credential_store(),
                via="page",
            )
            stream.flush()
            status = outcome if isinstance(outcome, RunStatus) else getattr(outcome, "status", RunStatus.OK)
            shown = getattr(getattr(outcome, "run", None), "id", None) or getattr(request, "run_id", None)
            payload = self._build_compare(self._config, components.index, credentials=self._credential_store(), run_id=shown)
            return JobResult(job=job, status=status, exit_code=exit_code_for(status), payload=payload)

        if job.kind == JobKind.INDEX_FORGET:
            # Slice 19: `photoflow index forget` through the console's own
            # function: every caption and vector deleted, audited.
            status = self._run_index(
                self._config,
                action="forget",
                account_name=None,
                refresh=False,
                sink=components.sink,
                index=components.index,
                stream=stream,
            )
            stream.flush()
            status = status if isinstance(status, RunStatus) else RunStatus.OK
            return JobResult(job=job, status=status, exit_code=exit_code_for(status))

        if job.kind == JobKind.THUMBNAILS:
            # One batch of the cache pass, on the worker because it reads
            # the catalog for the rows and writes the audit log. The cache
            # folder is the only thing it changes.
            report = self._thumbnail_batch(
                self._config,
                catalog=components.index,
                sink=components.sink,
                limit=job.limit or THUMBNAIL_BATCH,
                file_ids=job.file_ids,
                account_name=None if job.account == EVERY_SOURCE else job.account,
                after_id=job.after_id,
            )
            return JobResult(
                job=job, status=RunStatus.OK, exit_code=ExitCode.OK, payload=report
            )

        if job.kind == JobKind.LOCAL_REPAIR:
            from photoflow.local_repair import LocalCopyMismatch, repair_local

            try:
                repair_local(components.index, components.sink, job.file_id, int(job.value))
            except LocalCopyMismatch as exc:
                return JobResult(job=job, status=RunStatus.INCOMPLETE, exit_code=exit_code_for(RunStatus.INCOMPLETE),
                                 message=str(exc), payload="local-copy-mismatch")
            return JobResult(job=job, status=RunStatus.OK, exit_code=ExitCode.OK)

        if job.kind == JobKind.VERIFY:
            reports = self._run_verify(
                self._config,
                account_name=job.account,
                repair=job.repair,
                sink=components.sink,
                index=components.index,
                password_provider=self._broker.password_provider_for(job.account),
                code_prompt=self._broker.code_prompt_for(job.account),
                stream=stream,
                interactive=False,
            )
            stream.flush()
            worst = max(reports, key=lambda report: int(report.exit_code), default=None)
            status = worst.status if worst is not None else RunStatus.OK
            message = worst.message if worst is not None and worst.message else ""
            return JobResult(
                job=job, status=status, exit_code=exit_code_for(status), message=message
            )

        if job.kind in JobKind.REVIEW:
            # The same function `photoflow review set`, `accept` and `undo`
            # call, on the same catalog connection, never the CLI as a
            # subprocess. A bad id, date or source raises `ConfigError`,
            # which the loop reports as a failed job with the reason in its
            # message. On a placed file, set and accept are a correction.
            actions = {JobKind.REVIEW_SET: "set", JobKind.REVIEW_ACCEPT: "accept", JobKind.REVIEW_UNDO: "undo"}
            status = self._run_review(
                self._config,
                action=actions[job.kind],
                account_name=None,
                file_id=job.file_id,
                value=job.value,
                sink=components.sink,
                index=components.index,
                stream=stream,
            )
            stream.flush()
            return JobResult(job=job, status=status, exit_code=exit_code_for(status))

        if job.kind == JobKind.CLASSIFY_SET:
            # `photoflow classify set ID KIND` on the worker's catalog
            # connection (slice 13). A bad id or word raises `ConfigError`,
            # reported as a failed job with the reason in its message.
            status = self._run_classify(
                self._config,
                action="set",
                account_name=None,
                file_id=job.file_id,
                kind=job.value,
                sink=components.sink,
                index=components.index,
                stream=stream,
            )
            stream.flush()
            status = status if isinstance(status, RunStatus) else RunStatus.OK
            return JobResult(job=job, status=status, exit_code=exit_code_for(status))

        if job.kind == JobKind.EXPORT_EXCLUSION:
            status = cli.run_export_command(
                self._config, action=job.value, ids=job.file_ids,
                sink=components.sink, index=components.index, stream=stream,
            )
            stream.flush()
            return JobResult(job=job, status=status, exit_code=exit_code_for(status))

        if job.kind in JobKind.CONSOLIDATION:
            # Slice 15: the owner's consolidation of one group, or its undo,
            # through the function the console uses, on this catalog
            # connection. A refusal raises `ConfigError`, reported as a
            # failed job with the reason in its message; nothing moved.
            status = self._run_consolidate(
                self._config,
                action="undo" if job.kind == JobKind.CONSOLIDATE_UNDO else "keep",
                group=job.value,
                keep=job.file_id if job.kind == JobKind.CONSOLIDATE else None,
                via="inspector",
                sink=components.sink,
                index=components.index,
                stream=stream,
            )
            stream.flush()
            return JobResult(job=job, status=status, exit_code=exit_code_for(status))

        if job.kind == JobKind.BATCH:
            # Slice 14: one answer over many files, each through the single
            # action's own function on this catalog connection, never the
            # CLI as a subprocess. The report carries every file's outcome;
            # a refused file is a line in it, not a failed job.
            report = self._run_batch(
                self._config,
                job.batch,
                catalog=components.index,
                sink=components.sink,
                stream=stream,
            )
            stream.flush()
            status = getattr(report, "status", RunStatus.OK)
            message = report.summary_line() if hasattr(report, "summary_line") else ""
            return JobResult(job=job, status=status, exit_code=exit_code_for(status), message=message, payload=report)

        if job.kind == JobKind.EXPORT_STATE:
            request = job.export_state
            payload = self._build_export_state(
                self._config,
                components.index,
                selected_mode=request.selected_mode,
                selected_book_year=request.selected_book_year,
                selected_album_names=request.selected_album_names,
                leave_out_screenshots=request.leave_out_screenshots,
                include_live_video=request.include_live_video,
                convert_heic=request.convert_heic,
                override_root=request.override_root,
            )
            return JobResult(job=job, status=RunStatus.OK, exit_code=ExitCode.OK, payload=payload)

        if job.kind == JobKind.EXPORT:
            # Slice 22: export the plan on this catalog connection,
            # respecting cooperative stop at asset boundaries.
            from photoflow.export import EXPORT_COMPLETE, run_export
            report = run_export(job.export, catalog=components.index, sink=components.sink, stream=stream)
            stream.flush()
            status = RunStatus.OK if report.outcome == EXPORT_COMPLETE else RunStatus.STOPPED if report.outcome == "stopped" else RunStatus.INCOMPLETE
            return JobResult(job=job, status=status, exit_code=exit_code_for(status), message=report.message, payload=report)

        report = self._run_download(
            self._config,
            account_name=job.account,
            period_spec=job.period or self._config.period.default,
            limit=job.limit,
            full_inventory=False,
            sink=components.sink,
            index=components.index,
            coverage=components.coverage,
            password_provider=self._broker.password_provider_for(job.account),
            code_prompt=self._broker.code_prompt_for(job.account),
            stream=stream,
            interactive=False,
        )
        stream.flush()
        status, exit_code, message = report.status, report.exit_code, report.message
        if report.status is not RunStatus.STOPPED and isinstance(components.index, Catalog):
            # A download alone leaves its files in the waiting folder. Whatever
            # came of it, finished or not, the person's photos are dated and
            # placed now, so a failed or partial download never strands the
            # ones that did arrive. The job still reports the download's own
            # outcome; an organize step that fails after a clean download makes
            # the job incomplete rather than hiding it.
            organized = self._run_organize(
                self._config,
                account_name=job.account,
                sink=components.sink,
                catalog=components.index,
                coverage=components.coverage,
                stream=stream,
            )
            stream.flush()
            if organized is not None and organized.failed_steps and status in (RunStatus.OK, RunStatus.EMPTY_PERIOD):
                status, exit_code, message = RunStatus.INCOMPLETE, organized.exit_code, organized.last_line()
        return JobResult(job=job, status=status, exit_code=exit_code, message=message)


def _removed_result(config, catalog, **extra) -> library_model.RemovedResult:
    """Removed as it stands."""
    from photoflow import remove

    return library_model.RemovedResult(view=remove.removed_view(config, catalog), **extra)


def _removed_action(config, catalog, sink, request, stream):
    """One click about Removed. Returns the refreshed result and the job's status."""
    from photoflow import duplicates, remove

    status = RunStatus.OK
    extra: dict[str, object] = {"action": request.action}
    if request.action == library_model.REMOVE:
        report = remove.remove_files(
            config, request.ids, label=request.label, via=remove.VIA_BROWSER, catalog=catalog, sink=sink, stream=stream
        )
        status = report.status
        extra.update(
            done=len(report.removed), refused=tuple(report.refused), failed=len(report.failed),
            removal_ref=f"r{report.removal_id}" if report.removal_id is not None else "",
        )
    elif request.action == library_model.RESTORE:
        report = remove.restore_files(
            config, file_ids=request.ids or None, group=request.group, everything=request.everything,
            via=remove.VIA_BROWSER, catalog=catalog, sink=sink, stream=stream,
        )
        status = report.status
        extra.update(done=len(report.restored), refused=tuple(report.refused), failed=len(report.failed), gone=len(report.gone))
    elif request.action == library_model.DELETE:
        report = remove.delete_forever(
            config, file_ids=request.ids or None, group=request.group, everything=request.everything,
            via=remove.VIA_BROWSER, catalog=catalog, sink=sink, stream=stream,
        )
        status = report.status
        extra.update(
            done=len(report.deleted) + len(report.gone), refused=tuple(report.refused), failed=len(report.failed),
            recycled=report.recycled,
        )
    elif request.action == library_model.DISMISS:
        try:
            duplicates.dismiss(
                catalog, sink, kind=request.kind, file_ids=request.ids, how=request.how, who=remove.whoami()
            )
            extra.update(done=1)
        except ValueError as exc:
            status = RunStatus.INCOMPLETE
            extra.update(refused=tuple((file_id, str(exc)) for file_id in request.ids[:1]))
    else:
        raise cli.ConfigError(f"unknown removed action {request.action!r}")
    return _removed_result(config, catalog, **extra), status


def _videos_state(config, catalog, request) -> library_model.VideosResult:
    """What using `request.root` as the videos folder would move, and the videos Home still has to mention."""
    from photoflow import videos

    root = Path(request.root) if request.root else None
    asked = replace(config, videos_root=root, live_clips_with_photo=bool(request.clips_with_photo))
    previous = Path(request.previous_root) if request.previous_root else getattr(config, "videos_root", None)
    plan = videos.plan_moves(asked, catalog, previous_root=previous if previous != root else None)
    found = []
    for file_id in catalog.found_video_ids():
        copy = catalog.copy_by_id(file_id)
        if copy is not None:
            found.append((file_id, Path(copy.path).name))
    return library_model.VideosResult(
        root=str(root) if root is not None else None,
        to_videos=plan.to_videos, to_photos=plan.to_photos, bytes=plan.bytes, free=plan.free,
        available=plan.available, fits=plan.fits, clips_staying=plan.clips_staying, in_place=plan.in_place,
        found=tuple(found),
    )


def _layout_facts(config, catalog) -> dict:
    """What every layout answer carries: the reorganize still owed and the earlier layouts."""
    from photoflow import reorganize

    owed = catalog.open_layout_change()
    return dict(
        owed=owed is not None,
        owed_moved=owed.moved if owed is not None else 0,
        owed_from=(owed.prev_folder_layout, owed.prev_name_format) if owed is not None else ("", ""),
        earlier=tuple((e.folder_layout, e.name_format, e.until) for e in reorganize.earlier_layouts(config, catalog)),
    )


def _short_samples(config, samples) -> tuple[tuple[str, str], ...]:
    """Up to two before and after pairs, as paths under the photos or videos folder."""
    roots = [Path(r) for r in (config.library_root, getattr(config, "videos_root", None)) if r is not None]

    def short(path) -> str:
        for root in roots:
            with contextlib.suppress(ValueError):
                return str(Path(path).relative_to(root))
        return str(path)

    return tuple((short(before), short(after)) for before, after in list(samples)[:2])


def _layout_state(config, catalog, request) -> library_model.LayoutResult:
    """What applying `request`'s layout and name format would move. Reads only; nothing is saved or moved."""
    from photoflow import reorganize

    layout = request.folder_layout or config.folder_layout
    names = request.name_format or config.name_format
    facts = _layout_facts(config, catalog)
    if request.folder_layout is None and request.name_format is None:
        return library_model.LayoutResult(folder_layout=layout, name_format=names, **facts)
    plan = reorganize.plan_moves(config, catalog, folder_layout=layout, name_format=names)
    return library_model.LayoutResult(
        folder_layout=layout, name_format=names, planned=True, photos=plan.photos, videos=plan.videos,
        in_place=plan.in_place, available=plan.available, samples=_short_samples(config, plan.samples()), **facts,
    )


def _layout_action(config, catalog, sink, stream):
    """Reorganize the library to follow the saved settings: the folder scan first, then the moves."""
    from photoflow import reorganize
    from photoflow.library_scan import run_library_scan

    run_library_scan(config, sink=sink, catalog=catalog, stream=None)
    reorganize.note_config(config, catalog, sink, via="gui")
    report = reorganize.reorganize(config, catalog=catalog, sink=sink, stream=stream, via="gui")
    return (
        library_model.LayoutResult(
            action=library_model.APPLY, folder_layout=config.folder_layout, name_format=config.name_format,
            moved=report.moved, failed=report.failed, stopped=report.stopped,
            folders_left=tuple(report.folders_left), message=report.message, **_layout_facts(config, catalog),
        ),
        report.status,
    )


def _videos_action(config, catalog, sink, request, stream):
    from photoflow import videos

    status = RunStatus.OK
    moved = failed = skipped = 0
    message = ""
    if request.action == library_model.MOVE:
        report = videos.move_videos(
            config, catalog=catalog, sink=sink, stream=stream, via="gui",
            previous_root=Path(request.previous_root) if request.previous_root else None,
        )
        status, moved, failed, skipped, message = report.status, report.moved, report.failed, report.skipped, report.message
    elif request.action == library_model.PUT_BACK:
        report = videos.put_back(config, request.ids, catalog=catalog, sink=sink, stream=stream)
        status, moved, failed, skipped, message = report.status, report.moved, report.failed, report.skipped, report.message
    elif request.action == library_model.SEEN:
        catalog.acknowledge_found_videos(request.ids or None)
    else:
        raise cli.ConfigError(f"unknown videos action {request.action!r}")
    root = getattr(config, "videos_root", None)
    return (
        library_model.VideosResult(
            action=request.action, root=str(root) if root is not None else None,
            moved=moved, failed=failed, skipped=skipped, message=message,
        ),
        status,
    )


def _needs_to_write(outcome: object) -> bool:
    """Did a read on the read-only connection fail only because it tried to write?"""
    if not isinstance(outcome, sqlite3.OperationalError):
        return False
    return getattr(outcome, "sqlite_errorcode", None) == sqlite3.SQLITE_READONLY or "readonly" in str(outcome).lower()


@dataclass(frozen=True)
class OrganizeOutcome:
    """What the narrow organize pass after a download came to: the steps that failed and the last thing to say."""

    failed_steps: tuple[str, ...] = ()
    exit_code: ExitCode = ExitCode.OK
    message: str = ""

    def last_line(self) -> str:
        return self.message


def organize_staged(config, *, account_name: str, sink, catalog, coverage, stream):
    """Date and place what one account already has in the waiting folder.

    Just the steps that land files in their folders, with the same safety
    rules as the nightly check (copy, check, then delete). It writes no sync
    row, rotates no log and raises no toast, so it never moves the
    since-last-sync anchor. None when the account is not in the config.
    The book years are no longer rebuilt here the documented contract: the
    background preparation does it the moment this job ends.
    """
    from photoflow.dates import run_dates
    from photoflow.place import run_place

    if not any(account.name == account_name for account in config.accounts):
        return None
    failed: list[str] = []
    code = ExitCode.OK
    message = ""

    def note(label: str, report) -> bool:
        nonlocal code, message
        step_code = ExitCode(int(getattr(report, "exit_code", ExitCode.OK)))
        if step_code is ExitCode.OK:
            return True
        failed.append(label)
        code = step_code
        message = f"{label} did not finish: {getattr(report, 'message', '') or step_code.name}"
        return False

    if note(f"dates {account_name}", run_dates(config, account_name=account_name, sink=sink, catalog=catalog, stream=stream)):
        note(
            f"place {account_name}",
            run_place(config, account_name=account_name, sink=sink, catalog=catalog, stream=stream, dry_run=False),
        )
    return OrganizeOutcome(failed_steps=tuple(failed), exit_code=code, message=message)


def config_path_default() -> Path:
    'The config the GUI reads when the user has not said otherwise.'
    return default_config_path()
