import errno
import os
from pathlib import Path

import pytest

from photoflow.catalog import Catalog, VerifyResultRow, calculate_hash
from photoflow.local_repair import repair_local


class Sink:
    def __init__(self):
        self.events = []

    def emit(self, name, fields):
        self.events.append((name, fields))


def test_local_repair_verifies_and_audits(tmp_path: Path):
    source = tmp_path / "copy.jpg"
    target = tmp_path / "missing.jpg"
    source.write_bytes(b"photo")
    sha = calculate_hash(source)
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        for path in (target, source):
            catalog.record(sha256=sha, path=str(path), account="personal", asset_id=path.stem, byte_size=5, role="original")
        missing = catalog.copy_for_path(str(target))
        copy = catalog.copy_for_path(str(source))
        catalog.record_verify_results([VerifyResultRow(missing.id, sha, "missing", "file_missing", 1)])
        sink = Sink()
        source.write_bytes(b"changed")
        with pytest.raises(ValueError, match="no longer matches"):
            repair_local(catalog, sink, missing.id, copy.id)
        assert not target.exists() and source.read_bytes() == b"changed"
        assert catalog.verify_result_for(missing.id).verify_class == "missing"
        assert sink.events == []
        source.write_bytes(b"photo")
        repair_local(catalog, sink, missing.id, copy.id)
        assert target.read_bytes() == source.read_bytes() == b"photo"
        assert catalog.verify_result_for(missing.id).verify_class == "ok"
        assert sink.events[0][0] == "verify.repaired"
        assert sink.events[0][1]["source_file_id"] == copy.id


def _missing_pair(tmp_path: Path, catalog):
    source = tmp_path / "copy.jpg"
    target = tmp_path / "missing.jpg"
    source.write_bytes(b"photo")
    sha = calculate_hash(source)
    for path in (target, source):
        catalog.record(sha256=sha, path=str(path), account="personal", asset_id=path.stem, byte_size=5, role="original")
    missing = catalog.copy_for_path(str(target))
    copy = catalog.copy_for_path(str(source))
    catalog.record_verify_results([VerifyResultRow(missing.id, sha, "missing", "file_missing", 1)])
    return source, target, missing, copy


def test_local_repair_copies_when_hard_links_are_unsupported(tmp_path: Path, monkeypatch):
    def no_links(src, dst, **kwargs):
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "link", no_links)
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        source, target, missing, copy = _missing_pair(tmp_path, catalog)
        sink = Sink()
        repair_local(catalog, sink, missing.id, copy.id)
        assert target.read_bytes() == b"photo" and source.read_bytes() == b"photo"
        assert not target.samefile(source)
        assert catalog.verify_result_for(missing.id).verify_class == "ok"
        assert sink.events[0][0] == "verify.repaired"
        assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".photoflow-repair-")] == []


def test_local_repair_other_install_errors_fail_loudly_naming_destination(tmp_path: Path, monkeypatch):
    def broken(src, dst, **kwargs):
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(os, "link", broken)
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        _source, target, missing, copy = _missing_pair(tmp_path, catalog)
        sink = Sink()
        with pytest.raises(ValueError, match="missing.jpg"):
            repair_local(catalog, sink, missing.id, copy.id)
        assert not target.exists() and sink.events == []
        assert catalog.verify_result_for(missing.id).verify_class == "missing"


def test_local_repair_copy_fallback_never_overwrites_a_late_file(tmp_path: Path, monkeypatch):
    def no_links(src, dst, **kwargs):
        Path(dst).write_bytes(b"someone else")
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "link", no_links)
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        _source, target, missing, copy = _missing_pair(tmp_path, catalog)
        sink = Sink()
        with pytest.raises(ValueError, match="missing.jpg"):
            repair_local(catalog, sink, missing.id, copy.id)
        assert target.read_bytes() == b"someone else" and sink.events == []


def test_fallback_close_failure_leaves_no_destination(tmp_path: Path, monkeypatch):
    import photoflow.local_repair as module

    real_open = Path.open
    def no_links(src, dst, **kwargs):
        raise OSError(errno.EPERM, "hard links unavailable")

    class CloseFailure:
        def __init__(self, handle):
            self.handle = handle
        def __enter__(self):
            return self
        def __exit__(self, *args):
            self.handle.close()
            raise OSError(errno.ENOSPC, "disk full on close")
        def __getattr__(self, name):
            return getattr(self.handle, name)

    def failing_open(path, mode="r", *args, **kwargs):
        handle = real_open(path, mode, *args, **kwargs)
        if mode == "xb" or (mode == "wb" and path.name.startswith(".photoflow-repair-")):
            return CloseFailure(handle)
        return handle

    monkeypatch.setattr(module.os, "link", no_links)
    monkeypatch.setattr(Path, "open", failing_open)
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        source, target, missing, copy = _missing_pair(tmp_path, catalog)
        sink = Sink()
        with pytest.raises((OSError, ValueError)):
            repair_local(catalog, sink, missing.id, copy.id)
        assert not target.exists()
        assert source.read_bytes() == b"photo"
        assert catalog.verify_result_for(missing.id).verify_class == "missing"
        assert sink.events == []
        assert not list(tmp_path.glob('.photoflow-repair-*'))
