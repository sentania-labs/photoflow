"""Closed-vocabulary diagnostics from the provider fetch seam."""

from __future__ import annotations

from dataclasses import dataclass

from photoflow.icloud.reasons import ContentClass

__all__ = ["FetchDiagnostics"]


@dataclass(frozen=True)
class FetchDiagnostics:
    """Safe facts captured by the control flow of one fetch attempt."""

    stale_rscd_401_cleared: bool
    rscd_present_after_request: bool | None = None
    http_status: int | None = None
    content_class: ContentClass | None = None

    def audit_fields(self) -> dict[str, object]:
        """Closed-vocabulary audit fields. Omits any field that is None."""
        fields: dict[str, object] = {
            "stale_rscd_401_cleared": self.stale_rscd_401_cleared,
        }
        if self.rscd_present_after_request is not None:
            fields["rscd_present_after_request"] = self.rscd_present_after_request
        if self.http_status is not None:
            fields["http_status"] = self.http_status
        if self.content_class is not None:
            fields["content_class"] = str(self.content_class)
        return fields
