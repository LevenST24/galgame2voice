"""P2b reply contract, old-format prompt stripping and history replay."""

from __future__ import annotations

import json
import re
from typing import Any

from galgame2voice.services.chat_pipelines.acting_menu import pick_face_labels
from galgame2voice.services.chat_pipelines.line_builder import build_lines
from galgame2voice.services.chat_pipelines.line_scanner import EMOTIONS, FX, MOTIONS, MOVES

# Generic old-format markers carried by the shared local character-prompt template.
OLD_FORMAT_HEADER = "【输出契约与情绪控制】"
OLD_FORMAT_START = "重要：你必须严格输出如下 JSON 格式"
OLD_FORMAT_END = '"japanese": "对应的口语化日文台词"}'
_LEGACY_BILINGUAL_OUTPUT_CONTRACT = (
    "【输出格式】请始终只输出如下 JSON，不要包含 Markdown 标记或多余文字。"
    "在最开头根据语境动态决定语音推理参数（speed 语速: 0.5~1.5, temp 温度: 0.60~1.20, "
    "emotion 情绪: gentle|shy|happy|tsundere|cool|sad|angry）；japanese 是与 chinese 意思一致、"
    "适合配音朗读的口语化日语：\n"
    '{"tts": {"speed": 1.05, "temp": 0.95, "emotion": "gentle"}, '
    '"chinese": "给玩家看的中文内容", "japanese": "对应的口语化日语音频台词"}'
)


_RE_CHOICES_THINK_CLOSED = re.compile(
    r"<\s*(think(?:ing)?|thought|reasoning)\b(?:[^>]*?/\s*>|[^>]*>.*?</\s*\1\s*>)",
    flags=re.IGNORECASE | re.DOTALL,
)
_RE_CHOICES_THINK_UNCLOSED = re.compile(
    r"<\s*(think(?:ing)?|thought|reasoning)\b.*$",
    flags=re.IGNORECASE | re.DOTALL,
)
_RE_CHOICES_THINK_ORPHAN_CLOSE = re.compile(
    r"^.*</\s*(think(?:ing)?|thought|reasoning)\b[^>]*>",
    flags=re.IGNORECASE | re.DOTALL,
)
_RE_CHOICES_MD_FENCE = re.compile(r"```(?:json)?\s*|```", flags=re.IGNORECASE)
_RE_CHOICES_CONTROL_WS = re.compile(r"[\r\n\t]+")


def normalize_reply_choices(
    raw_choices: Any,
    *,
    max_choices: int = 4,
    max_chars: int = 80,
) -> list[str]:
    """Normalizes candidate player branch choices.

    Strips whitespace, drops non-strings, blanks, and entries longer than ``max_chars``,
    deduplicates preserving order, caps at ``max_choices``, and returns ``[]`` when fewer
    than 2 valid choices remain.
    """
    if not isinstance(raw_choices, list) or max_choices < 2 or max_chars < 1:
        return []
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_choices:
        if not isinstance(item, str):
            continue
        text = _RE_CHOICES_CONTROL_WS.sub(" ", item).strip()
        if not text or len(text) > max_chars:
            continue
        if text not in seen:
            seen.add(text)
            cleaned.append(text)
            if len(cleaned) >= max_choices:
                break
    return cleaned if len(cleaned) >= 2 else []


def extract_reply_choices(
    raw_text: str,
    *,
    max_choices: int = 4,
    max_chars: int = 80,
) -> list[str]:
    """Safely parses optional top-level ``choices`` from a completed JSON (or fenced JSON) reply.

    Never raises and never disrupts ``lines`` parsing; returns ``[]`` if fewer than 2 valid
    choices are present.
    """
    if not isinstance(raw_text, str) or not raw_text.strip() or max_choices < 2 or max_chars < 1:
        return []
    cleaned = raw_text
    prev = None
    while prev != cleaned:
        prev = cleaned
        cleaned = _RE_CHOICES_THINK_CLOSED.sub("", cleaned)
    cleaned = _RE_CHOICES_THINK_UNCLOSED.sub("", cleaned)
    cleaned = _RE_CHOICES_THINK_ORPHAN_CLOSE.sub("", cleaned)
    cleaned = _RE_CHOICES_MD_FENCE.sub("", cleaned).strip()
    if '"choices"' not in cleaned or "{" not in cleaned:
        return []

    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return normalize_reply_choices(
                parsed.get("choices"),
                max_choices=max_choices,
                max_chars=max_chars,
            )
        return []
    except Exception:
        pass

    decoder = json.JSONDecoder()
    pos = 0
    attempts = 0
    text_len = len(cleaned)
    while pos < text_len and attempts < 32:
        start = cleaned.find("{", pos)
        if start == -1:
            break
        attempts += 1
        try:
            obj, end = decoder.raw_decode(cleaned, start)
        except Exception:
            pos = start + 1
            continue
        if isinstance(obj, dict) and "choices" in obj:
            choices = normalize_reply_choices(
                obj.get("choices"),
                max_choices=max_choices,
                max_chars=max_chars,
            )
            if choices:
                return choices
        pos = max(end, start + 1)
    return []


# What each small motion looks like on stage, so the model can match it to a line.
_MOTION_HINTS = {
    "nod": "点头", "bounce": "雀跃", "startle": "吓一跳", "sigh": "叹气", "fidget": "扭捏",
    "head-shake": "摇头", "lean-in": "凑近", "step-back": "后仰",
}


def _face_rule(menu: dict | None, faces: list[str], poses: list[str]) -> str:
    """Which expressions may be written, listed per pose when the poses are drawn with different ones."""
    look_faces = menu.get("look_faces") if isinstance(menu, dict) else None
    groups: dict[tuple[str, ...], list[str]] = {}
    if len(poses) >= 2 and isinstance(look_faces, dict):
        for pose in poses:
            labels = tuple(pick_face_labels(look_faces.get(pose) or []))
            if labels:
                groups.setdefault(labels, []).append(pose)
    if len(groups) > 1:
        listed = "；".join(f"{'、'.join(labels)}（pose 是 {'、'.join(ids)} 时）" for labels, ids in groups.items())
        return f"face 通常每行都给出，写表情名，不写姿势代号，只能取：{listed}。"
    return "face 通常每行都给出，只能取：" + "、".join(faces) + "。" if faces else ""


def render_lines_contract(menu: dict | None) -> str:
    """Renders compact Chinese instructions for the per-line JSON reply format."""
    emotions = "|".join(EMOTIONS)
    faces: list[str] = []
    if isinstance(menu, dict) and isinstance(menu.get("faces"), list):
        faces = [label for label in menu["faces"] if isinstance(label, str) and label]
    poses = menu.get("poses", []) if isinstance(menu, dict) else []
    face_rule = _face_rule(menu, faces, poses)
    act_example = '"act": {"face": "表情标签"}' if face_rule else '"act": {}'
    allow_pose = len(poses) >= 2
    if allow_pose:
        example = {"face": "表情标签"} if face_rule else {}
        example["pose"] = poses[0]
        act_example = '"act": ' + json.dumps(example, ensure_ascii=False)

    parts = [
        "【输出格式】请始终只输出如下 JSON，不要包含 Markdown 标记或多余文字：",
        '{"lines": ['
        f'{{"zh": "给玩家看的中文台词", "ja": "意思相同的口语化日语台词", '
        f'"emotion": "gentle", {act_example}}}]}}',
        f"每行只写一句适合配音朗读的话，zh 与 ja 意思一致；emotion 必填，只能是 {emotions}。",
        "tts 可省略：省略时每句按自己的情绪自动调节语速和语气；只有整段需要统一语气时才写在 lines 前，"
        '如 "tts": {"speed": 1.0, "temp": 0.9, "emotion": "gentle"}，speed 0.5~1.5、temp 0.6~1.2。',
        ("act 可省略；不要输出 index、audio 或 outfit。" if allow_pose else
         "act 可省略；不要输出 index、audio、outfit 或 pose。"),
    ]
    if allow_pose:
        names = menu.get("pose_names", {}) if isinstance(menu, dict) else {}
        choices = "、".join(f"{pid}（{names.get(pid, pid)}）" for pid in poses)
        parts.append(
            f"pose 可省略，只能取：{choices}；省略时保持当前姿势。"
            "心情或话题变了就在那一句换个合适的姿势，别一直站着不动；一次回复最多换两次，不要每句都换。"
        )
    if face_rule:
        parts.append(face_rule)
    parts.append(
        "motion 是配合台词的小动作，一次回复用一两次，其余行不写；允许值："
        + "、".join(f"{motion}（{_MOTION_HINTS[motion]}）" for motion in MOTIONS) + "。"
    )
    parts.append("move 可省略，只在人物真的移动时使用，不要每句都动：approach 走近一档、retreat 退后一档、closeup 特写、left 左移一档、right 右移一档、center 回到中间。")
    parts.append("fx 很少使用，大多数行不写；允许值：" + "、".join(FX) + "。")
    if isinstance(menu, dict) and menu.get("blush"):
        parts.append("blush 仅在需要时设为 true，省略或 false 表示不添加。")
    scenes = menu.get("scenes", []) if isinstance(menu, dict) else []
    valid_scenes = [sid for sid in scenes if isinstance(sid, str) and sid]
    if valid_scenes:
        scene_names = menu.get("scene_names", {}) if isinstance(menu, dict) else {}
        scene_choices = "、".join(
            f"{sid}（{scene_names[sid]}）"
            if isinstance(scene_names, dict) and isinstance(scene_names.get(sid), str) and scene_names[sid] and scene_names[sid] != sid
            else sid
            for sid in valid_scenes
        )
        parts.append(
            "scene 用来切换背景地点：你和玩家真的动身去别处时（例如玩家说去某个地方而你答应了），在出发或到达的那一句写一次；"
            f"只是提到某处、你没答应或地点没变时不写。从这里选：{scene_choices}。"
            "要去的地方不在上面时，scene 直接写中文地名，如 \"水族馆\"。"
        )
    parts.append(
        'choices 可省略，仅在剧情面临明显分支选择时附在 lines 外层，给 2~3 条简短玩家选项（如 ["答应一起去", "先问问原因"]），普通对话不要输出。'
    )
    return "\n".join(parts)


def render_lines_schema(menu: dict | None) -> dict[str, Any]:
    """The JSON Schema of the reply that ``render_lines_contract`` describes, for servers that can enforce one.

    Fields keep the order the contract shows them in, because the voice of a line starts once its
    zh, ja and emotion are written.
    """
    menu = menu if isinstance(menu, dict) else {}
    act: dict[str, Any] = {}
    look_faces = menu.get("look_faces")
    face_lists = list(look_faces.values()) if isinstance(look_faces, dict) and look_faces else [menu.get("faces")]
    faces = list(dict.fromkeys(
        label for labels in face_lists for label in pick_face_labels(list(labels or [])) if isinstance(label, str) and label
    ))
    if faces:
        act["face"] = {"type": "string", "enum": faces}
    poses = menu.get("poses") or []
    if len(poses) >= 2:
        act["pose"] = {"type": "string", "enum": list(poses)}
    act["motion"] = {"type": "string", "enum": list(MOTIONS)}
    act["move"] = {"type": "string", "enum": list(MOVES)}
    act["fx"] = {"type": "string", "enum": list(FX)}
    if menu.get("blush"):
        act["blush"] = {"type": "boolean"}
    if menu.get("scenes"):
        # Left open: the contract also lets the model name a place that is not listed.
        act["scene"] = {"type": "string"}
    line = {
        "type": "object",
        "properties": {
            "zh": {"type": "string"},
            "ja": {"type": "string"},
            "emotion": {"type": "string", "enum": list(EMOTIONS)},
            "act": {
                "type": "object", "properties": act, "required": ["face"] if faces else [], "additionalProperties": False,
            },
        },
        "required": ["zh", "ja", "emotion", "act"],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {
            "lines": {"type": "array", "items": line, "minItems": 1},
            "choices": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["lines"],
        "additionalProperties": False,
    }


def strip_old_format_block(system_prompt: str) -> str:
    """Removes the legacy bilingual contract and the shared old-format prompt section."""
    if not system_prompt:
        return system_prompt

    text = system_prompt
    changed = False
    if _LEGACY_BILINGUAL_OUTPUT_CONTRACT in text:
        text = text.replace(_LEGACY_BILINGUAL_OUTPUT_CONTRACT, "")
        changed = True

    while True:
        start = text.find(OLD_FORMAT_START)
        if start == -1:
            break
        end = text.find(OLD_FORMAT_END, start)
        if end == -1:
            break
        end += len(OLD_FORMAT_END)

        block_start = start
        header = text.rfind(OLD_FORMAT_HEADER, 0, start)
        if header != -1 and not text[header + len(OLD_FORMAT_HEADER):start].strip():
            block_start = header

        prefix = text[:block_start].rstrip()
        suffix = text[end:].lstrip() if not prefix else text[end:]
        text = prefix + suffix
        changed = True

    return text.strip() if changed else text


def format_lines_turn(
    lines: list[dict[str, Any]] | None,
    *,
    chinese: str,
    japanese: str,
    emotion: str | None,
    tts: dict[str, Any] | None = None,
) -> str:
    """Replays an assistant turn in the per-line format, rebuilding legacy text when needed."""
    if lines is None:
        lines = build_lines(chinese, japanese, emotion)

    fallback_emotion = emotion or "gentle"
    tts_data = tts if isinstance(tts, dict) else {}
    replayed: list[dict[str, Any]] = []
    for line in lines:
        if not isinstance(line, dict):
            continue
        act = line.get("act")
        if isinstance(act, dict) and act.get("place"):
            # The model wrote the place name as its scene; show it its own format again.
            act = {**{k: v for k, v in act.items() if k != "place"}, "scene": act["place"]}
        replayed.append({
            "zh": line.get("zh") or "",
            "ja": line.get("ja") or "",
            "emotion": line.get("emotion") or fallback_emotion,
            "act": act if isinstance(act, dict) else {},
        })

    payload: dict[str, Any] = {}
    if tts_data:
        payload["tts"] = {
            "speed": tts_data.get("speed", 1.0),
            "temp": tts_data.get("temp", 1.0),
            "emotion": tts_data.get("emotion") or fallback_emotion,
        }
    payload["lines"] = replayed
    return json.dumps(payload, ensure_ascii=False)


__all__ = [
    "extract_reply_choices",
    "format_lines_turn",
    "normalize_reply_choices",
    "render_lines_contract",
    "render_lines_schema",
    "strip_old_format_block",
]
