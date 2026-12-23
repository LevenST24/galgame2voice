"""The scripts that decide, from measurements, how soon a line may start playing."""

import json

import pytest

from scripts import measure_first_audio as measure
from scripts.tools.compose_portrait_layers import _identifier


def engine_row(**candidates):
    return {"class": "long", "A": {"ready_ms": 2500.0, "dur_ms": 3000.0, "rms": 0.1}, **candidates}


def started(gaps=()):
    return {"rule_start_ms": 1100.0, "rule_stall": False, "earliest_no_stall_ms": 1100.0, "dur_ms": 3000.0, "rms": 0.1,
            "seams": [{"gap_ms": gap, "jump": 0.0} for gap in gaps]}


def test_a_faster_start_is_adopted_only_without_an_audible_gap():
    report = measure.analyze_engine([engine_row(C1=started())] * 4)
    assert report["C1"]["qualifies"] is True and report["verdict"].startswith("ADOPT")
    report = measure.analyze_engine([engine_row(C2=started(gaps=(410.0,)))] * 4)
    assert report["C2"]["qualifies"] is False and report["verdict"] == "KEEP"


def test_measured_request_is_the_one_the_app_sends():
    refs = {"gentle": {"ref_audio_path": "ref.wav", "prompt_text": "勝手に。", "prompt_lang": "ja"}}
    whole = measure.build_payload("静かな夜だね。", "gentle", refs)
    assert (whole["text"], whole["ref_audio_path"], whole["streaming_mode"]) == ("静かな夜だね。", "ref.wav", False)
    streamed = measure.build_payload("静かな夜だね。", "gentle", refs, streaming=True, split_method="cut5")
    assert streamed == {**whole, "streaming_mode": True, "text_split_method": "cut5"}


def test_short_first_lines_are_compared_fairly():
    assert measure.short_first_ab_plan(rounds=2, sentences=[0, 1]) == [
        (0, 0, "off"), (0, 0, "on"), (0, 1, "on"), (0, 1, "off"),
        (1, 0, "on"), (1, 0, "off"), (1, 1, "off"), (1, 1, "on"),
    ]
    for index, (line, split) in enumerate(zip(measure.LEAD_LINES, measure.SHORT_LEAD_SPLITS, strict=True)):
        off, on = (json.loads(measure.make_reply(index, short_first=short))["lines"] for short in (False, True))
        assert off[0]["ja"] == line[0] and on[0]["ja"] == split[0][0] and len(on[0]["ja"]) <= 15
        assert len(on) == len(off) + len(split) - 1


def test_short_first_lines_need_speed_everywhere_and_clear_speech():
    def verdict(short_ms=3950.0, unclear=()):
        rows = [{"round": 0, "sentence": index, "class": kind, "variant": variant, "play": play, "total_ja_chars": 60,
                 "first_tts_synth_ms": 1200, "lead_chars": 12}
                for index, (kind, off, on) in enumerate(
                    [("short", 4000.0, short_ms), ("medium", 6500.0, 4200.0), ("long", 8500.0, 4300.0)])
                for variant, play in (("off", off), ("on", on))]
        heard = [{"key": f"{variant}_{index}", "variant": variant, "cov": cov}
                 for index, (variant, cov) in enumerate([("off", 0.85), ("on", 0.88), *(("on", c) for c in unclear)])]
        return measure.analyze_short_first(rows, asr_scores=heard)["criteria"]

    assert verdict()["all_evaluated_passed"] is True
    slower = verdict(short_ms=4100.0)
    assert slower["c2_no_class_slower"] is False and slower["all_evaluated_passed"] is False
    assert verdict(unclear=(0.7, 0.7))["c3_asr_low_cov_not_worse"] is False


def test_portrait_file_names_cannot_leave_their_folder():
    assert _identifier("natsume_a") == "natsume_a"
    for bad in ("", "..", "a/b", "a\\b", "a:b"):
        with pytest.raises(ValueError, match="Invalid portrait identifier"):
            _identifier(bad)
