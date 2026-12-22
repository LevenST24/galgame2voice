"""Notices when the player proposes going somewhere, so the background follows even if the model forgets.

Small local models rarely write ``act.scene`` on their own. The proposal is told to the model in the
prompt, and when the character's own words agree while no line carries a scene, the line gets it here.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable

from galgame2voice.services.chat_pipelines.acting_sanitizer import match_scene_name

_RE_CLAUSE = re.compile(r"[，。！？!?,.~…；;\n]+")
_RE_ASKING_FORMS = re.compile(r"要不要|去不去|好不好|能不能|可不可以|不如|要不|不然")
# Another time, a wish that is not a plan, or a refusal: nobody is leaving now.
_RE_NOT_NOW = re.compile(
    r"不|别|没|未|上次|上回|以前|之前|从前|曾经|昨|去过|刚才|时候|如果|要是|"
    r"你自己|你一个人|你先|自己去|^[他她它]|下次|下回|下周|下个?月|明天|明年|后天|周末|改天|以后|哪天|放学后|暑假|寒假|喜欢|为什么|怎么去"
)
_RE_PROPOSAL = re.compile(r"我们|咱|一起|一块|吧|走走|逛逛|看看|玩玩|想去|带你|带我|陪我|陪你|好不好|怎么样|要不要|^走|快去|现在|出发|这就")
_RE_ARRIVED = re.compile(r"(?:到|来到|回到)(?P<place>\w{2,12}?)(?:了|啦|咯)$|(?P<reached>\w{2,12})到(?:了|啦|咯)$")
_RE_GO = re.compile(r"[去回到](?P<place>\w{1,16})$")
_RE_LEAVE_NOW = re.compile(r"出发|走吧|走啦|走咯|快走|现在就去|这就去|^走(?:$|[，,！!])|我们走|到了|到啦")
_RE_PLACE_WORD = re.compile(
    r"^(?![那这哪外旁里])(?P<place>[\u4e00-\u9fff]{1,8}?[馆园店场山海边街寺社院厅室城塔桥河湖岛站校滩市堂台顶])"
)
_RE_INSIDE = re.compile(r"(?:里面|里|内|那边|那里)?(?:去|走走|逛逛|看看|玩玩|坐坐|玩|吧|呀|啊)*$")

_RE_AGREES_NOW = re.compile(
    r"出发|走吧|走啦|走咯|走嘛|快走|到了|到啦|到咯|这就去|这就走|现在就去|马上去|一起去|我们去|咱们去|那就去|去吧|"
    r"陪你去|跟你去|和你去|带你去|带我去|陪陪你|我们走|回去吧|怎么(?:能|可能|会)不去"
)
_RE_AGREES = re.compile(
    r"^(?:嗯|对(?=[啊呀]|$)|好(?=[啊呀的哦耶吧嘛呢]|$)|行(?=[啊吧呀]|$)|可以|当然|没问题|走|乐意)|太好了|太棒了|好期待|求之不得|没办法|最喜欢"
)
_RE_REFUSES = re.compile(
    r"不去|不想|不太想|不行|太晚了|来不及|不要|不可以|不方便|不能去|不能走|不能陪|去不了|没空|没有空|没时间|没兴趣|改天|下次|下回|以后再|"
    r"明天|后天|周末|放学后|算了|抱歉|对不起|可惜|等会|等一下|再说|你自己|你一个人|"
    # Something keeps them here: 「没办法，店里走不开」, 「太好了，不过得等我下班」.
    r"走不开|离不开|下班|(?:得|要)等|待在|呆在|留在|客人(?:很|太|好)多|(?:很|太|正|在)忙"
)
_RE_HARMLESS_NO = re.compile(
    r"怎么(?:能|可能|会)不去|不要(?=忘|迟到|走散|乱跑|走丢)|不能再等|不错|不介意|不客气|没问题|别走散|别迟到|别忘"
)
_RE_SENTENCE = re.compile(r"[^。！？!?…\n]+[。！？!?…]*")

_MAX_ZH_LINES = 6


def _find_place(text: str, menu: dict[str, Any], *, known_only: bool = False) -> dict[str, str] | None:
    """``{"scene": key, "name": name}``, or ``{"place": name, "name": name}`` for one without a picture."""
    core = _RE_INSIDE.sub("", text) or text
    own, other = menu.get("scene_names") or {}, menu.get("other_scenes") or {}
    for names in (own, other):
        key = match_scene_name(text, names)
        if key is None and (len(core) >= 2 or (names is own and core == "店")):
            # 咖啡店 for 咖啡店内, 车站 for 车站前: the shortest name is the plainest place.
            key = min((k for k, name in names.items() if core in name), key=lambda k: len(names[k]), default=None)
        if key is not None:
            return {"scene": key, "name": names[key]}
    word = None if known_only else _RE_PLACE_WORD.match(text)
    if word and len(word["place"]) >= 2:
        return {"place": word["place"], "name": word["place"]}
    return None


def _proposal_in(text: str, menu: dict[str, Any]) -> dict[str, Any] | None:
    found: dict[str, Any] | None = None
    leaves = bool(_RE_LEAVE_NOW.search(text))
    # The question mark does not matter: 「我们去游乐园好吗？」 is still a proposal.
    for clause in filter(None, (part.strip() for part in _RE_CLAUSE.split(text))):
        if _RE_NOT_NOW.search(_RE_ASKING_FORMS.sub("", clause)):
            continue
        arrived = _RE_ARRIVED.search(clause)
        going = arrived or ((leaves or _RE_PROPOSAL.search(clause)) and _RE_GO.search(clause))
        # Each 去/回/到 may start the place: 「我们回去到海边走走」.
        starts = [arrived["place"] or arrived["reached"]] if arrived else [
            clause[m.end():] for m in re.finditer(r"[去回到]", clause)
        ] if going else []
        for start in starts:
            place = _find_place(start, menu) if start else None
            if place:
                found = {**place, "certain": bool(arrived) or leaves}
                break
    return found


def _spoken_zh(content: str) -> str:
    """The Chinese lines of a replayed assistant turn, which is stored in the reply format."""
    try:
        lines = json.loads(content)["lines"]
        return "\n".join(str(line.get("zh") or "") for line in lines[-_MAX_ZH_LINES:])
    except (ValueError, KeyError, TypeError, AttributeError):
        return ""


def find_move_proposal(
    user_prompt: str,
    history: Iterable[Any],
    menu: dict[str, Any] | None,
    *,
    current: str | None,
) -> dict[str, Any] | None:
    """The place this turn is about to move to, if the player proposes one or agrees to an earlier one."""
    if not isinstance(menu, dict) or not menu.get("scenes"):
        return None
    proposal = _proposal_in(user_prompt, menu)
    if proposal is None:
        # 「好啊，现在就出发」 answers the last exchange, whichever side named the place.
        leaves = _RE_LEAVE_NOW.search(user_prompt)
        if not leaves and not _RE_AGREES.search(user_prompt.strip()):
            return None
        if _RE_NOT_NOW.search(_RE_HARMLESS_NO.sub("", user_prompt)):
            return None
        for message in list(history)[-2:][::-1]:
            text = message.content if message.role == "user" else _spoken_zh(message.content)
            proposal = _proposal_in(text, menu)
            if proposal:
                proposal["certain"] = bool(leaves)
                break
    if proposal is None or current == (proposal.get("scene") or proposal.get("place")):
        return None
    return proposal


def format_move_hint(proposal: dict[str, Any]) -> str:
    """Names the exact ``scene`` to write, which small models follow far better than a long list."""
    act = json.dumps({"scene": proposal.get("scene") or proposal["place"]}, ensure_ascii=False)
    return (
        f"【这一轮】玩家要和你去「{proposal['name']}」。你答应并动身的话，在说出发或到达的那一句的 act 里加上 {act[1:-1]}；"
        "不答应或以后再去就不要写。"
    )


def reads_as(proposal: dict[str, Any], zh: str) -> str | None:
    """Whether a spoken line goes along (``"go"``), stays (``"stay"``) or says neither (``None``)."""
    if _RE_REFUSES.search(_RE_HARMLESS_NO.sub("", _RE_ASKING_FORMS.sub("", zh))):
        return "stay"
    for sentence in _RE_SENTENCE.findall(zh):
        rhetorical = re.search(r"怎么(?:能|可能|会)不去", sentence)
        # 「要不要一起去？」 only asks back; 「准备好了吗？出发！」 agrees in its second sentence.
        if sentence.rstrip().endswith(("？", "?")) and not rhetorical:
            continue
        clauses = [clause.strip() for clause in _RE_CLAUSE.split(sentence)]
        arrived = "到" in sentence and proposal["name"] in sentence
        if proposal.get("certain") or arrived or _RE_AGREES_NOW.search(sentence) or any(map(_RE_AGREES.search, clauses)):
            return "go"
    return None


__all__ = ["find_move_proposal", "format_move_hint", "reads_as"]
