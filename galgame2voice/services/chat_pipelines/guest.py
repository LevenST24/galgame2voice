"""「请人来」: a second character joins the chat (setting ``advGuest``, the id of the character).

One model writes both. The guest's lines are ``{"by": "名字", "zh": "…", "ja": "…", "emotion": "…"}``;
the app keeps the name in ``act`` and lets the guest's own voice read them.
"""

from __future__ import annotations

import json
from typing import Any

from galgame2voice.adapters.base import ChatMessage
from galgame2voice.database import crud
from galgame2voice.services.chat_pipelines.reply_contract import strip_old_format_block
from galgame2voice.services.chat_pipelines.voice_language import speaks_chinese
from galgame2voice.services.session_manager import render_system_template

MAX_GUEST_LINES = 2
MAX_PERSONA_CHARS = 1500
# 「听你们聊」 (adv/guest_visit.js)
LISTENING = "【我先不说话，听你们聊】"


async def load_guest(conn: Any, session: Any | None, host: Any | None) -> Any | None:
    """The guest's profile; None without one, and when the character is gone or is the host."""
    try:
        settings = json.loads(getattr(session, "settings_json", None) or "{}")
    except (TypeError, ValueError):
        return None
    guest_id = settings.get("advGuest") if isinstance(settings, dict) else None
    if type(guest_id) is not int or host is None or guest_id == host.id:
        return None
    guest = await crud.get_voice_profile(conn, guest_id)
    return guest if guest and guest.name.strip() and guest.name != host.name else None


def build_guest_block(guest: Any, host_name: str) -> str:
    """Who the guest is and how to write their lines. The same every turn, so it goes with the persona."""
    name = guest.name.strip()
    persona = render_system_template(strip_old_format_block(guest.system_prompt or ""), name).strip()
    if len(persona) > MAX_PERSONA_CHARS:
        persona = f"{persona[:MAX_PERSONA_CHARS]}……"
    fields = {"by": name, "zh": "中文台词", "ja": "日本語の台詞", "emotion": "gentle"}
    if speaks_chinese(guest):
        del fields["ja"]
    shape = json.dumps(fields, ensure_ascii=False)
    about = f"\n{name}的设定（只用在 TA 的台词里，其中的「你」指{name}）：\n<<<\n{persona}\n>>>" if persona else ""
    return (
        f"【在场的另一个人】{name}现在也在这里，和你、玩家三个人一起说话。{about}\n"
        f"{name}的台词也由你来写，写成 lines 里单独的一行：{shape}。emotion 从同一份列表里选，不写 act。"
        f"没有 by 的行都是{host_name}说的，{host_name}仍然是主角。\n"
        f"第一行必须是{host_name}说的。{name}一次最多说 {MAX_GUEST_LINES} 行，没话说就不写；玩家在跟{name}说话时要让 TA 回答。"
        "两个人的语气要分得开，可以互相搭话，不要重复对方的意思，也不要替玩家说话。"
    )


def _written_by_others(messages: list[ChatMessage]) -> list[str]:
    names: list[str] = []
    for message in messages:
        if message.role != "assistant" or '"by": ' not in message.content:
            continue
        try:
            names += [line["by"] for line in json.loads(message.content)["lines"] if line.get("by")]
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    return list(dict.fromkeys(names))


def build_guest_moment_hint(messages: list[ChatMessage], user_prompt: str, guest: Any | None, host_name: str) -> str | None:
    """The guest has just come, the player only listens, or someone who spoke earlier is not here any more."""
    said = user_prompt.strip()
    if guest is not None and said == f"【{guest.name.strip()}来了】":
        return (
            f"【有人来了】{guest.name.strip()}刚刚来到你们这里。先由{host_name}注意到 TA 并开口，再让 TA 打招呼。"
            "两个人原本认不认识、是什么关系，以各自的设定为准；设定里没写就当第一次见面。不要复述这句话。"
        )
    if guest is not None and said == LISTENING:
        name = guest.name.strip()
        return (
            f"【你们俩聊】玩家这一次不说话，只在旁边听。{host_name}先开口，再和{name}轮流说，一共写 4 到 6 行，"
            f"{name}这一次可以说到 3 行。接着刚才的话题，或者聊两个人都在意的事；每句都是说给对方听的，要接住对方刚说的话，"
            "不要问玩家，也不要停下来等玩家回答。不要复述这句话。"
        )
    gone = [name for name in _written_by_others(messages) if guest is None or name != guest.name.strip()]
    if not gone:
        return None
    names = "、".join(gone)
    if said == f"【{gone[-1]}先走了】":
        return f"【有人走了】{gone[-1]}刚刚离开，现在只剩你和玩家。由{host_name}自然地接下去，不要复述这句话，不要再写带 by 的行。"
    return f"【不在场】{names}已经离开，现在不在这里。不要再写 TA 的台词，也不要写带 by 的行。"


def is_guest_moment(user_prompt: str, hint: str | None) -> bool:
    """Whether 【…】 in the player's message was about the guest, not a jump in time."""
    return bool(hint) and hint.startswith(("【有人来了】", "【你们俩聊】", "【有人走了】")) and user_prompt.lstrip().startswith("【")


__all__ = ["LISTENING", "build_guest_block", "build_guest_moment_hint", "is_guest_moment", "load_guest"]
