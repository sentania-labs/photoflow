"""AI provider profiles, credentials, validation and the authorization gate. No Qt.

Roadmap slice 17, the first of Milestone 4 (steering spec sections 7.2 and
7.4). Before any AI feature exists, PhotoFlow needs the plumbing and the
fence, and this module is both:

* **Profiles.** A saved provider profile is a name, a `type` (`openai`,
  `anthropic` or `openai_compatible`, the last covering a local vLLM or
  Ollama; since slice 18 also `local_onnx`, the
  face models that run inside this process through `onnxruntime` and have
  no address at all), a model, a base URL and the
  capabilities it is declared to have (`text`, `vision`, `embeddings`,
  `face`). Profiles live in the catalog (`ai_profiles`, schema v14) so the
  window's AI features page (Settings, Advanced) can add one; the config holds only `[ai]
  enabled` and the preferred profile name per task.
* **Locality.** Every profile is `local` or `cloud`, decided from its base
  URL by `locality_for`: `localhost`, the loopback, the private IPv4 and
  IPv6 ranges and link-local addresses are local; everything else is cloud. The owner
  may mark a profile cloud whatever its address says (`cloud_override`),
  never the reverse: a wrong "local" would let bytes leave the machine
  without a word, a wrong "cloud" only costs a dialog.
* **Credentials.** An API key goes to the OS keyring (Windows Credential
  Manager through the `keyring` package, service `photoflow-ai`, one entry
  per profile name). When no real keyring is available (`keyring` resolves
  to its fail backend or to a plaintext file backend), the key goes to an
  encrypted file under the user's local application data, and every status
  surface says so plainly. No key is ever written to the config, the
  catalog, the audit log, the console or a report: `ProviderProfile` has
  no field for one, `validate` takes the key as an argument and uses it
  only in a request header, and every message is scrubbed of the key
  before it is stored or shown.
* **Validation.** `validate` checks connectivity and the declared
  capabilities with the smallest possible requests: the model listing, a
  one-token text completion of the word "ping", and (when declared) an
  embedding of that word. It never sends an image: `vision` and `face`
  are recorded as `declared`, not checked. The result is recorded in the
  catalog with provider, model and the version the server reported.
* **The gate.** `authorize(profile, task, payload_kind, ...)` is the one
  function every future AI call must go through before anything leaves
  the process. A local profile passes, with an audit line. A cloud profile
  passes only when the owner recorded an authorization for that profile
  and that payload kind (`metadata`, `thumbnail`, `crop`, `full_image`)
  through `photoflow ai authorize PROFILE --kind KIND` or the AI features
  connection dialog, after reading exactly what would be transmitted
  (`authorization_wording`). Without one the call is refused, audited and
  never retried: a `GateDecision` with `allowed=False` is final until the
  owner records an authorization. With `[ai] enabled = false`, the
  default, the gate refuses everything; only validation of a local
  profile still runs, so the owner can set a local endpoint up before
  turning AI on.
* **Preferred provider per task** (`caption`, `embed`, `search`; `faces`
  is not routable, it always uses the local face models):
  `[ai.tasks]` names a profile; without one, `choose_profile`
  takes the first local profile with the task's capability, then a cloud
  profile that holds at least one active authorization, and never a cloud
  profile without one.

No AI task runs in this slice; what runs is the plumbing, proven against a
fake OpenAI-compatible server and a fake keyring in the tests.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets as _secrets
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from typing import Any, Protocol, TextIO

from photoflow.catalog import (
    AI_PAYLOAD_KINDS,
    AiAuthorizationRow,
    AiIndexCounts,
    AiProfileRow,
    AiValidationRow,
    Catalog,
    CatalogConflict,
)
from photoflow.icloud.ports import AuditSink

__all__ = [
    "CAPABILITIES",
    "CLOUD",
    "LOCAL",
    "LOCAL_NETWORKS",
    "LOCAL_ONNX",
    "PAYLOAD_KINDS",
    "PROVIDER_TYPES",
    "TASKS",
    "TASK_CAPABILITY",
    "AiConfig",
    "AiStatus",
    "CredentialStore",
    "EncryptedFileStore",
    "GateDecision",
    "KeyringStore",
    "NoCredentialStore",
    "ProfileChoice",
    "ProfileSpec",
    "ProfileStatus",
    "ProviderError",
    "ValidationResult",
    "add_profile",
    "ai_summary_line",
    "authorization_wording",
    "authorize",
    "build_ai_status",
    "choose_profile",
    "credential_store",
    "default_base_url",
    "format_ai_status",
    "format_authorizations",
    "gate_still_open",
    "grant_authorization",
    "keyring_backend_is_real",
    "default_fallback_path",
    "locality_for",
    "profile_locality",
    "remove_profile",
    "revoke_authorization",
    "scrub",
    "validate",
]

#: Slice 18: a profile of this type is the local face detector and embedder
#: (`photoflow.faces`), run in this process by `onnxruntime`. It has no
#: address, sends nothing anywhere and is local by construction.
LOCAL_ONNX = "local_onnx"
PROVIDER_TYPES = ("openai", "anthropic", "openai_compatible", LOCAL_ONNX)
CAPABILITIES = ("text", "vision", "embeddings", "face")
PAYLOAD_KINDS = AI_PAYLOAD_KINDS
#: Slice 20 adds `suggest`: event names, tags and albums from a text model,
#: given dates, counts, location words, captions and approved people names.
TASKS = ("caption", "embed", "faces", "search", "suggest")
#: The capability a task needs of its provider.
TASK_CAPABILITY = {"caption": "vision", "embed": "embeddings", "faces": "face", "search": "text", "suggest": "text"}

LOCAL = "local"
CLOUD = "cloud"

#: The address ranges that are local, and no others. See `locality_for`.
LOCAL_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in ("127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "fe80::/10", "fc00::/7")
)

#: The keyring service every profile's key is filed under; the username is the profile name.
KEYRING_SERVICE = "photoflow-ai"
#: The word every validation request carries. Never an image, never a file name.
PING = "ping"
#: How long a validation request may take before it is a failure.
DEFAULT_TIMEOUT = 15.0

_DEFAULT_BASE_URLS = {
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com",
}
_ANTHROPIC_VERSION = "2023-06-01"


class ProviderError(Exception):
    """A request that changes nothing: a bad profile, a name taken, a missing key, a refused action."""


# ----------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class AiConfig:
    """`[ai]`: off by default, and the preferred profile name per task (`[ai.tasks]`).

    `enabled` false is the documented default; every AI call is refused
    by the gate until the owner turns it on. `preferred` maps a task in
    `TASKS` to a profile name; a task not named falls back by
    `choose_profile`'s rule. The config never holds a credential.
    """

    enabled: bool = False
    preferred: Mapping[str, str] = field(default_factory=dict)


def effective_ai_config(ai: AiConfig, catalog: Catalog) -> AiConfig:
    """Overlay choices made in the app while retaining older config preferences."""
    enabled = catalog.ai_enabled_override()
    return AiConfig(enabled=ai.enabled if enabled is None else enabled, preferred={**ai.preferred, **catalog.ai_preferences()})


def saved_ai_config(ai: AiConfig, catalog_path: Path) -> AiConfig:
    """Read app-saved choices without creating or migrating the catalog.

    The saved choices are an optional overlay: a missing catalog leaves the
    file's `[ai]` values in force. A catalog that exists but cannot be read
    may hold the off switch, so AI is treated as off rather than trusting
    the file.
    """
    if not catalog_path.exists():
        return ai
    try:
        with contextlib.closing(sqlite3.connect(catalog_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"ai_preferences", "ai_settings"} <= tables:
                return ai
            preferences = dict(db.execute("SELECT task, profile_name FROM ai_preferences"))
            row = db.execute("SELECT value FROM ai_settings WHERE key='enabled'").fetchone()
    except (OSError, sqlite3.Error) as error:
        logging.getLogger(__name__).warning("AI is off: the saved AI settings in %s could not be read (%s)", catalog_path, error)
        return AiConfig(enabled=False, preferred=ai.preferred)
    return AiConfig(enabled=ai.enabled if row is None else row[0] == "1", preferred={**ai.preferred, **preferences})


# ----------------------------------------------------------------------
# Locality
# ----------------------------------------------------------------------


def default_base_url(provider_type: str) -> str:
    """The public endpoint for `openai` and `anthropic`; an `openai_compatible` profile must name its own."""
    return _DEFAULT_BASE_URLS.get(provider_type, "")


def locality_for(base_url: str, *, cloud_override: bool = False) -> str:
    """`local` or `cloud` from the address alone, the owner's override allowed one way only.

    Local: `localhost` and any `*.localhost`, an address in exactly these
    ranges (`LOCAL_NETWORKS`: the loopbacks, 10/8, 172.16/12, 192.168/16,
    the link-local 169.254/16 and fe80::/10, the unique-local fc00::/7).
    Everything else is cloud: a public
    address, a host under the public `.int` top-level domain, a
    single-label host name other than localhost (which cannot be told from
    a typo), and an unparseable URL. The ranges are listed here rather
    than taken from `ipaddress.is_private`, which also calls 6to4, Teredo,
    NAT64 and the documentation ranges private and has changed between
    Python patch releases: the fence fails closed and answers the same on
    the dev box and in the frozen exe.
    """
    if cloud_override:
        return CLOUD
    try:
        parts = urllib.parse.urlsplit(base_url.strip())
        host = (parts.hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return CLOUD
    if not host:
        return CLOUD
    if host == "localhost" or host.endswith(".localhost"):
        return LOCAL
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None:
        return LOCAL if any(address in network for network in LOCAL_NETWORKS) else CLOUD
    return CLOUD


def profile_locality(profile: AiProfileRow) -> str:
    """`local` or `cloud` for a saved profile. A `local_onnx` profile is local by construction: it has no address."""
    if profile.type == LOCAL_ONNX:
        return LOCAL
    return locality_for(profile.base_url, cloud_override=profile.cloud_override)


# ----------------------------------------------------------------------
# Profiles
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class ProfileSpec:
    """What the owner gives to add a profile. No key here: that goes to the credential store."""

    name: str
    type: str
    model: str
    base_url: str = ""
    capabilities: tuple[str, ...] = ()
    cloud_override: bool = False

    def normalized(self) -> ProfileSpec:
        """The spec with defaults filled and the words checked, or a `ProviderError` with the reason."""
        name = self.name.strip()
        if not name or any(ch.isspace() for ch in name) or len(name) > 64:
            raise ProviderError("a profile name is one word of up to 64 characters, no spaces")
        if self.type not in PROVIDER_TYPES:
            raise ProviderError(f"{self.type!r} is not a provider type; use one of {', '.join(PROVIDER_TYPES)}")
        model = self.model.strip()
        if not model:
            raise ProviderError("a profile needs a model identifier")
        unknown = [c for c in self.capabilities if c not in CAPABILITIES]
        if unknown:
            raise ProviderError(f"unknown capabilit{'y' if len(unknown) == 1 else 'ies'} {', '.join(unknown)}; use {', '.join(CAPABILITIES)}")
        capabilities = tuple(c for c in CAPABILITIES if c in self.capabilities)
        if self.type == LOCAL_ONNX:
            # No address: the models run in this process. The owner cannot
            # mark it cloud because nothing it does can leave the machine.
            if self.base_url.strip():
                raise ProviderError("a local_onnx profile has no endpoint; it runs the face models on this machine")
            if self.cloud_override:
                raise ProviderError("a local_onnx profile runs on this machine and cannot be marked cloud")
            if "face" not in capabilities:
                capabilities = tuple(c for c in CAPABILITIES if c in (*capabilities, "face"))
            return ProfileSpec(name, self.type, model, "", capabilities, False)
        base_url = self.base_url.strip() or default_base_url(self.type)
        if not base_url:
            raise ProviderError("an openai_compatible profile needs a base URL (for example http://localhost:8000/v1)")
        parts = urllib.parse.urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ProviderError("The address must be an http or https URL with a host")
        if parts.username is not None or parts.password is not None:
            raise ProviderError("Enter the key separately, not in the address")
        return ProfileSpec(name, self.type, model, base_url.rstrip("/"), capabilities, bool(self.cloud_override))


def add_profile(spec: ProfileSpec, *, catalog: Catalog, sink: AuditSink, stream: TextIO | None = None) -> AiProfileRow:
    """Save one profile and audit it. Takes no key; `CredentialStore.set` does."""
    clean = spec.normalized()
    try:
        row = catalog.add_ai_profile(
            name=clean.name,
            type=clean.type,
            model=clean.model,
            base_url=clean.base_url,
            capabilities=clean.capabilities,
            cloud_override=clean.cloud_override,
        )
    except CatalogConflict as exc:
        raise ProviderError(str(exc)) from exc
    locality = profile_locality(row)
    sink.emit(
        "ai.profile.added",
        {
            "profile": row.name,
            "type": row.type,
            "model": row.model,
            "base_url": row.base_url,
            "capabilities": list(row.capabilities),
            "locality": locality,
            "cloud_override": row.cloud_override,
        },
    )
    if stream is not None:
        print(f"ai: added profile {row.name} ({row.type}, {row.model}, {row.base_url}, {locality})", file=stream)
    return row


def remove_profile(name: str, *, catalog: Catalog, credentials: CredentialStore, sink: AuditSink, stream: TextIO | None = None) -> None:
    """Delete one profile, its validations and its stored key; its authorizations stay, revoked."""
    row = catalog.ai_profile_by_name(name)
    if row is None:
        raise ProviderError(f"no AI profile named {name!r}")
    catalog.remove_ai_profile(row.id)
    had_key = credentials.delete(row.name)
    sink.emit("ai.profile.removed", {"profile": row.name, "type": row.type, "credential_removed": had_key})
    if stream is not None:
        print(f"ai: removed profile {row.name}" + (" and its stored key" if had_key else ""), file=stream)


# ----------------------------------------------------------------------
# Credentials
# ----------------------------------------------------------------------


class CredentialStore(Protocol):
    """Where a profile's API key lives. Never the config, never the catalog."""

    def get(self, profile: str) -> str | None: ...

    def set(self, profile: str, secret: str) -> None: ...

    def delete(self, profile: str) -> bool: ...

    def describe(self) -> str:
        """One line for status: which store this is, and plainly when it is the fallback."""
        ...

    @property
    def fallback(self) -> bool: ...


class KeyringStore:
    """The OS keyring through the `keyring` package: Windows Credential Manager on the target machine."""

    def __init__(self, backend: Any) -> None:
        self._backend = backend

    @property
    def fallback(self) -> bool:
        return False

    def describe(self) -> str:
        return f"OS keyring ({type(self._backend).__name__})"

    def get(self, profile: str) -> str | None:
        value = self._backend.get_password(KEYRING_SERVICE, profile)
        return value if value else None

    def set(self, profile: str, secret: str) -> None:
        clean = secret.strip()
        if not clean:
            raise ProviderError("an empty key was given; nothing stored")
        self._backend.set_password(KEYRING_SERVICE, profile, clean)

    def delete(self, profile: str) -> bool:
        if self._backend.get_password(KEYRING_SERVICE, profile) is None:
            return False
        try:
            self._backend.delete_password(KEYRING_SERVICE, profile)
        except Exception:  # noqa: BLE001 - the keyring package's own error family
            return False
        return True


class EncryptedFileStore:
    """The fallback when no real keyring is available: an encrypted file with its key in a second file.

    The data file holds a JSON map of profile name to key, encrypted with a
    keystream drawn from HMAC-SHA256 over a random nonce and a counter and
    authenticated by a second HMAC (encrypt-then-MAC), both keyed from a
    32-byte random master key kept in `key_path`, written with owner-only
    permissions where the platform honours them. The plaintext of a key is
    never on disk; a test asserts the data file does not contain it. This
    is weaker than the OS keyring (whoever can read both files can read
    the keys), which is why every status surface says which store is in
    use.
    """

    MAGIC = b"PFCRED1"

    def __init__(self, path: Path, key_path: Path | None = None) -> None:
        self.path = Path(path)
        self.key_path = Path(key_path) if key_path is not None else self.path.with_suffix(".key")

    @property
    def fallback(self) -> bool:
        return True

    def describe(self) -> str:
        return f"encrypted file ({self.path}); the OS keyring is unavailable on this machine"

    def get(self, profile: str) -> str | None:
        value = self._load().get(profile)
        return value if value else None

    def set(self, profile: str, secret: str) -> None:
        clean = secret.strip()
        if not clean:
            raise ProviderError("an empty key was given; nothing stored")
        data = self._load()
        data[profile] = clean
        self._save(data)

    def delete(self, profile: str) -> bool:
        data = self._load()
        if profile not in data:
            return False
        del data[profile]
        self._save(data)
        return True

    # -- the file ---------------------------------------------------------

    def _master(self, create: bool) -> bytes | None:
        if self.key_path.exists():
            key = self.key_path.read_bytes()
            if len(key) != 32:
                raise ProviderError(f"the credential key file {self.key_path} is damaged")
            return key
        if not create:
            return None
        key = _secrets.token_bytes(32)
        self.key_path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        handle = os.open(self.key_path, flags, 0o600)
        with os.fdopen(handle, "wb") as fh:
            fh.write(key)
        return key

    def _load(self) -> dict[str, str]:
        if not self.path.exists():
            return {}
        master = self._master(create=False)
        if master is None:
            raise ProviderError(f"the credential file {self.path} has no key file beside it ({self.key_path})")
        blob = self.path.read_bytes()
        if not blob.startswith(self.MAGIC) or len(blob) < len(self.MAGIC) + 16 + 32:
            raise ProviderError(f"the credential file {self.path} is damaged")
        body = blob[len(self.MAGIC):]
        nonce, ciphertext, tag = body[:16], body[16:-32], body[-32:]
        enc_key, mac_key = _derive(master)
        expected = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected):
            raise ProviderError(f"the credential file {self.path} failed its integrity check")
        plain = _xor_stream(enc_key, nonce, ciphertext)
        try:
            data = json.loads(plain.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ProviderError(f"the credential file {self.path} is damaged") from exc
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}

    def _save(self, data: Mapping[str, str]) -> None:
        master = self._master(create=True)
        assert master is not None
        enc_key, mac_key = _derive(master)
        nonce = _secrets.token_bytes(16)
        plain = json.dumps(dict(data), sort_keys=True).encode("utf-8")
        ciphertext = _xor_stream(enc_key, nonce, plain)
        tag = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        partial = self.path.with_name(self.path.name + ".partial")
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        handle = os.open(partial, flags, 0o600)
        with os.fdopen(handle, "wb") as fh:
            fh.write(self.MAGIC + nonce + ciphertext + tag)
        os.replace(partial, self.path)


class NoCredentialStore:
    """A store that is not consulted: for a surface (the Dashboard line) that needs no key and must not open the keyring."""

    @property
    def fallback(self) -> bool:
        return False

    def describe(self) -> str:
        return "not consulted"

    def get(self, profile: str) -> str | None:
        return None

    def set(self, profile: str, secret: str) -> None:
        raise ProviderError("this surface does not store keys; use photoflow ai set-key or Settings > AI")

    def delete(self, profile: str) -> bool:
        return False


def _derive(master: bytes) -> tuple[bytes, bytes]:
    return (
        hmac.new(master, b"photoflow-credentials-enc", hashlib.sha256).digest(),
        hmac.new(master, b"photoflow-credentials-mac", hashlib.sha256).digest(),
    )


def _xor_stream(key: bytes, nonce: bytes, data: bytes) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < len(data):
        block = hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    return bytes(a ^ b for a, b in zip(data, out[: len(data)], strict=True))


def keyring_backend_is_real(backend: Any) -> bool:
    """A backend worth trusting with a key: a priority of at least 1 and not the fail or a plaintext backend."""
    if backend is None:
        return False
    module = type(backend).__module__ or ""
    if module.startswith("keyring.backends.fail") or module.startswith("keyrings.alt"):
        return False
    try:
        priority = float(getattr(backend, "priority", 0))
    except (TypeError, ValueError):
        return False
    return priority >= 1


def default_fallback_path() -> Path:
    from photoflow.runtime import local_app_data_root

    return local_app_data_root() / "photoflow" / "ai-credentials.enc"


def credential_store(*, backend: Any | None = None, fallback_path: Path | None = None) -> CredentialStore:
    """The store for this machine: the OS keyring when it is real, else the encrypted file.

    `backend` lets a test (or a caller that already resolved one) supply
    the keyring backend; by default `keyring.get_keyring()` is asked. A
    `keyring` package that cannot even be imported is the fallback too.
    """
    if backend is None:
        try:
            import keyring

            backend = keyring.get_keyring()
        except Exception:  # noqa: BLE001 - no keyring at all is the fallback case
            backend = None
    if keyring_backend_is_real(backend):
        return KeyringStore(backend)
    return EncryptedFileStore(fallback_path or default_fallback_path())


def scrub(text: str, secret: str | None) -> str:
    """`text` with every occurrence of the key replaced, so no message can carry it anywhere."""
    if not secret:
        return text
    return text.replace(secret, "<redacted>")


# ----------------------------------------------------------------------
# Validation
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class ValidationResult:
    """What one validation found. `capabilities` maps each declared one to `ok`, `missing`, `failed` or `declared`."""

    profile: str
    ok: bool
    provider_type: str
    model: str
    version: str
    capabilities: dict[str, str]
    message: str
    checked: bool = True

    def summary_line(self) -> str:
        caps = ", ".join(f"{k}: {v}" for k, v in self.capabilities.items()) or "no capabilities declared"
        state = "ok" if self.ok else "failed"
        return f"ai: validate {self.profile}: {state} ({self.provider_type}, {self.model}, version {self.version}); {caps}; {self.message}"


Opener = Callable[[urllib.request.Request, float], tuple[int, Mapping[str, str], bytes]]


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Validation never follows a redirect: the destination could be another host, and the key travels in the header."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, D401 - urllib's signature
        return None


_opener = urllib.request.build_opener(_NoRedirects, urllib.request.ProxyHandler({}))


def _default_opener(request: urllib.request.Request, timeout: float) -> tuple[int, Mapping[str, str], bytes]:
    with _opener.open(request, timeout=timeout) as response:  # noqa: S310 - the owner's own endpoint, no redirects
        return int(response.status), dict(response.headers.items()), response.read()


class _Http:
    """The few requests validation makes, with the key only ever in a header."""

    def __init__(self, profile: AiProfileRow, secret: str | None, opener: Opener, timeout: float) -> None:
        self.profile = profile
        self.secret = secret
        self.opener = opener
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json", "User-Agent": "photoflow"}
        if self.profile.type == "anthropic":
            if self.secret:
                headers["x-api-key"] = self.secret
            headers["anthropic-version"] = _ANTHROPIC_VERSION
        elif self.secret:
            headers["Authorization"] = f"Bearer {self.secret}"
        return headers

    def call(self, method: str, url: str, body: Mapping[str, Any] | None = None) -> tuple[int, Mapping[str, str], Any]:
        """Status, headers and the parsed JSON body (or the raw text). An HTTP error is its status, not an exception."""
        if _origin(url) != _origin(self.profile.base_url):
            raise ValueError(f"refused: {url} is not at the profile's origin {_origin(self.profile.base_url)}")
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = self._headers()
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            status, response_headers, raw = self.opener(request, self.timeout)
        except urllib.error.HTTPError as exc:
            raw = exc.read() if hasattr(exc, "read") else b""
            status, response_headers = int(exc.code), dict(exc.headers.items()) if exc.headers else {}
        parsed: Any
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else None
        except (UnicodeDecodeError, ValueError):
            parsed = raw.decode("utf-8", "replace")
        return status, {k.lower(): v for k, v in response_headers.items()}, parsed


def _origin(base_url: str) -> str:
    parts = urllib.parse.urlsplit(base_url)
    return f"{parts.scheme}://{parts.netloc}"


def _error_text(parsed: Any) -> str:
    if isinstance(parsed, dict):
        error = parsed.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error.get("type") or error)
        if error:
            return str(error)
        if "message" in parsed:
            return str(parsed["message"])
    return str(parsed) if parsed else ""


@dataclass(frozen=True)
class ModelListing:
    """The result of checking an endpoint, before any model is saved."""

    state: str
    models: tuple[str, ...] = ()
    version: str = ""
    reported: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


def list_connection_models(
    provider_type: str,
    base_url: str,
    secret: str | None,
    *,
    opener: Opener = _default_opener,
    timeout: float = DEFAULT_TIMEOUT,
) -> ModelListing:
    """Check a connection without sending images or performing model probes.

    The existing HTTP transport refuses redirects and strips proxies, so a
    key cannot follow a redirect to another origin. Error bodies are not
    returned to the interface because they can contain the supplied key.
    """
    spec = ProfileSpec("connection", provider_type, "listing", base_url, ()).normalized()
    http = _Http(spec, secret, opener, timeout)
    base = spec.base_url.rstrip("/")
    url = f"{base}/v1/models" if spec.type == "anthropic" else f"{base}/models"
    try:
        status, headers, parsed = http.call("GET", url)
    except (urllib.error.URLError, HTTPException, OSError, ValueError):
        return ModelListing("unreachable")
    if status in (401, 403):
        return ModelListing("bad_key")
    if status < 200 or status >= 300:
        return ModelListing("unavailable")
    version = headers.get("openai-version") or headers.get("x-vllm-version") or headers.get("server", "")
    reported = {}
    if isinstance(parsed, dict) and isinstance(parsed.get("data"), list):
        for item in parsed["data"]:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            metadata = item.get("capabilities")
            if isinstance(metadata, dict):
                capabilities = tuple(cap for cap in CAPABILITIES if metadata.get(cap) is True)
            elif isinstance(metadata, list):
                capabilities = tuple(cap for cap in CAPABILITIES if cap in metadata)
            else:
                capabilities = ()
            reported[scrub(str(item["id"]), secret)] = capabilities
    return ModelListing("connected", tuple(scrub(model, secret) for model in _model_ids(parsed)), scrub(str(version), secret), reported)


def detect_model_capabilities(provider_type: str, base_url: str, model: str, secret: str | None, *,
                              opener: Opener = _default_opener, timeout: float = DEFAULT_TIMEOUT,
                              cancelled: Callable[[], bool] = lambda: False) -> dict[str, str]:
    """Probe a model with synthetic content only, on an explicit user action."""
    spec = ProfileSpec("connection", provider_type, model, base_url).normalized()
    http = _Http(spec, secret, opener, timeout)
    base = spec.base_url.rstrip("/")
    result = {}
    if cancelled():
        return result
    if _ping_text(http, spec, base)[0]:
        result["text"] = "tested"
    if cancelled():
        return result
    if spec.type != "anthropic" and _ping_embeddings(http, spec, base)[0]:
        result["embeddings"] = "tested"
    if cancelled():
        return result
    # A 1x1 PNG, generated for this test and never derived from a user's photos.
    image = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII="
    if spec.type == "anthropic":
        url = f"{base}/v1/messages"
        content = [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": image}},
                   {"type": "text", "text": "Describe this image."}]
    else:
        url = f"{base}/chat/completions"
        content = [{"type": "text", "text": "Describe this image."},
                   {"type": "image_url", "image_url": {"url": "data:image/png;base64," + image}}]
    try:
        status, _, _ = http.call("POST", url, {"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": content}]})
        if status == 200:
            result["vision"] = "tested"
    except (urllib.error.URLError, HTTPException, OSError, ValueError):
        pass
    return result


def validate(
    profile: AiProfileRow,
    *,
    secret: str | None,
    ai: AiConfig,
    catalog: Catalog,
    sink: AuditSink,
    stream: TextIO | None = None,
    opener: Opener = _default_opener,
    timeout: float = DEFAULT_TIMEOUT,
) -> ValidationResult:
    """Check connectivity and the declared capabilities with the smallest possible requests, and record the result.

    The requests: the model listing (connectivity and the key), one text
    completion of the word "ping" limited to one token (`text`), one
    embedding of that word (`embeddings`, when declared; an `anthropic`
    profile has no embeddings endpoint and gets `missing`). `vision` and
    `face` are recorded `declared`: validation never sends an image. A
    cloud profile is not validated while `[ai] enabled` is false (nothing
    leaves the machine with AI off); a local one is, so the owner can set
    an endpoint up first. When no declared capability exercises the model
    (a vision-only or face-only profile), the text ping stands in as the
    connectivity check, so a failing endpoint can never validate. No
    request leaves the profile's own origin: a redirect is a recorded
    failure, never followed, and the key goes to no other host. Every
    string the server controls (messages, version headers, version
    bodies) is scrubbed of the key before it is stored, audited or shown.
    """
    locality = profile_locality(profile)
    if profile.type == LOCAL_ONNX:
        # Slice 18: nothing to connect to. The check is whether the runtime
        # imports and the two model files are present with the right hashes.
        from photoflow.faces import models_status

        status_now = models_status()
        ok = status_now.ready
        capabilities = {c: ("ok" if c == "face" and ok else "declared") for c in profile.capabilities}
        return _record(profile, ok, status_now.runtime_version or "unknown", capabilities, status_now.summary, catalog, sink, stream, locality, None)
    if locality == CLOUD and not ai.enabled:
        result = ValidationResult(
            profile.name, False, profile.type, profile.model, "unknown",
            {c: "declared" for c in profile.capabilities},
            "not checked: AI is disabled in the config ([ai] enabled = false) and this profile is cloud; nothing was sent",
            checked=False,
        )
        sink.emit("ai.validated", {"profile": profile.name, "type": profile.type, "model": profile.model, "locality": locality, "ok": False, "checked": False, "message": result.message})
        if stream is not None:
            print(result.summary_line(), file=stream)
        return result
    if locality == CLOUD and not secret:
        result = ValidationResult(
            profile.name, False, profile.type, profile.model, "unknown",
            {c: "declared" for c in profile.capabilities},
            "not checked: no API key is stored for this profile (photoflow ai set-key); nothing was sent",
            checked=False,
        )
        sink.emit("ai.validated", {"profile": profile.name, "type": profile.type, "model": profile.model, "locality": locality, "ok": False, "checked": False, "message": result.message})
        if stream is not None:
            print(result.summary_line(), file=stream)
        return result

    http = _Http(profile, secret, opener, timeout)
    capabilities: dict[str, str] = {c: "declared" for c in profile.capabilities}
    version = "unknown"
    ok = True
    notes: list[str] = []
    base = profile.base_url.rstrip("/")
    models_url = f"{base}/models" if profile.type != "anthropic" else f"{base}/v1/models"

    try:
        status, headers, parsed = http.call("GET", models_url)
    except (urllib.error.URLError, HTTPException, OSError, ValueError) as exc:
        reason = str(getattr(exc, "reason", None) or exc).strip()
        message = f"could not reach {models_url}: {type(exc).__name__}: {reason}"
        return _record(profile, False, version, {c: "declared" for c in profile.capabilities}, message, catalog, sink, stream, locality, secret)

    if status in (401, 403):
        message = scrub(f"authentication failed (HTTP {status}): {_error_text(parsed)}".rstrip(": "), secret)
        return _record(profile, False, version, capabilities, message, catalog, sink, stream, locality, secret)
    if 300 <= status < 400:
        target = headers.get("location", "")
        ok = False
        notes.append(f"model listing answered HTTP {status} redirecting to {target or 'an unnamed address'}; validation follows no redirect")
    elif status >= 400 or status < 200:
        ok = False
        notes.append(f"model listing answered HTTP {status}")
    else:
        listed = _model_ids(parsed)
        if listed and profile.model not in listed:
            ok = False
            notes.append(f"model {profile.model} is not in the server's listing")
        version = headers.get("openai-version") or headers.get("x-vllm-version") or version
        if version == "unknown" and headers.get("server"):
            version = str(headers["server"])

    if profile.type == "openai_compatible":
        version = _probe_version(http, base) or version

    model_tested = False
    if "text" in capabilities:
        model_tested = True
        text_ok, text_note = _ping_text(http, profile, base)
        capabilities["text"] = "ok" if text_ok else "missing"
        if not text_ok:
            ok = False
            notes.append(f"text: {text_note}")
    if "embeddings" in capabilities:
        if profile.type == "anthropic":
            capabilities["embeddings"] = "missing"
            ok = False
            notes.append("embeddings: anthropic has no embeddings endpoint")
        else:
            model_tested = True
            emb_ok, emb_note = _ping_embeddings(http, profile, base)
            capabilities["embeddings"] = "ok" if emb_ok else "missing"
            if not emb_ok:
                ok = False
                notes.append(f"embeddings: {emb_note}")
    if not model_tested and ok:
        # Nothing declared exercised the model, so the text ping stands in as the
        # connectivity check: one word, one token, never an image.
        text_ok, text_note = _ping_text(http, profile, base)
        if text_ok:
            notes.append("model answered the text ping")
        else:
            ok = False
            notes.append(f"model did not answer the text ping: {text_note}")
    for name in ("vision", "face"):
        if name in capabilities:
            notes.append(f"{name}: declared, not checked (validation sends no image)")

    message = "; ".join(notes) if notes else "connected"
    return _record(profile, ok, version, capabilities, message, catalog, sink, stream, locality, secret)


def _record(profile, ok, version, capabilities, message, catalog, sink, stream, locality, secret) -> ValidationResult:
    """Write the result everywhere it goes, after scrubbing every server-controlled string of the key."""
    version = scrub(str(version), secret)[:200] or "unknown"
    message = scrub(str(message), secret)
    capabilities = {str(k): str(v) for k, v in capabilities.items()}
    catalog.record_ai_validation(
        profile.id, ok=ok, provider_type=profile.type, model=profile.model, version=version, capabilities=capabilities, message=message
    )
    result = ValidationResult(profile.name, ok, profile.type, profile.model, version, dict(capabilities), message)
    sink.emit(
        "ai.validated",
        {
            "profile": profile.name,
            "type": profile.type,
            "model": profile.model,
            "locality": locality,
            "ok": ok,
            "checked": True,
            "version": version,
            "capabilities": dict(capabilities),
            "message": message,
        },
    )
    if stream is not None:
        print(result.summary_line(), file=stream)
    return result


def _model_ids(parsed: Any) -> list[str]:
    if isinstance(parsed, dict) and isinstance(parsed.get("data"), list):
        return [str(item.get("id")) for item in parsed["data"] if isinstance(item, dict) and item.get("id")]
    return []


def _probe_version(http: _Http, base: str) -> str | None:
    """vLLM answers `/version`, Ollama `/api/version`; either is one GET at the origin. Failure is no version."""
    origin = _origin(base)
    for path in ("/version", "/api/version"):
        try:
            status, _headers, parsed = http.call("GET", origin + path)
        except (urllib.error.URLError, HTTPException, OSError, ValueError):
            continue
        if status == 200 and isinstance(parsed, dict) and parsed.get("version"):
            return scrub(str(parsed["version"]), http.secret)[:200]
    return None


def _ping_text(http: _Http, profile: AiProfileRow, base: str) -> tuple[bool, str]:
    try:
        if profile.type == "anthropic":
            status, _h, parsed = http.call(
                "POST", f"{base}/v1/messages",
                {"model": profile.model, "max_tokens": 1, "messages": [{"role": "user", "content": PING}]},
            )
        else:
            status, _h, parsed = http.call(
                "POST", f"{base}/chat/completions",
                {"model": profile.model, "max_tokens": 1, "messages": [{"role": "user", "content": PING}]},
            )
    except (urllib.error.URLError, HTTPException, OSError, ValueError) as exc:
        return False, f"request failed ({getattr(exc, 'reason', None) or exc})"
    if status == 200:
        return True, "ok"
    return False, f"HTTP {status} {_error_text(parsed)}".strip()


def _ping_embeddings(http: _Http, profile: AiProfileRow, base: str) -> tuple[bool, str]:
    try:
        status, _h, parsed = http.call("POST", f"{base}/embeddings", {"model": profile.model, "input": PING})
    except (urllib.error.URLError, HTTPException, OSError, ValueError) as exc:
        return False, f"request failed ({getattr(exc, 'reason', None) or exc})"
    if status == 200:
        return True, "ok"
    return False, f"HTTP {status} {_error_text(parsed)}".strip()


# ----------------------------------------------------------------------
# Authorizations and the gate
# ----------------------------------------------------------------------

_PAYLOAD_WORDS = {
    "metadata": (
        "identifying metadata about your photographs: file names, dates and times, camera make and model, "
        "GPS location when a file carries one, album names, AI captions, approved people's names and the words you typed as review answers"
    ),
    "thumbnail": "small JPEG thumbnails of your photographs (the Browser's grid images, long edge 256 pixels)",
    "crop": "crops cut from your photographs, such as the region around a face",
    "full_image": "your full-size photographs, as the files are",
}


def authorization_wording(profile: AiProfileRow, payload_kind: str) -> str:
    """Exactly what the owner is agreeing to, shown before confirmation and stored with the authorization."""
    if payload_kind not in PAYLOAD_KINDS:
        raise ProviderError(f"{payload_kind!r} is not a payload kind; use one of {', '.join(PAYLOAD_KINDS)}")
    what = _PAYLOAD_WORDS[payload_kind]
    host = urllib.parse.urlsplit(profile.base_url).hostname or profile.base_url
    provider_name = {"openai": "OpenAI", "anthropic": "Anthropic", "openai_compatible": "AI"}.get(profile.type, "AI")
    return (
        f"PhotoFlow will transmit {what} to the {provider_name} service at {host} "
        f"({profile.base_url}), model {profile.model}, which is outside this machine. "
        f"The provider receives that content and may retain it under its own terms. "
        f"Nothing else is sent under this authorization: other payload kinds need their own. "
        f"You can revoke this at any time with photoflow ai revoke {profile.name} --kind {payload_kind} "
        f"or in Settings > AI, and every transmission is recorded in the audit log."
    )


def grant_authorization(
    profile: AiProfileRow, payload_kind: str, *, via: str, catalog: Catalog, sink: AuditSink, stream: TextIO | None = None
) -> AiAuthorizationRow:
    """Record the owner's confirmed word for one profile and one payload kind, with the wording shown."""
    wording = authorization_wording(profile, payload_kind)
    if profile_locality(profile) == LOCAL:
        raise ProviderError(f"{profile.name} is a local profile; nothing it receives leaves this machine, so no authorization is needed")
    row = catalog.grant_ai_authorization(profile.id, payload_kind, wording=wording, via=via)
    sink.emit(
        "ai.authorized",
        {"profile": profile.name, "payload_kind": payload_kind, "via": via, "granted_at": row.granted_at, "wording": wording},
    )
    if stream is not None:
        print(f"ai: authorized {profile.name} to receive {payload_kind} (recorded {row.granted_at})", file=stream)
    return row


def revoke_authorization(
    profile: AiProfileRow, payload_kind: str, *, via: str, catalog: Catalog, sink: AuditSink, stream: TextIO | None = None
) -> int:
    """Revoke every active authorization for the pair; the rows stay as a record. Returns how many."""
    if payload_kind not in PAYLOAD_KINDS:
        raise ProviderError(f"{payload_kind!r} is not a payload kind; use one of {', '.join(PAYLOAD_KINDS)}")
    revoked = catalog.revoke_ai_authorization(profile.id, payload_kind)
    sink.emit("ai.revoked", {"profile": profile.name, "payload_kind": payload_kind, "via": via, "revoked": revoked})
    if stream is not None:
        if revoked:
            print(f"ai: revoked {profile.name} for {payload_kind}", file=stream)
        else:
            print(f"ai: {profile.name} had no active authorization for {payload_kind}; nothing changed", file=stream)
    return revoked


def save_connection(
    *, name: str, provider_type: str, base_url: str, cloud_override: bool,
    models: Sequence[tuple[str, str, Mapping[str, str]]], routes: Mapping[str, str],
    permissions: set[str], secret: str, catalog: Catalog, credentials: CredentialStore, sink: AuditSink,
    connection_id: int | None = None,
    checked: bool = False, version: str = "",
) -> None:
    """Save a connection and its model profiles with the selected permissions."""
    import re

    name = name.strip()
    if not name or not models or any(not alias.strip() for _, alias, _ in models):
        raise ProviderError("Choose a name and at least one named model")
    if len({alias for _, alias, _ in models}) != len(models):
        raise ProviderError("Each model needs a different short name")
    if not permissions <= set(PAYLOAD_KINDS):
        raise ProviderError("Unknown sharing permission")
    existing = None
    if connection_id is not None:
        existing = next((entry for entry in catalog.ai_connections() if entry[0] == connection_id), None)
        if existing is None:
            raise ProviderError("This connection no longer exists")
        representative = catalog.ai_profile(existing[2][0][0])
        if representative is None or (representative.type, representative.base_url, representative.cloud_override) != (provider_type, base_url, cloud_override):
            raise ProviderError("The connection has changed. Reopen it and try again")
        if credentials.get(representative.name) != (secret or None):
            raise ProviderError("Enter the current key to add models to this connection")
        existing_aliases = {alias for _, alias, _ in existing[2]}
        existing_models = {catalog.ai_profile(pid).model for pid, _, _ in existing[2] if catalog.ai_profile(pid) is not None}
        if any(alias in existing_aliases or identifier in existing_models for identifier, alias, _ in models):
            raise ProviderError("A selected model or short name is already in this connection")
    specs = []
    for identifier, alias, origins in models:
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", f"{name}-{alias}").strip("-.")[:55] or "model"
        candidate = slug
        suffix = 2
        while catalog.ai_profile_by_name(candidate) is not None or credentials.get(candidate) is not None or any(s.name == candidate for s, _, _ in specs):
            candidate = f"{slug}-{suffix}"
            suffix += 1
        spec = ProfileSpec(candidate, provider_type, identifier, base_url, tuple(origins), cloud_override).normalized()
        specs.append((spec, alias, dict(origins)))
    by_alias = {alias: spec for spec, alias, _ in specs}
    route_tasks = {"text": ("search", "suggest"), "vision": ("caption",), "embeddings": ("embed",), "face": ("faces",)}
    for capability, alias in routes.items():
        if alias and (capability not in route_tasks or alias not in by_alias or capability not in by_alias[alias].capabilities):
            raise ProviderError("A selected model cannot do that job")
    stored = []
    catalog.conn.execute("BEGIN IMMEDIATE")
    try:
        if connection_id is None:
            connection_id = catalog.add_ai_connection(name)
        for spec, alias, origins in specs:
            profile = catalog.add_ai_profile(name=spec.name, type=spec.type, model=spec.model, base_url=spec.base_url,
                                             capabilities=spec.capabilities, cloud_override=spec.cloud_override)
            catalog.add_ai_connection_model(connection_id, profile.id, alias, origins)
            if checked:
                catalog.record_ai_validation(profile.id, ok=True, provider_type=profile.type, model=profile.model,
                                             version=version or "unknown", capabilities={}, message="Connection checked")
            if secret:
                credentials.set(profile.name, secret)
                stored.append(profile.name)
            if profile_locality(profile) == CLOUD:
                for kind in permissions:
                    catalog.grant_ai_authorization(profile.id, kind, wording=authorization_wording(profile, kind), via="settings")
        for capability, alias in routes.items():
            if alias:
                for task in route_tasks[capability]:
                    catalog.set_ai_preference(task, by_alias[alias].name)
        catalog.conn.execute("COMMIT")
    except BaseException:
        catalog.conn.execute("ROLLBACK")
        for profile_name in stored:
            credentials.delete(profile_name)
        raise
    sink.emit("ai.connection.added", {"connection": name, "models": [s.name for s, _, _ in specs],
                                      "permissions": sorted(permissions)})
    for spec, _, _ in specs:
        profile = catalog.ai_profile_by_name(spec.name)
        if profile is not None and profile_locality(profile) == CLOUD:
            for kind in permissions:
                authorization = catalog.active_ai_authorization(profile.id, kind)
                sink.emit("ai.authorized", {"profile": profile.name, "payload_kind": kind, "via": "settings",
                                            "granted_at": authorization.granted_at, "wording": authorization.wording})


def set_connection_permissions(connection_id: int, permissions: set[str] | Mapping[str, bool], *, catalog: Catalog, sink: AuditSink) -> None:
    """Update only the permissions the owner selected, keeping the history."""
    changes_requested = dict(permissions) if isinstance(permissions, Mapping) else {kind: kind in permissions for kind in PAYLOAD_KINDS}
    if not set(changes_requested) <= set(PAYLOAD_KINDS):
        raise ProviderError("Unknown sharing permission")
    connection = next((entry for entry in catalog.ai_connections() if entry[0] == connection_id), None)
    if connection is None:
        raise ProviderError("This connection no longer exists")
    changes = []
    catalog.conn.execute("BEGIN IMMEDIATE")
    try:
        for profile_id, _, _ in connection[2]:
            profile = catalog.ai_profile(profile_id)
            if profile is None or profile_locality(profile) != CLOUD:
                continue
            for kind in PAYLOAD_KINDS:
                if kind not in changes_requested:
                    continue
                active = catalog.active_ai_authorization(profile.id, kind)
                if changes_requested[kind] and active is None:
                    authorization = catalog.grant_ai_authorization(profile.id, kind, wording=authorization_wording(profile, kind), via="settings")
                    changes.append(("ai.authorized", {"profile": profile.name, "payload_kind": kind, "via": "settings",
                                                       "granted_at": authorization.granted_at, "wording": authorization.wording}))
                elif not changes_requested[kind] and active is not None:
                    count = catalog.revoke_ai_authorization(profile.id, kind)
                    changes.append(("ai.revoked", {"profile": profile.name, "payload_kind": kind, "via": "settings", "revoked": count}))
        catalog.conn.execute("COMMIT")
    except BaseException:
        catalog.conn.execute("ROLLBACK")
        raise
    for event, fields in changes:
        sink.emit(event, fields)


def update_connection_models(connection_id: int, edits: Sequence[tuple[int, str, Mapping[str, str], bool]], *,
                             ai: AiConfig, catalog: Catalog, credentials: CredentialStore, sink: AuditSink) -> None:
    """Change aliases and capabilities, or remove a model, without touching other models."""
    connection = next((c for c in catalog.ai_connections() if c[0] == connection_id), None)
    if connection is None:
        raise ProviderError("This connection no longer exists")
    original = {pid for pid, _, _ in connection[2]}
    if {pid for pid, _, _, _ in edits} != original or len(edits) != len(original):
        raise ProviderError("The models changed. Reopen this connection and try again")
    aliases = [alias.strip() for _, alias, _, remove in edits if not remove]
    if any(not alias for alias in aliases) or len(aliases) != len(set(aliases)):
        raise ProviderError("Give each remaining model a different short name")
    for _, _, origins, remove in edits:
        if not remove and (not set(origins) <= set(CAPABILITIES) or not set(origins.values()) <= {"tested", "reported", "your word"}):
            raise ProviderError("A model has an invalid capability")
    effective = effective_ai_config(ai, catalog)
    choices = {task: choose_profile(task, ai=effective, catalog=catalog).profile for task in TASKS if effective.preferred.get(task)}
    removed = []
    affected = []
    revocations = []
    catalog.conn.execute("BEGIN IMMEDIATE")
    try:
        for pid, alias, origins, remove in edits:
            profile = catalog.ai_profile(pid)
            if profile is None:
                raise ProviderError("A model no longer exists")
            for task, selected in choices.items():
                if selected is not None and selected.id == pid and (remove or TASK_CAPABILITY[task] not in origins):
                    catalog.set_ai_preference(task, "")
                    affected.append(task)
            if remove:
                for kind in PAYLOAD_KINDS:
                    count = catalog.revoke_ai_authorization(pid, kind)
                    if count:
                        revocations.append((profile.name, kind, count))
                catalog.conn.execute("DELETE FROM ai_validations WHERE profile_id = ?", (pid,))
                catalog.conn.execute("DELETE FROM ai_connection_models WHERE profile_id = ?", (pid,))
                catalog.conn.execute("DELETE FROM ai_profiles WHERE id = ?", (pid,))
                removed.append(profile.name)
            else:
                catalog.conn.execute("UPDATE ai_profiles SET capabilities_json = ? WHERE id = ?", (json.dumps(list(origins)), pid))
                catalog.conn.execute("UPDATE ai_connection_models SET short_name = ?, capability_origins = ? WHERE profile_id = ?",
                                     (alias.strip(), json.dumps(dict(origins)), pid))
        if not aliases:
            catalog.conn.execute("DELETE FROM ai_connections WHERE id = ?", (connection_id,))
        catalog.conn.execute("COMMIT")
    except BaseException:
        catalog.conn.execute("ROLLBACK")
        raise
    for name in removed:
        credentials.delete(name)
    for name, kind, count in revocations:
        sink.emit("ai.revoked", {"profile": name, "payload_kind": kind, "via": "settings", "revoked": count})
    sink.emit("ai.connection.models_changed", {"connection": connection[1], "removed": removed, "cleared_jobs": affected})


@dataclass(frozen=True)
class GateDecision:
    """The gate's answer. `allowed` False is final: the caller does not retry, it reports `reason`."""

    allowed: bool
    profile: str
    locality: str
    task: str
    payload_kind: str
    reason: str
    authorization_id: int | None = None


def gate_still_open(profile: AiProfileRow, payload_kind: str, *, ai: AiConfig, catalog: Catalog) -> bool:
    """Whether `authorize` would still say yes right now, asked silently: no audit line, nothing recorded.

    `authorize` decides once and the caller keeps the answer for a batch.
    A background round sends requests for a while after that, so before
    each request leaves the machine (and before an answer is recorded) the
    caller asks this again: an authorization revoked meanwhile, a profile
    removed, or AI switched off takes effect before the next request. The
    app's own on/off switch is read from the catalog every time, as the
    sweep does. A refusal found here is then audited once, through
    `authorize`, by the caller.
    """
    if not effective_ai_config(ai, catalog).enabled:
        return False
    current = catalog.ai_profile(profile.id)
    if current is None:
        return False
    if profile_locality(current) == LOCAL:
        return True
    return catalog.active_ai_authorization(current.id, payload_kind) is not None


def authorize(
    profile: AiProfileRow,
    task: str,
    payload_kind: str,
    *,
    ai: AiConfig,
    catalog: Catalog,
    sink: AuditSink,
) -> GateDecision:
    """The one gate. Every future AI call passes its profile, task and payload kind here before anything leaves the process.

    A local profile passes. A cloud profile passes only on an active
    authorization for it and this payload kind. With `[ai] enabled`
    false everything is refused. Every decision is one `ai.authorize`
    audit line; a refusal is never retried on its own.
    """
    if task not in TASKS:
        raise ValueError(f"{task!r} is not an AI task; use one of {', '.join(TASKS)}")
    if payload_kind not in PAYLOAD_KINDS:
        raise ValueError(f"{payload_kind!r} is not a payload kind; use one of {', '.join(PAYLOAD_KINDS)}")
    locality = profile_locality(profile)
    authorization_id: int | None = None
    if not ai.enabled:
        allowed, reason = False, "AI is disabled in the config ([ai] enabled = false)"
    elif locality == LOCAL:
        allowed, reason = True, "local profile; nothing leaves this machine"
    else:
        current = catalog.ai_profile(profile.id)
        if current is None:
            allowed, reason = False, f"profile {profile.name} no longer exists"
        else:
            row = catalog.active_ai_authorization(profile.id, payload_kind)
            if row is None:
                allowed = False
                reason = (
                    f"no authorization recorded for {profile.name} to receive {payload_kind}; "
                    f"photoflow ai authorize {profile.name} --kind {payload_kind}, or Settings > AI"
                )
            else:
                allowed, reason, authorization_id = True, f"authorized by you on {row.granted_at}", row.id
    sink.emit(
        "ai.authorize",
        {
            "profile": profile.name,
            "type": profile.type,
            "locality": locality,
            "task": task,
            "payload_kind": payload_kind,
            "outcome": "allowed" if allowed else "refused",
            "reason": reason,
            "authorization_id": authorization_id,
        },
    )
    return GateDecision(allowed, profile.name, locality, task, payload_kind, reason, authorization_id)


# ----------------------------------------------------------------------
# Preferred provider per task
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class ProfileChoice:
    task: str
    profile: AiProfileRow | None
    reason: str

    @property
    def locality(self) -> str | None:
        return profile_locality(self.profile) if self.profile is not None else None


def choose_profile(task: str, *, ai: AiConfig, catalog: Catalog) -> ProfileChoice:
    """The profile a task would use: the configured one, else the first local one able, else an authorized cloud one.

    Never a cloud profile with no authorization at all. The gate still
    decides every actual send by payload kind; this is the choice `ai
    status` shows and a task would start from. `faces` is the exception: it
    is always the local `local_onnx` profile, whatever is saved.
    """
    if task not in TASKS:
        raise ValueError(f"{task!r} is not an AI task; use one of {', '.join(TASKS)}")
    capability = TASK_CAPABILITY[task]
    profiles = catalog.ai_profiles()
    if task == "faces":
        # Faces always run on this PC with the built-in models. A saved choice of an
        # outside provider (config or catalog) is ignored, never honoured, so no face
        # crop leaves the machine; recorded descriptions are left alone.
        local = next((p for p in profiles if p.type == LOCAL_ONNX), None)
        if local is None:
            return ProfileChoice(task, None, "the built-in face models are not downloaded yet")
        return ProfileChoice(task, local, "built-in face models on this PC")
    preferred = ai.preferred.get(task)
    if task in ai.preferred and not preferred:
        return ProfileChoice(task, None, "No model selected")
    if preferred:
        chosen = next((p for p in profiles if p.name == preferred), None)
        if chosen is None:
            return ProfileChoice(task, None, f"[ai.tasks] {task} names {preferred!r}, which is not a saved profile")
        if capability not in chosen.capabilities:
            return ProfileChoice(task, None, f"[ai.tasks] {task} names {preferred}, which does not declare {capability}")
        if profile_locality(chosen) == CLOUD and not catalog.ai_authorizations(chosen.id, active_only=True):
            return ProfileChoice(
                task, chosen, f"configured ([ai.tasks] {task}); cloud, with no authorization yet, so every call is refused until you record one"
            )
        return ProfileChoice(task, chosen, f"configured ([ai.tasks] {task})")
    for profile in profiles:
        if capability in profile.capabilities and profile_locality(profile) == LOCAL:
            return ProfileChoice(task, profile, f"first local profile with {capability}")
    for profile in profiles:
        if capability in profile.capabilities and catalog.ai_authorizations(profile.id, active_only=True):
            return ProfileChoice(task, profile, f"first cloud profile with {capability} that you authorized")
    cloud_only = [p.name for p in profiles if capability in p.capabilities]
    if cloud_only:
        return ProfileChoice(
            task, None, f"no local profile declares {capability}; {', '.join(cloud_only)} would need an authorization first"
        )
    return ProfileChoice(task, None, f"no profile declares {capability}")


# ----------------------------------------------------------------------
# Status
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class ProfileStatus:
    profile: AiProfileRow
    locality: str
    has_credential: bool
    validation: AiValidationRow | None
    authorizations: tuple[AiAuthorizationRow, ...]

    @property
    def authorized_kinds(self) -> tuple[str, ...]:
        return tuple(k for k in PAYLOAD_KINDS if any(a.payload_kind == k and a.active for a in self.authorizations))


@dataclass(frozen=True)
class AiStatus:
    enabled: bool
    credential_store: str
    credential_fallback: bool
    profiles: tuple[ProfileStatus, ...]
    choices: tuple[ProfileChoice, ...]
    #: Every authorization ever recorded, revoked ones included, newest last.
    authorizations: tuple[AiAuthorizationRow, ...]
    #: Slice 19: how much of the semantic index exists (`Catalog.ai_index_counts`); None when not read.
    index: AiIndexCounts | None = None
    connections: tuple[tuple[int, str, list[tuple[int, str, dict[str, str]]]], ...] = ()

    @property
    def cloud_authorized(self) -> bool:
        return any(p.locality == CLOUD and p.authorized_kinds for p in self.profiles)

    @property
    def local_profiles(self) -> int:
        return sum(1 for p in self.profiles if p.locality == LOCAL)

    def profile_name(self, profile_id: int) -> str:
        for status in self.profiles:
            if status.profile.id == profile_id:
                return status.profile.name
        return f"#{profile_id} (removed)"


def build_ai_status(*, ai: AiConfig, catalog: Catalog, credentials: CredentialStore) -> AiStatus:
    """Everything `photoflow ai status`, the AI features page and the Dashboard line show, from the catalog and the store."""
    catalog.ensure_ai_connection_models(None if isinstance(credentials, NoCredentialStore) else credentials)
    ai = effective_ai_config(ai, catalog)
    profiles: list[ProfileStatus] = []
    for row in catalog.ai_profiles():
        try:
            has_credential = credentials.get(row.name) is not None
        except Exception:  # noqa: BLE001 - a damaged store is "no key", said in the store's description
            has_credential = False
        profiles.append(
            ProfileStatus(
                profile=row,
                locality=profile_locality(row),
                has_credential=has_credential,
                validation=catalog.last_ai_validation(row.id),
                authorizations=tuple(catalog.ai_authorizations(row.id)),
            )
        )
    choices = tuple(choose_profile(task, ai=ai, catalog=catalog) for task in TASKS)
    return AiStatus(
        enabled=ai.enabled,
        credential_store=credentials.describe(),
        credential_fallback=credentials.fallback,
        profiles=tuple(profiles),
        choices=choices,
        authorizations=tuple(catalog.ai_authorizations()),
        index=catalog.ai_index_counts(),
        connections=tuple(catalog.ai_connections()),
    )


def ai_summary_line(status: AiStatus) -> str:
    """The Dashboard's one line: `AI: off`, `AI: local`, or `AI: cloud authorized`."""
    if not status.enabled:
        return "AI: off. Features are paused; connections can still be checked with your permission."
    if status.cloud_authorized:
        names = ", ".join(
            f"{p.profile.name} ({', '.join(p.authorized_kinds)})" for p in status.profiles if p.locality == CLOUD and p.authorized_kinds
        )
        return f"AI: cloud authorized: {names}"
    if status.local_profiles:
        return f"AI: local ({status.local_profiles} local profile(s); nothing leaves this machine)"
    return "AI: on, no usable profile (add a local profile, or authorize a cloud one)"


def format_ai_status(status: AiStatus) -> list[str]:
    """The console form of `photoflow ai status`. Never a key."""
    lines = [ai_summary_line(status), f"credentials: {status.credential_store}"]
    if status.credential_fallback:
        lines.append("credentials: the encrypted-file fallback is in use because no OS keyring was found; keys are not in the config or the catalog")
    if not status.profiles:
        lines.append("profiles: none (photoflow ai add NAME --type TYPE --model MODEL [--base-url URL] [--capabilities text,vision])")
    for p in status.profiles:
        caps = ", ".join(p.profile.capabilities) or "none declared"
        lines.append(
            f"profile {p.profile.name}: {p.profile.type}, model {p.profile.model}, {p.profile.base_url or 'this machine'}, {p.locality}"
            + (" (marked cloud by you)" if p.profile.cloud_override else "")
            + f"; capabilities {caps}; key {'stored' if p.has_credential else 'not stored'}"
        )
        if p.validation is None:
            lines.append("  validation: never")
        else:
            v = p.validation
            caps_v = ", ".join(f"{k} {val}" for k, val in v.capabilities.items()) or "none"
            lines.append(f"  validation: {'ok' if v.ok else 'failed'} {v.checked_at}, version {v.version}; {caps_v}; {v.message}")
        if p.locality == CLOUD:
            kinds = ", ".join(p.authorized_kinds) or "none"
            lines.append(f"  authorized to receive: {kinds}")
    for choice in status.choices:
        name = choice.profile.name if choice.profile is not None else "none"
        where = f" ({choice.locality})" if choice.locality else ""
        lines.append(f"task {choice.task}: {name}{where}; {choice.reason}")
    if status.index is not None:
        counts = status.index
        made = ", ".join(f"{name} ({model})" for name, model in counts.caption_models) or "none"
        embedded_by = ", ".join(f"{name} ({model})" for name, model in counts.embedding_models) or "none"
        lines.append(
            f"index: {counts.captioned} of {counts.files} file(s) captioned (by {made}), {counts.embedded} embedded (by {embedded_by}); "
            "photoflow index builds it, photoflow index forget deletes it"
        )
    return lines


def format_authorizations(status: AiStatus) -> list[str]:
    """`photoflow ai authorizations`: every one ever recorded with its time and wording, revoked ones marked."""
    if not status.authorizations:
        return ["authorizations: none recorded"]
    lines: list[str] = []
    for row in status.authorizations:
        state = f"revoked {row.revoked_at}" if row.revoked_at else "active"
        lines.append(f"#{row.id} {status.profile_name(row.profile_id)} {row.payload_kind}: {state}; granted {row.granted_at} via {row.via}")
        lines.append(f"  wording: {row.wording}")
    return lines
