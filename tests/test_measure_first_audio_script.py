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


def _ab_rows(plays, rounds=2):
    """plays: [(class, off_ms, on_ms)] per sentence; None means no playback was observed for that turn."""
    rows = []
    for rnd in range(rounds):
        for idx, (cls, off_ms, on_ms) in enumerate(plays):
            rows.append({"round": rnd, "sentence": idx, "class": cls, "variant": "off", "play": off_ms})
            rows.append({"round": rnd, "sentence": idx, "class": cls, "variant": "on", "play": on_ms})
    return rows


FULL = [("short", 4000.0, 3950.0), ("medium", 6500.0, 4200.0), ("long", 8500.0, 4300.0)]


def test_analyze_short_first_does_not_pass_when_every_long_on_turn_has_no_playback():
    # 6 turns per variant; on plays 4 of them, both long on turns never started playing.
    rows = _ab_rows([("short", 4000.0, 3950.0), ("medium", 6500.0, 4200.0), ("long", 8500.0, None)])

    res = mfa.analyze_short_first(rows)

    assert (res["off"]["turns"], res["off"]["played"], res["off"]["not_played"]) == (6, 6, 0)
    assert (res["on"]["turns"], res["on"]["played"], res["on"]["not_played"]) == (6, 4, 2)
    assert res["on"]["play_ms"]["n"] == 4 and res["on"]["play_ms"]["p50"] == 4075.0  # played turns keep their distribution
    assert res["pairing"]["complete_pairs"] == 4 and res["pairing"]["unplayed_pairs"] == [[0, 2], [1, 2]]
    assert res["by_class"]["long"]["speedup_of_medians_ms"] is None  # a timeout is never a zero or fast start
    assert res["criteria"]["c0_every_pair_played_once"] is False
    assert res["criteria"]["c2_no_class_slower"] is None  # no evidence for long, not "not slower"
    assert res["criteria"]["all_evaluated_passed"] is False
    assert res["status"] == "insufficient_evidence"


def test_analyze_short_first_does_not_pass_when_each_variant_misses_a_different_turn():
    rows = _ab_rows(FULL)
    rows[0]["play"] = None  # off, round 0, sentence 0
    rows[-1]["play"] = None  # on, round 1, sentence 2

    res = mfa.analyze_short_first(rows)

    assert res["off"]["not_played"] == 1 and res["on"]["not_played"] == 1
    assert res["pairing"]["complete_pairs"] == 4
    assert res["paired_play_diff_off_minus_on_ms"]["n"] == 4
    assert res["criteria"]["all_evaluated_passed"] is False
    assert res["status"] == "insufficient_evidence"


def test_analyze_short_first_does_not_pass_on_half_written_or_duplicated_pairs():
    base = _ab_rows(FULL)

    res_half = mfa.analyze_short_first(base[:-1])  # the last on turn was never written
    assert res_half["pairing"]["half_pairs"] == [[1, 2]]
    assert res_half["criteria"]["all_evaluated_passed"] is False
    assert res_half["status"] == "insufficient_evidence"

    res_dup = mfa.analyze_short_first(base + [dict(base[-1], play=3000.0)])  # same key and variant written twice
    assert res_dup["pairing"]["duplicate_keys"] == [[1, 2]]
    assert res_dup["pairing"]["complete_pairs"] == 5
    assert res_dup["criteria"]["all_evaluated_passed"] is False
    assert res_dup["status"] == "insufficient_evidence"


def test_analyze_short_first_complete_run_passes_and_a_slower_class_fails():
    res = mfa.analyze_short_first(_ab_rows(FULL))
    assert (res["off"]["turns"], res["off"]["played"], res["off"]["not_played"]) == (6, 6, 0)
    assert res["speedup_of_medians_ms"] == 2300.0
    assert res["paired_play_diff_off_minus_on_ms"]["n"] == 6
    assert res["pairing"] == {
        "keys": 6, "complete_pairs": 6, "half_pairs": [], "duplicate_keys": [], "invalid_keys": [], "unplayed_pairs": [],
    }
    assert [res["by_class"][c]["pairs"] for c in ("short", "medium", "long")] == [2, 2, 2]
    assert res["criteria"]["c1_median_speedup_ge_25pct_and_400ms"] is True
    assert res["criteria"]["c2_no_class_slower"] is True
    assert res["criteria"]["c0_every_pair_played_once"] is True
    assert res["criteria"]["all_evaluated_passed"] is True
    assert res["status"] == "pass"

    slower = [dict(r, play=4100.0) if (r["class"] == "short" and r["variant"] == "on") else r for r in _ab_rows(FULL)]
    res_slow = mfa.analyze_short_first(slower)
    assert res_slow["criteria"]["c2_no_class_slower"] is False
    assert res_slow["status"] == "fail"


def test_analyze_short_first_needs_a_pair_in_every_class_before_no_class_slower_passes():
    res = mfa.analyze_short_first(_ab_rows([("medium", 6500.0, 4200.0)], rounds=1))

    # The medium pair alone looks like a clear win ...
    assert res["criteria"]["c1_median_speedup_ge_25pct_and_400ms"] is True
    assert res["criteria"]["c0_every_pair_played_once"] is True
    assert res["by_class"]["medium"]["speedup_of_medians_ms"] == 2300.0
    # ... but short and long were never measured, so "no class slower" has no evidence.
    assert res["criteria"]["c2_no_class_slower"] is None
    assert res["criteria"]["all_evaluated_passed"] is False
    assert res["status"] == "insufficient_evidence"
    assert [res["by_class"][c]["pairs"] for c in ("short", "medium", "long")] == [0, 1, 0]


def test_analyze_short_first_rejects_pairs_with_mismatched_classes_or_missing_keys():
    mismatched = _ab_rows(FULL)
    mismatched[0] = dict(mismatched[0], **{"class": "long"})  # off says long, on says short for (0, 0)
    no_round = _ab_rows(FULL)
    for r in no_round[:2]:
        del r["round"]  # both sides of the first pair lost their round
    unknown = [dict(r, **{"class": "huge"}) if r["sentence"] == 0 and r["round"] == 0 else r for r in _ab_rows(FULL)]

    for rows, bad_key in ((mismatched, [0, 0]), (no_round, [None, 0]), (unknown, [0, 0])):
        res = mfa.analyze_short_first(rows)
        # Every remaining pair still clears the latency bar and every class still has a pair ...
        assert res["criteria"]["c1_median_speedup_ge_25pct_and_400ms"] is True
        assert res["criteria"]["c2_no_class_slower"] is True
        # ... yet the bad key is no evidence, so the run cannot pass.
        assert res["criteria"]["c0_every_pair_played_once"] is False
        assert res["criteria"]["all_evaluated_passed"] is False
        assert res["status"] == "insufficient_evidence"
        assert res["pairing"]["invalid_keys"] == [bad_key]
        assert res["pairing"]["complete_pairs"] == 5


def test_analyze_short_first_with_no_samples_is_insufficient():
    for rows in ([], _ab_rows([("short", None, None)])):
        res = mfa.analyze_short_first(rows)
        assert res["criteria"]["c1_median_speedup_ge_25pct_and_400ms"] is None
        assert res["criteria"]["all_evaluated_passed"] is False
        assert res["status"] == "insufficient_evidence"


def test_analyze_short_first_asr_criterion_unchanged_on_a_complete_run():
    bad = [{"key": "on_0", "variant": "on", "cov": 0.7}, {"key": "on_1", "variant": "on", "cov": 0.8}]

    res = mfa.analyze_short_first(_ab_rows(FULL), asr_scores=bad)

    assert res["asr"]["on_low_cov_count"] == 2 and res["asr"]["off_low_cov_count"] == 0
    assert res["criteria"]["c3_asr_low_cov_not_worse"] is False
    assert res["status"] == "fail"


def test_analyze_e2e_counts_turns_without_playback():
    played = {"scenario": "miss", "class": "short", "play": 1000.0, "first_audio_play_ms": 990, "first_tts_ready_ms": 600,
              "first_tts_cached": False, "ctxState": "running", "llm_first_token_ms": 800, "first_sentence_parsed_ms": 900,
              "first_tts_queue_wait_ms": 0, "first_tts_synth_ms": 500, "lineAudio": 650, "first_audio_fetch_decode_ms": 50}

    res = mfa.analyze_e2e([{"scenario": "miss", "class": "long", "play": None}, played])["miss"]

    assert (res["turns"], res["played"], res["not_played"]) == (2, 1, 1)
    assert res["not_played_by_class"] == {"short": 0, "medium": 0, "long": 1}
    assert res["first_audio_play_ms_hook"] == {"n": 1, "p50": 1000.0, "p90": 1000.0, "min": 1000.0, "max": 1000.0}
