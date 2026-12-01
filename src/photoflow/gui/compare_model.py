"""The Compare page's view model: the read the worker answers, the request it runs, the cells. No Qt.

Roadmap slice 21. The page (`photoflow.gui.tabs.compare`) lets the owner
pick a task, two or more profiles and a few targets, run the comparison,
and see a table per target with one column per model: the output, the
time, the usage the provider reported, the confidence or "not reported",
and Accept and Decline per cell. `build_compare` is the read
(`COMPARE_READ`): every profile with whether it may run the task and why
not (a cloud profile shows its locality and the authorization that covers
the run, or is greyed out with the reason), the open event candidates a
`suggest` comparison can target, and one run's table. A `CompareRequest`
is one `COMPARE_ACTION` job through the same `cli.run_compare_command`
the console uses, so the page and the console disagree about nothing.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from photoflow.catalog import SUGGESTION_KIND_EVENT, SUGGESTION_SUGGESTED, Catalog, ComparisonResultRow, ComparisonRow
from photoflow.compare import (
    COMPARE_TASKS,
    TASK_PAYLOAD,
    TargetLabel,
    confidence_text,
    outcome_text,
    target_labels,
    time_text,
    usage_text,
)
from photoflow.providers import CLOUD, TASK_CAPABILITY, AiConfig, CredentialStore, profile_locality
from photoflow.suggest import describe

__all__ = [
    "TASK_CHOICES",
    "CompareRequest",
    "CompareView",
    "EventChoice",
    "ProfileChoice",
    "build_compare",
    "cell_text",
    "profile_choices",
    "summary_line",
    "table_cells",
]

#: The task picker's choices: `(label, task)`.
TASK_CHOICES = (("Caption photos", "caption"), ("Name event candidates", "suggest"))


@dataclass(frozen=True)
class CompareRequest:
    """One `photoflow compare` action for the worker: `run`, `accept`, `decline` or `forget` (and `show` for a read)."""

    action: str
    task: str | None = None
    profiles: tuple[str, ...] = ()
    ids: tuple[int, ...] = ()
    run_id: int | None = None
    max_tokens: int | None = None
    logprobs: bool = True

    @property
    def label(self) -> str:
        if self.action == "run":
            return f"compare {self.task} with {', '.join(self.profiles)} over {len(self.ids)} target(s)"
        if self.action in ("accept", "decline"):
            return f"compare {self.action} {', '.join(str(i) for i in self.ids)}"
        if self.action == "show" and self.run_id is not None:
            return f"compare show {self.run_id}"
        return f"compare {self.action}"


@dataclass(frozen=True)
class ProfileChoice:
    """One saved profile as the picker shows it for one task: eligible, or greyed out with the reason."""

    name: str
    model: str
    provider_type: str
    locality: str
    eligible: bool
    #: Why it is greyed out; empty when eligible.
    reason: str = ""
    #: For a cloud profile: the authorization that covers this task's payload kind, as words. Empty for a local one.
    authorization: str = ""
    has_key: bool = False

    @property
    def text(self) -> str:
        head = f"{self.name} ({self.model}, {self.locality})"
        if not self.eligible:
            return f"{head}: {self.reason}"
        if self.authorization:
            return f"{head}: {self.authorization}"
        return f"{head}: nothing leaves this machine"


@dataclass(frozen=True)
class EventChoice:
    id: int
    text: str


@dataclass(frozen=True)
class CompareView:
    """What one read gave the page."""

    enabled: bool
    profiles: dict[str, tuple[ProfileChoice, ...]] = field(default_factory=dict)
    events: tuple[EventChoice, ...] = ()
    runs: tuple[ComparisonRow, ...] = ()
    run: ComparisonRow | None = None
    results: tuple[ComparisonResultRow, ...] = ()
    labels: dict[int, TargetLabel] = field(default_factory=dict)

    def eligible(self, task: str) -> tuple[str, ...]:
        return tuple(choice.name for choice in self.profiles.get(task, ()) if choice.eligible)


def profile_choices(task: str, *, catalog: Catalog, ai: AiConfig, credentials: CredentialStore | None = None) -> list[ProfileChoice]:
    """Every saved profile for one task: may it run, and under what, or why not. Nothing is contacted."""
    capability = TASK_CAPABILITY[task]
    payload_kind = TASK_PAYLOAD[task]
    out: list[ProfileChoice] = []
    for profile in catalog.ai_profiles():
        locality = profile_locality(profile)
        has_key = False
        if credentials is not None:
            try:
                has_key = bool(credentials.get(profile.name))
            except Exception:  # noqa: BLE001 - a damaged store is "no key"
                has_key = False
        common = dict(name=profile.name, model=profile.model, provider_type=profile.type, locality=locality, has_key=has_key)
        if not ai.enabled:
            out.append(ProfileChoice(**common, eligible=False, reason="AI is off ([ai] enabled = false)"))
        elif capability not in profile.capabilities:
            out.append(ProfileChoice(**common, eligible=False, reason=f"does not declare the {capability} capability the {task} task needs"))
        elif locality == CLOUD:
            row = catalog.active_ai_authorization(profile.id, payload_kind)
            if row is None:
                out.append(
                    ProfileChoice(
                        **common, eligible=False,
                        reason=f"cloud, with no authorization to receive {payload_kind}; authorize it in Settings, Advanced first",
                    )
                )
            else:
                out.append(ProfileChoice(**common, eligible=True, authorization=f"cloud; authorized by you on {row.granted_at[:16].replace('T', ' ')} to receive {payload_kind}"))
        else:
            out.append(ProfileChoice(**common, eligible=True))
    return out


def build_compare(config, catalog: Catalog, *, credentials: CredentialStore | None = None, run_id: int | None = None) -> CompareView:
    """The read behind `COMPARE_READ`: from the catalog alone, no provider contacted."""
    ai = getattr(config, "ai", None) or AiConfig()
    profiles = {task: tuple(profile_choices(task, catalog=catalog, ai=ai, credentials=credentials)) for task in COMPARE_TASKS}
    events = tuple(
        EventChoice(row.id, describe(row)) for row in catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT, state=SUGGESTION_SUGGESTED, limit=14)
    )
    runs = tuple(catalog.comparisons(limit=20))
    run = catalog.comparison(run_id) if run_id is not None else (runs[0] if runs else None)
    results = tuple(catalog.comparison_results(run.id)) if run is not None else ()
    labels = target_labels(catalog, run) if run is not None else {}
    return CompareView(enabled=bool(ai.enabled), profiles=profiles, events=events, runs=runs, run=run, results=results, labels=labels)


def table_cells(view: CompareView) -> list[tuple[TargetLabel, list[ComparisonResultRow | None]]]:
    """One row per target of the shown run, one cell per profile in the run's order (None when the run has no such cell)."""
    run = view.run
    if run is None:
        return []
    by_target: dict[int, dict[str, ComparisonResultRow]] = {}
    for row in view.results:
        by_target.setdefault(row.target_id, {})[row.profile] = row
    out: list[tuple[TargetLabel, list[ComparisonResultRow | None]]] = []
    for target_id in run.targets:
        label = view.labels.get(target_id) or TargetLabel(row_kind(run), target_id, "")
        cells = by_target.get(target_id, {})
        out.append((label, [cells.get(profile) for profile in run.profiles]))
    return out


def row_kind(run: ComparisonRow) -> str:
    from photoflow.compare import TASK_TARGET

    return TASK_TARGET.get(run.task, "file")


def cell_text(row: ComparisonResultRow | None) -> str:
    """What one cell shows: the output, then the time, usage, confidence and state on their own lines."""
    if row is None:
        return "(no result)"
    if not row.answered:
        return outcome_text(row)
    return "\n".join(
        [row.output or "(empty answer)", f"{time_text(row)}; {usage_text(row)}", f"confidence: {confidence_text(row)}", row.state]
    )


def summary_line(view: CompareView) -> str:
    if not view.enabled:
        return "AI is off ([ai] enabled = false): nothing can be compared. Turn it on in the config to use this page."
    run = view.run
    if run is None:
        return "No comparisons yet. Pick a task, two or more profiles and the targets, then Run. Every result is a suggestion until you accept it."
    answered = sum(1 for r in view.results if r.answered)
    refused = sum(1 for r in view.results if r.outcome == "refused")
    failed = sum(1 for r in view.results if r.outcome == "failed")
    bits = [f"{answered} answered"]
    if refused:
        bits.append(f"{refused} refused by the gate")
    if failed:
        bits.append(f"{failed} failed")
    return (
        f"Run {run.id}: {run.task} over {len(run.targets)} target(s) with {', '.join(run.profiles)} on "
        f"{run.created_at[:16].replace('T', ' ')}; {', '.join(bits)}. Every result is a suggestion until you accept it."
    )
