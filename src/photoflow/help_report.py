"""The report a person saves from Settings, Help and sends to whoever is helping them.

It carries the facts a helper needs (the version, the computer, the folders
and choices PhotoFlow is using, what the last runs did) and the tail of the
log, and nothing that could let someone else into an account. Three rules,
applied in `redact_line` and in what `build_report` chooses to read at all:

* **No sign-in material is ever read.** A person's trusted sign-in lives in a
  folder per account. The report names no such folder and opens nothing in
  it. Passwords and codes are never stored by PhotoFlow, so none can leak,
  but the rule is enforced here anyway: any field in the log whose name says
  password, token, cookie, secret, session, key or code has its value
  replaced, and so does a folder path that is some account's sign-in folder.
* **Apple IDs are masked.** `no•••••@example.com`: enough to tell the people
  apart, not enough to sign in or to send mail.
* **The log is bounded.** Only the last `LOG_LINES` lines go in, so the file
  stays small enough to attach to a message. The one thing that is not
  bounded by that tail is what iCloud said about each library and the list of
  photos that did not come down in the last check: both are read from the log
  separately, backwards from its end to the start of that check in bounded
  chunks, so neither a long check nor a large log can push them out.

The module reads files and the catalog; it never writes one. The caller
chooses where the report is saved.
"""

from __future__ import annotations

import json
import platform
import re
import sys
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

from photoflow.audit import (
    CHECK_START,
    LEVEL_DETAILED,
    LEVEL_NORMAL,
    SYNC_END,
    SYNC_START,
    check_begin,
    log_files,
)
from photoflow.listing_positions import report_lines

__all__ = [
    "LOG_LINES",
    "MAX_PROBLEM_LINES",
    "REMOVED",
    "build_report",
    "last_check_problems",
    "listing_summaries",
    "log_detail_lines",
    "mask_email",
    "redact_line",
    "redact_text",
]

#: How many of the newest log lines a report carries.
LOG_LINES = 400
#: The most photo-by-photo lines the "did not come down" part carries; the count above them is always exact.
MAX_PROBLEM_LINES = 2000
#: The most of the audit log one help report scans looking for the start of the
#: last check. The scan is a byte search that decodes only the few lines it
#: wants (a few seconds a gigabyte), so even a runaway log is read in well under
#: a minute. The bound matters only for a log that grew without limit: lines
#: written after a check (a library scan writes one per file, well over a
#: hundred thousand a time) are all read past on the way back to it, and the log
#: keeps every file from that check on.
_MAX_SCAN = 8 * 1024 * 1024 * 1024
#: What replaces a value that must not leave this computer.
REMOVED = "[removed]"

#: A log field whose name says what it holds is never copied, whatever it holds.
_SECRET_KEY = re.compile(
    r"pass(word|wd|phrase)?|secret|token|cookie|credential|session|trust|scnt|"
    r"api[_-]?key|(^|[_-])key($|[_-])|authori[sz]ation|bearer|(^|[_-])code($|[_-])|2fa|mfa|otp|signature|sig$",
    re.IGNORECASE,
)
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
#: `password=abc`, `token: abc`, `Cookie: a=b`: a secret-looking word, a separator, then the value.
_INLINE_SECRET = re.compile(
    r"(?i)\b(pass(?:word|wd|phrase)?|secret|token|cookie|session[_ -]?(?:id|token|key)?|scnt|api[_-]?key|authorization|bearer)"
    r"(\s*[:=]\s*|\s+)([^\s,;\"']+)"
)
#: `Cookie: a=b; session=X; c=d`, `Authorization: Bearer abc`: these hold several values, so the whole rest of the line goes.
_WHOLE_VALUE_SECRET = re.compile(r"(?i)\b(cookie|authorization)(\s*[:=]\s*)[^\n]+")


def mask_email(address: str) -> str:
    """`nora.smith@example.com` as `no•••••@example.com`; the same shape the settings page shows."""
    name, _, domain = address.partition("@")
    return f"{name[:2]}•••••@{domain}" if domain else address


def redact_text(text: str, *, private_paths: Iterable[str] = ()) -> str:
    """Mask Apple IDs, blank inline secrets and hide private folders in free text."""
    for path in sorted({p for p in private_paths if p}, key=len, reverse=True):
        for form in {path, path.replace("\\", "/"), path.replace("/", "\\")}:
            text = text.replace(form, "[sign-in folder]")
    text = _WHOLE_VALUE_SECRET.sub(lambda m: f"{m.group(1)}{m.group(2)}{REMOVED}", text)
    text = _INLINE_SECRET.sub(lambda m: f"{m.group(1)}{m.group(2)}{REMOVED}", text)
    return _EMAIL.sub(lambda m: mask_email(m.group(0)), text)


def _redact_value(value: object, private_paths: tuple[str, ...]) -> object:
    if isinstance(value, dict):
        return _redact_mapping(value, private_paths)
    if isinstance(value, list):
        return [_redact_value(item, private_paths) for item in value]
    if isinstance(value, str):
        return redact_text(value, private_paths=private_paths)
    return value


def _redact_mapping(record: dict, private_paths: tuple[str, ...]) -> dict:
    clean: dict[str, object] = {}
    for key, value in record.items():
        clean[key] = REMOVED if _SECRET_KEY.search(str(key)) else _redact_value(value, private_paths)
    return clean


def redact_line(line: str, *, private_paths: Iterable[str] = ()) -> str:
    """One log line with every secret-shaped field blanked. JSON lines keep their shape."""
    paths = tuple(private_paths)
    stripped = line.strip()
    if stripped.startswith("{"):
        try:
            record = json.loads(stripped)
        except ValueError:
            record = None
        if isinstance(record, dict):
            return json.dumps(_redact_mapping(record, paths), ensure_ascii=False)
    return redact_text(stripped, private_paths=paths)


def _tail_of_file(path: Path, count: int) -> list[str]:
    """The last `count` lines of one text file, read from the end so a large log costs little."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            block, data = 64 * 1024, b""
            while size > 0 and data.count(b"\n") <= count:
                step = min(block, size)
                size -= step
                handle.seek(size)
                data = handle.read(step) + data
    except OSError:
        return []
    return data.decode("utf-8", errors="replace").splitlines()[-count:]


def _tail(path: Path, count: int) -> list[str]:
    """The last `count` lines of the log, which may reach back into the rotated files beside it."""
    lines: list[str] = []
    for file in reversed(log_files(path)):
        lines = _tail_of_file(file, count - len(lines)) + lines
        if len(lines) >= count:
            break
    return lines[-count:] if count > 0 else []


def _private_paths(config) -> list[str]:
    paths = [str(account.session_dir) for account in getattr(config, "accounts", ())]
    credentials = getattr(config, "ai_credentials_file", None)
    if credentials:
        paths.append(str(credentials))
    return paths


def _yes(value: bool) -> str:
    return "on" if value else "off"


def _facts(config, version: str, now: datetime, nightly: bool | None) -> list[str]:
    lines = [
        "PhotoFlow help report",
        f"Saved: {now.strftime('%Y-%m-%d %H:%M')}",
        "",
        "About this computer",
        f"  PhotoFlow version: {version}",
        f"  Windows or system: {platform.platform()}",
        f"  Python: {platform.python_version()}{' (packaged app)' if getattr(sys, 'frozen', False) else ''}",
    ]
    if config is None:
        return [*lines, "", "PhotoFlow's settings did not load, so no choices are listed."]
    lines += ["", "Whose photos"]
    for account in config.accounts:
        lines.append(f"  {account.name}: iCloud, {mask_email(account.apple_id)}")
    for source in config.local_sources:
        lines.append(f"  {source.name}: a folder on this computer, {source.path}")
    if not config.accounts and not config.local_sources:
        lines.append("  nobody has been added yet")
    thumbnails = config.thumbnails_root or "beside PhotoFlow's records"
    photo_books = config.export_root or "beside the waiting folder"
    lines += [
        "",
        "Where things are",
        f"  Your photos: {config.library_root}",
        f"  Photo book copies: {photo_books}",
        f"  Waiting folder: {config.staging_root}",
        f"  PhotoFlow's records: {config.catalog_path}",
        f"  Thumbnails: {thumbnails}",
        f"  Logs: {config.audit_log_dir}",
        "",
        "Choices",
        f"  Check every night: {'unknown' if nightly is None else _yes(nightly)}",
        f"  The nightly check covers: {config.period.default}",
        f"  Book year starts: month {config.book_year_start[0]}, day {config.book_year_start[1]}",
        f"  Time zone: {config.period.timezone}",
        f"  Folder layout: {getattr(config, 'folder_layout', '{year}/{month}')}",
        f"  File names: {config.name_format}",
        f"  Download speed: {config.download_workers}",
        f"  AI features: {_yes(bool(config.ai.enabled))}",
    ]
    return lines


def _recent_runs(config) -> list[str]:
    """What the records say each person's last run did. Never raises: a report must still save."""
    from photoflow.catalog import Catalog
    from photoflow.status import account_status, format_last_run

    names = [account.name for account in config.accounts]
    if not names or not Path(config.catalog_path).exists():
        return ["  nothing recorded yet"]
    try:
        with Catalog(config.catalog_path) as catalog:
            return [
                "  " + format_last_run(account_status(catalog, name, timezone=config.period.timezone))
                for name in names
            ]
    except Exception as exc:  # noqa: BLE001 - the report is for when something is wrong
        return [f"  the records could not be read ({type(exc).__name__})"]


#: Events that start a check, end a sync, and say a photo or a whole listing did not come down.
_CHECK_START, _SYNC_START, _SYNC_END = CHECK_START, SYNC_START, SYNC_END
_PROBLEM_EVENTS = {
    "asset.failed": "photo",
    "complement.failed": "photo",
    "asset.link_refresh_failed": "link",
    "enumeration.incomplete": "listing",
    "enumeration.partial_listing": "listing",
}
#: What iCloud said about each library: its readiness answers, its own total, and how the walk ended.
_LISTING_EVENTS = {
    "provider.indexing_answer": "answer",
    "provider.library_count": "count",
    "enumeration.listing_summary": "summary",
    "enumeration.position_comparison": "positions",
    "enumeration.listing_proved_complete": "proof",
}
_INTERESTING = (_CHECK_START, _SYNC_START, _SYNC_END, *_PROBLEM_EVENTS, *_LISTING_EVENTS)
_LINK_CAUSES = {
    "unsupported": "the download link had expired and iCloud had no way to hand out a fresh one",
    "refused": "the download link had expired and iCloud's list no longer matched this photo",
    "errored": "the download link had expired and asking for a fresh one failed",
    "no_fresh_url": "the download link had expired and iCloud sent no new one",
}
#: What iCloud's refusal to list a library was, in plain words (`icloud.reasons.refusal_kind`).
_REFUSAL_KINDS = {
    "indexing_check": "its readiness check for the library said the library was not ready",
    "zone_not_found": "it could not find the library where it looked",
    "sign_in_refused": "it did not accept the saved sign-in for the photo library",
    "no_photos_service": "the account listed no photo service",
}


_NEEDLES = tuple(name.encode() for name in _INTERESTING)


def _wanted_lines(data: bytes) -> list[bytes]:
    """The lines of `data` that name an event the report reads, newest first.

    One byte search per event name over the whole chunk, then a look at only
    the lines that matched, instead of splitting and decoding every line:
    nearly all of a log is lines this report never reads.
    """
    starts: set[int] = set()
    for needle in _NEEDLES:
        at = data.find(needle)
        while at != -1:
            start = data.rfind(b"\n", 0, at) + 1
            starts.add(start)
            end = data.find(b"\n", at)
            if end == -1:
                break
            at = data.find(needle, end)
    lines: list[bytes] = []
    for start in sorted(starts, reverse=True):
        end = data.find(b"\n", start)
        lines.append(data[start:] if end == -1 else data[start:end])
    return lines


def _interesting_lines_backwards(path: Path, chunk: int = 4 * 1024 * 1024) -> Iterable[tuple[list[dict], bool]]:
    """Every record of the audit log that matters here, newest first, one list per chunk read.

    Each list comes with whether older log is still unread. The log is the
    active file and the rotated files beside it, read from the newest line
    back in bounded chunks and no further back than `_MAX_SCAN` bytes in all,
    so memory follows the size of a chunk plus the records kept, never the
    size of the log. A rotation boundary falls between two lines, so a check
    that spans two files reads as one.
    """
    files = log_files(path)
    if not files:
        raise FileNotFoundError(str(path))
    scanned = 0
    chunk = min(chunk, _MAX_SCAN)
    for index in range(len(files) - 1, -1, -1):
        if scanned >= _MAX_SCAN:
            return
        older_files = index > 0
        try:
            handle = files[index].open("rb")
        except OSError:
            if files[index] == path:
                raise
            continue  # a rotated file deleted or locked under us: read what is there
        with handle:
            position = handle.seek(0, 2)
            carry = b""
            while position > 0 and scanned < _MAX_SCAN:
                step = min(chunk, position)
                scanned += step
                position -= step
                handle.seek(position)
                data = handle.read(step) + carry
                if position > 0:
                    cut = data.find(b"\n")
                    if cut < 0:
                        carry = data  # one line longer than a chunk: keep growing it
                        continue
                    carry, data = data[:cut], data[cut + 1 :]
                else:
                    carry = b""
                records = []
                for line in _wanted_lines(data):
                    try:
                        record = json.loads(line.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    if isinstance(record, dict) and record.get("event") in _INTERESTING:
                        records.append(record)
                yield records, position > 0 or older_files


def _events_of_last_check(path: Path, keep: Iterable[str] = tuple(_PROBLEM_EVENTS)) -> tuple[list[dict], bool]:
    """The wanted events of the newest check in the audit log, and whether the read was cut short.

    The second value is True when the log was larger than one report scans and
    the start of the newest check was not found in the part that was read, so
    the events are only the later part of that check.

    A check is a sync (`sync.started` to `sync.finished`), or a single download
    run after the last sync. The log is read backwards in bounded chunks until
    the start of that check is in hand, however many lines were written after
    it, so the cost follows the size of one check, up to `_MAX_SCAN` bytes.
    """
    newest_first: list[dict] = []
    unread = False
    try:
        for records, unread in _interesting_lines_backwards(path):
            newest_first += records
            if any(r.get("event") == _SYNC_START for r in records):
                break
    except OSError:
        return [], False
    events = newest_first[::-1]
    names = [str(event.get("event")) for event in events]
    starts = [i for i, name in enumerate(names) if name == _SYNC_START]
    if not events:
        return [], unread
    truncated = unread and not starts and _CHECK_START not in names
    begin = check_begin(events)
    kept = frozenset(keep)
    return [event for event in events[begin:] if event.get("event") in kept], truncated


def _plain_reason(code: object) -> str:
    from photoflow.icloud.plain import PLAIN
    from photoflow.icloud.reasons import Reason

    try:
        plain = PLAIN[Reason(str(code))]
    except ValueError:
        return "iCloud didn't hand over this photo"
    return (plain.apple_said or plain.headline.format(whose="this person's", name="", who="", needs="", retry="")).rstrip(".")


def last_check_problems(config, *, limit: int = MAX_PROBLEM_LINES) -> list[str]:
    """Every photo that did not come down in the newest check, each with its plain reason.

    Includes the link refreshes that did not work and any whole listing iCloud
    refused or gave only in part. Never raises: the report still has to save.
    """
    if config is None:
        return ["  the settings did not load, so this could not be read"]
    from photoflow.cli import AUDIT_LOG_NAME

    try:
        events, truncated = _events_of_last_check(Path(config.audit_log_dir) / AUDIT_LOG_NAME)
    except Exception as exc:  # noqa: BLE001 - the report is for when something is wrong
        return [f"  the log could not be read for this ({type(exc).__name__})"]
    photos = [e for e in events if _PROBLEM_EVENTS[str(e["event"])] == "photo"]
    links = [e for e in events if _PROBLEM_EVENTS[str(e["event"])] == "link"]
    listings = [e for e in events if _PROBLEM_EVENTS[str(e["event"])] == "listing"]
    cut = [
        "  The log is larger than a report reads, and the start of the last check was not in the part that was read,",
        "  so this list may be missing photos from the first part of that check; the log has them all.",
    ]
    if not (photos or links or listings):
        return [*cut, "  none were found in the part that was read"] if truncated else ["  none were recorded in the last check"]
    lines: list[str] = list(cut) if truncated else []
    for event in listings:
        who = event.get("account", "?")
        if event.get("event") == "enumeration.partial_listing":
            lines.append(f"  {who}: iCloud would only give a partial list of the photos (it kept saying the library was not ready); PhotoFlow got what it could")
        else:
            kind = _REFUSAL_KINDS.get(str(event.get("refusal_kind") or ""))
            why = f", because {kind}" if kind else ""
            lines.append(f"  {who}: the photo list stopped early: {_plain_reason(event.get('reason'))}{why}")
    at_least = "at least " if truncated else ""
    lines.append(f"  {at_least}{len(photos)} photo(s) could not be downloaded, {at_least}{len(links)} download link(s) could not be refreshed")
    shown = 0
    for event in photos:
        if shown >= limit:
            break
        name = event.get("filename") or event.get("asset_id") or "a photo"
        stage = f" at {event['failure_stage']}" if event.get("failure_stage") else ""
        lines.append(f"    {event.get('account', '?')}: {name}: {_plain_reason(event.get('reason'))} [{event.get('reason')}{stage}]")
        shown += 1
    for event in links:
        if shown >= limit:
            break
        cause = _LINK_CAUSES.get(str(event.get("cause")), "the download link could not be refreshed")
        lines.append(f"    {event.get('account', '?')}: {event.get('asset_id', 'a photo')}: {cause}")
        shown += 1
    if len(photos) + len(links) > shown:
        lines.append(f"    ...and {len(photos) + len(links) - shown} more, left out to keep this file small; the log has them all")
    return lines


def _count(value: object) -> str:
    return f"{value:,}" if isinstance(value, int) and not isinstance(value, bool) else "unknown"


def _group_listings(events: list[dict]) -> list[dict]:
    """One entry per listing, in order: the answers and count that came before its summary, then the summary."""
    pending: dict[str, dict] = {}
    listings: list[dict] = []
    for event in events:
        who = str(event.get("account", "?"))
        entry = pending.setdefault(who, {"account": who, "answers": [], "count": None, "summary": None})
        kind = _LISTING_EVENTS.get(str(event.get("event")))
        if kind == "answer":
            entry["answers"].append(event)
        elif kind == "count":
            entry["count"] = event
        elif kind in ("positions", "proof"):
            # Written after the listing's summary, so it joins the listing just closed.
            closed = next((e for e in reversed(listings) if e["account"] == who and kind not in e), None)
            (closed if closed is not None else entry)[kind] = event
        elif kind == "summary":
            entry["summary"] = event
            listings.append(pending.pop(who))
    listings += [entry for entry in pending.values() if entry["answers"] or entry["count"]]
    return listings


def _listing_lines(entry: dict) -> list[str]:
    summary, count, answers = entry["summary"] or {}, entry["count"], entry["answers"]
    lines = [f"  {entry['account']}:"]
    if count is None:
        lines.append("    iCloud's own total: not asked (this run did not record it)")
    elif count.get("ok") is False:
        status = count.get("http_status")
        detail = f", HTTP {status}" if isinstance(status, int) else ""
        lines.append(f"    iCloud's own total: could not be asked ({count.get('error_family', 'error')}{detail})")
    else:
        lines.append(f"    iCloud's own total: {_count(count.get('server_count'))} photos and videos")
    if summary:
        read = summary.get("read")
        same, missing = summary.get("skipped_same_master", 0), summary.get("skipped_master_missing", 0)
        lines.append(f"    PhotoFlow read: {_count(read)}")
        lines.append(f"    PhotoFlow skipped on purpose: {_count(same)} extra copies of one original (same_master), {_count(missing)} with no original returned (master_missing)")
        total = summary.get("server_count")
        if isinstance(total, int) and isinstance(read, int) and isinstance(same, int) and isinstance(missing, int):
            gap = total - (read + same + missing)
            lines.append(f"    Read plus skipped: {_count(read + same + missing)}; iCloud's total minus that: {gap:+,}")
        ended = summary.get("ended")
        pages = _count(summary.get("pages"))
        if ended == "reached_end":
            lines.append(f"    How the list ended: it reached the end, after {pages} page(s)")
        elif ended == "stopped_on_error":
            lines.append(
                f"    How the list ended: it stopped on an error ({summary.get('exception_family', 'other')}) "
                f"during the {summary.get('failed_request') or 'unknown'} request, after {_count(read)} photos and {pages} page(s)"
            )
        elif ended == "stopped_by_request":
            lines.append(f"    How the list ended: it was stopped on request, after {_count(read)} photos and {pages} page(s)")
    else:
        lines.append("    How the list ended: not recorded (the run may have been closed part way)")
    if entry.get("proof"):
        lines.append(
            "    iCloud's readiness check did not pass, but the whole list was read and matched iCloud's total, "
            "so PhotoFlow counts the list as complete"
        )
    lines += report_lines(entry.get("positions"))
    if answers:
        states: dict[str, int] = {}
        for answer in answers:
            states[str(answer.get("state"))] = states.get(str(answer.get("state")), 0) + 1
        tally = ", ".join(f"{name} x{number}" for name, number in states.items())
        lines.append(f"    Its readiness check was asked {len(answers)} time(s): {tally}")
        for answer in answers[:50]:
            kind = f" ({answer['kind']})" if answer.get("kind") else ""
            lines.append(f"      #{answer.get('attempt', '?')} {answer.get('at', 'time unknown')} UTC: {answer.get('state')}{kind}")
    else:
        lines.append("    Its readiness check: no answers recorded")
    return lines


def listing_summaries(config) -> list[str]:
    """What iCloud said about each library in the newest check, with its own total beside what PhotoFlow read. Never raises."""
    if config is None:
        return ["  the settings did not load, so this could not be read"]
    from photoflow.cli import AUDIT_LOG_NAME

    try:
        events, truncated = _events_of_last_check(Path(config.audit_log_dir) / AUDIT_LOG_NAME, keep=tuple(_LISTING_EVENTS))
        listings = _group_listings(events)
        lines = [line for entry in listings for line in _listing_lines(entry)]
    except Exception as exc:  # noqa: BLE001 - the report is for when something is wrong
        return [f"  the log could not be read for this ({type(exc).__name__})"]
    if not lines:
        if truncated:
            return [
                "  The log is larger than a report reads, and the start of the last check was not in the part that was read,",
                "  so what iCloud said about each library could not be found here; the log has it.",
            ]
        return ["  nothing was recorded in the last check (it may not have listed an iCloud library)"]
    if truncated:
        lines.insert(0, "  The log is larger than a report reads, so the first part of the last check may be missing here.")
    return lines


_LEVEL_WORDS = {
    LEVEL_NORMAL: "normal (lines about photos where nothing changed are left out; each step's summary line has the counts)",
    LEVEL_DETAILED: "detailed (every line is written)",
}


def log_detail_lines(config) -> list[str]:
    """How much the log says now and in the last check, and how many files it is spread over. Never raises."""
    if config is None:
        return ["  the settings did not load, so this could not be read"]
    from photoflow.cli import AUDIT_LOG_NAME

    path = Path(config.audit_log_dir) / AUDIT_LOG_NAME
    level = getattr(config, "audit_log_level", LEVEL_NORMAL)
    lines = [f"  Set to: {_LEVEL_WORDS.get(level, level)}"]
    try:
        events, _truncated = _events_of_last_check(path, keep=(_SYNC_START, _CHECK_START))
        first = events[0] if events else None
        if first is None:
            lines.append("  The last check was written at: no check found in the log")
        else:
            said = first.get("log_level")
            lines.append(
                f"  The last check was written at: {_LEVEL_WORDS.get(said, said) if said else 'not recorded (the check began before the log noted it)'}"
            )
        files = log_files(path)
        if files:
            total = sum(file.stat().st_size for file in files if file.exists())
            lines.append(
                f"  Log files: {len(files)} (the current one and {len(files) - 1} older), {total / (1024 * 1024):.1f} MB in all;"
                f" a file is rotated at {getattr(config, 'audit_log_max_mb', '?')} MB and {getattr(config, 'audit_log_keep', '?')} older ones are kept"
            )
    except Exception as exc:  # noqa: BLE001 - the report is for when something is wrong
        lines.append(f"  the log could not be read for this ({type(exc).__name__})")
    return lines


def build_report(
    config,
    *,
    version: str,
    now: datetime,
    nightly: bool | None = None,
    activity: Iterable[str] = (),
    log_lines: int = LOG_LINES,
) -> str:
    """The whole report as text. `activity` is the window's recent lines, if it keeps any."""
    private = _private_paths(config) if config is not None else []
    lines = _facts(config, version, now, nightly)
    if config is not None:
        lines += ["", "What the last runs did", *_recent_runs(config)]
        lines += ["", "What the log holds", *log_detail_lines(config)]
        lines += ["", "What iCloud said about each library", *listing_summaries(config)]
        lines += ["", "Photos that did not come down in the last check", *last_check_problems(config)]
    shown = [redact_line(line, private_paths=private) for line in activity if str(line).strip()]
    if shown:
        lines += ["", "Recent activity", *(f"  {line}" for line in shown[-200:])]
    log_path = None
    if config is not None:
        from photoflow.cli import AUDIT_LOG_NAME

        log_path = Path(config.audit_log_dir) / AUDIT_LOG_NAME
    lines += ["", f"The log (newest {log_lines} lines)"]
    tail = _tail(log_path, log_lines) if log_path is not None else []
    lines += [f"  {redact_line(line, private_paths=private)}" for line in tail if line.strip()] or ["  the log is empty"]
    lines += ["", "This file holds no passwords, codes or sign-in details."]
    return redact_text("\n".join(lines), private_paths=private) + "\n"
