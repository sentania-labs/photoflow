"""The acceptance gate itself, and proof that it has teeth.

`tools/diagnose_acceptance.py` is wired into both Windows workflows as a
blocking step, and a gate nobody exercises can rot into a no-op without anyone
noticing. Two tests verify that the controlled source passes and an
authentication-only run fails by name.

The second test is load-bearing. File existence is not the bar, and a check
that passes an `auth.failed`-only artifact would certify exactly the misleading
outcome this change exists to stop.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load_acceptance():
    spec = importlib.util.spec_from_file_location(
        "diagnose_acceptance", ROOT / "tools" / "diagnose_acceptance.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_controlled_source_passes_acceptance() -> None:
    assert load_acceptance().check() == []


def test_an_authentication_only_run_fails_acceptance(monkeypatch: pytest.MonkeyPatch) -> None:
    from photoflow.icloud.adapter import MFARequired

    acceptance = load_acceptance()

    def needs_a_human():
        raise MFARequired

    # Refused at the seam the check itself installs, so the run reaches
    # `auth.failed` and stops. That is section 3's reproduction in miniature:
    # a file exists, it is one record long, and it answers nothing.
    monkeypatch.setattr(acceptance, "_controlled_source", needs_a_human)

    failures = acceptance.check()
    assert failures, "an authentication-only artifact passed the acceptance gate"
    assert any("authentication-only" in line for line in failures), failures


@pytest.mark.parametrize("workflow", ["candidate-windows.yml", "release.yml"])
def test_the_gate_is_wired_into_the_windows_workflows(workflow: str) -> None:
    # The acceptance check is a gate only when it is a step in the workflow
    # that builds the executable. Cover both the candidate and release builds.
    text = (ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8")
    assert "tools/diagnose_acceptance.py" in text.replace("\\", "/")
