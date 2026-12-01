from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = ROOT / ".github" / "workflows"
TAG_PATTERN = "v[0-9]+.[0-9]+.[0-9]+"


def load(name):
    path = WORKFLOW_DIR / name
    assert path.is_file(), f"missing workflow {name}"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def triggers(workflow):
    # PyYAML (YAML 1.1) reads the bare key `on` as the boolean True.
    return workflow["on"] if "on" in workflow else workflow[True]


def steps(workflow):
    return [step for job in workflow["jobs"].values() for step in job["steps"]]


def test_release_triggers_on_version_tags_and_not_on_branch_pushes():
    on = triggers(load("release.yml"))
    assert on["push"]["tags"] == [TAG_PATTERN]
    assert "branches" not in on["push"]
    assert "branches-ignore" not in on["push"]


def test_release_step_order():
    names = [step["name"] for step in steps(load("release.yml"))]
    order = [
        "Validate Tag",
        "Duplicate Check",
        "Stamp Version From Tag",
        "Install dependencies",
        "Build and Verify",
        "Clean Tree Guard",
        "Release and Publish",
        "Verify Published Asset",
    ]
    assert [names.index(name) for name in order] == sorted(names.index(name) for name in order)


def test_release_actions_are_pinned_to_commit_shas():
    for step in steps(load("release.yml")):
        if "uses" in step:
            ref = step["uses"].rsplit("@", 1)[1]
            assert len(ref) == 40 and all(c in "0123456789abcdef" for c in ref), step["uses"]


def test_release_run_steps_name_their_shell():
    for step in steps(load("release.yml")):
        if "run" in step:
            assert "shell" in step, f"step {step['name']!r} has no explicit shell"


def test_pr_ci_has_no_version_bump_step():
    for step in steps(load("test.yml")):
        assert "version bump" not in step.get("name", "").lower()


def test_release_workflow_ignores_build_artifacts():
    gitignore_path = ROOT / ".gitignore"
    assert gitignore_path.is_file(), "missing .gitignore"

    with open(gitignore_path, 'r', encoding='utf-8') as f:
        ignored_lines = {line.strip() for line in f if line.strip() and not line.startswith('#')}

    expected_ignores = {
        'self-test-report.json',
        'release-notes.md',
        'dl_dir/'
    }

    for expected in expected_ignores:
        assert expected in ignored_lines, f"{expected} must be in .gitignore to satisfy Clean Tree Guard"
