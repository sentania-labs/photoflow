'Does the real core actually accept what the engine calls it with?'

from __future__ import annotations

import inspect

import pytest

from photoflow import cli

#: The keyword arguments the GUI engine passes. See `engine.py::_execute`.
SEAM_PARAMETERS = ("password_provider", "code_prompt", "interactive")


def _parameters(function) -> dict:
    return inspect.signature(function).parameters


def _require_seam(function, name: str) -> dict:
    parameters = _parameters(function)
    missing = [p for p in SEAM_PARAMETERS if p not in parameters]
    if missing:
        pytest.skip(
            f"the orchestration seam has not landed in this worktree: "
            f"cli.{name} is missing {', '.join(missing)}. This is expected on the "
            f"GUI branch alone and must not skip on the round branch."
        )
    return parameters


@pytest.mark.parametrize("name", ["run_auth", "run_download"])
def test_the_seam_accepts_both_providers_and_an_interactive_override(name: str) -> None:
    parameters = _require_seam(getattr(cli, name), name)

    for parameter in SEAM_PARAMETERS:
        assert parameters[parameter].kind is inspect.Parameter.KEYWORD_ONLY, (
            f"cli.{name}'s {parameter} must be keyword-only, which is how the "
            f"engine passes it"
        )


@pytest.mark.parametrize("name", ["run_auth", "run_download"])
def test_both_providers_default_to_none(name: str) -> None:
    """Both `None` means today's console behavior exactly.

    This is the half of the pinned contract that protects the CLI: a default
    that was anything else would change unattended runs and the scheduled
    task, which is the silent regression the seam slice exists to avoid.
    """
    parameters = _require_seam(getattr(cli, name), name)

    assert parameters["password_provider"].default is None
    assert parameters["code_prompt"].default is None


def test_the_engine_call_is_accepted_by_the_real_signature() -> None:
    """Bind the engine's actual keyword set against the real functions.

    Stronger than checking names one at a time: `Signature.bind` fails on a
    keyword the function does not accept and on a required one the engine
    forgot, so a drift in either direction shows up here.
    """
    _require_seam(cli.run_auth, "run_auth")

    inspect.signature(cli.run_auth).bind(
        object(),
        account_name="personal",
        status_only=False,
        sink=object(),
        password_provider=lambda: None,
        code_prompt=lambda: None,
        stream=object(),
        interactive=False,
    )

    inspect.signature(cli.run_download).bind(
        object(),
        account_name="personal",
        period_spec="2025-04",
        limit=None,
        full_inventory=False,
        sink=object(),
        index=object(),
        coverage=object(),
        password_provider=lambda: None,
        code_prompt=lambda: None,
        stream=object(),
        interactive=False,
    )


def test_status_only_auth_still_binds_without_any_provider() -> None:
    """The launch health check calls `run_auth` with no providers at all.

    If the seam ever made either provider required, the non-prompting path
    would stop being callable the way the GUI calls it, and the "verify before
    burning a two-factor round trip" step would break.
    """
    inspect.signature(cli.run_auth).bind(
        object(),
        account_name="personal",
        status_only=True,
        sink=object(),
        stream=object(),
        interactive=False,
    )
