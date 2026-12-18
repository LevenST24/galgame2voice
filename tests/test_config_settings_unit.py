"""Unit tests for galgame2voice.config."""

from pathlib import Path

import pytest

from galgame2voice.config import (
    InvalidSettingsError,
    Settings,
    detect_env_file_encoding,
    get_settings,
    require_settings,
)


def test_detect_env_file_encoding(tmp_path: Path):
    missing = tmp_path / "missing.env"
    assert detect_env_file_encoding(missing) == "utf-8"

    utf16_file = tmp_path / "utf16.env"
    utf16_file.write_bytes("PORT=9090\n".encode("utf-16"))
    assert detect_env_file_encoding(utf16_file).lower().startswith("utf-16")

    utf8_file = tmp_path / "utf8.env"
    utf8_file.write_bytes("APP_NAME=galgame2voice\n".encode("utf-8"))
    assert detect_env_file_encoding(utf8_file).lower().startswith("utf-8")

    gbk_file = tmp_path / "gbk.env"
    gbk_file.write_bytes("APP_NAME=中文配置\n".encode("gbk"))
    assert detect_env_file_encoding(gbk_file).lower() in {"gbk", "gb18030", "gb2312", "cp936"}


def test_settings_env_aliases_and_empty_ignore(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("GALGAME2VOICE_PORT", "")
    monkeypatch.setenv("HOST", "0.0.0.0")
    monkeypatch.setenv("GALGAME2VOICE_DEBUG", "true")

    s = Settings(_env_file=None, project_root=tmp_path)
    assert s.port == 8080
    assert s.host == "0.0.0.0"
    assert s.debug is True

    assert s.data_dir == tmp_path / s.data_dir_name
    assert s.audio_dir == tmp_path / s.audio_dir_name
    assert s.logs_dir == tmp_path / s.logs_dir_name
    assert s.db_path == tmp_path / s.data_dir_name / "galgame2voice.db"
    assert s.static_dir == tmp_path / s.static_dir_name
    assert s.characters_dir == tmp_path / s.characters_dir_name
    assert s.backgrounds_dir == tmp_path / s.backgrounds_dir_name


def test_split_list_setting_variants():
    s1 = Settings(_env_file=None, cors_origins="http://localhost:3000/, http://127.0.0.1:8080/ , ")
    assert s1.cors_origins == ["http://localhost:3000", "http://127.0.0.1:8080"]

    s2 = Settings(_env_file=None, cors_origins='["http://localhost:5173/"]')
    assert s2.cors_origins == ["http://localhost:5173"]

    s3 = Settings(_env_file=None, cors_origins=["http://a.test", "http://b.test"])
    assert s3.cors_origins == ["http://a.test", "http://b.test"]

    with pytest.raises(ValueError, match="无法解析列表"):
        Settings(_env_file=None, cors_origins="[not-valid-json")


def test_settings_loads_dotenv_txt_and_utf16(monkeypatch, tmp_path: Path):
    env_txt = tmp_path / ".env.txt"
    env_txt.write_bytes("GALGAME2VOICE_PORT=9123\n".encode("utf-16"))
    monkeypatch.setattr("galgame2voice.config.get_install_root", lambda: tmp_path)
    monkeypatch.delenv("GALGAME2VOICE_PORT", raising=False)
    monkeypatch.delenv("PORT", raising=False)
    monkeypatch.delenv("GALGAME_PORT", raising=False)

    s = Settings()
    assert s.port == 9123


def test_get_settings_and_require_settings_errors(monkeypatch, tmp_path: Path):
    get_settings.cache_clear()
    try:
        monkeypatch.setattr("galgame2voice.config.get_install_root", lambda: tmp_path)
        monkeypatch.setenv("GALGAME2VOICE_PORT", "not-an-int")
        monkeypatch.setenv("GALGAME2VOICE_DEBUG", "maybe")

        with pytest.raises(InvalidSettingsError) as exc_info:
            get_settings()
        msg = str(exc_info.value)
        assert "GALGAME2VOICE_PORT" in msg
        assert "不是有效的整数" in msg
        assert "GALGAME2VOICE_DEBUG" in msg
        assert "不是有效的开关值" in msg

        with pytest.raises(SystemExit) as sys_exit:
            require_settings()
        assert "galgame2voice 无法启动" in str(sys_exit.value)
    finally:
        get_settings.cache_clear()
