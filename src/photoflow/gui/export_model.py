"""The Export screen's facts, read off the GUI thread. No Qt.

`build_export_state` reads the catalog and the configuration into an
`ExportViewState`. The engine runs it as a read job (`JobKind.EXPORT_STATE`)
on its own catalog connection, the way the Browser and the Dashboard are read,
so a large library never freezes the window and a running sync is never
raced. `ExportStateRequest` is the choices the picker is showing.
"""

from __future__ import annotations

import os
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from photoflow.albums import book_year_label, book_year_span
from photoflow.catalog import Catalog
from photoflow.export import (
    ExportOptions,
    ExportPlan,
    ExportRefused,
    ExportSelection,
    check_export_root,
    export_root_for,
    folder_name,
    plan_export,
)

__all__ = [
    "ExportStateRequest",
    "ExportViewState",
    "book_year_words",
    "build_export_state",
    "format_bytes",
    "format_duration",
    "spoken_date",
    "target_name",
    "translate_folder_error",
]


@dataclass(frozen=True)
class ExportStateRequest:
    """What `JobKind.EXPORT_STATE` reads: the picker's choices."""

    selected_mode: str = "book_year"
    selected_book_year: int | None = None
    selected_album_names: tuple[str, ...] = ()
    leave_out_screenshots: bool = True
    include_live_video: bool = False
    convert_heic: bool = True
    override_root: Path | None = None


def book_year_words(start_year: int, month: int, day: int) -> str:
    """One book year in the words a person uses: `April 2025 to March 2026`."""
    first, last = book_year_span(start_year, month, day)
    if day == 1:
        return f"{first:%B} {first.year} to {last:%B} {last.year}"
    return f"{first:%B} {first.day}, {first.year} to {last:%B} {last.day}, {last.year}"


def format_bytes(total: int) -> str:
    for unit, scale in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if total >= scale:
            return f"{total / scale:.1f} {unit}"
    return f"{total} bytes"


def spoken_date(stamp: str | None, timezone: str) -> str:
    if not stamp:
        return ""
    zone = ZoneInfo(timezone)
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return stamp
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    local = moment.astimezone(zone)
    return local.strftime("%B %d, %Y").replace(" 0", " ")


def format_duration(seconds: float) -> str:
    total = max(0, round(seconds))
    minutes = total // 60
    secs = total % 60
    if minutes > 0:
        return f"{minutes} min {secs} s"
    return f"{secs} s"


def format_album_dates(dates: Sequence[str], zone: ZoneInfo | None = None) -> str | None:
    """Format an album's member date span for the picker differentiator."""
    valid = []
    for d in dates:
        if not d:
            continue
        try:
            moment = datetime.fromisoformat(str(d))
            if zone is not None and moment.tzinfo is not None:
                moment = moment.astimezone(zone)
            valid.append(moment.date())
        except (ValueError, TypeError):
            continue
    if not valid:
        return None
    valid.sort()
    first, last = valid[0], valid[-1]
    f_str = first.strftime("%b %d, %Y").replace(" 0", " ")
    if first == last:
        return f_str
    if first.year == last.year:
        f_short = first.strftime("%b %d").replace(" 0", " ")
        l_str = last.strftime("%b %d, %Y").replace(" 0", " ")
        return f"{f_short} to {l_str}"
    l_str = last.strftime("%b %d, %Y").replace(" 0", " ")
    return f"{f_str} to {l_str}"


def translate_folder_error(error_msg: str) -> str:
    """Translate internal planner messages into user-facing plain language."""
    if not error_msg:
        return "The photo book folder cannot be used right now."
    text = str(error_msg)
    if "must be separate folders" in text or "neither inside the other" in text:
        return (
            "The photo book folder must be separate from your photos folder and the waiting folder, "
            "neither inside the other."
        )
    if "the planner's own" in text:
        text = text.replace("the planner's own export folder", "the photo book folder itself")
        text = text.replace("the planner's own", "the photo book folder itself")
    text = text.replace("the export root", "the photo book folder")
    text = text.replace("export root", "photo book folder")
    text = text.replace("the staging directory", "the waiting folder")
    text = text.replace("staging directory", "waiting folder")
    text = text.replace("the staging folder", "the waiting folder")
    text = text.replace("staging folder", "waiting folder")
    text = text.replace("the library directory", "your photos folder")
    text = text.replace("library directory", "your photos folder")
    text = text.replace("the library", "your photos folder")
    text = text.replace("staging", "waiting")
    return text


@dataclass
class ExportViewState:
    """Snapshot of facts shown on the Export screens."""

    state: str = "normal"  # "normal", "writing", "done", "empty", "folder_error"
    root: Path = field(default_factory=Path)
    root_error: str | None = None
    book_years: list[dict] = field(default_factory=list)
    albums: list[dict] = field(default_factory=list)
    selected_mode: str = "book_year"  # "book_year" or "albums"
    selected_book_year: int | None = None
    selected_album_names: list[str] = field(default_factory=list)
    leave_out_screenshots: bool = True
    include_live_video: bool = False
    convert_heic: bool = True
    plan: ExportPlan | None = None
    history: list[dict] = field(default_factory=list)
    writing_target: str = ""
    total_files: int = 0
    done_files: int = 0
    current_file: str = ""
    eta_text: str = ""
    done_message: str = ""
    done_title: str = "Your photo book folder is ready."
    error_title: str | None = None
    plan_error: str | None = None
    folder_count: int = 1
    dest_folder: Path = field(default_factory=Path)
    manifest_path: Path = field(default_factory=Path)


def build_export_state(
    config,
    catalog: Catalog | None,
    *,
    selected_mode: str = "book_year",
    selected_book_year: int | None = None,
    selected_album_names: list[str] | None = None,
    leave_out_screenshots: bool = True,
    include_live_video: bool = False,
    convert_heic: bool = True,
    override_root: Path | None = None,
) -> ExportViewState:
    """Read the catalog and configuration to build the state for ExportView."""
    chosen = {
        "selected_mode": selected_mode,
        "selected_book_year": selected_book_year,
        "selected_album_names": list(selected_album_names or []),
        "leave_out_screenshots": leave_out_screenshots,
        "include_live_video": include_live_video,
        "convert_heic": convert_heic,
    }
    if config is not None:
        staging_root = getattr(config, "staging_root", Path("staging"))
        root = override_root or export_root_for(config)
        library_root = getattr(config, "library_root", Path("library"))
    else:
        root = override_root or Path.home() / "Pictures" / "PhotoFlow" / "Shutterfly export"
        staging_root = Path("staging")
        library_root = Path("library")

    root_error = None
    try:
        check_export_root(root, library_root=library_root, staging_root=staging_root)
        # Check drive connectivity if absolute drive path
        root_str = str(root)
        if (
            len(root_str) >= 2
            and root_str[1] == ":"
            and not Path(root_str[:3]).exists()
            and os.name == "nt"
        ):
            root_error = (
                f"{root} is on a drive that is not connected right now. "
                "Plug it in and try again, or choose another folder."
            )
    except ExportRefused as exc:
        root_error = translate_folder_error(str(exc))

    if root_error:
        return ExportViewState(state="folder_error", root=root, root_error=root_error, **chosen)

    if catalog is None:
        return ExportViewState(state="empty", root=root, **chosen)

    zone_name = getattr(config.period, "timezone", "UTC") if config else "UTC"
    zone = ZoneInfo(zone_name)
    start_month, start_day = config.book_year_start if config else (4, 1)

    # Book years and photo counts
    book_dates = dict(catalog.book_year_dates())
    by_counts: dict[int, int] = {}
    for stamp in book_dates.values():
        if not stamp:
            continue
        try:
            moment = datetime.fromisoformat(stamp)
            if moment.tzinfo is not None:
                moment = moment.astimezone(zone)
            start_year = moment.year if (moment.month, moment.day) >= (start_month, start_day) else moment.year - 1
            by_counts[start_year] = by_counts.get(start_year, 0) + 1
        except (ValueError, TypeError):
            continue

    book_years = []
    for start_year in sorted(by_counts, reverse=True):
        lbl = book_year_label(start_year, start_month, start_day)
        cnt = by_counts[start_year]
        words = book_year_words(start_year, start_month, start_day)
        book_years.append({
            "year": start_year,
            "label": lbl,
            "words": words,
            "count": cnt,
            "combo_text": words,
        })

    # Albums (Codex fix: store ref #<id>; UX fix: show kind on each row, and date range when same-kind names collide)
    albums_raw = []
    for album in catalog.albums():
        if not getattr(album, "book_year", None):
            album_id = getattr(album, "id", None)
            kind = getattr(album, "kind", "user")
            dates = []
            if album_id is not None and hasattr(catalog, "album_member_ids"):
                try:
                    m_ids = catalog.album_member_ids(album_id)
                    dates = [book_dates[fid] for fid in m_ids if fid in book_dates and book_dates[fid]]
                except Exception:
                    dates = []
            date_span = format_album_dates(dates, zone) if dates else getattr(album, "date_range", None)
            albums_raw.append({
                "id": album_id,
                "ref": f"#{album_id}" if album_id is not None else album.name,
                "name": album.name,
                "kind": kind,
                "count": getattr(album, "count", 0),
                "date_span": date_span,
            })

    same_kind_counts = Counter((alb["name"], alb["kind"]) for alb in albums_raw)

    albums_list = []
    for alb in albums_raw:
        kind_label = "Event" if alb["kind"] == "event" else "Album"
        photos_word = "1 photo" if alb["count"] == 1 else f"{alb['count']:,} photos"
        has_same_kind_collision = same_kind_counts[(alb["name"], alb["kind"])] > 1
        if has_same_kind_collision:
            diff = alb["date_span"] or (f"#{alb['id']}" if alb.get("id") is not None else "")
            details = [kind_label]
            if diff:
                details.append(diff)
            details.append(photos_word)
            row_label = f"{alb['name']} ({', '.join(details)})"
        else:
            row_label = f"{alb['name']} ({kind_label}, {photos_word})"

        albums_list.append({
            **alb,
            "kind_label": kind_label,
            "row_label": row_label,
        })

    # History (UX finding 5: open single exported folder directly)
    history_list = []
    for exp in catalog.exports():
        counts = dict(exp.counts)
        written = counts.get("written", 0)
        present = counts.get("present", 0)
        total_files = written + present
        sel = dict(exp.selection)
        if sel.get("book_year") is not None:
            sel_name = book_year_words(sel["book_year"], start_month, start_day)
        elif sel.get("albums"):
            sel_name = ", ".join(_album_label(catalog, a) for a in sel["albums"])
        else:
            sel_name = "Photo book"
        date_str = spoken_date(exp.finished_at or exp.started_at, zone_name)
        size_str = "1 photo" if total_files == 1 else f"{total_files:,} photos"

        root_path = Path(exp.root)
        target_path = root_path
        if sel.get("book_year") is not None:
            by_lbl = book_year_label(sel["book_year"], start_month, start_day)
            child = root_path / folder_name(f"Book year {by_lbl}")
            target_path = child if child.exists() else root_path
        elif sel.get("albums") and len(sel["albums"]) == 1:
            alb_name = _album_label(catalog, sel["albums"][0])
            child = root_path / folder_name(alb_name)
            target_path = child if child.exists() else root_path

        history_list.append({
            "id": exp.id,
            "name": sel_name,
            "date": date_str,
            "summary": size_str,
            "root": target_path,
        })

    if not book_years and not albums_list:
        return ExportViewState(state="empty", root=root, history=history_list, **chosen)

    if selected_book_year is None and book_years:
        selected_book_year = book_years[0]["year"]

    plan = None
    options = ExportOptions(
        root=root,
        include_live_video=include_live_video,
        leave_out_screenshots=leave_out_screenshots,
        convert_heic=convert_heic,
    )
    selection = None
    if selected_mode == "book_year" and selected_book_year is not None:
        selection = ExportSelection(book_year=selected_book_year)
    elif selected_mode == "albums" and selected_album_names:
        selection = ExportSelection(albums=tuple(selected_album_names))
    plan_error = None
    if selection is not None:
        try:
            plan = plan_export(selection, options, config=config, catalog=catalog)
        except Exception:  # noqa: BLE001 - shown on the page, the selection can still be changed
            plan_error = "This photo book could not be worked out. Try another choice."

    return ExportViewState(
        state="normal",
        root=root,
        book_years=book_years,
        albums=albums_list,
        selected_mode=selected_mode,
        selected_book_year=selected_book_year,
        selected_album_names=list(selected_album_names or []),
        leave_out_screenshots=leave_out_screenshots,
        include_live_video=include_live_video,
        convert_heic=convert_heic,
        plan=plan,
        plan_error=plan_error,
        history=history_list,
    )


def _album_label(catalog: Catalog, ref) -> str:
    """The album's name for a stored selection ref ('#<id>'), or the ref itself."""
    text = str(ref)
    if text.startswith("#") and text[1:].isdigit():
        row = catalog.album(int(text[1:]))
        if row is not None:
            return row.name
    return text


def target_words(state: ExportViewState) -> str:
    """What is being made, in a person's words: the book year's months, or the albums' names."""
    if state.selected_mode == "book_year":
        year = state.selected_book_year
        return next((by.get("words") or by["label"] for by in state.book_years if by["year"] == year), str(year))
    return target_name(state)


def target_name(state: ExportViewState) -> str:
    """What is being exported, worded the way the folder it writes is named."""
    if state.selected_mode == "book_year":
        year = state.selected_book_year
        name = next((by["label"] for by in state.book_years if by["year"] == year), str(year))
        return f"Book year {name}"
    names = []
    for ref in state.selected_album_names:
        matched = next(
            (alb["name"] for alb in state.albums if alb.get("ref") == ref),
            None,
        )
        names.append(matched or str(ref))
    return ", ".join(names) or "Albums"
