"""
Line validation, text normalization, and speaker-label stripping for the LLM reply scanner.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
import re
from typing import Any

from galgame2voice.services.emotion_classifier import EMOTION_NAME_MAP, strip_leading_emotion_tag
from galgame2voice.utils.japanese_phonetics import is_spoken_dialogue_inside_brackets

EMOTIONS = ("gentle", "happy", "shy", "tsundere", "cool", "sad", "angry")
MOTIONS = ("nod", "bounce", "startle", "sigh", "fidget", "head-shake", "lean-in", "step-back")
MOVES = ("approach", "retreat", "closeup", "left", "right", "center")
FX = ("sweat", "anger", "heart", "sparkle", "question", "exclamation")

_MAX_LINE_TEXT_LEN = 2000
_ACT_TOKEN_KEYS = frozenset(("face", "pose"))
_ACT_WORD_SPECS: dict[str, tuple[tuple[str, ...], bool]] = {
    "motion": (MOTIONS, True),
    "move": (MOVES, False),
    "fx": (FX, True),
}
_RE_ACT_SEP = re.compile(r"[\s_]+")
_RE_ACT_SCENE = re.compile(r"^[A-Za-z0-9_-]{1,64}(?:/[A-Za-z0-9_-]{1,64})?$")
# A place the model names in words because it is not on its list, such as 水族馆.
_RE_ACT_PLACE_NAME = re.compile(r"""^(?=.*[^\x00-\x7f])[^\\/<>{}\[\]"'\x00-\x1f]{1,20}$""")


def shown_text(zh: str, act: Any) -> str:
    """A line's words where a reply is kept as one text: narration and a guest's words stand in brackets there."""
    if not zh or not isinstance(act, dict):
        return zh
    if act.get("by"):
        return f"（{act['by']}：{zh}）"
    return f"（{zh}）" if act.get("aside") is True else zh


@dataclass
class ScannedLine:
    ordinal: int
    zh: str
    ja: str
    emotion: str | None
    act: dict[str, Any]
    issues: list[str] = field(default_factory=list)


@dataclass
class ScanResult:
    format: str  # 'unknown' | 'lines'
    tts: dict[str, Any] | None
    lines: list[ScannedLine]
    truncated: bool
    issues: list[str]
    trailing_text: str


# Markdown bold (**真的**) is not part of a line: the textbox and the LOG would show the asterisks.
# The first branch consumes ambiguous alnum**alnum...** spans unchanged so their closing ** cannot bridge into a later span.
_RE_MARKDOWN_BOLD = re.compile(
    r"(?<!\*)\*\*(?=[^\s*])"
    r"(?:"
    r"(?<=[A-Za-z0-9]\*\*)[A-Za-z0-9]+(?: [A-Za-z0-9]+)*\*\*(?!\*)"
    r"|"
    r"(?!(?<=[A-Za-z0-9]\*\*)[A-Za-z0-9])"
    r"((?:(?!\*\*).)+?)"
    r"(?<=[^\s*])\*\*(?!\*)(?!(?<=[A-Za-z0-9]\*\*)[A-Za-z0-9])"
    r")"
)


def _strip_markdown_bold(text: str) -> str:
    return _RE_MARKDOWN_BOLD.sub(lambda m: m.group(0) if m.group(1) is None else m.group(1), text)


# *脸红* or *照れ*: an action in Markdown asterisks, which the textbox would show as typed.
# The first branch consumes ambiguous alnum*alnum...* spans unchanged so their closing * cannot bridge into a later span.
_RE_ASTERISK_SPAN = re.compile(
    r"(?<!\*)\*(?=[^\s*])"
    r"(?:"
    r"(?<=[A-Za-z0-9]\*)[A-Za-z0-9]+(?: [A-Za-z0-9]+)*\*(?!\*)"
    r"|"
    r"(?!(?<=[A-Za-z0-9]\*)[A-Za-z0-9])"
    r"([^*\s](?:[^*\n]{0,28}[^*\s])?)"
    r"\*(?!\*)(?!(?<=[A-Za-z0-9]\*)[A-Za-z0-9])"
    r")"
)


def _show_asterisk_span(match: re.Match[str]) -> str:
    """An action the voice leaves out is shown in brackets; emphasis like *真的* keeps only its words."""
    inside = match.group(1)
    if inside is None:
        return match.group(0)
    return inside if is_spoken_dialogue_inside_brackets(inside, is_asterisk=True) else f"（{inside}）"


def show_asterisk_actions(text: str) -> str:
    """Shows *脸红* as （脸红） and *真的* as 真的."""
    return _RE_ASTERISK_SPAN.sub(_show_asterisk_span, text)


def _act_word(value: Any, allowed: tuple[str, ...]) -> Any:
    """Reads Head_Shake, lean in or close-up as head-shake, lean-in and closeup.

    A list such as ["heart"] gives its first allowed word, and an empty list gives None.
    """
    if isinstance(value, list):
        if not value:
            return None
        words = [_act_word(item, allowed) for item in value if isinstance(item, str)]
        return next((word for word in words if word in allowed), value)
    if not isinstance(value, str):
        return value
    word = _RE_ACT_SEP.sub("-", value.strip().lower())
    return "closeup" if word == "close-up" else word


# "scene: cafe_stella/amusement_park" written as a line: a stage instruction, not something to say.
_RE_STAGE_INSTRUCTION = re.compile(
    r"^(?:act\.)?(?:scene|face|pose|motion|move|fx|emotion)\s*[:：]\s*[\w·/-]{1,129}$", re.IGNORECASE
)


def _normalize_line_text(raw: Any, field_name: str, issues: list[str]) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        issues.append(f"{field_name} must be a string, got {type(raw).__name__}")
        return ""
    text = show_asterisk_actions(_strip_markdown_bold(raw)).strip()
    if _RE_STAGE_INSTRUCTION.fullmatch(text):
        issues.append(f"{field_name} is a stage instruction and was dropped: {text!r}")
        return ""
    if len(text) > _MAX_LINE_TEXT_LEN:
        text = text[:_MAX_LINE_TEXT_LEN]
        issues.append(f"{field_name} exceeds {_MAX_LINE_TEXT_LEN} characters and was capped")
    return text


def _resolve_emotion(raw_emotion: Any, fallback: str | None, issues: list[str]) -> str | None:
    normalized = raw_emotion.strip().lower() if isinstance(raw_emotion, str) else None
    if normalized is not None:
        # Same aliases the legacy parser accepts, so 生气 / 开心 map to angry / happy.
        normalized = EMOTION_NAME_MAP.get(normalized, normalized)
    if normalized is not None and normalized in EMOTIONS:
        return normalized
    issues.append(f"invalid or missing emotion: {raw_emotion!r}")
    return fallback


def _validate_act_token(key: str, value: Any, act: dict[str, Any], issues: list[str]) -> None:
    if isinstance(value, str) and 1 <= len(value) <= 40 and "/" not in value and "\\" not in value:
        act[key] = value
        return
    issues.append(f"invalid act {key}: {value!r}")


def _validate_act_word(
    key: str,
    value: Any,
    allowed: tuple[str, ...],
    allow_none: bool,
    act: dict[str, Any],
    issues: list[str],
) -> None:
    normalized = _act_word(value, allowed)
    if (allow_none and normalized is None) or (isinstance(normalized, str) and normalized in allowed):
        act[key] = normalized
        return
    issues.append(f"invalid act {key}: {normalized!r}")


def _validate_act_blush(value: Any, act: dict[str, Any], issues: list[str]) -> None:
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        value = value.strip().lower() == "true"
    if isinstance(value, bool):
        act["blush"] = value
        return
    issues.append(f"invalid act blush: {value!r}")


def _validate_act_scene(value: Any, act: dict[str, Any], issues: list[str]) -> None:
    if isinstance(value, str):
        cleaned = value.strip()
        if _RE_ACT_SCENE.fullmatch(cleaned) or _RE_ACT_PLACE_NAME.fullmatch(cleaned):
            act["scene"] = cleaned
            return
    issues.append(f"invalid act scene: {value!r}")


def _validate_act_entry(key: Any, value: Any, act: dict[str, Any], issues: list[str]) -> None:
    if key in _ACT_TOKEN_KEYS:
        _validate_act_token(key, value, act, issues)
        return
    if key in _ACT_WORD_SPECS:
        allowed, allow_none = _ACT_WORD_SPECS[key]
        _validate_act_word(key, value, allowed, allow_none, act, issues)
        return
    if key == "blush":
        _validate_act_blush(value, act, issues)
        return
    if key == "scene":
        _validate_act_scene(value, act, issues)
        return
    if key == "outfit":
        issues.append("act outfit is rejected")
        return
    issues.append(f"rejected act key: {key!r}")


def _validate_act(raw_act: Any, issues: list[str]) -> dict[str, Any]:
    if raw_act is None:
        return {}
    if not isinstance(raw_act, dict):
        issues.append(f"act must be a dict, got {type(raw_act).__name__}")
        return {}
    act: dict[str, Any] = {}
    for key, value in raw_act.items():
        _validate_act_entry(key, value, act, issues)
    return act


def _validate_aside(obj: dict[str, Any], ordinal: int, issues: list[str]) -> ScannedLine | None:
    """Narration (see narration.py). It has no voice and no face of its own, but may lead somewhere else."""
    aside = obj["aside"]
    zh = _normalize_line_text(obj.get("zh") or (aside if isinstance(aside, str) else None), "zh", issues)
    if len(zh) > 2 and zh[0] in "（(" and zh[-1] in "）)" and not re.search(r"[（(）)]", zh[1:-1]):
        zh = zh[1:-1].strip()
    if not zh:
        issues.append(f"empty narration at ordinal {ordinal} skipped")
        return None
    act = _validate_act(obj.get("act"), issues)
    act = {"aside": True, **{key: act[key] for key in ("scene",) if key in act}}
    return ScannedLine(ordinal=ordinal, zh=zh, ja="", emotion=None, act=act, issues=list(issues))


def validate_line(obj: Any, ordinal: int = 0) -> tuple[ScannedLine | None, list[str]]:
    """
    Validates a single line object.
    Returns (ScannedLine, issues) if valid, or (None, issues) if dropped.
    """
    issues: list[str] = []
    if not isinstance(obj, dict):
        issues.append(f"non-object element at ordinal {ordinal} skipped: {type(obj).__name__}")
        return None, issues

    if obj.get("aside") is True or (isinstance(obj.get("aside"), str) and not obj.get("ja")):
        return _validate_aside(obj, ordinal, issues), issues

    # Some models keep the legacy field names inside a line; read them rather than drop the line.
    raw_zh = obj.get("zh") if obj.get("zh") is not None else obj.get("chinese")
    raw_ja = obj.get("ja") if obj.get("ja") is not None else obj.get("japanese")

    zh = _normalize_line_text(raw_zh, "zh", issues)
    ja = _normalize_line_text(raw_ja, "ja", issues)

    # A tag like 【害羞】 / 【恥ずかしい】 before the line would be shown and voiced.
    tag_emotion_zh, zh = strip_leading_emotion_tag(zh)
    tag_emotion_ja, ja = strip_leading_emotion_tag(ja)
    if not zh and not ja:
        issues.append("both zh and ja are empty")
        return None, issues

    emotion = _resolve_emotion(obj.get("emotion"), tag_emotion_zh or tag_emotion_ja, issues)
    act = _validate_act(obj.get("act"), issues)
    # Small models also write these next to ``act``. A scene there is often a mere wish, so it stays out.
    for key in ("face", "pose", "motion"):
        if key not in act and obj.get(key) is not None:
            _validate_act_entry(key, obj[key], act, issues)
    if isinstance(obj.get("by"), str) and obj["by"].strip():
        act["by"] = obj["by"].strip()
    line = ScannedLine(
        ordinal=ordinal,
        zh=zh,
        ja=ja,
        emotion=emotion,
        act=act,
        issues=list(issues),
    )
    return line, issues


def aggregate(lines: list[ScannedLine]) -> tuple[str, str]:
    """Joins zh and ja from lines with empty string."""
    return "".join(shown_text(line.zh, line.act) for line in lines), "".join(line.ja for line in lines)


# A short name label opening a line: 芳乃：, 【芳乃】, 【芳乃】：, [芳乃] or [芳乃]：.
_RE_LEADING_NAME_LABEL = re.compile(
    r"^\s*(?:【([^【】]{1,12})】[ \t]*[:：]?|\[([^\[\]]{1,12})\][ \t]*[:：]?|([^\s:：「」『』（）()【】\[\]]{1,12})[ \t]*[:：])\s*"
)


@lru_cache(maxsize=128)
def _compile_named_label_re(name: str) -> re.Pattern[str]:
    escaped = re.escape(name)
    return re.compile(
        rf"^\s*(?:【\s*{escaped}\s*】[ \t]*[:：]?|\[\s*{escaped}\s*\][ \t]*[:：]?|{escaped}[ \t]*[:：])\s*"
    )


def _match_named_label(text: str, name: str) -> int | None:
    """Returns slice offset after a leading label matching the character's exact name."""
    match = _compile_named_label_re(name).match(text)
    if not match or not text[match.end() :].strip():
        return None
    return match.end()


def _leading_name_label(text: str) -> tuple[str, int] | None:
    match = _RE_LEADING_NAME_LABEL.match(text)
    if not match:
        return None
    rest = text[match.end() :]
    if not rest.strip():
        return None
    label = next(group for group in match.groups() if group is not None).strip()
    if match.group(3) is not None and (label.isdigit() or rest.startswith("//")):
        return None
    return label, match.end()


def strip_speaker_label(zh: str, ja: str, name: str | None) -> tuple[str, str]:
    """Drops the speaking character's own name written before a line, as in 芳乃：早上好.

    The window already shows who speaks, and the voice would read the name aloud. The
    Japanese side often spells the name in kana (ムラサメ：), so its label goes too
    when the Chinese side had one.
    """
    name = (name or "").strip()
    if not name:
        return zh, ja
    zh_end = _match_named_label(zh, name)
    ja_end = _match_named_label(ja, name)
    if zh_end is not None:
        zh = zh[zh_end:]
    if ja_end is not None:
        return zh, ja[ja_end:]
    if zh_end is None:
        return zh, ja
    ja_label = _leading_name_label(ja)
    if ja_label is None:
        return zh, ja
    zh_next = _leading_name_label(zh)
    if zh_next is None or zh_next[0] != ja_label[0]:
        ja = ja[ja_label[1] :]
    return zh, ja
