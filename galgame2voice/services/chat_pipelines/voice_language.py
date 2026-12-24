"""「配音语言」: a character voiced in Chinese says the line the player reads, so the model writes no Japanese.

Such a line is kept with the same text in ``zh`` and ``ja``: ``ja`` is what the voice says.
"""

from __future__ import annotations

import json
import re
from typing import Any

from galgame2voice.adapters.base import ChatMessage
from galgame2voice.utils.japanese_phonetics import has_kana, is_chinese_voice_text

_RE_HANZI = re.compile(r"[\u4e00-\u9fff]")

JAPANESE_AGAIN_HINT = (
    "【配音语言】前面有些回复没有日语，因为那时用中文配音。现在用日语配音：每行台词都要写 ja，内容是日语。"
)


def speaks_chinese(profile: Any | None) -> bool:
    return getattr(profile, "voice_lang", None) == "zh"


def is_line_in_chinese(zh: str | None, ja: str, *, chinese_voice: bool) -> bool:
    """Whether the voice reads this line as Chinese.

    A line from before the character was switched keeps its Japanese, and 早上好 alone does not
    show its language, so for a Chinese voice it is the same text on both sides that tells.
    """
    if is_chinese_voice_text(ja):
        return True
    return chinese_voice and not has_kana(ja) and (zh is None or zh == ja)


def _change_lines(message: ChatMessage, change: Any) -> ChatMessage:
    """``message`` with ``change`` applied to its lines; anything not in the reply format stays as it is."""
    if message.role != "assistant":
        return message
    try:
        payload = json.loads(message.content)
        lines = change(payload["lines"])
    except (AttributeError, KeyError, TypeError, ValueError):
        return message
    if lines == payload["lines"]:
        return message
    return message.model_copy(update={"content": json.dumps({**payload, "lines": lines}, ensure_ascii=False)})


def _drop_japanese(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{key: value for key, value in line.items() if key != "ja" or line.get("by")} for line in lines]


def _drop_chinese_voice(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    spoken = [line for line in lines if not line.get("aside") and not line.get("by") and _RE_HANZI.search(line["zh"])]
    # One line alike on both sides can be a name; a whole reply was voiced in Chinese.
    if not spoken or any(line.get("ja") != line["zh"] or has_kana(line["zh"]) for line in spoken):
        return lines
    return _drop_japanese(lines)


def replay_for_voice(messages: list[ChatMessage], *, chinese_voice: bool) -> list[ChatMessage]:
    """The replayed replies as the model is asked to write now, so it does not follow the other language.

    Back in Japanese, the system prompt ends by saying so when replies without Japanese are among them.
    """
    if chinese_voice:
        return [_change_lines(message, _drop_japanese) for message in messages]
    result = [_change_lines(message, _drop_chinese_voice) for message in messages]
    changed = any(new is not old for new, old in zip(result, messages, strict=True))
    if changed and result[0].role == "system":
        result[0] = result[0].model_copy(update={"content": f"{result[0].content.rstrip()}\n\n{JAPANESE_AGAIN_HINT}"})
    return result


__all__ = ["JAPANESE_AGAIN_HINT", "is_line_in_chinese", "replay_for_voice", "speaks_chinese"]
