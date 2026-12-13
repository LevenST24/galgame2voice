"""A full-width comma between two reply lines must not drop every line after it.

Chinese-tuned models (Qwen via DashScope, GLM, DeepSeek) already type ， between two fields of a
line; they type it between two line objects too, right after a Japanese or Chinese value.
"""

import pytest

from galgame2voice.services.streaming_parser import StreamingBilingualParser

FIRST = '{"zh": "早上好呀！", "emotion": "happy", "ja": "おはよう！"}'
SECOND = '{"zh": "今天也要加油哦。", "emotion": "gentle", "ja": "今日も頑張ろうね。"}'
THIRD = '{"zh": "我会一直陪着你的。", "emotion": "gentle", "ja": "ずっとそばにいるからね。"}'


@pytest.mark.parametrize(
    "reply",
    [
        '{"lines": [' + FIRST + "，" + SECOND + "，\n" + THIRD + "]}",
        FIRST + "，\n" + SECOND + "，\n" + THIRD,
    ],
    ids=["lines_array", "one_object_per_line"],
)
@pytest.mark.parametrize("step", [1, 5, 10_000])
def test_full_width_comma_between_lines_keeps_every_line(reply, step):
    parser = StreamingBilingualParser()
    shown = ""
    for i in range(0, len(reply), step):
        delta, _ = parser.feed_chunk(reply[i : i + step])
        shown += delta
    zh, ja, _ = parser.finalize()

    # Setup: the reply is read as the lines format and its first line is on the stage.
    assert parser.line_scanner.format == "lines"
    assert shown.startswith("早上好呀！")

    lines = [(line["zh"], line["ja"]) for line in parser.normalized_lines()]
    assert lines == [
        ("早上好呀！", "おはよう！"),
        ("今天也要加油哦。", "今日も頑張ろうね。"),
        ("我会一直陪着你的。", "ずっとそばにいるからね。"),
    ]
    assert shown == zh == "早上好呀！今天也要加油哦。我会一直陪着你的。"
