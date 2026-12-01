"""TEMPORARY. Moves an old `C:\\photoflow` working folder to local app data on launch.

PhotoFlow used to default its working files (staging, catalog, logs, iCloud
sessions, thumbnails) to `C:\\photoflow`. New installs now default to the
`PhotoFlow` folder under local application data (`photoflow.runtime.working_folder`).
This module moves the one existing install across the first time the window
opens, and is meant to be deleted a build or two later.

HOW TO REMOVE THIS (four deletions, nothing else):

  1. delete `src/photoflow/gui/legacy_move.py` (this file);
  2. delete `tests/test_legacy_move.py`;
  3. delete the two lines marked `LEGACY-MOVE` in `_run_gui` in
     `src/photoflow/gui/app.py` (one import, one call);
  4. delete the sentences in `docs/FIRST-RUN.md` that describe the automatic
     move out of `C:\\photoflow` (from "An install made before" to "removed in
     a later build").

Nothing else imports from here. It adds no catalog schema, no setting and no
helper that other code uses; it only reads things other modules already
expose. A config that already points under local app data is left alone, so
the module is a no-op for every install but the one it was written for.

What it moves: the paths in the config that sit under `C:\\photoflow` and are
PhotoFlow's own: staging, the catalog (and its `.bak-vN` copies), logs,
thumbnails and each account's session folder. It never moves or rewrites the
photo library or the Shutterfly export, even when they sit under
`C:\\photoflow`, nor a local source folder, nor anything pointed somewhere else
on purpose. Because a library or export left out of the config follows the
staging folder by default, the config pins both to where they are now. When
staging moves, the catalog must move with it (its rows hold staged paths);
otherwise nothing moves.

It shows nothing: no window, no prompt. Outcomes go to the audit log only, and
a launch that cannot move simply starts on the old folder.

The move is a plain rename of each folder into the new place, which is
near-instant and copies nothing, so there is nothing to verify and nothing to
delete. A rename across drives, or one that fails for any reason (a file held
open, the destination already in use), changes nothing: whatever was renamed
is renamed back and the config is left as it was.

Order: rename the folders, rewrite the catalog's stored staged-file paths in
one transaction, then write the config last. The config therefore never names
a place the data is not in. If the catalog rewrite or the config write fails,
the catalog is put back and the folders are renamed back. Every step is safe
to repeat, so a crash anywhere simply lets the next launch finish the same
steps (folders already in place are not moved again).
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
from dataclasses import dataclass, field, replace
from pathlib import Path

from photoflow import cli
from photoflow.audit import AuditLog
from photoflow.catalog import checkpoint_file
from photoflow.export import export_root_for
from photoflow.gui.config_writer import write_config_file
from photoflow.runtime import working_folder
from photoflow.thumbnails import thumbnails_root_for

__all__ = ["LEGACY_ROOT", "Outcome", "at_launch", "migrate"]

#: The old default working folder.
LEGACY_ROOT = Path("C:/photoflow")


# -- results ------------------------------------------------------------------


@dataclass
class Outcome:
    """What a launch's check did. `status` is `nothing`, `moved` or `skipped` (old folder still in use)."""

    status: str
    reason: str = ""
    config: cli.Config | None = None
    events: list[tuple[str, dict]] = field(default_factory=list)


class _Skip(Exception):
    """Leave everything as it is, for this reason."""


@dataclass
class _Item:
    old: Path
    new: Path
    is_catalog: bool


# -- path helpers -------------------------------------------------------------


def _text(path: Path | str) -> str:
    return str(path).replace("\\", "/").rstrip("/")


def _key(path: Path | str) -> str:
    return _text(path).lower()


def _inside(inner: Path | str, outer: Path | str) -> bool:
    """Equal to or under `outer`, comparing case-blind with either slash."""
    a, b = _key(inner), _key(outer)
    return a == b or a.startswith(b + "/")


def _under(path: Path | str, root: Path | str) -> bool:
    """Strictly under `root`."""
    return _inside(path, root) and _key(path) != _key(root)


def _remap(path: Path | str, old_root: Path | str, new_root: Path) -> Path:
    """`path`, which is under `old_root`, as the same relative place under `new_root`."""
    rest = _text(path)[len(_text(old_root)):]
    return new_root.joinpath(*[part for part in rest.split("/") if part])


# -- planning -----------------------------------------------------------------


@dataclass
class _Plan:
    items: list[_Item]
    new_config: cli.Config
    catalog_new: Path


def _protected(config: cli.Config) -> list[Path]:
    """The owner's files: never moved, and nothing that holds or sits in them moves."""
    found = [Path(config.library_root), export_root_for(config)]
    found.extend(Path(source.path) for source in config.local_sources)
    return found


def _plan(config: cli.Config, legacy: Path, working: Path) -> _Plan | None:
    """What would move, or None when nothing in the config sits under the old folder."""
    protected = _protected(config)

    def movable(path: Path) -> bool:
        if not _under(path, legacy):
            return False
        return not any(_inside(path, p) or _inside(p, path) for p in protected)

    catalog = Path(config.catalog_path)
    wanted: dict[str, Path] = {
        "staging_root": Path(config.staging_root),
        "catalog": catalog,
        "audit_log_dir": Path(config.audit_log_dir),
        "thumbnails_root": thumbnails_root_for(config),
    }
    sessions = {f"session:{a.name}": Path(a.session_dir) for a in config.accounts}
    moving = {label: p for label, p in {**wanted, **sessions}.items() if movable(p)}
    if not moving:
        return None
    if "staging_root" in moving and "catalog" not in moving:
        raise _Skip("the catalog is not in the old folder, so the staged files were left where they are")

    # A folder nested in another moving folder travels inside it.
    tops = [
        p
        for label, p in moving.items()
        if not any(other != label and _under(p, q) for other, q in moving.items())
    ]
    items: list[_Item] = []
    seen: set[str] = set()
    for path in tops:
        if _key(path) in seen:
            continue
        seen.add(_key(path))
        items.append(_Item(path, _remap(path, legacy, working), _key(path) == _key(catalog)))

    moved_paths = list(moving.values())

    def switched(path: Path) -> Path:
        return _remap(path, legacy, working) if path in moved_paths else path

    new_config = replace(
        config,
        staging_root=switched(Path(config.staging_root)),
        catalog_path=switched(catalog),
        audit_log_dir=switched(Path(config.audit_log_dir)),
        # Pinned: left out, these would follow staging or the catalog to the new place.
        thumbnails_root=switched(thumbnails_root_for(config)),
        library_root=Path(config.library_root),
        export_root=export_root_for(config),
        accounts=tuple(replace(a, session_dir=switched(Path(a.session_dir))) for a in config.accounts),
    )
    return _Plan(items, new_config, new_config.catalog_path)


# -- the catalog --------------------------------------------------------------


def _path_columns(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    for table in tables:
        if table.startswith("sqlite_"):
            continue
        for _, name, kind, *_rest in conn.execute(f'PRAGMA table_info("{table}")'):
            if name.endswith("_path") and name != "relative_path" and "BLOB" not in (kind or "").upper():
                found.append((table, name))
    return found


def _rewrite_catalog(catalog: Path, moves: list[tuple[Path, Path]]) -> int:
    """Point every stored path under a moved folder at its new home, in one transaction.

    Safe to repeat: a path already rewritten no longer matches. Returns rows changed.
    """
    conn = sqlite3.connect(catalog, timeout=0, isolation_level=None)
    changed = 0
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for table, column in _path_columns(conn):
                rows = conn.execute(f'SELECT rowid, "{column}" FROM "{table}" WHERE "{column}" IS NOT NULL').fetchall()
                for rowid, value in rows:
                    if not isinstance(value, str):
                        continue
                    for old, new in moves:
                        if _under(value, old):
                            conn.execute(
                                f'UPDATE "{table}" SET "{column}" = ? WHERE rowid = ?',
                                (str(_remap(value, old, new)), rowid),
                            )
                            changed += 1
                            break
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return changed


# -- the move -----------------------------------------------------------------


def _with_siblings(item: _Item) -> list[tuple[Path, Path]]:
    """The renames one item stands for: the folder, or the catalog with its safety copies and journal."""
    if not item.is_catalog:
        return [(item.old, item.new)]
    pairs = [(item.old, item.new)]
    for suffix in ("-wal", "-shm"):
        pairs.append((item.old.with_name(item.old.name + suffix), item.new.with_name(item.new.name + suffix)))
    pairs.extend(
        (backup, item.new.with_name(backup.name))
        for backup in sorted(item.old.parent.glob(item.old.name + ".bak-v*"))
    )
    return pairs


def _empty_dir(path: Path) -> bool:
    return path.is_dir() and not any(path.iterdir())


def _rename_all(pairs: list[tuple[Path, Path]]) -> list[tuple[Path, Path]]:
    """Rename each pair that still needs it; undo and raise if any one fails. Returns what was renamed."""
    done: list[tuple[Path, Path]] = []
    try:
        for old, new in pairs:
            if not os.path.lexists(old):
                continue  # nothing there to move (never created), or already in place from an interrupted launch
            if os.path.lexists(new):
                if _empty_dir(new):
                    new.rmdir()
                else:
                    raise _Skip(f"{new} already holds files")
            new.parent.mkdir(parents=True, exist_ok=True)
            os.rename(old, new)
            done.append((old, new))
    except BaseException:
        _rename_back(done)
        raise
    return done


def _rename_back(done: list[tuple[Path, Path]]) -> None:
    for old, new in reversed(done):
        with contextlib.suppress(OSError):
            os.rename(new, old)


def _tidy(items: list[_Item], legacy: Path) -> None:
    """Remove the empty folders the move left behind (never a folder that holds anything)."""
    for item in items:
        parent = item.old.parent
        while _under(parent, legacy):
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
    with contextlib.suppress(OSError):
        legacy.rmdir()


def migrate(
    config_path: Path,
    config: cli.Config | None = None,
    *,
    legacy_root: Path = LEGACY_ROOT,
    working: Path | None = None,
) -> Outcome:
    """Move the old working folder if the config uses it. Never raises: a failure leaves the old folder in use."""
    working = working if working is not None else working_folder()
    try:
        config = config if config is not None else cli.load_config(config_path)
        plan = _plan(config, legacy_root, working)
        if plan is None:
            return Outcome("nothing", "", config)
        return _move(config_path, config, plan, legacy_root)
    except _Skip as skip:
        return Outcome("skipped", str(skip), config)
    except Exception as exc:  # noqa: BLE001 - a failed move must never stop the app opening
        return Outcome("skipped", f"could not move ({exc})", config)


def _move(config_path: Path, config: cli.Config, plan: _Plan, legacy: Path) -> Outcome:
    for item in plan.items:
        if item.is_catalog:
            # the documented contract: fold the write-ahead log into the catalog file before it is
            # renamed, so the file that moves is the whole catalog whatever becomes of
            # its `-wal` companion on the way.
            checkpoint_file(item.old)
    pairs = [pair for item in plan.items for pair in _with_siblings(item)]
    renamed = _rename_all(pairs)

    dir_moves = [(i.old, i.new) for i in plan.items if not i.is_catalog]
    rewritten = False
    try:
        rows = 0
        if plan.catalog_new.exists():
            rows = _rewrite_catalog(plan.catalog_new, dir_moves)
            rewritten = True
        write_config_file(config_path, plan.new_config)
    except BaseException:
        if rewritten and plan.catalog_new.exists():
            with contextlib.suppress(Exception):
                _rewrite_catalog(plan.catalog_new, [(new, old) for old, new in dir_moves])
        _rename_back(renamed)
        raise

    _tidy(plan.items, legacy)
    event = {
        "from": [str(i.old) for i in plan.items],
        "to": [str(i.new) for i in plan.items],
        "catalog_rows_rewritten": rows,
    }
    return Outcome("moved", "", cli.load_config(config_path), [("legacy_move.moved", event)])


# -- launch -------------------------------------------------------------------


def _record(config: cli.Config, outcome: Outcome) -> None:
    if outcome.status == "nothing":
        return
    try:
        log = AuditLog(
            Path(config.audit_log_dir) / "photoflow.jsonl",
            level=config.audit_log_level,
            max_bytes=config.audit_log_max_mb * 1024 * 1024,
            keep=config.audit_log_keep,
        )
        try:
            for event, fields in outcome.events:
                log.emit(event, fields)
            if outcome.status == "skipped":
                log.emit("legacy_move.skipped", {"reason": outcome.reason})
        finally:
            log.close()
    except Exception:  # noqa: BLE001 - the record is a courtesy, never a reason to stop
        return


def at_launch(config_path: Path, config: cli.Config) -> cli.Config:
    """The one call the window makes, after the config loads and before anything opens the catalog.

    Returns the config to use: the new one after a move, otherwise the one it
    was given. Shows nothing and never raises.
    """
    try:
        outcome = migrate(config_path, config, legacy_root=LEGACY_ROOT)
        result = outcome.config or config
        _record(result, outcome)
        return result
    except Exception:  # noqa: BLE001
        return config
