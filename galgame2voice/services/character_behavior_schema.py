"""Schema defaults, builtin presets, and validation helpers for Character Behavior Packs."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from pydantic import ValidationError

from galgame2voice.schemas.character_behavior import (
    MAX_BEHAVIOR_BYTES,
    CharacterBehaviorConfig,
    EasterEggSpec,
    MilestoneSpec,
    PositiveKeywordRule,
    StoryEventRule,
)
from galgame2voice.services.character_identity import identity_key
from galgame2voice.services.character_package import _match_path_ignoring_case
from galgame2voice.text_encoding import decode_text

BEHAVIOR_FILENAME = "behavior.json"

# Universal compliment keywords shared by all characters unless a pack disables them.
DEFAULT_COMPLIMENT_KEYWORDS: tuple[str, ...] = (
    "可爱", "辛苦了", "喜欢你", "谢谢你", "真棒", "夸你", "好看", "漂亮", "温柔", "爱你", "想你", "开心",
    "太棒了", "真好", "努力", "赞",
)

# Legacy Shiki Natsume identity keys (喫茶ステラ). Another character whose name merely
# contains 夏目 (夏目贵志, "Natsume Rin") does NOT match and never inherits her preset.
_LEGACY_NATSUME_KEYS = frozenset(
    identity_key(name)
    for name in (
        "四季夏目", "夏目", "四季ナツメ", "ナツメ", "四季なつめ", "なつめ",
        "Natsume", "Shiki Natsume", "Natsume Shiki",
    )
)

# Clean generic defaults: universal compliments only, zero character-specific lore.
GENERIC_DEFAULT_BEHAVIOR = CharacterBehaviorConfig(
    version="1.0",
    inherit_default_compliments=True,
    base_turn_points=1,
    max_turn_points=10,
    min_turn_points=-10,
)

# Declarative builtin preset preserving 100% behavioral parity for legacy Shiki Natsume
# packs that do not ship their own behavior.json.
NATSUME_BUILTIN_BEHAVIOR = CharacterBehaviorConfig(
    version="1.0",
    inherit_default_compliments=True,
    base_turn_points=1,
    max_turn_points=10,
    min_turn_points=-10,
    positive_keywords=[
        PositiveKeywordRule(
            id="natsume_compliment",
            keywords=["喜欢夏目"],
            delta=2,
            reason="compliment",
            check_teasing=True,
        ),
        PositiveKeywordRule(
            id="natsume_preference",
            keywords=[
                "星光咖啡馆", "女仆装", "甜鸡尾酒", "咖啡加糖", "大枣", "死神", "咖啡豆",
                "兼职", "高岭之花", "喝一杯", "死神之蝶", "喫茶", "ナツメ", "昂晴",
            ],
            delta=3,
            reason="character_preference",
            check_teasing=False,
        ),
    ],
    easter_eggs=[
        EasterEggSpec(
            id="easter_egg_zaozi",
            title="「枣子姐」的称呼抗议",
            triggers=["枣子姐", "大枣"],
            chinese="都说了不要叫那个名字啦！那是机翻的错……真是的，昂晴你又在取笑我。",
            japanese="その名前で呼ばないでって言ってるでしょ！誤訳のせいなんだから……もう、昂晴ったら。",
            emotion="tsundere",
            min_level=1,
            bonus_delta=0,
        ),
        EasterEggSpec(
            id="easter_egg_faka",
            title="「无情发卡姬」的温柔特例",
            triggers=["发卡姬", "无情发卡姬", "被拒绝"],
            chinese="……以前在学校确实拒绝过很多人呢。但是，现在的我，可不会随便给你发卡哦。",
            japanese="……昔はたくさん断ってきたけど。でも、今の私は、あなたを振ったりしないわ。",
            emotion="shy",
            min_level=2,
            bonus_delta=0,
        ),
        EasterEggSpec(
            id="easter_egg_maid",
            title="秘密的「女仆装」爱好",
            triggers=["女仆装", "女仆", "穿女仆装"],
            chinese="你怎么会知道……穿女仆装是我的个人爱好啦！不许到处乱说，知道了吗？",
            japanese="どうしてそれを……メイド服を着るのは私の趣味よ！誰にも言っちゃダメだからね？",
            emotion="shy",
            min_level=1,
            bonus_delta=0,
        ),
        EasterEggSpec(
            id="easter_egg_drunk",
            title="微醺醉酒外向模式",
            triggers=["喝醉", "喝醉了", "微醺", "鸡尾酒", "再来一杯"],
            chinese="呼……头稍微有点晕呢。昂晴，要不要再陪我喝一杯？今晚……不许走哦。",
            japanese="ふぅ……ちょっとクラクラするかも。昂晴、もう一杯付き合ってくれる？今夜は……帰さないから。",
            emotion="gentle",
            min_level=3,
            bonus_delta=0,
        ),
    ],
    milestones=[
        MilestoneSpec(
            id="milestone_lv1",
            level=1,
            title="初识之缘",
            chinese="（保持着礼貌而略显生硬的距离）欢迎光临星光咖啡馆。请问需要点些什么？",
            japanese="喫茶ステラへようこそ。ご注文はお決まりですか？",
            emotion="normal",
        ),
        MilestoneSpec(
            id="milestone_lv2",
            level=2,
            title="同伴日常",
            chinese="又是你啊……好吧，今天也请多关照了。别总是一副心不在焉的样子哦。",
            japanese="またあなたね……まあいいわ、今日もよろしく。ぼーっとしてないでよね。",
            emotion="tsundere",
        ),
        MilestoneSpec(
            id="milestone_lv3",
            level=3,
            title="信任共鸣",
            chinese="和你在一起聊天，感觉心情平静了许多呢。谢谢你一直陪着我。",
            japanese="あなたと話していると、心が落ち着く気がするの。いつも付き合ってくれてありがとう。",
            emotion="gentle",
        ),
        MilestoneSpec(
            id="milestone_lv4",
            level=4,
            title="羞涩依恋",
            chinese="（脸颊微微泛红）真是的……你最近对我这么温柔，我都快要不习惯了……",
            japanese="もう……最近優しすぎて、なんだか調子が狂っちゃうわよ……",
            emotion="shy",
        ),
        MilestoneSpec(
            id="milestone_lv5",
            level=5,
            title="誓约永恒",
            chinese="昂晴……能够与你相遇、共同经历那些回溯与奇迹，是我一生中最幸福的事。无论未来如何，我都想一直留在你身边。",
            japanese="昂晴……あなたに出会えて、本当に幸せよ。どんな未来が待っていても、ずっとあなたの隣にいたいの。",
            emotion="gentle",
        ),
    ],
)


def _find_behavior_entry(pack_dir: Path) -> tuple[Path | None, bool]:
    """Locates a root behavior.json entry (regular file or symlink, case-insensitive).

    Returns ``(entry_path, ambiguous)`` where ``ambiguous`` is True when multiple
    case-variant entries match ``behavior.json`` (e.g. on case-sensitive filesystems).
    """
    cb_mod = sys.modules.get("galgame2voice.services.character_behavior")
    matcher = getattr(cb_mod, "_match_path_ignoring_case", _match_path_ignoring_case) if cb_mod else _match_path_ignoring_case
    matched, ambiguous = matcher(pack_dir, BEHAVIOR_FILENAME)
    if ambiguous:
        return None, True
    if matched is not None and (matched.is_file() or matched.is_symlink()):
        return matched, False
    return None, False


def format_behavior_validation_error(exc: ValidationError) -> str:
    """Formats Pydantic ValidationError into a concise, creator-friendly summary."""
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(part) for part in err.get("loc", ()))
        msg = str(err.get("msg") or "invalid value")
        entry = f"{loc}: {msg}" if loc else msg
        if entry not in parts:
            parts.append(entry)
        if len(parts) >= 5:
            break
    return "；".join(parts) or str(exc)


def validate_behavior_file(
    pack_dir: Path,
) -> tuple[CharacterBehaviorConfig | None, Path | None, str | None]:
    """Validates optional root ``behavior.json`` inside ``pack_dir``.

    Returns ``(config, behavior_path, error_message)``:
    - ``(None, None, None)`` when no ``behavior.json`` exists.
    - ``(config, path, None)`` when present and valid.
    - ``(None, path_or_none, error_message)`` when present but unsafe, oversized, or invalid.
    """
    try:
        resolved_dir = Path(pack_dir).resolve()
    except OSError as exc:
        return None, None, f"无法访问角色包目录：{exc}"
    if not resolved_dir.is_dir():
        return None, None, None

    behavior_entry, ambiguous = _find_behavior_entry(resolved_dir)
    if ambiguous:
        return None, None, "目录中存在多个仅大小写不同的 behavior.json 文件，请只保留一个"
    if behavior_entry is None:
        return None, None, None

    if behavior_entry.is_symlink():
        return None, behavior_entry, "behavior.json 不能是符号链接"

    try:
        resolved_file = behavior_entry.resolve()
    except OSError as exc:
        return None, behavior_entry, f"无法解析 behavior.json 路径：{exc}"
    if not resolved_file.is_relative_to(resolved_dir):
        return None, behavior_entry, "behavior.json 路径超出角色包目录边界"
    if not resolved_file.is_file():
        return None, behavior_entry, "behavior.json 不是有效的普通文件"

    try:
        stat = resolved_file.stat()
    except OSError as exc:
        return None, resolved_file, f"无法读取 behavior.json 文件信息：{exc}"

    if stat.st_size > MAX_BEHAVIOR_BYTES:
        return (
            None,
            resolved_file,
            f"behavior.json 超过大小上限（{stat.st_size} 字节 > {MAX_BEHAVIOR_BYTES} 字节 / 512 KiB）",
        )

    try:
        raw_text = decode_text(resolved_file.read_bytes())
        raw_json = json.loads(raw_text)
        if not isinstance(raw_json, dict):
            return None, resolved_file, "behavior.json 根节点必须是 JSON 对象"
        config = CharacterBehaviorConfig.model_validate(raw_json)
    except UnicodeDecodeError:
        return None, resolved_file, "behavior.json 的文字编码无法识别，请使用 UTF-8 编码保存"
    except json.JSONDecodeError as exc:
        return None, resolved_file, f"behavior.json 不是有效的 JSON（第 {exc.lineno} 行附近）"
    except ValidationError as exc:
        return None, resolved_file, f"behavior.json 字段校验失败：{format_behavior_validation_error(exc)}"
    except (OSError, ValueError, TypeError) as exc:
        return None, resolved_file, f"behavior.json 校验失败：{exc}"

    return config, resolved_file, None


def _validate_behavior_pack_dir(pack_dir: Path) -> Path:
    """Verifies ``pack_dir`` exists and is a directory, returning its resolved root path."""
    pack_path = Path(pack_dir)
    if not pack_path.exists() or not pack_path.is_dir():
        raise ValueError("角色包目录不存在或无效")
    try:
        pack_root = pack_path.resolve()
    except OSError as exc:
        raise ValueError(f"无法访问角色包目录：{exc}") from exc
    if not pack_root.is_dir():
        raise ValueError("角色包目录不存在或无效")
    return pack_root


def _validate_behavior_target(pack_root: Path, entry: Path) -> None:
    """Rejects symlinks, non-regular entries, or paths escaping ``pack_root``."""
    if entry.is_symlink():
        raise ValueError("behavior.json 不能是符号链接")
    if entry.exists() and not entry.is_file():
        raise ValueError("behavior.json 不是有效的普通文件")
    try:
        resolved = entry.resolve()
    except OSError as exc:
        raise ValueError(f"无法解析 behavior.json 路径：{exc}") from exc
    if not resolved.is_relative_to(pack_root):
        raise ValueError("behavior.json 路径超出角色包目录边界")


__all__ = [
    "BEHAVIOR_FILENAME",
    "DEFAULT_COMPLIMENT_KEYWORDS",
    "GENERIC_DEFAULT_BEHAVIOR",
    "MAX_BEHAVIOR_BYTES",
    "NATSUME_BUILTIN_BEHAVIOR",
    "CharacterBehaviorConfig",
    "EasterEggSpec",
    "MilestoneSpec",
    "PositiveKeywordRule",
    "StoryEventRule",
    "_LEGACY_NATSUME_KEYS",
    "_find_behavior_entry",
    "_validate_behavior_pack_dir",
    "_validate_behavior_target",
    "format_behavior_validation_error",
    "validate_behavior_file",
]
