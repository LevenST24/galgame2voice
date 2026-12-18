"""Unit tests for galgame2voice.utils.text_splitter and galgame2voice.utils.precision."""

from __future__ import annotations

from contextlib import closing
import json
import sqlite3
from pathlib import Path

import pytest

from galgame2voice.utils.precision import (
    DEVICE_CPU,
    DEVICE_CUDA,
    KEY_IS_HALF,
    find_sovits_yaml_path,
    read_db_precision,
    read_precision_cache,
    read_sovits_yaml_device,
    read_sovits_yaml_is_half,
    resolve_env_precision,
    resolve_initial_device_and_half,
    sync_runtime_precision,
    sync_runtime_precision_override,
    write_precision_cache,
    write_sovits_yaml_config,
)
from galgame2voice.utils.text_splitter import (
    ends_inside_number,
    has_unclosed_cue_brackets,
    is_natural_clause_boundary,
    is_short_salutation,
    normalize_dialogue_prosody,
    split_japanese_sentences,
    split_lead_voice_clauses,
)


# ---------------------------------------------------------------------------
# text_splitter.py tests
# ---------------------------------------------------------------------------


class TestSalutationAndClauseBoundary:
    def test_is_short_salutation_empty_and_none(self) -> None:
        assert is_short_salutation("") is False
        assert is_short_salutation("   ") is False

    @pytest.mark.parametrize(
        "clause",
        [
            "こんにちは",
            "おはようございます！",
            "お久しぶりですね、",
            "はい、",
            "えっと、",
            "大丈夫？",
            "承知しました。",
        ],
    )
    def test_is_short_salutation_matches(self, clause: str) -> None:
        assert is_short_salutation(clause) is True

    def test_is_short_salutation_non_match(self) -> None:
        assert is_short_salutation("今日はいい天気ですね") is False

    def test_is_natural_clause_boundary_empty(self) -> None:
        assert is_natural_clause_boundary("") is False

    def test_is_natural_clause_boundary_greeting_overrides_particle(self) -> None:
        # Ends with 'ね' but matches GREETING_PREFIX_PATTERN
        assert is_natural_clause_boundary("お久しぶりですね") is True

    @pytest.mark.parametrize("clause", ["そうですね", "行くよ", "寒いけど", "だから", "好嘛", "对吧"])
    def test_is_natural_clause_boundary_rejects_modal_particles(self, clause: str) -> None:
        assert is_natural_clause_boundary(clause) is False

    def test_is_natural_clause_boundary_accepts_content_clause(self) -> None:
        assert is_natural_clause_boundary("今日の天気") is True


class TestNormalizeDialogueProsody:
    def test_empty(self) -> None:
        assert normalize_dialogue_prosody("") == ""

    def test_long_dashes_and_whitespace_and_commas(self) -> None:
        assert normalize_dialogue_prosody("  ――ねえ 、、待って ！ ") == "…ねえ、待って！"
        assert normalize_dialogue_prosody("──そう……、なの 、。") == "…そう……なの。"
        assert normalize_dialogue_prosody("、こんにちは,") == "こんにちは。"
        assert normalize_dialogue_prosody("Hello , world !") == "Hello, world!"


class TestNumberCommaAndCueBrackets:
    def test_ends_inside_number(self) -> None:
        assert ends_inside_number("1,") is True
        assert ends_inside_number("１，  ") is True
        assert ends_inside_number("こんにちは、") is False
        assert ends_inside_number("") is False

    def test_has_unclosed_cue_brackets(self) -> None:
        assert has_unclosed_cue_brackets("（小声で") is True
        assert has_unclosed_cue_brackets("（小声で）") is False
        assert has_unclosed_cue_brackets("*sighs") is True
        assert has_unclosed_cue_brackets("*sighs*") is False
        assert has_unclosed_cue_brackets("）") is False


class TestSplitJapaneseSentences:
    def test_empty(self) -> None:
        assert split_japanese_sentences("") == []

    def test_non_first_chunk_basic_and_no_terminal(self) -> None:
        assert split_japanese_sentences("こんにちは！元気ですか？はい。") == [
            "こんにちは！",
            "元気ですか？",
            "はい。",
        ]
        assert split_japanese_sentences("まだ終わっていない") == ["まだ終わっていない"]

    def test_non_first_chunk_joins_quotative_speech(self) -> None:
        text = "「待って！」と言った。次へ。"
        assert split_japanese_sentences(text) == ["「待って！」と言った。", "次へ。"]

        text2 = "「好き！」って言った。"
        assert split_japanese_sentences(text2) == ["「好き！」って言った。"]

    def test_first_chunk_splits_on_natural_comma(self) -> None:
        text = "こんにちは、先生、今日はいい天気ですね。"
        res = split_japanese_sentences(text, is_first_chunk=True, min_chars=6)
        assert res == ["こんにちは、", "先生、今日はいい天気ですね。"]

    def test_first_chunk_does_not_split_on_modal_particle(self) -> None:
        text = "そうですね、私もそう思いますよ。"
        res = split_japanese_sentences(text, is_first_chunk=True, min_chars=6)
        assert res == ["そうですね、私もそう思いますよ。"]

    def test_first_chunk_respects_cue_brackets_asterisks_and_numbers(self) -> None:
        assert split_japanese_sentences("（あ、えっと）はい。", is_first_chunk=True, min_chars=2) == [
            "（あ、えっと）はい。"
        ]
        assert split_japanese_sentences("*cough, cough* はい。", is_first_chunk=True, min_chars=2) == [
            "*cough, cough* はい。"
        ]
        assert split_japanese_sentences("1,000円です。", is_first_chunk=True, min_chars=2) == ["1,000円です。"]


class TestSplitLeadVoiceClauses:
    def test_empty_and_short_and_invalid_bounds(self) -> None:
        assert split_lead_voice_clauses("") == []
        assert split_lead_voice_clauses("   ") == []
        short = "こんにちは。"
        assert split_lead_voice_clauses(short) == [short]
        long_text = "あ" * 50
        assert split_lead_voice_clauses(long_text, min_head_chars=0) == [long_text]
        assert split_lead_voice_clauses(long_text, min_head_chars=20, max_head_chars=10) == [long_text]

    def test_prefers_strong_boundary_over_clause_boundary(self) -> None:
        text = "今日の会議、予定通り進みますか？資料はすでに共有してあります。"
        res = split_lead_voice_clauses(text, min_total_chars=20, min_head_chars=10, max_head_chars=30, min_tail_chars=8)
        assert res == ["今日の会議、予定通り進みますか？", "資料はすでに共有してあります。"]

    def test_falls_back_to_natural_clause_boundary(self) -> None:
        text = "今日の会議の資料、すでに全員へ共有してありますのでご確認ください"
        res = split_lead_voice_clauses(text, min_total_chars=20, min_head_chars=8, max_head_chars=20, min_tail_chars=8)
        assert res == ["今日の会議の資料、", "すでに全員へ共有してありますのでご確認ください"]

    def test_refuses_unsafe_splits(self) -> None:
        # Unclosed quote at potential split point
        quoted = "「今日の会議は、とても長いですが」と彼女は静かに言った。"
        res = split_lead_voice_clauses(quoted, min_total_chars=15, min_head_chars=5, max_head_chars=15, min_tail_chars=5)
        assert res == [quoted]

        # Number comma inside head
        num_text = "合計金額は1,000,000円になりますが大丈夫ですか。"
        res_num = split_lead_voice_clauses(num_text, min_total_chars=15, min_head_chars=5, max_head_chars=15, min_tail_chars=5)
        assert res_num == [num_text]


# ---------------------------------------------------------------------------
# precision.py tests
# ---------------------------------------------------------------------------


class TestPrecisionCache:
    def test_read_missing_and_corrupt_and_invalid_type(self, tmp_path: Path) -> None:
        assert read_precision_cache(tmp_path) is None
        cache_file = tmp_path / "data" / "precision.json"
        cache_file.parent.mkdir(parents=True)
        cache_file.write_text("{bad json", encoding="utf-8")
        assert read_precision_cache(tmp_path) is None

        cache_file.write_text(json.dumps({"is_half": "yes"}), encoding="utf-8")
        assert read_precision_cache(tmp_path) is None

    def test_write_and_read_roundtrip(self, tmp_path: Path) -> None:
        write_precision_cache(tmp_path, sovits_dir="C:/engine", is_half=True, device="CUDA")
        data = read_precision_cache(tmp_path)
        assert data is not None
        assert data[KEY_IS_HALF] is True
        assert data["device"] == "cuda"
        assert data["sovits_dir"] == "C:/engine"


class TestSovitsYaml:
    def test_find_sovits_yaml_path(self, tmp_path: Path) -> None:
        assert find_sovits_yaml_path(None) is None
        assert find_sovits_yaml_path(tmp_path) is None

        cfg1 = tmp_path / "configs" / "tts_infer.yaml"
        cfg1.parent.mkdir(parents=True)
        cfg1.write_text("custom:\n  device: cpu\n", encoding="utf-8")
        assert find_sovits_yaml_path(tmp_path) == cfg1

        cfg2 = tmp_path / "GPT_SoVITS" / "configs" / "tts_infer.yaml"
        cfg2.parent.mkdir(parents=True)
        cfg2.write_text("custom:\n  device: cuda\n", encoding="utf-8")
        assert find_sovits_yaml_path(tmp_path) == cfg2

    def test_read_device_and_is_half(self, tmp_path: Path) -> None:
        cfg = tmp_path / "configs" / "tts_infer.yaml"
        cfg.parent.mkdir(parents=True)
        cfg.write_text("custom:\n  device: CUDA\n  is_half: False\n", encoding="utf-8")
        assert read_sovits_yaml_device(tmp_path) == "cuda"
        assert read_sovits_yaml_is_half(tmp_path) is False

        # Top-level fallback
        cfg.write_text("device: cpu\nis_half: true\n", encoding="utf-8")
        assert read_sovits_yaml_device(tmp_path) == "cpu"
        assert read_sovits_yaml_is_half(tmp_path) is True

    def test_write_sovits_yaml_config_updates_and_output_path(self, tmp_path: Path) -> None:
        assert write_sovits_yaml_config(tmp_path, is_half=True) is None

        cfg = tmp_path / "configs" / "tts_infer.yaml"
        cfg.parent.mkdir(parents=True)
        cfg.write_text("other: 1\n", encoding="utf-8")
        out = tmp_path / "out" / "tts_infer.yaml"
        res = write_sovits_yaml_config(tmp_path, is_half=False, device="CPU", output_path=out)
        assert res == out
        written = out.read_text(encoding="utf-8")
        assert "is_half: false" in written
        assert "device: cpu" in written

    def test_write_sovits_yaml_config_output_path_error_raises(self, tmp_path: Path) -> None:
        cfg = tmp_path / "configs" / "tts_infer.yaml"
        cfg.parent.mkdir(parents=True)
        cfg.write_text("custom:\n  is_half: true\n", encoding="utf-8")
        # Point output_path to an existing directory to force write_text failure
        bad_out = tmp_path / "dir_as_file"
        bad_out.mkdir()
        with pytest.raises(RuntimeError):
            write_sovits_yaml_config(tmp_path, is_half=False, output_path=bad_out)


class TestDbAndEnvPrecision:
    def test_read_db_precision(self, tmp_path: Path) -> None:
        assert read_db_precision(tmp_path) is None
        db_file = tmp_path / "data" / "galgame2voice.db"
        db_file.parent.mkdir(parents=True)
        with closing(sqlite3.connect(str(db_file))) as conn:
            conn.execute("CREATE TABLE settings (id INTEGER PRIMARY KEY, inference_precision TEXT);")
            conn.execute("INSERT INTO settings (id, inference_precision) VALUES (1, ' FP16 ');")
            conn.commit()
        assert read_db_precision(tmp_path) == "fp16"

    @pytest.mark.parametrize(
        ("env", "expected"),
        [
            ({}, None),
            ({"GPT_SOVITS_DEVICE": "cpu"}, "cpu"),
            ({"GPT_SOVITS_PRECISION": "CPU"}, "cpu"),
            ({"GPT_SOVITS_PRECISION": "half"}, "fp16"),
            ({"GPT_SOVITS_PRECISION": "1"}, "fp16"),
            ({"GPT_SOVITS_PRECISION": "float32"}, "fp32"),
            ({"GPT_SOVITS_PRECISION": "0"}, "fp32"),
            ({"GPT_SOVITS_PRECISION": "auto"}, "auto"),
            ({"GPT_SOVITS_PRECISION": "unknown"}, None),
        ],
    )
    def test_resolve_env_precision(self, env: dict[str, str], expected: str | None) -> None:
        assert resolve_env_precision(env) == expected

    def test_sync_runtime_precision(self) -> None:
        env: dict[str, str] = {"OTHER": "1"}
        assert sync_runtime_precision(environ=env) is None
        assert env == {"OTHER": "1"}

        assert sync_runtime_precision(cpu=True, environ=env) == "cpu"
        assert env["GPT_SOVITS_PRECISION"] == "cpu"
        assert env["GPT_SOVITS_DEVICE"] == "cpu"

        assert sync_runtime_precision(fp16=True, environ=env) == "fp16"
        assert env["GPT_SOVITS_PRECISION"] == "fp16"
        assert "GPT_SOVITS_DEVICE" not in env

    def test_sync_runtime_precision_override(self) -> None:
        env: dict[str, str] = {}
        sync_runtime_precision_override("fp16", environ=env)
        assert env == {}  # No-op when no override active

        env = {"GPT_SOVITS_PRECISION": "cpu", "GPT_SOVITS_DEVICE": "cpu"}
        sync_runtime_precision_override("half", environ=env)
        assert env == {"GPT_SOVITS_PRECISION": "fp16"}

        sync_runtime_precision_override("auto", environ=env)
        assert env == {}


class TestResolveInitialDeviceAndHalf:
    def test_priority_order(self, tmp_path: Path) -> None:
        sovits_dir = tmp_path / "sovits"
        sovits_dir.mkdir()

        # 1. Env override wins
        assert resolve_initial_device_and_half(
            tmp_path, sovits_dir, environ={"GPT_SOVITS_PRECISION": "fp32"}
        ) == (DEVICE_CUDA, False, "env")

        # 2. DB wins over cache/yaml/default
        db_file = tmp_path / "data" / "galgame2voice.db"
        db_file.parent.mkdir(parents=True)
        with closing(sqlite3.connect(str(db_file))) as conn:
            conn.execute("CREATE TABLE settings (id INTEGER PRIMARY KEY, inference_precision TEXT);")
            conn.execute("INSERT INTO settings (id, inference_precision) VALUES (1, 'cpu');")
            conn.commit()
        assert resolve_initial_device_and_half(tmp_path, sovits_dir, environ={}) == (DEVICE_CPU, False, "db")

        # Env 'auto' skips DB and falls through to cache
        write_precision_cache(tmp_path, sovits_dir=str(sovits_dir), is_half=False, device="cuda")
        assert resolve_initial_device_and_half(
            tmp_path, sovits_dir, environ={"GPT_SOVITS_PRECISION": "auto"}
        ) == (DEVICE_CUDA, False, "cache")

        # Mismatched cache dir falls through to yaml -> default
        write_precision_cache(tmp_path, sovits_dir=str(tmp_path / "other_dir"), is_half=False, device="cuda")
        assert resolve_initial_device_and_half(
            tmp_path, sovits_dir, environ={"GPT_SOVITS_PRECISION": "auto"}, gpu_available=False
        ) == (DEVICE_CPU, False, "default")
        assert resolve_initial_device_and_half(
            tmp_path, sovits_dir, environ={"GPT_SOVITS_PRECISION": "auto"}, gpu_available=True
        ) == (DEVICE_CUDA, True, "default")
