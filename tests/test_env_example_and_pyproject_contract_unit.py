"""Unit tests for .env.example and pyproject.toml contract invariants."""

from pathlib import Path
import re

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ModuleNotFoundError:
        tomllib = None  # type: ignore[assignment]

from pydantic import AliasChoices

from galgame2voice.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[1]
ENV_EXAMPLE_PATH = REPO_ROOT / ".env.example"
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"

_ENV_LINE_RE = re.compile(r"^\s*#?\s*(GALGAME2VOICE_[A-Z0-9_]+)\s*=\s*([^#\r\n]*)")


def _collect_settings_env_names() -> set[str]:
    names: set[str] = set()
    for field_name, field_info in Settings.model_fields.items():
        names.add(field_name.upper())
        alias = field_info.validation_alias
        if isinstance(alias, AliasChoices):
            for choice in alias.choices:
                if isinstance(choice, str):
                    names.add(choice)
        elif isinstance(alias, str):
            names.add(alias)
    return names


def test_env_example_has_no_hardcoded_real_secrets() -> None:
    content = ENV_EXAMPLE_PATH.read_text(encoding="utf-8")
    forbidden_patterns = (
        r"sk-[A-Za-z0-9]{16,}",
        r"ghp_[A-Za-z0-9]{20,}",
        r"AKIA[0-9A-Z]{16}",
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    )
    for pattern in forbidden_patterns:
        assert not re.search(pattern, content), f"Found forbidden secret pattern: {pattern}"

    for line in content.splitlines():
        match = _ENV_LINE_RE.match(line)
        if not match:
            continue
        key, raw_value = match.group(1), match.group(2).strip()
        if "TOKEN" in key or "SECRET" in key or "PASSWORD" in key or "API_KEY" in key:
            assert raw_value in {"", "change-me", "your-token-here"}, (
                f"{key} in .env.example must use a safe placeholder, got {raw_value!r}"
            )


def test_env_example_vars_align_with_config_settings() -> None:
    content = ENV_EXAMPLE_PATH.read_text(encoding="utf-8")
    documented_vars = {
        match.group(1)
        for line in content.splitlines()
        if (match := _ENV_LINE_RE.match(line)) is not None
    }
    assert documented_vars, "Expected documented GALGAME2VOICE_* variables in .env.example"

    known_env_names = _collect_settings_env_names()
    unknown_vars = documented_vars - known_env_names
    assert not unknown_vars, f"Documented .env.example vars missing from Settings: {sorted(unknown_vars)}"


def test_pyproject_toml_contract_invariants() -> None:
    text = PYPROJECT_PATH.read_text(encoding="utf-8")
    if tomllib is not None:
        data = tomllib.loads(text)
        project = data["project"]

        assert project["name"] == "galgame2voice"
        assert project["requires-python"] == ">=3.10"
        assert re.fullmatch(r"\d+\.\d+\.\d+(?:[a-zA-Z0-9.-]+)?", project["version"])

        ruff_cfg = data["tool"]["ruff"]
        assert ruff_cfg["target-version"] == "py310"
        assert ruff_cfg["line-length"] == 120
        for rule in ("E4", "E7", "E9", "F", "B", "ASYNC"):
            assert rule in ruff_cfg["lint"]["select"]

        mypy_cfg = data["tool"]["mypy"]
        assert mypy_cfg["python_version"] == "3.10"
        assert mypy_cfg["explicit_package_bases"] is True

        dev_deps = " ".join(project["optional-dependencies"]["dev"])
        assert "pytest>=" in dev_deps
        assert "ruff>=" in dev_deps
        assert "mypy>=" in dev_deps
    else:
        assert re.search(r'^name\s*=\s*"galgame2voice"', text, re.MULTILINE)
        assert re.search(r'^requires-python\s*=\s*">=3\.10"', text, re.MULTILINE)
        assert re.search(r'^version\s*=\s*"\d+\.\d+\.\d+(?:[a-zA-Z0-9.-]+)?"', text, re.MULTILINE)
        assert re.search(r'^target-version\s*=\s*"py310"', text, re.MULTILINE)
        assert re.search(r"^line-length\s*=\s*120", text, re.MULTILINE)
        for rule in ("E4", "E7", "E9", "F", "B", "ASYNC"):
            assert f'"{rule}"' in text
        assert re.search(r'^python_version\s*=\s*"3\.10"', text, re.MULTILINE)
        assert re.search(r"^explicit_package_bases\s*=\s*true", text, re.MULTILINE)
        assert "pytest>=" in text
        assert "ruff>=" in text
        assert "mypy>=" in text
