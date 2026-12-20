"""The first-audio measuring script sends the app's own lead-line payload and keeps the verdict rule fixed before the run."""

from scripts import measure_first_audio as mfa

REFS = {"gentle": {"ref_audio_path": "ref.wav", "prompt_text": "勝手に仲間にしないでください。", "prompt_lang": "ja"}}
LINE = "今日は静かな夜だね。"


def test_payload_is_the_lead_line_payload_the_app_sends():
    whole = mfa.build_payload(LINE, "gentle", REFS)
    streamed = mfa.build_payload(LINE, "gentle", REFS, streaming=True, split_method="cut5")

    assert whole["text"] == LINE
    assert whole["ref_audio_path"] == "ref.wav"
    assert whole["streaming_mode"] is False
    assert streamed == {**whole, "streaming_mode": True, "text_split_method": "cut5"}


def _row(a_ms, **candidates):
    return {"class": "long", "A": {"ready_ms": a_ms, "dur_ms": 3000.0, "rms": 0.1}, **candidates}


def _started(start_ms, gaps=()):
    return {"rule_start_ms": start_ms, "rule_stall": False, "earliest_no_stall_ms": start_ms,
            "seams": [{"gap_ms": gap, "jump": 0.0} for gap in gaps], "dur_ms": 3000.0, "rms": 0.1}


def test_faster_start_with_an_audible_gap_between_pieces_is_not_adopted():
    report = mfa.analyze_engine([_row(2500.0, C2=_started(1100.0, gaps=(410.0,))) for _ in range(4)])

    assert report["C2"]["qualifies"] is False
    assert report["verdict"] == "KEEP"


def test_faster_start_without_gaps_is_adopted():
    report = mfa.analyze_engine([_row(2500.0, C1=_started(1100.0)) for _ in range(4)])

    assert report["C1"]["qualifies"] is True
    assert report["verdict"].startswith("ADOPT")


def test_short_lead_splits_keep_short_lines_and_cap_all_first_lines_at_15_chars():
    import json

    assert len(mfa.SHORT_LEAD_SPLITS) == len(mfa.LEAD_LINES) == 12
    for idx, (orig, split) in enumerate(zip(mfa.LEAD_LINES, mfa.SHORT_LEAD_SPLITS, strict=True)):
        assert len(split[0][0]) <= 15, f"line {idx} too long: {split[0][0]}"
        if len(orig[0]) <= 15:
            assert split == (orig,)
        else:
            assert len(split) == 2
        off_lines = json.loads(mfa.make_reply(idx, short_first=False))["lines"]
        on_lines = json.loads(mfa.make_reply(idx, short_first=True))["lines"]
        assert off_lines[0]["ja"] == orig[0]
        assert on_lines[0]["ja"] == split[0][0]
        assert len(on_lines) == len(off_lines) + (len(split) - 1)


def test_short_first_ab_plan_interleaves_and_alternates_order():
    plan = mfa.short_first_ab_plan(rounds=3, sentences=[0, 1])

    assert plan == [
        (0, 0, "off"), (0, 0, "on"),
        (0, 1, "on"), (0, 1, "off"),
        (1, 0, "on"), (1, 0, "off"),
        (1, 1, "off"), (1, 1, "on"),
        (2, 0, "off"), (2, 0, "on"),
        (2, 1, "on"), (2, 1, "off"),
    ]


def test_analyze_short_first_checks_all_three_criteria():
    rows = []
    for rnd in range(2):
        for idx, (cls, off_ms, on_ms) in enumerate([
            ("short", 4000.0, 3950.0),
            ("medium", 6500.0, 4200.0),
            ("long", 8500.0, 4300.0),
        ]):
            rows.append({"round": rnd, "sentence": idx, "class": cls, "variant": "off", "play": off_ms,
                         "first_tts_synth_ms": 2000, "lead_chars": 30, "total_ja_chars": 60})
            rows.append({"round": rnd, "sentence": idx, "class": cls, "variant": "on", "play": on_ms,
                         "first_tts_synth_ms": 1200, "lead_chars": 12, "total_ja_chars": 60})

    asr_ok = [
        {"key": "off_0", "variant": "off", "cov": 0.85},
        {"key": "on_0", "variant": "on", "cov": 0.88},
        {"key": "on_1", "variant": "on", "cov": 0.89},
    ]
    res = mfa.analyze_short_first(rows, asr_scores=asr_ok)
    assert res["criteria"]["c1_median_speedup_ge_25pct_and_400ms"] is True
    assert res["criteria"]["c2_no_class_slower"] is True
    assert res["criteria"]["c3_asr_low_cov_not_worse"] is True
    assert res["criteria"]["all_evaluated_passed"] is True

    # If the short class gets slower, c2 fails.
    rows_reg = [dict(r, play=4100.0) if (r["class"] == "short" and r["variant"] == "on") else r for r in rows]
    res_reg = mfa.analyze_short_first(rows_reg, asr_scores=asr_ok)
    assert res_reg["criteria"]["c2_no_class_slower"] is False
    assert res_reg["criteria"]["all_evaluated_passed"] is False

    # If ASR low-coverage count exceeds off + 1, c3 fails.
    asr_bad = asr_ok + [{"key": "on_2", "variant": "on", "cov": 0.70}]
    res_bad = mfa.analyze_short_first(rows, asr_scores=asr_bad)
    assert res_bad["criteria"]["c3_asr_low_cov_not_worse"] is False
    assert res_bad["criteria"]["all_evaluated_passed"] is False
