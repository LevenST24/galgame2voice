"""What the model is told about the reply format, and how its earlier replies are shown to it again."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from galgame2voice.adapters.base import ChatMessage
from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.routers.chat import ChatRequest
from galgame2voice.services.chat_pipelines.emotion_continuity import build_emotion_continuity_hint
from galgame2voice.services.chat_pipelines.acting_sanitizer import sanitize_act
from galgame2voice.services.chat_pipelines.narration import without_narration
from galgame2voice.services.chat_pipelines.reply_contract import (
    extract_reply_choices,
    extract_reply_notes,
    format_lines_turn,
    render_lines_contract,
    strip_old_format_block,
)
from galgame2voice.services.chat_pipelines.stream_coordinator import StreamCoordinator
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.streaming_parser import StreamingBilingualParser

OLD_JSON = '"chinese": "显示给玩家的中文台词", "japanese": "对应的口语化日文台词"}'
PACKAGED_FORMAT = "重要：你必须严格输出如下 JSON 格式，不要输出多余文字：\n" + '{"tts": {"speed": 1.0}, ' + OLD_JSON
BILINGUAL_FORMAT = (
    "【输出格式】请始终只输出如下 JSON，不要包含 Markdown 标记或多余文字。"
    "在最开头根据语境动态决定语音推理参数（speed 语速: 0.5~1.5, temp 温度: 0.60~1.20, "
    "emotion 情绪: gentle|shy|happy|tsundere|cool|sad|angry）；japanese 是与 chinese 意思一致、"
    "适合配音朗读的口语化日语：\n"
    '{"tts": {"speed": 1.05, "temp": 0.95, "emotion": "gentle"}, '
    '"chinese": "给玩家看的中文内容", "japanese": "对应的口语化日语音频台词"}'
)


def _example(contract):
    """The sample reply inside the instructions, read the way a real reply is read."""
    raw = contract.splitlines()[1]
    parser = StreamingBilingualParser()
    parser.feed_chunk(raw)
    parser.finalize()
    assert [line["zh"] for line in parser.normalized_lines()] == ["给玩家看的中文台词"]
    return json.loads(raw)["lines"][0]["act"]


def test_the_model_is_only_offered_what_the_character_can_show():
    plain = render_lines_contract(None)
    assert _example(plain) == {}
    assert "不要输出 index、audio、outfit 或 pose。" in plain
    assert all(word in plain for word in ("nod（点头）", "approach 走近", "fx 很少", "remember 可省略", "choices 可省略"))
    assert not any(word in plain for word in ("face", "blush", "只能取"))
    menu = {"faces": ["微笑", "生气", ""], "poses": ["a", "b"], "pose_names": {"a": "站姿1"}, "blush": True,
            "scenes": ["room", "park", ""], "scene_names": {"room": "我的房间", "park": "park"}}
    full = render_lines_contract(menu)
    assert _example(full) == {"face": "表情标签", "pose": "a"}
    for phrase in ("不要输出 index、audio 或 outfit。", "只能取：a（站姿1）、b（b）", "face 通常每行都给出，只能取：微笑、生气。",
                   "blush 仅在需要时设为 true", "room（我的房间）、park"):
        assert phrase in full
    single = render_lines_contract({**menu, "poses": ["a"], "blush": False, "scenes": ["room"]})
    assert _example(single) == {"face": "表情标签"}
    assert "outfit 或 pose" in single and "blush" not in single


def test_poses_drawn_with_different_faces_list_their_own():
    menu = {"faces": ["微笑"], "poses": ["a", "a2", "b"],
            "look_faces": {"a": ["微笑", "生气"], "a2": ["微笑", "生气"], "b": ["微笑", "惊讶"]}}
    assert "只能取：微笑、生气（pose 是 a、a2 时）；微笑、惊讶（pose 是 b 时）。" in render_lines_contract(menu)
    apart = render_lines_contract({"faces": [], "poses": ["a", "b"], "look_faces": {"a": ["生气"], "b": ["惊讶"]}})
    assert "生气（pose 是 a 时）；惊讶（pose 是 b 时）。" in apart
    assert _example(apart) == {"face": "表情标签", "pose": "a"}
    same = render_lines_contract({**menu, "look_faces": {pose: ["微笑"] for pose in ("a", "a2", "b")}})
    assert "face 通常每行都给出，只能取：微笑。" in same


@pytest.mark.parametrize(("prompt", "expected"), [
    ("你是测试角色。\n\n" + BILINGUAL_FORMAT, "你是测试角色。"),
    ("开头\n【输出契约与情绪控制】\n" + PACKAGED_FORMAT + "\n结尾", "开头\n结尾"),
    ("合成角色。\n\n" + PACKAGED_FORMAT + "\n\n要求：\n1. 规则。", "合成角色。\n\n要求：\n1. 规则。"),
    ("角色。\n重要：你必须严格输出如下 JSON 格式，但没有结尾。", "角色。\n重要：你必须严格输出如下 JSON 格式，但没有结尾。"),
    ("你是{{user}}的朋友。 ", "你是{{user}}的朋友。 "),
    ("", ""),
])
def test_an_old_format_section_in_a_persona_is_removed(prompt, expected):
    assert strip_old_format_block(prompt) == expected


async def test_every_persona_reaches_the_model_with_one_reply_format(tmp_path):
    db = tmp_path / "contract.db"
    await init_db(db)
    service = ChatService(db_path=str(db))
    personas = {"爱丽丝": '你是爱丽丝，叫玩家{{user}}。\n{"zh": "早"}', "夏目": "你是夏目。\n【输出契约与情绪控制】\n" + PACKAGED_FORMAT}
    async with get_db(str(db)) as conn:
        for name, prompt in personas.items():
            profile = await crud.create_voice_profile(conn, VoiceProfileCreate(
                name=name, gpt_weights_path="a.ckpt", sovits_weights_path="a.pth", ref_audio_path="a.wav",
                prompt_text="テスト", prompt_lang="ja", text_lang="ja", system_prompt=prompt,
            ))
            session = await crud.upsert_session(conn=conn, session_id=name, title="t", voice_profile_id=profile.id)
            messages = await service._prepare_messages(conn=conn, session_id=name, user_prompt="你好", session=session)
            system = messages[0].content
            assert system.startswith(strip_old_format_block(prompt) + "\n\n"), name
            assert system.count(render_lines_contract(messages.menu)) == 1 and '"chinese"' not in system
    # A page left open during an update still asks for the old format.
    assert ChatRequest(prompt="hi", reply_format="old").reply_format == "old"


def test_earlier_replies_are_replayed_in_the_current_format():
    stored = [
        {"index": 0, "zh": "早。", "ja": "おはよう。", "emotion": "happy", "act": {"face": "微笑", "scene": "p1", "place": "公园"},
         "audio": {"status": "ready", "chunks": []}},
        "damaged",
        {"zh": "嗯。", "ja": None, "act": "bad"},
    ]
    assert json.loads(format_lines_turn(stored, chinese="", japanese="", emotion="shy", tts=None)) == {"lines": [
        {"zh": "早。", "ja": "おはよう。", "emotion": "happy", "act": {"face": "微笑", "scene": "公园"}},
        {"zh": "嗯。", "ja": "", "emotion": "shy", "act": {}},
    ]}
    # A message from before lines existed is rebuilt from its text.
    old = json.loads(format_lines_turn(None, chinese="你好。再见。", japanese="やあ。またね。", emotion=None, tts={"speed": 1.2}))
    assert old["tts"] == {"speed": 1.2, "temp": 1.0, "emotion": "gentle"}
    assert [(line["zh"], line["ja"]) for line in old["lines"]] == [("你好。", "やあ。"), ("再见。", "またね。")]


async def test_a_replayed_reply_carries_no_voice_settings_the_model_never_wrote(tmp_path, monkeypatch):
    db, sent = tmp_path / "chat.db", []
    await init_db(db)
    reply = json.dumps({"lines": [
        {"zh": "太好了！", "ja": "やったー！", "emotion": "happy"},
        {"zh": "可是……明天你就要走了。", "ja": "でも……明日にはもう行っちゃうんだね。", "emotion": "sad"},
    ]}, ensure_ascii=False)

    async def stream_chat(messages, model, temperature=1.0, **_):
        sent.append([(message.role, message.content) for message in messages])
        for i in range(0, len(reply), 7):
            yield reply[i:i + 7]

    async def synthesize(sentence, **kwargs):
        path = tmp_path / f"{kwargs['filename_prefix']}.wav"
        path.write_bytes(b"RIFF")
        return f"/audio/{path.name}", path, {}

    monkeypatch.setattr(StreamCoordinator, "_concat_audio_chunks", AsyncMock(return_value=""))
    service = ChatService(db_path=db, tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=synthesize),
                          metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})))
    adapter = SimpleNamespace(stream_chat=stream_chat, api_key="x", last_finish_reason="stop")
    service._get_active_llm_adapter = AsyncMock(return_value=(adapter, "m", "custom"))
    service._spawn_background = lambda coro: coro.close()
    for prompt in ("我明天要出国了", "怎么了"):
        events = [e async for e in service.stream_chat(prompt, session_id="s", ai_adaptive_voice=True)]
        assert events[-1]["event"] == "done"
    await service.aclose()
    role, content = sent[1][-2]
    replayed = json.loads(content)
    assert (role, list(replayed)) == ("assistant", ["lines"])
    assert [line["emotion"] for line in replayed["lines"]] == ["happy", "sad"]


@pytest.mark.parametrize(("raw", "choices"), [
    ('```json\n{"lines": [], "choices": ["选项一", "选项二"]}\n```', ["选项一", "选项二"]),
    ('prefix {"broken": [} {"bad": 1} {"choices": ["X", "Y"]} suffix', ["X", "Y"]),
    ('<think>{"choices": ["a", "b"]}</think>{"choices": ["x\\n\\ty", "x y", " ", 5, "p", "q", "r", "s"]}',
     ["x y", "p", "q", "r"]),
    ('草稿 {"choices": ["a", "b"]}</think>{"choices": ["c", "d"]} <think>{"choices": ["e", "f"]}', ["c", "d"]),
    (json.dumps({"choices": ["太长" * 41, "一", "二"]}), ["一", "二"]),
    ('{"choices": ["只有一个"]}', []),
    ('{"choices": "a"}', []),
    ('{"choices": ["a", "b"', []),
    ("没有选项。", []),
    (None, []),
])
def test_reply_choices_offered_to_the_player(raw, choices):
    assert extract_reply_choices(raw) == choices


def test_what_the_player_said_about_themselves_is_picked_up():
    raw = '{"lines": [], "remember": {"生日": " 5月1日 ", " ": "x", "猫": 3}}'
    assert extract_reply_notes(raw) == {"生日": "5月1日"}
    assert extract_reply_notes('{"remember": "生日"}') == extract_reply_notes(None) == {}


def _turn(*emotions):
    return {"role": "assistant", "content": "嗯", "lines": [{"emotion": emotion} for emotion in emotions]}


@pytest.mark.parametrize(("history", "parts"), [
    ([{"role": "assistant", "emotion": "happy", "content": "今天真开心！"}], ("处于「开心轻快（happy）」的情绪中",)),
    ([_turn("happy", "shy", "shy")], ("从「开心轻快」转为「害羞腼腆（shy）」",)),
    ([_turn("sad"), _turn("cool"), _turn("angry"), {"role": "user", "content": "？", "emotion": "sad"}, _turn("傲娇")],
     ("处于「傲娇别扭（tsundere）」的情绪", "近期走势：冷静沉稳 → 生气不满 → 傲娇别扭")),
    ([_turn("angry", "gentle")], ("刚从「生气不满（angry）」缓和到「温柔平静（gentle）」",)),
    ([_turn("angry"), _turn("gentle")], ("刚从「生气不满（angry）」缓和到「温柔平静（gentle）」",)),
    ([_turn("sad"), _turn("gentle"), _turn("gentle")], ("刚从「低落难过（sad）」缓和到",)),
    ([_turn("sad"), _turn("angry")], ("近期走势：低落难过 → 生气不满",)),
    # Replies saved in older formats, as dicts or records.
    ([{"role": "assistant", "content": '{"lines": [{"emotion": "sad"}]}'}], ("低落难过",)),
    ([{"role": "assistant", "content": '{"tts": {"emotion": "angry"}}'}], ("生气不满",)),
    ([SimpleNamespace(role="assistant", emotion="shy", content_chinese="嗯", content_japanese="うん")], ("害羞腼腆",)),
])
def test_the_mood_of_the_last_replies_carries_over(history, parts):
    hint = build_emotion_continuity_hint(history)
    assert all(part in hint for part in parts), hint
    assert build_emotion_continuity_hint(history, token_budget=None) == hint
    assert build_emotion_continuity_hint(history, token_budget=5) is None


@pytest.mark.parametrize("history", [
    [], [_turn("gentle", "gentle")], [_turn("unknown")], [{"role": "user", "emotion": "happy"}],
    [{"role": "assistant", "content": "{not-json"}], [{"role": "assistant", "emotion": "unknown"}],
])
def test_a_calm_or_unknown_mood_adds_no_hint(history):
    assert build_emotion_continuity_hint(history) is None


def test_narration_is_shown_but_never_voiced_and_goes_back_the_way_it_was_written():
    aside = {"zh": "她笑了笑。", "ja": "", "aside": True}
    spoken = {"zh": "走吧。", "ja": "行こう。", "emotion": "happy", "act": {}}
    parser = StreamingBilingualParser()
    raw = json.dumps({"lines": [
        spoken, {**aside, "zh": "（她笑了笑。）", "ja": "笑った", "act": {"face": "微笑", "scene": "公园"}}, {"aside": "风停了。"},
        {"zh": " ", "aside": True}, {"zh": "到了。", "ja": "着いた。", "emotion": "gentle", "act": {}, "aside": False},
    ]}, ensure_ascii=False)
    voiced = []
    for start in range(0, len(raw), 7):
        voiced += parser.feed_chunk(raw[start:start + 7])[1]
    parser.finalize()
    lines = parser.normalized_lines()
    assert [(line["zh"], line["ja"], line["emotion"], line["act"]) for line in lines] == [
        ("走吧。", "行こう。", "happy", {}), ("她笑了笑。", "", "happy", {"aside": True, "scene": "公园"}),
        ("风停了。", "", "happy", {"aside": True}), ("到了。", "着いた。", "gentle", {}),
    ]
    assert parser.chinese_extracted == "走吧。（她笑了笑。）（风停了。）到了。" and parser.japanese_extracted == "行こう。着いた。"
    assert sanitize_act({"aside": True, "face": "x"}, None, line_index=0, character="栞") == {"aside": True}
    replayed = format_lines_turn(lines[:3], chinese="", japanese="", emotion=None)
    assert json.loads(replayed)["lines"] == [spoken, {**aside, "act": {"scene": "公园"}}, {**aside, "zh": "风停了。"}]
    only = format_lines_turn(lines[1:2], chinese="", japanese="", emotion=None)
    history = [ChatMessage(role="assistant", content=text) for text in (replayed, only)]
    without = without_narration(history)
    assert json.loads(without[0].content)["lines"] == [spoken]
    assert without[1].content == only, "a reply is never emptied"
