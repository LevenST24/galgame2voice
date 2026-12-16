"""Unit tests for g2v_dist systemd service and nginx location deploy hardening."""

from configparser import ConfigParser
from pathlib import Path
import re

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVICE_PATH = REPO_ROOT / "scripts" / "g2v_dist" / "g2v-dist.service"
NGINX_CONF_PATH = REPO_ROOT / "scripts" / "g2v_dist" / "nginx-location.conf"


def _parse_systemd_unit(path: Path) -> ConfigParser:
    parser = ConfigParser(interpolation=None)
    parser.optionxform = str  # preserve systemd PascalCase keys
    parser.read(path, encoding="utf-8")
    return parser


def test_g2v_dist_service_runs_as_non_root_user() -> None:
    unit = _parse_systemd_unit(SERVICE_PATH)
    assert unit.has_section("Service")
    user = unit.get("Service", "User")
    group = unit.get("Service", "Group")
    assert user and user != "root"
    assert group and group != "root"


def test_g2v_dist_service_binds_to_loopback() -> None:
    unit = _parse_systemd_unit(SERVICE_PATH)
    exec_start = unit.get("Service", "ExecStart")
    assert "--host 127.0.0.1" in exec_start
    assert "0.0.0.0" not in exec_start


def test_g2v_dist_service_systemd_sandbox_hardening() -> None:
    unit = _parse_systemd_unit(SERVICE_PATH)
    expected_sandbox = {
        "NoNewPrivileges": "true",
        "ProtectSystem": "strict",
        "ProtectHome": "true",
        "PrivateTmp": "true",
        "PrivateDevices": "true",
    }
    for key, expected_value in expected_sandbox.items():
        assert unit.get("Service", key) == expected_value, f"{key} must be {expected_value}"


def test_nginx_location_conf_hardening() -> None:
    content = NGINX_CONF_PATH.read_text(encoding="utf-8")
    assert re.search(r"location\s+/_g2v/\s*\{", content)
    assert re.search(r"proxy_pass\s+http://127\.0\.0\.1:8765\s*;", content)
    assert re.search(r"proxy_buffering\s+off\s*;", content)
    assert re.search(r"client_max_body_size\s+4k\s*;", content)
