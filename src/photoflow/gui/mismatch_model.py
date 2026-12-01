'Plain-language presentation of catalog folder/date mismatches.'

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from photoflow.mismatch import MismatchItem, MismatchView

__all__ = [
    "LEAVE",
    "MENTION_AGAIN",
    "MOVE",
    "MismatchRequest",
    "MismatchResult",
    "added_caption",
    "folder_words",
    "left_title",
    "move_label",
    "moved_words",
    "notice_detail",
    "notice_title",
    "page_subtitle",
    "page_title",
    "taken_words",
]

MOVE, LEAVE, MENTION_AGAIN = "move", "leave", "again"

MONTHS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)


@dataclass(frozen=True)
class MismatchRequest:
    """One owner click for the worker: move these photos, leave them where they are, or mention them again."""

    action: str
    ids: tuple[int, ...]

    @property
    def label(self) -> str:
        return {MOVE: "Move photos", LEAVE: "Leave photos where they are", MENTION_AGAIN: "Mention photos again"}.get(
            self.action, "wrong-folder action"
        )


@dataclass(frozen=True)
class MismatchResult:
    """What the worker answers: the list as it now stands and, after a move, how it went."""

    view: MismatchView
    action: str | None = None
    moved: int = 0
    failed: int = 0
    skipped: int = 0


def folder_words(folder: tuple[str, str]) -> str:
    """`("2025", "06")` as `2025 › June`."""
    year, month = folder
    return f"{year} › {MONTHS[int(month) - 1]}"


def taken_words(chosen: str) -> str:
    """The date a photo says it was taken, as `June 14, 2025`."""
    day = date.fromisoformat(chosen[:10])
    return f"{MONTHS[day.month - 1]} {day.day}, {day.year}"


def added_caption(item: MismatchItem) -> str:
    """The file's name and the day it was noticed: `IMG_4821.JPG · you added it Nov 24`."""
    if not item.noticed:
        return item.name
    day = date.fromisoformat(item.noticed)
    return f"{item.name} · you added it {MONTHS[day.month - 1][:3]} {day.day}"


def _count(n: int, one: str, many: str) -> str:
    return f"{n:,} {one if n == 1 else many}"


def notice_title(n: int) -> str:
    """The Home row's headline."""
    return f"{_count(n, 'photo', 'photos')} you added may be in the wrong folder"


def notice_detail(n: int) -> str:
    """The Home row's second line."""
    if n == 1:
        return "Its date doesn't match the folder it is in. Nothing has been moved."
    return "Their dates don't match the folders they are in. Nothing has been moved."


def left_title(n: int) -> str:
    """The Home row's headline when every photo is left where it is and none is still in question."""
    return f"{_count(n, 'photo', 'photos')} you chose to leave where {'it is' if n == 1 else 'they are'}"


def page_title(n: int) -> str:
    return "This photo may be in the wrong folder" if n == 1 else f"{n:,} photos may be in the wrong folder"


def page_subtitle(n: int) -> str:
    if n == 1:
        return "You added it yourself. PhotoFlow hasn't moved it."
    return "You added these yourself. PhotoFlow hasn't moved any of them. Click a photo to look at it on its own."


def move_label(n: int, target: tuple[str, str] | None = None) -> str:
    """A Move button's words: `Move it to 2025 › June`, `Move these 5` or `Move all 12`."""
    if target is not None and n == 1:
        return f"Move it to {folder_words(target)}"
    return f"Move these {n:,}"


def moved_words(result: MismatchResult) -> str:
    """One sentence after a click, in plain words."""
    if result.action == MOVE:
        if result.failed:
            return (
                f"{_count(result.moved, 'photo was', 'photos were')} moved. "
                f"{_count(result.failed, 'photo', 'photos')} could not be moved and stayed where it was."
            )
        if result.skipped and not result.moved:
            return "Those photos were already in a folder that fits, so nothing moved."
        return f"{_count(result.moved, 'photo was', 'photos were')} moved to the folder its date says."
    if result.action == LEAVE:
        return "Those photos stay where they are, and PhotoFlow won't mention them again."
    if result.action == MENTION_AGAIN:
        return "PhotoFlow will mention those photos again."
    return ""
