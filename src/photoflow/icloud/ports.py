'The two ports the adapter talks to, as structural protocols.'

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from typing import Any, Protocol, runtime_checkable

from photoflow.icloud.diagnostics import FetchDiagnostics

__all__ = ["AssetSource", "AuditSink", "HashIndex", "NullAuditSink", "RecordedCopy"]


class RecordedCopy(Protocol):
    """One physical file the index knows about, with its source identity."""

    @property
    def account(self) -> str: ...

    @property
    def asset_id(self) -> str: ...

    @property
    def role(self) -> str: ...

    @property
    def path(self) -> str: ...

    @property
    def sha256(self) -> str: ...


@runtime_checkable
class AssetSource(Protocol):
    """The provider surface consumed by the iCloud adapter."""

    def iter_records(self) -> Iterator[tuple[Mapping[str, Any], Mapping[str, Any]]]: ...

    def fetch(self, url: str) -> Iterator[bytes]: ...

    def last_fetch_diagnostics(self) -> FetchDiagnostics | None: ...


@runtime_checkable
class AuditSink(Protocol):
    """Where per-asset and per-run observations go.

    One method on purpose. `event` is a dotted name from a closed set the
    adapter owns (`run.started`, `asset.observed`, `asset.downloaded`, ...)
    and `fields` is a flat JSON-serializable mapping. Anything richer is the
    sink's business, not the adapter's.

    The adapter never passes a credential, token, or signed URL through this
    interface. See `AssetObservation.audit_fields`, which is the allowlist.
    """

    def emit(self, event: str, fields: Mapping[str, object]) -> None: ...


@runtime_checkable
class HashIndex(Protocol):
    """The catalog of physical files, keyed by source asset and by hash.

    `hash_for_path` is what makes the skip decision **hash-grade rather than
    path-grade**. A file sitting at the destination path with no verified hash
    on record is a collision, not a skip: photoflow neither trusts it nor
    overwrites it.

    `copies_of` is what makes the duplicate decision **per source asset**
    (steering spec 3.2 and 3.3). The same bytes already recorded for this
    very source asset mean the asset is already staged; the same bytes
    recorded for a different source asset mean a preserved duplicate copy,
    never a discard.

    `copy_for_path` is what makes the occupied-destination decision per
    source asset as well. A recorded file at the destination counts as
    "already staged" only when the row that owns it belongs to the asset
    being staged; another asset's file at that path is a name collision,
    and the adapter stages this asset somewhere else rather than skipping it.
    """

    def has_hash(self, sha256: str) -> bool: ...

    def hash_for_path(self, path: str) -> str | None: ...

    def copy_for_path(self, path: str) -> RecordedCopy | None: ...

    def copies_of(self, sha256: str) -> Sequence[RecordedCopy]: ...

    def record(
        self,
        *,
        sha256: str,
        path: str,
        account: str,
        asset_id: str,
        byte_size: int,
        role: str = "original",
        version: str | None = None,
    ) -> None: ...


class NullAuditSink:
    """Drops every observation. Test scaffolding and nothing else.

    Deliberately not reachable from the CLI: a Phase 1a run whose audit trail
    went nowhere would satisfy "when a picture is reported missing, the system
    can find it" only by accident. `photoflow.cli` refuses to start rather
    than falling back to this.
    """

    def emit(self, event: str, fields: Mapping[str, object]) -> None:
        return None
