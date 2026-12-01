"""`photoflow.providers` (roadmap slice 17): profiles, locality, credentials, validation, the gate, the per-task choice.

Everything runs against fakes. The OpenAI-compatible server is a real
`http.server` on the loopback that answers the model listing, the one-token
text ping and the embeddings ping (or refuses them, per test), and records
every request it saw so a test can assert that no image and no file name
was ever sent. The keyring is a fake backend with the `keyring` package's
method names. Every test that writes anything ends by walking every file
it produced and asserting the key is in none of them.
"""

from __future__ import annotations

import io
import json
import sqlite3
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from photoflow import cli
from photoflow.catalog import SCHEMA_VERSION, Catalog
from photoflow.cli import ConfigError, load_config, main
from photoflow.dashboard import build_dashboard
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.gui.providers_model import AiRequest
from photoflow.icloud.adapter import AccountRef
from photoflow.providers import (
    CLOUD,
    LOCAL,
    PAYLOAD_KINDS,
    TASKS,
    AiConfig,
    EncryptedFileStore,
    KeyringStore,
    NoCredentialStore,
    ProfileSpec,
    ProviderError,
    add_profile,
    ai_summary_line,
    authorization_wording,
    authorize,
    build_ai_status,
    choose_profile,
    credential_store,
    format_ai_status,
    format_authorizations,
    grant_authorization,
    keyring_backend_is_real,
    locality_for,
    list_connection_models,
    detect_model_capabilities,
    remove_profile,
    revoke_authorization,
    effective_ai_config,
    saved_ai_config,
    save_connection,
    set_connection_permissions,
    update_connection_models,
    validate,
)

SECRET = "sk-test-SECRET-0123456789abcdef"


def test_connection_listing_only_sends_a_model_list_request():
    requests = []

    def opener(request, timeout):
        requests.append(request)
        return 200, {"Server": "example"}, b'{"data":[{"id":"model-one"},{"id":"model-two"}]}'

    result = list_connection_models("openai_compatible", "http://127.0.0.1:8000/v1", SECRET, opener=opener)
    assert result.state == "connected"
    assert result.models == ("model-one", "model-two")
    assert len(requests) == 1
    assert requests[0].get_method() == "GET"
    assert requests[0].full_url.endswith("/v1/models")
    assert requests[0].data is None


def test_connection_listing_reports_rejected_key_and_unreachable():
    import urllib.error

    def rejected(request, timeout):
        return 401, {}, b'{}'

    def unreachable(request, timeout):
        raise urllib.error.URLError("unreachable")

    assert list_connection_models("openai", "", SECRET, opener=rejected).state == "bad_key"
    assert list_connection_models("openai", "", SECRET, opener=unreachable).state == "unreachable"


def test_detection_uses_only_builtin_test_content():
    requests = []

    def opener(request, timeout):
        requests.append(request)
        return 200, {}, b'{}'

    result = detect_model_capabilities("openai", "", "example", SECRET, opener=opener)
    assert result == {"text": "tested", "embeddings": "tested", "vision": "tested"}
    assert len(requests) == 3
    assert all(req.get_method() == "POST" for req in requests)
    assert b"data:image/png;base64," in requests[-1].data


def test_existing_profiles_migrate_without_removing_profiles_or_combining_different_keys(tmp_path):
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        for name in ("one", "two", "three"):
            catalog.add_ai_profile(name=name, type="openai_compatible", model=name,
                                   base_url="http://127.0.0.1:8000/v1", capabilities=("text",))
        store = KeyringStore(FakeKeyring())
        store.set("one", "same-key")
        store.set("two", "same-key")
        store.set("three", "other-key")
        catalog.ensure_ai_connection_models(store)
        connections = catalog.ai_connections()
        assert [len(models) for _, _, models in connections] == [2, 1]
        assert [profile.name for profile in catalog.ai_profiles()] == ["one", "two", "three"]
        assert [model[1] for model in connections[0][2]] == ["one", "two"]
        catalog.ensure_ai_connection_models(store)
        assert catalog.ai_connections() == connections


def test_status_without_a_key_store_does_not_group_profiles_that_may_have_different_keys(tmp_path):
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        for name in ("personal", "work"):
            catalog.add_ai_profile(name=name, type="openai", model=name,
                                   base_url="https://api.openai.com/v1", capabilities=("text",))
        build_ai_status(ai=AiConfig(), catalog=catalog, credentials=NoCredentialStore())
        assert [len(models) for _, _, models in catalog.ai_connections()] == [1, 1]
        store = KeyringStore(FakeKeyring())
        store.set("personal", "key-a")
        store.set("work", "key-b")
        build_ai_status(ai=AiConfig(), catalog=catalog, credentials=store)
        assert [len(models) for _, _, models in catalog.ai_connections()] == [1, 1]


def test_v20_profiles_remain_available_after_connection_migration(tmp_path):
    path = tmp_path / "old.sqlite"
    with Catalog(path) as catalog:
        profile = catalog.add_ai_profile(name="old", type="openai", model="example",
                                         base_url="https://api.openai.com/v1", capabilities=("vision",))
        for table in ("ai_connection_models", "ai_connections", "ai_preferences", "ai_settings"):
            catalog.conn.execute(f"DROP TABLE {table}")
        catalog.conn.execute("DELETE FROM schema_version WHERE version > 20")
        catalog.conn.execute("INSERT INTO schema_version (version) VALUES (20)")
    with Catalog(path) as migrated:
        assert migrated.ai_profile_by_name("old") == profile
        assert migrated.ai_connections()[0][2][0][1] == "old"
    assert path.with_name("old.sqlite.bak-v20").exists()


def test_v20_migration_groups_matching_keys_when_credentials_become_available(tmp_path):
    path = tmp_path / "old.sqlite"
    store = KeyringStore(FakeKeyring())
    with Catalog(path) as catalog:
        for name in ("one", "two", "three"):
            catalog.add_ai_profile(name=name, type="openai_compatible", model=name,
                                   base_url="http://127.0.0.1:8000/v1", capabilities=("text",))
        store.set("one", "same-key")
        store.set("two", "same-key")
        store.set("three", "different-key")
        original = catalog.ai_profiles()
        for table in ("ai_connection_models", "ai_connections", "ai_preferences", "ai_settings"):
            catalog.conn.execute(f"DROP TABLE {table}")
        catalog.conn.execute("DELETE FROM schema_version WHERE version > 20")
        catalog.conn.execute("INSERT INTO schema_version (version) VALUES (20)")
    with Catalog(path) as migrated:
        assert migrated.conn.execute("SELECT value FROM ai_settings WHERE key = 'connections_migrated'").fetchone()[0] == "pending"
        build_ai_status(ai=AiConfig(), catalog=migrated, credentials=NoCredentialStore())
        assert [len(models) for _, _, models in migrated.ai_connections()] == [1, 1, 1]
        build_ai_status(ai=AiConfig(), catalog=migrated, credentials=store)
        assert [len(models) for _, _, models in migrated.ai_connections()] == [2, 1]
        assert migrated.ai_profiles() == original
        assert migrated.conn.execute("SELECT value FROM ai_settings WHERE key = 'connections_migrated'").fetchone()[0] == "1"
    with Catalog(path) as reopened:
        build_ai_status(ai=AiConfig(), catalog=reopened, credentials=store)
        assert [len(models) for _, _, models in reopened.ai_connections()] == [2, 1]
    assert path.with_name("old.sqlite.bak-v20").exists()


def test_saved_routes_and_enabled_override_config_and_survive_reopen(tmp_path):
    path = tmp_path / "catalog.sqlite"
    defaults = AiConfig(enabled=False, preferred={"search": "old"})
    with Catalog(path) as catalog:
        catalog.set_ai_enabled(True)
        catalog.set_ai_preference("search", "")
        catalog.set_ai_preference("caption", "chosen")
        current = effective_ai_config(defaults, catalog)
        assert current.enabled and current.preferred == {"search": "", "caption": "chosen"}
        assert choose_profile("search", ai=current, catalog=catalog).profile is None
    assert saved_ai_config(defaults, path) == current


def test_missing_catalog_leaves_the_file_values_in_force(tmp_path):
    defaults = AiConfig(enabled=True, preferred={"search": "old"})
    assert saved_ai_config(defaults, tmp_path / "catalog.sqlite") == defaults


def test_unreadable_catalog_turns_ai_off_instead_of_trusting_the_file(tmp_path, caplog):
    path = tmp_path / "catalog.sqlite"
    path.write_bytes(b"this is not a sqlite database" * 100)
    defaults = AiConfig(enabled=True, preferred={"search": "old"})
    with caplog.at_level("WARNING"):
        assert saved_ai_config(defaults, path).enabled is False
    assert "AI is off" in caplog.text


def test_removing_a_profile_clears_the_routes_that_named_it(tmp_path):
    sink = RecordingSink()
    store = KeyringStore(FakeKeyring())
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        save_connection(name="Example", provider_type="openai", base_url="", cloud_override=False,
                        models=[("model-a", "fast", {"vision": "your word"}), ("model-b", "words", {"text": "your word"})],
                        routes={"vision": "fast", "text": "words"}, permissions=set(), secret=SECRET,
                        catalog=catalog, credentials=store, sink=sink)
        fast, words = catalog.ai_profiles()
        assert fast.name in catalog.ai_preferences().values()
        remove_profile(fast.name, catalog=catalog, credentials=store, sink=sink)
        routes = catalog.ai_preferences()
        assert fast.name not in routes.values()
        assert words.name in routes.values()


def test_connection_saves_models_and_only_the_selected_cloud_permissions(tmp_path):
    sink = RecordingSink()
    store = KeyringStore(FakeKeyring())
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        save_connection(name="Example", provider_type="openai", base_url="", cloud_override=False,
                        models=[("model-a", "fast", {"vision": "your word"}), ("model-b", "words", {"text": "your word"})],
                        routes={"vision": "fast", "text": "words"}, permissions={"thumbnail"}, secret=SECRET,
                        catalog=catalog, credentials=store, sink=sink)
        profiles = catalog.ai_profiles()
        assert len(catalog.ai_connections()) == 1 and len(profiles) == 2
        assert all(store.get(p.name) == SECRET for p in profiles)
        ai = effective_ai_config(AiConfig(enabled=True), catalog)
        assert choose_profile("caption", ai=ai, catalog=catalog).profile == profiles[0]
        assert authorize(profiles[0], "caption", "thumbnail", ai=ai, catalog=catalog, sink=sink).allowed
        assert not authorize(profiles[0], "caption", "full_image", ai=ai, catalog=catalog, sink=sink).allowed
        set_connection_permissions(catalog.ai_connections()[0][0], set(), catalog=catalog, sink=sink)
        assert not authorize(profiles[0], "caption", "thumbnail", ai=ai, catalog=catalog, sink=sink).allowed
        assert len(catalog.ai_authorizations(profiles[0].id)) == 1
        assert SECRET not in " ".join(str(row) for row in catalog.conn.iterdump())


def test_editing_and_removing_models_preserves_others_and_clears_affected_routes(tmp_path):
    store = KeyringStore(FakeKeyring())
    sink = RecordingSink()
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        save_connection(name="Example", provider_type="openai", base_url="", cloud_override=False,
                        models=[("model-a", "first", {"vision": "reported"}), ("model-b", "second", {"text": "your word"})],
                        routes={"vision": "first", "text": "second"}, permissions={"thumbnail"}, secret=SECRET,
                        catalog=catalog, credentials=store, sink=sink)
        connection_id, _, models = catalog.ai_connections()[0]
        first, second = (catalog.ai_profile(row[0]) for row in models)
        update_connection_models(connection_id, [(first.id, "renamed", {"text": "your word"}, False),
                                                  (second.id, "second", {"text": "your word"}, True)],
                                 ai=AiConfig(enabled=True), catalog=catalog, credentials=store, sink=sink)
        assert catalog.ai_profile(first.id).capabilities == ("text",)
        assert catalog.ai_connections()[0][2][0][1] == "renamed"
        assert catalog.ai_profile(second.id) is None
        assert store.get(first.name) == SECRET and store.get(second.name) is None
        assert catalog.active_ai_authorization(first.id, "thumbnail") is not None
        assert catalog.active_ai_authorization(second.id, "thumbnail") is None
        prefs = effective_ai_config(AiConfig(enabled=True), catalog)
        assert all(prefs.preferred[task] == "" for task in ("caption", "search", "suggest"))


def test_removing_an_auto_chosen_model_leaves_the_jobs_to_auto_selection(tmp_path):
    store = KeyringStore(FakeKeyring())
    sink = RecordingSink()
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        save_connection(name="Local", provider_type="openai_compatible", base_url="http://10.0.0.5:8000/v1", cloud_override=False,
                        models=[("model-a", "first", {"text": "your word"}), ("model-b", "second", {"text": "your word"})],
                        routes={}, permissions=set(), secret="",
                        catalog=catalog, credentials=store, sink=sink)
        connection_id, _, models = catalog.ai_connections()[0]
        first, second = (catalog.ai_profile(row[0]) for row in models)
        ai = AiConfig(enabled=True)
        assert choose_profile("search", ai=effective_ai_config(ai, catalog), catalog=catalog).profile == first
        update_connection_models(connection_id, [(first.id, "first", {"text": "your word"}, True),
                                                  (second.id, "second", {"text": "your word"}, False)],
                                 ai=ai, catalog=catalog, credentials=store, sink=sink)
        assert catalog.ai_preferences() == {}
        assert choose_profile("search", ai=effective_ai_config(ai, catalog), catalog=catalog).profile == catalog.ai_profile(second.id)


def test_detect_stops_between_network_requests():
    calls = []
    def opener(request, timeout):
        calls.append(request)
        return 200, {}, b'{}'
    found = detect_model_capabilities("openai", "", "example", SECRET, opener=opener,
                                      cancelled=lambda: len(calls) >= 1)
    assert found == {"text": "tested"}
    assert len(calls) == 1


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def emit(self, event: str, fields: Mapping[str, object]) -> None:
        self.events.append((event, dict(fields)))

    def of(self, event: str) -> list[dict[str, object]]:
        return [fields for name, fields in self.events if name == event]


class FakeKeyring:
    """The `keyring` backend protocol, in memory, with a real backend's priority."""

    priority = 5

    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        del self.store[(service, username)]


class FakeOpenAI(HTTPServer):
    """An OpenAI-compatible server: `/v1/models`, `/v1/chat/completions`, `/v1/embeddings`, `/version`.

    `key` is the bearer token it requires (None for an open local server);
    `embeddings` False answers 404 to the embeddings endpoint, the shape of
    a model that has no such capability; `model_known` False lists another
    model and refuses the text ping for this one.
    """

    def __init__(self, *, key: str | None = None, embeddings: bool = True, model_known: bool = True) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.key = key
        self.embeddings = embeddings
        self.model_known = model_known
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/v1"

    def stop(self) -> None:
        self.shutdown()
        self.server_close()


class _Handler(BaseHTTPRequestHandler):
    server: FakeOpenAI

    def log_message(self, *args) -> None:  # noqa: D401 - quiet
        return

    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _answer(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _authorized(self) -> bool:
        if self.server.key is None:
            return True
        return self.headers.get("Authorization") == f"Bearer {self.server.key}"

    def do_GET(self) -> None:
        body = self._body()
        self.server.requests.append(("GET", self.path, dict(self.headers.items()), body))
        if self.path == "/version":
            self._answer(200, {"version": "0.6.3-fake"})
            return
        if not self._authorized():
            self._answer(401, {"error": {"message": "Incorrect API key provided", "type": "invalid_request_error"}})
            return
        if self.path == "/v1/models":
            listed = "fake-model" if self.server.model_known else "other-model"
            self._answer(200, {"object": "list", "data": [{"id": listed, "object": "model", "owned_by": "fake"}]})
            return
        self._answer(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:
        body = self._body()
        self.server.requests.append(("POST", self.path, dict(self.headers.items()), body))
        if not self._authorized():
            self._answer(401, {"error": {"message": "Incorrect API key provided", "type": "invalid_request_error"}})
            return
        try:
            payload = json.loads(body or b"{}")
        except ValueError:
            payload = {}
        if self.path == "/v1/chat/completions":
            if not self.server.model_known or payload.get("model") != "fake-model":
                self._answer(404, {"error": {"message": f"model {payload.get('model')!r} does not exist", "type": "invalid_request_error"}})
                return
            self._answer(200, {"id": "chatcmpl-1", "choices": [{"index": 0, "message": {"role": "assistant", "content": "p"}}]})
            return
        if self.path == "/v1/embeddings":
            if not self.server.embeddings:
                self._answer(404, {"error": {"message": "This model does not support embeddings", "type": "invalid_request_error"}})
                return
            self._answer(200, {"object": "list", "data": [{"object": "embedding", "embedding": [0.1, 0.2], "index": 0}]})
            return
        self._answer(404, {"error": {"message": "not found"}})


@pytest.fixture
def server():
    srv = FakeOpenAI()
    yield srv
    srv.stop()


@pytest.fixture
def catalog(tmp_path: Path):
    with Catalog(tmp_path / "catalog.sqlite") as cat:
        yield cat


def spec(name: str = "spark", base_url: str = "http://10.0.0.5:8000/v1", **kw) -> ProfileSpec:
    fields = dict(type="openai_compatible", model="fake-model", capabilities=("text", "vision"))
    fields.update(kw)
    return ProfileSpec(name=name, base_url=base_url, **fields)


def assert_no_secret_under(root: Path, secret: str = SECRET) -> None:
    """The no-plaintext assertion: the key is in no file under `root`, byte for byte."""
    for path in root.rglob("*"):
        if path.is_file():
            assert secret.encode() not in path.read_bytes(), f"the key appears in {path}"


# ----------------------------------------------------------------------
# Locality
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "url, expected",
    [
        ("http://localhost:11434/v1", LOCAL),
        ("http://api.localhost/v1", LOCAL),
        ("http://127.0.0.1:8000/v1", LOCAL),
        ("http://[::1]:8000/v1", LOCAL),
        ("http://10.0.0.5:8000/v1", LOCAL),
        ("http://172.16.3.4/v1", LOCAL),
        ("http://172.31.255.254/v1", LOCAL),
        ("http://192.168.1.9:8000", LOCAL),
        ("http://[fd00::5]:8000", LOCAL),
        ("http://169.254.1.1", LOCAL),
        ("http://[fe80::1]:8000", LOCAL),
        ("http://model.int.example.invalid:8000/v1", CLOUD),
        ("https://api.openai.com/v1", CLOUD),
        ("https://api.anthropic.com", CLOUD),
        ("http://172.32.0.1/v1", CLOUD),
        ("http://8.8.8.8/v1", CLOUD),
        ("http://int.example.com/v1", CLOUD),
        ("http://example.int/v1", CLOUD),
        ("https://who.int/v1", CLOUD),
        ("https://api.unicc.int/v1", CLOUD),
        ("http://a.int.example/v1", CLOUD),
        ("https://x.int.evil.example/v1", CLOUD),
        ("http://model-server:8000/v1", CLOUD),
        ("http://[2002:808:808::1]/v1", CLOUD),
        ("http://[2001::1]/v1", CLOUD),
        ("http://[64:ff9b:1::808:808]/v1", CLOUD),
        ("http://192.0.2.1/v1", CLOUD),
        ("http://198.18.0.1/v1", CLOUD),
        ("http://0.0.0.0/v1", CLOUD),
        ("http://100.64.0.1/v1", CLOUD),
        ("", CLOUD),
        ("not a url", CLOUD),
        ("http://[bad", CLOUD),
    ],
)
def test_locality_is_decided_from_the_address_and_fails_closed(url: str, expected: str) -> None:
    assert locality_for(url) == expected


def test_the_owner_may_mark_a_profile_cloud_but_never_local() -> None:
    assert locality_for("http://10.0.0.5:8000/v1", cloud_override=True) == CLOUD
    spec_cloud = ProfileSpec("x", "openai", "m", "https://api.openai.com/v1", ("text",), cloud_override=False).normalized()
    assert locality_for(spec_cloud.base_url, cloud_override=spec_cloud.cloud_override) == CLOUD, "no flag makes a cloud address local"


def test_a_profile_spec_is_checked_and_defaulted() -> None:
    clean = ProfileSpec("oai", "openai", " gpt-4o ", "", ("vision", "text")).normalized()
    assert clean.base_url == "https://api.openai.com/v1" and clean.model == "gpt-4o" and clean.capabilities == ("text", "vision")
    with pytest.raises(ProviderError, match="not a provider type"):
        ProfileSpec("x", "gemini", "m").normalized()
    with pytest.raises(ProviderError, match="needs a base URL"):
        ProfileSpec("x", "openai_compatible", "m").normalized()
    with pytest.raises(ProviderError, match="must be an http or https URL"):
        ProfileSpec("x", "openai_compatible", "m", "ftp://host/v1").normalized()
    with pytest.raises(ProviderError, match="unknown capability face2"):
        ProfileSpec("x", "openai", "m", capabilities=("face2",)).normalized()
    with pytest.raises(ProviderError, match="one word"):
        ProfileSpec("two words", "openai", "m").normalized()
    with pytest.raises(ProviderError, match="model identifier"):
        ProfileSpec("x", "openai", "  ").normalized()


# ----------------------------------------------------------------------
# The schema
# ----------------------------------------------------------------------


def test_a_fresh_catalog_has_the_ai_tables_and_a_v13_catalog_is_migrated_with_a_backup(tmp_path: Path) -> None:
    db = tmp_path / "catalog.sqlite"
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION >= 14
        tables = {row[0] for row in catalog.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"ai_profiles", "ai_validations", "ai_authorizations"} <= tables
    raw = sqlite3.connect(db)
    # Back to a v13 shape: the slice 17 tables and every later slice's tables gone.
    for table in ("person_faces", "people", "faces", "face_scans", "ai_profiles", "ai_validations", "ai_authorizations", "ai_captions", "ai_embeddings", "ai_suggestions", "ai_suggestion_members", "tags", "comparisons", "comparison_results", "exports", "export_files", "export_exclusions"):
        raw.execute(f"DROP TABLE {table}")
    for table in ("ai_connection_models", "ai_connections", "ai_preferences", "ai_settings"):
        raw.execute(f"DROP TABLE {table}")
    raw.execute("DELETE FROM schema_version WHERE version > 13")
    raw.execute("INSERT INTO schema_version (version) VALUES (13)")
    raw.commit()
    raw.close()
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert catalog.ai_profiles() == [] and catalog.ai_authorizations() == []
        row = catalog.add_ai_profile(name="a", type="openai", model="m", base_url="https://api.openai.com/v1", capabilities=["text"])
        assert catalog.ai_profile_by_name("a") == row
    backup = tmp_path / "catalog.sqlite.bak-v13"
    assert backup.exists()
    old = sqlite3.connect(backup)
    assert old.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 13
    assert "ai_profiles" not in {row[0] for row in old.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    old.close()


def test_a_failed_migration_is_retried_on_the_next_open(tmp_path: Path) -> None:
    db = tmp_path / "catalog.sqlite"
    with Catalog(db):
        pass
    raw = sqlite3.connect(db)
    for table in ("person_faces", "people", "faces", "face_scans", "ai_profiles", "ai_validations", "ai_authorizations", "ai_captions", "ai_embeddings", "ai_suggestions", "ai_suggestion_members", "tags", "comparisons", "comparison_results", "exports", "export_files", "export_exclusions"):
        raw.execute(f"DROP TABLE {table}")
    for table in ("ai_connection_models", "ai_connections", "ai_preferences", "ai_settings"):
        raw.execute(f"DROP TABLE {table}")
    raw.execute("DELETE FROM schema_version WHERE version > 13")
    raw.execute("INSERT INTO schema_version (version) VALUES (13)")
    # A table the migration will try to create already there: the step fails and rolls back.
    raw.execute("CREATE TABLE ai_validations (x INTEGER)")
    raw.commit()
    raw.close()
    with pytest.raises(sqlite3.OperationalError):
        Catalog(db)
    raw = sqlite3.connect(db)
    assert raw.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 13, "the version did not move"
    raw.execute("DROP TABLE ai_validations")
    raw.commit()
    raw.close()
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION


# ----------------------------------------------------------------------
# Credentials
# ----------------------------------------------------------------------


def test_the_keyring_store_round_trips_through_a_fake_backend_and_the_real_rule_picks_it(tmp_path: Path) -> None:
    backend = FakeKeyring()
    store = credential_store(backend=backend, fallback_path=tmp_path / "never.enc")
    assert isinstance(store, KeyringStore) and not store.fallback
    assert store.describe() == "OS keyring (FakeKeyring)"
    assert store.get("spark") is None
    store.set("spark", f"  {SECRET}\n")
    assert store.get("spark") == SECRET
    assert backend.store == {("photoflow-ai", "spark"): SECRET}
    assert store.delete("spark") is True and store.get("spark") is None and store.delete("spark") is False
    with pytest.raises(ProviderError, match="empty key"):
        store.set("spark", "   ")
    assert not (tmp_path / "never.enc").exists(), "a real keyring means no file"


def test_the_fail_and_plaintext_backends_are_not_real_and_the_encrypted_file_is_the_fallback(tmp_path: Path) -> None:
    class Fail:
        priority = 0

    Fail.__module__ = "keyring.backends.fail"

    class Plaintext:
        priority = 0.5

    Plaintext.__module__ = "keyrings.alt.file"

    class LowPriority:
        priority = 0.9

    assert not keyring_backend_is_real(Fail()) and not keyring_backend_is_real(Plaintext()) and not keyring_backend_is_real(LowPriority())
    assert not keyring_backend_is_real(None)
    assert keyring_backend_is_real(FakeKeyring())
    store = credential_store(backend=Fail(), fallback_path=tmp_path / "creds" / "ai.enc")
    assert isinstance(store, EncryptedFileStore) and store.fallback
    assert "the OS keyring is unavailable" in store.describe()


def test_the_encrypted_file_round_trips_and_never_holds_the_key_in_plaintext(tmp_path: Path) -> None:
    store = EncryptedFileStore(tmp_path / "creds" / "ai.enc")
    assert store.get("spark") is None
    store.set("spark", SECRET)
    store.set("oai", "sk-other-" + "x" * 40)
    assert store.get("spark") == SECRET and store.get("oai") == "sk-other-" + "x" * 40
    assert store.path.exists() and store.key_path.exists()
    assert_no_secret_under(tmp_path)
    assert b"sk-other-" not in store.path.read_bytes()
    # Another store on the same files reads the same keys.
    assert EncryptedFileStore(store.path).get("spark") == SECRET
    assert store.delete("spark") is True and store.get("spark") is None and store.get("oai") is not None
    assert store.delete("spark") is False
    # Tampering is refused, not read.
    blob = bytearray(store.path.read_bytes())
    blob[-1] ^= 0xFF
    store.path.write_bytes(bytes(blob))
    with pytest.raises(ProviderError, match="integrity"):
        store.get("oai")
    store.path.unlink()
    store.key_path.unlink()
    store.set("spark", SECRET)
    store.key_path.unlink()
    with pytest.raises(ProviderError, match="no key file"):
        store.get("spark")


# ----------------------------------------------------------------------
# Profiles and validation against the fake server
# ----------------------------------------------------------------------


def test_add_and_remove_a_profile_write_rows_and_audit_lines_and_never_a_key(catalog: Catalog, tmp_path: Path) -> None:
    sink = RecordingSink()
    out = io.StringIO()
    store = EncryptedFileStore(tmp_path / "ai.enc")
    row = add_profile(spec(), catalog=catalog, sink=sink, stream=out)
    assert row.name == "spark" and row.capabilities == ("text", "vision") and row.base_url == "http://10.0.0.5:8000/v1"
    assert sink.of("ai.profile.added")[0]["locality"] == "local"
    assert "added profile spark (openai_compatible, fake-model, http://10.0.0.5:8000/v1, local)" in out.getvalue()
    with pytest.raises(ProviderError, match="already exists"):
        add_profile(spec(), catalog=catalog, sink=sink)
    store.set("spark", SECRET)
    cloud = add_profile(spec("oai", "", type="openai"), catalog=catalog, sink=sink)
    grant_authorization(cloud, "metadata", via="test", catalog=catalog, sink=sink)
    remove_profile("spark", catalog=catalog, credentials=store, sink=sink, stream=out)
    assert catalog.ai_profile_by_name("spark") is None and store.get("spark") is None
    assert sink.of("ai.profile.removed")[0] == {"profile": "spark", "type": "openai_compatible", "credential_removed": True}
    remove_profile("oai", catalog=catalog, credentials=store, sink=sink)
    kept = catalog.ai_authorizations()
    assert len(kept) == 1 and kept[0].revoked_at is not None, "a removed profile's authorization stays, revoked"
    with pytest.raises(ProviderError, match="no AI profile named"):
        remove_profile("spark", catalog=catalog, credentials=store, sink=sink)
    assert_no_secret_under(tmp_path)
    assert SECRET not in json.dumps(sink.events) and SECRET not in out.getvalue()


def test_validation_succeeds_against_the_fake_server_with_a_text_ping_and_no_image(catalog: Catalog, server: FakeOpenAI) -> None:
    sink = RecordingSink()
    out = io.StringIO()
    profile = add_profile(spec(base_url=server.base_url, capabilities=("text", "vision", "embeddings", "face")), catalog=catalog, sink=sink)
    result = validate(profile, secret=None, ai=AiConfig(enabled=False), catalog=catalog, sink=sink, stream=out)
    assert result.ok and result.checked
    assert result.capabilities == {"text": "ok", "vision": "declared", "embeddings": "ok", "face": "declared"}
    assert result.version == "0.6.3-fake", "the version the server reported"
    assert "vision: declared, not checked (validation sends no image)" in result.message
    paths = [(method, path) for method, path, _h, _b in server.requests]
    assert paths == [("GET", "/v1/models"), ("GET", "/version"), ("POST", "/v1/chat/completions"), ("POST", "/v1/embeddings")]
    for _method, _path, headers, body in server.requests:
        assert "Authorization" not in headers, "a local open server was sent no key"
        assert b"image" not in body.lower() and b"base64" not in body.lower() and b"IMG_" not in body
        if body:
            payload = json.loads(body)
            assert payload["model"] == "fake-model"
            assert payload.get("max_tokens", 1) == 1
            content = payload.get("messages", [{}])[0].get("content") or payload.get("input")
            assert content == "ping"
    recorded = catalog.last_ai_validation(profile.id)
    assert recorded is not None and recorded.ok and recorded.version == "0.6.3-fake" and recorded.capabilities["text"] == "ok"
    assert sink.of("ai.validated")[0]["ok"] is True and sink.of("ai.validated")[0]["locality"] == "local"
    assert "validate spark: ok (openai_compatible, fake-model, version 0.6.3-fake)" in out.getvalue()


def test_validation_reports_an_auth_failure_and_sends_the_key_only_in_the_header(catalog: Catalog, tmp_path: Path) -> None:
    server = FakeOpenAI(key=SECRET)
    try:
        sink = RecordingSink()
        out = io.StringIO()
        # Marked cloud by the owner, so the key matters and AI must be on.
        profile = add_profile(spec(base_url=server.base_url, cloud_override=True), catalog=catalog, sink=sink)
        bad = validate(profile, secret="sk-wrong", ai=AiConfig(enabled=True), catalog=catalog, sink=sink, stream=out)
        assert not bad.ok and bad.message.startswith("authentication failed (HTTP 401)")
        assert [p for _m, p, _h, _b in server.requests] == ["/v1/models"], "nothing more is asked after a 401"
        good = validate(profile, secret=SECRET, ai=AiConfig(enabled=True), catalog=catalog, sink=sink, stream=out)
        assert good.ok and good.capabilities == {"text": "ok", "vision": "declared"}
        assert all(h.get("Authorization") == f"Bearer {SECRET}" for _m, _p, h, _b in server.requests[1:] if _p != "/version")
        assert all(SECRET.encode() not in b for _m, _p, _h, b in server.requests), "the key is never in a body"
        text = out.getvalue() + json.dumps(sink.events) + json.dumps([v.__dict__ for v in (catalog.last_ai_validation(profile.id),)])
        assert SECRET not in text and "sk-wrong" not in text
        assert_no_secret_under(tmp_path)
    finally:
        server.stop()


def test_validation_marks_a_missing_capability_and_an_unknown_model(catalog: Catalog) -> None:
    sink = RecordingSink()
    server = FakeOpenAI(embeddings=False)
    try:
        profile = add_profile(spec(base_url=server.base_url, capabilities=("text", "embeddings")), catalog=catalog, sink=sink)
        result = validate(profile, secret=None, ai=AiConfig(), catalog=catalog, sink=sink)
        assert not result.ok and result.capabilities == {"text": "ok", "embeddings": "missing"}
        assert "embeddings: HTTP 404 This model does not support embeddings" in result.message
    finally:
        server.stop()
    server = FakeOpenAI(model_known=False)
    try:
        profile = add_profile(spec("other", base_url=server.base_url, capabilities=("text",)), catalog=catalog, sink=sink)
        result = validate(profile, secret=None, ai=AiConfig(), catalog=catalog, sink=sink)
        assert not result.ok and result.capabilities == {"text": "missing"}
        assert "model fake-model is not in the server's listing" in result.message and "does not exist" in result.message
    finally:
        server.stop()


class RedirectingServer(HTTPServer):
    """A loopback server that answers every request with a 302 to `target` and records what it saw."""

    def __init__(self, target: str) -> None:
        super().__init__(("127.0.0.1", 0), _RedirectHandler)
        self.target = target
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/v1"

    def stop(self) -> None:
        self.shutdown()
        self.server_close()


class _RedirectHandler(BaseHTTPRequestHandler):
    server: RedirectingServer

    def log_message(self, *args) -> None:  # noqa: D401 - quiet
        return

    def _redirect(self) -> None:
        self.server.requests.append((self.command, self.path, dict(self.headers.items())))
        self.send_response(302)
        self.send_header("Location", self.server.target + self.path.rsplit("/", 1)[-1])
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = _redirect
    do_POST = _redirect


def test_validation_follows_no_redirect_and_sends_the_key_to_no_other_origin(catalog: Catalog, tmp_path: Path) -> None:
    """A local endpoint that redirects elsewhere (even to another loopback port) is a recorded failure through the real transport."""
    elsewhere = FakeOpenAI()
    redirecting = RedirectingServer(elsewhere.base_url + "/")
    try:
        sink = RecordingSink()
        out = io.StringIO()
        profile = add_profile(spec(base_url=redirecting.base_url, capabilities=("text", "embeddings")), catalog=catalog, sink=sink)
        result = validate(profile, secret=SECRET, ai=AiConfig(enabled=False), catalog=catalog, sink=sink, stream=out)
        assert not result.ok and result.checked
        assert "HTTP 302 redirecting to" in result.message and "follows no redirect" in result.message
        assert result.capabilities == {"text": "missing", "embeddings": "missing"}
        assert elsewhere.requests == [], "the redirect target received nothing, with or without the key"
        assert [p for _m, p, _h in redirecting.requests] == ["/v1/models", "/version", "/api/version", "/v1/chat/completions", "/v1/embeddings"]
        recorded = catalog.last_ai_validation(profile.id)
        assert recorded is not None and not recorded.ok
        text = out.getvalue() + json.dumps(sink.events)
        assert SECRET not in text
        assert_no_secret_under(tmp_path)
    finally:
        redirecting.stop()
        elsewhere.stop()


def test_the_transport_refuses_a_request_off_the_profile_origin() -> None:
    from photoflow.providers import _Http

    profile = spec(base_url="http://10.0.0.5:8000/v1")
    row = type("Row", (), {"type": profile.type, "base_url": profile.base_url})()
    http = _Http(row, SECRET, lambda req, timeout: (200, {}, b"{}"), 1.0)
    with pytest.raises(ValueError, match="not at the profile's origin"):
        http.call("GET", "http://10.0.0.6:8000/v1/models")
    with pytest.raises(ValueError, match="not at the profile's origin"):
        http.call("GET", "https://10.0.0.5:8000/v1/models")


def test_every_server_controlled_field_is_scrubbed_before_it_is_stored_audited_or_shown(catalog: Catalog, tmp_path: Path) -> None:
    """A server that echoes the key in its version header, version body and error text leaves it in no file, event or line."""
    sink = RecordingSink()
    out = io.StringIO()
    profile = add_profile(spec(base_url="http://10.0.0.5:8000/v1", cloud_override=True, capabilities=("text", "vision")), catalog=catalog, sink=sink)

    def opener(request, timeout):
        path = request.selector
        if path.endswith("/models"):
            return 200, {"openai-version": f"v1-{SECRET}", "server": SECRET}, json.dumps({"data": [{"id": "fake-model"}]}).encode()
        if path.endswith("/version"):
            return 200, {}, json.dumps({"version": f"vllm-{SECRET}"}).encode()
        return 500, {}, json.dumps({"error": {"message": f"boom {SECRET}"}}).encode()

    result = validate(profile, secret=SECRET, ai=AiConfig(enabled=True), catalog=catalog, sink=sink, stream=out, opener=opener)
    assert not result.ok
    assert result.version == "vllm-<redacted>"
    assert "boom <redacted>" in result.message
    recorded = catalog.last_ai_validation(profile.id)
    assert recorded is not None and recorded.version == "vllm-<redacted>"
    surfaces = out.getvalue() + json.dumps(sink.events) + json.dumps(recorded.__dict__, default=str)
    assert SECRET not in surfaces
    with sqlite3.connect(tmp_path / "catalog.sqlite") as db:
        for (name,) in db.execute("select name from sqlite_master where type = 'table'").fetchall():
            for row in db.execute(f"select * from {name}").fetchall():
                assert SECRET not in repr(row), f"the key reached table {name}"
    assert_no_secret_under(tmp_path)


def test_a_key_straddling_the_length_cap_is_still_scrubbed_whole(catalog: Catalog, tmp_path: Path) -> None:
    """Scrubbing runs before any truncation: a key placed across the 200-character cap leaves not one character behind."""
    sink = RecordingSink()
    out = io.StringIO()
    profile = add_profile(spec(base_url="http://10.0.0.5:8000/v1", capabilities=("text",)), catalog=catalog, sink=sink)

    def opener(request, timeout):
        path = request.selector
        if path.endswith("/models"):
            return 200, {"openai-version": "v" * 195 + SECRET}, json.dumps({"data": [{"id": "fake-model"}]}).encode()
        if path.endswith("/version"):
            return 200, {}, json.dumps({"version": "v" * 188 + SECRET}).encode()
        return 500, {}, ("e" * 190 + SECRET).encode()

    result = validate(profile, secret=SECRET, ai=AiConfig(), catalog=catalog, sink=sink, stream=out, opener=opener)
    recorded = catalog.last_ai_validation(profile.id)
    assert recorded is not None
    surfaces = out.getvalue() + json.dumps(sink.events) + json.dumps(recorded.__dict__, default=str) + result.version + result.message
    for n in range(8, len(SECRET) + 1):
        assert SECRET[:n] not in surfaces, f"the first {n} characters of the key survived"
    assert_no_secret_under(tmp_path)


@pytest.mark.parametrize("capabilities", [("vision",), ("face",), ()])
def test_a_failing_endpoint_never_validates_when_no_declared_capability_tests_the_model(catalog: Catalog, capabilities: tuple[str, ...]) -> None:
    """A vision-only, face-only or empty-capability profile against a server answering 500 is a failure, and no image is sent."""
    sink = RecordingSink()
    seen: list[tuple[str, bytes]] = []

    def failing(request, timeout):
        seen.append((request.selector, request.data or b""))
        return 500, {}, json.dumps({"error": {"message": "server error"}}).encode()

    profile = add_profile(spec(f"p{len(capabilities)}", base_url="http://10.0.0.5:8000/v1", capabilities=capabilities), catalog=catalog, sink=sink)
    result = validate(profile, secret=None, ai=AiConfig(), catalog=catalog, sink=sink, opener=failing)
    assert not result.ok
    assert "model listing answered HTTP 500" in result.message
    recorded = catalog.last_ai_validation(profile.id)
    assert recorded is not None and not recorded.ok
    assert all(b"image" not in body.lower() and b"base64" not in body.lower() for _p, body in seen)


def test_a_vision_only_profile_is_checked_by_the_text_ping_and_a_missing_model_fails(catalog: Catalog) -> None:
    """With nothing declared that tests the model, the one-token text ping is the connectivity check."""
    sink = RecordingSink()
    server = FakeOpenAI()
    try:
        profile = add_profile(spec(base_url=server.base_url, capabilities=("vision",)), catalog=catalog, sink=sink)
        result = validate(profile, secret=None, ai=AiConfig(), catalog=catalog, sink=sink)
        assert result.ok and result.capabilities == {"vision": "declared"}
        assert "model answered the text ping" in result.message
        paths = [(m, p) for m, p, _h, _b in server.requests]
        assert ("POST", "/v1/chat/completions") in paths and all(b"image" not in b.lower() for _m, _p, _h, b in server.requests)
    finally:
        server.stop()
    server = FakeOpenAI(model_known=False)
    try:
        profile = add_profile(spec("other", base_url=server.base_url, capabilities=("vision",)), catalog=catalog, sink=sink)
        result = validate(profile, secret=None, ai=AiConfig(), catalog=catalog, sink=sink)
        assert not result.ok
        assert "model fake-model is not in the server's listing" in result.message
        assert ("POST", "/v1/chat/completions") not in [(m, p) for m, p, _h, _b in server.requests], "a listing that already failed is not pinged"
    finally:
        server.stop()


def test_validation_of_an_endpoint_that_does_not_speak_http_is_a_recorded_failure(catalog: Catalog) -> None:
    """A port that answers something other than HTTP (an SSH banner) is a recorded failure, not a crash."""
    import socket

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    stop = threading.Event()

    def serve() -> None:
        while not stop.is_set():
            try:
                listener.settimeout(0.2)
                conn, _addr = listener.accept()
            except (TimeoutError, OSError):
                continue
            with conn:
                conn.sendall(b"SSH-2.0-OpenSSH_9\r\n")

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        sink = RecordingSink()
        profile = add_profile(spec(base_url=f"http://127.0.0.1:{port}/v1"), catalog=catalog, sink=sink)
        result = validate(profile, secret=None, ai=AiConfig(), catalog=catalog, sink=sink, timeout=5.0)
        assert not result.ok and result.message.startswith("could not reach") and "BadStatusLine" in result.message
        assert catalog.last_ai_validation(profile.id) is not None and sink.of("ai.validated")[-1]["ok"] is False
    finally:
        stop.set()
        thread.join(2.0)
        listener.close()


def test_validation_of_an_unreachable_endpoint_is_a_recorded_failure(catalog: Catalog) -> None:
    sink = RecordingSink()
    server = FakeOpenAI()
    url = server.base_url
    server.stop()
    profile = add_profile(spec(base_url=url), catalog=catalog, sink=sink)
    result = validate(profile, secret=None, ai=AiConfig(), catalog=catalog, sink=sink, timeout=2.0)
    assert not result.ok and result.message.startswith("could not reach")
    assert result.capabilities == {"text": "declared", "vision": "declared"}
    assert catalog.last_ai_validation(profile.id) is not None


def test_a_cloud_profile_is_not_validated_with_ai_off_or_without_a_key_and_nothing_is_sent(catalog: Catalog) -> None:
    sink = RecordingSink()
    server = FakeOpenAI(key=SECRET)
    try:
        profile = add_profile(spec("oai", base_url=server.base_url, cloud_override=True), catalog=catalog, sink=sink)
        off = validate(profile, secret=SECRET, ai=AiConfig(enabled=False), catalog=catalog, sink=sink)
        assert not off.ok and not off.checked and "AI is disabled" in off.message
        no_key = validate(profile, secret=None, ai=AiConfig(enabled=True), catalog=catalog, sink=sink)
        assert not no_key.ok and not no_key.checked and "no API key is stored" in no_key.message
        assert server.requests == [], "nothing left for the endpoint"
        assert catalog.last_ai_validation(profile.id) is None, "an unchecked validation is not recorded as a check"
        assert [f["checked"] for f in sink.of("ai.validated")] == [False, False]
    finally:
        server.stop()


def test_an_anthropic_profile_pings_messages_and_has_no_embeddings(catalog: Catalog) -> None:
    """The Anthropic shape: `x-api-key`, `anthropic-version`, `/v1/messages`; embeddings `missing` without a request."""
    seen: list[tuple[str, dict[str, str], bytes]] = []

    def opener(request, timeout):
        seen.append((request.full_url, dict(request.header_items()), request.data or b""))
        if request.full_url.endswith("/v1/models"):
            return 200, {"request-id": "x"}, json.dumps({"data": [{"id": "claude-x"}]}).encode()
        if request.full_url.endswith("/v1/messages"):
            return 200, {}, json.dumps({"content": [{"type": "text", "text": "p"}]}).encode()
        raise AssertionError(f"unexpected request {request.full_url}")

    sink = RecordingSink()
    profile = add_profile(ProfileSpec("claude", "anthropic", "claude-x", "", ("text", "vision", "embeddings")), catalog=catalog, sink=sink)
    result = validate(profile, secret=SECRET, ai=AiConfig(enabled=True), catalog=catalog, sink=sink, opener=opener)
    assert result.capabilities == {"text": "ok", "vision": "declared", "embeddings": "missing"} and not result.ok
    assert [u for u, _h, _b in seen] == ["https://api.anthropic.com/v1/models", "https://api.anthropic.com/v1/messages"]
    headers = seen[1][1]
    assert headers.get("X-api-key") == SECRET and headers.get("Anthropic-version") == "2023-06-01" and "Authorization" not in headers
    assert json.loads(seen[1][2]) == {"model": "claude-x", "max_tokens": 1, "messages": [{"role": "user", "content": "ping"}]}
    assert SECRET not in result.message and SECRET not in json.dumps(sink.events)


# ----------------------------------------------------------------------
# The gate
# ----------------------------------------------------------------------


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("locality", [LOCAL, CLOUD])
@pytest.mark.parametrize("authorized", [False, True])
def test_the_gate_for_every_combination_of_locality_authorization_and_enabled(catalog: Catalog, enabled: bool, locality: str, authorized: bool) -> None:
    sink = RecordingSink()
    base_url = "http://10.0.0.5:8000/v1" if locality == LOCAL else "https://api.openai.com/v1"
    profile = add_profile(spec(base_url=base_url, type="openai" if locality == CLOUD else "openai_compatible"), catalog=catalog, sink=sink)
    if authorized:
        if locality == LOCAL:
            with pytest.raises(ProviderError, match="no authorization is needed"):
                grant_authorization(profile, "thumbnail", via="test", catalog=catalog, sink=sink)
        else:
            grant_authorization(profile, "thumbnail", via="test", catalog=catalog, sink=sink)
    decision = authorize(profile, "caption", "thumbnail", ai=AiConfig(enabled=enabled), catalog=catalog, sink=sink)
    expected = enabled and (locality == LOCAL or authorized)
    assert decision.allowed is expected, decision.reason
    assert decision.locality == locality and decision.task == "caption" and decision.payload_kind == "thumbnail"
    if not enabled:
        assert "AI is disabled" in decision.reason
    elif locality == LOCAL:
        assert decision.reason == "local profile; nothing leaves this machine"
    elif authorized:
        assert decision.reason.startswith("authorized by you on") and decision.authorization_id is not None
    else:
        assert "no authorization recorded for spark to receive thumbnail" in decision.reason
    line = sink.of("ai.authorize")[-1]
    assert line["outcome"] == ("allowed" if expected else "refused") and line["locality"] == locality
    assert line["payload_kind"] == "thumbnail" and line["task"] == "caption" and line["reason"] == decision.reason
    # One kind's authorization covers no other kind.
    if enabled and locality == CLOUD and authorized:
        other = authorize(profile, "caption", "full_image", ai=AiConfig(enabled=True), catalog=catalog, sink=sink)
        assert not other.allowed and "full_image" in other.reason


def test_the_gate_refuses_bad_words_and_a_removed_profile(catalog: Catalog) -> None:
    sink = RecordingSink()
    profile = add_profile(spec("oai", "", type="openai"), catalog=catalog, sink=sink)
    with pytest.raises(ValueError, match="not an AI task"):
        authorize(profile, "paint", "thumbnail", ai=AiConfig(enabled=True), catalog=catalog, sink=sink)
    with pytest.raises(ValueError, match="not a payload kind"):
        authorize(profile, "caption", "video", ai=AiConfig(enabled=True), catalog=catalog, sink=sink)
    grant_authorization(profile, "thumbnail", via="test", catalog=catalog, sink=sink)
    catalog.remove_ai_profile(profile.id)
    gone = authorize(profile, "caption", "thumbnail", ai=AiConfig(enabled=True), catalog=catalog, sink=sink)
    assert not gone.allowed and "no longer exists" in gone.reason


def test_authorizations_are_recorded_with_time_and_wording_listed_and_revocable(catalog: Catalog) -> None:
    sink = RecordingSink()
    out = io.StringIO()
    profile = add_profile(spec("oai", "", type="openai", model="gpt-4o"), catalog=catalog, sink=sink)
    wording = authorization_wording(profile, "thumbnail")
    assert "small JPEG thumbnails" in wording and "api.openai.com" in wording and "gpt-4o" in wording and "photoflow ai revoke oai --kind thumbnail" in wording
    for kind in PAYLOAD_KINDS:
        assert kind in authorization_wording(profile, kind) or kind == "full_image"
    assert "full-size photographs" in authorization_wording(profile, "full_image")
    with pytest.raises(ProviderError, match="not a payload kind"):
        authorization_wording(profile, "video")
    row = grant_authorization(profile, "thumbnail", via="cli", catalog=catalog, sink=sink, stream=out)
    assert row.wording == wording and row.active and row.via == "cli"
    again = grant_authorization(profile, "thumbnail", via="dialog", catalog=catalog, sink=sink)
    assert again.id == row.id, "an active authorization is not doubled"
    assert sink.of("ai.authorized")[0]["wording"] == wording
    status = build_ai_status(ai=AiConfig(enabled=True), catalog=catalog, credentials=NoCredentialStore())
    listing = format_authorizations(status)
    assert listing[0].startswith(f"#{row.id} oai thumbnail: active; granted {row.granted_at} via cli") and listing[1] == f"  wording: {wording}"
    assert authorize(profile, "caption", "thumbnail", ai=AiConfig(enabled=True), catalog=catalog, sink=sink).allowed
    assert revoke_authorization(profile, "thumbnail", via="cli", catalog=catalog, sink=sink, stream=out) == 1
    assert revoke_authorization(profile, "thumbnail", via="cli", catalog=catalog, sink=sink, stream=out) == 0
    assert "had no active authorization" in out.getvalue()
    refused = authorize(profile, "caption", "thumbnail", ai=AiConfig(enabled=True), catalog=catalog, sink=sink)
    assert not refused.allowed, "revoked means refused, with no retry"
    kept = catalog.ai_authorizations()
    assert len(kept) == 1 and kept[0].revoked_at is not None and kept[0].wording == wording
    assert "revoked" in format_authorizations(build_ai_status(ai=AiConfig(enabled=True), catalog=catalog, credentials=NoCredentialStore()))[0]
    assert format_authorizations(build_ai_status(ai=AiConfig(), catalog=Catalog(":memory:"), credentials=NoCredentialStore())) == [
        "authorizations: none recorded"
    ]


# ----------------------------------------------------------------------
# Preferred provider per task
# ----------------------------------------------------------------------


def test_the_per_task_choice_prefers_the_config_then_local_and_never_crosses_to_an_unauthorized_cloud(catalog: Catalog) -> None:
    sink = RecordingSink()
    cloud = add_profile(spec("oai", "", type="openai", capabilities=("text", "vision", "embeddings")), catalog=catalog, sink=sink)
    # Cloud only, nothing authorized: no task may fall back to it.
    for task in TASKS:
        choice = choose_profile(task, ai=AiConfig(enabled=True), catalog=catalog)
        assert choice.profile is None, task
        assert "would need an authorization first" in choice.reason or "no profile declares" in choice.reason or "not downloaded yet" in choice.reason
    local = add_profile(spec("spark", capabilities=("text", "vision")), catalog=catalog, sink=sink)
    assert choose_profile("caption", ai=AiConfig(enabled=True), catalog=catalog).profile == local
    assert choose_profile("search", ai=AiConfig(enabled=True), catalog=catalog).reason == "first local profile with text"
    embed = choose_profile("embed", ai=AiConfig(enabled=True), catalog=catalog)
    assert embed.profile is None and "oai would need an authorization first" in embed.reason
    faces = choose_profile("faces", ai=AiConfig(enabled=True), catalog=catalog)
    assert faces.profile is None and faces.reason == "the built-in face models are not downloaded yet"
    # One authorization makes the cloud profile a fallback for a capability no local profile has.
    grant_authorization(cloud, "metadata", via="test", catalog=catalog, sink=sink)
    embed = choose_profile("embed", ai=AiConfig(enabled=True), catalog=catalog)
    assert embed.profile == cloud and embed.reason == "first cloud profile with embeddings that you authorized"
    assert choose_profile("caption", ai=AiConfig(enabled=True), catalog=catalog).profile == local, "local still wins for caption"
    # The config's word wins, with the reason naming it.
    chosen = choose_profile("caption", ai=AiConfig(enabled=True, preferred={"caption": "oai"}), catalog=catalog)
    assert chosen.profile == cloud and chosen.reason == "configured ([ai.tasks] caption)"
    revoke_authorization(cloud, "metadata", via="test", catalog=catalog, sink=sink)
    chosen = choose_profile("caption", ai=AiConfig(enabled=True, preferred={"caption": "oai"}), catalog=catalog)
    assert chosen.profile == cloud and "no authorization yet, so every call is refused" in chosen.reason
    missing = choose_profile("caption", ai=AiConfig(preferred={"caption": "nobody"}), catalog=catalog)
    assert missing.profile is None and "not a saved profile" in missing.reason
    # Faces never follow a saved choice: an outside or non-face profile named for faces is ignored.
    for name in ("spark", "oai"):
        ignored = choose_profile("faces", ai=AiConfig(preferred={"faces": name}), catalog=catalog)
        assert ignored.profile is None and ignored.reason == "the built-in face models are not downloaded yet"
    with pytest.raises(ValueError, match="not an AI task"):
        choose_profile("paint", ai=AiConfig(), catalog=catalog)


# ----------------------------------------------------------------------
# Status, the dashboard line and the view model
# ----------------------------------------------------------------------


def test_status_lines_say_off_local_or_cloud_authorized_and_name_the_credential_store(catalog: Catalog, tmp_path: Path) -> None:
    sink = RecordingSink()
    store = EncryptedFileStore(tmp_path / "ai.enc")
    off = build_ai_status(ai=AiConfig(), catalog=catalog, credentials=store)
    assert ai_summary_line(off).startswith("AI: off") and not off.cloud_authorized
    lines = format_ai_status(off)
    assert lines[1].startswith("credentials: encrypted file") and "fallback is in use" in lines[2] and lines[3].startswith("profiles: none")
    on_empty = build_ai_status(ai=AiConfig(enabled=True), catalog=catalog, credentials=store)
    assert ai_summary_line(on_empty) == "AI: on, no usable profile (add a local profile, or authorize a cloud one)"
    local = add_profile(spec(), catalog=catalog, sink=sink)
    on_local = build_ai_status(ai=AiConfig(enabled=True), catalog=catalog, credentials=store)
    assert ai_summary_line(on_local) == "AI: local (1 local profile(s); nothing leaves this machine)"
    cloud = add_profile(spec("oai", "", type="openai"), catalog=catalog, sink=sink)
    store.set("oai", SECRET)
    grant_authorization(cloud, "metadata", via="test", catalog=catalog, sink=sink)
    grant_authorization(cloud, "thumbnail", via="test", catalog=catalog, sink=sink)
    status = build_ai_status(ai=AiConfig(enabled=True, preferred={"caption": "spark"}), catalog=catalog, credentials=store)
    assert ai_summary_line(status) == "AI: cloud authorized: oai (metadata, thumbnail)"
    text = "\n".join(format_ai_status(status))
    assert "profile spark: openai_compatible, model fake-model, http://10.0.0.5:8000/v1, local; capabilities text, vision; key not stored" in text
    assert "profile oai: openai, model fake-model, https://api.openai.com/v1, cloud; capabilities text, vision; key stored" in text
    assert "  authorized to receive: metadata, thumbnail" in text and "task caption: spark (local); configured ([ai.tasks] caption)" in text
    assert SECRET not in text
    with_keyring = build_ai_status(ai=AiConfig(enabled=True), catalog=catalog, credentials=KeyringStore(FakeKeyring()))
    assert format_ai_status(with_keyring)[1] == "credentials: OS keyring (FakeKeyring)" and "fallback" not in format_ai_status(with_keyring)[2]
    # The dashboard line.
    assert_no_secret_under(tmp_path)
    config = cli.Config(
        accounts=(AccountRef(name="personal", apple_id="p@example.invalid", session_dir=tmp_path / "s"),),
        period=cli.PeriodConfig(timezone="UTC", book_year_start_month=4, book_year_start_day=1, default="last-month"),
        staging_root=tmp_path / "staging", catalog_path=tmp_path / "catalog.sqlite", audit_log_dir=tmp_path / "audit",
        ai=AiConfig(enabled=True),
    )
    assert build_dashboard(config, catalog).ai_line == "AI: cloud authorized: oai (metadata, thumbnail)"
    config_off = cli.Config(
        accounts=config.accounts, period=config.period, staging_root=config.staging_root, catalog_path=config.catalog_path,
        audit_log_dir=config.audit_log_dir,
    )
    assert build_dashboard(config_off, catalog).ai_line.startswith("AI: off")


def test_a_request_hides_its_key() -> None:
    request = AiRequest("add", "spark", "openai_compatible", "m", "http://10.0.0.5:8000/v1", "text,vision", False, secret=f"{SECRET}")
    assert request.secret == SECRET and request.label == "ai add spark (openai_compatible, m)"
    assert SECRET not in repr(request) and SECRET not in request.label
    assert request == AiRequest("add", "spark", "openai_compatible", "m", "http://10.0.0.5:8000/v1", "text,vision", False, None, "other"), "the key is not part of equality"
    assert AiRequest("authorize", "oai", kind="thumbnail").label == "ai authorize oai --kind thumbnail"
    assert AiRequest("validate", "oai").label == "ai validate oai"


# ----------------------------------------------------------------------
# The config table and the console
# ----------------------------------------------------------------------


def write_config(tmp_path: Path, ai_table: str = "") -> Path:
    path = tmp_path / "config.toml"
    path.write_text(
        f'''
[paths]
staging_root = "{(tmp_path / 'staging').as_posix()}"
catalog = "{(tmp_path / 'catalog.sqlite').as_posix()}"
audit_log_dir = "{(tmp_path / 'logs').as_posix()}"
[period]
timezone = "America/Chicago"
{ai_table}
[[accounts]]
name = "personal"
apple_id = "p@example.invalid"
session_dir = "{(tmp_path / 's').as_posix()}"
''',
        encoding="utf-8",
    )
    return path


def test_the_ai_config_table_defaults_to_off_and_refuses_keys_and_unknown_tasks(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path))
    assert config.ai == AiConfig() and config.ai.enabled is False and config.ai_credentials_file is None
    config = load_config(write_config(tmp_path, '[ai]\nenabled = true\ncredentials_file = "C:\\\\photoflow\\\\ai.enc"\n[ai.tasks]\ncaption = "spark"\nsearch = "oai"\n'))
    assert config.ai.enabled is True and dict(config.ai.preferred) == {"caption": "spark", "search": "oai"}
    assert config.ai_credentials_file is not None and config.ai_credentials_file.name == "ai.enc"
    with pytest.raises(ConfigError, match="has no key 'api_key'; profiles and keys are not config"):
        load_config(write_config(tmp_path, '[ai]\napi_key = "sk-x"\n'))
    with pytest.raises(ConfigError, match="has no task 'paint'"):
        load_config(write_config(tmp_path, '[ai.tasks]\npaint = "x"\n'))
    with pytest.raises(ConfigError, match="enabled must be true or false"):
        load_config(write_config(tmp_path, '[ai]\nenabled = "yes"\n'))
    with pytest.raises(ConfigError, match="must be a profile name"):
        load_config(write_config(tmp_path, '[ai.tasks]\ncaption = 3\n'))


def test_every_ai_subcommand_through_main_with_the_exit_codes_the_audit_log_and_no_key_on_disk(tmp_path: Path, monkeypatch) -> None:
    server = FakeOpenAI(key=SECRET)
    try:
        creds = tmp_path / "secrets" / "ai.enc"
        config_path = write_config(tmp_path, f'[ai]\nenabled = true\ncredentials_file = "{creds.as_posix()}"\n[ai.tasks]\ncaption = "spark"\n')
        # No real keyring on this box is read: the fake fail backend forces the documented fallback.
        import photoflow.providers as providers_module

        class Fail:
            priority = 0

        Fail.__module__ = "keyring.backends.fail"
        monkeypatch.setattr(providers_module, "credential_store", lambda backend=None, fallback_path=None: providers_module.EncryptedFileStore(fallback_path))
        monkeypatch.setattr(cli, "credential_store", providers_module.credential_store)
        base = ["--config", str(config_path), "ai"]

        def run(*args, stdin: str | None = None) -> tuple[int, str]:
            out = io.StringIO()
            if stdin is not None:
                monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
            code = main([*base, *args], stream=out)
            return code, out.getvalue()

        code, text = run("add", "spark", "--type", "openai_compatible", "--model", "fake-model", "--base-url", "http://10.0.0.5:8000/v1", "--capabilities", "text,vision")
        assert code == ExitCode.OK and "added profile spark" in text and "local" in text
        code, text = run("add", "oai", "--type", "openai_compatible", "--model", "fake-model", "--base-url", server.base_url, "--cloud", "--capabilities", "text,vision", "--key-stdin", stdin=f"{SECRET}\n")
        assert code == ExitCode.OK and "key for oai stored in the encrypted file" in text
        code, text = run("add", "oai", "--type", "openai", "--model", "m")
        assert code == ExitCode.CONFIG_ERROR and "already exists" in text
        # The key from the environment, never the command line.
        monkeypatch.setenv("PHOTOFLOW_AI_KEY_OAI", "sk-from-env-" + "e" * 20)
        code, text = run("set-key", "oai")
        assert code == ExitCode.OK and "stored" in text
        monkeypatch.delenv("PHOTOFLOW_AI_KEY_OAI")
        code, text = run("set-key", "oai")
        assert code == ExitCode.CONFIG_ERROR and "pipe it with --key-stdin or set PHOTOFLOW_AI_KEY_OAI" in text
        code, text = run("set-key", "oai", "--key-stdin", stdin=f"{SECRET}\n")
        assert code == ExitCode.OK
        code, text = run("set-key", "nobody", "--key-stdin", stdin="x\n")
        assert code == ExitCode.CONFIG_ERROR and "no AI profile named 'nobody'" in text

        code, text = run("validate", "oai")
        assert code == ExitCode.OK and "validate oai: ok" in text and "text: ok" in text
        code, text = run("validate", "spark")
        assert code == ExitCode.INCOMPLETE and "could not reach" in text

        code, text = run("authorize", "oai", "--kind", "thumbnail")
        assert code == ExitCode.CONFIG_ERROR and "What would be transmitted" in text and "rerun with --yes" in text
        code, text = run("authorize", "oai", "--kind", "thumbnail", "--yes")
        assert code == ExitCode.OK and "authorized oai to receive thumbnail" in text
        code, text = run("authorize", "spark", "--kind", "thumbnail", "--yes")
        assert code == ExitCode.CONFIG_ERROR and "local profile" in text
        code, text = run("authorizations")
        assert code == ExitCode.OK and "#1 oai thumbnail: active" in text and "wording: PhotoFlow will transmit small JPEG thumbnails" in text
        code, text = run("status")
        assert code == ExitCode.OK
        assert "AI: cloud authorized: oai (thumbnail)" in text and "credentials: encrypted file" in text
        assert "task caption: spark (local); configured ([ai.tasks] caption)" in text and "key stored" in text
        code, text = run("revoke", "oai", "--kind", "thumbnail")
        assert code == ExitCode.OK and "revoked oai for thumbnail" in text
        code, text = run()
        assert code == ExitCode.OK and "AI: local (1 local profile(s)" in text
        code, text = run("remove", "oai")
        assert code == ExitCode.OK and "removed profile oai and its stored key" in text

        # The audit log carries every action and never a key; nor does any file under the tmp root.
        log = (tmp_path / "logs" / "photoflow.jsonl").read_text()
        events = [json.loads(line)["event"] for line in log.splitlines()]
        assert events == [
            "ai.profile.added", "ai.profile.added", "ai.credential.set", "ai.credential.set", "ai.credential.set",
            "ai.validated", "ai.validated", "ai.authorized", "ai.revoked", "ai.profile.removed",
        ]
        assert_no_secret_under(tmp_path)
        assert "sk-from-env-" not in log and "sk-from-env-" not in (tmp_path / "catalog.sqlite").read_bytes().decode("latin-1")
        # The config still holds only the task's profile name.
        assert "spark" in config_path.read_text() and SECRET not in config_path.read_text()
    finally:
        server.stop()


def test_the_authorize_prompt_takes_yes_at_a_terminal_and_anything_else_records_nothing(tmp_path: Path) -> None:
    sink = RecordingSink()
    config = load_config(write_config(tmp_path, "[ai]\nenabled = true\n"))
    with Catalog(config.catalog_path) as catalog:
        add_profile(spec("oai", "", type="openai"), catalog=catalog, sink=sink)
        out = io.StringIO()
        status = cli.run_ai_command(
            config, action="authorize", name="oai", kind="metadata", sink=sink, index=catalog, stream=out,
            credentials=EncryptedFileStore(tmp_path / "ai.enc"), interactive=True, stdin=io.StringIO("no\n"),
        )
        assert status == RunStatus.OK and "not authorized; nothing recorded" in out.getvalue() and catalog.ai_authorizations() == []
        status = cli.run_ai_command(
            config, action="authorize", name="oai", kind="metadata", sink=sink, index=catalog, stream=out,
            credentials=EncryptedFileStore(tmp_path / "ai.enc"), interactive=True, stdin=io.StringIO("yes\n"),
        )
        assert status == RunStatus.OK and len(catalog.ai_authorizations()) == 1
        with pytest.raises(ConfigError, match="needs --kind"):
            cli.run_ai_command(config, action="revoke", name="oai", kind=None, sink=sink, index=catalog, stream=out, credentials=EncryptedFileStore(tmp_path / "ai.enc"))
