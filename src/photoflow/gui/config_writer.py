"""Save and update photoflow configuration files with backup.

Writes standard TOML configuration, creating a .bak copy of any previous file
before replacing it, and keeping the first file it ever replaced as .orig. No secrets or credentials are ever written.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import tomllib
from pathlib import Path
from typing import Any

from photoflow.cli import Config, ConfigError, load_config
from photoflow.naming import DEFAULT_FOLDER_LAYOUT, DEFAULT_NAME_FORMAT
from photoflow.period import SCHEDULED_DEFAULT

__all__ = ["dump_toml", "plain_config_error", "update_config_dict", "write_config_file"]


_ESCAPES = {"\\": "\\\\", '"': '\\"', "\b": "\\b", "\t": "\\t", "\n": "\\n", "\f": "\\f", "\r": "\\r"}


def _escape_char(char: str) -> str:
    if char in _ESCAPES:
        return _ESCAPES[char]
    if ord(char) < 0x20 or ord(char) == 0x7F:
        return f"\\u{ord(char):04x}"
    return char


class UnwritableValue(ValueError):
    """A setting whose value this writer cannot express; `where` names its table and key."""

    def __init__(self, where: str, val: Any) -> None:
        super().__init__(f"the setting {where} holds a {type(val).__name__} value that cannot be written")
        self.where = where


def toml_format_value(val: Any, where: str = "") -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, str):
        return '"' + "".join(_escape_char(c) for c in val) + '"'
    if isinstance(val, (list, tuple)):
        items = [toml_format_value(v, where) for v in val]
        return "[" + ", ".join(items) + "]"
    raise UnwritableValue(where, val)


def dump_toml(data: dict[str, Any]) -> str:
    """Format a dictionary into valid TOML text."""
    lines: list[str] = []

    # 1. Top-level scalars
    for k, v in data.items():
        if not isinstance(v, (dict, list)) or (isinstance(v, list) and v and not isinstance(v[0], dict)):
            lines.append(f"{k} = {toml_format_value(v, k)}")
    if lines:
        lines.append("")

    # 2. Tables
    for k, v in data.items():
        if isinstance(v, dict):
            subtables = {sk: sv for sk, sv in v.items() if isinstance(sv, dict)}
            scalars = {sk: sv for sk, sv in v.items() if not isinstance(sv, dict)}
            lines.append(f"[{k}]")
            for sk, sv in scalars.items():
                lines.append(f"{sk} = {toml_format_value(sv, f'{k}.{sk}')}")
            lines.append("")
            for sub_k, sub_v in subtables.items():
                lines.append(f"[{k}.{sub_k}]")
                for ssk, ssv in sub_v.items():
                    lines.append(f"{ssk} = {toml_format_value(ssv, f'{k}.{sub_k}.{ssk}')}")
                lines.append("")

    # 3. Array of tables
    for k, v in data.items():
        if isinstance(v, list) and v and isinstance(v[0], dict):
            for entry in v:
                lines.append(f"[[{k}]]")
                for ek, ev in entry.items():
                    lines.append(f"{ek} = {toml_format_value(ev, f'{k}.{ek}')}")
                lines.append("")

    return "\n".join(lines).strip() + "\n"


def plain_config_error(exc: ConfigError) -> str:
    """A sentence for the person using the app; the raw text stays in `str(exc)`."""
    text = str(exc)
    if isinstance(exc.__cause__, UnwritableValue):
        return (
            f"PhotoFlow cannot save because the setting {exc.__cause__.where} in the settings file "
            "uses a form it cannot write. Nothing was changed."
        )
    if "separate folders" in text or " is inside " in text:
        return (
            "Those folders overlap. Your photos, your videos, the waiting folder, thumbnails, the photo book copies "
            "and the folders you add must each be separate, with none inside another."
        )
    if text.startswith(("could not write config", "could not read config")):
        return (
            "PhotoFlow could not save the settings. Make sure the settings file "
            "is not open in another program or read-only, then try again."
        )
    return "PhotoFlow cannot use that combination of settings."


def update_config_dict(raw: dict[str, Any], config: Config) -> dict[str, Any]:
    """Apply updated paths, accounts and local sources to a config dict.

    Every folder `config` holds is written by name, so a folder the file
    left to follow another one stays where the person saw it.
    """
    if "download" in raw or config.download_workers != 2:
        raw.setdefault("download", {})["workers"] = config.download_workers
    from photoflow.audit import DEFAULT_KEEP, DEFAULT_LEVEL, DEFAULT_MAX_MB

    if "logging" in raw or (config.audit_log_level, config.audit_log_max_mb, config.audit_log_keep) != (
        DEFAULT_LEVEL,
        DEFAULT_MAX_MB,
        DEFAULT_KEEP,
    ):
        logging_table = raw.setdefault("logging", {})
        logging_table["level"] = config.audit_log_level
        logging_table["max_mb"] = config.audit_log_max_mb
        logging_table["keep"] = config.audit_log_keep
    paths = raw.setdefault("paths", {})
    paths["staging_root"] = str(config.staging_root)
    paths["catalog"] = str(config.catalog_path)
    paths["audit_log_dir"] = str(config.audit_log_dir)
    paths["library_root"] = str(config.library_root)

    for key, value in (
        ("thumbnails_root", config.thumbnails_root),
        ("export_root", config.export_root),
        ("videos_root", getattr(config, "videos_root", None)),
    ):
        if value is None:
            paths.pop(key, None)
        else:
            paths[key] = str(value)

    fresh = "period" not in raw
    period = raw.setdefault("period", {})
    month, day = config.book_year_start
    for key, value, file_default in (
        ("timezone", config.period.timezone or "America/Chicago", None),
        ("book_year_start_month", month, 4),
        ("book_year_start_day", day, 1),
        ("default", config.period.default or SCHEDULED_DEFAULT, SCHEDULED_DEFAULT),
    ):
        if fresh or key.startswith("book_year_start") or period.get(key, file_default) != value:
            period[key] = value

    if isinstance(raw.get("library"), dict):
        raw["library"].pop("book_year_start", None)
    clips_with_photo = bool(getattr(config, "live_clips_with_photo", True))
    folder_layout = getattr(config, "folder_layout", DEFAULT_FOLDER_LAYOUT)
    if (
        "library" in raw
        or config.name_format != DEFAULT_NAME_FORMAT
        or folder_layout != DEFAULT_FOLDER_LAYOUT
        or not clips_with_photo
    ):
        library = raw.setdefault("library", {})
        if isinstance(library, dict):
            if config.name_format != DEFAULT_NAME_FORMAT or "name_format" in library:
                library["name_format"] = config.name_format
            if folder_layout != DEFAULT_FOLDER_LAYOUT or "folder_layout" in library:
                library["folder_layout"] = folder_layout
            if not clips_with_photo or "live_clips_with_photo" in library:
                library["live_clips_with_photo"] = clips_with_photo
            if not library:
                del raw["library"]

    if config.dates is not None:
        tol_sec = int(config.dates.tolerance.total_seconds())
        if "dates" in raw or tol_sec != 120:
            dates = raw.setdefault("dates", {})
            dates["tolerance_seconds"] = tol_sec

    raw["accounts"] = [
        {"name": a.name, "apple_id": a.apple_id, "session_dir": str(a.session_dir)}
        for a in config.accounts
    ]

    if config.local_sources:
        raw["local_sources"] = [
            {"name": s.name, "path": str(s.path)}
            for s in config.local_sources
        ]
    elif "local_sources" in raw:
        del raw["local_sources"]

    return raw


def write_config_file(config_path: Path, config: Config, *, replace_unreadable: bool = False) -> Config:
    """Write config to file with a .bak backup and return the reloaded Config.

    The new text is written beside the file and loaded with `load_config`
    before it replaces the live file, so a config photoflow would refuse to
    start with is raised as `ConfigError` and never lands on disk. An
    existing file that cannot be parsed is not overwritten either. A failed
    write (locked or read-only file, unsupported value) is also a
    `ConfigError`, so every caller reports it the same way.
    """
    try:
        return _write_config_file(Path(config_path), config, replace_unreadable=replace_unreadable)
    except (OSError, ValueError) as exc:
        raise ConfigError(f"could not write config {config_path}: {exc}") from exc


def _write_config_file(config_path: Path, config: Config, *, replace_unreadable: bool = False) -> Config:
    config_path = Path(config_path)
    config_path.parent.mkdir(parents=True, exist_ok=True)

    raw: dict[str, Any] = {}
    if config_path.exists():
        try:
            raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError) as exc:
            if not replace_unreadable:
                raise ConfigError(f"could not read config {config_path}: {exc}") from exc
        try:
            load_config(config_path)
        except ConfigError:
            if replace_unreadable:
                raw = {}

    text = dump_toml(update_config_dict(raw, config))

    fd, tmp_name = tempfile.mkstemp(dir=config_path.parent, prefix="config-", suffix=".tmp")
    tmp_file = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        saved = load_config(tmp_file)
        if config_path.exists():
            orig = config_path.with_name(config_path.name + ".orig")
            if not orig.exists():
                partial = orig.with_name(orig.name + ".tmp")
                try:
                    shutil.copy2(config_path, partial)
                    os.replace(partial, orig)
                finally:
                    partial.unlink(missing_ok=True)
            try:
                shutil.copy2(config_path, config_path.with_name(config_path.name + ".bak"))
            except OSError:
                pass
        os.replace(tmp_file, config_path)
    finally:
        tmp_file.unlink(missing_ok=True)

    return saved
