"""Character Behavior Pack loader, mtime cache, and declarative builtin presets.

Resolves the active character's `CharacterBehaviorConfig` in priority order:
1. Custom `characters/<pack>/behavior.json` (strictly validated; invalid files log a warning
   and fall back safely to `GENERIC_DEFAULT_BEHAVIOR`).
2. Declarative builtin Shiki Natsume preset ONLY when the character matches legacy Natsume
   and has no custom `behavior.json`.
3. Clean generic defaults (`GENERIC_DEFAULT_BEHAVIOR`) with zero Natsume-specific strings.
"""

from __future__ import annotations

from collections.abc import Iterable
import json
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from galgame2voice.schemas.character_behavior import (
    MAX_BEHAVIOR_BYTES,
    CharacterBehaviorConfig,
    EasterEggSpec,
    MilestoneSpec,
    PositiveKeywordRule,
    StoryEventRule,
)
from galgame2voice.services.character_identity import _bilingual_parts, identity_key
from galgame2voice.services.character_package import _match_path_ignoring_case
from galgame2voice.text_encoding import decode_text

logger = logging.getLogger("galgame2voice.services.character_behavior")

BEHAVIOR_FILENAME = "behavior.json"
_BEHAVIOR_CACHE_MAX = 256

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

# Cache entry: resolved behavior.json path -> ((mtime_ns, size), validated config or None if invalid)
_BEHAVIOR_CACHE: dict[str, tuple[tuple[int, int], CharacterBehaviorConfig | None]] = {}
_BEHAVIOR_CACHE_LOCK = threading.Lock()
_BEHAVIOR_IO_LOCK = threading.Lock()


def clear_behavior_cache() -> None:
    """Clears cached behavior.json configs (used by tests and rescan hooks)."""
    with _BEHAVIOR_CACHE_LOCK:
        _BEHAVIOR_CACHE.clear()


def clear_behavior_config_cache() -> None:
    """Alias for ``clear_behavior_cache`` used by rescan and import hooks."""
    clear_behavior_cache()


def is_legacy_natsume_character(character_name: str | None) -> bool:
    """Whether ``character_name`` matches legacy Shiki Natsume (or None for legacy unspecified callers)."""
    if character_name is None:
        return True
    if not isinstance(character_name, str) or not character_name.strip():
        return False
    if identity_key(character_name) in _LEGACY_NATSUME_KEYS:
        return True
    parts = _bilingual_parts(character_name)
    return bool(parts) and all(part in _LEGACY_NATSUME_KEYS for part in parts)


def _find_behavior_entry(pack_dir: Path) -> tuple[Path | None, bool]:
    """Locates a root behavior.json entry (regular file or symlink, case-insensitive).

    Returns ``(entry_path, ambiguous)`` where ``ambiguous`` is True when multiple
    case-variant entries match ``behavior.json`` (e.g. on case-sensitive filesystems).
    """
    matched, ambiguous = _match_path_ignoring_case(pack_dir, BEHAVIOR_FILENAME)
    if ambiguous:
        return None, True
    if matched is not None and (matched.is_file() or matched.is_symlink()):
        return matched, False
    return None, False


def _find_behavior_file(pack_dir: Path) -> Path | None:
    """Locates behavior.json inside ``pack_dir`` (with case-insensitive fallback for cross-OS packs)."""
    direct = pack_dir / BEHAVIOR_FILENAME
    if direct.is_file():
        return direct
    matched, _ambiguous = _match_path_ignoring_case(pack_dir, BEHAVIOR_FILENAME)
    return matched if matched is not None and matched.is_file() else None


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


def _load_behavior_file_with_status(pack_dir: Path) -> tuple[CharacterBehaviorConfig | None, bool]:
    """Loads and validates `behavior.json` from ``pack_dir``.

    Returns `(config, file_present)`:
    - `(config, True)` when a valid `behavior.json` was loaded.
    - `(None, True)` when `behavior.json` exists but is invalid/unreadable (logged warning).
    - `(None, False)` when no `behavior.json` exists in ``pack_dir``.
    """
    try:
        resolved_dir = Path(pack_dir).resolve()
        if not resolved_dir.is_dir():
            return None, False
        behavior_path = _find_behavior_file(resolved_dir)
        if behavior_path is None:
            return None, False
        resolved_file = behavior_path.resolve()
        if not resolved_file.is_relative_to(resolved_dir):
            logger.warning("Rejected out-of-package behavior.json path: %s", resolved_file)
            return None, True
        stat = resolved_file.stat()
    except OSError as exc:
        logger.warning("Could not access behavior.json in %s: %s", pack_dir, exc)
        return None, True

    cache_key = os.fspath(resolved_file)
    sig = (stat.st_mtime_ns, stat.st_size)

    with _BEHAVIOR_CACHE_LOCK:
        cached = _BEHAVIOR_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig:
            return cached[1], True

    config: CharacterBehaviorConfig | None = None
    if stat.st_size > MAX_BEHAVIOR_BYTES:
        logger.warning(
            "Ignoring behavior.json at %s: file size %d exceeds limit (%d bytes); falling back to defaults.",
            resolved_file, stat.st_size, MAX_BEHAVIOR_BYTES,
        )
    else:
        try:
            raw_text = decode_text(resolved_file.read_bytes())
            raw_json = json.loads(raw_text)
            if not isinstance(raw_json, dict):
                raise ValueError("behavior.json root must be a JSON object")
            config = CharacterBehaviorConfig.model_validate(raw_json)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValidationError, ValueError, TypeError) as exc:
            logger.warning(
                "Invalid behavior.json at %s (%s); falling back to generic defaults.",
                resolved_file, exc,
            )
            config = None

    with _BEHAVIOR_CACHE_LOCK:
        if len(_BEHAVIOR_CACHE) >= _BEHAVIOR_CACHE_MAX and cache_key not in _BEHAVIOR_CACHE:
            _BEHAVIOR_CACHE.pop(next(iter(_BEHAVIOR_CACHE)), None)
        _BEHAVIOR_CACHE[cache_key] = (sig, config)

    return config, True


def load_character_behavior(pack_dir: Path) -> CharacterBehaviorConfig | None:
    """Loads and validates `behavior.json` from a character pack directory, or returns None."""
    config, _present = _load_behavior_file_with_status(pack_dir)
    return config


def _lookup_package_dir(character_name: str) -> tuple[Path | None, str | None]:
    """Resolves a discovered character package directory and canonical manifest name, if available."""
    try:
        from galgame2voice.services.character_manager import get_character_manager

        pkg = get_character_manager().get_character(character_name)
    except Exception as exc:
        logger.debug("Character package lookup skipped for %r: %s", character_name, exc)
        return None, None
    if pkg is None or not getattr(pkg, "is_valid", True):
        return None, None
    folder = getattr(pkg, "folder", None)
    if folder is None:
        return None, None
    own_name = getattr(getattr(pkg, "manifest", None), "name", None)
    return Path(folder), own_name if isinstance(own_name, str) else None


def resolve_character_behavior_with_source(
    character_name: str | None = None,
    *,
    pack_dir: Path | None = None,
) -> tuple[CharacterBehaviorConfig, bool]:
    """Resolves ``(behavior_config, has_behavior_pack)`` for a character.

    ``has_behavior_pack`` is True only when a valid custom ``behavior.json`` was loaded
    from the character's package directory.
    """
    if pack_dir is not None:
        config, file_present = _load_behavior_file_with_status(pack_dir)
        if config is not None:
            return config, True
        if file_present:
            return GENERIC_DEFAULT_BEHAVIOR, False
        if character_name is not None and is_legacy_natsume_character(character_name):
            return NATSUME_BUILTIN_BEHAVIOR, False
        return GENERIC_DEFAULT_BEHAVIOR, False

    if character_name is None:
        return NATSUME_BUILTIN_BEHAVIOR, False

    clean_name = character_name.strip() if isinstance(character_name, str) else ""
    if not clean_name:
        return GENERIC_DEFAULT_BEHAVIOR, False

    discovered_dir, own_name = _lookup_package_dir(clean_name)
    if discovered_dir is not None:
        config, file_present = _load_behavior_file_with_status(discovered_dir)
        if config is not None:
            return config, True
        if file_present:
            return GENERIC_DEFAULT_BEHAVIOR, False
        if is_legacy_natsume_character(clean_name) or (
            own_name is not None and is_legacy_natsume_character(own_name)
        ):
            return NATSUME_BUILTIN_BEHAVIOR, False
        return GENERIC_DEFAULT_BEHAVIOR, False

    if is_legacy_natsume_character(clean_name):
        return NATSUME_BUILTIN_BEHAVIOR, False
    return GENERIC_DEFAULT_BEHAVIOR, False


def resolve_character_behavior(
    character_name: str | None = None,
    *,
    pack_dir: Path | None = None,
) -> CharacterBehaviorConfig:
    """Resolves the effective `CharacterBehaviorConfig` for a character.

    - When ``pack_dir`` is provided (or discovered via ``CharacterManager``):
      - Valid ``behavior.json`` wins.
      - Invalid ``behavior.json`` falls back safely to ``GENERIC_DEFAULT_BEHAVIOR``.
      - Missing ``behavior.json`` uses ``NATSUME_BUILTIN_BEHAVIOR`` only if the character
        matches legacy Shiki Natsume (never when ``pack_dir`` is passed with ``character_name=None``).
    - When no package directory exists:
      - Uses ``NATSUME_BUILTIN_BEHAVIOR`` for legacy Natsume (or ``character_name=None``),
        else ``GENERIC_DEFAULT_BEHAVIOR``.
    """
    config, _has_pack = resolve_character_behavior_with_source(character_name, pack_dir=pack_dir)
    return config


def inspect_character_behavior(
    character_name: str | None = None,
    *,
    pack_dir: Path | None = None,
) -> tuple[CharacterBehaviorConfig, str, str | None]:
    """Inspects the effective behavior configuration, its source, and any on-disk validation warning.

    Returns ``(config, source, validation_warning)`` where ``source`` is:
    - ``"pack"`` when a valid ``behavior.json`` exists in ``pack_dir`` (or discovered via ``CharacterManager``).
    - ``"builtin_natsume"`` when no valid ``behavior.json`` exists and the character matches
      legacy Shiki Natsume (same rules as ``resolve_character_behavior_with_source``).
    - ``"default"`` otherwise (including safe fallback when an invalid ``behavior.json`` exists on disk).
    """
    if pack_dir is not None:
        config, _behavior_path, warning = validate_behavior_file(pack_dir)
        if config is not None:
            return config, "pack", None
        if warning is not None:
            return GENERIC_DEFAULT_BEHAVIOR, "default", warning
        if character_name is not None and is_legacy_natsume_character(character_name):
            return NATSUME_BUILTIN_BEHAVIOR, "builtin_natsume", None
        return GENERIC_DEFAULT_BEHAVIOR, "default", None

    if character_name is None:
        return NATSUME_BUILTIN_BEHAVIOR, "builtin_natsume", None

    clean_name = character_name.strip() if isinstance(character_name, str) else ""
    if not clean_name:
        return GENERIC_DEFAULT_BEHAVIOR, "default", None

    discovered_dir, own_name = _lookup_package_dir(clean_name)
    if discovered_dir is not None:
        config, _behavior_path, warning = validate_behavior_file(discovered_dir)
        if config is not None:
            return config, "pack", None
        if warning is not None:
            return GENERIC_DEFAULT_BEHAVIOR, "default", warning
        if is_legacy_natsume_character(clean_name) or (
            own_name is not None and is_legacy_natsume_character(own_name)
        ):
            return NATSUME_BUILTIN_BEHAVIOR, "builtin_natsume", None
        return GENERIC_DEFAULT_BEHAVIOR, "default", None

    if is_legacy_natsume_character(clean_name):
        return NATSUME_BUILTIN_BEHAVIOR, "builtin_natsume", None
    return GENERIC_DEFAULT_BEHAVIOR, "default", None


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


def save_character_behavior(pack_dir: Path, config: CharacterBehaviorConfig) -> Path:
    """Atomically writes ``config`` to canonical ``behavior.json`` inside ``pack_dir`` and clears cache."""
    if not isinstance(config, CharacterBehaviorConfig):
        raise ValueError("无效的行为配置对象")
    pack_root = _validate_behavior_pack_dir(pack_dir)

    serialized = json.dumps(config.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n"
    raw_bytes = serialized.encode("utf-8")
    if len(raw_bytes) > MAX_BEHAVIOR_BYTES:
        raise ValueError("行为配置文件超过 512 KiB 上限")

    with _BEHAVIOR_IO_LOCK:
        existing, ambiguous = _match_path_ignoring_case(pack_root, BEHAVIOR_FILENAME)
        if ambiguous:
            raise ValueError("目录中存在多个仅大小写不同的 behavior.json 文件，请只保留一个")
        if existing is not None:
            _validate_behavior_target(pack_root, existing)

        target = pack_root / BEHAVIOR_FILENAME
        _validate_behavior_target(pack_root, target)

        tmp_path: Path | None = None
        replaced = False
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=pack_root,
                prefix=".behavior.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                tmp_file.write(raw_bytes)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())

            os.replace(tmp_path, target)
            tmp_path = None
            replaced = True

            if existing is not None and existing.name != BEHAVIOR_FILENAME:
                if existing.exists() and not existing.is_symlink():
                    try:
                        same = os.path.samefile(existing, target)
                    except OSError:
                        same = False
                    if same:
                        matched_after, _ = _match_path_ignoring_case(pack_root, BEHAVIOR_FILENAME)
                        if matched_after is not None and matched_after.name != BEHAVIOR_FILENAME:
                            os.replace(matched_after, target)
                    else:
                        existing.unlink(missing_ok=True)
        except BaseException:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            raise
        finally:
            if replaced:
                clear_behavior_cache()

    return target


def reset_character_behavior(pack_dir: Path) -> bool:
    """Removes ``behavior.json`` (case-insensitive) from ``pack_dir`` and clears cache.

    Returns ``True`` when an existing file was removed, or ``False`` when absent.
    """
    pack_root = _validate_behavior_pack_dir(pack_dir)
    with _BEHAVIOR_IO_LOCK:
        existing, ambiguous = _match_path_ignoring_case(pack_root, BEHAVIOR_FILENAME)
        if ambiguous:
            raise ValueError("目录中存在多个仅大小写不同的 behavior.json 文件，请只保留一个")
        if existing is None:
            direct = pack_root / BEHAVIOR_FILENAME
            if direct.is_symlink():
                raise ValueError("behavior.json 不能是符号链接")
            clear_behavior_cache()
            return False

        _validate_behavior_target(pack_root, existing)
        try:
            existing.unlink()
        except FileNotFoundError:
            clear_behavior_cache()
            return False
        clear_behavior_cache()
        return True


def _scene_matches(rule_scene: str, active_scene_lower: str | None) -> bool:
    """Matches an event rule's required scene against the current scene key (exact or `<work>/<scene>` suffix)."""
    if not active_scene_lower:
        return False
    target = rule_scene.strip().lower()
    if not target:
        return True
    if active_scene_lower == target:
        return True
    if "/" not in target and active_scene_lower.endswith(f"/{target}"):
        return True
    return False


def _normalize_story_event_inputs(
    *,
    level: int,
    user_message: str,
    scene_id: str | None = None,
    seen_event_ids: Iterable[str] = (),
) -> tuple[int, set[str], str, str | None]:
    """Normalizes runtime inputs identically for story-event selection and preview diagnostics."""
    try:
        curr_level = int(level)
    except (TypeError, ValueError):
        curr_level = 1
    seen = set(seen_event_ids or ())
    msg_lower = user_message[:4000].lower() if isinstance(user_message, str) else ""
    active_scene_lower = (
        scene_id.strip().lower() if isinstance(scene_id, str) and scene_id.strip() else None
    )
    return curr_level, seen, msg_lower, active_scene_lower


def select_triggered_story_event(
    config: CharacterBehaviorConfig | None,
    *,
    level: int,
    user_message: str,
    scene_id: str | None = None,
    seen_event_ids: Iterable[str] = (),
) -> StoryEventRule | None:
    """Selects at most one triggered declarative story event for the current turn.

    Rules are evaluated in declaration order:
    - ``once=True`` rules whose ID is already in ``seen_event_ids`` are skipped.
    - Affection ``level`` must lie within ``[min_level, max_level]``.
    - If ``scene`` is declared, ``scene_id`` must match (exact or short suffix of ``<work>/<scene>``).
    - If ``keywords`` is non-empty, at least one keyword must appear case-insensitively in ``user_message``.
    """
    if config is None or not config.story_events:
        return None
    curr_level, seen, msg_lower, active_scene_lower = _normalize_story_event_inputs(
        level=level,
        user_message=user_message,
        scene_id=scene_id,
        seen_event_ids=seen_event_ids,
    )

    for rule in config.story_events:
        if rule.once and rule.id in seen:
            continue
        if curr_level < rule.min_level:
            continue
        if rule.max_level is not None and curr_level > rule.max_level:
            continue
        if rule.scene is not None and not _scene_matches(rule.scene, active_scene_lower):
            continue
        if rule.keywords:
            if not msg_lower or not any(kw.lower() in msg_lower for kw in rule.keywords):
                continue
        return rule
    return None


def evaluate_story_events(
    config: CharacterBehaviorConfig | None,
    *,
    level: int,
    user_message: str,
    scene_id: str | None = None,
    seen_event_ids: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Evaluates every story event in order and explains why each triggered or did not trigger."""
    if config is None or not config.story_events:
        return []
    curr_level, seen, msg_lower, active_scene_lower = _normalize_story_event_inputs(
        level=level,
        user_message=user_message,
        scene_id=scene_id,
        seen_event_ids=seen_event_ids,
    )

    checks: list[dict[str, Any]] = []
    already_triggered = False
    for rule in config.story_events:
        if already_triggered:
            checks.append({
                "id": rule.id,
                "title": rule.title,
                "triggered": False,
                "reason": "not_reached",
                "message": "前面已有事件触发，后面的不再检查",
            })
            continue
        if rule.once and rule.id in seen:
            checks.append({
                "id": rule.id,
                "title": rule.title,
                "triggered": False,
                "reason": "once_seen",
                "message": "该一次性事件已在已触发列表中，本次跳过",
            })
            continue
        if curr_level < rule.min_level:
            checks.append({
                "id": rule.id,
                "title": rule.title,
                "triggered": False,
                "reason": "level_low",
                "message": f"当前好感等级 {curr_level} 低于最低要求 {rule.min_level}",
            })
            continue
        if rule.max_level is not None and curr_level > rule.max_level:
            checks.append({
                "id": rule.id,
                "title": rule.title,
                "triggered": False,
                "reason": "level_high",
                "message": f"当前好感等级 {curr_level} 高于最高上限 {rule.max_level}",
            })
            continue
        if rule.scene is not None and not _scene_matches(rule.scene, active_scene_lower):
            scene_desc = scene_id.strip() if isinstance(scene_id, str) and scene_id.strip() else "未指定"
            checks.append({
                "id": rule.id,
                "title": rule.title,
                "triggered": False,
                "reason": "scene_mismatch",
                "message": f"当前场景（{scene_desc}）与限定场景（{rule.scene}）不匹配",
            })
            continue
        if rule.keywords and (not msg_lower or not any(kw.lower() in msg_lower for kw in rule.keywords)):
            checks.append({
                "id": rule.id,
                "title": rule.title,
                "triggered": False,
                "reason": "keyword_missing",
                "message": "玩家发言中未包含任意触发关键词",
            })
            continue
        already_triggered = True
        checks.append({
            "id": rule.id,
            "title": rule.title,
            "triggered": True,
            "reason": "triggered",
            "message": "满足全部条件，已触发",
        })
    return checks


__all__ = [
    "BEHAVIOR_FILENAME",
    "DEFAULT_COMPLIMENT_KEYWORDS",
    "GENERIC_DEFAULT_BEHAVIOR",
    "NATSUME_BUILTIN_BEHAVIOR",
    "clear_behavior_cache",
    "clear_behavior_config_cache",
    "evaluate_story_events",
    "format_behavior_validation_error",
    "inspect_character_behavior",
    "is_legacy_natsume_character",
    "load_character_behavior",
    "reset_character_behavior",
    "resolve_character_behavior",
    "resolve_character_behavior_with_source",
    "save_character_behavior",
    "select_triggered_story_event",
    "validate_behavior_file",
]
