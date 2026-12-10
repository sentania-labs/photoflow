'The Phase 1a command line.'

from __future__ import annotations

from photoflow.stop import stop_requested

import argparse
import getpass
import logging
import os
import posixpath
import re
import sys
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pathlib import Path, PureWindowsPath
from typing import Any, TextIO

from photoflow import __version__
from photoflow.albums import (
    AlbumError,
    BookYearReport,
    create_album,
    delete_album,
    list_albums,
    parse_book_year_start,
    rebuild_book_years,
    rename_album,
)
from photoflow.catalog import (
    LIBRARY_SOURCE,
    RUN_COMPLETE,
    RUN_KIND_SYNC,
    RUN_TRIGGER_SCHEDULED,
    SYNC_ACCOUNT,
    RUN_FAILED,
    RUN_INCOMPLETE,
    RUN_NEEDS_SIGN_IN,
    Catalog,
    InventoryRow,
)
from photoflow.coverage import CoverageGuardError, CoverageRecord
from photoflow.dates import DatesReport, run_dates
from photoflow.exit_codes import ExitCode, RunStatus, exit_code_for
from photoflow.listing_positions import PositionRecorder
from photoflow.export import (
    DEFAULT_EXPORT_DIR,
    ExportError,
    ExportOptions,
    ExportRefused,
    ExportReport,
    ExportSelection,
    export_root_for,
    list_history,
    plan_export,
    print_plan,
    run_export,
    set_excluded,
)
from photoflow.failure_site import (
    FailureSite,
    failure_site,
    reset_failure_site,
    restore_failure_site,
    set_failure_site,
)
from photoflow.cloud_coverage import (
    DEFAULT_MAX_AGE_DAYS,
    HashRunReport,
    coverage_report,
    format_report,
    run_hash_walk,
)
from photoflow.icloud.adapter import (
    AccountRef,
    AssetSource,
    ICloudAdapter,
    VendoredDependencyMissing,
)
from photoflow.icloud.ports import AuditSink, HashIndex
from photoflow.icloud.reasons import SIGN_IN_REASONS, Reason, exception_family, message_for
from photoflow.icloud.records import AssetObservation
from photoflow.local import (
    LocalReport,
    LocalSourceRef,
    list_duplicates,
    list_local_only,
    run_import_local,
)
from photoflow.metadata import DEFAULT_TOLERANCE
from photoflow.audit import DEFAULT_KEEP as DEFAULT_LOG_KEEP
from photoflow.audit import DEFAULT_LEVEL as DEFAULT_LOG_LEVEL
from photoflow.audit import DEFAULT_MAX_MB as DEFAULT_LOG_MAX_MB
from photoflow.audit import LEVELS as LOG_LEVELS
from photoflow.naming import (
    DEFAULT_FOLDER_LAYOUT,
    DEFAULT_NAME_FORMAT,
    FolderLayoutError,
    NameFormatError,
    validate_folder_layout,
    validate_name_format,
)
from photoflow.period import SCHEDULED_DEFAULT, Period, PeriodSpecError, resolve_period
from photoflow.place import PlaceReport, run_place
from photoflow.providers import (
    CAPABILITIES,
    PAYLOAD_KINDS,
    PROVIDER_TYPES,
    TASKS,
    AiConfig,
    CredentialStore,
    ProfileSpec,
    ProviderError,
    add_profile,
    authorization_wording,
    build_ai_status,
    choose_profile,
    credential_store,
    format_ai_status,
    format_authorizations,
    grant_authorization,
    profile_locality,
    remove_profile,
    revoke_authorization,
    saved_ai_config,
    validate as validate_profile,
)
from photoflow.browser import BrowserFilter, build_browser, flatten_cells
from photoflow.batch import (
    ACTION_ACCEPT,
    ACTION_ALBUM_ADD,
    ACTION_ALBUM_REMOVE,
    ACTION_CONSOLIDATE,
    ACTION_CORRECT,
    ACTION_KIND,
    ACTION_SET,
    ACTION_UNDO,
    BatchError,
    BatchReport,
    BatchRequest,
    file_ids_for_filter,
    open_undo_run,
    parse_filter,
    pin_undo,
    run_batch,
    validate_request,
)
from photoflow.consolidate import VIA_CLI, ConsolidateError, consolidate_group, list_consolidations, undo_consolidation
from photoflow.correct import correct_date, undo_correction
from photoflow.classify import ClassifyError, ClassifyReport, parse_screen, run_classify, set_owner_kind
from photoflow.review import ReviewError, accept_candidate, list_review, set_date
from photoflow.runtime import (
    default_config_path,
    describe_config_path,
    is_frozen,
    stdin_is_interactive,
)
from photoflow.compare import (
    COMPARE_TASKS,
    CompareError,
    CompareSettings,
    ComparisonReport,
    accept_result,
    decline_result,
    forget_comparisons,
    format_comparison,
    format_runs,
    run_comparison,
    target_labels,
)
from photoflow.search import SearchResult, format_results
from photoflow.semantic import IndexReport, forget_index, run_index
from photoflow.suggest import (
    SuggestConfig,
    SuggestError,
    SuggestReport,
    accept_suggestion,
    decline_suggestion,
    forget_suggestions,
    format_suggestions,
    refresh_suggestions,
    run_suggest,
)
from photoflow.schedule import (
    CommandResult,
    ScheduleError,
    build_definition,
    install_task,
    next_run_time,
    remove_task,
    show_task,
)
from photoflow.status import (
    account_status,
    format_status,
    format_sync,
    local_source_status,
    sync_status,
)
from photoflow.sync import SyncReport, run_sync
from photoflow.thumbnails import THUMBNAILS_DIR, ThumbnailsReport, run_thumbnails
from photoflow.faces import (
    MODELS as FACE_MODELS,
    DEFAULT_LOOSE_DISTANCE,
    DEFAULT_MIN_FACE_SIZE,
    DEFAULT_MIN_SCORE,
    DEFAULT_TWIN_DISTANCE,
    REMOVED_KEPT_DAYS,
    FacesConfig,
    FacesError,
    FacesReport,
    answer_face,
    bring_back,
    dismiss_face,
    download_models,
    ensure_local_profile,
    erase_removed,
    faces_config_for,
    format_dismissed,
    format_people,
    format_removed,
    format_who,
    merge_people,
    models_status,
    name_face,
    remove_face_data,
    rename_person,
    resolve_person,
    restore_removed,
    run_faces,
    take_out_face,
    undo_last,
    unit_of,
    unname_person,
)
from photoflow.variants import DEFAULT_MAX_DISTANCE, MAX_DISTANCE_LIMIT, VariantsReport, run_variants
from photoflow.verify import VerifyReport, run_verify

__all__ = [
    "main",
    "run_faces_command",
    "run_people_command",
    "run_download",
    "run_dates_command",
    "run_duplicates_command",
    "run_variants_command",
    "run_classify_command",
    "run_ai_command",
    "build_credentials",
    "run_import_local_command",
    "run_local_only_command",
    "run_coverage_command",
    "run_place_command",
    "run_review_command",
    "run_schedule_command",
    "run_status",
    "run_sync_command",
    "run_verify_command",
    "UNATTENDED_SUBCOMMANDS",
    "load_config",
    "staging_name",
    "build_coverage",
    "SourceRef",
    "OUTPUT_FILE_NAME",
    "OutputCopy",
]


class ConfigError(Exception):
    """Anything that makes the run impossible before it starts. Exit 1."""


#: Where the packaged exe leaves a copy of what a command printed, inside
#: `paths.audit_log_dir`, replaced on every run. `PhotoFlow.exe` has no
#: console (`photoflow.spec`, `console=False`), so `status`, `schedule
#: show` and `sync --dry-run` would otherwise print into nothing; the
#: delegate's summary file says how a command ended, not what it said.
#: Every frozen run writes the copy; `--output PATH` names the file
#: explicitly on any build.
OUTPUT_FILE_NAME = "photoflow-last-output.txt"


class OutputCopy:
    """The command's stream, with an optional copy of every line written to a file.

    Wraps the stream `main` was given. `attach` opens the copy (replacing
    any earlier one) and from then on every write lands in both; the copy
    is flushed on each write so a run that dies still leaves what it said.
    A copy that cannot be opened is reported on the stream and the command
    goes on without it: the output file is a convenience for the windowed
    build, not a precondition of the run.
    """

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream
        self._copy: TextIO | None = None
        self.path: Path | None = None

    def attach(self, path: Path) -> None:
        self.detach()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._copy = open(path, "w", encoding="utf-8")
        except OSError as exc:
            print(f"photoflow: could not write the output copy {path}: {exc}", file=self._stream)
            self._copy = None
            return
        self.path = path

    def detach(self) -> None:
        if self._copy is not None:
            try:
                self._copy.close()
            except OSError:
                pass
        self._copy = None

    def write(self, text: str) -> int:
        self._stream.write(text)
        if self._copy is not None:
            try:
                self._copy.write(text)
                self._copy.flush()
            except OSError:
                self._copy = None
        return len(text)

    def flush(self) -> None:
        self._stream.flush()
        if self._copy is not None:
            try:
                self._copy.flush()
            except OSError:
                self._copy = None

    def isatty(self) -> bool:
        isatty = getattr(self._stream, "isatty", None)
        try:
            return bool(isatty()) if callable(isatty) else False
        except (AttributeError, ValueError, OSError):
            return False


#: Subcommands that run with nobody watching. The windowed exe's delegate
#: puts a modal dialog up when a delegated command exits non-zero, which is
#: right for a command a person just typed and wrong for one Task Scheduler
#: started at two in the morning: the dialog would hold the task open until
#: someone clicked it. For these the delegate writes its summary file and
#: shows nothing; `sync` raises its own non-blocking toast instead.
UNATTENDED_SUBCOMMANDS: frozenset[str] = frozenset({"sync"})


# ----------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class PeriodConfig:
    timezone: str
    book_year_start_month: int
    book_year_start_day: int
    default: str


@dataclass(frozen=True)
class DatesConfig:
    """`[dates]`: how the metadata reader judges agreement.

    `tolerance` is how far apart two trustworthy date sources may be and
    still count as agreeing (`photoflow.metadata.decide_date`). The config
    key is `tolerance_seconds`; the default is `metadata.DEFAULT_TOLERANCE`.
    """

    tolerance: timedelta = DEFAULT_TOLERANCE


@dataclass(frozen=True)
class VariantsConfig:
    """`[variants]`: how close two perceptual hashes must be to call two files one picture.

    `max_distance` is the Hamming distance in bits (of 64) within which
    `photoflow variants` groups two files whose dates agree (roadmap slice
    11, `photoflow.variants`). The config key is `max_distance`; the
    default is `variants.DEFAULT_MAX_DISTANCE`.
    """

    max_distance: int = DEFAULT_MAX_DISTANCE


@dataclass(frozen=True)
class ClassifyConfig:
    """`[classify]`: the device screens `photoflow classify` knows beyond its built-in table.

    `device_screens` are `(width, height)` pairs from the config's
    `device_screens = ["1170x2532", ...]` list (roadmap slice 13,
    `photoflow.classify.DEVICE_SCREENS` is the built-in table they extend).
    Empty by default; the whole table may be omitted.
    """

    device_screens: tuple[tuple[int, int], ...] = ()


#: What a source is, for the passes that treat the two kinds alike.
SOURCE_ICLOUD = "icloud"
SOURCE_LOCAL = "local"
#: The reserved library source (`photoflow.library_scan`): photos found in
#: the library folder itself. Never configured; `Config.source` answers it.
SOURCE_LIBRARY = "library"


@dataclass(frozen=True)
class SourceRef:
    """One configured source of either kind, as `dates`, `place`, `verify`,
    `review` and `status` see it: a name that keys the catalog, and the kind.

    Those passes read `name` only. The iCloud-specific fields stay on
    `AccountRef` and the folder on `LocalSourceRef`; `Config.account` and
    `Config.local_source` return those for the commands that need them.
    """

    name: str
    kind: str


@dataclass(frozen=True)
class Config:
    @property
    def book_year_start(self) -> tuple[int, int]:
        """Shared boundary for imports, albums and exports."""
        return self.period.book_year_start_month, self.period.book_year_start_day

    accounts: tuple[AccountRef, ...]
    period: PeriodConfig
    staging_root: Path
    catalog_path: Path
    audit_log_dir: Path
    dates: DatesConfig = field(default_factory=DatesConfig)
    #: Where `photoflow place` builds the managed library
    #: (`<library_root>/<YYYY>/<MM>/<name>`). `[paths] library_root`; the
    #: default is a `library` folder beside `staging_root`.
    library_root: Path = field(default_factory=lambda: Path("library"))
    #: Local folder sources (`[[local_sources]]`, slice 6). Their names share
    #: one namespace with the accounts because both key `files.account`.
    local_sources: tuple[LocalSourceRef, ...] = ()
    #: Where the thumbnail cache lives (slice 9): `[paths] thumbnails_root`.
    #: None means the documented default, a `Thumbnails` folder beside the
    #: catalog file (`photoflow.thumbnails.thumbnails_root_for`).
    thumbnails_root: Path | None = None
    #: `[variants]` (slice 11): the Hamming distance within which two
    #: perceptual hashes are one picture. Optional; the default is 6 bits.
    variants: VariantsConfig = field(default_factory=VariantsConfig)
    #: `[classify]` (slice 13): device screens added to the built-in table.
    #: Optional; the default adds none.
    classify: ClassifyConfig = field(default_factory=ClassifyConfig)
    #: `[faces]` (slice 18): the two matching distances and the detector's floors.
    #: Optional; every value has a documented default.
    faces: FacesConfig = field(default_factory=FacesConfig)
    #: `[ai]` (slice 17): off by default, the preferred profile per task
    #: (`[ai.tasks]`), and where the encrypted credential file goes when
    #: no OS keyring is available. Never a key.
    ai: AiConfig = field(default_factory=AiConfig)
    ai_credentials_file: Path | None = None
    #: `[suggest]` (slice 20): how event candidates are cut from the
    #: timeline. Optional; the defaults are 4 hours, 25 km, 3 files.
    suggest: SuggestConfig = field(default_factory=SuggestConfig)
    #: Where `photoflow export run` writes (slice 22): `[paths] export_root`.
    #: None means the documented default, a `Shutterfly export` folder
    #: beside `staging_root` (`photoflow.export.export_root_for`).
    export_root: Path | None = None
    #: `[coverage] max_age_days` (slice 24): how old a complete walk of an
    #: account may be and still support "verified not in iCloud".
    coverage_max_age_days: int = DEFAULT_MAX_AGE_DAYS
    check_for_updates: bool = True
    download_workers: int = 2
    #: `[library] name_format` (`photoflow.naming`): the template for the
    #: name of a file placed from now on. The default is `{stem}-{id}`.
    name_format: str = DEFAULT_NAME_FORMAT
    #: `[library] folder_layout` (`photoflow.naming`): the folders a file is
    #: filed under inside the photos and the videos folder. The default is
    #: `{year}/{month}`. Changing it, or `name_format`, is applied to the
    #: files already there by `photoflow.reorganize`.
    folder_layout: str = DEFAULT_FOLDER_LAYOUT
    #: `[paths] videos_root` (`photoflow.videos`): where video files are filed,
    #: `<videos_root>/<YYYY>/<MM>/<name>`. None (the default) files them with
    #: the photos under `library_root`.
    videos_root: Path | None = None
    #: `[library] live_clips_with_photo`: a Live Photo's video half stays
    #: beside its still (the default) when a videos folder is set. False
    #: sends the half to the videos folder like any other video.
    live_clips_with_photo: bool = True
    #: `[logging] level`: `normal` leaves out the per-item audit lines that
    #: only say nothing happened, `detailed` writes every line.
    audit_log_level: str = DEFAULT_LOG_LEVEL
    #: `[logging] max_mb` and `keep`: the audit log is rotated when it passes
    #: this many megabytes, and this many older files are kept beside it.
    audit_log_max_mb: int = DEFAULT_LOG_MAX_MB
    audit_log_keep: int = DEFAULT_LOG_KEEP

    def account(self, name: str) -> AccountRef:
        for account in self.accounts:
            if account.name == name:
                return account
        known = ", ".join(sorted(a.name for a in self.accounts)) or "<none configured>"
        raise ConfigError(f"no account named {name!r} in the config. Configured: {known}")

    def local_source(self, name: str) -> LocalSourceRef:
        for source in self.local_sources:
            if source.name == name:
                return source
        known = ", ".join(sorted(s.name for s in self.local_sources)) or "<none configured>"
        raise ConfigError(f"no local source named {name!r} in the config. Configured: {known}")

    def source(self, name: str) -> SourceRef:
        """An account or a local source by name, for the passes that take either."""
        for account in self.accounts:
            if account.name == name:
                return SourceRef(name=account.name, kind=SOURCE_ICLOUD)
        for source in self.local_sources:
            if source.name == name:
                return SourceRef(name=source.name, kind=SOURCE_LOCAL)
        if name == LIBRARY_SOURCE:
            return SourceRef(name=LIBRARY_SOURCE, kind=SOURCE_LIBRARY)
        known = ", ".join(self.source_names()) or "<none configured>"
        raise ConfigError(f"no account or local source named {name!r} in the config. Configured: {known}")

    def source_names(self) -> list[str]:
        """Every source name in config order: accounts first, then local sources."""
        return [a.name for a in self.accounts] + [s.name for s in self.local_sources]

    def account_names(self) -> list[str]:
        return [a.name for a in self.accounts]

    def local_source_names(self) -> list[str]:
        return [s.name for s in self.local_sources]


def load_config(path: Path) -> Config:
    'Read the TOML config.'
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}") from exc
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError) as exc:
        raise ConfigError(f"could not read config {path}: {exc}") from exc

    paths = _table(raw, "paths")
    period = _table(raw, "period")
    dates = _dates_config(raw)
    variants = _variants_config(raw)
    classify = _classify_config(raw)
    legacy = _legacy_book_year_start(raw)
    canonical_present = "book_year_start_month" in period or "book_year_start_day" in period
    try:
        start = parse_book_year_start(f"{int(period.get('book_year_start_month', 4)):02d}-{int(period.get('book_year_start_day', 1)):02d}")
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"config [period] book_year_start_month and book_year_start_day: {exc}") from exc
    if legacy is not None:
        imports_before = start
        if not canonical_present:
            start = legacy
        if legacy != start or imports_before != start:
            logging.getLogger("photoflow.config").warning(
                "config %s: legacy [library] book_year_start=%r migrated; the book year now starts %02d-%02d for albums, imports and export",
                path, f"{legacy[0]:02d}-{legacy[1]:02d}", start[0], start[1],
            )
    ai, ai_credentials_file = _ai_config(raw)
    faces = _faces_config(raw)
    suggest = _suggest_config(raw)
    accounts_raw = raw.get("accounts", [])
    if accounts_raw is None:
        accounts_raw = []
    if not isinstance(accounts_raw, list):
        raise ConfigError("accounts must be a list of tables")

    accounts: list[AccountRef] = []
    seen: dict[str, str] = {}
    for entry in accounts_raw:
        if not isinstance(entry, Mapping):
            raise ConfigError("each [[accounts]] entry must be a table")
        name = _require_str(entry, "name", "accounts")
        if not name.strip("."):
            raise ConfigError(f"account name {name!r} must not be only dots (it names a folder)")
        if name.casefold() == LIBRARY_SOURCE:
            raise ConfigError(f"account name {name!r} is reserved for the library folder itself")
        if name in seen.values():
            raise ConfigError(f"duplicate account name {name!r}")
        if name.casefold() in seen:
            raise ConfigError(_case_clash("account", name, seen[name.casefold()]))
        seen[name.casefold()] = name
        accounts.append(
            AccountRef(
                name=name,
                apple_id=_require_str(entry, "apple_id", f"accounts.{name}"),
                session_dir=_as_path(_require_str(entry, "session_dir", f"accounts.{name}")),
            )
        )

    staging_root = _as_path(_require_str(paths, "staging_root", "paths"))
    library_root = _library_root(paths, staging_root)
    catalog_path = _as_path(_require_str(paths, "catalog", "paths"))
    ai = saved_ai_config(ai, catalog_path)
    audit_log_dir = _as_path(_require_str(paths, "audit_log_dir", "paths"))
    thumbnails_root = _thumbnails_root(paths, staging_root, library_root, catalog_path)
    export_root = _export_root(paths, staging_root, library_root)
    videos_root = _videos_root(
        paths, staging_root=staging_root, library_root=library_root, catalog_path=catalog_path,
        thumbnails_root=thumbnails_root, export_root=export_root,
    )
    local_sources = _local_sources(
        raw,
        seen,
        staging_root=staging_root,
        library_root=library_root,
        catalog_path=catalog_path,
        audit_log_dir=audit_log_dir,
        videos_root=videos_root,
    )
    return Config(
        accounts=tuple(accounts),
        period=PeriodConfig(
            timezone=_require_str(period, "timezone", "period"),
            book_year_start_month=start[0],
            book_year_start_day=start[1],
            default=_scheduled_default(period.get("default", SCHEDULED_DEFAULT)),
        ),
        staging_root=staging_root,
        catalog_path=catalog_path,
        audit_log_dir=audit_log_dir,
        dates=dates,
        library_root=library_root,
        local_sources=local_sources,
        thumbnails_root=thumbnails_root,
        variants=variants,
        classify=classify,
        faces=faces,
        ai=ai,
        ai_credentials_file=ai_credentials_file,
        suggest=suggest,
        export_root=export_root,
        coverage_max_age_days=_coverage_max_age_days(raw),
        check_for_updates=_check_for_updates(raw),
        download_workers=_download_workers(raw),
        name_format=_name_format(raw),
        folder_layout=_folder_layout(raw),
        videos_root=videos_root,
        live_clips_with_photo=_live_clips_with_photo(raw),
        **_logging_config(raw),
    )


def _name_format(raw: Mapping[str, Any]) -> str:
    table = raw.get("library", {})
    if not isinstance(table, Mapping):
        raise ConfigError("config [library] must be a table")
    value = table.get("name_format", DEFAULT_NAME_FORMAT)
    if not isinstance(value, str):
        raise ConfigError("config [library] name_format must be a string")
    try:
        return validate_name_format(value)
    except NameFormatError as exc:
        raise ConfigError(f"config [library] name_format: {exc}") from exc


def _folder_layout(raw: Mapping[str, Any]) -> str:
    table = raw.get("library", {})
    if not isinstance(table, Mapping):
        raise ConfigError("config [library] must be a table")
    value = table.get("folder_layout", DEFAULT_FOLDER_LAYOUT)
    if not isinstance(value, str):
        raise ConfigError("config [library] folder_layout must be a string")
    try:
        return validate_folder_layout(value)
    except FolderLayoutError as exc:
        raise ConfigError(f"config [library] folder_layout: {exc}") from exc


def _live_clips_with_photo(raw: Mapping[str, Any]) -> bool:
    """`[library] live_clips_with_photo`: true (the default) keeps a Live Photo's video half beside its still."""
    table = raw.get("library", {})
    if not isinstance(table, Mapping):
        raise ConfigError("config [library] must be a table")
    value = table.get("live_clips_with_photo", True)
    if not isinstance(value, bool):
        raise ConfigError("config [library] live_clips_with_photo must be true or false")
    return value


def _videos_root(
    paths: Mapping[str, Any],
    *,
    staging_root: Path,
    library_root: Path,
    catalog_path: Path,
    thumbnails_root: Path | None,
    export_root: Path | None,
) -> Path | None:
    """`[paths] videos_root`, or None: videos are filed with the photos.

    The videos folder is a second library tree, so it keeps the library's
    distance from everything else: it may not be the library, staging, the
    thumbnail cache or the export folder, nor inside or around any of them.
    Inside the library the folder scan would read every video as a file the
    owner copied in; around it, the photos would sit inside the videos tree.
    """
    raw = paths.get("videos_root")
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError("[paths] videos_root must be a non-empty path when given")
    root = _as_path(raw.strip())
    others: list[tuple[Path, str]] = [(library_root, "library_root"), (staging_root, "staging_root")]
    others.append((thumbnails_root if thumbnails_root is not None else catalog_path.parent / THUMBNAILS_DIR, "the thumbnails folder"))
    others.append((export_root if export_root is not None else staging_root.parent / DEFAULT_EXPORT_DIR, "the export folder"))
    for other, label in others:
        if _nested(root, other):
            raise ConfigError(
                f"[paths] videos_root ({root.as_posix()}) and {label} ({other.as_posix()}) "
                "must be separate folders, neither inside the other"
            )
    return root


def _download_workers(raw: Mapping[str, Any]) -> int:
    table = raw.get("download", {})
    if not isinstance(table, Mapping):
        raise ConfigError("config [download] must be a table")
    value = table.get("workers", 2)
    if type(value) is not int or not 1 <= value <= 4:
        raise ConfigError("config [download] workers must be an integer from 1 to 4")
    return value


def _logging_config(raw: Mapping[str, Any]) -> dict[str, Any]:
    """The optional `[logging]` table: how much the audit log says, and how large it may grow."""
    table = raw.get("logging", {})
    if not isinstance(table, Mapping):
        raise ConfigError("config [logging] must be a table")
    level = table.get("level", DEFAULT_LOG_LEVEL)
    if level not in LOG_LEVELS:
        raise ConfigError(f"config [logging] level must be one of: {', '.join(LOG_LEVELS)}")
    max_mb = table.get("max_mb", DEFAULT_LOG_MAX_MB)
    if type(max_mb) is not int or not 1 <= max_mb <= 4096:
        raise ConfigError("config [logging] max_mb must be a whole number of megabytes from 1 to 4096")
    keep = table.get("keep", DEFAULT_LOG_KEEP)
    if type(keep) is not int or not 1 <= keep <= 100:
        raise ConfigError("config [logging] keep must be a whole number of older files from 1 to 100")
    return {"audit_log_level": level, "audit_log_max_mb": max_mb, "audit_log_keep": keep}


def _check_for_updates(raw: Mapping[str, Any]) -> bool:
    table = raw.get("app", {})
    if not isinstance(table, Mapping):
        raise ConfigError("config [app] must be a table")
    value = table.get("check_for_updates", True)
    if not isinstance(value, bool):
        raise ConfigError("config [app] check_for_updates must be a boolean")
    return value


def _coverage_max_age_days(raw: Mapping[str, Any]) -> int:
    """The optional `[coverage]` table (slice 24). Absent means 30 days."""
    table = raw.get("coverage")
    if table is None:
        return DEFAULT_MAX_AGE_DAYS
    if not isinstance(table, Mapping):
        raise ConfigError("[coverage] must be a table")
    value = table.get("max_age_days", DEFAULT_MAX_AGE_DAYS)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ConfigError("[coverage] max_age_days must be a whole number of days, 1 or more")
    return value


def _suggest_config(raw: Mapping[str, Any]) -> SuggestConfig:
    """The optional `[suggest]` table (slice 20). Absent means 4 hours, 25 km and 3 files."""
    table = raw.get("suggest")
    if table is None:
        return SuggestConfig()
    if not isinstance(table, Mapping):
        raise ConfigError("config [suggest] must be a table")
    for key in table:
        if key not in ("event_gap_hours", "event_distance_km", "min_event_files"):
            raise ConfigError(f"config [suggest] has no key {key!r}; the keys are event_gap_hours, event_distance_km, min_event_files")
    defaults = SuggestConfig()
    gap = table.get("event_gap_hours", defaults.event_gap_hours)
    distance = table.get("event_distance_km", defaults.event_distance_km)
    minimum = table.get("min_event_files", defaults.min_event_files)
    if isinstance(gap, bool) or not isinstance(gap, (int, float)) or gap <= 0:
        raise ConfigError("config [suggest] event_gap_hours must be a number of hours greater than 0")
    if isinstance(distance, bool) or not isinstance(distance, (int, float)) or distance <= 0:
        raise ConfigError("config [suggest] event_distance_km must be a number of kilometres greater than 0")
    if isinstance(minimum, bool) or not isinstance(minimum, int) or minimum < 1:
        raise ConfigError("config [suggest] min_event_files must be a whole number, 1 or more")
    return SuggestConfig(event_gap_hours=float(gap), event_distance_km=float(distance), min_event_files=int(minimum))


def _case_clash(kind: str, name: str, other: str) -> str:
    return (
        f"{kind} name {name!r} and {other!r} differ only in capital letters; "
        "they would share one folder on Windows, so give each a different name"
    )


def _local_sources(
    raw: Mapping[str, Any],
    taken: dict[str, str],
    *,
    staging_root: Path,
    library_root: Path,
    catalog_path: Path,
    audit_log_dir: Path,
    videos_root: Path | None = None,
) -> tuple[LocalSourceRef, ...]:
    """The optional `[[local_sources]]` tables. Absent means none.

    A name shares the namespace of the accounts (both key `files.account`
    in the catalog), so a clash is refused. The folder may not be the
    staging root or the library, nor inside or around either: the import
    would hash its own staged copies, or `verify` would report the source
    as unrecorded files.
    """
    entries = raw.get("local_sources")
    if entries is None:
        return ()
    if not isinstance(entries, list):
        raise ConfigError("config [[local_sources]] must be an array of tables")
    sources: list[LocalSourceRef] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise ConfigError("each [[local_sources]] entry must be a table")
        name = _require_str(entry, "name", "local_sources")
        if name.casefold() == LIBRARY_SOURCE:
            raise ConfigError(f"local source name {name!r} is reserved for the library folder itself")
        if name in taken.values():
            raise ConfigError(
                f"local source name {name!r} is already used by an account or another local source"
            )
        if name.casefold() in taken:
            raise ConfigError(_case_clash("local source", name, taken[name.casefold()]))
        if _UNSAFE.search(name) or not name.strip("."):
            raise ConfigError(
                f"local source name {name!r} may only use letters, digits, '.', '_' and '-' "
                "(it names a staging folder)"
            )
        taken[name.casefold()] = name
        folder = _as_path(_require_str(entry, "path", f"local_sources.{name}"))
        separate = [(staging_root, "staging_root"), (library_root, "library_root")]
        if videos_root is not None:
            separate.append((videos_root, "videos_root"))
        for other, label in separate:
            if _nested(folder, other):
                raise ConfigError(
                    f"[[local_sources]] {name!r} path ({folder.as_posix()}) and [paths] {label} "
                    f"({other.as_posix()}) must be separate folders, neither inside the other"
                )
        for inside, label in ((catalog_path, "catalog"), (audit_log_dir, "audit_log_dir")):
            if _within(inside, folder):
                raise ConfigError(
                    f"[paths] {label} ({inside.as_posix()}) is inside [[local_sources]] {name!r} "
                    f"path ({folder.as_posix()}); the source folder is read only"
                )
        sources.append(LocalSourceRef(name=name, path=folder))
    return tuple(sources)


def _nested(one: Path, other: Path) -> bool:
    'Whether one path is the other, or inside it, by where they really are.'
    a = _real_form(one).rstrip("/") + "/"
    b = _real_form(other).rstrip("/") + "/"
    return a == b or a.startswith(b) or b.startswith(a)


def _within(inside: Path, folder: Path) -> bool:
    """Whether `inside` is `folder` or under it, by where they really are. One direction only."""
    a = _real_form(inside).rstrip("/") + "/"
    b = _real_form(folder).rstrip("/") + "/"
    return a == b or a.startswith(b)


def _real_form(path: Path) -> str:
    """One path's actual location as a case-folded POSIX string.

    On a POSIX host a Windows drive or UNC path (kept in POSIX form by
    `_as_path`) cannot be resolved, so it is normalized lexically: `..` and
    `.` components collapse, nothing else changes. Every other path, and
    every path on Windows itself, is resolved against the filesystem: made
    absolute, `..` collapsed, and the symlinks and junctions in whatever
    part of it exists followed, so two spellings of one folder compare
    equal before anything is written under either.
    """
    text = path.as_posix()
    if os.name != "nt" and (re.match(r"^[A-Za-z]:/", text) or text.startswith("//")):
        return posixpath.normpath(text).casefold()
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        resolved = Path(os.path.abspath(posixpath.normpath(text)))
    return resolved.as_posix().casefold()


def _library_root(paths: Mapping[str, Any], staging_root: Path) -> Path:
    """`[paths] library_root`, or the documented default: `library` beside the staging root.

    The library may not sit inside the staging root, because `photoflow
    verify` walks the staging root for files with no catalog row and the
    placed files would all be reported; nor may the staging root sit inside
    the library, because then a staged file would already be "in" the
    library before it was placed.
    """
    raw = paths.get("library_root")
    if raw is None:
        library = staging_root.parent / "library"
    elif isinstance(raw, str) and raw.strip():
        library = _as_path(raw.strip())
    else:
        raise ConfigError("[paths] library_root must be a non-empty path when given")
    if _nested(library, staging_root):
        raise ConfigError(
            f"[paths] library_root ({library.as_posix()}) and staging_root "
            f"({staging_root.as_posix()}) must be separate folders, neither inside the other"
        )
    return library


def _thumbnails_root(
    paths: Mapping[str, Any], staging_root: Path, library_root: Path, catalog_path: Path
) -> Path | None:
    """`[paths] thumbnails_root`, or None for the documented default beside the catalog.

    The cache may not sit inside the staging root (`photoflow verify` walks
    it for files with no catalog row and would report every thumbnail) nor
    inside the library (a thumbnail is not a library file). The default is
    checked the same way: a catalog kept inside the library would put the
    cache there, and that is refused with the same words.
    """
    raw = paths.get("thumbnails_root")
    if raw is None:
        root = catalog_path.parent / THUMBNAILS_DIR
        given = None
    else:
        if not isinstance(raw, str) or not raw.strip():
            raise ConfigError("[paths] thumbnails_root must be a non-empty path when given")
        root = _as_path(raw.strip())
        given = root
    for other, label in ((staging_root, "staging_root"), (library_root, "library_root")):
        if _nested(root, other):
            where = "[paths] thumbnails_root" if given is not None else "the default thumbnails folder"
            raise ConfigError(
                f"{where} ({root.as_posix()}) and {label} "
                f"({other.as_posix()}) must be separate folders, neither inside the other"
            )
    return given


def _export_root(paths: Mapping[str, Any], staging_root: Path, library_root: Path) -> Path | None:
    """`[paths] export_root`, or None for the documented default: `Shutterfly export` beside the staging root.

    An export is a derived copy and is never written into the library or
    staging, so the root (given or default) may be neither, nor inside or
    around either. `photoflow.export.check_export_root` refuses the same
    again before a plan is made.
    """
    raw = paths.get("export_root")
    if raw is None:
        root = staging_root.parent / DEFAULT_EXPORT_DIR
        given = None
    else:
        if not isinstance(raw, str) or not raw.strip():
            raise ConfigError("[paths] export_root must be a non-empty path when given")
        root = _as_path(raw.strip())
        given = root
    for other, label in ((staging_root, "staging_root"), (library_root, "library_root")):
        if _nested(root, other):
            where = "[paths] export_root" if given is not None else "the default export folder"
            raise ConfigError(
                f"{where} ({root.as_posix()}) and {label} ({other.as_posix()}) must be separate folders, "
                "neither inside the other; an export never writes into the library or staging"
            )
    return given


def _dates_config(raw: Mapping[str, Any]) -> DatesConfig:
    """The optional `[dates]` table. Absent means the documented defaults."""
    table = raw.get("dates")
    if table is None:
        return DatesConfig()
    if not isinstance(table, Mapping):
        raise ConfigError("config [dates] must be a table")
    seconds = table.get("tolerance_seconds", int(DEFAULT_TOLERANCE.total_seconds()))
    if isinstance(seconds, bool) or not isinstance(seconds, int) or seconds < 0:
        raise ConfigError("config [dates] tolerance_seconds must be a whole number of seconds, 0 or more")
    return DatesConfig(tolerance=timedelta(seconds=seconds))


def _variants_config(raw: Mapping[str, Any]) -> VariantsConfig:
    """The optional `[variants]` table. Absent means the documented default."""
    table = raw.get("variants")
    if table is None:
        return VariantsConfig()
    if not isinstance(table, Mapping):
        raise ConfigError("config [variants] must be a table")
    distance = table.get("max_distance", DEFAULT_MAX_DISTANCE)
    if isinstance(distance, bool) or not isinstance(distance, int) or not 0 <= distance <= MAX_DISTANCE_LIMIT:
        raise ConfigError(
            f"config [variants] max_distance must be a whole number of bits from 0 to {MAX_DISTANCE_LIMIT}"
        )
    return VariantsConfig(max_distance=distance)


def _classify_config(raw: Mapping[str, Any]) -> ClassifyConfig:
    """The optional `[classify]` table. Absent means the built-in screen table alone."""
    table = raw.get("classify")
    if table is None:
        return ClassifyConfig()
    if not isinstance(table, Mapping):
        raise ConfigError("config [classify] must be a table")
    screens = table.get("device_screens", [])
    if not isinstance(screens, list) or not all(isinstance(item, str) for item in screens):
        raise ConfigError('config [classify] device_screens must be a list of "WIDTHxHEIGHT" strings')
    parsed: list[tuple[int, int]] = []
    for item in screens:
        try:
            parsed.append(parse_screen(item))
        except ValueError as exc:
            raise ConfigError(f"config [classify] device_screens: {exc}") from exc
    return ClassifyConfig(device_screens=tuple(parsed))


def _legacy_book_year_start(raw: Mapping[str, Any]) -> tuple[int, int] | None:
    """The legacy `[library] book_year_start = "MM-DD"`, read only as a migration fallback; None when absent."""
    table = raw.get("library")
    if table is None:
        return None
    if not isinstance(table, Mapping):
        raise ConfigError("config [library] must be a table")
    if "book_year_start" not in table:
        return None
    text = table["book_year_start"]
    if not isinstance(text, str):
        raise ConfigError('config [library] book_year_start must be a string, "MM-DD" (for example "04-01")')
    try:
        return parse_book_year_start(text)
    except ValueError as exc:
        raise ConfigError(f"config [library] book_year_start: {exc}") from exc


def _faces_config(raw: Mapping[str, Any]) -> FacesConfig:
    """The optional `[faces]` table (slice 18). Absent means the documented defaults."""
    table = raw.get("faces")
    if table is None:
        return FacesConfig()
    if not isinstance(table, Mapping):
        raise ConfigError("config [faces] must be a table")
    for key in table:
        if key not in ("twin_distance", "loose_distance", "min_score", "min_face_size", "threshold", "min_cluster"):
            raise ConfigError(
                f"config [faces] has no key {key!r}; the keys are twin_distance, loose_distance, min_score, min_face_size "
                "(and threshold and min_cluster, which are ignored)"
            )
    twin_distance = table.get("twin_distance", DEFAULT_TWIN_DISTANCE)
    if isinstance(twin_distance, bool) or not isinstance(twin_distance, (int, float)) or not 0.05 <= float(twin_distance) <= 0.6:
        raise ConfigError("config [faces] twin_distance must be a number from 0.05 to 0.6 (the cosine distance within which a face is just like another)")
    loose_distance = table.get("loose_distance", DEFAULT_LOOSE_DISTANCE)
    if isinstance(loose_distance, bool) or not isinstance(loose_distance, (int, float)) or not 0.1 <= float(loose_distance) <= 1.0:
        raise ConfigError("config [faces] loose_distance must be a number from 0.1 to 1.0 (the cosine distance within which a face is asked about a named person)")
    if float(loose_distance) < float(twin_distance):
        raise ConfigError("config [faces] loose_distance must not be smaller than twin_distance")
    min_score = table.get("min_score", DEFAULT_MIN_SCORE)
    if isinstance(min_score, bool) or not isinstance(min_score, (int, float)) or not 0.1 <= float(min_score) <= 1.0:
        raise ConfigError("config [faces] min_score must be a number from 0.1 to 1.0 (the detector's confidence floor)")
    min_face_size = table.get("min_face_size", DEFAULT_MIN_FACE_SIZE)
    if isinstance(min_face_size, bool) or not isinstance(min_face_size, int) or not 8 <= min_face_size <= 1280:
        raise ConfigError("config [faces] min_face_size must be a whole number of pixels from 8 to 1280")
    return FacesConfig(
        min_score=float(min_score), min_face_size=int(min_face_size),
        twin_distance=float(twin_distance), loose_distance=float(loose_distance),
    )


def _ai_config(raw: Mapping[str, Any]) -> tuple[AiConfig, Path | None]:
    """The optional `[ai]` table (slice 17). Absent means AI off, no preferences, the default credential file."""
    table = raw.get("ai")
    if table is None:
        return AiConfig(), None
    if not isinstance(table, Mapping):
        raise ConfigError("config [ai] must be a table")
    enabled = table.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError("config [ai] enabled must be true or false")
    for key in table:
        if key not in ("enabled", "tasks", "credentials_file"):
            raise ConfigError(
                f"config [ai] has no key {key!r}; profiles and keys are not config: photoflow ai add, photoflow ai set-key"
            )
    tasks_raw = table.get("tasks", {})
    if not isinstance(tasks_raw, Mapping):
        raise ConfigError("config [ai.tasks] must be a table of task = \"profile name\"")
    preferred: dict[str, str] = {}
    for task, name in tasks_raw.items():
        if task not in TASKS:
            raise ConfigError(f"config [ai.tasks] has no task {task!r}; the tasks are {', '.join(TASKS)}")
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"config [ai.tasks] {task} must be a profile name")
        preferred[task] = name.strip()
    credentials_file = table.get("credentials_file")
    if credentials_file is not None and (not isinstance(credentials_file, str) or not credentials_file.strip()):
        raise ConfigError("config [ai] credentials_file must be a path")
    return AiConfig(enabled=enabled, preferred=preferred), _as_path(credentials_file) if credentials_file else None


def _table(raw: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    value = raw.get(name)
    if not isinstance(value, Mapping):
        raise ConfigError(f"config is missing the [{name}] table")
    return value


#: The `last-month` migration is noted once per process, not on every config read.
_LAST_MONTH_MIGRATION_LOGGED = False


def _scheduled_default(value: Any) -> str:
    """`period.default` as configured, with the old default moved to the new one.

    `all` is a person's choice, never a standing default. A config that says
    `last-month` was either written by an older PhotoFlow (which wrote that
    default into every file) or left at it, and it meant a nightly check that
    stops at the end of last month. That is not "up to date", so it reads as
    `since-last-sync` with no edit to the file. Any other period is a choice
    and is kept as written.
    """
    text = str(value)
    if text.strip() == "all":
        raise ConfigError(
            "config [period] default cannot be 'all': a scheduled sync has to name a bounded period. "
            "Use Import on Home or `photoflow sync --period all` for a one-off."
        )
    if text.strip() == "last-month":
        global _LAST_MONTH_MIGRATION_LOGGED
        if not _LAST_MONTH_MIGRATION_LOGGED:
            _LAST_MONTH_MIGRATION_LOGGED = True
            logging.getLogger("photoflow.config").debug(
                "config [period] default 'last-month' now reads as %r: the nightly check covers everything since the last one, this month included",
                SCHEDULED_DEFAULT,
            )
        return SCHEDULED_DEFAULT
    return text


def _require_str(table: Mapping[str, Any], key: str, where: str) -> str:
    value = table.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"[{where}] is missing a non-empty {key!r}")
    return value.strip()


def _as_path(value: str) -> Path:
    """Accept a Windows path on any host.

    Windows is the target runtime and development runs on Linux, so a config
    written for the target machine has to load here without a POSIX host
    mangling it. A drive-letter or UNC path is kept as a PureWindowsPath's
    string form; everything else goes through pathlib normally.
    """
    if re.match(r"^[A-Za-z]:[\\/]", value) or value.startswith("\\\\"):
        return Path(PureWindowsPath(value).as_posix())
    return Path(value)


# ----------------------------------------------------------------------
# Peer slices: the audit sink and the hash index
# ----------------------------------------------------------------------

#: The audit trail's filename inside `paths.audit_log_dir`. The config key
#: names a *directory* (see `config/README.md`) and `AuditLog` opens its
#: argument as a *file*, so the join happens here and only here. Appending to
#: one stable file keeps the JSONL trail continuous across runs; `run.started`
#: and `run.finished` delimit each run within it.
AUDIT_LOG_NAME = "photoflow.jsonl"

#: The coverage record's filename inside `paths.audit_log_dir`. Named here for
#: the same reason `AUDIT_LOG_NAME` is: the join happens in one place, so a
#: caller that has to reason about the file (`diagnose`, which refuses to
#: replace photoflow's own state) is reading the same name `build_coverage`
#: writes rather than a second copy of the literal.
COVERAGE_RECORD_NAME = "coverage.json"


def _load(module_name: str, attribute: str) -> Any:
    """Fetch one named class from a peer slice, or refuse to start.

    Earlier this guessed among candidate factory names, because the slices
    were being written in parallel worktrees and the real names were not
    knowable from here. They are integrated now and the names are known, so
    the guessing is gone: this imports exactly what it means to import and
    says precisely what is missing when the install is broken.

    It deliberately does not fall back to a no-op. A Phase 1a run with no
    audit trail and no hash index would violate two invariants at once and
    would still exit 0, which is the worst available outcome.
    """
    try:
        module = __import__(module_name, fromlist=[attribute])
    except ImportError as exc:
        raise ConfigError(
            f"photoflow installation is incomplete: {module_name} is missing ({exc})"
        ) from exc
    target = getattr(module, attribute, None)
    if not callable(target):
        raise ConfigError(
            f"photoflow installation is incomplete: {module_name} does not expose "
            f"a callable {attribute!r}; cannot build the component"
        )
    return target


def _conforming(component: Any, protocol: Any, what: str) -> Any:
    """Fail closed if a built component does not satisfy its port.

    The ports are structural protocols, so nothing forces conformance at
    import time. Checking it here means a peer slice that drifts out of shape
    stops the run at startup with a name, rather than at the first `emit` in
    the middle of one.
    """
    if not isinstance(component, protocol):
        raise ConfigError(
            f"{what} does not satisfy {protocol.__name__}; cannot build the component"
        )
    return component


def build_sink(config: Config) -> AuditSink:
    # Resolve the class before creating anything on disk, so a photoflow that
    # cannot audit leaves no directories behind as evidence of a run it never
    # made.
    audit_log = _load("photoflow.audit", "AuditLog")
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    return _conforming(
        audit_log(
            config.audit_log_dir / AUDIT_LOG_NAME,
            level=config.audit_log_level,
            max_bytes=config.audit_log_max_mb * 1024 * 1024,
            keep=config.audit_log_keep,
        ),
        AuditSink,
        "photoflow.audit.AuditLog",
    )


def build_index(config: Config) -> HashIndex:
    catalog = _load("photoflow.catalog", "Catalog")
    config.catalog_path.parent.mkdir(parents=True, exist_ok=True)
    return _conforming(
        catalog(config.catalog_path),
        HashIndex,
        "photoflow.catalog.Catalog",
    )


def build_coverage(config: Config) -> CoverageRecord:
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    return CoverageRecord(config.audit_log_dir / COVERAGE_RECORD_NAME)


# ----------------------------------------------------------------------
# Staging layout
# ----------------------------------------------------------------------

_UNSAFE = re.compile(r"[^0-9A-Za-z._-]")


def build_credentials(config: Config, *, backend: Any | None = None) -> CredentialStore:
    """The credential store for this machine: the OS keyring, or the encrypted file at `[ai] credentials_file`."""
    return credential_store(backend=backend, fallback_path=config.ai_credentials_file)


def staging_name(observation: AssetObservation) -> str:
    'The staging filename for one asset.'
    id7 = (_UNSAFE.sub("", observation.asset_id) or "unknown")[:7]
    raw = observation.filename or ""
    cleaned = _UNSAFE.sub("_", raw).strip("._")
    if not cleaned:
        return f"{id7}.bin"
    stem, dot, suffix = cleaned.rpartition(".")
    if not dot:
        return f"{cleaned}-{id7}"
    return f"{stem}-{id7}.{suffix}"


# ----------------------------------------------------------------------
# Commands
# ----------------------------------------------------------------------


@dataclass
class RunReport:
    status: RunStatus
    downloaded: int = 0
    skipped: int = 0
    collisions: int = 0
    failed: int = 0
    #: Downloads whose bytes were already recorded for a different source
    #: asset. They are installed and recorded like any other download (the
    #: steering spec preserves every source copy); this count is how many of
    #: `downloaded` are exact duplicates of an earlier copy.
    duplicates: int = 0
    #: Downloads that re-staged a file the catalog already knew for this same
    #: source asset but which was no longer on disk at its recorded path.
    restored: int = 0
    undated: int = 0
    observed: int = 0
    in_period: int = 0
    unavailable: int = 0
    #: How many expired-link failures got a refresh-and-retry the documented contract,
    #: whatever the retry's own outcome. Surfaced so an operator can see how
    #: often it fires rather than inferring it from `downloaded` alone.
    link_refreshes: int = 0
    #: How many of those refreshes came back with no usable record
    #: (unsupported source, refused rank, or a raising re-fetch). Surfaced
    #: beside `link_refreshes` so a systematically missing re-fetch reads as
    #: a number instead of as silence.
    link_refresh_failures: int = 0
    #: Inventory rows a complete walk no longer showed, marked gone this run.
    #: Zero after an incomplete walk, which marks nothing.
    inventory_gone: int = 0
    #: In-period, downloadable assets the walk passed over because `--limit`
    #: was reached. Nonzero means the period was deliberately not fully
    #: staged, which the catalog records as an incomplete run.
    limit_skipped: int = 0
    #: The catalog refused the inventory batch after the walk. The run is
    #: reported incomplete and nothing is marked gone.
    inventory_write_failed: bool = False
    #: The run got no session because a person has to sign in (slice 7,
    #: `SIGN_IN_REASONS`). `status` is `AUTH_REQUIRED` either way; this says
    #: which kind, because a scheduled run records and announces this one
    #: differently from a provider fault.
    needs_sign_in: bool = False
    #: The walk ran to its natural end over the whole library and its
    #: inventory was written: a current enumeration for the coverage layer
    #: (slice 24), whatever `--limit` held back from downloading.
    walk_complete: bool = False
    message: str = ""

    @property
    def exit_code(self) -> ExitCode:
        return exit_code_for(self.status)

    def counts(self) -> dict[str, object]:
        """The numeric outcome, as `run.finished` and `runs.counts_json` carry it."""
        return {
            "observed": self.observed,
            "in_period": self.in_period,
            "downloaded": self.downloaded,
            "skipped": self.skipped,
            "collisions": self.collisions,
            "failed": self.failed,
            "duplicates": self.duplicates,
            "restored": self.restored,
            "undated": self.undated,
            "link_refreshes": self.link_refreshes,
            "link_refresh_failures": self.link_refresh_failures,
            "inventory_gone": self.inventory_gone,
            "limit_skipped": self.limit_skipped,
            "walk_complete": self.walk_complete,
        }


def last_sync_moment(catalog: Catalog, timezone: str) -> datetime | None:
    """Where `since-last-sync` counts from, in the period zone: when the last successful scheduled sync began.

    The moment it *began*, not finished: the walk reads iCloud between the two,
    so a sync that started at 11:50 PM on the last day of a month and ended
    after midnight has not seen anything added in between, and the next window
    has to reopen that month.

    A sync that stopped, failed or needed a sign-in is not an anchor, so the
    window keeps reaching back to the last one that finished. When no scheduled
    sync has ever finished, it counts from the first one that was tried: nightly
    checks that keep failing never leave a gap behind them, and once one
    succeeds it covers back to that first attempt. None only before any
    scheduled sync has been started, which `resolve_period` reads as "now".
    Manual syncs (Check now, Get earlier photos, Another period, `sync --period`)
    stay in history but never move it, whatever range they covered, so a
    backfill cannot open a gap.
    """
    run = catalog.last_successful_run(SYNC_ACCOUNT, RUN_KIND_SYNC, trigger=RUN_TRIGGER_SCHEDULED)
    if run is None:
        run = catalog.first_run(SYNC_ACCOUNT, RUN_KIND_SYNC, trigger=RUN_TRIGGER_SCHEDULED)
    stamp = (run.started_at or run.finished_at) if run is not None else None
    if not stamp:
        return None
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    try:
        return moment.astimezone(ZoneInfo(timezone))
    except (ZoneInfoNotFoundError, ValueError):
        return moment


def run_download(
    config: Config,
    *,
    account_name: str,
    period_spec: str,
    limit: int | None,
    full_inventory: bool,
    sink: AuditSink,
    index: HashIndex,
    coverage: CoverageRecord,
    ledger: Catalog | None = None,
    open_source: Callable[..., AssetSource] | None = None,
    password_provider: Callable[[], str | None] | None = None,
    code_prompt: Callable[[], str | None] | None = None,
    stream: TextIO,
    interactive: bool = False,
) -> RunReport:
    """One account, one period. The whole Phase 1a run.

    Split out from `main` so the tests drive it with an injected source, sink,
    and index and no argv, no environment, and no account.

    `ledger` is the catalog that records the run itself (`runs`) and what the
    walk saw (`icloud_inventory`). It defaults to `index` when that is the
    real catalog, which it always is from `main` and from the GUI; a test
    that injects an in-memory index and no ledger gets no run row, and that
    is the only way to get none.
    """
    account = config.account(account_name)
    if ledger is None and isinstance(index, Catalog):
        ledger = index
    period = resolve_period(
        period_spec,
        timezone=config.period.timezone,
        book_year_start=config.book_year_start,
        since=last_sync_moment(ledger, config.period.timezone) if ledger is not None else None,
    )
    print(period.describe(), file=stream)

    run_id = (
        ledger.start_run(account=account.name, period=_period_label(period))
        if ledger is not None
        else None
    )

    sink.emit(
        "run.started",
        {
            "account": account.name,
            "photoflow_version": __version__,
            "limit": limit,
            "full_inventory": full_inventory,
            "run_row": run_id,
            **period.audit_fields(),
        },
    )

    try:
        return _run_download(
            config,
            account=account,
            period=period,
            limit=limit,
            full_inventory=full_inventory,
            sink=sink,
            index=index,
            coverage=coverage,
            ledger=ledger,
            run_id=run_id,
            open_source=open_source,
            password_provider=password_provider,
            code_prompt=code_prompt,
            stream=stream,
            interactive=interactive,
        )
    except BaseException as exc:
        # Spec 3.4: a run that died is on the record as what it was. A
        # Ctrl-C or a shutdown is an interrupted run (`incomplete`); any
        # other escape is `failed`. A row `_finish` already closed is left
        # alone, so an audit sink that raises after the close cannot
        # overwrite real counts with a crash marker. The row was born
        # `incomplete`, so even if this write does not happen the row never
        # claims completion; this just says more.
        if ledger is not None and run_id is not None:
            closed = ledger.run(run_id)
            if closed is not None and not closed.finished:
                interrupted = isinstance(exc, (KeyboardInterrupt, SystemExit))
                ledger.finish_run(
                    run_id,
                    status=RUN_INCOMPLETE if interrupted else RUN_FAILED,
                    counts={"interrupted": True} if interrupted else {"crashed": True},
                )
        raise


def _period_label(period: Period) -> str:
    """The `runs.period` text: the spec as typed, resolved to local dates.

    `last-month` alone would mean something different in every row, so the
    resolved local interval rides along, half-open like the period itself.
    """
    if period.unbounded:
        return f"{period.spec} (every date)"
    return (
        f"{period.spec} ({period.start_local.date().isoformat()}.."
        f"{period.end_local.date().isoformat()})"
    )


#: How many observed assets the inventory writer holds before one commit.
#: Tuned for a walk of tens of thousands of records: one commit per asset
#: would add an fsync per photo, one commit per walk would lose the whole
#: inventory to a crash in minute twenty-seven.
INVENTORY_BATCH = 500


def _run_download(
    config: Config,
    *,
    account: AccountRef,
    period: Period,
    limit: int | None,
    full_inventory: bool,
    sink: AuditSink,
    index: HashIndex,
    coverage: CoverageRecord,
    ledger: Catalog | None,
    run_id: int | None,
    open_source: Callable[..., AssetSource] | None,
    password_provider: Callable[[], str | None] | None,
    code_prompt: Callable[[], str | None] | None,
    stream: TextIO,
    interactive: bool,
) -> RunReport:
    adapter = ICloudAdapter(account, sink)
    auth = adapter.authenticate(
        password_provider=password_provider
        if password_provider is not None
        else (
            _interactive_password_provider(account)
            if interactive
            else _env_password_provider(account)
        ),
        code_prompt=(
            code_prompt
            if code_prompt is not None
            else (_console_code_prompt if interactive else None)
        ),
        open_source=open_source,
    )
    if not auth.ok or auth.source is None:
        report = RunReport(
            status=RunStatus.AUTH_REQUIRED,
            message=auth.message,
            needs_sign_in=auth.reason in SIGN_IN_REASONS,
        )
        return _finish(sink, account.name, period, report, stream, adapter.histogram(), ledger, run_id)

    source = auth.source
    report = RunReport(status=RunStatus.OK)
    staging_dir = config.staging_root / account.name

    pending: list[InventoryRow] = []
    # Recording only: how iCloud's list positions and ids behave from one walk
    # to the next. It reads the previous full walk's positions from the same
    # inventory, in the same short batches, on this same thread, and never
    # changes what the walk lists, downloads or skips.
    positions = (
        PositionRecorder(ledger, account.name, run_id, sink)
        if ledger is not None and run_id is not None
        else None
    )

    def flush_inventory() -> None:
        # Cleared whether or not the write lands: a batch the catalog refused
        # is not retried, because the walk that produced it is about to be
        # reported incomplete and the next complete walk rewrites every row.
        try:
            if ledger is not None and run_id is not None and pending:
                if positions is not None:
                    positions.compare(pending)  # before the write replaces the old positions
                ledger.observe_inventory(run_id, account.name, pending)
        finally:
            pending.clear()

    def on_observed(observation: AssetObservation) -> None:
        pool.pump()
        # Every record the walk reads, in period or not, so the inventory
        # describes the library and not the period. Buffered and committed in
        # batches between records; `on_selected` below opens its own catalog
        # transaction per download, and the two never overlap because the
        # walk is one thread and this flush closes its transaction before
        # returning.
        if ledger is None:
            return
        pending.append(_with_position(_inventory_row(observation), source))
        if len(pending) >= INVENTORY_BATCH:
            flush_inventory()

    cancelled = [0]

    def on_selected(observation: AssetObservation) -> None:
        pool.submit(observation, staging_dir / staging_name(observation), on_completed)

    def on_completed(outcome) -> None:
        if outcome.reason is Reason.SELECTED:
            report.downloaded += 1
            if outcome.duplicate_hash:
                report.duplicates += 1
            if outcome.restored:
                report.restored += 1
        elif outcome.reason is Reason.ALREADY_RECORDED:
            report.skipped += 1
        elif outcome.reason is Reason.DESTINATION_COLLISION:
            report.collisions += 1
        elif outcome.reason is Reason.CANCELLED:
            cancelled[0] += 1
        else:
            report.failed += 1

    from photoflow.icloud.transfers import DownloadPool

    try:
        with DownloadPool(adapter, source, index, config.download_workers) as pool:
            enumeration = adapter.enumerate_period(
                source,
                period,
                limit=limit,
                full_inventory=full_inventory,
                on_selected=on_selected,
                on_observed=on_observed,
                retain_selected=False,
            )
    except BaseException:
        # The adapter maps provider exceptions to an incomplete enumeration,
        # so what escapes here is a Ctrl-C, a shutdown, or a bug. The assets
        # the walk already showed are real either way: commit the partial
        # batch so the catalog's coverage matches the audit trail, then let
        # the escape reach `run_download`, which closes the run row as
        # interrupted or failed. Nothing is marked gone on this path. A
        # flush that fails here is reported if the sink will take it and
        # otherwise swallowed, so the original escape, not the catalog or
        # audit error, is what the operator sees.
        try:
            flush_inventory()
        except Exception as exc:  # noqa: BLE001 - the interruption outranks it
            try:
                sink.emit(
                    "inventory.incomplete",
                    {"account": account.name, "exception_family": exception_family(exc)},
                )
            except Exception:  # noqa: BLE001, S110 - same reason
                pass
        if positions is not None:
            positions.finish(source, complete=False)
        raise
    inventory_complete = enumeration.complete and not stop_requested()
    try:
        flush_inventory()
    except Exception as exc:  # noqa: BLE001 - reported as an incomplete run, below
        # The same shape as a callback failing inside the walk: the catalog
        # could not take the inventory, so the run is incomplete and says so
        # with exit 3, rather than a traceback. No `gone_at` either, because
        # the inventory this run holds is not the whole walk.
        inventory_complete = False
        report.inventory_write_failed = True
        sink.emit(
            "inventory.incomplete",
            {"account": account.name, "exception_family": exception_family(exc)},
        )
    if positions is not None:
        # `inventory_complete` is the listing's own verdict and can be false for
        # a walk that did reach its end (iCloud's readiness check never
        # passed); the recording asks the walk itself, and that the inventory
        # it wrote holds every record it read.
        positions.finish(
            source,
            complete=inventory_complete,
            reached_end=getattr(enumeration, "ended", None) == "reached_end" and not report.inventory_write_failed,
        )
    if ledger is not None and run_id is not None and inventory_complete:
        # Only a walk that ran to its natural end over the whole library may
        # say an asset is gone. An incomplete walk did not look everywhere.
        report.inventory_gone = ledger.mark_gone(run_id, account.name)

    report.walk_complete = inventory_complete
    report.observed = enumeration.observed
    report.in_period = enumeration.in_period
    report.undated = enumeration.undated
    report.unavailable = enumeration.unavailable
    report.link_refreshes = adapter.link_refresh_retries
    report.link_refresh_failures = adapter.link_refresh_failures

    report.limit_skipped = max(
        0, enumeration.in_period - enumeration.unavailable - enumeration.selected_count
    )
    report.status = _status_for(enumeration.complete, report)
    if stop_requested():
        if report.failed:
            report.message = f"Stopped, and {report.failed} file(s) did not finish. Sync again to retry."
        else:
            report.status = RunStatus.STOPPED
            if cancelled[0]:
                report.message = (
                    f"Stopped. {cancelled[0]} in-flight transfer(s) were cancelled "
                    "and will resume on the next run."
                )
            else:
                report.message = "Stopped after the current photo. Sync again to continue."
        return _finish(sink, account.name, period, report, stream, adapter.histogram(), ledger, run_id)
    if not enumeration.complete:
        report.message = message_for(enumeration.reason)
    elif report.inventory_write_failed:
        report.status = RunStatus.INCOMPLETE
        report.message = (
            "the catalog refused the iCloud inventory for this walk; "
            "the run is recorded as incomplete and nothing was marked gone"
        )
    elif report.status in (RunStatus.OK, RunStatus.EMPTY_PERIOD):
        start_utc, end_utc = period.identity
        query_version = "v1"
        try:
            coverage.check_guard(account.name, start_utc, end_utc, query_version, enumeration.in_period)
            coverage.mark_completed(account.name, start_utc, end_utc, query_version, enumeration.in_period)
        except CoverageGuardError as exc:
            report.status = RunStatus.INCOMPLETE
            report.message = str(exc)

    return _finish(sink, account.name, period, report, stream, adapter.histogram(), ledger, run_id)


def _inventory_row(observation: AssetObservation) -> InventoryRow:
    """The catalog's view of one observation. No URL, by construction."""
    return InventoryRow(
        asset_id=observation.asset_id,
        apple_checksum=observation.original_checksum,
        byte_size=observation.byte_size,
        filename=observation.filename,
        item_type=observation.item_type,
        asset_date=_iso(observation.asset_date_utc),
        added_date=_iso(observation.added_date_utc),
        has_complement=observation.has_video_complement,
        original_version=observation.content_version("original"),
        complement_version=observation.content_version("complement"),
    )


def _with_position(row: InventoryRow, source: object) -> InventoryRow:
    """The row with where iCloud's list put it, when the source says (recording only)."""
    position = getattr(source, "last_position", None)
    if not position or position[0] != row.asset_id:
        return row
    return replace(row, walk_rank=position[1], walk_record_id=position[2])


def _iso(moment: Any) -> str | None:
    return moment.isoformat() if moment is not None else None


def _ledger_status(report: RunReport) -> str:
    """`RunReport` to the `runs.status` vocabulary.

    `complete` only when the walk covered the period, every selected asset
    resolved, and nothing in the period was left behind by `--limit` (spec
    3.4). A limited run keeps its exit code 0, because the operator asked for
    the truncation, but it is not a complete import of the period and the
    catalog must not name it as the last successful one. Everything else
    that finished is `incomplete`; a run that never got a session because
    a person has to sign in (`SIGN_IN_REASONS`) is `needs_sign_in`; any
    other run that never got a session is `failed`.
    """
    if report.status in (RunStatus.OK, RunStatus.EMPTY_PERIOD):
        return RUN_INCOMPLETE if report.limit_skipped else RUN_COMPLETE
    if report.status is RunStatus.STOPPED:
        return "stopped"
    if report.status is RunStatus.INCOMPLETE:
        return RUN_INCOMPLETE
    if report.needs_sign_in:
        # Slice 7: a run that got no session because a person has to sign
        # in (`SIGN_IN_REASONS`) is a state the owner clears by signing in,
        # not a failure of the run itself, and `status` and `sync` say so.
        return RUN_NEEDS_SIGN_IN
    return RUN_FAILED


def _status_for(enumeration_complete: bool, report: RunReport) -> RunStatus:
    """Turn counts into the one status a scheduled task can act on.

    A collision counts as incomplete. Something is at the destination that
    photoflow cannot vouch for, so the period was not fully staged, and
    saying "ok" would be the path-grade claim the documented contract rejected.
    """
    if not enumeration_complete or report.failed or report.collisions or report.unavailable:
        return RunStatus.INCOMPLETE
    if report.in_period == 0:
        return RunStatus.EMPTY_PERIOD
    return RunStatus.OK


def _finish(
    sink: AuditSink,
    account: str,
    period: Period,
    report: RunReport,
    stream: TextIO,
    histogram: Mapping[str, Mapping[str, int]] | None = None,
    ledger: Catalog | None = None,
    run_id: int | None = None,
) -> RunReport:
    'Close the run row, emit `run.finished`, and print the human summary.'
    if ledger is not None and run_id is not None:
        ledger.finish_run(
            run_id,
            status=_ledger_status(report),
            counts={**report.counts(), "run_status": str(report.status), "message": report.message},
        )
    sink.emit(
        "run.finished",
        {
            "account": account,
            "status": str(report.status),
            "exit_code": int(report.exit_code),
            **report.counts(),
            "message": report.message,
            **period.audit_fields(),
            **{name: dict(buckets) for name, buckets in (histogram or {}).items()},
        },
    )
    print(_summary_line(account, report), file=stream)
    if report.message:
        print(report.message, file=stream)
    return report


def _summary_line(account: str, report: RunReport) -> str:
    return (
        f"{account}: {report.status} "
        f"(observed {report.observed}, in period {report.in_period}, "
        f"downloaded {report.downloaded}, already recorded {report.skipped}, "
        f"duplicates {report.duplicates}, restored {report.restored}, "
        f"collisions {report.collisions}, failed {report.failed}, "
        f"undated {report.undated}, link refreshes {report.link_refreshes}, "
        f"link refresh failures {report.link_refresh_failures})"
    )


def run_status(
    config: Config,
    *,
    account_name: str | None,
    index: HashIndex,
    stream: TextIO,
    next_run: Callable[[], str | None] | None = None,
) -> RunStatus:
    """Print what the catalog knows about one account, or about every source and the sync.

    Last successful run and its counts, the last run if that was a different
    one, runs that never finished, and the iCloud inventory against the
    files table (spec sections 3.1, 3.2 and 8). The same query the GUI's
    Accounts tab renders, from `photoflow.status`.

    With no `--account` (slice 7), every source in config order, then the
    last `sync` with its outcome and log, and the scheduled task's next run
    time when one is installed. `next_run` is the Task Scheduler query,
    injectable for the tests; on a non-Windows host it answers None without
    asking anything. Talks to nobody but `schtasks`.
    """
    if not isinstance(index, Catalog):
        raise ConfigError("status needs the SQLite catalog; the configured index is not one")
    names = [account_name] if account_name is not None else config.source_names()
    for name in names:
        source = config.source(name)
        if source.kind == SOURCE_LOCAL:
            status = local_source_status(
                index, source.name, timezone=config.period.timezone, icloud_accounts=config.account_names()
            )
        else:
            status = account_status(index, source.name, timezone=config.period.timezone)
        for line in format_status(status):
            print(line, file=stream)
    if account_name is None:
        when = (next_run if next_run is not None else next_run_time)()
        for line in format_sync(sync_status(index, timezone=config.period.timezone, next_run=when)):
            print(line, file=stream)
    return RunStatus.OK


def run_sync_command(
    config: Config,
    *,
    dry_run: bool,
    sink: AuditSink,
    index: HashIndex,
    coverage: CoverageRecord,
    stream: TextIO,
    open_source: Callable[..., AssetSource] | None = None,
    password_provider: Callable[[], str | None] | None = None,
    notify: Callable[[str, str], bool] | None = None,
    period: str | None = None,
) -> SyncReport:
    """`photoflow sync [--period SPEC] [--dry-run]`: get and file new photos for every source, never prompting.

    A named `period` is a person's manual import: it replaces the configured
    default for this run, is recorded as a manual run, and so never moves the
    since-last-sync anchor. It is resolved first so a bad spec is a usage error
    (exit 1) before any step starts.
    """
    if not isinstance(index, Catalog):
        raise ConfigError("sync needs the SQLite catalog; the configured index is not one")
    if period is not None:
        resolve_period(
            period,
            timezone=config.period.timezone,
            book_year_start=config.book_year_start,
            since=last_sync_moment(index, config.period.timezone),
        )
        config = replace(config, period=replace(config.period, default=period))
    return run_sync(
        config,
        dry_run=dry_run,
        sink=sink,
        catalog=index,
        coverage=coverage,
        stream=stream,
        open_source=open_source,
        password_provider=password_provider,
        notify=notify,
        manual=period is not None,
    )


def run_schedule_command(
    config: Config,
    *,
    action: str,
    config_path: Path,
    at: str | None,
    every: int | None,
    stream: TextIO,
    run: Callable[[Any], CommandResult] | None = None,
    platform: str | None = None,
) -> int:
    """`photoflow schedule install|show|remove`: the Task Scheduler task that runs `sync`.

    A bad `--at` or `--every`, or a `schtasks` that refuses, is a
    `ConfigError` (exit 1) with the reason, like every other unusable
    argument. `run` and `platform` are the tests' way in.
    """
    try:
        if action == "install":
            definition = build_definition(
                config_path=config_path, log_dir=config.audit_log_dir, at=at, every=every
            )
            return install_task(definition, stream=stream, run=run, platform=platform)
        if action == "remove":
            return remove_task(stream=stream, run=run, platform=platform)
        fallback = build_definition(config_path=config_path, log_dir=config.audit_log_dir)
        return show_task(
            log_dir=config.audit_log_dir, stream=stream, run=run, platform=platform, fallback=fallback
        )
    except ScheduleError as exc:
        raise ConfigError(str(exc)) from exc


def run_import_local_command(
    config: Config,
    *,
    source_name: str,
    sink: AuditSink,
    index: HashIndex,
    stream: TextIO,
    full_hash: bool = False,
) -> LocalReport:
    """`photoflow import-local --source NAME`: walk one local folder into staging and the catalog."""
    if not isinstance(index, Catalog):
        raise ConfigError("import-local needs the SQLite catalog; the configured index is not one")
    return run_import_local(
        config, source_name=source_name, sink=sink, catalog=index, stream=stream, full_hash=full_hash
    )


def run_duplicates_command(
    config: Config, *, source_name: str | None, index: HashIndex, stream: TextIO
) -> RunStatus:
    """`photoflow duplicates [--source NAME]`: list the exact-duplicate groups. Talks to nobody."""
    if not isinstance(index, Catalog):
        raise ConfigError("duplicates needs the SQLite catalog; the configured index is not one")
    list_duplicates(config, source_name=source_name, catalog=index, stream=stream)
    return RunStatus.OK


def run_local_only_command(
    config: Config, *, source_name: str, index: HashIndex, stream: TextIO
) -> RunStatus:
    """`photoflow local-only --source NAME`: what a local source holds that no iCloud account does."""
    if not isinstance(index, Catalog):
        raise ConfigError("local-only needs the SQLite catalog; the configured index is not one")
    list_local_only(config, source_name=source_name, catalog=index, stream=stream)
    return RunStatus.OK


def run_coverage_command(
    config: Config,
    *,
    action: str | None,
    account_name: str | None = None,
    listing: bool = False,
    limit: int | None = None,
    sink: AuditSink,
    index: HashIndex,
    open_source: Callable[..., AssetSource] | None = None,
    password_provider: Callable[[], str | None] | None = None,
    code_prompt: Callable[[], str | None] | None = None,
    stream: TextIO,
    interactive: bool = False,
) -> RunStatus | HashRunReport:
    """`photoflow coverage [report [--list]] | hash --account NAME` (slices 24 and 25).

    `report` reads the catalog and talks to nobody: files by book year and
    account, verified present, verified absent, unknown and sign-in-needed,
    and with `--list` each file not verified in iCloud. `hash` walks one
    account's whole library and downloads each original no recorded copy or
    kept hash covers, only to take its SHA-256 (nothing is kept, nothing is
    uploaded). It needs the session `auth` made; a two-factor code is the
    owner's to type there, and this command ends needing sign-in rather than
    ask.
    """
    if not isinstance(index, Catalog):
        raise ConfigError("coverage needs the SQLite catalog; the configured index is not one")
    if action == "hash":
        if not account_name:
            raise ConfigError("coverage hash needs --account NAME")
        account = config.account(account_name)
        report = run_hash_walk(
            account,
            catalog=index,
            sink=sink,
            timezone=config.period.timezone,
            inventory_row=_inventory_row,
            batch=INVENTORY_BATCH,
            limit=limit,
            open_source=open_source,
            password_provider=password_provider
            if password_provider is not None
            else (_interactive_password_provider(account) if interactive else _env_password_provider(account)),
            code_prompt=code_prompt if code_prompt is not None else (_console_code_prompt if interactive else None),
            stream=stream,
        )
        if report.needs_sign_in:
            print(f"Run: photoflow auth --account {account.name}", file=stream)
        return report
    report_value = coverage_report(
        index,
        accounts=config.account_names(),
        book_year_start=config.book_year_start,
        timezone=config.period.timezone,
        max_age_days=config.coverage_max_age_days,
    )
    format_report(report_value, stream, listing=listing, limit=None if limit == 0 else (limit if limit else 200))
    return RunStatus.OK


def run_verify_command(
    config: Config,
    *,
    account_name: str | None,
    repair: bool,
    sink: AuditSink,
    index: HashIndex,
    open_source: Callable[..., AssetSource] | None = None,
    password_provider: Callable[[], str | None] | None = None,
    code_prompt: Callable[[], str | None] | None = None,
    stream: TextIO,
    interactive: bool = False,
) -> list[VerifyReport]:
    """`photoflow verify`: one account, or every configured account in order.

    Each account gets its own run row and its own summary line. The exit
    code `main` returns is the worst of them, so a scheduled verify of both
    accounts says 3 if either tree is not whole. The password and code
    providers are resolved here exactly as `download` resolves them, and
    only reach iCloud when `--repair` finds something to re-stage.
    """
    if not isinstance(index, Catalog):
        raise ConfigError("verify needs the SQLite catalog; the configured index is not one")
    names = [account_name] if account_name is not None else config.source_names()
    reports: list[VerifyReport] = []
    for name in names:
        source = config.source(name)
        account = config.account(name) if source.kind == SOURCE_ICLOUD else None
        reports.append(
            run_verify(
                config,
                account_name=source.name,
                repair=repair,
                sink=sink,
                catalog=index,
                open_source=open_source,
                password_provider=password_provider
                if password_provider is not None or account is None
                else (
                    _interactive_password_provider(account)
                    if interactive
                    else _env_password_provider(account)
                ),
                code_prompt=(
                    code_prompt
                    if code_prompt is not None
                    else (_console_code_prompt if interactive else None)
                ),
                stream=stream,
            )
        )
    return reports


def run_dates_command(
    config: Config,
    *,
    account_name: str | None,
    sink: AuditSink,
    index: HashIndex,
    stream: TextIO,
) -> list[DatesReport]:
    """`photoflow dates`: one account, or every configured account in order.

    Each account gets its own run row and its own summary line; the exit
    code `main` returns is the worst of them. Reads files and the catalog,
    contacts nobody, needs no session.
    """
    if not isinstance(index, Catalog):
        raise ConfigError("dates needs the SQLite catalog; the configured index is not one")
    names = [account_name] if account_name is not None else config.source_names()
    reports: list[DatesReport] = []
    for name in names:
        source = config.source(name)
        reports.append(
            run_dates(config, account_name=source.name, sink=sink, catalog=index, stream=stream)
        )
    return reports


def run_thumbnails_command(
    config: Config,
    *,
    account_name: str | None,
    sink: AuditSink,
    index: HashIndex,
    stream: TextIO,
) -> list[ThumbnailsReport]:
    """`photoflow thumbnails`: one source, or every configured source in order.

    Each source gets its own run row and its own summary line; the exit
    code `main` returns is the worst of them. Reads files and the catalog,
    writes only the cache folder, contacts nobody, needs no session.
    """
    if not isinstance(index, Catalog):
        raise ConfigError("thumbnails needs the SQLite catalog; the configured index is not one")
    names = [account_name] if account_name is not None else config.source_names()
    reports: list[ThumbnailsReport] = []
    for name in names:
        source = config.source(name)
        reports.append(
            run_thumbnails(config, account_name=source.name, sink=sink, catalog=index, stream=stream)
        )
    return reports


def run_variants_command(
    config: Config,
    *,
    account_name: str | None,
    sink: AuditSink,
    index: HashIndex,
    stream: TextIO,
) -> list[VariantsReport]:
    """`photoflow variants`: one source, or every configured source in order.

    Each source gets its own run row and its own summary line; the exit
    code `main` returns is the worst of them. Reads the thumbnail cache
    and the catalog, writes only the catalog's hash and group tables,
    moves nothing, contacts nobody, needs no session.
    """
    if not isinstance(index, Catalog):
        raise ConfigError("variants needs the SQLite catalog; the configured index is not one")
    names = [account_name] if account_name is not None else config.source_names()
    reports: list[VariantsReport] = []
    for name in names:
        source = config.source(name)
        reports.append(
            run_variants(config, account_name=source.name, sink=sink, catalog=index, stream=stream)
        )
    return reports


def run_classify_command(
    config: Config,
    *,
    action: str | None,
    account_name: str | None,
    file_id: int | None,
    kind: str | None,
    sink: AuditSink,
    index: HashIndex,
    stream: TextIO,
) -> list[ClassifyReport] | RunStatus:
    """`photoflow classify [--account NAME]`, or `classify set ID KIND` (slice 13).

    The pass runs over one source, or every configured source in order,
    each with its own run row and summary line. `set` records the owner's
    kind for one file (`KIND` one of photo, screenshot, document, unknown,
    or `auto` to withdraw it) and returns the status; a bad id or word is a
    `ConfigError` (exit 1, nothing changed). Reads the thumbnail cache and
    the headers of the originals, writes only the catalog, moves nothing,
    contacts nobody, needs no session.
    """
    if not isinstance(index, Catalog):
        raise ConfigError("classify needs the SQLite catalog; the configured index is not one")
    if action == "set":
        assert file_id is not None and kind is not None
        try:
            return set_owner_kind(config, file_id=file_id, kind=kind, catalog=index, sink=sink, stream=stream)
        except ClassifyError as exc:
            raise ConfigError(str(exc)) from exc
    names = [account_name] if account_name is not None else config.source_names()
    reports: list[ClassifyReport] = []
    for name in names:
        source = config.source(name)
        reports.append(
            run_classify(config, account_name=source.name, sink=sink, catalog=index, stream=stream)
        )
    return reports


def run_place_command(
    config: Config,
    *,
    account_name: str | None,
    dry_run: bool,
    sink: AuditSink,
    index: HashIndex,
    stream: TextIO,
) -> list[PlaceReport]:
    """`photoflow place`: one account, or every configured account in order.

    Each account gets its own run row and its own summary line; the exit
    code `main` returns is the worst of them. Reads files and the catalog,
    writes the library, contacts nobody, needs no session.
    """
    if not isinstance(index, Catalog):
        raise ConfigError("place needs the SQLite catalog; the configured index is not one")
    names = [account_name] if account_name is not None else config.source_names()
    reports: list[PlaceReport] = []
    for name in names:
        source = config.source(name)
        reports.append(
            run_place(
                config, account_name=source.name, sink=sink, catalog=index, stream=stream,
                dry_run=dry_run,
            )
        )
    return reports


def run_review_command(
    config: Config,
    *,
    action: str | None,
    account_name: str | None,
    file_id: int | None,
    value: str | None,
    sink: AuditSink,
    index: HashIndex,
    stream: TextIO,
) -> RunStatus:
    """`photoflow review`, `review set ID DATE`, `review accept ID SOURCE`, `review undo ID`.

    `set` and `accept` answer for a held file (`photoflow.review`) or, when
    the file is already in the library, correct its date and move it
    (`photoflow.correct`, slice 12); `undo` reverses such a correction. A
    bad id, date or source is reported as a `ConfigError` (exit 1, nothing
    changed), the same class every other unusable argument lands in.
    """
    if not isinstance(index, Catalog):
        raise ConfigError("review needs the SQLite catalog; the configured index is not one")
    try:
        if action == "undo":
            assert file_id is not None
            return undo_correction(config, file_id=file_id, catalog=index, sink=sink, stream=stream)
        if action in ("set", "accept"):
            assert file_id is not None and value is not None
            copy = index.copy_by_id(file_id)
            if copy is not None and index.is_placed(copy):
                # Slice 12: the same words on a file already in the library
                # are a correction, journaled and reversible.
                return correct_date(
                    config,
                    file_id=file_id,
                    date_text=value if action == "set" else None,
                    source=value if action == "accept" else None,
                    catalog=index,
                    sink=sink,
                    stream=stream,
                )
        if action == "set":
            assert file_id is not None and value is not None
            return set_date(
                config, file_id=file_id, date_text=value, catalog=index, sink=sink, stream=stream
            )
        if action == "accept":
            assert file_id is not None and value is not None
            return accept_candidate(
                config, file_id=file_id, source=value, catalog=index, sink=sink, stream=stream
            )
    except ReviewError as exc:
        raise ConfigError(str(exc)) from exc
    list_review(config, account_name=account_name, catalog=index, stream=stream)
    return RunStatus.OK


def run_consolidate_command(
    config: Config,
    *,
    action: str | None,
    group: str | None,
    keep: int | None,
    sink: AuditSink,
    index: HashIndex,
    stream: TextIO,
    via: str = VIA_CLI,
) -> RunStatus:
    """`photoflow consolidate --group ID --keep FILE_ID`, `consolidate undo GROUP_ID`, and the listing (slice 15).

    `action` is `keep` (consolidate the group keeping `keep`), `undo`, or
    None to list the consolidations in effect. The batch form
    (`--accept-suggested --ids|--filter`) goes through `run_batch_command`
    with `ACTION_CONSOLIDATE`. A refusal (an unknown group, a keeper not in
    it, a copy still in staging, a set-aside copy gone) is a `ConfigError`
    (exit 1, nothing moved), the class every other unusable argument lands
    in. The engine calls this for the inspector's two buttons with
    `via="inspector"`. Nothing here is ever called by `sync`.
    """
    if not isinstance(index, Catalog):
        raise ConfigError("consolidate needs the SQLite catalog; the configured index is not one")
    try:
        if action == "undo":
            if not group:
                raise ConfigError("consolidate undo needs the group id (v<n> or d<hex>), or c<n> for a consolidation")
            return undo_consolidation(config, group=group, via=via, catalog=index, sink=sink, stream=stream)
        if action == "keep":
            if not group or keep is None:
                raise ConfigError("consolidate needs --group ID and --keep FILE_ID together")
            return consolidate_group(config, group=group, keep=keep, via=via, catalog=index, sink=sink, stream=stream)
    except ConsolidateError as exc:
        raise ConfigError(str(exc)) from exc
    list_consolidations(config, index, stream)
    return RunStatus.OK


def _ids_for(config: Config, index: Catalog, file_ids, filter_text: str | None, stream: TextIO) -> tuple[int, ...]:
    """The files a command names with `--ids` or `--filter` (exactly one), in the Browser's order for a filter."""
    if (file_ids is None) == (filter_text is None):
        raise ConfigError("give exactly one of --ids and --filter")
    if filter_text is None:
        return tuple(file_ids)
    try:
        ids = file_ids_for_filter(config, index, parse_filter(filter_text))
    except BatchError as exc:
        raise ConfigError(str(exc)) from exc
    if not ids:
        raise ConfigError(f"no file matches the filter {filter_text!r}; nothing to do")
    print(f"filter {filter_text}: {len(ids)} file{'s' if len(ids) != 1 else ''}", file=stream)
    return ids


def run_remove_command(
    config: Config,
    *,
    file_ids,
    filter_text: str | None,
    label: str,
    sink: AuditSink,
    index: HashIndex,
    stream: TextIO,
) -> RunStatus:
    """`photoflow remove --ids ID... | --filter KEY=VALUE,...`: move the named library files into Removed.

    A journaled, undoable move (`photoflow.remove.remove_files`); nothing
    is deleted. A file not in the library is refused on its own line and
    the exit code says so; the rest are removed.
    """
    from photoflow.remove import VIA_CLI as REMOVE_VIA_CLI
    from photoflow.remove import remove_files

    if not isinstance(index, Catalog):
        raise ConfigError("remove needs the SQLite catalog; the configured index is not one")
    ids = _ids_for(config, index, file_ids, filter_text, stream)
    report = remove_files(
        config, ids, label=label or (f"filter {filter_text}" if filter_text else ""), via=REMOVE_VIA_CLI,
        catalog=index, sink=sink, stream=stream,
    )
    if report.status is RunStatus.OK and report.refused:
        return RunStatus.INCOMPLETE
    return report.status


def run_removed_command(
    config: Config,
    *,
    action: str | None,
    file_ids,
    group: str | None,
    everything: bool,
    yes: bool,
    sink: AuditSink,
    index: HashIndex,
    stream: TextIO,
) -> RunStatus:
    """`photoflow removed`, `removed restore` and `removed delete`: what is in Removed, put back, delete for good.

    With no action, lists every removal with its files. `restore` and
    `delete` take `--ids`, `--removal r<n>|c<n>` or `--all` (exactly one).
    `delete` prints what would go, and where else those bytes exist, and
    deletes only with `--yes`: it is the one command here that cannot be
    taken back, and a scheduled task never runs it.
    """
    from photoflow import remove

    if not isinstance(index, Catalog):
        raise ConfigError("removed needs the SQLite catalog; the configured index is not one")
    if action is None:
        view = remove.removed_view(config, index)
        if not view.groups:
            print(f"nothing is in Removed ({view.folder})", file=stream)
            return RunStatus.OK
        print(f"Removed: {view.files} file(s), {view.bytes} bytes, in {view.folder}", file=stream)
        for entry in view.groups:
            print(f"  {entry.ref}: {entry.label}; {len(entry.file_ids)} file(s), {entry.bytes} bytes; by {entry.who} {entry.when}", file=stream)
            for file_id in entry.file_ids:
                copy = index.copy_by_id(file_id)
                print(f"    file {file_id}: {copy.path if copy is not None else '(no row)'}", file=stream)
        return RunStatus.OK
    chosen = sum(1 for given in (file_ids is not None, group is not None, everything) if given)
    if chosen != 1:
        raise ConfigError(f"removed {action} takes exactly one of --ids, --removal and --all")
    try:
        if action == "restore":
            report = remove.restore_files(
                config, file_ids=file_ids, group=group, everything=everything, catalog=index, sink=sink, stream=stream
            )
            return RunStatus.INCOMPLETE if report.status is RunStatus.OK and report.refused else report.status
        if action == "delete":
            if not yes:
                ids = remove._resolve(index, file_ids=file_ids, group=group, everything=everything)
                print(f"would delete {len(ids)} file(s) for good", file=stream)
                print("nothing was deleted; run it again with --yes to delete", file=stream)
                return RunStatus.OK
            deleted = remove.delete_forever(
                config, file_ids=file_ids, group=group, everything=everything, catalog=index, sink=sink, stream=stream
            )
            return RunStatus.INCOMPLETE if deleted.status is RunStatus.OK and deleted.refused else deleted.status
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    raise ConfigError(f"unknown removed action {action!r}")


def run_videos_command(
    config: Config,
    *,
    action: str | None,
    file_ids,
    previous_root: Path | None,
    sink: AuditSink,
    index: HashIndex,
    stream: TextIO,
) -> RunStatus:
    """`photoflow videos`, `videos move` and `videos put-back`: the videos folder and what belongs in it.

    With no action, prints the videos folder and what a move would do,
    changing nothing. `move` moves every filed video that is not in the
    tree the settings ask for (journaled, one at a time, each verified
    before the original is taken away); `--from DIR` names the videos
    folder the settings held before a change. `put-back --ids` returns
    videos to the path their last such move took them from.
    """
    from photoflow import videos

    if not isinstance(index, Catalog):
        raise ConfigError("videos needs the SQLite catalog; the configured index is not one")
    if previous_root is not None:
        for name, other in (("library_root", config.library_root), ("staging_root", config.staging_root)):
            if _within(Path(other), previous_root) or _within(previous_root, Path(other)):
                raise ConfigError(f"--from {previous_root} overlaps {name} ({other}); name the videos folder the settings held before")
    if action == "move":
        return videos.move_videos(config, catalog=index, sink=sink, stream=stream, previous_root=previous_root).status
    if action == "put-back":
        if not file_ids:
            raise ConfigError("videos put-back needs --ids ID...")
        return videos.put_back(config, tuple(file_ids), catalog=index, sink=sink, stream=stream).status
    plan = videos.plan_moves(config, index, previous_root=previous_root)
    root = plan.videos_root
    print(f"videos folder: {root.as_posix() if root is not None else 'none (videos are filed with the photos)'}", file=stream)
    if root is not None:
        print(f"  Live Photo clips: {'kept with their photo' if config.live_clips_with_photo else 'filed with the videos'}", file=stream)
    print(
        f"  in place {plan.in_place}, Live Photo clips with their photo {plan.clips_staying}, "
        f"to move to the videos folder {plan.to_videos}, to move to the photos folder {plan.to_photos} "
        f"({plan.bytes} bytes; free there {plan.free if plan.free is not None else 'unknown'})",
        file=stream,
    )
    if plan.moves and not plan.available:
        print("  the folder they would move to cannot be reached", file=stream)
    elif plan.moves and not plan.fits:
        print("  there is not enough room for them", file=stream)
    elif plan.moves:
        print("  'photoflow videos move' moves them", file=stream)
    return RunStatus.OK


def run_layout_command(
    config: Config,
    *,
    action: str | None,
    sink: AuditSink,
    index: HashIndex,
    stream: TextIO,
) -> RunStatus:
    """`photoflow layout` and `layout apply`: the folder layout and file names, and the files already filed.

    With no action, prints `[library] folder_layout` and `name_format`,
    what applying them would move, a few of the owner's own files before
    and after, and the earlier layouts, changing nothing. `apply` scans the
    library folder (so files copied in by hand are known), records the
    change when the config differs from what was last applied, and moves
    every file that is not at its path: journaled, one at a time, a rename
    where the drive allows. To go back, set the two keys to an earlier
    pair and apply again.
    """
    from photoflow import reorganize
    from photoflow.naming import layout_caution, show_layout

    if not isinstance(index, Catalog):
        raise ConfigError("layout needs the SQLite catalog; the configured index is not one")
    if action == "apply":
        from photoflow.library_scan import run_library_scan

        run_library_scan(config, sink=sink, catalog=index, stream=None)
        reorganize.note_config(config, index, sink, via="cli")
        return reorganize.reorganize(config, catalog=index, sink=sink, stream=stream).status
    plan = reorganize.plan_moves(config, index)
    print(f"folder layout: {show_layout(config.folder_layout)}", file=stream)
    print(f"file names: {config.name_format}", file=stream)
    caution = layout_caution(config.folder_layout)
    if caution:
        print(f"  note: {caution}", file=stream)
    owed = index.open_layout_change()
    if owed is not None:
        print(f"  a reorganize is not finished ({owed.moved} moved so far)", file=stream)
    print(
        f"  in place {plan.in_place}, to move {len(plan.moves)} ({plan.photos} photos, {plan.videos} videos), "
        f"left where the owner put them {plan.left}",
        file=stream,
    )
    for before, after in plan.samples():
        print(f"    {before}\n      -> {after}", file=stream)
    if plan.moves and not plan.available:
        print("  the photos or videos folder cannot be reached", file=stream)
    elif plan.moves:
        print("  'photoflow layout apply' moves them", file=stream)
    for earlier in reorganize.earlier_layouts(config, index):
        print(f"  earlier: {show_layout(earlier.folder_layout)} with {earlier.name_format} (until {earlier.until[:10]})", file=stream)
    return RunStatus.OK


def run_albums_command(
    config: Config,
    *,
    action: str | None,
    album: str | None,
    new_name: str | None,
    note: str,
    sink: AuditSink,
    index: HashIndex,
    stream: TextIO,
) -> RunStatus | BookYearReport:
    """`photoflow albums [list]`, `albums create NAME`, `albums rename ALBUM NEW_NAME`, `albums delete ALBUM`,
    `albums rebuild-book-years` (slice 16).

    The batch forms (`albums add|remove ALBUM --ids|--filter`) go through
    `run_batch_command` with `ACTION_ALBUM_ADD` or `ACTION_ALBUM_REMOVE`.
    A refusal (no such album, a book year edited by hand, a name taken or
    empty) is a `ConfigError` (exit 1, nothing changed). Reads and writes
    the catalog alone; moves nothing, contacts nobody, needs no session.
    """
    if not isinstance(index, Catalog):
        raise ConfigError("albums needs the SQLite catalog; the configured index is not one")
    try:
        if action == "create":
            assert album is not None
            create_album(album, catalog=index, sink=sink, stream=stream, note=note)
            return RunStatus.OK
        if action == "rename":
            assert album is not None and new_name is not None
            rename_album(album, new_name, catalog=index, sink=sink, stream=stream)
            return RunStatus.OK
        if action == "delete":
            assert album is not None
            delete_album(album, catalog=index, sink=sink, stream=stream)
            return RunStatus.OK
        if action == "rebuild-book-years":
            return rebuild_book_years(config, catalog=index, sink=sink, stream=stream)
    except AlbumError as exc:
        raise ConfigError(str(exc)) from exc
    list_albums(index, stream)
    return RunStatus.OK


def run_faces_command(
    config: Config,
    *,
    action: str | None,
    account_name: str | None,
    refresh: bool = False,
    sink: AuditSink,
    index: HashIndex,
    stream: TextIO,
    engine=None,
    credentials: CredentialStore | None = None,
) -> list[FacesReport] | RunStatus:
    """`photoflow faces [--account NAME] [--refresh]`, `faces download-models`, `faces status` (slice 18).

    The pass runs over one source, or every configured source in order,
    each with its own run row and summary line, only with `[ai] enabled`
    and a faces provider chosen; otherwise it refuses with the reason (exit
    1, nothing written, nothing sent). `download-models` fetches the two
    model files (size stated, hashes checked) into the app data folder and
    saves the local profile; it is the one action here that contacts
    anything, and only the pinned model URLs. `status` prints the models'
    state and the provider the pass would use.
    """
    if not isinstance(index, Catalog):
        raise ConfigError("faces needs the SQLite catalog; the configured index is not one")
    try:
        if action == "download-models":
            print(f"faces: the two face models total about {sum(m.size for m in FACE_MODELS) // 1_000_000} MB and are saved once", file=stream)
            download_models(sink=sink, stream=stream)
            ensure_local_profile(index, sink=sink, stream=stream)
            return RunStatus.OK
        if action == "status":
            status_now = models_status()
            print(f"faces: {status_now.summary}", file=stream)
            choice = choose_profile("faces", ai=config.ai, catalog=index)
            if not config.ai.enabled:
                print("faces: AI is off ([ai] enabled = false); no pass runs", file=stream)
            elif choice.profile is None:
                print(f"faces: no provider: {choice.reason}", file=stream)
            else:
                print(f"faces: provider {choice.profile.name} ({choice.locality}); {choice.reason}", file=stream)
            return RunStatus.OK
        names = [account_name] if account_name is not None else config.source_names()
        reports: list[FacesReport] = []
        store = credentials if credentials is not None else build_credentials(config)
        for name in names:
            source = config.source(name)
            reports.append(
                run_faces(config, account_name=source.name, sink=sink, catalog=index, stream=stream, engine=engine, credentials=store, refresh=refresh)
            )
        return reports
    except FacesError as exc:
        raise ConfigError(f"faces: {exc}") from exc


def run_people_command(
    config: Config,
    *,
    action: str | None,
    person: str | None = None,
    name: str | None = None,
    target: str | None = None,
    face_id: int | None = None,
    all_people: bool = False,
    yes: bool = False,
    show_faces: bool = False,
    face_ids: Sequence[int] | None = None,
    exclude_ids: Sequence[int] | None = None,
    expect: int | None = None,
    record_id: int | None = None,
    limit: int | None = None,
    sink: AuditSink,
    index: HashIndex,
    stream: TextIO,
    interactive: bool | None = None,
    stdin: TextIO | None = None,
) -> RunStatus:
    """`photoflow people ...` the documented contract: the owner's word on faces, the same functions the People page calls.

    `list`, `who`, `show`, `dismissed` and `removed` read. `name FACE
    NAME` names a face and its near twins (a new person, or one already
    named); `yes` and `no FACE PERSON` answer "is this face that person";
    `take-out FACE` takes one face out of its person; `dismiss FACE` and
    `bring-back ID` hide and return a face with its near twins; `rename`
    and `unname` change and remove a name; `merge FROM INTO` folds one
    named person into another; `remove PERSON` or `remove --everyone`
    sets face data aside for thirty days, `restore ID` brings it back and
    `erase ID` deletes it for good now; `undo` puts back the last change.

    `face_ids`, `exclude_ids` and `expect` are the page's: the exact
    faces it showed and the number on its button. Whatever is given, a
    change is refused whole when it would cover more faces than `expect`.
    `remove` and `erase` say the number and ask at a terminal unless
    `yes`. A refusal is a `ConfigError` (exit 1, nothing changed). Reads
    and writes the catalog and the crop cache; moves no photo, contacts
    nobody.
    """
    if not isinstance(index, Catalog):
        raise ConfigError("people needs the SQLite catalog; the configured index is not one")
    settings = faces_config_for(config)

    def confirmed(question: str, command: str) -> bool:
        if yes:
            return True
        interactive_now = stdin_is_interactive() if interactive is None else interactive
        if not interactive_now:
            raise ConfigError(f"{question} Rerun with --yes to confirm: {command}")
        print(f"{question} Type yes to continue: ", file=stream, end="")
        stream.flush()
        return (stdin if stdin is not None else sys.stdin).readline().strip().lower() == "yes"

    try:
        if action in (None, "list"):
            for line in format_people(index, faces=show_faces):
                print(line, file=stream)
            return RunStatus.OK
        if action == "who":
            for line in format_who(index, limit=limit or 21):
                print(line, file=stream)
            return RunStatus.OK
        if action == "show":
            assert face_id is not None
            lead, members = unit_of(index, face_id)
            print(f"face {lead} and {len(members) - 1} just like it: {', '.join(str(member) for member in members)}", file=stream)
            return RunStatus.OK
        if action == "dismissed":
            for line in format_dismissed(index):
                print(line, file=stream)
            return RunStatus.OK
        if action == "removed":
            for line in format_removed(index):
                print(line, file=stream)
            return RunStatus.OK
        if action == "name":
            assert face_id is not None and name is not None
            name_face(face_id, name, catalog=index, sink=sink, stream=stream, only=face_ids, exclude=exclude_ids or (), expect=expect, settings=settings)
            return RunStatus.OK
        if action in ("yes", "no"):
            assert face_id is not None and person is not None
            answer_face(
                face_id, person, yes=action == "yes", catalog=index, sink=sink, stream=stream, only=face_ids, exclude=exclude_ids or (), expect=expect,
                settings=settings,
            )
            return RunStatus.OK
        if action == "take-out":
            assert face_id is not None
            take_out_face(face_id, catalog=index, sink=sink, stream=stream)
            return RunStatus.OK
        if action == "dismiss":
            assert face_id is not None
            dismiss_face(face_id, catalog=index, sink=sink, stream=stream, only=face_ids, expect=expect)
            return RunStatus.OK
        if action == "bring-back":
            assert record_id is not None
            bring_back(record_id, catalog=index, sink=sink, stream=stream)
            return RunStatus.OK
        if action == "rename":
            assert person is not None and name is not None
            rename_person(person, name, catalog=index, sink=sink, stream=stream)
            return RunStatus.OK
        if action == "unname":
            assert person is not None
            unname_person(person, catalog=index, sink=sink, stream=stream, expect=expect)
            return RunStatus.OK
        if action == "merge":
            assert person is not None and target is not None
            merge_people(person, target, catalog=index, sink=sink, stream=stream)
            return RunStatus.OK
        if action == "undo":
            undo_last(catalog=index, sink=sink, stream=stream, record_id=record_id, expect=expect)
            return RunStatus.OK
        if action == "remove":
            if not all_people and person is None:
                raise ConfigError("people remove needs PERSON, or --everyone")
            if all_people:
                count, what, command = index.people_totals().faces, "for every face", "photoflow people remove --everyone --yes"
            else:
                found = resolve_person(index, person)
                count, what, command = found.faces, f"for {found.label}", f"photoflow people remove {found.id} --yes"
            question = (
                f"This removes face data {what}: {count} face(s). No photo is touched, and it can be brought back for "
                f"{REMOVED_KEPT_DAYS} days before it is erased."
            )
            if not confirmed(question, command):
                print("people: nothing removed", file=stream)
                return RunStatus.OK
            remove_face_data(config, catalog=index, sink=sink, stream=stream, person=None if all_people else person, expect=expect)
            return RunStatus.OK
        if action == "restore":
            assert record_id is not None
            restore_removed(record_id, catalog=index, sink=sink, stream=stream)
            return RunStatus.OK
        if action == "erase":
            assert record_id is not None
            waiting = index.removal(record_id)
            if waiting is None:
                raise ConfigError(f"people: no removal {record_id}; photoflow people removed lists them")
            question = f"This erases face data for {waiting.faces} face(s) for good. It cannot be brought back after this."
            if not confirmed(question, f"photoflow people erase {record_id} --yes"):
                print("people: nothing erased", file=stream)
                return RunStatus.OK
            erase_removed(config, record_id, catalog=index, sink=sink, stream=stream, expect=expect)
            return RunStatus.OK
    except FacesError as exc:
        raise ConfigError(f"people: {exc}") from exc
    raise ConfigError(f"unknown people action {action!r}")


def run_ai_command(
    config: Config,
    *,
    action: str | None,
    name: str | None = None,
    provider_type: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
    capabilities: str | None = None,
    cloud: bool = False,
    key_stdin: bool = False,
    kind: str | None = None,
    yes: bool = False,
    sink: AuditSink,
    index: HashIndex,
    stream: TextIO,
    credentials: CredentialStore | None = None,
    interactive: bool | None = None,
    stdin: TextIO | None = None,
) -> RunStatus:
    """`photoflow ai status|authorizations|add|set-key|remove|validate|authorize|revoke` (slice 17).

    A key is read from `--key-stdin` (the first line of stdin), else the
    environment variable `PHOTOFLOW_AI_KEY_<NAME>`, else typed at a
    terminal with no echo; never from the command line, where it would
    sit in the shell's history. `authorize` prints exactly what the
    profile would receive and records the owner's word only after `yes`
    is typed (or `--yes` given, for a script the owner wrote). A refusal
    is a `ConfigError` (exit 1, nothing changed). The catalog is read and
    written; `validate` is the only action that contacts anyone, and only
    the profile's own endpoint.
    """
    if not isinstance(index, Catalog):
        raise ConfigError("ai needs the SQLite catalog; the configured index is not one")
    store = credentials if credentials is not None else build_credentials(config)
    interactive_now = stdin_is_interactive() if interactive is None else interactive
    source = stdin if stdin is not None else sys.stdin

    def read_key(profile_name: str, *, required: bool) -> str | None:
        if key_stdin:
            line = source.readline()
            key = line.strip()
            if not key:
                raise ConfigError("--key-stdin was given but stdin held no key")
            return key
        env_name = "PHOTOFLOW_AI_KEY_" + re.sub(r"[^A-Za-z0-9]", "_", profile_name).upper()
        from_env = os.environ.get(env_name)
        if from_env and from_env.strip():
            return from_env.strip()
        if interactive_now:
            typed = getpass.getpass(f"API key for {profile_name} (not echoed, not stored in the config): ")
            if typed.strip():
                return typed.strip()
            if required:
                raise ConfigError("no key typed; nothing stored")
            return None
        if required:
            raise ConfigError(f"no key given: pipe it with --key-stdin or set {env_name}; a key is never taken on the command line")
        return None

    try:
        if action in (None, "status"):
            for line in format_ai_status(build_ai_status(ai=config.ai, catalog=index, credentials=store)):
                print(line, file=stream)
            return RunStatus.OK
        if action == "authorizations":
            for line in format_authorizations(build_ai_status(ai=config.ai, catalog=index, credentials=store)):
                print(line, file=stream)
            return RunStatus.OK
        assert name is not None
        if action == "add":
            if provider_type is None or model is None:
                raise ConfigError("ai add needs --type and --model")
            caps = tuple(c.strip() for c in (capabilities or "").split(",") if c.strip())
            spec = ProfileSpec(name=name, type=provider_type, model=model, base_url=base_url or "", capabilities=caps, cloud_override=cloud)
            row = add_profile(spec, catalog=index, sink=sink, stream=stream)
            key = read_key(row.name, required=False)
            if key:
                store.set(row.name, key)
                sink.emit("ai.credential.set", {"profile": row.name, "store": store.describe()})
                print(f"ai: key for {row.name} stored in the {store.describe()}", file=stream)
            elif profile_locality(row) == "cloud":
                print(f"ai: no key stored for {row.name}; photoflow ai set-key {row.name} before validating", file=stream)
            return RunStatus.OK
        profile = index.ai_profile_by_name(name)
        if profile is None:
            raise ConfigError(f"no AI profile named {name!r}; photoflow ai status lists them")
        if action == "set-key":
            key = read_key(profile.name, required=True)
            assert key is not None
            store.set(profile.name, key)
            sink.emit("ai.credential.set", {"profile": profile.name, "store": store.describe()})
            print(f"ai: key for {profile.name} stored in the {store.describe()}", file=stream)
            return RunStatus.OK
        if action == "remove":
            remove_profile(profile.name, catalog=index, credentials=store, sink=sink, stream=stream)
            return RunStatus.OK
        if action == "validate":
            result = validate_profile(profile, secret=store.get(profile.name), ai=config.ai, catalog=index, sink=sink, stream=stream)
            return RunStatus.OK if result.ok else RunStatus.INCOMPLETE
        if kind is None or kind not in PAYLOAD_KINDS:
            raise ConfigError(f"ai {action} needs --kind, one of {', '.join(PAYLOAD_KINDS)}")
        if action == "revoke":
            revoke_authorization(profile, kind, via="cli", catalog=index, sink=sink, stream=stream)
            return RunStatus.OK
        if action == "authorize":
            if profile_locality(profile) == "local":
                raise ConfigError(f"{profile.name} is a local profile; nothing it receives leaves this machine, so no authorization is needed")
            wording = authorization_wording(profile, kind)
            print(f"ai: authorizing {profile.name} to receive {kind}. What would be transmitted:", file=stream)
            print(f"  {wording}", file=stream)
            if not yes:
                if not interactive_now:
                    raise ConfigError("no terminal to confirm on; read the wording above and rerun with --yes to record the authorization")
                print("Type yes to record this authorization, anything else to stop: ", file=stream, end="")
                stream.flush()
                answer = source.readline().strip().lower()
                if answer != "yes":
                    print("ai: not authorized; nothing recorded", file=stream)
                    return RunStatus.OK
            grant_authorization(profile, kind, via="cli", catalog=index, sink=sink, stream=stream)
            return RunStatus.OK
    except ProviderError as exc:
        raise ConfigError(str(exc)) from exc
    raise ConfigError(f"unknown ai action {action!r}")


def run_index_command(
    config: Config,
    *,
    action: str | None,
    account_name: str | None,
    refresh: bool,
    sink: AuditSink,
    index: HashIndex,
    stream: TextIO,
    credentials: CredentialStore | None = None,
) -> list[IndexReport] | RunStatus:
    """`photoflow index [--account NAME] [--refresh]`, or `index forget` (slice 19).

    The pass captions and embeds every file of one source, or of every
    configured source in order, behind the slice 17 gate; each source gets
    its own run row and summary line, and the exit code `main` returns is
    the worst of them. With `[ai] enabled = false` the pass does nothing,
    says so and exits 0. `forget` deletes every caption and vector from
    the catalog, audited, and touches nothing else. Reads the thumbnail
    cache and the catalog, writes only the catalog's two index tables,
    moves nothing, needs no session; the only thing it contacts is the
    chosen profile's own endpoint, and only when the gate allows.
    """
    if not isinstance(index, Catalog):
        raise ConfigError("index needs the SQLite catalog; the configured index is not one")
    if action == "forget":
        forget_index(catalog=index, sink=sink, stream=stream, via="cli")
        return RunStatus.OK
    store = credentials if credentials is not None else build_credentials(config)
    names = [account_name] if account_name is not None else config.source_names()
    reports: list[IndexReport] = []
    for name in names:
        source = config.source(name)
        reports.append(
            run_index(config, account_name=source.name, sink=sink, catalog=index, stream=stream, refresh=refresh, credentials=store)
        )
    return reports


def run_search_command(
    config: Config,
    *,
    query: str,
    limit: int | None,
    sink: AuditSink,
    index: HashIndex,
    stream: TextIO,
    credentials: CredentialStore | None = None,
) -> RunStatus:
    """`photoflow search "words" [--limit N]` (slice 19): the Browser's search, printed.

    The same `build_browser` read the window runs, with the words as the
    filter's `query`: the parse as chips, then one line per file with its
    id, its month, its path and why it matched, best match first when the
    semantic layer ranked them, the Browser's order otherwise. The gate is
    asked once when the words are embedded; with AI off nothing is sent.
    """
    if not isinstance(index, Catalog):
        raise ConfigError("search needs the SQLite catalog; the configured index is not one")
    if not query.strip():
        raise ConfigError("search needs some words")
    store = credentials if credentials is not None else build_credentials(config)
    result = build_browser(config, index, BrowserFilter(query=query), sink=sink, credentials=store)
    items = tuple(flatten_cells(result.items))
    assert result.parsed is not None
    reasons = {item.file_id: item.reason for item in items if item.reason}
    for line in format_results(SearchResult(items, result.parsed, ranked=result.ranked, note=result.note, reasons=reasons), limit=limit):
        print(line, file=stream)
    return RunStatus.OK


def run_suggest_command(
    config: Config,
    *,
    action: str | None,
    ids: Sequence[int] | None = None,
    name: str | None = None,
    include_declined: bool = False,
    kind: str | None = None,
    state: str | None = None,
    sink: AuditSink,
    index: HashIndex,
    stream: TextIO,
    credentials: CredentialStore | None = None,
    via: str = "cli",
) -> SuggestReport | RunStatus:
    """`photoflow suggest run | list | accept ID... [--name NAME] | decline ID... | refresh [--declined] | forget` (slice 20).

    `run` cuts the event candidates from time and place and, with AI on
    and a text profile for the `suggest` task, asks for names, tags and
    albums behind the gate; nothing is applied. `accept` and `decline`
    are the owner's answers, one audit line each; an id that is not an
    open suggestion is refused with the reason and the rest still run,
    the exit code `INCOMPLETE`. `refresh` drops the open suggestions (and
    the declined ones with `--declined`) and runs again. `forget` deletes
    the open suggestions, audited, and nothing else. `list` prints every
    suggestion, narrowed by `--kind` and `--state`.
    """
    if not isinstance(index, Catalog):
        raise ConfigError("suggest needs the SQLite catalog; the configured index is not one")
    store = credentials if credentials is not None else build_credentials(config)
    if action == "run":
        return run_suggest(config, catalog=index, sink=sink, stream=stream, credentials=store)
    if action == "refresh":
        return refresh_suggestions(config, catalog=index, sink=sink, stream=stream, include_declined=include_declined, credentials=store, via=via)
    if action == "forget":
        forget_suggestions(catalog=index, sink=sink, stream=stream, via=via)
        return RunStatus.OK
    if action in ("accept", "decline"):
        wanted = list(ids or [])
        if not wanted:
            raise ConfigError(f"suggest {action} needs at least one suggestion id; photoflow suggest list shows them")
        if action == "accept" and name and len(wanted) > 1:
            raise ConfigError("--name names one suggestion; accept one id with it")
        status = RunStatus.OK
        for suggestion_id in wanted:
            try:
                if action == "accept":
                    accept_suggestion(config, suggestion_id=suggestion_id, catalog=index, sink=sink, stream=stream, name=name, via=via)
                else:
                    decline_suggestion(config, suggestion_id=suggestion_id, catalog=index, sink=sink, stream=stream, via=via)
            except SuggestError as exc:
                print(f"suggest {action}: {exc}", file=stream)
                status = RunStatus.INCOMPLETE
        return status
    for line in format_suggestions(index.ai_suggestions(kind=kind, state=state)):
        print(line, file=stream)
    return RunStatus.OK


def run_export_command(
    config: Config,
    *,
    action: str | None,
    book_year: int | None = None,
    albums: Sequence[str] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    include_live_video: bool = False,
    ids: Sequence[int] | None = None,
    sink: AuditSink,
    index: HashIndex,
    stream: TextIO,
) -> RunStatus | ExportReport:
    """`photoflow export plan|run|history|exclude|include` (slice 22).

    `plan` prints what `run` would write and leave out, writing nothing;
    `run` makes the same plan and writes it under the export root
    (`[paths] export_root`); `history` lists the generations; `exclude`
    and `include` set the owner's per-file flag. A refusal (no selection,
    an unknown album or file, an export root inside the library or
    staging) is a `ConfigError` (exit 1, nothing written). Never contacts
    anything and never runs from `sync`.
    """
    if not isinstance(index, Catalog):
        raise ConfigError("export needs the SQLite catalog; the configured index is not one")
    try:
        if action == "history":
            list_history(index, stream, zone=config.period.timezone)
            return RunStatus.OK
        if action in ("exclude", "include"):
            set_excluded(ids or [], action == "exclude", catalog=index, sink=sink, stream=stream)
            return RunStatus.OK
        try:
            first = date.fromisoformat(date_from) if date_from else None
            last = date.fromisoformat(date_to) if date_to else None
        except ValueError as exc:
            raise ConfigError(f"--from and --to take a date as YYYY-MM-DD: {exc}") from exc
        selection = ExportSelection(book_year=book_year, albums=tuple(albums or ()), date_from=first, date_to=last)
        options = ExportOptions(root=export_root_for(config), include_live_video=include_live_video)
        plan = plan_export(selection, options, config=config, catalog=index)
        if action == "run":
            print_plan(plan, stream, files=False)
            return run_export(plan, catalog=index, sink=sink, stream=stream)
        print_plan(plan, stream)
        return RunStatus.OK
    except ExportError as exc:
        if isinstance(exc, ExportRefused):
            sink.emit("export.refused", {"root": export_root_for(config).as_posix(), "reason": str(exc)})
        raise ConfigError(str(exc)) from exc


def run_compare_command(
    config: Config,
    *,
    action: str | None,
    task: str | None = None,
    profiles: str | Sequence[str] | None = None,
    ids: Sequence[int] | None = None,
    run_id: int | None = None,
    max_tokens: int | None = None,
    logprobs: bool = True,
    sink: AuditSink,
    index: HashIndex,
    stream: TextIO,
    credentials: CredentialStore | None = None,
    via: str = "cli",
) -> ComparisonReport | RunStatus:
    """`photoflow compare --task T --profiles a,b --ids ... | list | show [RUN] | accept ID... | decline ID... | forget` (slice 21).

    With no action, runs one comparison: the task over the named profiles
    (two at least) and the targets (file ids for `caption`, event
    suggestion ids for `suggest`), each profile in turn through the gate,
    and prints the table. `show` prints a run's table again (the latest
    when no id is given); `accept` and `decline` are the owner's answers,
    one audit line each; a result that is not an open answer is refused
    with the reason and the rest still run, the exit code `INCOMPLETE`;
    `forget` deletes every run and result, audited; `list` prints the
    runs.
    """
    if not isinstance(index, Catalog):
        raise ConfigError("compare needs the SQLite catalog; the configured index is not one")
    store = credentials if credentials is not None else build_credentials(config)
    if action == "list":
        for line in format_runs(index.comparisons()):
            print(line, file=stream)
        return RunStatus.OK
    if action == "show":
        run = index.comparison(int(run_id)) if run_id is not None else index.latest_comparison()
        if run is None:
            raise ConfigError(f"no comparison run {run_id}; photoflow compare list shows them" if run_id is not None else "no comparisons yet; photoflow compare --task caption --profiles a,b --ids 1,2 runs one")
        for line in format_comparison(run, index.comparison_results(run.id), target_labels(index, run)):
            print(line, file=stream)
        return RunStatus.OK
    if action == "forget":
        forget_comparisons(catalog=index, sink=sink, stream=stream, via=via)
        return RunStatus.OK
    if action in ("accept", "decline"):
        wanted = list(ids or [])
        if not wanted:
            raise ConfigError(f"compare {action} needs at least one result id; photoflow compare show lists them in brackets")
        status = RunStatus.OK
        for result_id in wanted:
            try:
                if action == "accept":
                    accept_result(config, result_id=result_id, catalog=index, sink=sink, stream=stream, via=via)
                else:
                    decline_result(config, result_id=result_id, catalog=index, sink=sink, stream=stream, via=via)
            except CompareError as exc:
                print(f"compare {action}: {exc}", file=stream)
                status = RunStatus.INCOMPLETE
        return status
    if action not in (None, "run"):
        raise ConfigError(f"compare has no action {action!r}; the forms are compare --task T --profiles a,b --ids ..., list, show, accept, decline, forget")
    if not task:
        raise ConfigError(f"compare needs --task, one of {', '.join(COMPARE_TASKS)}")
    if task not in COMPARE_TASKS:
        raise ConfigError(f"compare cannot compare {task!r}; the tasks are {', '.join(COMPARE_TASKS)} (embed is a vector, not something to read)")
    names = [n.strip() for n in profiles.split(",")] if isinstance(profiles, str) else [str(n).strip() for n in (profiles or [])]
    names = [n for n in names if n]
    if len(names) < 2:
        raise ConfigError("compare needs --profiles with at least two saved profile names, comma separated (photoflow ai status lists them)")
    if not ids:
        raise ConfigError("compare needs --ids: file ids for caption (the Browser's inspector shows them), event suggestion ids for suggest (photoflow suggest list --kind event)")
    try:
        report = run_comparison(
            task, names, [int(i) for i in ids], CompareSettings(max_tokens=max_tokens, logprobs=logprobs),
            config=config, catalog=index, sink=sink, stream=stream, credentials=store,
        )
    except CompareError as exc:
        raise ConfigError(str(exc)) from exc
    assert report.run is not None
    for line in format_comparison(report.run, report.results, target_labels(index, report.run)):
        print(line, file=stream)
    return report


def run_batch_command(
    config: Config,
    *,
    action: str,
    value: str | None,
    file_ids: Sequence[int] | None,
    filter_text: str | None,
    sink: AuditSink,
    index: HashIndex,
    stream: TextIO,
) -> BatchReport:
    """The batch forms (slice 14): `review accept --source SRC --ids ...`, `review set --ids ... --date D`,
    `review set --correct ...`, `review undo --ids ...`, `classify set --ids ... --kind K`, each with
    `--filter` in place of `--ids`.

    `--filter` is `key=value,...` over the Browser's own fields
    (`photoflow.browser.BrowserFilter.FIELDS`), resolved against the
    catalog in the Browser's order. The report is printed as one summary
    line and one line per refused or failed file; the exit code is 0 only
    when nothing was refused or failed. A request that cannot run at all
    (no files, a bad word, a bad filter) is a `ConfigError` with nothing
    changed. An `undo` batch given without `--correction` resumes the
    interrupted batch over the same files when there is one, else is
    pinned to the corrections its files carry now; the pins are printed
    first, with the `--correction` form that names them outright.
    """
    if not isinstance(index, Catalog):
        raise ConfigError("a batch needs the SQLite catalog; the configured index is not one")
    if (file_ids is None) == (filter_text is None):
        raise ConfigError("give exactly one of --ids and --filter")
    try:
        if filter_text is not None:
            chosen = parse_filter(filter_text)
            ids: tuple[int, ...] = file_ids_for_filter(config, index, chosen)
            if not ids:
                raise ConfigError(f"no file matches the filter {filter_text!r}; nothing to do")
            print(f"filter {filter_text}: {len(ids)} file{'s' if len(ids) != 1 else ''}", file=stream)
        else:
            assert file_ids is not None
            ids = tuple(file_ids)
        request = validate_request(action, value, ids)
    except BatchError as exc:
        raise ConfigError(str(exc)) from exc
    if request.action == ACTION_UNDO and request.value is None:
        resumed = open_undo_run(index, request) is not None
        request = pin_undo(index, request)
        if request.correction_ids:
            words = " ".join(str(i) for i in request.correction_ids)
            which = f"undoing correction{'s' if len(request.correction_ids) != 1 else ''} {words}"
            if resumed:
                print(f"resuming the batch interrupted earlier: {which}", file=stream)
            else:
                print(f"{which}; to resume this batch after an interruption, rerun it with --correction {words}", file=stream)
    try:
        return run_batch(config, request, catalog=index, sink=sink, stream=stream)
    except BatchError as exc:
        # A refusal of the whole batch before any file (slice 16: the album
        # named is a book year): exit 1, nothing changed.
        raise ConfigError(str(exc)) from exc


def worst_exit_code(
    reports: (
        list[VerifyReport] | list[DatesReport] | list[PlaceReport] | list[LocalReport]
        | list[VariantsReport] | list[ClassifyReport]
    ),
) -> ExitCode:
    """The one code a scheduled task sees for a multi-account verify or dates pass."""
    return max((report.exit_code for report in reports), default=ExitCode.OK)


def run_auth(
    config: Config,
    *,
    account_name: str,
    status_only: bool,
    sink: AuditSink,
    open_source: Callable[..., AssetSource] | None = None,
    password_provider: Callable[[], str | None] | None = None,
    code_prompt: Callable[[], str | None] | None = None,
    stream: TextIO,
    interactive: bool,
) -> RunStatus:
    """Check or establish a session.

    `--status` never prompts, which is what makes it safe to call from a
    scheduled health check. Without it, this is the one interactive command,
    and it is where a human pauses to type the two-factor code off their own
    device. That pause is the design, not an obstacle to be removed.

    A noninteractive invocation still checks the saved session. It supplies no
    code prompt, so an observed challenge stops safely, but a valid saved
    session succeeds without asking a person to sign in again.
    """
    account = config.account(account_name)
    adapter = ICloudAdapter(account, sink)

    resolved_code_prompt = (
        None
        if status_only
        else (
            code_prompt
            if code_prompt is not None
            else (_console_code_prompt if interactive else None)
        )
    )
    resolved_password_provider = (
        password_provider
        if password_provider is not None
        else (
            _interactive_password_provider(account)
            if interactive and not status_only
            else _env_password_provider(account)
        )
    )

    result = adapter.authenticate(
        password_provider=resolved_password_provider,
        code_prompt=resolved_code_prompt,
        open_source=open_source,
    )
    print(f"{account.name}: {result.message}", file=stream)
    if result.ok:
        return RunStatus.OK
    if result.reason is Reason.AUTH_MFA_REQUIRED:
        print(f"Run: photoflow auth --account {account.name}", file=stream)
    return RunStatus.AUTH_REQUIRED


def _console_code_prompt() -> str:
    """Ask the human for the code iCloud just sent to their device.

    Reads from the terminal and nowhere else. There is no config key, no
    environment variable, and no file that can supply this value.
    """
    return input("Two-factor code from your Apple device: ")


def _env_password_provider(account: AccountRef) -> Callable[[], str | None]:
    """Non-interactive password lookup, for unattended runs.

    A trusted session normally means no password is needed at all: upstream
    revalidates the stored session token first. The environment variable
    exists so the scheduled task can recover from an expired token without a
    console, and it is an environment variable rather than a config key
    precisely so that no password is ever written into a file in this repo.
    """
    variable = f"PHOTOFLOW_PASSWORD_{_UNSAFE.sub('_', account.name).upper()}"

    def provider() -> str | None:
        return os.environ.get(variable) or None

    return provider


def _interactive_password_provider(account: AccountRef) -> Callable[[], str | None]:
    env_provider = _env_password_provider(account)

    def provider() -> str | None:
        return env_provider() or getpass.getpass(f"iCloud password for {account.apple_id}: ")

    return provider


# ----------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------


def _add_batch_arguments(
    parser: argparse.ArgumentParser, value_flag: str, value_help: str, *, dest: str | None = None, **value_kwargs
) -> None:
    """The batch forms' shared arguments (slice 14): `--ids`, `--filter`, and the one value for every file."""
    parser.add_argument(
        "--ids",
        type=int,
        nargs="+",
        default=None,
        metavar="ID",
        help="the file ids the batch covers (the Browser's selection, or ids from photoflow review)",
    )
    parser.add_argument(
        "--filter",
        default=None,
        metavar="KEY=VALUE,...",
        help=(
            "instead of --ids, every file the Browser shows under these filters; keys: year, month, media "
            "(photo, video, live), source, state (placed, staging, needs_review, duplicate, damaged, variant, "
            "corrected, set_aside), confidence (high, medium, low, conflict), kind, reason (low, conflict, ambiguous, "
            "unreadable, no_evidence), name, album (an album's name or a book year's label)"
        ),
    )
    kwargs: dict[str, object] = {"dest": dest} if dest else {}
    kwargs.update(value_kwargs)
    parser.add_argument(value_flag, default=None, help=value_help, **kwargs)


def _batch_requested(args: argparse.Namespace) -> bool:
    return getattr(args, "ids", None) is not None or getattr(args, "filter", None) is not None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="photoflow", description="iCloud to OneDrive pipeline")
    parser.add_argument("--version", action="version", version=f"photoflow {__version__}")
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        metavar="PATH",
        help=(
            "also write everything this command prints to PATH, replacing it. The "
            f"windowed PhotoFlow.exe does this on its own, to {OUTPUT_FILE_NAME} in the "
            "configured audit_log_dir, because it has no console to print to."
        ),
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help=(
            "path to the photoflow config. Defaults to "
            f"{describe_config_path()}, which differs between a frozen build "
            "and a source checkout, so it is shown resolved rather than named."
        ),
    )
    parser.add_argument(
        "--log-level",
        choices=LOG_LEVELS,
        default=None,
        help=(
            "how much the audit log (photoflow.jsonl) says for this command, over the "
            "config's [logging] level. normal leaves out the per-item lines that only "
            "say nothing happened; detailed writes every line, for debugging."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    auth = subparsers.add_parser("auth", help="check or establish an iCloud session")
    auth.add_argument("--account", required=True)
    auth.add_argument(
        "--status",
        action="store_true",
        help="report session health without prompting for anything",
    )

    download = subparsers.add_parser("download", help="download one period into staging")
    download.add_argument("--account", required=True)
    download.add_argument(
        "--period",
        help=(
            "YYYY-MM, YYYY-MM..YYYY-MM, book-year:YYYY, range:YYYY-MM-DD..YYYY-MM-DD (both days included), "
            "all, this-book-year, this-month, last-month, or since-last-sync. "
            "Defaults to the configured period.default."
        ),
    )
    download.add_argument(
        "--limit",
        type=int,
        help="stop downloading after N assets. Enumeration still covers the whole period.",
    )
    download.add_argument(
        "--full-inventory",
        action="store_true",
        help=(
            "diagnostic: emit a per-asset record for every asset in the library, "
            "including those outside the period. Off by default. Phase 1b's "
            "corpus analysis needs this; ordinary runs do not."
        ),
    )

    import_local = subparsers.add_parser(
        "import-local",
        help=(
            "walk one configured local folder, hash every photo and video, record each "
            "in the catalog and copy it into staging; the folder itself is only read"
        ),
    )
    import_local.add_argument("--source", required=True, help="a [[local_sources]] name")
    import_local.add_argument(
        "--full-hash",
        action="store_true",
        help=(
            "hash every photo and video again instead of using the fast path: "
            "without it, a file whose size and mtime match the last scan is "
            "skipped without being read."
        ),
    )

    duplicates = subparsers.add_parser(
        "duplicates",
        help=(
            "list every group of identical files recorded from more than one source "
            "asset, with where each copy is; contacts nothing"
        ),
    )
    duplicates.add_argument(
        "--source",
        default=None,
        help="only groups involving this account or local source. Defaults to every group.",
    )

    local_only = subparsers.add_parser(
        "local-only",
        help="list what one local source holds that no iCloud account's copy matches; contacts nothing",
    )
    local_only.add_argument("--source", required=True, help="a [[local_sources]] name")

    verify = subparsers.add_parser(
        "verify",
        help=(
            "re-hash every recorded file against the catalog and report ok, "
            "missing, modified and unrecorded; changes nothing without --repair"
        ),
    )
    verify.add_argument(
        "--account",
        default=None,
        help=(
            "one configured account or local source. Defaults to every configured source, "
            "in config order."
        ),
    )
    verify.add_argument(
        "--repair",
        action="store_true",
        help=(
            "re-stage missing and modified files from iCloud where the inventory "
            "still lists the source asset. A modified copy is moved aside into "
            "the quarantine folder inside the staging root first, never overwritten. "
            "Unrecorded files are reported only."
        ),
    )

    dates = subparsers.add_parser(
        "dates",
        help=(
            "read EXIF, QuickTime and iCloud dates for every staged file not yet "
            "decided and record one date with its confidence; places nothing, "
            "contacts nothing"
        ),
    )
    dates.add_argument(
        "--account",
        default=None,
        help=(
            "one configured account or local source. Defaults to every configured source, "
            "in config order."
        ),
    )

    place = subparsers.add_parser(
        "place",
        help=(
            "move every staged file with a high or medium confidence date into the "
            "managed library by year and month (journaled copy, re-hash, record, "
            "delete); hold the rest for review; contacts nothing"
        ),
    )
    place.add_argument(
        "--account",
        default=None,
        help=(
            "one configured account or local source. Defaults to every configured source, "
            "in config order."
        ),
    )
    place.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "report what would be placed, held or left pending; move nothing, journal "
            "nothing and hold nothing (the catalog is opened as for every command, and "
            "the audit log records every outcome)"
        ),
    )

    thumbnails = subparsers.add_parser(
        "thumbnails",
        help=(
            "make the grid and preview thumbnails for every recorded file that has none "
            "yet (the cache beside the catalog); resumable, contacts nothing"
        ),
    )
    thumbnails.add_argument(
        "--account",
        default=None,
        help=(
            "one configured account or local source. Defaults to every configured source, "
            "in config order."
        ),
    )

    variants = subparsers.add_parser(
        "variants",
        help=(
            "compute a perceptual hash from each file's grid thumbnail and group the files "
            "that are one picture at another size, quality or format (variant groups, "
            "a suggestion with the evidence; nothing moves); resumable, contacts nothing"
        ),
    )
    variants.add_argument(
        "--account",
        default=None,
        help=(
            "one configured account or local source to hash. The grouping covers every "
            "source. Defaults to every configured source, in config order."
        ),
    )

    classify = subparsers.add_parser(
        "classify",
        help=(
            "judge each file a photo, a screenshot, a document or unknown from its pixel size, "
            "its container, its EXIF camera facts, its name and its thumbnail, with the evidence; "
            "no AI provider, nothing moves; 'classify set ID KIND' records your own word "
            "(KIND: photo, screenshot, document, unknown, or auto to withdraw it); resumable, contacts nothing"
        ),
    )
    classify.add_argument(
        "--account",
        default=None,
        help="one configured account or local source to judge. Defaults to every configured source, in config order.",
    )
    classify_actions = classify.add_subparsers(dest="classify_action")
    classify_set = classify_actions.add_parser(
        "set",
        help=(
            "this file is a KIND, whatever the pass judged; or, as a batch, 'classify set --kind KIND "
            "--ids ID...' or '--filter KEY=VALUE,...' for many files at once"
        ),
    )
    classify_set.add_argument("id", type=int, nargs="?", help="the file id shown in the inspector or by the audit log")
    classify_set.add_argument("kind", nargs="?", help="photo, screenshot, document, unknown, or auto to withdraw your word")
    _add_batch_arguments(
        classify_set, "--kind", "the kind for every file in the batch (photo, screenshot, document)", dest="batch_kind",
    )

    review = subparsers.add_parser(
        "review",
        help=(
            "list the files held for review with their candidate dates; "
            "'review set ID DATE' or 'review accept ID SOURCE' records your answer "
            "and the next place run moves the file, or corrects and moves a file already "
            "in the library; 'review undo ID' reverses such a correction"
        ),
    )
    review.add_argument(
        "--account",
        default=None,
        help="one configured account or local source for the listing. Defaults to every source.",
    )
    review_actions = review.add_subparsers(dest="review_action")
    review_set = review_actions.add_parser(
        "set",
        help=(
            "this file was taken on DATE (ISO 8601); or, as a batch, 'review set --date DATE --ids ID...' "
            "or '--filter KEY=VALUE,...' answers for every held file at once (with --correct, corrects "
            "every placed file instead)"
        ),
    )
    review_set.add_argument("id", type=int, nargs="?", help="the file id shown by photoflow review")
    review_set.add_argument("date", nargs="?", help="ISO 8601, for example 2025-04-12 or 2025-04-12T14:03:22-05:00")
    _add_batch_arguments(review_set, "--date", "the date for every file in the batch (ISO 8601)", dest="batch_date")
    review_set.add_argument(
        "--correct",
        action="store_true",
        help="the batch corrects placed files (the slice 12 path, journaled and reversible) instead of answering held ones",
    )
    review_accept = review_actions.add_parser(
        "accept",
        help=(
            "one of the listed candidate dates is right; or, as a batch, 'review accept --source SRC "
            "--ids ID...' or '--filter KEY=VALUE,...' accepts that source's candidate for every held file"
        ),
    )
    review_accept.add_argument("id", type=int, nargs="?", help="the file id shown by photoflow review")
    review_accept.add_argument(
        "source",
        nargs="?",
        help="the candidate's source (exif, quicktime, icloud_asset_date, filename, filesystem), or source:key",
    )
    _add_batch_arguments(
        review_accept, "--source", "the candidate source every file in the batch accepts (exif, quicktime, icloud_asset_date, filesystem, filename)",
        dest="batch_source",
    )
    review_undo = review_actions.add_parser(
        "undo",
        help=(
            "put back the date a placed file had before you corrected it, and move it back; or, as a batch, "
            "'review undo --ids ID...' or '--filter KEY=VALUE,...' undoes the correction every selected file carries"
        ),
    )
    review_undo.add_argument("id", type=int, nargs="?", help="the file id shown in the inspector or by the audit log")
    _add_batch_arguments(
        review_undo, "--correction",
        "the correction ids the batch undoes, as the first run printed them; given when resuming an interrupted "
        "batch so a file it already restored is not undone a second time. Without it, the batch undoes the "
        "correction each file carries now",
        dest="batch_correction", nargs="+", type=int, metavar="ID",
    )

    consolidate = subparsers.add_parser(
        "consolidate",
        help=(
            "keep one copy of a duplicate or variant group and move the other library copies into "
            "<library>/set-aside/<date>/ through the journal, reversibly; never runs on its own, deletes nothing. "
            "'consolidate --group ID --keep FILE_ID' for one group; '--accept-suggested --ids ID...' or "
            "'--filter KEY=VALUE,...' keeps the suggested keeper of every group the files belong to; "
            "'consolidate undo GROUP_ID' puts a group's copies back; with nothing, lists what is in effect"
        ),
    )
    consolidate.add_argument("--group", default=None, metavar="ID", help="the group: v<n> for a variant group, d<hex> for a duplicate group (the inspector shows it)")
    consolidate.add_argument("--keep", type=int, default=None, metavar="FILE_ID", help="the file id to keep; every other library copy in the group is set aside")
    consolidate.add_argument(
        "--accept-suggested",
        action="store_true",
        help="the batch form: keep the suggested keeper of every group the files named by --ids or --filter belong to",
    )
    consolidate.add_argument("--ids", type=int, nargs="+", default=None, metavar="ID", help="with --accept-suggested: the selected file ids")
    consolidate.add_argument(
        "--filter",
        default=None,
        metavar="KEY=VALUE,...",
        help="with --accept-suggested: instead of --ids, every file the Browser shows under these filters (state=duplicate, state=variant, ...)",
    )
    consolidate_actions = consolidate.add_subparsers(dest="consolidate_action")
    consolidate_undo = consolidate_actions.add_parser(
        "undo", help="put every copy this group's consolidation set aside back to its library path, through the journal"
    )
    consolidate_undo.add_argument("group_id", help="the group id (v<n> or d<hex>), or c<n> for a consolidation id")

    remove_parser = subparsers.add_parser(
        "remove",
        help=(
            "take files out of the library into Removed: a journaled move, nothing deleted, and "
            "'removed restore' puts them back. --ids ID... or --filter KEY=VALUE,... (kind=screenshot,year=2025)"
        ),
    )
    remove_parser.add_argument("--ids", type=int, nargs="+", default=None, metavar="ID", help="the file ids to remove")
    remove_parser.add_argument("--filter", default=None, metavar="KEY=VALUE,...", help="instead of --ids, every file the Browser shows under these filters")
    remove_parser.add_argument("--label", default="", help="your words for this removal, shown in the Removed list")

    removed_parser = subparsers.add_parser(
        "removed",
        help=(
            "what is in Removed. With nothing, lists it by removal; 'removed restore' puts files back where they "
            "were; 'removed delete --yes' deletes them for good (the Recycle Bin on Windows)"
        ),
    )
    removed_actions = removed_parser.add_subparsers(dest="removed_action")
    for name, words in (
        ("restore", "put removed files back at the path they left, through the journal"),
        ("delete", "delete removed files for good; prints what would go unless --yes is given"),
    ):
        sub = removed_actions.add_parser(name, help=words)
        sub.add_argument("--ids", type=int, nargs="+", default=None, metavar="ID", help="file ids in Removed")
        sub.add_argument("--removal", default=None, metavar="REF", help="one removal (r<n>) or one duplicate consolidation (c<n>), as the listing names it")
        sub.add_argument("--all", action="store_true", help="everything in Removed")
        if name == "delete":
            sub.add_argument("--yes", action="store_true", help="really delete; without it nothing is deleted")

    videos_parser = subparsers.add_parser(
        "videos",
        help=(
            "the videos folder ([paths] videos_root). With nothing, says what a move would do; 'videos move' moves "
            "every filed video to the tree the settings ask for; 'videos put-back --ids' returns some"
        ),
    )
    videos_actions = videos_parser.add_subparsers(dest="videos_action")
    videos_move = videos_actions.add_parser("move", help="move the filed videos that are not in the tree the settings ask for")
    videos_move.add_argument("--from", dest="previous_root", type=Path, default=None, metavar="DIR", help="the videos folder the settings named before a change")
    videos_back = videos_actions.add_parser("put-back", help="return videos to the path their last move between the trees took them from")
    videos_back.add_argument("--ids", type=int, nargs="+", default=None, metavar="ID", help="the video file ids")

    layout_parser = subparsers.add_parser(
        "layout",
        help=(
            "the folder layout and file names ([library] folder_layout and name_format). With nothing, says what "
            "applying them would move; 'layout apply' moves every filed photo and video to the path they give it"
        ),
    )
    layout_actions = layout_parser.add_subparsers(dest="layout_action")
    layout_actions.add_parser("apply", help="move every filed photo and video that is not at the path the layout and name format give it")

    albums = subparsers.add_parser(
        "albums",
        help=(
            "virtual albums and book years (slice 16): collections in the catalog that move no file. "
            "'albums' or 'albums list' lists them (book years first); 'albums create NAME'; "
            "'albums add ALBUM --ids ID... | --filter KEY=VALUE,...' (the album is created when there is none); "
            "'albums remove ALBUM --ids|--filter'; 'albums rename ALBUM NEW_NAME'; 'albums delete ALBUM' "
            "(its memberships go, no file is touched); 'albums rebuild-book-years' makes one book_year album per "
            "year from every file's chosen date and [period] book_year_start_month and book_year_start_day (sync runs it after place)"
        ),
    )
    albums_actions = albums.add_subparsers(dest="albums_action")
    albums_actions.add_parser("list", help="every album with its file count, book years first")
    albums_create = albums_actions.add_parser("create", help="a new album of yours, empty")
    albums_create.add_argument("name", help="the album's name")
    albums_create.add_argument("--note", default="", help="a note kept with the album")
    albums_add = albums_actions.add_parser(
        "add", help="put the files named by --ids or --filter in ALBUM, created when there is none of that name"
    )
    albums_add.add_argument("album", help="the album's name, or #<id>")
    albums_add.add_argument("--ids", type=int, nargs="+", default=None, metavar="ID", help="the file ids (the Browser's selection)")
    albums_add.add_argument(
        "--filter", default=None, metavar="KEY=VALUE,...",
        help="instead of --ids, every file the Browser shows under these filters (the keys 'review set --help' lists)",
    )
    albums_remove = albums_actions.add_parser("remove", help="take the files named by --ids or --filter out of ALBUM")
    albums_remove.add_argument("album", help="the album's name, or #<id>")
    albums_remove.add_argument("--ids", type=int, nargs="+", default=None, metavar="ID", help="the file ids (the Browser's selection)")
    albums_remove.add_argument(
        "--filter", default=None, metavar="KEY=VALUE,...",
        help="instead of --ids, every file the Browser shows under these filters (album=NAME names the album's own members)",
    )
    albums_rename = albums_actions.add_parser("rename", help="give one of your albums a new name")
    albums_rename.add_argument("album", help="the album's name, or #<id>")
    albums_rename.add_argument("new_name", help="the new name")
    albums_delete = albums_actions.add_parser("delete", help="delete one of your albums and its memberships; no file is touched")
    albums_delete.add_argument("album", help="the album's name, or #<id>")
    albums_actions.add_parser(
        "rebuild-book-years",
        help="one book_year album per year from every file's chosen date and [period] book_year_start_month and book_year_start_day; idempotent",
    )

    ai = subparsers.add_parser(
        "ai",
        help=(
            "AI provider profiles and the authorization gate (slice 17): 'ai status' shows every profile, its locality "
            "(local or cloud), validation, authorizations and the provider each task would use; 'ai add NAME --type "
            "openai|anthropic|openai_compatible --model M [--base-url URL] [--capabilities text,vision,embeddings,face] "
            "[--cloud] [--key-stdin]'; 'ai set-key NAME' stores the key in the OS keyring (never the config); 'ai validate "
            "NAME' asks the endpoint the smallest possible questions and never sends an image; 'ai authorize NAME --kind "
            "metadata|thumbnail|crop|full_image' shows exactly what would be transmitted and records your word; 'ai revoke'; "
            "'ai authorizations' lists every one recorded; 'ai remove NAME'. AI is off until [ai] enabled = true."
        ),
    )
    ai_actions = ai.add_subparsers(dest="ai_action")
    ai_actions.add_parser("status", help="profiles, locality, validation, authorizations and the per-task choice")
    ai_actions.add_parser("authorizations", help="every authorization ever recorded, with its time and wording")
    ai_add = ai_actions.add_parser("add", help="save a provider profile (the key goes to the OS keyring, not the config)")
    ai_add.add_argument("name", help="the profile's name, one word")
    ai_add.add_argument("--type", dest="provider_type", required=True, choices=PROVIDER_TYPES, help="the provider type")
    ai_add.add_argument("--model", required=True, help="the model identifier")
    ai_add.add_argument("--base-url", default=None, help="the endpoint; required for openai_compatible, defaulted for the others")
    ai_add.add_argument("--capabilities", default=None, help=f"comma-separated declared capabilities from {', '.join(CAPABILITIES)}")
    ai_add.add_argument("--cloud", action="store_true", help="mark the profile cloud whatever its address says (never the reverse)")
    ai_add.add_argument("--key-stdin", action="store_true", help="read the API key from the first line of stdin")
    ai_key = ai_actions.add_parser("set-key", help="store or replace the profile's API key in the OS keyring")
    ai_key.add_argument("name")
    ai_key.add_argument("--key-stdin", action="store_true", help="read the API key from the first line of stdin")
    ai_remove = ai_actions.add_parser("remove", help="delete a profile and its stored key; its authorizations stay, revoked")
    ai_remove.add_argument("name")
    ai_validate = ai_actions.add_parser("validate", help="check connectivity and the declared capabilities with a text ping")
    ai_validate.add_argument("name")
    ai_authorize = ai_actions.add_parser("authorize", help="record your authorization for a cloud profile to receive one payload kind")
    ai_authorize.add_argument("name")
    ai_authorize.add_argument("--kind", required=True, choices=PAYLOAD_KINDS, help="what may be transmitted")
    ai_authorize.add_argument("--yes", action="store_true", help="record without the terminal prompt (you have read the wording)")
    ai_revoke = ai_actions.add_parser("revoke", help="revoke an authorization; the record stays")
    ai_revoke.add_argument("name")
    ai_revoke.add_argument("--kind", required=True, choices=PAYLOAD_KINDS)

    faces = subparsers.add_parser(
        "faces",
        help=(
            "face detection and matching, local first: 'faces' runs the pass over every source (or --account NAME) "
            "only with [ai] enabled = true and a faces provider chosen, finding faces in each file's preview thumbnail with "
            "the local YuNet and SFace models through onnxruntime, caching a small crop per face beside the thumbnails and "
            "matching each face to its near twins (nothing is a name until you give it on the People page or "
            "with 'photoflow people'); '--refresh' scans every file again under the current model, keeping your answers; "
            "'faces download-models' fetches the two model files (about 38 MB, hashes checked) into the app data folder "
            "and saves the local profile; 'faces status' shows the models and the provider. Faces always run on this PC with "
            "the built-in models; no outside provider is used."
        ),
    )
    faces.add_argument("--account", default=None, help="one account or local source; default every source")
    faces.add_argument("--refresh", action="store_true", help="scan every file again under the current model, carrying your approvals over")
    faces_actions = faces.add_subparsers(dest="faces_action")
    faces_actions.add_parser("download-models", help="fetch the two face models (about 38 MB) once, verify their hashes, save the local profile")
    faces_actions.add_parser("status", help="the models' state and the provider the pass would use; contacts nothing")

    people = subparsers.add_parser(
        "people",
        help=(
            "the people you named and the faces still to name: 'people' or 'people list [--faces]' lists the named "
            "people; 'people who' lists the faces offered first with how many are just like each; 'people show FACE' lists a face's "
            "near twins; 'people name FACE NAME' names a face and its near twins (a new person, or one you already named); "
            "'people yes|no FACE PERSON' answers whether a face is that person ('--except FACE...' leaves near twins out of a name "
            "or an answer); 'people take-out FACE' takes one face out of its "
            "person; 'people dismiss FACE' hides a face and its near twins and 'people bring-back ID' returns them ('people "
            "dismissed' lists them); 'people rename PERSON NAME'; 'people unname PERSON' removes a name; 'people merge FROM INTO'; "
            "'people remove PERSON' or 'people remove --everyone' sets face data aside for thirty days, 'people restore ID' brings it "
            "back, 'people erase ID' deletes it for good now ('people removed' lists what is waiting); 'people undo' puts back the "
            "last change. PERSON is an id, #id or a name; FACE is a face id. No photo moves and nothing is sent."
        ),
    )
    people_actions = people.add_subparsers(dest="people_action")
    people_list = people_actions.add_parser("list", help="every named person with their face count")
    people_list.add_argument("--faces", action="store_true", help="also list each face with its file")
    people_who = people_actions.add_parser("who", help="the faces offered first: each with how many are just like it")
    people_who.add_argument("--limit", type=int, default=21, help="how many to list (default 21)")
    people_show = people_actions.add_parser("show", help="a face and the faces just like it")
    people_show.add_argument("face_id", type=int, metavar="FACE")
    people_name = people_actions.add_parser("name", help="name a face and its near twins; nothing looser is touched")
    people_name.add_argument("face_id", type=int, metavar="FACE")
    people_name.add_argument("name", help="the name: a new one, or one you already gave")
    people_name.add_argument("--expect", type=int, default=None, help="refuse if this would name more faces than this number")
    people_name.add_argument("--except", dest="exclude_ids", type=int, nargs="+", default=None, metavar="FACE", help="near twins that are not this person: left unnamed")
    for word, text in (("yes", "this face and its near twins are that person"), ("no", "they are not that person; never ask about that person again")):
        answer = people_actions.add_parser(word, help=text)
        answer.add_argument("face_id", type=int, metavar="FACE")
        answer.add_argument("person", help="the person: an id, #id or their name")
        answer.add_argument("--expect", type=int, default=None, help="refuse if this would cover more faces than this number")
        answer.add_argument("--except", dest="exclude_ids", type=int, nargs="+", default=None, metavar="FACE", help="near twins the answer does not cover")
    people_take_out = people_actions.add_parser("take-out", help="one face is not the person it was put with")
    people_take_out.add_argument("face_id", type=int, metavar="FACE")
    people_dismiss = people_actions.add_parser("dismiss", help="not someone to keep track of: hide a face and its near twins; nothing is deleted")
    people_dismiss.add_argument("face_id", type=int, metavar="FACE")
    people_dismiss.add_argument("--expect", type=int, default=None, help="refuse if this would dismiss more faces than this number")
    people_actions.add_parser("dismissed", help="what was dismissed, each with the id that brings it back")
    people_bring_back = people_actions.add_parser("bring-back", help="return the faces dismissed together")
    people_bring_back.add_argument("record_id", type=int, metavar="ID")
    people_rename = people_actions.add_parser("rename", help="give a named person another name")
    people_rename.add_argument("person")
    people_rename.add_argument("name")
    people_unname = people_actions.add_parser("unname", help="remove a name: the person's faces are unnamed again; nothing is deleted")
    people_unname.add_argument("person")
    people_merge = people_actions.add_parser("merge", help="two names were one person: move every face of FROM into INTO")
    people_merge.add_argument("person", metavar="FROM")
    people_merge.add_argument("target", metavar="INTO")
    people_actions.add_parser("undo", help="put back the last change made to the people")
    people_remove = people_actions.add_parser("remove", help="set face data aside for thirty days, then erase it: one person's, or everything with --everyone")
    people_remove.add_argument("person", nargs="?", default=None, help="the person whose face data to remove")
    people_remove.add_argument("--everyone", dest="all_people", action="store_true", help="remove every face, person and answer")
    people_remove.add_argument("--yes", action="store_true", help="do not ask at the terminal")
    people_actions.add_parser("removed", help="removed face data still waiting to be erased")
    people_restore = people_actions.add_parser("restore", help="bring removed face data back")
    people_restore.add_argument("record_id", type=int, metavar="ID")
    people_erase = people_actions.add_parser("erase", help="erase removed face data for good, now")
    people_erase.add_argument("record_id", type=int, metavar="ID")
    people_erase.add_argument("--yes", action="store_true", help="do not ask at the terminal")
    index_cmd = subparsers.add_parser(
        "index",
        help=(
            "the semantic index (slice 19): a short caption per photo from the vision model the caption task "
            "uses (the grid thumbnail is what is sent, never the original) and a text embedding of each caption "
            "plus the file's catalog words, both behind the authorization gate; resumable, sync runs it last. "
            "With [ai] enabled = false it does nothing. 'index forget' deletes every caption and vector."
        ),
    )
    index_cmd.add_argument("--account", default=None, help="one account or local source; default every configured source")
    index_cmd.add_argument("--refresh", action="store_true", help="make every caption and embedding again, whatever is stored")
    index_actions = index_cmd.add_subparsers(dest="index_action")
    index_actions.add_parser("forget", help="delete every caption and embedding from the catalog; audited; nothing else is touched")

    search = subparsers.add_parser(
        "search",
        help=(
            "find photos by words (slice 19): years, months, 'last summer', Christmas, screenshot, video, "
            "duplicates, needs review, low confidence, a source, an album, a book year, an approved person's "
            "name, and plain words over file names, albums, people and captions; with AI on and an index built, "
            "the plain words rank by meaning. Prints the parse, then every match with its id and reason."
        ),
    )
    search.add_argument("query", help="the words, as you would type them in the Browser's search box")
    search.add_argument("--limit", type=int, default=None, help="print at most this many matches")

    suggest = subparsers.add_parser(
        "suggest",
        help=(
            "event suggestions and approval-based tags and albums (slice 20): 'suggest run' cuts event candidates "
            "from every placed file's time and GPS position ([suggest] event_gap_hours, event_distance_km, "
            "min_event_files) and, with [ai] enabled and a text profile for the suggest task, asks it for a name "
            "per event, up to five tags per captioned photo and album proposals, sending dates, counts, location "
            "words, captions and approved people's names and never a file name or image; nothing is applied. "
            "'suggest list [--kind event|tag|album] [--state suggested|accepted|declined]'; 'suggest accept ID... "
            "[--name NAME]' makes the event album, the tag row or your album; 'suggest decline ID...' records a no "
            "that is never suggested again; 'suggest refresh [--declined]' drops the open suggestions and runs again; "
            "'suggest forget' deletes the open suggestions and nothing else"
        ),
    )
    suggest_actions = suggest.add_subparsers(dest="suggest_action")
    suggest_actions.add_parser("run", help="the event candidates, then (AI on) names, tags and albums behind the gate")
    suggest_list = suggest_actions.add_parser("list", help="every suggestion with its id, kind, state, text, maker and time")
    suggest_list.add_argument("--kind", default=None, choices=("event", "tag", "album"))
    suggest_list.add_argument("--state", default=None, choices=("suggested", "accepted", "declined"))
    suggest_accept = suggest_actions.add_parser("accept", help="apply suggestions: an event album, a tag, or an album of yours")
    suggest_accept.add_argument("ids", type=int, nargs="+", metavar="ID", help="the suggestion ids (suggest list shows them)")
    suggest_accept.add_argument("--name", default=None, help="the name to accept one event or album under (an unnamed event needs one)")
    suggest_decline = suggest_actions.add_parser("decline", help="record your no; a declined suggestion is not shown again")
    suggest_decline.add_argument("ids", type=int, nargs="+", metavar="ID", help="the suggestion ids")
    suggest_refresh = suggest_actions.add_parser("refresh", help="drop the open suggestions and run again; accepted ones stay")
    suggest_refresh.add_argument("--declined", action="store_true", help="drop the declined ones too, so they may be suggested again")
    suggest_actions.add_parser("forget", help="delete every open suggestion; audited; accepted albums and tags stay")

    coverage = subparsers.add_parser(
        "coverage",
        help=(
            "iCloud coverage (slices 24 and 25): which files are verified present in iCloud account A, B or both, "
            "verified absent (only after a complete, current walk of every account and every asset hashed), unknown, "
            "or waiting on a sign-in. 'coverage report [--list]' reads the catalog and talks to nobody; 'coverage hash "
            "--account NAME' walks the account and downloads each original not yet hashed, only to take its SHA-256 "
            "(kept: the hash; not kept: the bytes). Nothing is uploaded"
        ),
    )
    coverage_actions = coverage.add_subparsers(dest="coverage_action", required=False)
    coverage_report_form = coverage_actions.add_parser("report", help="coverage by book year and account (the default)")
    coverage_report_form.add_argument("--list", dest="listing", action="store_true", help="also list each file not verified in iCloud")
    coverage_report_form.add_argument("--limit", type=int, default=None, metavar="N", help="with --list, show at most N files (default 200, 0 for all)")
    coverage_hash = coverage_actions.add_parser("hash", help="walk one account and hash each original not yet known")
    coverage_hash.add_argument("--account", required=True, metavar="NAME", help="an [[accounts]] name")
    coverage_hash.add_argument("--limit", type=int, default=None, metavar="N", help="hash at most N assets this pass; the next pass resumes")

    export = subparsers.add_parser(
        "export",
        help=(
            "the Shutterfly export (slice 22): derived copies of a book year or of albums and events under [paths] "
            "export_root, the library untouched. 'export plan --book-year YEAR [--albums A ...] [--from DATE --to DATE] "
            "[--include-live-video]' lists what goes, what is excluded and why, the counts and bytes, writing nothing; "
            "'export run ...' writes it (HEIC to JPEG, every copy verified, a manifest per folder) and is safe to rerun; "
            "'export history'; 'export exclude|include --ids ID...' marks files to leave out of exports. The upload "
            "itself stays manual"
        ),
    )
    export_actions = export.add_subparsers(dest="export_action", required=True)
    for word, words in (
        ("plan", "what an export would write and leave out, and why; nothing is written"),
        ("run", "make the plan and write it under the export root; rerunning skips files already there"),
    ):
        export_form = export_actions.add_parser(word, help=words)
        export_form.add_argument("--book-year", type=int, default=None, metavar="YEAR", help="the book year that starts in YEAR ([period] book_year_start_month and book_year_start_day)")
        export_form.add_argument("--albums", nargs="+", default=None, metavar="ALBUM", help="albums or events by name or #<id>; with --book-year, each cut to that year")
        export_form.add_argument("--from", dest="date_from", default=None, metavar="YYYY-MM-DD", help="only files taken on or after this day")
        export_form.add_argument("--to", dest="date_to", default=None, metavar="YYYY-MM-DD", help="only files taken on or before this day")
        export_form.add_argument("--include-live-video", action="store_true", help="export Live Photo video halves too (left out by default)")
    export_actions.add_parser("history", help="every export generation, newest first")
    for word, words in (("exclude", "leave these files out of every export"), ("include", "put these files back into exports")):
        flag_form = export_actions.add_parser(word, help=words)
        flag_form.add_argument("--ids", type=int, nargs="+", required=True, metavar="ID", help="the file ids (the Browser's selection)")

    compare = subparsers.add_parser(
        "compare",
        help=(
            "compare providers and models on one task (slice 21): 'compare --task caption|suggest --profiles a,b --ids ...' "
            "runs the task over the named profiles (two at least) and the targets (file ids for caption, event suggestion ids "
            "for suggest), each profile in turn through the authorization gate, and prints a table per target with each "
            "model's output, time, reported usage and confidence (only when the provider reports one; otherwise 'not "
            "reported'); every result is a suggestion. 'compare show [RUN]' prints a run again; 'compare accept ID...' makes a "
            "caption the file's caption or an event name the accepted event; 'compare decline ID...' records a no; "
            "'compare list'; 'compare forget' deletes every run and result"
        ),
    )
    compare.add_argument("--task", default=None, choices=COMPARE_TASKS, help="the task to compare: caption over photos, suggest (event names) over event candidates")
    compare.add_argument("--profiles", default=None, help="two or more saved profile names, comma separated")
    compare.add_argument("--ids", default=None, help="the targets, comma separated: file ids for caption, event suggestion ids for suggest")
    compare.add_argument("--max-tokens", type=int, default=None, dest="max_tokens", help="the token limit every model is given; default the task's own")
    compare.add_argument("--no-logprobs", action="store_true", dest="no_logprobs", help="do not ask OpenAI-shaped providers for token logprobs")
    compare_actions = compare.add_subparsers(dest="compare_action")
    compare_actions.add_parser("list", help="every comparison run with its id, task, status, profiles and time")
    compare_show = compare_actions.add_parser("show", help="print one run's table again (the latest when no id is given)")
    compare_show.add_argument("run_id", type=int, nargs="?", default=None, metavar="RUN")
    compare_accept = compare_actions.add_parser("accept", help="apply results: a caption becomes the file's caption, an event name the accepted event")
    compare_accept.add_argument("result_ids", type=int, nargs="+", metavar="ID", help="the result ids (in brackets in the table)")
    compare_decline = compare_actions.add_parser("decline", help="record your no on results")
    compare_decline.add_argument("result_ids", type=int, nargs="+", metavar="ID")
    compare_actions.add_parser("forget", help="delete every comparison run and result; audited; accepted captions and albums stay")

    status = subparsers.add_parser(
        "status",
        help=(
            "what the catalog knows about one account or local source, or with no --account "
            "about every source, the last sync and the scheduled task; contacts nothing"
        ),
    )
    status.add_argument(
        "--account",
        default=None,
        help="an account or a local source name. Defaults to every source, then the last sync.",
    )

    sync = subparsers.add_parser(
        "sync",
        help=(
            "the unattended run: download every account's default period, import every local "
            "source, then dates, place and verify for every source; never prompts; one dated "
            "log under the audit log folder; exit 0 only when every step finished"
        ),
    )
    sync.add_argument(
        "--period",
        default=None,
        help=(
            "download this period instead of the configured period.default, as a manual import that "
            "leaves the since-last-sync anchor alone. Same forms as download --period, including "
            "range:YYYY-MM-DD..YYYY-MM-DD (both days included) and all. Repeating it skips what is already downloaded."
        ),
    )
    sync.add_argument(
        "--dry-run",
        action="store_true",
        help="report what each step would do from the catalog; contact, write and move nothing",
    )

    schedule = subparsers.add_parser(
        "schedule",
        help="install, show or remove the Windows Task Scheduler task that runs photoflow sync",
    )
    schedule_actions = schedule.add_subparsers(dest="schedule_action", required=True)
    schedule_install = schedule_actions.add_parser(
        "install",
        help="write the task (as the current user, no elevation); replaces an existing one",
    )
    schedule_install.add_argument(
        "--at",
        default=None,
        help="daily start time, HH:MM on a 24-hour clock, local time. Default 02:00.",
    )
    schedule_install.add_argument(
        "--every",
        type=int,
        default=None,
        help="also repeat every N hours (1 to 23) after the daily start. Default: once a day.",
    )
    schedule_actions.add_parser("show", help="print the installed task and its next run time")
    schedule_actions.add_parser("remove", help="delete the task")

    diagnose = subparsers.add_parser("diagnose", help="run a diagnostic download test")
    diagnose.add_argument("--account", required=True)
    diagnose.add_argument(
        "--out",
        type=Path,
        required=True,
        help=(
            "write this run's diagnostic records here. The file describes "
            "one invocation only: anything already at this path is replaced, "
            "so a path naming photoflow's own catalog, audit log, or coverage "
            "record is refused. Cross-run history stays in the operational "
            "audit log."
        ),
    )

    return parser


def main(argv: list[str] | None = None, stream: TextIO | None = None) -> int:
    output = OutputCopy(stream or sys.stdout)
    try:
        return _main(argv, output)
    finally:
        output.detach()


def _main(argv: list[str] | None, stream: OutputCopy) -> int:
    reset_failure_site()
    set_failure_site(FailureSite.PARSE_ARGS)
    args = build_parser().parse_args(argv)
    # `getattr`, because a test stubs the parser with a namespace that has
    # no `output`; the copy is optional and must never be the reason a run
    # fails to start.
    output_path = getattr(args, "output", None)
    if output_path is not None:
        stream.attach(output_path)
    set_failure_site(FailureSite.CONFIG_PATH)
    config_path = args.config if args.config is not None else default_config_path()
    try:
        set_failure_site(FailureSite.LOAD_CONFIG)
        config = load_config(config_path)
        log_level = getattr(args, "log_level", None)
        if log_level is not None:
            config = replace(config, audit_log_level=log_level)
        if output_path is None and is_frozen():
            # The packaged exe is windowed, so nothing printed below would
            # reach anyone. Decided on `is_frozen()` alone: the delegate has
            # already redirected `sys.stdout` to its discarding stream by the
            # time this runs, so "is there a stdout" cannot be asked here. The
            # copy goes beside the sync logs, where FIRST-RUN sends the owner
            # to read it.
            stream.attach(config.audit_log_dir / OUTPUT_FILE_NAME)
        set_failure_site(FailureSite.BUILD_SINK)
        sink = build_sink(config)
        # Both components are built before either command runs, `auth` very
        # much included. `auth --account NAME --status` is the environment
        # check a scheduled task and the first-run walkthrough lean on, and an
        # environment where the catalog cannot be opened is not ready, however
        # healthy the session is. Better to learn that here than at the first
        # download.
        set_failure_site(FailureSite.BUILD_INDEX)
        index = build_index(config)
        set_failure_site(FailureSite.BUILD_COVERAGE)
        coverage = build_coverage(config)
        if args.command == "auth":
            set_failure_site(FailureSite.AUTH_INTERACTIVE)
            interactive = stdin_is_interactive()
            set_failure_site(FailureSite.AUTH_RUN)
            status = run_auth(
                config,
                account_name=args.account,
                status_only=args.status,
                sink=sink,
                stream=stream,
                interactive=interactive,
            )
            set_failure_site(FailureSite.AUTH_EXIT_CODE)
            return int(exit_code_for(status))

        if args.command == "status":
            set_failure_site(FailureSite.STATUS_RUN)
            status = run_status(
                config, account_name=args.account, index=index, stream=stream
            )
            set_failure_site(FailureSite.STATUS_EXIT_CODE)
            return int(exit_code_for(status))

        if args.command == "sync":
            set_failure_site(FailureSite.SYNC_RUN)
            sync_report = run_sync_command(
                config,
                dry_run=args.dry_run,
                sink=sink,
                index=index,
                coverage=coverage,
                stream=stream,
                period=args.period,
            )
            set_failure_site(FailureSite.SYNC_EXIT_CODE)
            return int(sync_report.exit_code)

        if args.command == "schedule":
            set_failure_site(FailureSite.SCHEDULE_RUN)
            code = run_schedule_command(
                config,
                action=args.schedule_action,
                config_path=config_path,
                at=getattr(args, "at", None),
                every=getattr(args, "every", None),
                stream=stream,
            )
            set_failure_site(FailureSite.SCHEDULE_EXIT_CODE)
            return code

        if args.command == "verify":
            set_failure_site(FailureSite.VERIFY_INTERACTIVE)
            interactive = stdin_is_interactive()
            set_failure_site(FailureSite.VERIFY_RUN)
            reports = run_verify_command(
                config,
                account_name=args.account,
                repair=args.repair,
                sink=sink,
                index=index,
                stream=stream,
                interactive=interactive,
            )
            set_failure_site(FailureSite.VERIFY_EXIT_CODE)
            return int(worst_exit_code(reports))

        if args.command == "dates":
            set_failure_site(FailureSite.DATES_RUN)
            date_reports = run_dates_command(
                config, account_name=args.account, sink=sink, index=index, stream=stream
            )
            set_failure_site(FailureSite.DATES_EXIT_CODE)
            return int(worst_exit_code(date_reports))

        if args.command == "place":
            set_failure_site(FailureSite.PLACE_RUN)
            place_reports = run_place_command(
                config,
                account_name=args.account,
                dry_run=args.dry_run,
                sink=sink,
                index=index,
                stream=stream,
            )
            set_failure_site(FailureSite.PLACE_EXIT_CODE)
            return int(worst_exit_code(place_reports))

        if args.command == "thumbnails":
            set_failure_site(FailureSite.THUMBNAILS_RUN)
            thumbnail_reports = run_thumbnails_command(
                config, account_name=args.account, sink=sink, index=index, stream=stream
            )
            set_failure_site(FailureSite.THUMBNAILS_EXIT_CODE)
            return int(worst_exit_code(thumbnail_reports))

        if args.command == "variants":
            set_failure_site(FailureSite.VARIANTS_RUN)
            variant_reports = run_variants_command(
                config, account_name=args.account, sink=sink, index=index, stream=stream
            )
            set_failure_site(FailureSite.VARIANTS_EXIT_CODE)
            return int(worst_exit_code(variant_reports))

        if args.command == "classify":
            set_failure_site(FailureSite.CLASSIFY_RUN)
            classify_action = getattr(args, "classify_action", None)
            if classify_action == "set" and _batch_requested(args):
                if getattr(args, "id", None) is not None:
                    raise ConfigError("classify set takes either ID KIND or --kind with --ids or --filter, not both")
                batch_report = run_batch_command(
                    config,
                    action=ACTION_KIND,
                    value=args.batch_kind,
                    file_ids=args.ids,
                    filter_text=args.filter,
                    sink=sink,
                    index=index,
                    stream=stream,
                )
                set_failure_site(FailureSite.CLASSIFY_EXIT_CODE)
                return int(batch_report.exit_code)
            if classify_action == "set" and (getattr(args, "id", None) is None or getattr(args, "kind", None) is None):
                raise ConfigError("classify set needs ID KIND, or --kind KIND with --ids or --filter")
            classify_result = run_classify_command(
                config,
                action=classify_action,
                account_name=args.account,
                file_id=getattr(args, "id", None) if classify_action else None,
                kind=getattr(args, "kind", None) if classify_action else None,
                sink=sink,
                index=index,
                stream=stream,
            )
            set_failure_site(FailureSite.CLASSIFY_EXIT_CODE)
            if isinstance(classify_result, list):
                return int(worst_exit_code(classify_result))
            return int(exit_code_for(classify_result))

        if args.command == "import-local":
            set_failure_site(FailureSite.IMPORT_LOCAL_RUN)
            local_report = run_import_local_command(
                config,
                source_name=args.source,
                sink=sink,
                index=index,
                stream=stream,
                full_hash=args.full_hash,
            )
            set_failure_site(FailureSite.IMPORT_LOCAL_EXIT_CODE)
            return int(local_report.exit_code)

        if args.command == "duplicates":
            set_failure_site(FailureSite.DUPLICATES_RUN)
            status = run_duplicates_command(
                config, source_name=args.source, index=index, stream=stream
            )
            set_failure_site(FailureSite.DUPLICATES_EXIT_CODE)
            return int(exit_code_for(status))

        if args.command == "local-only":
            set_failure_site(FailureSite.LOCAL_ONLY_RUN)
            status = run_local_only_command(
                config, source_name=args.source, index=index, stream=stream
            )
            set_failure_site(FailureSite.LOCAL_ONLY_EXIT_CODE)
            return int(exit_code_for(status))

        if args.command == "review":
            set_failure_site(FailureSite.REVIEW_RUN)
            action = getattr(args, "review_action", None)
            if action in ("set", "accept", "undo") and _batch_requested(args):
                if getattr(args, "id", None) is not None:
                    raise ConfigError(f"review {action} takes either ID and a value or --ids or --filter, not both")
                if action == "set":
                    batch_action = ACTION_CORRECT if args.correct else ACTION_SET
                    value = args.batch_date
                elif action == "accept":
                    batch_action = ACTION_ACCEPT
                    value = args.batch_source
                else:
                    batch_action = ACTION_UNDO
                    value = ",".join(str(i) for i in args.batch_correction) if args.batch_correction else None
                batch_report = run_batch_command(
                    config,
                    action=batch_action,
                    value=value,
                    file_ids=args.ids,
                    filter_text=args.filter,
                    sink=sink,
                    index=index,
                    stream=stream,
                )
                set_failure_site(FailureSite.REVIEW_EXIT_CODE)
                return int(batch_report.exit_code)
            if action in ("set", "accept") and (
                getattr(args, "id", None) is None
                or (action == "set" and args.date is None)
                or (action == "accept" and args.source is None)
            ):
                raise ConfigError(
                    f"review {action} needs ID and a {'date' if action == 'set' else 'source'}, "
                    f"or --{'date' if action == 'set' else 'source'} with --ids or --filter"
                )
            if action == "undo" and getattr(args, "id", None) is None:
                raise ConfigError("review undo needs ID, or --ids or --filter")
            status = run_review_command(
                config,
                action=action,
                account_name=args.account,
                file_id=getattr(args, "id", None) if action else None,
                value=(
                    getattr(args, "date", None) if action == "set"
                    else getattr(args, "source", None) if action == "accept"
                    else None
                ),
                sink=sink,
                index=index,
                stream=stream,
            )
            set_failure_site(FailureSite.REVIEW_EXIT_CODE)
            return int(exit_code_for(status))

        if args.command == "faces":
            set_failure_site(FailureSite.FACES_RUN)
            faces_result = run_faces_command(
                config,
                action=getattr(args, "faces_action", None),
                account_name=args.account,
                refresh=bool(getattr(args, "refresh", False)),
                sink=sink,
                index=index,
                stream=stream,
            )
            set_failure_site(FailureSite.FACES_EXIT_CODE)
            if isinstance(faces_result, list):
                return int(worst_exit_code(faces_result))
            return int(exit_code_for(faces_result))

        if args.command == "people":
            set_failure_site(FailureSite.PEOPLE_RUN)
            people_status = run_people_command(
                config,
                action=getattr(args, "people_action", None),
                person=getattr(args, "person", None),
                name=getattr(args, "name", None),
                target=getattr(args, "target", None),
                face_id=getattr(args, "face_id", None),
                all_people=bool(getattr(args, "all_people", False)),
                yes=bool(getattr(args, "yes", False)),
                show_faces=bool(getattr(args, "faces", False)),
                exclude_ids=getattr(args, "exclude_ids", None),
                expect=getattr(args, "expect", None),
                record_id=getattr(args, "record_id", None),
                limit=getattr(args, "limit", None),
                sink=sink,
                index=index,
                stream=stream,
            )
            set_failure_site(FailureSite.PEOPLE_EXIT_CODE)
            return int(exit_code_for(people_status))

        if args.command == "ai":
            set_failure_site(FailureSite.AI_RUN)
            status = run_ai_command(
                config,
                action=getattr(args, "ai_action", None),
                name=getattr(args, "name", None),
                provider_type=getattr(args, "provider_type", None),
                model=getattr(args, "model", None),
                base_url=getattr(args, "base_url", None),
                capabilities=getattr(args, "capabilities", None),
                cloud=bool(getattr(args, "cloud", False)),
                key_stdin=bool(getattr(args, "key_stdin", False)),
                kind=getattr(args, "kind", None),
                yes=bool(getattr(args, "yes", False)),
                sink=sink,
                index=index,
                stream=stream,
            )
            set_failure_site(FailureSite.AI_EXIT_CODE)
            return int(exit_code_for(status))

        if args.command == "index":
            set_failure_site(FailureSite.INDEX_RUN)
            index_result = run_index_command(
                config,
                action=getattr(args, "index_action", None),
                account_name=args.account,
                refresh=bool(getattr(args, "refresh", False)),
                sink=sink,
                index=index,
                stream=stream,
            )
            set_failure_site(FailureSite.INDEX_EXIT_CODE)
            if isinstance(index_result, list):
                return int(worst_exit_code(index_result))
            return int(exit_code_for(index_result))

        if args.command == "search":
            set_failure_site(FailureSite.SEARCH_RUN)
            status = run_search_command(
                config, query=args.query, limit=args.limit, sink=sink, index=index, stream=stream
            )
            set_failure_site(FailureSite.SEARCH_EXIT_CODE)
            return int(exit_code_for(status))

        if args.command == "suggest":
            set_failure_site(FailureSite.SUGGEST_RUN)
            suggest_result = run_suggest_command(
                config,
                action=getattr(args, "suggest_action", None),
                ids=getattr(args, "ids", None),
                name=getattr(args, "name", None),
                include_declined=bool(getattr(args, "declined", False)),
                kind=getattr(args, "kind", None),
                state=getattr(args, "state", None),
                sink=sink,
                index=index,
                stream=stream,
            )
            set_failure_site(FailureSite.SUGGEST_EXIT_CODE)
            if isinstance(suggest_result, SuggestReport):
                return int(suggest_result.exit_code)
            return int(exit_code_for(suggest_result))

        if args.command == "coverage":
            set_failure_site(FailureSite.COVERAGE_RUN)
            coverage_result = run_coverage_command(
                config,
                action=getattr(args, "coverage_action", None) or "report",
                account_name=getattr(args, "account", None),
                listing=bool(getattr(args, "listing", False)),
                limit=getattr(args, "limit", None),
                sink=sink,
                index=index,
                stream=stream,
                interactive=stdin_is_interactive(),
            )
            set_failure_site(FailureSite.COVERAGE_EXIT_CODE)
            if isinstance(coverage_result, HashRunReport):
                if coverage_result.needs_sign_in:
                    return int(ExitCode.AUTH_REQUIRED)
                return int(ExitCode.OK if coverage_result.complete else ExitCode.INCOMPLETE)
            return int(exit_code_for(coverage_result))

        if args.command == "export":
            set_failure_site(FailureSite.EXPORT_RUN)
            export_result = run_export_command(
                config,
                action=args.export_action,
                book_year=getattr(args, "book_year", None),
                albums=getattr(args, "albums", None),
                date_from=getattr(args, "date_from", None),
                date_to=getattr(args, "date_to", None),
                include_live_video=bool(getattr(args, "include_live_video", False)),
                ids=getattr(args, "ids", None),
                sink=sink,
                index=index,
                stream=stream,
            )
            set_failure_site(FailureSite.EXPORT_EXIT_CODE)
            if isinstance(export_result, ExportReport):
                return int(export_result.exit_code)
            return int(exit_code_for(export_result))

        if args.command == "compare":
            set_failure_site(FailureSite.COMPARE_RUN)
            raw_ids = getattr(args, "ids", None)
            try:
                target_ids = [int(i) for i in raw_ids.split(",") if i.strip()] if raw_ids else None
            except ValueError as exc:
                raise ConfigError(f"--ids must be integers separated by commas: {exc}") from exc
            compare_result = run_compare_command(
                config,
                action=getattr(args, "compare_action", None),
                task=getattr(args, "task", None),
                profiles=getattr(args, "profiles", None),
                ids=getattr(args, "result_ids", None) if getattr(args, "compare_action", None) in ("accept", "decline") else target_ids,
                run_id=getattr(args, "run_id", None),
                max_tokens=getattr(args, "max_tokens", None),
                logprobs=not bool(getattr(args, "no_logprobs", False)),
                sink=sink,
                index=index,
                stream=stream,
            )
            set_failure_site(FailureSite.COMPARE_EXIT_CODE)
            if isinstance(compare_result, ComparisonReport):
                return int(compare_result.exit_code)
            return int(exit_code_for(compare_result))

        if args.command == "albums":
            set_failure_site(FailureSite.ALBUMS_RUN)
            albums_action = getattr(args, "albums_action", None)
            if albums_action in ("add", "remove"):
                batch_report = run_batch_command(
                    config,
                    action=ACTION_ALBUM_ADD if albums_action == "add" else ACTION_ALBUM_REMOVE,
                    value=args.album,
                    file_ids=args.ids,
                    filter_text=args.filter,
                    sink=sink,
                    index=index,
                    stream=stream,
                )
                set_failure_site(FailureSite.ALBUMS_EXIT_CODE)
                return int(batch_report.exit_code)
            albums_result = run_albums_command(
                config,
                action=albums_action,
                album=getattr(args, "album", None) or getattr(args, "name", None),
                new_name=getattr(args, "new_name", None),
                note=getattr(args, "note", "") or "",
                sink=sink,
                index=index,
                stream=stream,
            )
            set_failure_site(FailureSite.ALBUMS_EXIT_CODE)
            if isinstance(albums_result, BookYearReport):
                return int(albums_result.exit_code)
            return int(exit_code_for(albums_result))

        if args.command == "consolidate":
            set_failure_site(FailureSite.CONSOLIDATE_RUN)
            consolidate_action = getattr(args, "consolidate_action", None)
            if consolidate_action == "undo":
                status = run_consolidate_command(
                    config, action="undo", group=args.group_id, keep=None, sink=sink, index=index, stream=stream
                )
                set_failure_site(FailureSite.CONSOLIDATE_EXIT_CODE)
                return int(exit_code_for(status))
            if args.accept_suggested or _batch_requested(args):
                if not args.accept_suggested:
                    raise ConfigError("--ids and --filter go with --accept-suggested; for one group give --group ID --keep FILE_ID")
                if args.group is not None or args.keep is not None:
                    raise ConfigError("consolidate takes either --group ID --keep FILE_ID or --accept-suggested with --ids or --filter, not both")
                batch_report = run_batch_command(
                    config,
                    action=ACTION_CONSOLIDATE,
                    value=None,
                    file_ids=args.ids,
                    filter_text=args.filter,
                    sink=sink,
                    index=index,
                    stream=stream,
                )
                set_failure_site(FailureSite.CONSOLIDATE_EXIT_CODE)
                return int(batch_report.exit_code)
            if args.group is not None or args.keep is not None:
                status = run_consolidate_command(
                    config, action="keep", group=args.group, keep=args.keep, sink=sink, index=index, stream=stream
                )
            else:
                status = run_consolidate_command(
                    config, action=None, group=None, keep=None, sink=sink, index=index, stream=stream
                )
            set_failure_site(FailureSite.CONSOLIDATE_EXIT_CODE)
            return int(exit_code_for(status))

        if args.command == "remove":
            set_failure_site(FailureSite.REMOVE_RUN)
            status = run_remove_command(
                config, file_ids=args.ids, filter_text=args.filter, label=args.label, sink=sink, index=index, stream=stream
            )
            set_failure_site(FailureSite.REMOVE_EXIT_CODE)
            return int(exit_code_for(status))

        if args.command == "removed":
            set_failure_site(FailureSite.REMOVE_RUN)
            removed_action = getattr(args, "removed_action", None)
            status = run_removed_command(
                config,
                action=removed_action,
                file_ids=getattr(args, "ids", None),
                group=getattr(args, "removal", None),
                everything=bool(getattr(args, "all", False)),
                yes=bool(getattr(args, "yes", False)),
                sink=sink,
                index=index,
                stream=stream,
            )
            set_failure_site(FailureSite.REMOVE_EXIT_CODE)
            return int(exit_code_for(status))

        if args.command == "videos":
            set_failure_site(FailureSite.VIDEOS_RUN)
            status = run_videos_command(
                config,
                action=getattr(args, "videos_action", None),
                file_ids=getattr(args, "ids", None),
                previous_root=getattr(args, "previous_root", None),
                sink=sink,
                index=index,
                stream=stream,
            )
            set_failure_site(FailureSite.VIDEOS_EXIT_CODE)
            return int(exit_code_for(status))

        if args.command == "layout":
            set_failure_site(FailureSite.LAYOUT_RUN)
            status = run_layout_command(
                config, action=getattr(args, "layout_action", None), sink=sink, index=index, stream=stream,
            )
            set_failure_site(FailureSite.LAYOUT_EXIT_CODE)
            return int(exit_code_for(status))

        if args.command == "diagnose":
            set_failure_site(FailureSite.DIAGNOSE_IMPORT)
            from photoflow.diagnose import run_diagnose

            set_failure_site(FailureSite.DIAGNOSE_INTERACTIVE)
            interactive = stdin_is_interactive()
            set_failure_site(FailureSite.DIAGNOSE_RUN)
            report = run_diagnose(
                config,
                account_name=args.account,
                out_path=args.out,
                stream=stream,
                interactive=interactive,
            )
            set_failure_site(FailureSite.DIAGNOSE_EXIT_CODE)
            return int(report.exit_code)

        set_failure_site(FailureSite.DOWNLOAD_PERIOD)
        period_spec = args.period or config.period.default
        set_failure_site(FailureSite.DOWNLOAD_RUN)
        report = run_download(
            config,
            account_name=args.account,
            period_spec=period_spec,
            limit=args.limit,
            full_inventory=args.full_inventory,
            sink=sink,
            index=index,
            coverage=coverage,
            stream=stream,
        )
        set_failure_site(FailureSite.DOWNLOAD_EXIT_CODE)
        return int(report.exit_code)
    except (ConfigError, PeriodSpecError, VendoredDependencyMissing) as exc:
        reached = failure_site()
        set_failure_site(FailureSite.CONFIG_ERROR_MESSAGE)
        print(f"photoflow: {exc}", file=stream)
        # The critic's binding condition on the config-location contract. Under
        # `--onefile` the config no longer sits beside the exe, so an error
        # that does not name the absolute path leaves the user hunting for a
        # file he is being told to fix. Printed on every CONFIG_ERROR exit,
        # not only the file-not-found one: "could not parse line 30" is just
        # as useless without knowing which of several plausible files it is.
        set_failure_site(FailureSite.CONFIG_ERROR_PATH)
        print(f"photoflow: config path: {describe_config_path(config_path)}", file=stream)
        restore_failure_site(reached)
        return int(ExitCode.CONFIG_ERROR)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
