"""Unit tests for GitHub Actions workflow job timeouts and security invariants."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

WORKFLOWS_DIR = Path(__file__).resolve().parents[1] / ".github" / "workflows"
SHA_PIN_RE = re.compile(r"^[^@]+@[0-9a-f]{40}$")


def _load_workflows() -> list[tuple[Path, dict]]:
    paths = sorted(WORKFLOWS_DIR.glob("*.yml"))
    assert paths, f"No workflow YAML files found in {WORKFLOWS_DIR}"
    return [(path, yaml.safe_load(path.read_text(encoding="utf-8"))) for path in paths]


def test_every_workflow_job_has_valid_timeout_minutes() -> None:
    """Every job in every workflow must define timeout-minutes as an int in [1, 60]."""
    for path, data in _load_workflows():
        jobs = data.get("jobs", {})
        assert isinstance(jobs, dict) and jobs, f"{path.name} has no jobs"
        for job_name, job in jobs.items():
            assert isinstance(job, dict), f"{path.name}:{job_name} must be a mapping"
            timeout = job.get("timeout-minutes")
            assert isinstance(timeout, int) and not isinstance(timeout, bool), (
                f"{path.name}:{job_name} must define integer timeout-minutes, got {timeout!r}"
            )
            assert 1 <= timeout <= 60, (
                f"{path.name}:{job_name} timeout-minutes={timeout} outside [1, 60]"
            )


def test_every_workflow_declares_top_level_permissions() -> None:
    """Every workflow must declare top-level permissions."""
    for path, data in _load_workflows():
        assert "permissions" in data, f"{path.name} must declare top-level permissions"
        assert isinstance(data["permissions"], dict), (
            f"{path.name} top-level permissions must be a mapping"
        )


def test_every_workflow_uses_step_pins_commit_sha() -> None:
    """Every step with 'uses' must pin a 40-char hex commit SHA."""
    for path, data in _load_workflows():
        jobs = data.get("jobs", {})
        for job_name, job in jobs.items():
            for idx, step in enumerate(job.get("steps", [])):
                uses = step.get("uses")
                if uses is not None:
                    assert SHA_PIN_RE.match(uses), (
                        f"{path.name}:{job_name} step[{idx}] uses={uses!r} must pin a 40-char hex SHA"
                    )
