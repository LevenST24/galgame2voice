"""「帮我写」: a character's persona written by the chat model from a few words. Nothing is saved."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from galgame2voice.adapters.base import ChatMessage, configured_reasoning_effort
from galgame2voice.database.session import get_db
from galgame2voice.services.chat_pipelines.llm_pipeline import LlmStreamPipeline

MAX_IDEA_CHARS = 1000
# A longer persona would come back shortened, which loses what its author wrote.
MAX_CURRENT_CHARS = 6000
_MIN_ANSWER_CHARS = 40
_MAX_ANSWER_CHARS = 10000
_TIMEOUT_S = 90.0
_RE_FENCED = re.compile(r"^```[^\n]*\n(.*?)\n?```\s*$", re.S)
# 「好的，这是为你写的人设：」 before the text, which starts by telling the character who it is.
_RE_LEAD_IN = re.compile(r"^(?!你是)[^\n]{0,60}[:：]\s*\n+(?=\s*(?:```|你是))")


class NoPersonaError(ValueError):
    """The model answered, but not with a persona."""


def build_persona_messages(name: str, idea: str, current: str = "") -> list[ChatMessage]:
    who = f"「{name.strip()}」" if name.strip() else "一个还没起名的角色"
    system = (
        f"你在帮玩家写陪伴聊天用的角色人设，角色是{who}。人设会直接交给扮演这个角色的模型。\n"
        "- 用中文写，对着角色说话，第一句以「你是」开头，写清楚名字和身份；全文 300 到 800 字。\n"
        "- 分成几段写：身份与经历、性格、说话方式（语气、口头禅、怎么称呼玩家）、喜好与小习惯、和玩家的关系与相处方式。\n"
        "- 写具体的事和细节，让人一看就能认出是谁；不要堆「温柔善良」这样空泛的形容词，也要有缺点和小脾气。\n"
        "- 玩家写到的每一点都要保留，不能改掉；没写到的可以按这些合理补充，不要互相矛盾。\n"
        "- 玩家没有说明的，不要替玩家决定玩家的名字、性别、外貌和经历。\n"
        "- 不要写回复格式、字数要求、JSON、示例对话或立绘表情说明，那些由程序处理。\n"
        "只输出人设正文，不要标题、解释或 Markdown 标记。"
    )
    blocks = []
    if current.strip():
        blocks.append(
            "【现在的人设】\n" + current.strip()
            + "\n\n请在它的基础上改写成完整的一份：玩家没有要求改的内容都要保留。"
        )
    blocks.append("【玩家的想法】\n" + (idea.strip() or "没有别的要求，把现在的人设写得更具体、更像一个真人。"))
    return [ChatMessage(role="system", content=system), ChatMessage(role="user", content="\n\n".join(blocks))]


def parse_persona(text: str) -> str:
    persona = _RE_LEAD_IN.sub("", text.strip()).strip()
    fenced = _RE_FENCED.match(persona)
    if fenced:
        persona = fenced.group(1).strip()
    persona = re.sub(r"\*\*(.+?)\*\*", r"\1", persona)
    persona = re.sub(r"^#{1,6}\s+", "", persona, flags=re.M)
    if len(persona) < _MIN_ANSWER_CHARS or persona[0] in "{[":
        raise NoPersonaError("the model did not answer with a persona")
    return persona[:_MAX_ANSWER_CHARS]


async def write_persona(service: Any, name: str, idea: str, current: str = "") -> str:
    """Asks the chat model once. Raises what the model service raised, or ``NoPersonaError``."""
    async with get_db(service.db_path) as conn:
        adapter, model, *_ = await service._get_active_llm_adapter(conn=conn)
    pipeline = LlmStreamPipeline(
        adapter, build_persona_messages(name, idea, current), model,
        reasoning_effort=configured_reasoning_effort(adapter),
    )

    async def answer() -> str:
        return "".join([token async for token in pipeline.stream_tokens()])

    return parse_persona(await asyncio.wait_for(answer(), _TIMEOUT_S))
