"""A labelled plain reply that ends with an 情绪： line must not voice that line.

Local models that drop the JSON contract (Qwen2.5 7B / GLM-4 9B on Ollama or LM Studio) write the
contract's three fields as labels: 中文： / 日文： / 情绪：.
"""

import pytest

from galgame2voice.services.streaming_parser import StreamingBilingualParser


@pytest.mark.parametrize(
    ("reply", "emotion"),
    [
        ("中文：早上好呀！今天也要加油哦。\n日文：おはよう！今日も頑張ろうね。\n情绪：开心", "happy"),
        ("中文：诶？你来啦。\n日文：え？来たの。\n情绪：害羞", "shy"),
        ("中文：早上好呀！\n日文：おはよう！\nemotion: happy", "happy"),
    ],
)
@pytest.mark.parametrize("step", [1, 4, 10_000])
def test_emotion_label_line_is_not_voiced(reply, emotion, step):
    parser = StreamingBilingualParser()
    voiced = []
    for i in range(0, len(reply), step):
        _, sentences = parser.feed_chunk(reply[i : i + step])
        voiced += sentences
    zh, ja, remaining = parser.finalize()
    voiced += remaining

    # Setup: read as a labelled plain reply, with the Chinese part shown on its own.
    assert parser.line_scanner.format != "lines"
    assert parser.is_plain_text_fallback
    assert "情绪" not in zh and "emotion" not in zh
    assert parser.emotion_extracted == emotion

    # The Japanese voice reads only the 日文： part, not the emotion label after it.
    assert not any("情绪" in s or "emotion" in s for s in voiced)
    assert "情绪" not in ja and "emotion" not in ja
