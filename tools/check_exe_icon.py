"""Prove the built exe carries the PhotoFlow icon, and print what it carries.

Windows only. Reads the icon resources straight out of the exe the way the
shell does (no Qt, no PyInstaller): every RT_GROUP_ICON, the sizes each one
lists, and whether every size has its RT_ICON image. The shell and the taskbar
use the *first* icon group, so that is the one that must match the bundled
photoflow.ico.

    python tools/check_exe_icon.py dist/PhotoFlow.exe

Exit 0 when the first group lists exactly the sizes in photoflow.ico and every
image resource is present and non-empty; 1 otherwise. The listing is printed
either way, so a CI log records what the exe really carries.
"""

from __future__ import annotations

import ctypes
import struct
import sys
from ctypes import wintypes
from pathlib import Path

RT_ICON = 3
RT_GROUP_ICON = 14
LOAD_LIBRARY_AS_DATAFILE = 0x00000002
LOAD_LIBRARY_AS_IMAGE_RESOURCE = 0x00000020
ICO = Path(__file__).resolve().parent.parent / "src" / "photoflow" / "gui" / "resources" / "photoflow.ico"


def ico_sizes(data: bytes) -> list[int]:
    _reserved, _kind, count = struct.unpack_from("<HHH", data)
    return sorted((data[6 + 16 * i] or 256) for i in range(count))


def parse_group(blob: bytes) -> list[tuple[int, int]]:
    """GRPICONDIR: (size, RT_ICON id) per entry."""
    _reserved, _kind, count = struct.unpack_from("<HHH", blob)
    out = []
    for i in range(count):
        width, _h, _c, _r, _planes, _bpp, _bytes, ident = struct.unpack_from("<BBBBHHIH", blob, 6 + 14 * i)
        out.append((width or 256, ident))
    return out


def main(argv: list[str]) -> int:
    if sys.platform != "win32":
        print("check_exe_icon: Windows only", file=sys.stderr)
        return 2
    exe = Path(argv[1])
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.LoadLibraryExW.restype = wintypes.HMODULE
    k32.LoadLibraryExW.argtypes = [wintypes.LPCWSTR, wintypes.HANDLE, wintypes.DWORD]
    k32.FindResourceW.restype = wintypes.HRSRC
    k32.FindResourceW.argtypes = [wintypes.HMODULE, ctypes.c_void_p, ctypes.c_void_p]
    k32.LoadResource.restype = wintypes.HGLOBAL
    k32.LoadResource.argtypes = [wintypes.HMODULE, wintypes.HRSRC]
    k32.LockResource.restype = ctypes.c_void_p
    k32.LockResource.argtypes = [wintypes.HGLOBAL]
    k32.SizeofResource.restype = wintypes.DWORD
    k32.SizeofResource.argtypes = [wintypes.HMODULE, wintypes.HRSRC]
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMODULE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
    k32.EnumResourceNamesW.argtypes = [wintypes.HMODULE, ctypes.c_void_p, enum_proc, ctypes.c_void_p]

    module = k32.LoadLibraryExW(str(exe), None, LOAD_LIBRARY_AS_DATAFILE | LOAD_LIBRARY_AS_IMAGE_RESOURCE)
    if not module:
        print(f"check_exe_icon: cannot open {exe} (error {ctypes.get_last_error()})", file=sys.stderr)
        return 1

    def read(kind: int, name) -> bytes:
        handle = k32.FindResourceW(module, name, kind)
        if not handle:
            return b""
        size = k32.SizeofResource(module, handle)
        ptr = k32.LockResource(k32.LoadResource(module, handle))
        return ctypes.string_at(ptr, size) if ptr else b""

    groups: list = []

    @enum_proc
    def collect(_module, _kind, name, _param):
        # Integer ids arrive as small pointers; named resources as strings.
        groups.append(name if name is not None and name < 0x10000 else ctypes.wstring_at(name))
        return True

    k32.EnumResourceNamesW(module, RT_GROUP_ICON, collect, None)
    if not groups:
        print("check_exe_icon: the exe has no icon group at all")
        return 1

    expected = ico_sizes(ICO.read_bytes())
    ok = True
    for index, name in enumerate(groups):
        entries = parse_group(read(RT_GROUP_ICON, name))
        sizes = sorted(size for size, _ in entries)
        missing = [size for size, ident in entries if not read(RT_ICON, ident)]
        print(f"group[{index}] name={name!r} sizes={sizes} missing_images={missing}")
        if index == 0 and (sizes != expected or missing):
            ok = False
    print(f"expected first-group sizes={expected}; groups found={len(groups)}")
    print("check_exe_icon: OK" if ok else "check_exe_icon: FIRST ICON GROUP DOES NOT MATCH photoflow.ico")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
