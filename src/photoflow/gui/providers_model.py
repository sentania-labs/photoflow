"""The AI page's view model: requests to the worker and the index line. No Qt.

Roadmap slice 17. Each action on the AI features page (Settings, Advanced) is one `AI_ACTION` job over
an `AiRequest` built here, so the page and the console run the same
`cli.run_ai_command` and disagree about nothing.

A key is the one thing a request may carry that must never be shown. It
rides in `AiRequest.secret` from the dialog to the worker, where
`run_ai_command` reads it as if from stdin and hands it to the credential
store. `AiRequest.label` (what the status bar and the activity log show)
never includes it, and the dataclass's `repr` hides it, so a job logged
by its fields leaks nothing.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from photoflow.providers import AiStatus

__all__ = ["AiRequest", "index_line"]


@dataclass(frozen=True)
class AiRequest:
    """One `photoflow ai` action for the worker. `secret` is hidden from `repr` and from `label`."""

    action: str
    name: str
    provider_type: str | None = None
    model: str | None = None
    base_url: str | None = None
    capabilities: str | None = None
    cloud: bool = False
    kind: str | None = None
    secret: str | None = field(default=None, repr=False, compare=False)
    routes: tuple[tuple[str, str], ...] = ()
    enabled: bool | None = None
    connection: object | None = field(default=None, repr=False, compare=False)
    connection_id: int | None = None
    permissions: frozenset[str] = frozenset()
    permission_changes: tuple[tuple[str, bool], ...] = ()
    model_edits: tuple[tuple[int, str, dict[str, str], bool], ...] = ()

    @property
    def label(self) -> str:
        if self.action == "settings":
            return "Save AI settings"
        if self.action in ("add-connection", "permissions", "edit-models"):
            return "Save AI connection"
        if self.action == "check-connection":
            return "Check AI connection"
        if self.action == "add":
            return f"ai add {self.name} ({self.provider_type}, {self.model})"
        if self.action in ("authorize", "revoke"):
            return f"ai {self.action} {self.name} --kind {self.kind}"
        return f"ai {self.action} {self.name}"


def index_line(status: AiStatus) -> str:
    """Slice 19: which profile serves caption and embed, and how much of the semantic index exists."""
    by_task = {choice.task: choice for choice in status.choices}
    parts = []
    for task in ("caption", "embed"):
        choice = by_task.get(task)
        if choice is None or choice.profile is None:
            parts.append(f"{task}: no profile")
        else:
            parts.append(f"{task}: {choice.profile.name} ({choice.profile.model}, {choice.locality})")
    counts = status.index
    if counts is None:
        return "Semantic index: " + "; ".join(parts) + "."
    return (
        f"Semantic index: {counts.captioned} of {counts.files} file(s) captioned, {counts.embedded} embedded; "
        + "; ".join(parts) + "."
    )
