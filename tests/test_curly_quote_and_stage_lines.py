"""Small local models (gemma3 on Ollama) write curly quotes around values and stage instructions as lines."""

import pytest

from galgame2voice.services.chat_pipelines.line_scanner import LineScanner
from galgame2voice.services.chat_pipelines.stream_persist_policy import classify_empty_completion_error
from galgame2voice.utils.error_types import EMPTY_REPLY_STOPPED_ON_LENGTH, EMPTY_REPLY_UNREADABLE

TAIL = '"emotion": "gentle", "act": {"face": "温柔"}}'
# As gemma3:4b wrote it: “ opens each zh, and either ” or " closes it.
CURLY = (
    '{"lines": [{"zh": “哎呀，你今天有点疲惫呢，是吗？”， "ja": "今日は少し疲れているようですね。", ' + TAIL
    + ', {"zh": “要不要放松一下？", "ja": "気分転換しませんか？", ' + TAIL
    + ', {"zh": "他说“好”就走了。", "ja": "「いいよ」って。", ' + TAIL
    + ', {"zh": “他说“好”就走了。”, "ja": “「うん」って。”, ' + TAIL + "]}"
)


def _scan(text: str, size: int) -> LineScanner:
    scanner = LineScanner()
    for i in range(0, len(text), size):
        scanner.feed(text[i:i + size])
    return scanner


@pytest.mark.parametrize("size", [1, 7, 10_000])
def test_curly_quotes_around_values_keep_every_line(size: int) -> None:
    scanner = _scan(CURLY, size)
    result = scanner.finish()
    assert not result.truncated
    assert [(line.zh, line.ja) for line in result.lines] == [
        ("哎呀，你今天有点疲惫呢，是吗？", "今日は少し疲れているようですね。"),
        ("要不要放松一下？", "気分転換しませんか？"),
        ("他说“好”就走了。", "「いいよ」って。"),
        ("他说“好”就走了。", "「うん」って。"),
    ]
    assert all(line.act == {"face": "温柔"} for line in result.lines)


def test_stage_instruction_is_not_a_spoken_line() -> None:
    text = (
        '{"lines": [{"zh": "好啊，走吧！", "ja": "いいよ、行こう！", "emotion": "happy"}, '
        '{"zh": "scene: builtin_shiori/seaside_sunset", "emotion": "gentle", "act": {"face": "温柔"}}, '
        '{"zh": "motion：点头", "ja": "motion: nod", "emotion": "gentle"}, '
        '{"zh": "Scene: 我们到了。", "ja": "着いたよ。", "emotion": "happy"}]}'
    )
    assert [line.zh for line in _scan(text, 5).finish().lines] == ["好啊，走吧！", "Scene: 我们到了。"]


def test_unreadable_reply_is_not_blamed_on_the_length_limit() -> None:
    assert classify_empty_completion_error(last_finish_reason="stop", lines_truncated=True) == (EMPTY_REPLY_UNREADABLE, False)
    for reason in (None, "length"):
        assert classify_empty_completion_error(last_finish_reason=reason, lines_truncated=True) == (
            EMPTY_REPLY_STOPPED_ON_LENGTH, True,
        )
