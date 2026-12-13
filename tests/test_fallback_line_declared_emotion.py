"""A whole-reply line follows the reply's own emotion cue, as its voice does, not a keyword in the Japanese."""

import json

import pytest

from tests.test_fallback_line_emotion_matches_voice import _run_reply

# Each reply marks its feeling outside a tts block, while its Japanese holds a keyword
# of another emotion (ごめん is sad, ありがとう is happy).
CUED_REPLIES = [
    ("*笑* 对不起，让你久等了。\n日文：ごめんね、待たせちゃって。", "happy"),
    ("对不起，让你久等了。（笑）\n日文：ごめんね、待たせちゃって。", "happy"),
    (json.dumps({
        "emotion": "sad",
        "chinese": "谢谢你……可是我好寂寞。",
        "japanese": "ありがとう……でも、寂しいよ。",
    }, ensure_ascii=False), "sad"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("raw", "expected"), CUED_REPLIES, ids=["asterisk_cue", "trailing_cue", "top_level_emotion"])
async def test_fallback_line_follows_reply_cue_over_japanese_keyword(tmp_path, mock_gpt_sovits, raw, expected):
    events, voiced = await _run_reply(tmp_path, mock_gpt_sovits, raw)
    assert events[-1]["event"] == "done"
    lines = [event["data"] for event in events if event["event"] == "line"]
    assert len(lines) == 1
    assert {options.get("emotion") for options in voiced} == {expected}
    assert lines[0]["emotion"] == expected, (
        f"portrait emotion {lines[0]['emotion']!r} differs from the voice's {expected!r} reference clip"
    )
