"""Regression tests for container slimming, CI fail-closed gates, dependency sync, and script hygiene."""

from __future__ import annotations

import ast
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import zipfile

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]

import pytest
import yaml

from scripts import package_release
from tests.test_container_layout import _sent_to_build

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_CI = ROOT / ".github" / "workflows" / "ci.yml"


def _load_ci() -> dict:
    return yaml.safe_load(WORKFLOW_CI.read_text(encoding="utf-8"))


def _extract_healthcheck_python_code() -> str:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    match = re.search(r"^HEALTHCHECK[^\n]*\\\n\s*CMD\s+python\s+-c\s+'([^']+)'", dockerfile, flags=re.MULTILINE)
    assert match, "Dockerfile HEALTHCHECK must run a Python one-liner with single-quoted code"
    return match.group(1)


def test_dockerfile_mounts_uv_and_excludes_curl_and_stale_scripts():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

    # uv must be mounted transiently at build time rather than copied into /bin/ of the final image.
    assert not re.search(r"^COPY\s+--from=ghcr\.io/astral-sh/uv", dockerfile, flags=re.MULTILINE)
    assert re.search(
        r"^RUN\s+--mount=from=ghcr\.io/astral-sh/uv:0\.9\.0,source=/uv,target=/bin/uv\s+\\\n"
        r"\s*--mount=type=cache,target=/root/\.cache/uv\s+\\\n"
        r"[^\n]*uv sync --frozen --no-dev --no-install-project",
        dockerfile,
        flags=re.MULTILINE,
    )

    # curl is removed from apt-get install and HEALTHCHECK.
    install = re.search(r"apt-get install -y --no-install-recommends(.*?)&&", dockerfile, flags=re.DOTALL)
    assert install is not None
    assert "curl" not in install.group(1).split()
    assert "curl" not in dockerfile

    # Only scripts/run_container.py is copied; stale static assets are excluded via .dockerignore.
    assert "COPY scripts/run_container.py ./scripts/run_container.py" in dockerfile
    assert "COPY scripts/ ./scripts/" not in dockerfile
    assert "rm -rf /app/galgame2voice/static" not in dockerfile

    # /app/backgrounds aligns with docker-compose.yml mount and ownership.
    assert re.search(r"mkdir -p [^\n]*/app/backgrounds", dockerfile)
    assert re.search(r"chown -R app:app [^\n]*/app/backgrounds", dockerfile)
    assert re.search(r'^VOLUME\s+\[[^\]]*"/app/backgrounds"[^\]]*\]', dockerfile, flags=re.MULTILINE)


def test_dockerfile_healthcheck_python_probe_behavior():
    code = _extract_healthcheck_python_code()
    status_box = {"code": 200}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(status_box["code"])
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')

        def log_message(self, format, *args):  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{port}/api/health"
        # Even when a container sets HTTP_PROXY for outbound LLM traffic, the loopback probe must succeed.
        env = {**os.environ, "HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1"}
        ok = subprocess.run([sys.executable, "-c", code, url], env=env, capture_output=True, text=True)
        assert ok.returncode == 0, ok.stderr

        status_box["code"] = 500
        fail = subprocess.run([sys.executable, "-c", code, url], env=env, capture_output=True, text=True)
        assert fail.returncode != 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_dockerignore_excludes_static_assets_and_non_container_scripts():
    assert _sent_to_build("galgame2voice/main.py")
    assert _sent_to_build("scripts/run_container.py")
    for excluded in (
        "galgame2voice/static/index.html",
        "galgame2voice/static/assets/index-abc123.js",
        "scripts/package_release.py",
        "scripts/build_windows_portable.py",
        "scripts/tools/build_face_expression_map.py",
        "scripts/g2v_dist/g2v_dist.py",
    ):
        assert not _sent_to_build(excluded), f"{excluded} should be excluded from Docker build context"


def _extract_npm_audit_node_script() -> str:
    steps = _load_ci()["jobs"]["dependency-audit"]["steps"]
    step = next(item for item in steps if item.get("name") == "Frontend dependency audit")
    match = re.search(r"node -e '(.+?)' \"\$RUNNER_TEMP/npm-audit\.json\"", step["run"], flags=re.DOTALL)
    assert match, "Could not locate inline Node.js audit checker in ci.yml"
    return match.group(1)


@pytest.mark.skipif(shutil.which("node") is None, reason="requires node CLI to execute CI audit checker")
@pytest.mark.parametrize(
    ("payload", "expect_ok"),
    [
        ('{"error": {"code": "ENOTFOUND", "summary": "network unreachable"}}', False),
        ('{"auditReportVersion": 2}', False),
        ('{"vulnerabilities": null}', False),
        ('{"vulnerabilities": []}', False),
        ('{"error": {"code": "E503"}, "vulnerabilities": {}}', False),
        ("", False),
        ("not-json", False),
        ('{"auditReportVersion": 2, "vulnerabilities": {}}', True),
        (
            json.dumps(
                {
                    "auditReportVersion": 2,
                    "vulnerabilities": {
                        "picomatch": {
                            "via": [
                                {
                                    "severity": "high",
                                    "title": "picomatch ReDoS",
                                    "url": "https://github.com/advisories/GHSA-fc5q-39xc-vjpf",
                                }
                            ]
                        }
                    },
                }
            ),
            True,
        ),
        (
            json.dumps(
                {
                    "auditReportVersion": 2,
                    "vulnerabilities": {
                        "demo": {
                            "via": [
                                {
                                    "severity": "moderate",
                                    "title": "moderate advisory",
                                    "url": "https://github.com/advisories/GHSA-0000-0000-0001",
                                }
                            ]
                        }
                    },
                }
            ),
            True,
        ),
        (
            json.dumps(
                {
                    "auditReportVersion": 2,
                    "vulnerabilities": {
                        "evil-pkg": {
                            "via": [
                                {
                                    "severity": "high",
                                    "title": "arbitrary code execution",
                                    "url": "https://github.com/advisories/GHSA-9999-9999-9999",
                                }
                            ]
                        }
                    },
                }
            ),
            False,
        ),
    ],
)
def test_ci_npm_audit_gate_fails_closed_on_errors_and_bad_advisories(tmp_path: Path, payload: str, expect_ok: bool):
    script = _extract_npm_audit_node_script()
    report_file = tmp_path / "npm-audit.json"
    report_file.write_text(payload, encoding="utf-8")
    result = subprocess.run(["node", "-e", script, str(report_file)], capture_output=True, text=True)
    if expect_ok:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0, f"expected failure for payload={payload!r}, got stdout={result.stdout!r}"


def test_ci_setup_node_enables_npm_cache_only_where_npm_ci_runs():
    jobs = _load_ci()["jobs"]
    for job_name, job in jobs.items():
        steps = job.get("steps") or []
        runs_npm_ci = any("npm ci" in str(step.get("run") or "") for step in steps)
        for step in steps:
            if str(step.get("uses") or "").startswith("actions/setup-node@"):
                options = step.get("with") or {}
                if runs_npm_ci:
                    assert options.get("cache") == "npm", f"{job_name} runs npm ci and should keep cache: npm"
                else:
                    assert "cache" not in options, f"{job_name} never runs npm ci and should not set cache: npm"
                    assert "cache-dependency-path" not in options, job_name


def test_ci_coverage_leg_omits_noop_serial_pass_while_all_serial_tests_are_wall_clock():
    steps = _load_ci()["jobs"]["lint-and-test"]["steps"]
    cov_step = next(item for item in steps if item.get("name") == "Run test suite with coverage")
    assert "--cov-append" not in cov_step["run"]
    assert "-m serial" not in cov_step["run"]

    # Guard the assumption: if a non-wall_clock @pytest.mark.serial test is ever added,
    # the coverage leg will need a `-m "serial and not wall_clock"` pass again.
    unpaired_serial = []
    for path in sorted((ROOT / "tests").glob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            markers = set()
            for dec in node.decorator_list:
                target = dec.func if isinstance(dec, ast.Call) else dec
                if (
                    isinstance(target, ast.Attribute)
                    and isinstance(target.value, ast.Attribute)
                    and isinstance(target.value.value, ast.Name)
                    and target.value.value.id == "pytest"
                    and target.value.attr == "mark"
                ):
                    markers.add(target.attr)
            if "serial" in markers and "wall_clock" not in markers:
                unpaired_serial.append(f"{path.name}:{node.name}")
    assert unpaired_serial == [], f"Non-wall_clock serial tests require a coverage serial pass: {unpaired_serial}"


def test_requirements_dev_matches_pyproject_dev_extra():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pyproject_dev = set(pyproject["project"]["optional-dependencies"]["dev"])
    req_lines = [
        line.strip()
        for line in (ROOT / "requirements-dev.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#") and not line.strip().startswith("-r ")
    ]
    assert set(req_lines) == pyproject_dev


def test_mypy_config_enables_explicit_package_bases(tmp_path: Path):
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["tool"]["mypy"]["explicit_package_bases"] is True

    # Before explicit_package_bases=true, mypy exited 2 on duplicate module mapping
    # ("package_release" vs "scripts.package_release") whenever package_release was
    # checked alongside a caller importing scripts.package_release.
    dup_check = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--cache-dir",
            str(tmp_path / "mypy-cache-dup"),
            "scripts/package_release.py",
            "scripts/build_windows_portable.py",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert "Source file found twice" not in dup_check.stdout + dup_check.stderr
    assert dup_check.returncode != 2, dup_check.stdout + dup_check.stderr

    owned = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--cache-dir",
            str(tmp_path / "mypy-cache-owned"),
            "scripts/package_release.py",
            "scripts/tools/build_face_expression_map.py",
            "scripts/tools/build_face_visibility.py",
            "scripts/tools/build_portrait_gallery.py",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert owned.returncode == 0, owned.stdout + owned.stderr


def test_source_release_includes_jsconfig_and_g2v_dist_support_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    expected = {
        "frontend/jsconfig.json": '{"compilerOptions": {}}',
        "scripts/g2v_dist/README.md": "# g2v_dist",
        "scripts/g2v_dist/g2v-dist.service": "[Unit]\n",
        "scripts/g2v_dist/nginx-location.conf": "location /_g2v/ {}\n",
    }
    for rel in expected:
        assert package_release.should_include(Path(rel)), f"{rel} must be included in source releases"
    for rejected in (
        "frontend/local.json",
        "scripts/notes.md",
        "scripts/g2v_dist/secret.conf",
        "scripts/g2v_dist/dist.db",
    ):
        assert not package_release.should_include(Path(rejected)), f"{rejected} must stay excluded"

    sample_tree = {
        "galgame2voice/static/index.html": "<html></html>",
        **expected,
    }
    for rel, content in sample_tree.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    monkeypatch.setattr(package_release, "PROJECT_ROOT", tmp_path)
    archive = package_release.build_release_zip("test-support")
    prefix = "galgame2voice-vtest-support/"
    with zipfile.ZipFile(archive) as bundle:
        names = {name.removeprefix(prefix) for name in bundle.namelist()}
    assert set(expected) <= names


def test_tooling_scripts_have_no_hardcoded_personal_drive_paths(tmp_path: Path):
    drive_pattern = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[/\\]")
    targets = (
        ROOT / "scripts" / "capture_visual_scenes.py",
        ROOT / "scripts" / "tools" / "build_face_expression_map.py",
        ROOT / "scripts" / "tools" / "build_face_visibility.py",
        ROOT / "scripts" / "tools" / "build_portrait_gallery.py",
    )
    for path in targets:
        text = path.read_text(encoding="utf-8")
        assert drive_pattern.findall(text) == [], f"Hardcoded drive path found in {path.relative_to(ROOT)}"

    # Tool scripts must require explicit paths instead of falling back to a personal drive.
    for tool in targets[1:]:
        result = subprocess.run([sys.executable, str(tool)], capture_output=True, text=True)
        assert result.returncode == 2, f"{tool.name} should require explicit CLI paths"

    # build_face_expression_map defaults --out relative to --src when omitted.
    sinfo = tmp_path / "demo.sinfo.txt"
    sinfo.write_text("face 01 base 表情/基本表情\n", encoding="utf-8")
    run_map = subprocess.run(
        [sys.executable, str(targets[1]), "--src", str(tmp_path), "--pose", "demo", "--skip-sheet"],
        capture_output=True,
        text=True,
    )
    assert run_map.returncode == 0, run_map.stderr
    out_json = tmp_path / "faces_map.json"
    assert out_json.is_file()
    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert data["pose"] == "demo"
    assert "01" in data["faces"]
