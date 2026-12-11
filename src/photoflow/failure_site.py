"""Closed-vocabulary control-flow markers for windowed-run failures.

The vocabulary is declared once, as `FailureSite`, and `cli.main` marks its
positions with those members rather than with bare strings. A marker that
`normalize_failure_site` does not recognize degrades to `unknown`, which is
silent and would defeat the marker for exactly the crash it exists to
localize, so the call sites and the accepted set are the same declaration
instead of two lists that have to be kept in step by hand.
"""

from __future__ import annotations

from contextvars import ContextVar
from enum import StrEnum


class FailureSite(StrEnum):
    """Every position that may be reported after a crash.

    Almost all of them are in `cli.main`. `diagnose_sink_open` is the
    exception: it is marked inside `run_diagnose`, by the open it is about.
    """

    UNKNOWN = "unknown"
    PARSE_ARGS = "cli_parse_args"
    CONFIG_PATH = "cli_config_path"
    LOAD_CONFIG = "cli_load_config"
    BUILD_SINK = "cli_build_sink"
    BUILD_INDEX = "cli_build_index"
    BUILD_COVERAGE = "cli_build_coverage"
    AUTH_INTERACTIVE = "cli_auth_interactive"
    AUTH_RUN = "cli_auth_run"
    AUTH_EXIT_CODE = "cli_auth_exit_code"
    DIAGNOSE_IMPORT = "cli_diagnose_import"
    DIAGNOSE_INTERACTIVE = "cli_diagnose_interactive"
    DIAGNOSE_RUN = "cli_diagnose_run"
    DIAGNOSE_SINK_OPEN = "diagnose_sink_open"
    DIAGNOSE_EXIT_CODE = "cli_diagnose_exit_code"
    DOWNLOAD_PERIOD = "cli_download_period"
    DOWNLOAD_RUN = "cli_download_run"
    DOWNLOAD_EXIT_CODE = "cli_download_exit_code"
    STATUS_RUN = "cli_status_run"
    STATUS_EXIT_CODE = "cli_status_exit_code"
    VERIFY_INTERACTIVE = "cli_verify_interactive"
    VERIFY_RUN = "cli_verify_run"
    VERIFY_EXIT_CODE = "cli_verify_exit_code"
    DATES_RUN = "cli_dates_run"
    DATES_EXIT_CODE = "cli_dates_exit_code"
    PLACE_RUN = "cli_place_run"
    PLACE_EXIT_CODE = "cli_place_exit_code"
    REVIEW_RUN = "cli_review_run"
    REVIEW_EXIT_CODE = "cli_review_exit_code"
    IMPORT_LOCAL_RUN = "cli_import_local_run"
    IMPORT_LOCAL_EXIT_CODE = "cli_import_local_exit_code"
    DUPLICATES_RUN = "cli_duplicates_run"
    DUPLICATES_EXIT_CODE = "cli_duplicates_exit_code"
    LOCAL_ONLY_RUN = "cli_local_only_run"
    LOCAL_ONLY_EXIT_CODE = "cli_local_only_exit_code"
    THUMBNAILS_RUN = "cli_thumbnails_run"
    THUMBNAILS_EXIT_CODE = "cli_thumbnails_exit_code"
    VARIANTS_RUN = "cli_variants_run"
    VARIANTS_EXIT_CODE = "cli_variants_exit_code"
    CLASSIFY_RUN = "cli_classify_run"
    CLASSIFY_EXIT_CODE = "cli_classify_exit_code"
    CONSOLIDATE_RUN = "cli_consolidate_run"
    CONSOLIDATE_EXIT_CODE = "cli_consolidate_exit_code"
    REMOVE_RUN = "cli_remove_run"
    REMOVE_EXIT_CODE = "cli_remove_exit_code"
    VIDEOS_RUN = "cli_videos_run"
    VIDEOS_EXIT_CODE = "cli_videos_exit_code"
    LAYOUT_RUN = "cli_layout_run"
    LAYOUT_EXIT_CODE = "cli_layout_exit_code"
    ALBUMS_RUN = "cli_albums_run"
    ALBUMS_EXIT_CODE = "cli_albums_exit_code"
    AI_RUN = "cli_ai_run"
    AI_EXIT_CODE = "cli_ai_exit_code"
    FACES_RUN = "cli_faces_run"
    FACES_EXIT_CODE = "cli_faces_exit_code"
    PEOPLE_RUN = "cli_people_run"
    PEOPLE_EXIT_CODE = "cli_people_exit_code"
    INDEX_RUN = "cli_index_run"
    INDEX_EXIT_CODE = "cli_index_exit_code"
    SEARCH_RUN = "cli_search_run"
    SEARCH_EXIT_CODE = "cli_search_exit_code"
    SUGGEST_RUN = "cli_suggest_run"
    SUGGEST_EXIT_CODE = "cli_suggest_exit_code"
    COMPARE_RUN = "cli_compare_run"
    COMPARE_EXIT_CODE = "cli_compare_exit_code"
    COVERAGE_RUN = "cli_coverage_run"
    COVERAGE_EXIT_CODE = "cli_coverage_exit_code"
    EXPORT_RUN = "cli_export_run"
    EXPORT_EXIT_CODE = "cli_export_exit_code"
    SYNC_RUN = "cli_sync_run"
    SYNC_EXIT_CODE = "cli_sync_exit_code"
    SCHEDULE_RUN = "cli_schedule_run"
    SCHEDULE_EXIT_CODE = "cli_schedule_exit_code"
    CONFIG_ERROR_MESSAGE = "cli_config_error_message"
    CONFIG_ERROR_PATH = "cli_config_error_path"


UNKNOWN_FAILURE_SITE = FailureSite.UNKNOWN.value

FAILURE_SITES: frozenset[str] = frozenset(member.value for member in FailureSite)

_site: ContextVar[str] = ContextVar("photoflow_failure_site", default=UNKNOWN_FAILURE_SITE)

#: Every marker this run has passed through, not just the last one. A position
#: the run reached and then moved past is still a fact about the run, and some
#: of those facts outlive the marker: whether `diagnose` opened the file named
#: with `--out` decides what may honestly be said about that file afterwards,
#: and by then the marker has moved on to the exit or to an error handler.
_reached: ContextVar[frozenset[str]] = ContextVar(
    "photoflow_reached_failure_sites", default=frozenset()
)


def reset_failure_site() -> None:
    """Start an invocation without inheriting an earlier run's markers."""
    _site.set(UNKNOWN_FAILURE_SITE)
    _reached.set(frozenset())


def set_failure_site(site: str) -> None:
    """Record a source-authored position, and that the run reached it."""
    marker = normalize_failure_site(site)
    _site.set(marker)
    _reached.set(_reached.get() | {marker})


def site_was_reached(site: str) -> bool:
    """Whether this run passed through `site`, wherever the marker is now.

    `failure_site` answers "where did it end", which cannot answer "did it get
    as far as X" once something past X has marked itself. Keyed on the marker
    itself rather than on an enumerated prefix of positions, so a position that
    can be reached from either side of X (an error handler, an exit) cannot
    make the answer wrong in either direction.
    """
    return normalize_failure_site(site) in _reached.get()


def restore_failure_site(site: str) -> None:
    """Put a previously captured marker back after handling an exception.

    Distinct from `set_failure_site`, which names a literal position in
    `cli.main`. This one carries a marker that was already recorded, so the
    position an error came from survives the handler that reports it.
    """
    _site.set(normalize_failure_site(site))


def failure_site() -> str:
    """Return a vocabulary member, even if context state was tampered with."""
    return normalize_failure_site(_site.get())


def normalize_failure_site(site: object) -> str:
    """Reduce any value to the source-authored vocabulary."""
    if isinstance(site, str) and site in FAILURE_SITES:
        return str(site)
    return UNKNOWN_FAILURE_SITE
