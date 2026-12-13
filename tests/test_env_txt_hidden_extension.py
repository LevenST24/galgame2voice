"""Windows hides known extensions, so a player who makes a new text file and
renames it to ".env" (as the portable guide asks for the phone setup) really
gets ".env.txt". The launcher then ignored the file silently: no LAN address
was printed and the phone could not connect."""

from galgame2voice import config


def test_env_saved_as_env_txt_by_explorer_is_read(tmp_path, monkeypatch):
    for key in ("GALGAME2VOICE_HOST", "HOST", "GALGAME_HOST", "GALGAME2VOICE_PROJECT_ROOT"):
        monkeypatch.delenv(key, raising=False)
    root = tmp_path / "新建文件夹 (2)" / "Galgame2Voice"
    root.mkdir(parents=True)
    monkeypatch.chdir(root)
    monkeypatch.setattr(config, "get_install_root", lambda: root)
    (root / ".env.txt").write_text(
        "GALGAME2VOICE_HOST=0.0.0.0\r\nGALGAME2VOICE_AUTH_DISABLED=0\r\n", encoding="utf-8",
    )
    assert not (root / ".env").exists()
    assert config.Settings().host == "0.0.0.0"


def test_real_env_still_wins_over_env_txt(tmp_path, monkeypatch):
    for key in ("GALGAME2VOICE_HOST", "HOST", "GALGAME_HOST"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(config, "get_install_root", lambda: tmp_path)
    (tmp_path / ".env").write_text("GALGAME2VOICE_HOST=127.0.0.1\n", encoding="utf-8")
    (tmp_path / ".env.txt").write_text("GALGAME2VOICE_HOST=0.0.0.0\n", encoding="utf-8")
    assert config.Settings().host == "127.0.0.1"
