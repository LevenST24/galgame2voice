"""GPT-SoVITS takes device and precision from tts_infer.yaml; the launcher rewrites only those two lines."""

import pytest

from galgame2voice.utils import sovits_yaml_config as config

ENGINE = "custom:\n  bert: models/b\n  device: CUDA\n  is_half: True\nv1:\n  device: cpu\n  is_half: false\n"


def _read(root):
    return config.read_sovits_yaml_device(root), config.read_sovits_yaml_is_half(root)


def test_device_and_precision_are_read_and_only_those_two_lines_rewritten(tmp_path):
    assert _read(None) == _read(tmp_path) == (None, None)
    assert config.write_sovits_yaml_config(tmp_path, is_half=True) is None
    old_layout, path = (tmp_path / folder / "tts_infer.yaml" for folder in ("configs", "GPT_SoVITS/configs"))
    for file, text, expected in (
        (old_layout, "device: cpu\nis_half: false\n", ("cpu", False)),
        (path, "other: 1\n", (None, None)),
        (path, ENGINE, ("cuda", True)),
    ):
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")
        assert _read(tmp_path) == expected
    changed, copy = ENGINE.replace("CUDA", "cpu").replace("True", "false"), tmp_path / "out" / "tts_infer.yaml"
    assert config.write_sovits_yaml_config(tmp_path, is_half=False, device="CPU", output_path=copy) == copy
    assert copy.read_text(encoding="utf-8") == changed and path.read_text(encoding="utf-8") == ENGINE
    assert config.write_sovits_yaml_config(tmp_path, is_half=False, device="cpu") == path
    assert path.read_text(encoding="utf-8") == changed
    path.write_text("other: 1\n", encoding="utf-8")
    config.write_sovits_yaml_config(tmp_path, is_half=True, device="cuda")
    assert _read(tmp_path) == ("cuda", True)
    with pytest.raises(RuntimeError):  # the engine must not start on settings that were not saved
        config.write_sovits_yaml_config(tmp_path, is_half=False, output_path=tmp_path)
