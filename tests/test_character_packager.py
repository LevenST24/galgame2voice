"""The packager command: check, zip and install a character folder, never outside the target folder."""

import json
import sys
import zipfile

import pytest

from scripts.tools import character_packager
from tests.helpers.audio import write_test_wav

BEHAVIOR = {"positive_keywords": [{"id": "p", "keywords": ["海边"], "delta": 3, "reason": "scene"}]}


def _package(root, name="Ann", behavior=None, encoding="utf-8"):
    pkg = root / "src"
    write_test_wav(pkg / "gentle.wav", duration_sec=4, sample_rate=8000, amplitude=1)
    data = {"id": "pkg", "name": name, "emotions": {"gentle": {"audio": "gentle.wav", "text": "x", "lang": "ja"}}}
    (pkg / "manifest.json").write_text(json.dumps(data, ensure_ascii=False), encoding=encoding)
    if behavior is not None:
        (pkg / "Behavior.JSON").write_text(json.dumps(behavior, ensure_ascii=False), encoding="utf-8")
    return pkg


@pytest.fixture
def run(monkeypatch):
    def run(*args) -> int:
        monkeypatch.setattr(sys, "argv", ["character_packager.py", *map(str, args)])
        return character_packager.main()

    return run


@pytest.mark.parametrize(("name", "folder"), [("../../out", "out"), ("a:b", "a_b"), ("..", "character_package")])
def test_pack_and_install_keep_to_one_folder_inside_the_target(tmp_path, run, name, folder):
    pkg = _package(tmp_path, name, BEHAVIOR)
    for junk in ("__pycache__/x.pyc", "note.tmp", ".git/HEAD", "Thumbs.db"):
        (pkg / junk).parent.mkdir(exist_ok=True)
        (pkg / junk).write_bytes(b"x")
    out, target = pkg / "out.zip", tmp_path / "a" / "b" / "characters"
    for _ in range(2):  # the zip lies in the package folder: a second pack must not nest the first
        assert run("pack", pkg, "-o", out) == 0
        assert sorted(zipfile.ZipFile(out).namelist()) == ["behavior.json", "gentle.wav", "manifest.json"]
        assert run("install", out, "-t", target) == 0
    assert [p.name for p in target.iterdir()] == [folder]
    assert sorted(p.name for p in (target / folder).iterdir()) == ["behavior.json", "gentle.wav", "manifest.json"]
    assert not (tmp_path / "out").exists()


def test_validate_accepts_a_manifest_saved_as_gbk(tmp_path, run, capsys):
    assert run("validate", _package(tmp_path, "爱丽丝", BEHAVIOR, encoding="gbk")) == 0
    assert "角色名称: 爱丽丝" in capsys.readouterr().out


def test_a_package_the_app_would_refuse_is_only_packed_and_installed_by_force(tmp_path, run, capsys):
    out, target = tmp_path / "dist" / "pkg.zip", tmp_path / "characters"
    pkg = _package(tmp_path, behavior={"positive_keywords": "wrong"})
    (pkg / "happy.wav").write_bytes((pkg / "gentle.wav").read_bytes())
    data = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
    data["emotions"]["happy"] = {"audio": "happy.wav", "text": "y", "lang": "ja"}
    (pkg / "manifest.json").write_text(json.dumps(data), encoding="utf-8")
    assert run("validate", pkg) == 1
    err = capsys.readouterr().err
    assert "内容重复" in err and "行为配置 (Behavior.JSON)" in err
    assert run("pack", pkg, "-o", out) == 1 and not out.exists()
    assert run("pack", pkg, "-o", out, "--force") == 0
    assert run("install", out, "-t", target) == 1 and list(target.iterdir()) == []
    assert run("install", out, "-t", target, "--force") == 0 and (target / "Ann" / "manifest.json").is_file()


@pytest.mark.parametrize(("entries", "expected"), [
    ({"../evil.txt": b"x", "manifest.json": b"{}"}, "非法路径"),
    ({"readme.txt": b"hi"}, "缺少根目录 manifest.json"),
    ({"manifest.json": b'{"name": "\x81\xff"}'}, "UTF-8"),
    (None, "不存在"),
])
def test_install_refuses_unsafe_or_unreadable_zips(tmp_path, run, capsys, entries, expected):
    archive = tmp_path / "bad.zip"
    if entries is not None:
        with zipfile.ZipFile(archive, "w") as zf:
            for name, content in entries.items():
                zf.writestr(name, content)
    assert run("install", archive, "-t", tmp_path / "characters", "--force") == 1
    assert expected in capsys.readouterr().err
    assert list((tmp_path / "characters").glob("*")) == [] and not (tmp_path / "evil.txt").exists()
    assert run("validate", tmp_path / "gone") == 1
