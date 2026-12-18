"""Contract tests for Dockerfile and docker-compose.yml."""

from pathlib import Path
import re

import yaml


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE_PATH = PROJECT_ROOT / "Dockerfile"
COMPOSE_PATH = PROJECT_ROOT / "docker-compose.yml"


def _read_dockerfile() -> str:
    return DOCKERFILE_PATH.read_text(encoding="utf-8")


def _read_compose() -> dict:
    return yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))


def test_dockerfile_runs_as_non_root_app_user():
    content = _read_dockerfile()
    assert re.search(r"^\s*USER\s+app\s*$", content, re.MULTILINE)
    user_pos = content.rindex("USER app")
    assert "useradd" in content[:user_pos]
    assert "chown -R app:app" in content[:user_pos]
    assert "CMD " in content[user_pos:]


def test_dockerfile_defines_healthcheck_for_api_health():
    content = _read_dockerfile()
    match = re.search(r"^\s*HEALTHCHECK\b[^\n]*(?:\n\s+[^\n]*)*", content, re.MULTILINE)
    assert match is not None
    block = match.group(0)
    assert "/api/health" in block
    assert "127.0.0.1" in block


def test_dockerfile_pins_uv_image_tag_without_latest():
    content = _read_dockerfile()
    match = re.search(r"from=(ghcr\.io/astral-sh/uv:[^\s,]+)", content)
    assert match is not None
    uv_ref = match.group(1)
    assert not uv_ref.endswith(":latest")
    assert re.match(r"^ghcr\.io/astral-sh/uv:\d+\.\d+\.\d+$", uv_ref)


def test_docker_compose_binds_loopback_and_enables_auth():
    compose = _read_compose()
    service = compose["services"]["galgame2voice"]

    ports = service["ports"]
    assert "127.0.0.1:8080:8080" in ports
    for port in ports:
        assert str(port).startswith("127.0.0.1:"), f"Port must bind loopback only: {port}"

    env_list = service["environment"]
    assert "GALGAME2VOICE_AUTH_DISABLED=0" in env_list
