import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = ROOT / ".github" / "workflows"
CANDIDATE_WORKFLOW = WORKFLOW_DIR / "candidate-windows.yml"
SCRIPT = ROOT / "tools" / "build_windows_artifact.ps1"
SPEC = ROOT / "photoflow.spec"


def _candidate_workflow_violations(text: str) -> list[str]:
    checks = {
        "write permission": r"(?im)^\s*[a-z-]+\s*:\s*write\s*(?:#.*)?$",
        "write-all permission": r"(?im)^\s*permissions\s*:\s*(?:write-all|\{[^}]*:\s*write\b)",
        "GitHub release action": r"(?im)^\s*uses\s*:\s*[^\r\n#]*release",
        "GitHub release command": r"(?i)\bgh\s+release\b",
        "tag creation or mutation": r"(?im)\bgit\s+(?:tag\b|push\b[^\r\n]*(?:--tags\b|refs/tags/))",
    }
    return [name for name, pattern in checks.items() if re.search(pattern, text)]


def _is_pull_request_workflow(text: str) -> bool:
    """Recognize block and inline GitHub Actions pull_request triggers."""
    return bool(
        re.search(r"(?im)^\s*pull_request\s*:\s*(?:$|\[|\{)", text)
        or re.search(
            r"(?im)^\s*(?:on|['\"]on['\"])\s*:\s*\[[^\]]*\bpull_request\b",
            text,
        )
        or re.search(
            r"(?im)^\s*(?:on|['\"]on['\"])\s*:\s*pull_request\s*$",
            text,
        )
    )


def _pull_request_workflows() -> list[Path]:
    workflows = sorted((*WORKFLOW_DIR.glob("*.yml"), *WORKFLOW_DIR.glob("*.yaml")))
    return [
        workflow
        for workflow in workflows
        if _is_pull_request_workflow(workflow.read_text(encoding="utf-8"))
    ]


def test_all_pull_request_workflows_are_read_only_and_nonpublishing() -> None:
    workflows = _pull_request_workflows()
    assert workflows, "no pull_request workflow was discovered"

    for workflow in workflows:
        text = workflow.read_text(encoding="utf-8")
        assert re.search(r"(?im)^\s*permissions\s*:\s*$", text), workflow
        assert re.search(r"(?im)^\s*contents\s*:\s*read\s*(?:#.*)?$", text), workflow
        assert not _candidate_workflow_violations(text), workflow


def test_safety_check_rejects_each_forbidden_capability() -> None:
    dangerous_examples = (
        "permissions:\n  contents: write\n",
        "permissions: write-all\n",
        "permissions: {contents: write}\n",
        "uses: softprops/action-gh-release@v2\n",
        "uses: actions/create-release@v1\n",
        "run: gh release create v1.0.0\n",
        "run: git tag v1.0.0\n",
        "run: git push --tags\n",
        "run: git push origin refs/tags/v1.0.0\n",
    )
    for example in dangerous_examples:
        assert _candidate_workflow_violations(example), example


def test_candidate_workflow_uses_build_script_contract() -> None:
    assert CANDIDATE_WORKFLOW.is_file(), f"missing workflow: {CANDIDATE_WORKFLOW}"

    text = CANDIDATE_WORKFLOW.read_text(encoding="utf-8")
    assert "tools/build_windows_artifact.ps1" in text.replace("\\", "/")
    for parameter in ("ExpectedSha", "Repository", "RunId", "RunAttempt"):
        assert f"-{parameter}" in text


def test_build_script_enforces_onefile_identity_and_self_test_contract() -> None:
    assert SCRIPT.is_file(), f"missing build script: {SCRIPT}"

    text = SCRIPT.read_text(encoding="utf-8")
    required = (
        "git rev-parse HEAD",
        "dist",
        "PhotoFlow.exe",
        "PathType Container",
        "ReadToEndAsync",
        "WaitForExit(120000)",
        "--self-test",
        'Write-Host "Self-test stdout:"',
        'Write-Host "Self-test stderr:"',
        'Get-Content -LiteralPath $ReportPath -Raw | Write-Host',
        "ConvertFrom-Json",
        "duration_ms",
        "Get-FileHash",
        "ToLowerInvariant",
        "Mode",
    )
    for value in required:
        assert value in text

    retired = (
        "_internal",
        "READ-ME FIRST.txt",
        "Candidate only, not a release",
        "Compress-Archive",
    )
    for value in retired:
        assert value not in text


def test_spec_builds_onefile_with_internal_resources_and_no_upx() -> None:
    assert SPEC.is_file(), f"missing PyInstaller spec: {SPEC}"

    text = SPEC.read_text(encoding="utf-8")
    assert "COLLECT(" not in text
    assert "a.binaries" in text
    assert "a.datas" in text
    assert "exclude_binaries=False" in text
    assert "upx=False" in text
    assert "collect_submodules('photoflow')" in text
    assert "('third_party', 'third_party')" in text
    assert "('config/config.example.toml', 'config')" in text
    assert "('NOTICE.md', '.')" in text
