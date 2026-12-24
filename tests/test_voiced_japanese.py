"""What the voice engine is given for a Japanese line: the spoken words only, written so it reads them right."""
import pytest
from fastapi.testclient import TestClient

from galgame2voice.services.chat_pipelines.reply_contract import render_lines_contract
from galgame2voice.services.chat_pipelines.tts_pipeline import TtsStreamPipeline
from galgame2voice.services.tts_cache_manager import TtsCacheManager
from galgame2voice.utils.custom_readings import clean_readings, reading_to_katakana, set_custom_readings
from galgame2voice.utils.japanese_phonetics import normalize_japanese_for_tts
from galgame2voice.utils.text_splitter import normalize_dialogue_prosody


@pytest.fixture(autouse=True)
def _no_custom_readings():
    set_custom_readings([])
    yield
    set_custom_readings([])


@pytest.mark.parametrize(("text", "spoken"), [
    # Actions, moods, scene labels and glosses in brackets are silent.
    ("（微笑んで）（待って）", "待って"),
    ("（頬を赤らめて）ありがとう", "ありがとう"),
    ("（ぷくっと頬を膨らませて）", ""),
    ("（照れながら！）", ""),
    ("（ぼそっと）ばか", "ばか"),
    ("（いたずらっぽく）ふふ", "ふふ"),
    ("（ほっと）よかった", "よかった"),
    ("（翌朝）おはよう", "おはよう"),
    ("（驚）本当？", "本当？"),
    ("まあね（ドヤ）", "まあね"),
    ("うん（困り顔）", "うん"),
    ("えへ（てへぺろ）", "えへ"),
    ("お兄ちゃん（はぁと〜）", "お兄ちゃん"),
    ("先生（うふふっ…）、今日もよろしくね。", "先生、今日もよろしくね。"),
    ("（クスクス笑い）天音ちゃん可愛いね", "あまねちゃん可愛いね"),
    ("（慢慢地伸出手）はい", "はい"),
    ("（他看向窗外）綺麗だね", "綺麗だね"),
    ("おはよう！（早上好）", "おはよう！"),
    ("（中文：早上好！）", ""),
    ("（（（深層の心の声）））こんにちは！", "こんにちは！"),
    ("(sigh) (blushing slightly)ありがと", "ありがと"),
    ("＊照れる＊うん", "うん"),
    ("（手を振る）またね", "またね"),
    ("（目を細めて見るよ）おはよう", "おはよう"),
    ("（くすっと笑う）ねえ", "ねえ"),
    ("（困ったように）うん", "うん"),
    ("（普段より少し真剣な口調で）聞いて", "聞いて"),
    ("（突然のことにびっくりして）えっ", "えっ"),
    ("（その日の数時間後）会えたね", "会えたね"),
    ("（わははっ）そうだね", "そうだね"),
    ("（ニコッ）おはよう", "おはよう"),
    ("（きょとん……）えっ", "えっ"),
    ("（……）うん", "うん"),
    ("【温柔】本当？", "本当？"),
    ("（茫然……）本当？", "本当？"),
    ("（望着天空中的白云，久久地沉默了一下）本当？", "本当？"),
    ("（微笑みを浮かべながら）どうぞ", "どうぞ"),
    # Speech, thoughts and stressed words in brackets are still said.
    ("（行かないで）", "行かないで"),
    ("（少しだけでいいから、そばにいて）", "少しだけでいいから、そばにいて"),
    ("（頭を撫でてくれる？）", "頭を撫でてくれる？"),
    ("（元気出して！）", "元気出して！"),
    ("（ゆっくり！）", "ゆっくり！"),
    ("（意味深？）", "意味深？"),
    ("（おはよう）（早上好）", "おはよう"),
    ("[sigh]（誰？）", "誰？"),
    ("「（大丈夫）」", "大丈夫"),
    ("(OK)", "OK"),
    ("*ゆっくり*休んでね", "ゆっくり休んでね"),
    ("私と（ずっと）いてね", "私とずっといてね"),
    ("【心の声：顔が熱い……！】ふん。", "顔が熱い……！ふん。"),
    ("（心声：看他这么努力）加油。", "看他这么努力加油。"),
    ("（乃爱？）", "のあ？"),
    ("（目が合ったね嬉しい）", "目が合ったね嬉しい"),
    ("（目の前にいるのは君だけ）", "目の前にいるのは君だけ"),
    ("（あなたのことが、好き…）", "あなたのことが、好き…"),
    ("（会えますように）", "会えますように"),
    ("（待って（ため息）ね）", "待ってね"),
    ("*心の声：好き*えっと", "好きえっと"),
    ("「おはよう」って『先生』が言ったよ", "おはようって先生が言ったよ"),
    # Hearts, emoji, kaomoji, laughing w and sleeping z have no sound.
    ("えー///恥ずかしい😊", "えー、恥ずかしい"),
    ("すごい♪ね", "すごい、ね"),
    ("Σ(ﾟДﾟ)えっ", "えっ"),
    ("やだ>_<www", "やだ"),
    ("おはよ…zzz💤", "おはよ…"),
    ("3>2だよ", "3>2だよ"),
    ("やば！ｗ マジｗ", "やば！ マジ"),
    ("ごめんねm(_ _)m ヾ(≧▽≦*)oわーい", "ごめんね わーい"),
    ("(・∀・)ノやあ T_Tひどい^^;", "やあ ひどい"),
    ("[公式サイト](https://example.com/a)だよ", "公式サイトだよ"),
    ("**大事**だよ、`コード`だよ", "大事だよ、コードだよ"),
    # Numbers, units, clock times and ranges.
    ("10:30に集合", "10時30分に集合"),
    ("9:00です", "9時です"),
    ("24:59です", "24時59分です"),
    ("25:00です", "25:00です"),
    ("10:60です", "10:60です"),
    ("1.5km走ったよ", "1点5キロ走ったよ"),
    ("家賃は1,000円、-5℃", "家賃は1000円、マイナス5度"),
    ("3km〜5kmくらい", "3キロから5キロくらい"),
    ("1〜2", "1、2"),
    ("成功率は５０%、体温は36.5℃だよ", "成功率は50パーセント、体温は36点5度だよ"),
    ("身長は160cm、体重は45kgだね", "身長は160センチ、体重は45キロだね"),
    ("第1話〜第3話は4Gで見てね", "第1話から第3話は4Gで見てね"),
    ("99%", "99%"),
    ("１・２・３", "1、2、3"),
    # Wave dashes, middle dots and dots.
    ("Ａ〜Ｂ", "Ａ、Ｂ"),
    ("Ａ・Ｂ", "Ａ、Ｂ"),
    ("ねぇ〜", "ねぇー"),
    ("〜！", "！"),
    ("・", ""),
    ("えっと・・・", "えっと…"),
    ("", ""),
    # Readings written after a word replace it, and are not said twice.
    ("側（そば）にいて", "そばにいて"),
    ("行こう（いこう）", "いこう"),
    ("大好き（すき）", "大好きすき"),
    ("先生（せんせい）、先生（ふふっ）", "せんせい、先生"),
    ("王小明（ワン・シャオミン）さん", "ワン、シャオミンさん"),
    ("｜乃愛《のあ》、本気《マジ》で？", "のあ、マジで？"),
    ("生徒会長白雪（しらゆき）です。", "生徒会長白雪です。"),
    ("生徒会長白雪《しらゆき》", "生徒会長白雪"),
    ("美羽《みう》だよ", "みうだよ"),
    # Names and words the engine misreads, and Chinese characters in a Japanese line.
    ("お兄、乃愛だよ", "おにい、のあだよ"),
    ("お兄様、お姉様、お兄ちゃん", "おにいさま、おねえさま、お兄ちゃん"),
    ("朝武芳乃と常陸茉子", "ともたけよしのとひたちまこ"),
    ("丛雨と鞍馬小春だよ", "むらさめとくらまこはるだよ"),
    ("明月栞那、四季夏目", "めいげつかんな、しきなつめ"),
    ("綾地寧々と椎葉紬だよ", "あやちねねとしいばつむぎだよ"),
    ("お腹が空いたのに席が空いてない", "お腹がすいたのに席が空いてない"),
    ("この本、大分読んだよ、大分県でね", "この本、だいぶ読んだよ、大分県でね"),
    ("有難う、お祖母ちゃん。暇だね", "ありがとう、おばあちゃん。ひまだね"),
    ("机の上に風邪薬があるよ、あの方の所為だ", "机の上にかぜぐすりがあるよ、あのかたのせいだ"),
    ("辛かったね、もう大丈夫", "つらかったね、もう大丈夫"),
    ("このカレー、辛かったね", "このカレー、からかったね"),
    ("何と何が欲しいの", "なにとなにが欲しいの"),
    ("ｱﾘｶﾞﾄｳ、ﾊﾟﾊﾟ！", "アリガトウ、パパ！"),
    ("关系ないって说って", "関係ないって言って"),
    ("陈さん、おはよう", "陳さん、おはよう"),
    ("你说时间不够", "你说时间不够"),
    ("你看，蒲公英！", "你看，蒲公英！"),
    ("她が你を听いてるよ", "彼女があなたを聞いてるよ"),
    # The model's reasoning is never read out.
    ("第一段思考</think>第二段思考，再斟酌一下怎么温柔安慰用户吧</think>有我在呢。", "有我在呢。"),
    ("外层思考 <think>内层草稿</think> 继续外层思考</think>有我在呢。", "有我在呢。"),
    ("<think/>こんにちは", "こんにちは"),
    ("<thought>どうしよう", ""),
    ("うん。<thi", "うん。"),
])
def test_only_the_spoken_words_reach_the_voice(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize(("text", "sent"), [
    ("、それで――ね 。", "それで…ね。"), ("……、もう、、いいよ、。", "……もう、いいよ。"), ("待って、", "待って。"),
    ("Hello , world !", "Hello, world!"), ("こんにちは！元気ですか？", "こんにちは！元気ですか？"), ("", ""),
])
def test_pauses_are_written_the_way_the_engine_reads_them(text, sent):
    assert normalize_dialogue_prosody(text) == sent


@pytest.mark.parametrize("text", ["www😊", "zzz💤", "ｰｰｰ", "(´ｰ｀)", "（ﾄﾞｷﾄﾞｷ）", "（ため息）……", "<think>考え中"])
def test_a_line_with_nothing_to_say_starts_no_voice(text):
    assert not TtsStreamPipeline.is_vocal_sentence(text)
    assert TtsStreamPipeline.is_vocal_sentence("（ため息）うん、行こう。")


@pytest.mark.parametrize(("line", "voiced"), [
    ("小雨、起きて。", "コサメ、起きて。"),
    # The model's own reading after the word is replaced too, not read a second time.
    ("小雨（シャオユー）さん、小雨《こあめ》さん", "コサメさん、コサメさん"),
    # The player's reading wins over a built-in one, and the longer word over the shorter.
    ("天音ちゃん", "テンネちゃん"),
    ("天音川です", "アマネガワです"),
    # A short word is not replaced inside a longer one.
    ("葵先輩だ、向日葵がきれい", "アオイ先輩だ、向日葵がきれい"),
    ("Levenは？Elevenは？", "レヴェンは？Elevenは？"),
    ("リンとプリンを食べる", "リーンとプリンを食べる"),
    ("小雨，你好吗？", "小雨，你好吗？"),
])
def test_words_are_voiced_as_the_player_wrote(line, voiced):
    set_custom_readings(clean_readings([
        ("小雨", "kosame"), ("天音", "tenne"), ("天音川", "amanegawa"), ("葵", "aoi"), ("Leven", "レヴェン"), ("リン", "リーン"),
    ]))
    once = normalize_japanese_for_tts(line)
    assert once == voiced
    assert normalize_japanese_for_tts(once) == once


@pytest.mark.parametrize(("typed", "kana"), [
    ("こさめ", "コサメ"), ("Kosame", "コサメ"), ("shinnosuke", "シンノスケ"), ("jun'ichi", "ジュンイチ"), ("yūki", "ユーキ"),
    ("sakka", "サッカ"), ("matcha", "マッチャ"), ("sempai", "センパイ"), ("wan shaomin", "ワン・シャオミン"),
    ("xiaoyu", None), ("小雨", None), ("kosam", None), ("", None), ("!?", None),
])
def test_a_typed_reading_becomes_katakana_or_is_refused(typed, kana):
    assert reading_to_katakana(typed) == kana


@pytest.mark.parametrize(("items", "words"), [
    ([("小雨", "")], "还没填读音"), ([("", "kosame")], "还没填要改的词"), ([("小雨", "xiaoyu")], "看不懂"),
    ([("は", "wa")], "只有一个字母或假名"), ([("！", "a")], "不是能念出来的词"), ([("あ" * 21, "a")], "太长"),
    ([("小雨", "kosame"), ("小雨", "koame")], "两个不同的读音"), ([(f"名{i}", "na") for i in range(51)], "最多保存 50"),
])
def test_a_bad_reading_list_says_what_to_fix(items, words):
    with pytest.raises(ValueError, match=words):
        clean_readings(items)


def test_saved_readings_apply_at_once_and_after_a_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("GALGAME2VOICE_DATA_DIR", str(tmp_path))
    from galgame2voice.config import get_settings
    from galgame2voice.main import create_app

    get_settings.cache_clear()
    cache = TtsCacheManager(cache_dir=tmp_path)
    old_recording = cache.compute_cache_key("小雨だ")[0]
    assert "指定的读音" not in render_lines_contract(None)
    with TestClient(create_app(), base_url="http://127.0.0.1") as client:
        assert client.get("/api/voice/readings").json() == {"readings": []}
        rows = [{"written": " 小雨 ", "reading": "kosame"}, {"written": " ", "reading": ""}]
        saved = client.put("/api/voice/readings", json={"readings": rows})
        assert saved.json() == {"readings": [{"written": "小雨", "reading": "コサメ"}]}
        refused = client.put("/api/voice/readings", json={"readings": [{"written": "小雨", "reading": "xiaoyu"}]})
        assert refused.status_code == 422 and "看不懂" in refused.text
        assert normalize_japanese_for_tts("小雨だ") == "コサメだ"
        # The old recording is not replayed, and the model is told the reading.
        assert cache.compute_cache_key("小雨だ")[0] != old_recording
        assert "这些词用指定的读音：小雨=コサメ；" in render_lines_contract(None)
    set_custom_readings([])
    with TestClient(create_app(), base_url="http://127.0.0.1"):
        assert normalize_japanese_for_tts("小雨だ") == "コサメだ"
