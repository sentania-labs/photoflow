'Where photoflow finds things when it is a frozen exe, and when it is not.'

from __future__ import annotations

import os
import sys
from pathlib import Path

__all__ = [
    "is_frozen",
    "stdin_is_interactive",
    "meipass",
    "local_app_data_root",
    "working_folder",
    "default_photos_folder",
    "default_photo_books_folder",
    "default_config_path",
    "describe_config_path",
    "resource_path",
    "read_license_notice",
    "LicenseResourceMissing",
    "APP_DIR_NAME",
    "CONFIG_FILE_NAME",
    "NOTICE_RESOURCE",
    "LGPL_TEXT_RESOURCE",
    "LICENSE_TEXT_RESOURCES",
]

#: The per-user directory photoflow owns under the local application-data
#: root. Lowercase because the rest of the project's paths are.
APP_DIR_NAME = "photoflow"

#: The folder PhotoFlow keeps its own working files in, under the local
#: application-data root: the catalog, downloads waiting for a date, logs,
#: iCloud sessions and thumbnails. Capitalised the way people see it; Windows
#: treats it as the same folder as `APP_DIR_NAME` above.
WORKING_DIR_NAME = "PhotoFlow"

CONFIG_FILE_NAME = "config.toml"

#: The unfrozen default, unchanged from what the CLI has always used.
REPO_RELATIVE_CONFIG = Path("config") / CONFIG_FILE_NAME

#: The notice itself. Required: if this is missing the licence surface is
#: broken and the self-test says so.
NOTICE_RESOURCE = "NOTICE.md"

#: The full GNU LGPL v3 text. REQUIRED, not optional: `PhotoFlow.exe`
#: distributes LGPL PySide6/Qt, so shipping the full licence text is a
#: compliance obligation the license-access contract), and a build that omits it must
#: fail rather than ship. If this resource is absent or empty,
#: `read_license_notice()` raises `LicenseResourceMissing` exactly as a missing
#: `NOTICE.md` does, and the `licenses_present` self-test goes red.
LGPL_TEXT_RESOURCE = "licenses/LGPL-3.0.txt"

#: Further full licence texts, appended when present. Genuinely optional,
#: unlike `LGPL_TEXT_RESOURCE` above. LGPL v3 incorporates the terms of GPL v3
#: by reference, so the GPL v3 text ships alongside it, but the primary
#: compliance obligation is the LGPL text and only that one is required.
LICENSE_TEXT_RESOURCES = ("licenses/GPL-3.0.txt",)


class LicenseResourceMissing(RuntimeError):
    """The licence notice could not be found or was empty.

    Its own type because "the notice did not ship" is a compliance problem
    rather than an ordinary IO error, and the self-test reports it as one.
    """


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def stdin_is_interactive() -> bool:
    """Whether standard input is attached to a usable interactive terminal."""
    try:
        return bool(sys.stdin is not None and sys.stdin.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def meipass() -> Path | None:
    """PyInstaller's unpack root, or `None` when not running frozen.

    Under `--onefile` this is a temp directory that exists only for the life
    of the process. Nothing photoflow writes may ever land under it: it is
    deleted on exit, so a config written there is a config silently thrown
    away. That is what the self-test's `config_path_resolved` check asserts
    against.
    """
    root = getattr(sys, "_MEIPASS", None)
    return Path(root) if root else None


def local_app_data_root() -> Path:
    """The per-user writable root photoflow keeps its config under.

    `%LOCALAPPDATA%` on Windows, which is always set on a real Windows
    session. It is read through `os.environ.get` rather than `os.environ[...]`
    anyway, because an unguarded subscript turns a missing variable into a
    `KeyError` from inside a path resolver, and the whole point of this
    function is that callers get a path.

    What happens when it is unset is therefore decided here rather than by a
    traceback:

      * `%LOCALAPPDATA%` set and non-empty: use it.
      * unset, empty, or whitespace, on Windows: `Path.home() / "AppData/Local"`, which is
        what the variable points at on every default install.
      * anywhere else (the tests run on Linux, and so does CI): the XDG
        location `$XDG_DATA_HOME` or `Path.home() / ".local/share"`. Not a Windows-shaped
        path invented on a POSIX box, because a test that asserts on a made-up
        `AppData` under `/home` is asserting on nothing real.

    The result is absolute in every branch. `config_path_resolved` asserts
    that, so a relative answer here is a failing check rather than a mystery.
    """
    local_app_data = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local_app_data:
        return Path(local_app_data)

    if sys.platform.startswith("win"):
        return Path.home() / "AppData" / "Local"

    xdg = (os.environ.get("XDG_DATA_HOME") or "").strip()
    if xdg:
        return Path(xdg)
    return Path.home() / ".local" / "share"


def working_folder() -> Path:
    """Where PhotoFlow's own working files go: `<local app data>/PhotoFlow`.

    The one definition of the default working folder. Local rather than
    roaming application data because staging holds large files that must not
    follow a user profile around a domain. These are PhotoFlow's files only.
    The photo library and the Shutterfly export are the owner's and default
    to the Pictures folder instead (`default_photos_folder`).
    """
    return local_app_data_root() / WORKING_DIR_NAME


def default_photos_folder() -> Path:
    """The folder offered for the photos: Pictures > PhotoFlow."""
    return Path.home() / "Pictures" / "PhotoFlow"


def default_photo_books_folder(library: Path) -> Path:
    """Where the Shutterfly export goes by default: a sibling of the photos folder.

    `<library name> photo books` beside the library, so it is never inside it.
    A drive's top folder has no "beside", so that case falls back to a folder
    in the working folder.
    """
    if library.name and library.parent != library:
        return library.parent / f"{library.name} photo books"
    return working_folder() / "Photo books"


def default_config_path() -> Path:
    'Where photoflow looks when `--config` was not given.'
    if is_frozen():
        return (local_app_data_root() / APP_DIR_NAME / CONFIG_FILE_NAME).resolve()
    return REPO_RELATIVE_CONFIG


def describe_config_path(path: Path | None = None) -> str:
    'The absolute path, as a string, for showing a human.'
    target = path if path is not None else default_config_path()
    return str(Path(target).resolve())


def resource_path(relative: str) -> Path:
    """Resolve a bundled data file, frozen or not.

    Frozen: relative to `sys._MEIPASS`, which is where PyInstaller unpacks
    `datas`. Onefile changes where that root is (a temp directory rather than
    `_internal/`), not the tree beneath it, so the `datas` destination names
    carry over verbatim and so does this.

    Not frozen: relative to the repository root, three parents up from this
    file (`src/photoflow/runtime.py`).
    """
    root = meipass()
    if root is None:
        root = Path(__file__).resolve().parents[2]
    return root / Path(relative)


def read_license_notice() -> str:
    'The full licence text to show in the tab and write with `--licenses`.'
    notice = resource_path(NOTICE_RESOURCE)
    try:
        text = notice.read_text(encoding="utf-8")
    except OSError as exc:
        raise LicenseResourceMissing(
            f"the licence notice did not ship with this build: {notice} ({exc})"
        ) from exc
    if not text.strip():
        raise LicenseResourceMissing(f"the licence notice is empty: {notice}")

    parts = [text.rstrip()]

    # The full LGPL v3 text is a hard requirement, not an optional extra.
    lgpl = resource_path(LGPL_TEXT_RESOURCE)
    try:
        lgpl_text = lgpl.read_text(encoding="utf-8")
    except OSError as exc:
        raise LicenseResourceMissing(
            f"the full LGPL v3 licence text did not ship with this build: {lgpl} ({exc})"
        ) from exc
    if not lgpl_text.strip():
        raise LicenseResourceMissing(f"the full LGPL v3 licence text is empty: {lgpl}")
    parts.append(
        f"\n\n{'=' * 70}\n{LGPL_TEXT_RESOURCE}\n{'=' * 70}\n\n{lgpl_text.rstrip()}"
    )

    zone_licenses = resource_path("licenses/tzfpy")
    zone_files = [c for c in sorted(zone_licenses.glob("*")) if c.is_file()]
    if not zone_files:
        raise LicenseResourceMissing(
            f"the time zone lookup licence texts did not ship with this build: {zone_licenses}"
        )
    for candidate in zone_files:
        try:
            zone_text = candidate.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise LicenseResourceMissing(
                f"a time zone lookup licence text could not be read: {candidate} ({exc})"
            ) from exc
        parts.append(f"\n\n{candidate.name}\n\n{zone_text.rstrip()}")

    for name in LICENSE_TEXT_RESOURCES:
        candidate = resource_path(name)
        try:
            extra = candidate.read_text(encoding="utf-8")
        except OSError:
            continue
        if extra.strip():
            parts.append(f"\n\n{'=' * 70}\n{name}\n{'=' * 70}\n\n{extra.rstrip()}")
    return "\n".join(parts) + "\n"
