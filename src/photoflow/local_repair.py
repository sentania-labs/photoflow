"""Restore a missing catalog file from another recorded copy."""

import ctypes
import errno
import os
import shutil
import sys
import tempfile
from pathlib import Path

from photoflow.catalog import VerifyResultRow, calculate_hash

_NO_HARD_LINKS = {errno.EPERM, errno.EXDEV, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP}
_WINDOWS_NO_HARD_LINKS = {1, 50}


class LocalCopyMismatch(ValueError):
    """The recorded local copy no longer contains the expected bytes."""


def _links_unsupported(exc: Exception) -> bool:
    if isinstance(exc, FileExistsError):
        return False
    return (isinstance(exc, NotImplementedError) or getattr(exc, "errno", None) in _NO_HARD_LINKS
            or getattr(exc, "winerror", None) in _WINDOWS_NO_HARD_LINKS)


def _rename_exclusive(source: Path, destination: Path) -> None:
    """Rename a file without replacing an existing destination."""
    if os.name == "nt":
        os.rename(source, destination)
        return
    if sys.platform.startswith("linux"):
        libc = ctypes.CDLL(None, use_errno=True)
        renameat2 = getattr(libc, "renameat2", None)
        if renameat2 is not None:
            renameat2.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
            renameat2.restype = ctypes.c_int
            if renameat2(-100, os.fsencode(source), -100, os.fsencode(destination), 1) == 0:
                return
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), str(destination))
    raise OSError(errno.ENOTSUP, "Exclusive rename is unavailable", str(destination))


def _install(partial: Path, destination: Path, sha256: str) -> None:
    """Place verified bytes without replacing a destination created meanwhile."""
    fallback = None
    try:
        try:
            os.link(partial, destination)
            return
        except (OSError, NotImplementedError) as exc:
            if not _links_unsupported(exc):
                raise
        fd, name = tempfile.mkstemp(prefix=".photoflow-repair-", dir=destination.parent)
        os.close(fd)
        fallback = Path(name)
        with partial.open("rb") as inp, fallback.open("wb") as out:
            shutil.copyfileobj(inp, out)
            out.flush()
            os.fsync(out.fileno())
        if calculate_hash(fallback) != sha256:
            raise ValueError("The restored file failed verification")
        _rename_exclusive(fallback, destination)
    except OSError as exc:
        raise ValueError(f"Could not place the restored file at {destination}: {exc}") from exc
    finally:
        if fallback is not None:
            fallback.unlink(missing_ok=True)


def repair_local(catalog, sink, file_id: int, source_id: int) -> None:
    target = catalog.copy_by_id(file_id)
    source = catalog.copy_by_id(source_id)
    result = catalog.verify_result_for(file_id)
    if (target is None or source is None or file_id == source_id
            or target.sha256 != source.sha256 or result is None
            or result.sha256 != target.sha256 or result.verify_class != "missing"):
        raise ValueError("The recorded copies are no longer eligible for repair")
    destination = Path(target.path)
    origin = Path(source.path)
    if destination.exists() or destination.is_symlink():
        raise ValueError("The missing file's location is already occupied")
    if calculate_hash(origin) != target.sha256:
        raise LocalCopyMismatch("The local copy no longer matches the recorded photo")
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".photoflow-repair-", dir=destination.parent)
    partial = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as out, origin.open("rb") as inp:
            shutil.copyfileobj(inp, out)
        if calculate_hash(partial) != target.sha256 or calculate_hash(origin) != target.sha256:
            raise LocalCopyMismatch("The local copy changed during repair")
        _install(partial, destination, target.sha256)
        if calculate_hash(destination) != target.sha256:
            destination.unlink(missing_ok=True)
            raise ValueError("The restored file failed verification")
        sink.emit("verify.repaired", {"account": target.account, "asset_id": target.asset_id,
                  "role": target.role, "file_id": file_id, "path": target.path,
                  "sha256": target.sha256, "reason": "repaired", "source_path": source.path,
                  "source_file_id": source_id})
        catalog.record_verify_results([VerifyResultRow(file_id=file_id, sha256=target.sha256,
            verify_class="ok", reason="repaired", run_id=result.run_id)])
    finally:
        partial.unlink(missing_ok=True)
