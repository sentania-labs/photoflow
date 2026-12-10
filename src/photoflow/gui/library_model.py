"""Words and requests for the three library screens: Your videos, Duplicates and Removed. No Qt.

The worker owns the catalog, so every screen here asks through one request
object and draws from one result object, the way the wrong-folder screens
do (`photoflow.gui.mismatch_model`). Everything a person reads on those
screens is worded here, so the wording can be tested without a window.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from photoflow.remove import Coverage, RemovedGroup, RemovedView

__all__ = [
    "CONFIRM_OVER",
    "DELETE",
    "DISMISS",
    "MOVE",
    "PUT_BACK",
    "REMOVE",
    "RESTORE",
    "SEEN",
    "RemovedRequest",
    "RemovedResult",
    "VideosRequest",
    "VideosResult",
    "count_words",
    "delete_confirmation",
    "duplicates_heading",
    "group_when",
    "remove_confirmation",
    "remove_label",
    "removed_summary",
    "removed_words",
    "size_words",
    "videos_offer",
    "videos_result_words",
    "videos_row_words",
]

REMOVE, RESTORE, DELETE, DISMISS = "remove", "restore", "delete", "dismiss"
MOVE, PUT_BACK, SEEN = "move", "put_back", "seen"

#: Removing more photos than this at once asks first. Fewer is one click, because it can be put back.
CONFIRM_OVER = 20


@dataclass(frozen=True)
class RemovedRequest:
    """One owner click about Removed for the worker.

    `REMOVE` moves `ids` out of the library under `label`. `RESTORE` and
    `DELETE` act on `ids`, on one group (`group`, `r<n>` or `c<n>`) or on
    everything in Removed. `DISMISS` records that the duplicate group made
    of `ids` is to be left alone (`kind` exact or lookalike, `how`).
    """

    action: str
    ids: tuple[int, ...] = ()
    group: str | None = None
    everything: bool = False
    label: str = ""
    kind: str = ""
    how: str = ""

    @property
    def text(self) -> str:
        count = len(self.ids)
        return {
            REMOVE: f"Remove {count_words(count, 'photo', 'photos')}",
            RESTORE: "Put photos back",
            DELETE: "Delete photos forever",
            DISMISS: "Leave these photos alone",
        }.get(self.action, "library action")


@dataclass(frozen=True)
class RemovedResult:
    """What the worker answers: Removed as it now stands, what each group would cost to delete, and how the click went."""

    view: RemovedView
    #: `group ref -> Coverage`, and `""` for everything in Removed together.
    coverage: dict[str, Coverage] = field(default_factory=dict)
    action: str | None = None
    done: int = 0
    #: Files that could not be acted on, with the reason for each.
    refused: tuple[tuple[int, str], ...] = ()
    failed: int = 0
    gone: int = 0
    recycled: int = 0
    removal_ref: str = ""


@dataclass(frozen=True)
class VideosRequest:
    """One owner click about the videos folder.

    With no action it is a question: what would using `root` as the videos
    folder move (the plan). `MOVE` moves what the saved settings ask for,
    `previous_root` being the videos folder they named before the change.
    `PUT_BACK` returns `ids` to the photos folder; `SEEN` only marks the
    Home notice about them read.
    """

    action: str | None = None
    root: str | None = None
    clips_with_photo: bool = True
    previous_root: str | None = None
    ids: tuple[int, ...] = ()

    @property
    def text(self) -> str:
        return {MOVE: "Move videos", PUT_BACK: "Put videos back", SEEN: "videos notice read"}.get(
            self.action or "", "read videos"
        )


@dataclass(frozen=True)
class VideosResult:
    """The plan for a videos folder (a question) or how a move went (an action)."""

    action: str | None = None
    root: str | None = None
    #: The plan: how many videos would move there and back, their bytes, the room there, whether it can be reached.
    to_videos: int = 0
    to_photos: int = 0
    bytes: int = 0
    free: int | None = None
    available: bool = True
    fits: bool = True
    clips_staying: int = 0
    in_place: int = 0
    #: A move: how many moved, failed, were skipped; the worker's sentence when it refused.
    moved: int = 0
    failed: int = 0
    skipped: int = 0
    message: str = ""
    #: The videos the folder scan moved that Home has not been acknowledged for, as `(file id, name)`.
    found: tuple[tuple[int, str], ...] = ()


# ----------------------------------------------------------------------
# Words
# ----------------------------------------------------------------------


def count_words(n: int, one: str, many: str) -> str:
    return f"{n:,} {one if n == 1 else many}"


def size_words(size: int | None) -> str:
    """Bytes as a person reads them: `340 KB`, `1.2 GB`."""
    if not size:
        return "0 KB"
    value = float(size)
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit in ("bytes", "KB") or value >= 100 else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} bytes"


def remove_label(n: int) -> str:
    """The Remove button's words."""
    return "Remove…" if n != 1 else "Remove"


def remove_confirmation(
    n: int, *, unsure: int = 0, in_albums: int = 0, in_book: int = 0, what: str = ""
) -> tuple[str, str, str] | None:
    """The question asked before a removal, as `(title, body, button)`, or None when no question is needed.

    A small removal of plain photos is not asked about: it goes to Removed
    and one click puts it back. A large one, or one that takes photos out
    of an album or the photo book, or that includes photos PhotoFlow only
    guessed the kind of, is.
    """
    if n <= CONFIRM_OVER and not (unsure or in_albums or in_book):
        return None
    subject = what or count_words(n, "photo", "photos")
    lines = [
        f"{'It goes' if n == 1 else 'They go'} to Removed, out of your photos. "
        f"You can put {'it' if n == 1 else 'them'} back any time until you empty Removed."
    ]
    if unsure:
        lines.append(
            f"{count_words(unsure, 'of these is', 'of these are')} only a guess on PhotoFlow's part. "
            "Look them over first if you are not sure."
        )
    if in_albums:
        lines.append(f"{count_words(in_albums, 'is', 'are')} in an album and will leave it.")
    if in_book:
        lines.append(f"{count_words(in_book, 'is', 'are')} in a photo book year and will not be in the next copy.")
    lines.append("iCloud is not touched. PhotoFlow will not bring them back from iCloud or a folder.")
    return (f"Remove {subject}?", "\n\n".join(lines), f"Remove {n:,}")


def removed_words(result: RemovedResult) -> str:
    """One sentence after a click."""
    refused = len(result.refused)
    tail = ""
    if refused:
        tail += f" {count_words(refused, 'photo', 'photos')} could not be changed: {result.refused[0][1]}."
    if result.failed:
        tail += f" {count_words(result.failed, 'photo', 'photos')} could not be moved and stayed where {'it was' if result.failed == 1 else 'they were'}."
    if result.action == REMOVE:
        if not result.done:
            return ("Nothing was removed." + tail).strip()
        return f"{count_words(result.done, 'photo', 'photos')} moved to Removed.{tail}"
    if result.action == RESTORE:
        gone = f" {count_words(result.gone, 'file was', 'files were')} no longer in the Removed folder." if result.gone else ""
        return f"{count_words(result.done, 'photo', 'photos')} put back.{gone}{tail}"
    if result.action == DELETE:
        where = " They are in the Recycle Bin." if result.recycled and result.recycled == result.done else ""
        return f"{count_words(result.done, 'photo', 'photos')} deleted.{where}{tail}"
    if result.action == DISMISS:
        return "PhotoFlow will not suggest those again."
    return ""


def removed_summary(view: RemovedView) -> str:
    if not view.files:
        return "Nothing is in Removed."
    return (
        f"{count_words(view.files, 'photo', 'photos')}, {size_words(view.bytes)}. "
        "They stay here until you delete them. PhotoFlow never empties this on its own."
    )


def group_when(group: RemovedGroup, timezone: str | None = None) -> str:
    """`Removed Dec 9` for a removal, `Extra copies, Dec 9` for a duplicate consolidation."""
    try:
        moment = datetime.fromisoformat(group.when.replace("Z", "+00:00"))
        if timezone:
            from zoneinfo import ZoneInfo

            moment = moment.astimezone(ZoneInfo(timezone))
        day = f"{moment.strftime('%b')} {moment.day}, {moment.year}"
    except (ValueError, KeyError):
        day = group.when[:10]
    return f"Removed {day}" if group.kind == "removal" else f"Extra copies, removed {day}"


def delete_confirmation(n: int, size: int, coverage: Coverage | None, *, recycle: bool) -> tuple[str, str, int]:
    """The delete-forever question as `(title, body, only copies)`.

    The body says first what cannot be got back: the files PhotoFlow knows
    of nowhere else. `only copies` is how many those are, so the dialog can
    offer to delete everything but them.
    """
    only = len(coverage.only_copy) if coverage is not None else 0
    cloud = len(coverage.in_icloud) if coverage is not None else 0
    other = len(coverage.elsewhere) if coverage is not None else 0
    lines = []
    if only:
        lines.append(
            f"{count_words(only, 'of these exists', 'of these exist')} nowhere else that PhotoFlow knows of. "
            f"Deleting {'it' if only == 1 else 'them'} deletes the only copy."
        )
    if cloud:
        lines.append(f"{count_words(cloud, 'is', 'are')} still in iCloud.")
    if other:
        lines.append(f"{count_words(other, 'has', 'have')} another copy in your photos or in a folder you added.")
    if coverage is None:
        lines.append("PhotoFlow could not check where else these exist.")
    lines.append(
        "They go to the Windows Recycle Bin, where you can still get them back until it is emptied. "
        "A file too big for the Recycle Bin is deleted outright."
        if recycle
        else "This cannot be undone."
    )
    lines.append("PhotoFlow will not download them again.")
    title = f"Delete {count_words(n, 'photo', 'photos')} forever? ({size_words(size)})"
    return (title, "\n\n".join(lines), only)


def duplicates_heading(exact_groups: int, exact_extra: int, lookalike_groups: int, reclaim: int) -> str:
    if not exact_groups and not lookalike_groups:
        return "No duplicates."
    parts = []
    if exact_groups:
        parts.append(f"{count_words(exact_extra, 'extra exact copy', 'extra exact copies')}")
    if lookalike_groups:
        parts.append(f"{count_words(lookalike_groups, 'set of look-alikes', 'sets of look-alikes')}")
    return f"{' and '.join(parts)}. Removing the extras frees about {size_words(reclaim)}."


# -- videos ------------------------------------------------------------


def videos_row_words(root: str | None, *, reachable: bool = True) -> str:
    """The line under "Your videos" in Settings."""
    if not root:
        return "Off. Videos go in your photos folder with everything else."
    if not reachable:
        return f"{root} can't be reached right now. New videos wait until it is back; photos carry on."
    return root


def videos_offer(result: VideosResult) -> tuple[str, str, str | None]:
    """The one-time question after choosing a videos folder, as `(title, body, move button or None)`.

    None for the button means there is nothing to move, or it cannot be
    moved now; the folder is still saved for new videos.
    """
    back = result.to_photos
    if back and not result.to_videos:
        # The other direction: the folder was turned off, or Live Photo
        # clips go back beside their photos.
        lines = [
            f"{count_words(back, 'video', 'videos')} ({size_words(result.bytes)}) "
            f"{'is' if back == 1 else 'are'} in your videos folder now and would be filed with your photos."
        ]
        title = "Move these videos back with your photos?"
        if not result.available:
            lines.append("A folder can't be reached right now, so they can't be moved yet.")
            return (title, "\n\n".join(lines), None)
        if not result.fits:
            lines.append("There is not enough room in your photos folder, so they can't be moved.")
            return (title, "\n\n".join(lines), None)
        lines.append("Each one is copied, checked, and only then taken out of the videos folder. Leaving them where they are is fine too.")
        return (title, "\n\n".join(lines), f"Move {count_words(back, 'video', 'videos')}")
    n = result.to_videos
    if not n:
        if result.root is None:
            return ("Videos will be filed with your photos from now on", "There are no videos to move back.", None)
        return (
            "Videos will go here from now on",
            "There are no videos in your photos folder to move."
            + (f" {count_words(result.clips_staying, 'Live Photo clip stays', 'Live Photo clips stay')} with its photo." if result.clips_staying else ""),
            None,
        )
    lines = [f"{count_words(n, 'video', 'videos')} ({size_words(result.bytes)}) {'is' if n == 1 else 'are'} in your photos folder now."]
    if result.clips_staying:
        lines.append(f"{count_words(result.clips_staying, 'Live Photo clip stays', 'Live Photo clips stay')} with {'its photo' if result.clips_staying == 1 else 'their photos'}.")
    if not result.available:
        lines.append("That folder can't be reached right now, so they can't be moved yet.")
        return ("Move the videos you already have?", "\n\n".join(lines), None)
    if not result.fits:
        room = size_words(result.free) if result.free is not None else "not enough"
        lines.append(f"There is only {room} free there, so they can't be moved.")
        return ("Move the videos you already have?", "\n\n".join(lines), None)
    if result.free is not None:
        lines.append(f"There is {size_words(result.free)} free there.")
    lines.append(
        "Each video keeps its year and month folder. Each one is copied, checked, and only then taken out of the photos folder."
    )
    lines.append(
        "If your photos folder syncs with OneDrive, it may warn that many files were deleted. That is this move."
    )
    return ("Move the videos you already have?", "\n\n".join(lines), f"Move {count_words(n, 'video', 'videos')}")


def videos_result_words(result: VideosResult) -> str:
    if result.action == PUT_BACK:
        return f"{count_words(result.moved, 'video', 'videos')} put back in your photos folder." + (
            f" {count_words(result.failed, 'video', 'videos')} could not be moved." if result.failed else ""
        )
    if result.action != MOVE:
        return ""
    if result.message and not result.moved:
        return result.message[:1].upper() + result.message[1:] + "."
    words = f"{count_words(result.moved, 'video', 'videos')} moved."
    if result.failed:
        words += f" {count_words(result.failed, 'video', 'videos')} could not be moved and stayed where {'it was' if result.failed == 1 else 'they were'}."
    return words
