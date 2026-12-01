"""Compare providers and models on one task, a few targets at a time. No Qt.

Roadmap slice 21, the last of Milestone 4, steering spec section 7.3. The
owner has several providers (the Spark, Ollama, perhaps a cloud profile he
has authorized) and wants to see, for one task on a few photos, what each
model returns, how long it took and what it cost, before trusting one with
the whole library. This module is that, and only that:

* **One task, several profiles, a few targets, in turn** (`run_comparison`).
  The tasks are the two human-readable ones that exist: `caption` over
  selected photos (the slice 19 request: the grid thumbnail and
  `semantic.CAPTION_PROMPT`) and `suggest` over selected event candidates
  (the slice 20 names request, one event a request). `embed` is excluded
  because a vector is not something a person can judge by eye. Each
  profile is run after the previous one, every target one request; there
  is no parallel fan-out and nothing decides anything on its own. The
  spec's "no autonomous multi-agent architecture" is honoured by having
  no agents at all: a loop, a request, a row.
* **Every call through the slice 17 gate** (`providers.authorize`, once per
  profile and payload kind per run). A cloud profile runs only under an
  active authorization for the task's payload kind (`thumbnail` for a
  caption, `metadata` for a name); a refusal is a cell that says so, one
  `compare.refused` audit line, and the other profiles still run. With
  `[ai] enabled = false` every profile is refused and nothing is sent.
  Every request writes one `compare.call` line with the profile, the task,
  the payload kind and the bytes sent.
* **Every cell keeps what produced it** (`Catalog.record_comparison_result`).
  The provider and model, the exact prompt (the caption prompt with the
  thumbnail's size, or the full names prompt with the event described),
  the settings (`CompareSettings`: token limit, timeout, whether logprobs
  were asked for), the raw output, the wall time in milliseconds, the
  provider's reported usage object as it came (`usage_json`; the table
  says "not reported" when there was none, and "cost not reported" unless
  the usage carried a `cost` field, which the OpenAI and Anthropic APIs do
  not), and `confidence_json` only when the provider returned token
  logprobs (OpenAI-shaped providers asked with `logprobs: true`; the
  per-token numbers are stored as returned, with their tokens, named
  `logprob`, and the table prints them one by one) or the answer carried
  an explicit `confidence` field (the names prompt asks for one; stored as
  the model gave it, named `confidence`). Nothing is summed, rounded,
  made into a probability or invented: a provider that reports neither
  gets null and the table says "not reported". The output is the answer's
  text exactly as it came; the caption cleanup slice 19 applies (one line,
  quotes off, 300 characters) happens only when a caption is accepted.
* **A result is a suggestion until the owner accepts it** (`accept_result`,
  `decline_result`). Accepting a caption stores it as the file's caption
  (`ai_captions`, with this profile's provenance, the same row slice 19
  writes, marked `accepted` so the index pass keeps it whatever model it
  is configured with, until the owner asks for a refresh); accepting an
  event name names the candidate with this
  profile's provenance and accepts it through slice 20's own
  `accept_suggestion`, which makes the event album. Declining records the
  no. Nothing is applied on its own, and a cell that was refused, failed
  or skipped cannot be accepted. `forget_comparisons` deletes every run
  and result, audited; an accepted caption or album is the owner's and
  stays.

The transport is `providers._Http`, which refuses any URL off the
profile's own origin and follows no redirect; every server string is
scrubbed of the key before it is stored or shown.
"""

from __future__ import annotations

import json
import time
import urllib.error
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from http.client import HTTPException
from typing import Any, TextIO

from photoflow import __version__
from photoflow.catalog import (
    COMPARISON_TARGET_EVENT,
    COMPARISON_TARGET_FILE,
    RESULT_ANSWERED,
    RESULT_FAILED,
    RESULT_REFUSED,
    RESULT_SKIPPED,
    RUN_COMPLETE,
    RUN_FAILED,
    RUN_INCOMPLETE,
    RUN_KIND_COMPARE,
    SUGGESTION_ACCEPTED,
    SUGGESTION_DECLINED,
    SUGGESTION_KIND_EVENT,
    SUGGESTION_SUGGESTED,
    AiProfileRow,
    AiSuggestionRow,
    Catalog,
    ComparisonResultRow,
    ComparisonRow,
)
from photoflow.exit_codes import ExitCode, RunStatus, exit_code_for
from photoflow.icloud.ports import AuditSink
from photoflow.providers import (
    CLOUD,
    TASK_CAPABILITY,
    CredentialStore,
    Opener,
    _default_opener,
    _error_text,
    _Http,
    authorize,
    profile_locality,
    scrub,
)
from photoflow.semantic import CAPTION_MAX_TOKENS, CAPTION_PROMPT
from photoflow.suggest import CAPTIONS_PER_EVENT, MAX_TOKENS_NAMES, NAME_LIMIT, SuggestError, _names_prompt, accept_suggestion
from photoflow.thumbnails import LOOKUP_READY, SIZE_GRID, ThumbnailCache, thumbnails_root_for

__all__ = [
    "COMPARE_RUN_ACCOUNT",
    "COMPARE_TASKS",
    "NOT_REPORTED",
    "REQUEST_TIMEOUT",
    "TASK_PAYLOAD",
    "TASK_TARGET",
    "CompareError",
    "CompareSettings",
    "ComparisonReport",
    "TargetLabel",
    "accept_result",
    "confidence_text",
    "cost_text",
    "decline_result",
    "forget_comparisons",
    "format_comparison",
    "outcome_text",
    "format_runs",
    "run_comparison",
    "settings_for",
    "summary_line",
    "target_labels",
    "time_text",
    "usage_text",
]

#: The tasks a person can compare by eye. `embed` is excluded: a vector is not readable.
COMPARE_TASKS = ("caption", "suggest")
#: The payload kind each task sends, the one the gate is asked about.
TASK_PAYLOAD = {"caption": "thumbnail", "suggest": "metadata"}
#: What a task's targets are: files (photos) or event candidates (`ai_suggestions` rows of kind `event`).
TASK_TARGET = {"caption": COMPARISON_TARGET_FILE, "suggest": COMPARISON_TARGET_EVENT}
#: The run row's account and `period` column.
COMPARE_RUN_ACCOUNT = "library"
COMPARE_SCOPE = "selected targets"
#: How long one request may take.
REQUEST_TIMEOUT = 120.0
#: The word every cell shows for a usage or confidence the provider did not return.
NOT_REPORTED = "not reported"
#: How many targets one run takes at most: this is a look before a commitment, not a pass over the library.
MAX_TARGETS = 24
#: Confidence names, as stored in `confidence_json`.
CONFIDENCE_LOGPROB = "logprob"
CONFIDENCE_FIELD = "confidence"


class CompareError(Exception):
    """A request that changes nothing: a bad task, an unknown profile, no targets, a decided cell."""


@dataclass(frozen=True)
class CompareSettings:
    """What every profile is given, recorded with the run.

    `max_tokens` None means the task's own limit (`semantic.CAPTION_MAX_TOKENS`,
    `suggest.MAX_TOKENS_NAMES`). `logprobs` asks an OpenAI-shaped provider for
    token logprobs so a confidence can be reported when the provider has one;
    the Anthropic API has none and is never asked. `timeout` is per request.
    """

    max_tokens: int | None = None
    timeout: float = REQUEST_TIMEOUT
    logprobs: bool = True

    def tokens_for(self, task: str) -> int:
        if self.max_tokens is not None:
            return int(self.max_tokens)
        return CAPTION_MAX_TOKENS if task == "caption" else MAX_TOKENS_NAMES


def settings_for(task: str, settings: CompareSettings) -> dict[str, object]:
    """The `settings_json` of a run: what every cell of it was produced with."""
    return {
        "task": task,
        "payload_kind": TASK_PAYLOAD[task],
        "prompt": CAPTION_PROMPT if task == "caption" else "the slice 20 event names prompt, one event a request (the full text is each cell's prompt)",
        "max_tokens": settings.tokens_for(task),
        "timeout_seconds": float(settings.timeout),
        "logprobs_requested": bool(settings.logprobs),
        "image": f"the grid thumbnail JPEG, long edge {256} pixels" if task == "caption" else None,
        "photoflow_version": __version__,
    }


@dataclass
class ComparisonReport:
    """The outcome of one `run_comparison`: the run row, its cells, and the counts."""

    run: ComparisonRow | None = None
    results: list[ComparisonResultRow] = field(default_factory=list)
    answered: int = 0
    refused: int = 0
    failed: int = 0
    skipped: int = 0
    message: str = ""
    status: RunStatus = RunStatus.OK

    @property
    def exit_code(self) -> ExitCode:
        return exit_code_for(self.status)

    def counts(self) -> dict[str, object]:
        return {"answered": self.answered, "refused": self.refused, "failed": self.failed, "skipped": self.skipped, "results": len(self.results)}


# ----------------------------------------------------------------------
# The requests
# ----------------------------------------------------------------------


@dataclass
class _Answer:
    text: str | None
    error: str
    usage: dict | None
    confidence: dict | None
    bytes_sent: int


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict) and part.get("type", "text") == "text")
    return ""


def _usage_of(parsed: Mapping[str, Any]) -> dict | None:
    """The provider's usage object, as it came, kept only when it is a JSON object with something in it."""
    usage = parsed.get("usage")
    if isinstance(usage, dict) and usage:
        try:
            json.dumps(usage)
        except (TypeError, ValueError):
            return None
        return dict(usage)
    return None


def _logprob_confidence(choice: Mapping[str, Any]) -> dict | None:
    """OpenAI shape: `choices[0].logprobs.content[*].logprob`. The per-token numbers exactly as returned, with their tokens; None when absent.

    Nothing is summed or rounded: the owner sees the provider's numbers, not one PhotoFlow made from them.
    """
    logprobs = choice.get("logprobs")
    if not isinstance(logprobs, dict):
        return None
    content = logprobs.get("content")
    if not isinstance(content, list) or not content:
        return None
    per_token: list[int | float] = []
    token_texts: list[str] = []
    for entry in content:
        if not isinstance(entry, dict):
            return None
        number = entry.get("logprob")
        if isinstance(number, bool) or not isinstance(number, (int, float)):
            return None
        per_token.append(number)
        token_texts.append(str(entry.get("token", "")))
    return {"name": CONFIDENCE_LOGPROB, "tokens": len(per_token), "per_token": per_token, "token_texts": token_texts}


def _field_confidence(text: str | None) -> dict | None:
    """An explicit `confidence` field in a JSON answer (the names prompt asks for one), kept as the model gave it."""
    if not text:
        return None
    from photoflow.suggest import parse_json_answer

    parsed = parse_json_answer(text)
    if parsed is None:
        return None
    candidates: list[Any] = [parsed]
    events = parsed.get("events")
    if isinstance(events, list):
        candidates.extend(e for e in events if isinstance(e, dict))
    for entry in candidates:
        if "confidence" in entry and isinstance(entry["confidence"], (int, float, str)) and not isinstance(entry["confidence"], bool):
            return {"name": CONFIDENCE_FIELD, "value": entry["confidence"], "source": "the answer's confidence field"}
    return None


def _request(http: _Http, profile: AiProfileRow, *, prompt: str, jpeg: bytes | None, max_tokens: int, logprobs: bool) -> _Answer:
    """One completion, the raw answer read for its text, its usage and a logprob when the provider gave one."""
    import base64

    base = profile.base_url.rstrip("/")
    if profile.type == "anthropic":
        content: Any = prompt
        if jpeg is not None:
            content = [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": base64.b64encode(jpeg).decode("ascii")}},
                {"type": "text", "text": prompt},
            ]
        url = f"{base}/v1/messages"
        body: dict[str, Any] = {"model": profile.model, "max_tokens": max_tokens, "messages": [{"role": "user", "content": content}]}
    else:
        content = prompt
        if jpeg is not None:
            content = [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{base64.b64encode(jpeg).decode('ascii')}"}},
            ]
        url = f"{base}/chat/completions"
        body = {"model": profile.model, "max_tokens": max_tokens, "messages": [{"role": "user", "content": content}]}
        if logprobs:
            body["logprobs"] = True
    bytes_sent = len(json.dumps(body).encode("utf-8"))
    try:
        status, _headers, parsed = http.call("POST", url, body)
    except (urllib.error.URLError, HTTPException, OSError, ValueError) as exc:
        return _Answer(None, scrub(f"request failed ({getattr(exc, 'reason', None) or exc})", http.secret), None, None, bytes_sent)
    if status != 200 or not isinstance(parsed, dict):
        return _Answer(None, scrub(f"HTTP {status} {_error_text(parsed)}".strip(), http.secret), None, None, bytes_sent)
    usage = _usage_of(parsed)
    if profile.type == "anthropic":
        text = _content_text(parsed.get("content"))
        return _Answer(text, "", usage, _field_confidence(text), bytes_sent)
    choices = parsed.get("choices")
    if not (isinstance(choices, list) and choices and isinstance(choices[0], dict)):
        return _Answer(None, "the answer had no choices", usage, None, bytes_sent)
    message = choices[0].get("message") or {}
    text = _content_text(message.get("content") if isinstance(message, dict) else "")
    confidence = _logprob_confidence(choices[0]) or _field_confidence(text)
    return _Answer(text, "", usage, confidence, bytes_sent)


# ----------------------------------------------------------------------
# The run
# ----------------------------------------------------------------------


def _secret_for(credentials: CredentialStore | None, profile: AiProfileRow) -> str | None:
    if credentials is None:
        return None
    try:
        return credentials.get(profile.name)
    except Exception:  # noqa: BLE001 - a damaged store is "no key"; the request then fails and says so
        return None


def _version_of(catalog: Catalog, profile: AiProfileRow) -> str:
    row = catalog.last_ai_validation(profile.id)
    return row.version if row is not None and row.version else "unknown"


def _resolve_profiles(catalog: Catalog, names: Sequence[str | AiProfileRow]) -> list[AiProfileRow]:
    out: list[AiProfileRow] = []
    for name in names:
        if isinstance(name, AiProfileRow):
            row = catalog.ai_profile(name.id)
        else:
            row = catalog.ai_profile_by_name(str(name).strip())
        if row is None:
            raise CompareError(f"no saved profile named {getattr(name, 'name', name)!r}; photoflow ai status lists them")
        if any(existing.id == row.id for existing in out):
            continue
        out.append(row)
    if len(out) < 2:
        raise CompareError("compare needs at least two profiles (--profiles a,b); one model alone is not a comparison")
    return out


def _event_description(row: AiSuggestionRow, captions: Mapping[int, str], people: Mapping[int, tuple[str, ...]]) -> dict:
    """The event as the slice 20 names request describes it: dates, count, location words, people, a caption sample. No file name."""
    names: list[str] = []
    sample: list[str] = []
    for file_id in row.members:
        for name in people.get(file_id, ()):
            if name not in names:
                names.append(name)
        caption = captions.get(file_id)
        if caption and caption not in sample and len(sample) < CAPTIONS_PER_EVENT:
            sample.append(caption)
    return {
        "index": 0,
        "start": str(row.evidence.get("start", "")),
        "end": str(row.evidence.get("end", "")),
        "photos": len(row.members),
        "location": str(row.evidence.get("location") or "unknown"),
        "people": names,
        "captions": sample,
    }


def run_comparison(
    task: str,
    profiles: Sequence[str | AiProfileRow],
    targets: Sequence[int],
    settings: CompareSettings | None = None,
    *,
    config,
    catalog: Catalog,
    sink: AuditSink,
    stream: TextIO | None = None,
    credentials: CredentialStore | None = None,
    opener: Opener = _default_opener,
) -> ComparisonReport:
    """One task over several profiles and a few targets, each profile in turn, every call through the gate. See the module docstring.

    `profiles` are saved profile names (or rows), two at least; `targets`
    are file ids for `caption` and event suggestion ids for `suggest`, at
    most `MAX_TARGETS`. Every cell is recorded as it is produced, so an
    interrupted run keeps what it got. The report's status is `INCOMPLETE`
    when any cell was refused or failed.
    """
    if task not in COMPARE_TASKS:
        raise CompareError(f"{task!r} cannot be compared; the tasks are {', '.join(COMPARE_TASKS)} (embed is a vector, not something to read)")
    settings = settings or CompareSettings()
    chosen = _resolve_profiles(catalog, profiles)
    wanted = list(dict.fromkeys(int(t) for t in targets))
    if not wanted:
        raise CompareError(f"compare needs at least one target: {'file ids (--ids)' if task == 'caption' else 'event suggestion ids (--ids; photoflow suggest list --kind event shows them)'}")
    if len(wanted) > MAX_TARGETS:
        raise CompareError(f"compare takes at most {MAX_TARGETS} targets a run; this is a look at a few before trusting a model with the library")
    ai = getattr(config, "ai", None)
    payload_kind = TASK_PAYLOAD[task]
    target_kind = TASK_TARGET[task]
    capability = TASK_CAPABILITY[task]
    report = ComparisonReport()
    run_row_id = catalog.start_run(account=COMPARE_RUN_ACCOUNT, period=COMPARE_SCOPE, kind=RUN_KIND_COMPARE)
    run = catalog.start_comparison(task=task, settings=settings_for(task, settings), profiles=[p.name for p in chosen], targets=wanted)
    report.run = run
    sink.emit(
        "compare.started",
        {
            "run": run.id, "run_row": run_row_id, "task": task, "payload_kind": payload_kind, "profiles": [p.name for p in chosen],
            "targets": len(wanted), "ai_enabled": bool(getattr(ai, "enabled", False)), "photoflow_version": __version__,
            **{k: v for k, v in run.settings.items() if k in ("max_tokens", "timeout_seconds", "logprobs_requested")},
        },
    )
    try:
        # What every target needs, read once.
        files: dict[int, Any] = {}
        events: dict[int, AiSuggestionRow] = {}
        jpegs: dict[int, bytes | None] = {}
        skip_reasons: dict[int, str] = {}
        if task == "caption":
            from photoflow.browser import items_from_rows

            by_id = {item.file_id: item for item in items_from_rows(catalog.browser_rows(), None)}
            cache = ThumbnailCache(thumbnails_root_for(config))
            for file_id in wanted:
                item = by_id.get(file_id)
                if item is None:
                    skip_reasons[file_id] = f"no file with id {file_id} in the catalog"
                    continue
                files[file_id] = item
                if item.video:
                    skip_reasons[file_id] = "a video has no thumbnail to send"
                    continue
                lookup = cache.lookup(file_id, item.sha256, SIZE_GRID)
                if lookup.status != LOOKUP_READY or lookup.path is None:
                    skip_reasons[file_id] = "no grid thumbnail yet; run photoflow thumbnails (or open the Browser) first"
                    continue
                try:
                    jpegs[file_id] = lookup.path.read_bytes()
                except OSError as exc:
                    skip_reasons[file_id] = f"the thumbnail could not be read ({type(exc).__name__})"
        else:
            captions = catalog.current_captions()
            people = catalog.file_people_names()
            for suggestion_id in wanted:
                row = catalog.ai_suggestion(suggestion_id)
                if row is None or row.kind != SUGGESTION_KIND_EVENT:
                    skip_reasons[suggestion_id] = f"no event candidate with id {suggestion_id}; photoflow suggest list --kind event shows them"
                    continue
                events[suggestion_id] = row
        descriptions = {sid: _event_description(row, captions, people) for sid, row in events.items()} if task != "caption" else {}

        for profile in chosen:
            locality = profile_locality(profile)
            version = _version_of(catalog, profile)
            common = dict(profile=profile.name, provider_type=profile.type, model=profile.model, version=version, locality=locality, target_kind=target_kind)

            def record(target_id: int, *, prompt: str = "", output: str = "", ms: int = 0, usage=None, confidence=None, outcome: str, error: str = "") -> None:
                cell = catalog.record_comparison_result(
                    run.id, **common, target_id=target_id, prompt=prompt, output=output, ms=ms, usage=usage, confidence=confidence,
                    outcome=outcome, error=error,
                )
                report.results.append(cell)

            if capability not in profile.capabilities:
                reason = f"{profile.name} does not declare the {capability} capability the {task} task needs"
                for target_id in wanted:
                    record(target_id, outcome=RESULT_SKIPPED, error=reason)
                report.skipped += len(wanted)
                sink.emit("compare.skipped", {"run": run.id, "profile": profile.name, "task": task, "reason": reason})
                continue
            decision = authorize(profile, task, payload_kind, ai=ai, catalog=catalog, sink=sink)
            if not decision.allowed:
                for target_id in wanted:
                    record(target_id, outcome=RESULT_REFUSED, error=decision.reason)
                report.refused += len(wanted)
                sink.emit(
                    "compare.refused",
                    {"run": run.id, "profile": profile.name, "locality": locality, "task": task, "payload_kind": payload_kind, "reason": decision.reason},
                )
                continue
            http = _Http(profile, _secret_for(credentials, profile), opener, settings.timeout)
            max_tokens = settings.tokens_for(task)
            for target_id in wanted:
                if target_id in skip_reasons:
                    record(target_id, outcome=RESULT_SKIPPED, error=skip_reasons[target_id])
                    report.skipped += 1
                    continue
                if task == "caption":
                    jpeg = jpegs[target_id]
                    assert jpeg is not None
                    prompt_text = CAPTION_PROMPT
                    stored_prompt = f"{CAPTION_PROMPT} [image: the grid thumbnail JPEG, {len(jpeg)} bytes, long edge 256 pixels]"
                else:
                    jpeg = None
                    prompt_text = _names_prompt([descriptions[target_id]])
                    stored_prompt = prompt_text
                started = time.perf_counter()
                answer = _request(http, profile, prompt=prompt_text, jpeg=jpeg, max_tokens=max_tokens, logprobs=settings.logprobs and profile.type != "anthropic")
                ms = int(round((time.perf_counter() - started) * 1000))
                outcome = RESULT_ANSWERED if answer.text is not None else RESULT_FAILED
                # The raw answer, untouched: the comparison is of what the models returned.
                output = answer.text if answer.text is not None else ""
                record(
                    target_id, prompt=stored_prompt, output=output, ms=ms, usage=answer.usage, confidence=answer.confidence,
                    outcome=outcome, error=answer.error,
                )
                if outcome == RESULT_ANSWERED:
                    report.answered += 1
                else:
                    report.failed += 1
                sink.emit(
                    "compare.call",
                    {
                        "run": run.id, "profile": profile.name, "type": profile.type, "model": profile.model, "locality": locality,
                        "task": task, "payload_kind": payload_kind, "target_kind": target_kind, "target_id": target_id,
                        "bytes_sent": answer.bytes_sent, "ms": ms, "outcome": outcome, "error": answer.error,
                        "usage_reported": answer.usage is not None, "confidence_reported": answer.confidence is not None,
                        "authorization_id": decision.authorization_id,
                    },
                )
        if report.refused or report.failed:
            report.status = RunStatus.INCOMPLETE
        bits = [f"{report.answered} answered"]
        if report.refused:
            bits.append(f"{report.refused} refused by the gate")
        if report.failed:
            bits.append(f"{report.failed} failed")
        if report.skipped:
            bits.append(f"{report.skipped} skipped")
        report.message = ", ".join(bits)
        return _finish(sink, report, stream, catalog, run_row_id)
    except BaseException as exc:
        closed = catalog.run(run_row_id)
        if closed is not None and not closed.finished:
            interrupted = isinstance(exc, (KeyboardInterrupt, SystemExit))
            catalog.finish_run(run_row_id, status=RUN_INCOMPLETE if interrupted else RUN_FAILED, counts={"interrupted": True} if interrupted else {"crashed": True})
            catalog.finish_comparison(run.id, status=RUN_INCOMPLETE if interrupted else RUN_FAILED)
        raise


def _finish(sink: AuditSink, report: ComparisonReport, stream: TextIO | None, catalog: Catalog, run_row_id: int) -> ComparisonReport:
    assert report.run is not None
    status = RUN_COMPLETE if report.status is RunStatus.OK else RUN_INCOMPLETE
    catalog.finish_run(run_row_id, status=status, counts=report.counts())
    report.run = catalog.finish_comparison(report.run.id, status=status) or report.run
    sink.emit("compare.finished", {"run": report.run.id, "status": report.status, "exit_code": int(report.exit_code), "message": report.message, **report.counts()})
    if stream is not None:
        print(summary_line(report), file=stream)
    return report


def summary_line(report: ComparisonReport) -> str:
    run = report.run
    head = f"compare: {report.status}; run {run.id} ({run.task}, {len(run.profiles)} profile(s), {len(run.targets)} target(s))" if run is not None else f"compare: {report.status}"
    return f"{head}: {report.message}. Every result is a suggestion until you accept it."


# ----------------------------------------------------------------------
# Accept, decline, forget
# ----------------------------------------------------------------------


def _cell(catalog: Catalog, result_id: int) -> ComparisonResultRow:
    row = catalog.comparison_result(int(result_id))
    if row is None:
        raise CompareError(f"no comparison result with id {result_id}; photoflow compare show lists them")
    return row


def _open(row: ComparisonResultRow) -> None:
    if row.outcome != RESULT_ANSWERED:
        raise CompareError(f"result {row.id} holds no answer ({row.outcome}: {row.error}); there is nothing to accept or decline")
    if row.state == SUGGESTION_ACCEPTED:
        raise CompareError(f"result {row.id} was already accepted on {row.decided_at}")
    if row.state == SUGGESTION_DECLINED:
        raise CompareError(f"result {row.id} was declined on {row.decided_at}")


def _fields(row: ComparisonResultRow) -> dict[str, object]:
    return {
        "id": row.id, "run": row.run_id, "profile": row.profile, "model": row.model, "version": row.version, "locality": row.locality,
        "target_kind": row.target_kind, "target_id": row.target_id, "output_chars": len(row.output),
    }


def accept_result(config, *, result_id: int, catalog: Catalog, sink: AuditSink, stream: TextIO, via: str = "cli") -> ComparisonResultRow:
    """Apply one answered cell through the existing paths: a caption becomes the file's caption, an event name an accepted event."""
    row = _cell(catalog, result_id)
    _open(row)
    run = catalog.comparison(row.run_id)
    task = run.task if run is not None else ("caption" if row.target_kind == COMPARISON_TARGET_FILE else "suggest")
    if task == "caption":
        copy = catalog.copy_by_id(row.target_id)
        if copy is None:
            raise CompareError(f"result {row.id} captions file {row.target_id}, which the catalog no longer has")
        from photoflow.semantic import _clean_caption

        # The stored caption takes slice 19's cleanup (one line, quotes off, its length limit); the cell keeps the raw answer.
        caption = _clean_caption(row.output)
        if not caption:
            raise CompareError(f"result {row.id} is an empty caption; nothing to store")
        catalog.record_ai_caption(
            row.target_id, sha256=copy.sha256, caption=caption, provider=row.profile, provider_type=row.provider_type, model=row.model,
            version=row.version, accepted=True,
        )
        decided = catalog.decide_comparison_result(row.id, SUGGESTION_ACCEPTED)
        assert decided is not None
        sink.emit("compare.accepted", {**_fields(decided), "via": via, "applied": "caption"})
        print(f"compare accept: result {row.id} is now the caption of file {row.target_id}, by {row.made_by}", file=stream)
        return decided
    suggestion = catalog.ai_suggestion(row.target_id)
    if suggestion is None or suggestion.kind != SUGGESTION_KIND_EVENT:
        raise CompareError(f"result {row.id} names event candidate {row.target_id}, which the catalog no longer has")
    if suggestion.state != SUGGESTION_SUGGESTED:
        raise CompareError(f"event candidate {suggestion.id} was already {suggestion.state} on {suggestion.decided_at}")
    name = _event_name_of(row.output)
    if not name:
        raise CompareError(f"result {row.id} holds no event name that can be read; nothing to accept")
    confidence = row.confidence.get("value") if row.confidence and row.confidence.get("name") == CONFIDENCE_FIELD else None
    try:
        numeric = float(confidence) if confidence is not None else None  # type: ignore[arg-type]
    except (TypeError, ValueError):
        numeric = None
    catalog.record_ai_suggestion(
        kind=SUGGESTION_KIND_EVENT, key=suggestion.key, text=name, members=suggestion.members, confidence=numeric,
        provider=row.profile, provider_type=row.provider_type, model=row.model, version=row.version,
        evidence={**suggestion.evidence, "comparison_run": row.run_id, "comparison_result": row.id},
    )
    try:
        accepted = accept_suggestion(config, suggestion_id=suggestion.id, catalog=catalog, sink=sink, stream=stream, via=via)
    except SuggestError as exc:
        # The candidate goes back to what it was: the owner did not accept this name.
        catalog.record_ai_suggestion(
            kind=SUGGESTION_KIND_EVENT, key=suggestion.key, text=suggestion.text, members=suggestion.members, confidence=suggestion.confidence,
            provider=suggestion.provider, provider_type=suggestion.provider_type, model=suggestion.model, version=suggestion.version,
            evidence=suggestion.evidence,
        )
        raise CompareError(str(exc)) from exc
    decided = catalog.decide_comparison_result(row.id, SUGGESTION_ACCEPTED)
    assert decided is not None
    sink.emit("compare.accepted", {**_fields(decided), "via": via, "applied": "event", "album_id": accepted.applied_album_id, "name": name})
    print(f"compare accept: result {row.id} named event {suggestion.id} {name!r}, by {row.made_by}", file=stream)
    return decided


def _event_name_of(output: str) -> str:
    """The name in a names answer: the JSON's first event name, else the text itself when it is short enough to be one."""
    from photoflow.suggest import _clean_name, parse_json_answer

    parsed = parse_json_answer(output)
    if parsed is not None:
        events = parsed.get("events")
        if isinstance(events, list):
            for entry in events:
                if isinstance(entry, dict) and _clean_name(entry.get("name")):
                    return _clean_name(entry.get("name"))
        if _clean_name(parsed.get("name")):
            return _clean_name(parsed.get("name"))
        return ""
    # Plain text counts as a name only when it reads as one: a few words on one line, as the prompt asked (two to six).
    text = _clean_name(output)
    if not text or "\n" in output.strip() or len(text.split()) > 8 or len(text) >= NAME_LIMIT:
        return ""
    return text


def decline_result(config, *, result_id: int, catalog: Catalog, sink: AuditSink, stream: TextIO, via: str = "cli") -> ComparisonResultRow:
    """Record the owner's no on one answered cell. The row stays as the record."""
    row = _cell(catalog, result_id)
    _open(row)
    decided = catalog.decide_comparison_result(row.id, SUGGESTION_DECLINED)
    assert decided is not None
    sink.emit("compare.declined", {**_fields(decided), "via": via})
    print(f"compare decline: result {row.id} by {row.made_by} declined", file=stream)
    return decided


def forget_comparisons(*, catalog: Catalog, sink: AuditSink, stream: TextIO | None = None, via: str = "cli") -> tuple[int, int]:
    """`Forget AI comparisons`: every run and result deleted, audited. Accepted captions and event albums are the owner's and stay."""
    runs, results = catalog.forget_comparisons()
    sink.emit("compare.forgotten", {"runs": runs, "results": results, "via": via})
    if stream is not None:
        print(f"compare: forgot {runs} run(s) and {results} result(s); accepted captions and event albums stay", file=stream)
    return runs, results


# ----------------------------------------------------------------------
# The table
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class TargetLabel:
    """How one target is named in the table: `file 12 IMG_0001.JPG`, `event 5: 3 file(s), 2019-07-04T14:00 to ...`."""

    kind: str
    target_id: int
    text: str

    @property
    def heading(self) -> str:
        return f"{self.kind} {self.target_id}: {self.text}" if self.text else f"{self.kind} {self.target_id}"


def target_labels(catalog: Catalog, run: ComparisonRow) -> dict[int, TargetLabel]:
    """A label per target of the run, from the catalog: the file's name, or the event's span and count."""
    kind = TASK_TARGET.get(run.task, COMPARISON_TARGET_FILE)
    out: dict[int, TargetLabel] = {}
    for target_id in run.targets:
        if kind == COMPARISON_TARGET_FILE:
            copy = catalog.copy_by_id(target_id)
            from pathlib import PurePath

            text = PurePath(copy.path).name if copy is not None else "(no longer in the catalog)"
        else:
            row = catalog.ai_suggestion(target_id)
            if row is None:
                text = "(no longer in the catalog)"
            else:
                start, end = str(row.evidence.get("start", ""))[:16], str(row.evidence.get("end", ""))[:16]
                where = f" near {row.evidence['location']}" if row.evidence.get("location") else ""
                named = f" (now {row.text!r}, {row.state})" if row.text else ""
                text = f"{len(row.members)} file(s), {start} to {end}{where}{named}"
        out[target_id] = TargetLabel(kind, target_id, text)
    return out


def time_text(row: ComparisonResultRow) -> str:
    if row.outcome != RESULT_ANSWERED and row.ms == 0:
        return ""
    return f"{row.ms} ms" if row.ms < 10000 else f"{row.ms / 1000:.1f} s"


def usage_text(row: ComparisonResultRow) -> str:
    """The provider's usage as words: tokens in and out when it named them, else the fields as they are, else `not reported`."""
    usage = row.usage
    if not usage:
        return f"{NOT_REPORTED}; {cost_text(row)}"
    tokens_in = usage.get("prompt_tokens", usage.get("input_tokens"))
    tokens_out = usage.get("completion_tokens", usage.get("output_tokens"))
    if tokens_in is not None or tokens_out is not None:
        text = f"{tokens_in if tokens_in is not None else '?'} in, {tokens_out if tokens_out is not None else '?'} out tokens"
    else:
        text = ", ".join(f"{k} {v}" for k, v in usage.items() if not isinstance(v, (dict, list)))[:120] or NOT_REPORTED
    return f"{text}; {cost_text(row)}"


def cost_text(row: ComparisonResultRow) -> str:
    """`cost 0.0012` when the usage carried a cost field (some OpenAI-compatible gateways do), else `cost not reported`."""
    usage = row.usage or {}
    for key in ("cost", "total_cost", "cost_usd"):
        value = usage.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return f"cost {value}"
    return f"cost {NOT_REPORTED}"


def confidence_text(row: ComparisonResultRow) -> str:
    """The provider's own number with its name, never a probability made from it; `not reported` when there is none."""
    confidence = row.confidence
    if not confidence:
        return NOT_REPORTED
    name = str(confidence.get("name", "confidence"))
    if name == CONFIDENCE_LOGPROB:
        per_token = confidence.get("per_token")
        numbers = ", ".join(str(n) for n in per_token) if isinstance(per_token, list) and per_token else str(confidence.get("value", "?"))
        return f"logprob per token {numbers} ({confidence.get('tokens', '?')} token(s), as the provider returned them)"
    return f"{name} {confidence.get('value')} (as the model reported it, not a probability)"


def outcome_text(row: ComparisonResultRow) -> str:
    if row.outcome == RESULT_ANSWERED:
        return row.state
    return f"{row.outcome}: {row.error}"


def format_comparison(run: ComparisonRow, results: Sequence[ComparisonResultRow], labels: Mapping[int, TargetLabel]) -> list[str]:
    """`photoflow compare`'s table: one block per target, one line per profile with output, time, usage, confidence and state."""
    lines = [
        f"compare run {run.id}: {run.task} over {len(run.targets)} target(s) with {', '.join(run.profiles)}; "
        f"{run.created_at[:16].replace('T', ' ')}, {run.status}",
        f"  settings: max_tokens {run.settings.get('max_tokens')}, timeout {run.settings.get('timeout_seconds')} s, "
        f"logprobs {'asked for' if run.settings.get('logprobs_requested') else 'not asked for'}, payload {run.settings.get('payload_kind')}",
    ]
    by_target: dict[int, list[ComparisonResultRow]] = {}
    for row in results:
        by_target.setdefault(row.target_id, []).append(row)
    for target_id in run.targets:
        label = labels.get(target_id)
        lines.append(f"  {label.heading if label is not None else f'{run.task} target {target_id}'}")
        cells = by_target.get(target_id, [])
        for profile in run.profiles:
            cell = next((c for c in cells if c.profile == profile), None)
            if cell is None:
                lines.append(f"    {profile}: (no result)")
                continue
            if cell.outcome != RESULT_ANSWERED:
                lines.append(f"    [{cell.id}] {cell.made_by}, {cell.locality}: {outcome_text(cell)}")
                continue
            lines.append(
                f"    [{cell.id}] {cell.made_by}, {cell.locality}: {cell.output!r}  |  {time_text(cell)}  |  {usage_text(cell)}  |  "
                f"confidence {confidence_text(cell)}  |  {cell.state}"
            )
    lines.append("  accept a result: photoflow compare accept ID; decline: photoflow compare decline ID. Nothing is applied until you do.")
    return lines


def format_runs(runs: Sequence[ComparisonRow]) -> list[str]:
    """`photoflow compare list`: one line per run."""
    if not runs:
        return ["no comparisons yet; photoflow compare --task caption --profiles a,b --ids 1,2 runs one"]
    return [
        f"  {run.id:>5}  {run.task:<8}  {run.status:<10}  {len(run.profiles)} profile(s) ({', '.join(run.profiles)}), {len(run.targets)} target(s)  {run.created_at[:16].replace('T', ' ')}"
        for run in runs
    ]
