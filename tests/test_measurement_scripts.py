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


def ab_rows(rounds=2, short=(4000.0, 3950.0), medium=(6500.0, 4200.0), long=(8500.0, 4300.0)):
    """Each class is ``(off, on)``; None means that the line was never heard."""
    plays = [("short", short), ("medium", medium), ("long", long)]
    return [{"round": rnd, "sentence": index, "class": kind, "variant": variant, "play": play}
            for rnd in range(rounds) for index, (kind, pair) in enumerate(plays) if pair
            for variant, play in zip(("off", "on"), pair, strict=True)]


def _changed(place, **fields):
    rows = ab_rows()
    rows[place] = rows[place] | fields
    return rows


@pytest.mark.parametrize(("rows", "pairs", "trouble"), [
    (ab_rows(long=(8500.0, None)), 4, {"unplayed_pairs": [[0, 2], [1, 2]]}),
    (ab_rows()[:-1], 5, {"half_pairs": [[1, 2]]}),
    (ab_rows() + ab_rows()[-1:], 5, {"duplicate_keys": [[1, 2]]}),
    (_changed(0, **{"class": "long"}), 5, {"invalid_keys": [[0, 0]]}),
    ([{key: value for key, value in row.items() if key != "round"} if place < 2 else row
      for place, row in enumerate(ab_rows())], 5, {"invalid_keys": [[None, 0]]}),
    (ab_rows(short=None, long=None), 2, {}),
    ([], 0, {}),
], ids=["never-heard", "half", "twice", "other-class", "no-round", "one-class-only", "nothing"])
def test_short_first_lines_are_not_judged_on_missing_playback(rows, pairs, trouble):
    report = measure.analyze_short_first(rows)
    assert (report["status"], report["criteria"]["all_evaluated_passed"]) == ("insufficient_evidence", False)
    assert report["pairing"]["complete_pairs"] == pairs
    assert {name: found for name, found in report["pairing"].items() if isinstance(found, list) and found} == trouble


def test_complete_playback_passes_and_missing_playback_is_counted():
    report = measure.analyze_short_first(ab_rows())
    assert (report["status"], report["speedup_of_medians_ms"], report["pairing"]["complete_pairs"]) == ("pass", 2300.0, 6)
    assert measure.analyze_short_first(ab_rows(short=(4000.0, 4100.0)))["status"] == "fail"
    unheard = measure.analyze_short_first(ab_rows(long=(8500.0, None)))
    assert (unheard["on"]["turns"], unheard["on"]["played"], unheard["on"]["not_played"]) == (6, 4, 2)
    assert unheard["by_class"]["long"]["speedup_of_medians_ms"] is None, "a timeout is never a fast start"

    heard = {"scenario": "miss", "class": "short", "play": 1000.0, "first_audio_play_ms": 990, "first_tts_ready_ms": 600,
             "first_tts_cached": False, "ctxState": "running", "llm_first_token_ms": 800, "first_sentence_parsed_ms": 900,
             "first_tts_queue_wait_ms": 0, "first_tts_synth_ms": 500, "lineAudio": 650, "first_audio_fetch_decode_ms": 50}
    talk = measure.analyze_e2e([{"scenario": "miss", "class": "long", "play": None}, heard])["miss"]
    assert (talk["turns"], talk["played"], talk["not_played"]) == (2, 1, 1)
    assert talk["not_played_by_class"] == {"short": 0, "medium": 0, "long": 1}


def test_portrait_file_names_cannot_leave_their_folder():
    assert _identifier("natsume_a") == "natsume_a"
    for bad in ("", "..", "a/b", "a\\b", "a:b"):
        with pytest.raises(ValueError, match="Invalid portrait identifier"):
            _identifier(bad)
