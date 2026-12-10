"""Deleting one file for good: the Windows Recycle Bin where there is one, a plain delete where there is not.

The one place in PhotoFlow that deletes a file the owner did not ask it to
copy first. `photoflow.remove.delete_forever` is the only caller, and it
only ever names a file sitting in the Removed folder.
"""

from __future__ import annotations

import sys
from pathlib import Path

__all__ = ["DELETED", "RECYCLED", "has_recycle_bin", "send_to_trash"]

#: The file went through the shell's delete on a drive that has a Recycle Bin.
RECYCLED = "recycled"
#: The file was unlinked.
DELETED = "deleted"


def send_to_trash(path: Path) -> str:
    """Delete one file, through the Recycle Bin on Windows. Returns `RECYCLED` or `DELETED`.

    Raises `OSError` when the file could not be deleted either way; the
    file is then still there.
    """
    if sys.platform == "win32" and has_recycle_bin(path) and _recycle_windows(path):
        return RECYCLED
    path.unlink()
    return DELETED


def has_recycle_bin(path: Path) -> bool:
    """Whether the drive `path` is on keeps a Recycle Bin: a fixed local drive on Windows.

    A network share, a mapped drive and most removable drives have none;
    the shell deletes there for good and says nothing, so those are
    deleted plainly and reported as deleted, never as recycled.
    """
    if sys.platform != "win32":
        return False
    try:  # pragma: no cover - Windows only
        import ctypes
        import os

        drive = os.path.splitdrive(os.path.abspath(path))[0]
        if not drive or drive.startswith("\\\\"):
            return False
        drive_fixed = 3
        return ctypes.windll.kernel32.GetDriveTypeW(drive + "\\") == drive_fixed
    except Exception:  # noqa: BLE001 - not knowing is "no": the words then promise nothing
        return False


def _recycle_windows(path: Path) -> bool:  # pragma: no cover - Windows only
    """Ask the shell to delete with undo. False when it did not, so the caller deletes plainly."""
    try:
        import ctypes
        from ctypes import wintypes

        class SHFILEOPSTRUCTW(ctypes.Structure):
            _pack_ = 1 if ctypes.sizeof(ctypes.c_void_p) == 4 else 8
            _fields_ = [
                ("hwnd", wintypes.HWND),
                ("wFunc", wintypes.UINT),
                ("pFrom", wintypes.LPCWSTR),
                ("pTo", wintypes.LPCWSTR),
                ("fFlags", ctypes.c_ushort),
                ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", ctypes.c_void_p),
                ("lpszProgressTitle", wintypes.LPCWSTR),
            ]

        fo_delete = 0x0003
        fof_silent, fof_noconfirmation, fof_allowundo, fof_noerrorui = 0x0004, 0x0010, 0x0040, 0x0400
        # The list of names ends with two nulls; ctypes adds the second.
        # The path as written, made absolute, never resolved: the caller
        # checked this name, and resolving it here would follow a link put
        # in its place after the check and hand the shell the link's target.
        import os

        source = ctypes.create_unicode_buffer(os.path.abspath(path) + "\0")
        operation = SHFILEOPSTRUCTW(
            hwnd=None,
            wFunc=fo_delete,
            pFrom=ctypes.cast(source, wintypes.LPCWSTR),
            pTo=None,
            fFlags=fof_silent | fof_noconfirmation | fof_allowundo | fof_noerrorui,
            fAnyOperationsAborted=False,
            hNameMappings=None,
            lpszProgressTitle=None,
        )
        result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(operation))
        return result == 0 and not operation.fAnyOperationsAborted and not path.exists()
    except Exception:  # noqa: BLE001 - any shell failure falls back to a plain delete
        return False
