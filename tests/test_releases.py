import io
import json
from urllib.error import URLError

import pytest

from photoflow import releases


@pytest.mark.parametrize(("current", "tag", "expected"), [
    ("0.7.1", "v0.7.2", "v0.7.2"),
    ("0.7.2", "v0.7.2", None),
    ("0.8.0", "v0.7.2", None),
    ("0.7.1.dev1", "v0.7.2", None),
    ("0.9.9", "v0.10.0", "v0.10.0"),
])
def test_release_comparison(monkeypatch, current, tag, expected):
    body = json.dumps({"tag_name": tag, "draft": False, "prerelease": False}).encode()
    monkeypatch.setattr(releases.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(body))
    assert releases.newer_release(current) == expected


def test_bad_json_and_network_failure(monkeypatch):
    monkeypatch.setattr(releases.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(b"bad"))
    assert releases.newer_release("1.0.0") is None
    def fail(*args, **kwargs):
        raise URLError("offline")
    monkeypatch.setattr(releases.urllib.request, "urlopen", fail)
    assert releases.newer_release("1.0.0") is None
