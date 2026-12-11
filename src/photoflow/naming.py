"""The library file-name template: `[library] name_format`.

A name format is a template of `{token}` placeholders and literal text. The
file's extension is not part of it: the staged file's own, lower-cased, is
always appended. The default, `{stem}-{id}`, is the rule slice 5 shipped
(`IMG_4821-3fa91c2e.heic`), so an install that never sets a format sees no
change.

Tokens (dates are the chosen date read in `[period] timezone`, the same
reading that picks the year and month folder):

    {year} {month} {day} {hour} {minute} {second}   zero-padded parts
    {date}   YYYYMMDD
    {time}   HHMMSS
    {stem}   the original filename's stem
    {source} the source's name
    {id}     the first eight hex digits of the file's sha256 (a Live
             Photo's video half takes its still's)

The result is sanitised to `[0-9A-Za-z._-]`. A format may not contain a
path separator, an unknown token or unbalanced braces, and must yield a
non-empty name. A name over 200 characters is cut and ends on `-<id>`; a
Windows device name (`CON`, `NUL`, `COM1`, ...) gets a trailing `_`. The `{id}` is the tie-breaker: when a format leaves it out
and two different files would share a name in one folder, `-<id>` is
appended to the later one, then `-2`, `-3`, ...; a format that carries it
steps straight to `-2`, `-3`, ..., as before.
"""

from __future__ import annotations

import re
from datetime import datetime

__all__ = [
    "DEFAULT_FOLDER_LAYOUT",
    "DEFAULT_NAME_FORMAT",
    "FolderLayoutError",
    "LAYOUT_PRESETS",
    "LAYOUT_TOKENS",
    "MONTH_NAMES",
    "layout_caution",
    "layout_parts",
    "parse_folder",
    "render_folder",
    "show_layout",
    "validate_folder_layout",
    "NAME_PRESETS",
    "NameFormatError",
    "TOKENS",
    "has_id",
    "ordinal_name",
    "render_name",
    "validate_name_format",
]

DEFAULT_NAME_FORMAT = "{stem}-{id}"

#: `(label, format)` for the Settings choices; the first is the default.
NAME_PRESETS: tuple[tuple[str, str], ...] = (
    ("Original name and ID", DEFAULT_NAME_FORMAT),
    ("Date, time and original name", "{date}_{time}_{stem}"),
    ("Date and time only", "{date}_{time}"),
)

#: `[library] folder_layout`: the folders a file is filed under, inside the
#: photos folder and the videos folder alike. `/` separates folder levels
#: (`\\` is read as `/`); the default is the year and month PhotoFlow has
#: always used. Any shape is allowed: the owner drives it.
DEFAULT_FOLDER_LAYOUT = "{year}/{month}"

#: `(label, layout)` for the Settings choices; the first is the default.
LAYOUT_PRESETS: tuple[tuple[str, str], ...] = (
    ("Year, then month", DEFAULT_FOLDER_LAYOUT),
    ("Year, then month with its name", "{year}/{month}-{month_name}"),
    ("Year, then year-month", "{year}/{year}-{month}"),
    ("Year, month, day", "{year}/{month}/{day}"),
)

LAYOUT_TOKENS = ("year", "month", "month_name", "month_short", "day")

#: English only, whatever the display language: one library reads the same on every machine.
MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)

TOKENS = ("year", "month", "day", "hour", "minute", "second", "date", "time", "stem", "source", "id")

_TOKEN = re.compile(r"\{([^{}]*)\}")
_UNSAFE = re.compile(r"[^0-9A-Za-z._-]")
_MAX_FORMAT = 120
#: The longest rendered name before its extension. A filesystem component
#: holds 255; this leaves room for the extension, `.partial` and the
#: `-<id>-<n>` tie-breakers, so a long stem repeated by the template can
#: never make placement (or its rollback) fail.
MAX_BASE = 200
#: Windows device names, reserved with any extension.
_DEVICE = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?=\.|$)", re.IGNORECASE)


class NameFormatError(ValueError):
    """The name format cannot be used."""


class FolderLayoutError(ValueError):
    """The folder layout cannot be used."""


_MAX_LAYOUT = 120
_MAX_LEVELS = 6
#: What a folder name may hold besides tokens: letters, digits, space and `. _ -`.
_LAYOUT_UNSAFE = re.compile(r"[^0-9A-Za-z._ {}-]")


def _layout_levels(text: str) -> list[str]:
    return text.replace("\\", "/").split("/")


def validate_folder_layout(text: str) -> str:
    """The layout with `/` between levels, or `FolderLayoutError` saying what is wrong with it.

    The checks are about safety, not taste: known tokens only, no level
    that is empty, `.` or `..`, nothing Windows refuses in a folder name, no
    drive or leading separator. A layout without a month, or without any
    date at all, is allowed (`layout_caution` has the words for it).
    """
    if not isinstance(text, str) or not text.strip():
        raise FolderLayoutError("the folder layout is empty")
    if len(text) > _MAX_LAYOUT:
        raise FolderLayoutError(f"the folder layout is longer than {_MAX_LAYOUT} characters")
    if any(ord(c) < 32 for c in text):
        raise FolderLayoutError("the folder layout cannot contain control characters")
    levels = _layout_levels(text)
    if len(levels) > _MAX_LEVELS:
        raise FolderLayoutError(f"the folder layout has more than {_MAX_LEVELS} folder levels")
    for level in levels:
        if not level.strip():
            raise FolderLayoutError("the folder layout has an empty folder level (a leading, trailing or doubled \\)")
        for name in _TOKEN.findall(level):
            if name not in LAYOUT_TOKENS:
                raise FolderLayoutError(
                    f"{{{name}}} is not something PhotoFlow knows; use {', '.join('{' + t + '}' for t in LAYOUT_TOKENS)}"
                )
        bare = _TOKEN.sub("", level)
        if "{" in bare or "}" in bare:
            raise FolderLayoutError("the folder layout has an unmatched brace")
        bad = _LAYOUT_UNSAFE.search(level)
        if bad is not None:
            raise FolderLayoutError(
                f"the folder layout cannot contain {bad.group(0)!r}; use letters, digits, spaces and . _ -"
            )
        if level != level.strip() or level.endswith("."):
            raise FolderLayoutError("a folder name cannot start or end with a space, or end with a dot")
        rendered = _render_level(level, datetime(2025, 1, 2))
        if rendered in (".", "..") or _DEVICE.match(rendered):
            raise FolderLayoutError(f"{rendered!r} cannot be used as a folder name")
        if rendered.lower() == "set-aside":
            raise FolderLayoutError("set-aside is the folder PhotoFlow keeps removed photos in")
    return "/".join(levels)


def _render_level(level: str, moment: datetime) -> str:
    values = {
        "year": f"{moment.year:04d}",
        "month": f"{moment.month:02d}",
        "day": f"{moment.day:02d}",
        "month_name": MONTH_NAMES[moment.month - 1],
        "month_short": MONTH_NAMES[moment.month - 1][:3],
    }
    return _TOKEN.sub(lambda match: values.get(match.group(1), ""), level)


def render_folder(layout: str, moment: datetime) -> tuple[str, ...]:
    """The folder names, outermost first, one file dated `moment` is filed under."""
    return tuple(_render_level(level, moment) for level in _layout_levels(layout))


_LEVEL_PATTERNS = {
    "year": r"(?P<year%d>\d{4})",
    "month": r"(?P<month%d>\d{2})",
    "day": r"(?P<day%d>\d{2})",
    "month_name": "(?P<month_name%d>" + "|".join(MONTH_NAMES) + ")",
    "month_short": "(?P<month_short%d>" + "|".join(name[:3] for name in MONTH_NAMES) + ")",
}


def parse_folder(layout: str, parts: tuple[str, ...] | list[str]) -> dict[str, int] | None:
    """The `year`, `month` and `day` a folder path says under `layout`, or None when it is not that layout's shape.

    The reverse of `render_folder`, for a folder the owner filed a photo in
    by hand: only the parts the layout carries are returned, and a folder
    whose tokens disagree with each other (`2025/07-June`) is not the shape.
    """
    levels = _layout_levels(layout)
    if len(levels) != len(parts):
        return None
    found: dict[str, int] = {}
    count = 0
    for level, part in zip(levels, parts):
        pattern = ""
        position = 0
        for match in _TOKEN.finditer(level):
            pattern += re.escape(level[position:match.start()])
            pattern += _LEVEL_PATTERNS[match.group(1)] % count
            count += 1
            position = match.end()
        pattern += re.escape(level[position:])
        got = re.fullmatch(pattern, part)
        if got is None:
            return None
        for key, text in got.groupdict().items():
            name = key.rstrip("0123456789")
            if name == "month_name":
                name, value = "month", MONTH_NAMES.index(text) + 1
            elif name == "month_short":
                name, value = "month", [m[:3] for m in MONTH_NAMES].index(text) + 1
            else:
                value = int(text)
            if found.setdefault(name, value) != value:
                return None
    if not 1 <= found.get("month", 1) <= 12 or not 1 <= found.get("day", 1) <= 31:
        return None
    if "year" in found and not 1900 <= found["year"] <= 2099:
        return None
    return found


def layout_parts(layout: str) -> frozenset[str]:
    """Which of `year`, `month` and `day` a layout's folders carry."""
    names = set(_TOKEN.findall(layout))
    parts = set()
    if "year" in names:
        parts.add("year")
    if names & {"month", "month_name", "month_short"}:
        parts.add("month")
    if "day" in names:
        parts.add("day")
    return frozenset(parts)


def show_layout(layout: str) -> str:
    """The layout as the owner types and reads it, with Windows separators."""
    return layout.replace("/", "\\")


def layout_caution(layout: str) -> str | None:
    """Words for a layout that is allowed but unusual, or None. Never a refusal."""
    names = set(_TOKEN.findall(layout))
    if not names:
        return "This layout has no date in it, so every photo goes into one folder."
    if "year" not in names:
        return "This layout has no year, so the same month of different years shares a folder."
    if not names & {"month", "month_name", "month_short"}:
        return "This layout has no month, so each year becomes one folder."
    return None


def validate_name_format(text: str) -> str:
    """The format, or `NameFormatError` saying what is wrong with it."""
    if not isinstance(text, str) or not text.strip():
        raise NameFormatError("the file name format is empty")
    if len(text) > _MAX_FORMAT:
        raise NameFormatError(f"the file name format is longer than {_MAX_FORMAT} characters")
    if "/" in text or "\\" in text:
        raise NameFormatError("the file name format cannot contain a path separator (/ or \\)")
    if "\x00" in text or any(ord(c) < 32 for c in text):
        raise NameFormatError("the file name format cannot contain control characters")
    names = _TOKEN.findall(text)
    for name in names:
        if name not in TOKENS:
            raise NameFormatError(f"unknown name token {{{name}}}; use {', '.join('{' + t + '}' for t in TOKENS)}")
    if "{" in _TOKEN.sub("", text) or "}" in _TOKEN.sub("", text):
        raise NameFormatError("the file name format has an unmatched brace")
    if not names:
        raise NameFormatError("the file name format needs at least one token, such as {date} or {id}")
    sample = render_name(
        text, stem="IMG_0001", source="source", fingerprint="0123abcd", moment=datetime(2025, 1, 2, 3, 4, 5)
    )
    if not sample:
        raise NameFormatError("the file name format gives an empty name")
    return text


def has_id(text: str) -> bool:
    """True when the format carries the `{id}` token itself."""
    return "{id}" in text


def render_name(text: str, *, stem: str, source: str, fingerprint: str, moment: datetime) -> str:
    """The sanitised file name (no extension) for one file under `text`.

    `moment` is the chosen date already read in the configured zone.
    """
    values = {
        "year": f"{moment.year:04d}",
        "month": f"{moment.month:02d}",
        "day": f"{moment.day:02d}",
        "hour": f"{moment.hour:02d}",
        "minute": f"{moment.minute:02d}",
        "second": f"{moment.second:02d}",
        "date": f"{moment.year:04d}{moment.month:02d}{moment.day:02d}",
        "time": f"{moment.hour:02d}{moment.minute:02d}{moment.second:02d}",
        "stem": stem,
        "source": source,
        "id": fingerprint,
    }
    rendered = _TOKEN.sub(lambda match: values.get(match.group(1), ""), text)
    name = _UNSAFE.sub("_", rendered).strip("._")
    if len(name) > MAX_BASE:
        # Truncate the variable part and end on the identifier, so the
        # shortened name is unique to the file and the same on every rerun.
        keep = MAX_BASE - len(fingerprint) - 1
        name = f"{name[:keep].rstrip('._')}-{fingerprint}"
    # A device name stays reserved whatever its extension (CON.2025.jpg),
    # so the first dotted part gets a trailing underscore.
    return _DEVICE.sub(lambda match: f"{match.group(0)}_", name)


def ordinal_name(base: str, fingerprint: str, suffix: str, ordinal: int, *, with_id: bool) -> str:
    """The `ordinal`-th candidate name for `base`: the name, then its tie-breakers.

    A format with `{id}` goes `base`, `base-2`, `base-3`. One without goes
    `base`, `base-<id>`, `base-<id>-2`, `base-<id>-3`.
    """
    if ordinal <= 1:
        return f"{base}{suffix}"
    if with_id:
        return f"{base}-{ordinal}{suffix}"
    if ordinal == 2:
        return f"{base}-{fingerprint}{suffix}"
    return f"{base}-{fingerprint}-{ordinal - 1}{suffix}"
