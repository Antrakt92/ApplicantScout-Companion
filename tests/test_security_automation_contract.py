from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

from packaging.requirements import Requirement
from packaging.version import Version


REPO_ROOT = Path(__file__).resolve().parents[1]
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$", re.I)


def _read(path: str) -> str:
    return (REPO_ROOT / path).read_text(encoding="utf-8")


def test_codeql_scans_python_with_minimum_explicit_permissions_and_pinned_actions():
    workflow = _read(".github/workflows/codeql.yml")

    assert "languages: python" in workflow
    assert "security-events: write" in workflow
    assert "contents: read" in workflow
    assert "contents: write" not in workflow
    assert "actions: write" not in workflow
    assert "pull-requests: write" not in workflow
    assert re.search(r"(?m)^  push:\n    branches: \[main\]\s*$", workflow)
    assert re.search(r"(?m)^  pull_request:\n    branches: \[main\]\s*$", workflow)
    assert re.search(r"(?m)^  schedule:\n    - cron: '[^']+'\s*$", workflow)

    action_refs = re.findall(r"(?m)^\s*uses:\s*([^@\s]+)@([^\s#]+)", workflow)
    assert [action for action, _ref in action_refs] == [
        "actions/checkout",
        "github/codeql-action/init",
        "github/codeql-action/analyze",
    ]
    for action, ref in action_refs:
        assert _FULL_SHA.fullmatch(ref), f"{action} must be pinned to a full commit SHA"
    assert action_refs[1][1] == action_refs[2][1], (
        "CodeQL init and analyze must use the same release commit"
    )


def test_dependabot_covers_python_and_github_actions_on_a_bounded_schedule():
    config = _read(".github/dependabot.yml")

    assert config.count('package-ecosystem: "pip"') == 1
    assert config.count('package-ecosystem: "github-actions"') == 1
    assert config.count('directory: "/"') == 2
    assert config.count('interval: "weekly"') == 2
    assert config.count("open-pull-requests-limit: 1") == 1
    assert config.count("open-pull-requests-limit: 2") == 1
    assert "cooldown:" not in config
    assert "python-dependencies:" in config
    assert "codeql-actions:" in config
    assert '          - "github/codeql-action/*"' in config
    assert "workflow-actions:" in config
    assert config.index("codeql-actions:") < config.index("workflow-actions:")
    assert config.count('          - "*"') == 2


def test_security_policy_documents_python_and_lua_coverage_boundary():
    policy = _read("SECURITY.md")

    assert "CodeQL" in policy
    assert "Python" in policy
    assert "Lua" in policy
    assert "does not support Lua" in policy
    assert "ApplicantScout-Addon" in policy


def test_screenshot_dependencies_do_not_require_pillow():
    project = tomllib.loads(_read("pyproject.toml"))["project"]
    requirements = [
        *project["dependencies"],
        *project["optional-dependencies"]["dev"],
        *(
            line for line in _read("constraints-release.txt").splitlines()
            if line and not line.startswith("#")
        ),
    ]
    for requirement in map(Requirement, requirements):
        assert requirement.name.lower() != "pillow"
        # pyzbar's optional command-line tools pull Pillow back in.
        if requirement.name.lower() == "pyzbar":
            assert "scripts" not in {extra.lower() for extra in requirement.extras}


@pytest.mark.parametrize("package,safe_floor", [
    ("certifi", Version("2026.10.19")),
])
def test_runtime_requires_security_fixed_dependencies(package, safe_floor):
    # Keep source installs and frozen builds above the reviewed advisory floors.
    project = tomllib.loads(_read("pyproject.toml"))["project"]
    requirements = [Requirement(value) for value in project["dependencies"]]
    requirement = next(value for value in requirements if value.name.lower() == package)
    assert any(
        item.operator == ">=" and Version(item.version) >= safe_floor
        for item in requirement.specifier
    ), f"Source installs must require a security-fixed {package} version"

    constraints = [
        Requirement(line)
        for line in _read("constraints-release.txt").splitlines()
        if line and not line.startswith("#")
    ]
    pinned = next(value for value in constraints if value.name.lower() == package)
    assert any(
        item.operator == "==" and Version(item.version) >= safe_floor
        for item in pinned.specifier
    ), f"Release builds must pin a security-fixed {package} version"


def test_dependency_advisories_checks_exact_pins_without_installs_or_write_permissions():
    workflow = _read(".github/workflows/dependency-advisories.yml")
    advisory_job = workflow.split("  submit-release-graph:", 1)[0]
    assert "python scripts/check_dependency_advisories.py" in workflow
    assert "pull_request:" in workflow and "push:" in workflow
    assert "schedule:" in workflow and "workflow_dispatch:" in workflow
    assert "contents: read" in workflow
    assert "persist-credentials: false" in workflow
    assert "timeout-minutes: 10" in workflow
    for forbidden in (": write", "pip install", "secrets.", "continue-on-error", "pull_request_target"):
        assert forbidden not in advisory_job
    for action, ref in re.findall(r"(?m)^\s*uses:\s*([^@\s]+)@([^\s#]+)", workflow):
        assert _FULL_SHA.fullmatch(ref), f"{action} must be pinned to a full commit SHA"
