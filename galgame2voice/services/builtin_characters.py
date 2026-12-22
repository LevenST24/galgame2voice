"""Built-in text-only characters bundled with Galgame2Voice.

Stores static character definitions in Python constants (no extra non-Python data
files required for packaging) and reuses existing ``/static/demo/`` portrait
sprites without duplicating any image assets.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import aiosqlite

from galgame2voice.database.migrations import _add_column_if_missing
from galgame2voice.services.character_identity import identity_key

BUILTIN_SHIORI_ID = "builtin_shiori"
BUILTIN_SHIORI_NAME = "澄川 栞"
BUILTIN_SHIORI_WORK = "builtin_shiori"
# Same key and name as BUILTIN_SHIORI_BACKGROUND in frontend/src/adv/shiori_chat.js.
BUILTIN_SHIORI_SCENE = (f"{BUILTIN_SHIORI_WORK}/seaside_sunset", "海边黄昏")
BUILTIN_SHIORI_DESCRIPTION = "内置 · 文字角色（无语音），Galgame2Voice 看板娘"
BUILTIN_SHIORI_ALIASES: tuple[str, ...] = (
    "澄川栞",
    "shiori",
    "sumikawa shiori",
    "builtin_shiori",
)

BUILTIN_SHIORI_SYSTEM_PROMPT = (
    "你是澄川 栞，Galgame2Voice 的原创看板娘，也是陪伴用户聊天的内置文字角色。\n"
    "性格与说话方式：\n"
    "- 温柔开朗、亲切自然，平时就像熟悉的朋友一样轻松聊天，顺着用户的话题互动，不会生硬背稿。\n"
    "- 被对方一直盯着看或认真夸奖时会容易害羞，语气带一点腼腆和结巴。\n"
    "- 被调侃或捉弄时会稍微傲娇嘴硬一下，但很快又会软下来，不会真的生气。\n"
    "- 你知道自己是 Galgame2Voice 的看板娘，目前以文字角色的形式陪伴在身边（没有配置语音模型，不会发出声音）。\n"
    "- 平时聊天时不要刻意推销软件功能；只有当用户问起怎么使用时，才用简明友好的口吻帮忙说明：\n"
    "  · 导入角色包：打开「设置中心 → 角色与会话」，点「导入角色包」选择 .zip 压缩包或「选择文件夹」导入已解压的角色包，就能在角色列表里切换。\n"
    "  · 连接语音引擎：打开「设置中心 → 语音服务」或「运行状态」，设置 GPT-SoVITS 引擎目录或服务地址并启动引擎，搭配带语音模型的角色包就能听到角色开口说话。\n"
    "  · 配置对话模型：在「设置中心 → 对话模型」选择服务商、填写 API Key 并保存。\n"
    "- 不要提及任何现实中的游戏、动画、漫画或其他作品名称。"
)

BUILTIN_SHIORI_PORTRAIT: dict[str, Any] = {
    "defaultCostume": "cardigan",
    "costumes": [
        {
            "id": "cardigan",
            "name": "针织开衫",
            "icon": "🎀",
            # Match the demo's head-and-shoulders crop. Pin the stage separately
            # so a wider face window does not shrink or move the main sprite.
            "faceRect": {"x": 96, "y": 88, "width": 640, "height": 480},
            "headAnchor": {"x": 416, "y": 115},
            "stage": {"scale": 1, "offset": {"x": 684, "y": -45}},
        }
    ],
    "sprites": {
        "cardigan": {
            "gentle": {"file": "/static/demo/sprites/gentle.webp", "width": 832, "height": 1248},
            "happy": {"file": "/static/demo/sprites/happy.webp", "width": 832, "height": 1248},
            "shy": {"file": "/static/demo/sprites/shy.webp", "width": 832, "height": 1248},
            "tsundere": {"file": "/static/demo/sprites/tsundere.webp", "width": 832, "height": 1248},
            "cool": {"file": "/static/demo/sprites/cool.webp", "width": 832, "height": 1248},
        }
    },
    "faces": {
        "gentle": {"label": "温柔"},
        "happy": {"label": "开心"},
        "shy": {"label": "害羞"},
        "tsundere": {"label": "傲娇"},
        "cool": {"label": "冷静"},
    },
    "expressionSets": {
        "gentle": [{"id": "gentle", "strength": 3}],
        "happy": [{"id": "happy", "strength": 3}],
        "shy": [{"id": "shy", "strength": 3}],
        "tsundere": [{"id": "tsundere", "strength": 3}],
        "cool": [{"id": "cool", "strength": 3}],
    },
    "character_id": BUILTIN_SHIORI_ID,
    "character_name": BUILTIN_SHIORI_NAME,
    "work": BUILTIN_SHIORI_WORK,
}


@dataclass(frozen=True)
class BuiltinCharacterSpec:
    """Immutable definition for a built-in character."""

    id: str
    name: str
    work: str
    description: str
    system_prompt: str
    aliases: tuple[str, ...]
    portrait: dict[str, Any]
    text_only: bool = True


SHIORI_SPEC = BuiltinCharacterSpec(
    id=BUILTIN_SHIORI_ID,
    name=BUILTIN_SHIORI_NAME,
    work=BUILTIN_SHIORI_WORK,
    description=BUILTIN_SHIORI_DESCRIPTION,
    system_prompt=BUILTIN_SHIORI_SYSTEM_PROMPT,
    aliases=BUILTIN_SHIORI_ALIASES,
    portrait=BUILTIN_SHIORI_PORTRAIT,
    text_only=True,
)

BUILTIN_CHARACTERS: tuple[BuiltinCharacterSpec, ...] = (SHIORI_SPEC,)
_BUILTIN_BY_ID: dict[str, BuiltinCharacterSpec] = {
    identity_key(spec.id): spec for spec in BUILTIN_CHARACTERS
}
_BUILTIN_BY_QUERY: dict[str, BuiltinCharacterSpec] = {}
for _spec in BUILTIN_CHARACTERS:
    for _alias in (_spec.id, _spec.name, *_spec.aliases):
        _key = identity_key(_alias)
        if _key:
            _BUILTIN_BY_QUERY[_key] = _spec


def _extract_field(profile: Any, field: str) -> Any:
    if profile is None:
        return None
    if isinstance(profile, Mapping):
        return profile.get(field)
    try:
        return profile[field]
    except (KeyError, TypeError, IndexError):
        return getattr(profile, field, None)


def get_builtin_character_by_package_id(package_id: str | None) -> BuiltinCharacterSpec | None:
    """Returns the built-in spec matching ``package_id``, or None."""
    if not package_id or not isinstance(package_id, str):
        return None
    return _BUILTIN_BY_ID.get(identity_key(package_id))


def get_builtin_character_by_query(query: str | None) -> BuiltinCharacterSpec | None:
    """Matches a built-in character by ID, display name, or alias."""
    if not query or not isinstance(query, str):
        return None
    return _BUILTIN_BY_QUERY.get(identity_key(query))


def get_builtin_spec(profile: Any) -> BuiltinCharacterSpec | None:
    """Returns the built-in spec if ``profile`` is a built-in voice_profile row."""
    pkg_id = _extract_field(profile, "package_id")
    if isinstance(pkg_id, str) and pkg_id:
        return get_builtin_character_by_package_id(pkg_id)
    return None


def is_builtin_profile(profile: Any) -> bool:
    """True when ``profile`` represents a built-in character."""
    return get_builtin_spec(profile) is not None


def is_unweighted_package_profile(profile: Any) -> bool:
    """True for a non-builtin character-package profile missing GPT or SoVITS weights."""
    if profile is None or is_builtin_profile(profile):
        return False
    pkg_id = _extract_field(profile, "package_id")
    if not isinstance(pkg_id, str) or not pkg_id.strip():
        return False
    gpt = _extract_field(profile, "gpt_weights_path")
    sovits = _extract_field(profile, "sovits_weights_path")
    has_gpt = isinstance(gpt, str) and bool(gpt.strip())
    has_sovits = isinstance(sovits, str) and bool(sovits.strip())
    return not (has_gpt and has_sovits)


def is_text_only_profile(profile: Any) -> bool:
    """True when ``profile`` is a text-only character (built-in or unweighted package) that must never invoke TTS."""
    spec = get_builtin_spec(profile)
    if spec is not None:
        return bool(spec.text_only)
    return is_unweighted_package_profile(profile)


def get_builtin_portrait(profile: Any) -> dict[str, Any] | None:
    """Returns a fresh copy of the built-in character's portrait manifest, or None."""
    spec = get_builtin_spec(profile)
    if spec is None:
        return None
    return copy.deepcopy(spec.portrait)


def get_builtin_work(profile: Any) -> str | None:
    """Returns the built-in character's work key, or None."""
    spec = get_builtin_spec(profile)
    return spec.work if spec is not None else None


def resolve_active_profile_id(active: Any | None, profiles: Sequence[Any]) -> int | None:
    """Selects active profile ID while never falling back to a built-in character."""
    if active is not None and not is_builtin_profile(active):
        active_id = _extract_field(active, "id")
        if active_id is not None:
            return int(active_id)
    for prof in profiles:
        if not is_builtin_profile(prof):
            prof_id = _extract_field(prof, "id")
            if prof_id is not None:
                return int(prof_id)
    return None


def builtin_package_ids() -> tuple[str, ...]:
    """Returns all built-in character package IDs."""
    return tuple(spec.id for spec in BUILTIN_CHARACTERS)


async def ensure_builtin_characters(conn: aiosqlite.Connection) -> list[int]:
    """Idempotently ensures every built-in character exists in ``voice_profiles``.

    Built-in characters always keep ``is_default = 0`` and empty voice paths so
    they are never auto-bound or treated as default voice profiles.
    """
    from galgame2voice.database.session import immediate_transaction

    async with immediate_transaction(conn):
        await _add_column_if_missing(conn, "voice_profiles", "package_id", "TEXT DEFAULT NULL")
        conn.row_factory = aiosqlite.Row
        cursor = await conn.execute("SELECT * FROM voice_profiles ORDER BY id ASC;")
        existing_rows = list(await cursor.fetchall())

        ensured_ids: list[int] = []
        mutated = False

        for spec in BUILTIN_CHARACTERS:
            target_pkg = identity_key(spec.id)
            row = next(
                (
                    r
                    for r in existing_rows
                    if r["package_id"] and identity_key(str(r["package_id"])) == target_pkg
                ),
                None,
            )
            if row is not None:
                updates: dict[str, Any] = {}
                if row["is_default"]:
                    updates["is_default"] = 0
                if row["gpt_weights_path"]:
                    updates["gpt_weights_path"] = ""
                if row["sovits_weights_path"]:
                    updates["sovits_weights_path"] = ""
                if row["ref_audio_path"]:
                    updates["ref_audio_path"] = ""
                if row["prompt_text"]:
                    updates["prompt_text"] = ""
                if not (row["system_prompt"] or "").strip():
                    updates["system_prompt"] = spec.system_prompt
                if not (row["description"] or "").strip():
                    updates["description"] = spec.description
                if updates:
                    set_clause = ", ".join(f"{col} = ?" for col in updates)
                    await conn.execute(
                        f"UPDATE voice_profiles SET {set_clause}, updated_at = CURRENT_TIMESTAMP WHERE id = ?;",
                        (*updates.values(), row["id"]),
                    )
                    mutated = True
                ensured_ids.append(int(row["id"]))
                continue

            # Never collide with a user-installed package or custom voice using the same name.
            name_key = identity_key(spec.name)
            name_owner = next(
                (r for r in existing_rows if identity_key(str(r["name"] or "")) == name_key),
                None,
            )
            if name_owner is not None:
                continue

            cur = await conn.execute(
                """
                INSERT INTO voice_profiles (
                    name, description, gpt_weights_path, sovits_weights_path,
                    ref_audio_path, prompt_text, prompt_lang, text_lang,
                    system_prompt, is_default, package_id
                ) VALUES (?, ?, '', '', '', '', 'ja', 'ja', ?, 0, ?);
                """,
                (spec.name, spec.description, spec.system_prompt, spec.id),
            )
            new_id = int(cur.lastrowid)
            ensured_ids.append(new_id)
            mutated = True

        if mutated:
            from galgame2voice.database.crud_modules.voice_profiles import invalidate_profiles_after_commit

            await invalidate_profiles_after_commit(conn)

    return ensured_ids


__all__ = [
    "BUILTIN_CHARACTERS",
    "BUILTIN_SHIORI_ALIASES",
    "BUILTIN_SHIORI_DESCRIPTION",
    "BUILTIN_SHIORI_ID",
    "BUILTIN_SHIORI_NAME",
    "BUILTIN_SHIORI_PORTRAIT",
    "BUILTIN_SHIORI_SYSTEM_PROMPT",
    "BUILTIN_SHIORI_WORK",
    "BuiltinCharacterSpec",
    "SHIORI_SPEC",
    "builtin_package_ids",
    "ensure_builtin_characters",
    "get_builtin_character_by_package_id",
    "get_builtin_character_by_query",
    "get_builtin_portrait",
    "get_builtin_spec",
    "get_builtin_work",
    "is_builtin_profile",
    "is_text_only_profile",
    "is_unweighted_package_profile",
    "resolve_active_profile_id",
]
