"""scan-models walks each folder once, skips engine training logs and caps its list with the user's files first."""

import os
from collections import Counter
from types import SimpleNamespace

from galgame2voice.routers import voice


def _use_dirs(monkeypatch, project, engine_roots, data_dir=None, audio_dir=None):
    settings = SimpleNamespace(
        project_root=project, data_dir=data_dir or project / "data", audio_dir=audio_dir or project / "audio",
        characters_dir=project / "characters",
    )
    monkeypatch.setattr(voice, "get_settings", lambda: settings)
    monkeypatch.setattr(voice, "_discover_gpt_sovits_roots", lambda: engine_roots)


def _walk_with(monkeypatch, visit):
    real_walk = os.walk

    def wrapped_walk(top, *args, **kwargs):
        for root, dirs, files in real_walk(top, *args, **kwargs):
            visit(root, dirs, files)
            yield root, dirs, files

    monkeypatch.setattr(voice.os, "walk", wrapped_walk)


def _key(path):
    return os.path.normcase(os.path.realpath(path))


def test_nested_app_dirs_are_walked_once(tmp_path, monkeypatch):
    project = tmp_path / "project"
    data_dir = project / "data"
    audio_dir = project / "audio"
    (data_dir / "models").mkdir(parents=True)
    (audio_dir / "refs").mkdir(parents=True)
    (data_dir / "models" / "a.ckpt").write_bytes(b"x")
    (data_dir / "models" / "a.pth").write_bytes(b"x")
    (audio_dir / "refs" / "ref.wav").write_bytes(b"x")
    _use_dirs(monkeypatch, project, [], data_dir, audio_dir)
    visits: Counter[str] = Counter()
    _walk_with(monkeypatch, lambda root, _dirs, _files: visits.update([_key(root)]))

    result = voice._scan_models_sync()

    assert [w["name"] for w in result["gpt_weights"]] == ["a.ckpt"]
    assert [w["name"] for w in result["sovits_weights"]] == ["a.pth"]
    assert [a["name"] for a in result["audio_files"]] == ["ref.wav"]
    assert visits[_key(audio_dir / "refs")] == 1
    assert visits[_key(data_dir / "models")] == 1


def test_engine_training_logs_are_not_offered(tmp_path, monkeypatch):
    """A trained engine's logs/ held D_/G_ checkpoints and slices that crowded out real refs."""
    project = tmp_path / "project"
    engine = tmp_path / "GPT-SoVITS-v2pro"
    (project / "data").mkdir(parents=True)
    (engine / "SoVITS_weights_v2Pro").mkdir(parents=True)
    (engine / "SoVITS_weights_v2Pro" / "mine_e8_s200.pth").write_bytes(b"x")
    checkpoints = engine / "logs" / "mine" / "logs_s2_v2Pro"
    checkpoints.mkdir(parents=True)
    (checkpoints / "D_233333333333.pth").write_bytes(b"x")
    (checkpoints / "G_233333333333.pth").write_bytes(b"x")
    slices = engine / "logs" / "mine" / "5-wav32k"
    slices.mkdir()
    for index in range(80):
        (slices / f"vocal_{index:04d}.wav").write_bytes(b"x")
    (engine / "output" / "slicer_opt").mkdir(parents=True)
    (engine / "output" / "slicer_opt" / "best_ref.wav").write_bytes(b"x")
    _use_dirs(monkeypatch, project, [engine])

    def name_order(_root, dirs, files):
        # NTFS lists entries by name, so logs/ came before output/ and SoVITS_weights*/.
        dirs.sort(key=str.lower)
        files.sort(key=str.lower)

    _walk_with(monkeypatch, name_order)

    result = voice._scan_models_sync()

    assert [w["name"] for w in result["sovits_weights"]] == ["mine_e8_s200.pth"]
    assert [a["name"] for a in result["audio_files"]] == ["best_ref.wav"]


def test_data_files_come_before_a_big_engine_folder_and_the_cut_is_reported(tmp_path, monkeypatch):
    project = tmp_path / "project"
    data_dir = project / "data"
    engine = tmp_path / "GPT-SoVITS"
    (data_dir / "refs").mkdir(parents=True)
    (project / "audio").mkdir(parents=True)
    (engine / "dataset").mkdir(parents=True)
    for i in range(80):
        (engine / "dataset" / f"train_{i:03}.wav").write_bytes(b"x")
    (data_dir / "refs" / "my_ref.wav").write_bytes(b"x")
    _use_dirs(monkeypatch, project, [str(engine)])

    result = voice._scan_models_sync()

    assert len(result["audio_files"]) == 50
    assert result["audio_files"][0]["name"] == "my_ref.wav"
    assert result["hidden"] == {"audio_files": 31}


def test_weights_in_a_character_folder_come_before_a_big_engine_folder(tmp_path, monkeypatch):
    """Weights the user put next to a character were cut from the list by an engine with 50+ epochs."""
    project = tmp_path / "project"
    pack = project / "characters" / "mine"
    engine = tmp_path / "GPT-SoVITS"
    pack.mkdir(parents=True)
    (engine / "GPT_weights").mkdir(parents=True)
    for i in range(60):
        (engine / "GPT_weights" / f"epoch_{i:03}.ckpt").write_bytes(b"x")
    (pack / "voice.ckpt").write_bytes(b"x")
    _use_dirs(monkeypatch, project, [str(engine)])

    result = voice._scan_models_sync()

    assert result["gpt_weights"][0]["name"] == "voice.ckpt"
    assert result["hidden"] == {"gpt_weights": 11}
