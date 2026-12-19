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
