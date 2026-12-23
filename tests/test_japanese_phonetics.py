"""
Tests for Japanese phonetics normalizer and Galgame proper noun pronunciations.
Validates that:
1. "乃愛" is normalized to "のあ" (Noa), preventing pyopenjtalk's erroneous "rino" pronunciation.
2. "お兄" vocatives are normalized to "おにい", preventing "oani" mispronunciations.
3. Other Yuzusoft character names (天音, 来海, 輝耶, 七海, 羽月, 叢雨, 栞那, etc.) are properly normalized.
4. Inline furigana brackets 漢字（ふりがな） are resolved to kana.
5. Stage directions remain properly stripped while preserving dialogue.
"""

import pytest
from galgame2voice.utils.japanese_phonetics import (
    normalize_japanese_furigana,
    normalize_galgame_names_and_readings,
    normalize_japanese_for_tts,
    clean_japanese_parentheses,
    extract_stage_directions_and_emotion,
)
from galgame2voice.services.gpt_sovits_client import (
    normalize_japanese_for_tts as client_normalize,
    clean_japanese_parentheses as client_clean,
)
from galgame2voice.services.tts_cache_manager import TtsCacheManager


def test_shirayuki_noa_phonetic_normalization():
    """Verifies 白雪乃愛 and 乃愛 are normalized to のあ, never 'rino'."""
    raw1 = "乃愛？"
    assert normalize_japanese_for_tts(raw1) == "のあ？"

    raw2 = "白雪乃愛先輩、こんにちは！"
    assert normalize_japanese_for_tts(raw2) == "しらゆきのあ先輩、こんにちは！"

    raw3 = "乃愛ちゃん、お昼ご飯食べに行こう！"
    assert normalize_japanese_for_tts(raw3) == "のあちゃん、お昼ご飯食べに行こう！"

    raw4 = "乃爱？"  # Simplified Chinese input
    assert normalize_japanese_for_tts(raw4) == "のあ？"


def test_user_dialogue_screenshot_sentence():
    """
    Verifies the exact user dialogue sentence from the screenshot with Tanikaze Amane:
    '乃愛？おや、お兄にしては気にかけてるじゃん。最近は元気みたいだよ、部活で忙しいみたいで、LINEの返信ものんびりしてるけど。……何、お兄って乃愛のこと気になるわけ？'
    """
    raw_sentence = (
        "乃愛？おや、お兄にしては気にかけてるじゃん。最近は元気みたいだよ、部活で忙しいみたいで、"
        "LINEの返信ものんびりしてるけど。……何、お兄って乃愛のこと気になるわけ？"
    )
    normalized = normalize_japanese_for_tts(raw_sentence)

    # 乃愛 must be replaced with のあ
    assert "乃愛" not in normalized
    assert "のあ？" in normalized
    assert "のあのこと" in normalized

    # お兄 vocative must be replaced with おにい
    assert "おにいにしては" in normalized
    assert "おにいって" in normalized


def test_tanikaze_amane_and_riku_phonetics():
    """Verifies Tanikaze Amane and Tanikaze Riku proper nouns."""
    assert normalize_japanese_for_tts("谷風天音") == "タニカゼアマネ"
    assert normalize_japanese_for_tts("天音、おはよう") == "あまね、おはよう"
    assert normalize_japanese_for_tts("谷風李空") == "タニカゼリク"
    assert normalize_japanese_for_tts("李空くん") == "りくくん"


def test_other_yuzusoft_heroines_phonetics():
    """Verifies character name readings across Yuzusoft titles."""
    # Kohibari Kurumi (天使☆騒々)
    assert normalize_japanese_for_tts("小雲雀来海") == "こひばりくるみ"
    assert normalize_japanese_for_tts("来海ちゃん") == "くるみちゃん"

    # Hoshikawa Kaguya (天使☆騒々)
    assert normalize_japanese_for_tts("星河輝耶") == "ほしかわかぐや"
    assert normalize_japanese_for_tts("輝耶様") == "かぐや様"

    # Arihara Nanami (RIDDLE JOKER)
    assert normalize_japanese_for_tts("在原七海") == "ありはらななみ"
    assert normalize_japanese_for_tts("七海、ご飯できたよ") == "ナナミ、ご飯できたよ"

    # Nijoin Hazuki (RIDDLE JOKER)
    assert normalize_japanese_for_tts("二条院羽月") == "ニジョーインハヅキ"
    assert normalize_japanese_for_tts("羽月先輩") == "はづき先輩"

    # Murasame (千恋＊万花)
    assert normalize_japanese_for_tts("叢雨、どうしたの？") == "むらさめ、どうしたの？"
    assert normalize_japanese_for_tts("丛雨") == "むらさめ"

    # Mayuzuki Kanna (喫茶ステラと死神の蝶)
    assert normalize_japanese_for_tts("明月栞那") == "めいげつかんな"
    assert normalize_japanese_for_tts("栞那さん") == "かんなさん"

    # Saionji Fuuri (天使☆騒々)
    assert normalize_japanese_for_tts("西園寺風莉") == "さいおんじふうり"
    assert normalize_japanese_for_tts("風莉ちゃん") == "ふうりちゃん"


@pytest.mark.parametrize("line", ["将来海外で働きたいな。", "本来海は苦手なの。", "未来海岸ってどこ？"])
def test_kurumi_name_is_not_read_inside_words_ending_in_rai(line):
    """将来/本来/未来 followed by 海 must not be voiced as 将くるみ外 etc."""
    assert normalize_japanese_for_tts(line) == line


def test_kurumi_name_is_still_read_on_its_own():
    assert normalize_japanese_for_tts("来海ちゃん、おはよう！") == "くるみちゃん、おはよう！"
    assert normalize_japanese_for_tts("来海、待って") == "くるみ、待って"
    assert normalize_japanese_for_tts("ねえ来海") == "ねえくるみ"
    assert normalize_japanese_for_tts("小雲雀来海です") == "こひばりくるみです"


@pytest.mark.parametrize("line,expected", [
    ("今日来海ちゃんと遊んだ", "今日くるみちゃんと遊んだ"),
    ("今来海と話してる", "今くるみと話してる"),
    ("最近来海ちゃん元気？", "最近くるみちゃん元気？"),
    ("将来来海と結婚したい", "将来くるみと結婚したい"),
    ("昨日（ため息）来海と喧嘩しちゃった", "昨日くるみと喧嘩しちゃった"),
])
def test_kurumi_name_after_kanji_adverb_is_still_read(line, expected):
    """Kanji adverbs/time nouns before 来海 (not forming a 〜来 word) must still normalize to くるみ."""
    assert normalize_japanese_for_tts(line) == expected


def test_vocatives_and_kinship():
    """Verifies honorifics and vocatives: お兄様, お兄, お姉様, お姉."""
    # お兄様 -> おにいさま
    assert normalize_japanese_for_tts("お兄様、お帰りなさい") == "おにいさま、お帰りなさい"

    # お兄 alone / vocative -> おにい
    assert normalize_japanese_for_tts("お兄、何してるの？") == "おにい、何してるの？"
    assert normalize_japanese_for_tts("お兄！バカ！") == "おにい！バカ！"
    assert normalize_japanese_for_tts("お兄ってさ…") == "おにいってさ…"

    # お兄ちゃん should preserve ちゃん
    assert normalize_japanese_for_tts("お兄ちゃん、大好き！") == "お兄ちゃん、大好き！"

    # お姉様 -> おねえさま
    assert normalize_japanese_for_tts("お姉様、ごきげんよう") == "おねえさま、ごきげんよう"
    assert normalize_japanese_for_tts("お姉、ちょっと聞いて！") == "おねえ、ちょっと聞いて！"


@pytest.mark.parametrize("line,expected", [
    ("お兄のバカ！", "おにいのバカ！"),
    ("お兄の部屋、入っていい？", "おにいの部屋、入っていい？"),
    ("お兄だって知ってるでしょ？", "おにいだって知ってるでしょ？"),
    ("お兄なんて知らない！", "おにいなんて知らない！"),
    ("お兄へ。", "おにいへ。"),
    ("お兄まで来たの？", "おにいまで来たの？"),
    ("お姉の服、借りたよ。", "おねえの服、借りたよ。"),
    ("お姉だって怒るよ？", "おねえだって怒るよ？"),
])
def test_onii_and_onee_are_read_before_any_particle(line, expected):
    """お兄の / お兄だって / お兄なんて / お兄へ must not be voiced as オアニ…."""
    assert normalize_japanese_for_tts(line) == expected


@pytest.mark.parametrize("line", [
    "お兄ちゃん、大好き！",
    "お兄さん、こんにちは",
    "お兄貴、行くぞ",
    "お兄上はお元気ですか",
    "お兄ぃ！",
    "お姉ちゃんの服",
    "お姉さん、ありがとう",
    "お姉ぇ！",
    "お姉ぇちゃん、待って！",
])
def test_onii_and_onee_leave_compound_forms_alone(line):
    assert normalize_japanese_for_tts(line) == line


def test_inline_furigana_resolution():
    """Verifies inline furigana extraction: 漢字（ふりがな） -> ふりがな."""
    assert normalize_japanese_for_tts("乃愛（のあ）") == "のあ"
    assert normalize_japanese_for_tts("李空(りく)くん") == "りくくん"
    assert normalize_japanese_for_tts("天音（あまね）ちゃん") == "あまねちゃん"


def test_stage_directions_with_phonetics():
    """Verifies stage directions are still stripped while names are normalized."""
    assert normalize_japanese_for_tts("（ため息）乃愛、おはよう。") == "のあ、おはよう。"
    assert normalize_japanese_for_tts("【怒り】お兄！どこ見てるの！") == "おにい！どこ見てるの！"
    assert normalize_japanese_for_tts("（クスクス笑い）天音ちゃん可愛いね") == "あまねちゃん可愛いね"


def test_cache_key_computation_uses_normalized_text():
    """Verifies that TtsCacheManager.compute_cache_key uses phonetically normalized text."""
    manager = TtsCacheManager()
    key1, clean1, _ = manager.compute_cache_key("乃愛？")
    key2, clean2, _ = manager.compute_cache_key("のあ？")

    assert clean1 == "のあ？"
    assert clean2 == "のあ？"
    assert key1 == key2, "Cache key for '乃愛？' and 'のあ？' must match for deduplication"


def test_dracu_riot_and_more_titles():
    """Verifies DRACU-RIOT!, Tenjin Ranman, and other titles phonetics."""
    assert normalize_japanese_for_tts("矢来美羽") == "やらいみう"
    assert normalize_japanese_for_tts("美羽、待って！") == "みう、待って！"
    assert normalize_japanese_for_tts("布良梓") == "メラアズサ"
    assert normalize_japanese_for_tts("稲叢莉音") == "いなむらりおん"
    assert normalize_japanese_for_tts("千歳佐奈") == "ちとせさな"
    assert normalize_japanese_for_tts("千恋万花") == "せんれんばんか"
    assert normalize_japanese_for_tts("義妹") == "ぎまい"


def test_expanded_stage_cues():
    """Verifies onomatopoeia stage cues like ふふっ, ドキドキ, えへへ are stripped."""
    assert normalize_japanese_for_tts("（ふふっ）どうしたの？") == "どうしたの？"
    assert normalize_japanese_for_tts("（ドキドキ）緊張するな…") == "緊張するな…"
    assert normalize_japanese_for_tts("（えへへ）褒められちゃった！") == "褒められちゃった！"
    assert normalize_japanese_for_tts("（ははは）どうしたの？") == "どうしたの？"


class TestJapaneseParenthesesCleaner:
    """Edge cases for Japanese parenthetical stage-cue removal."""

    def test_closing_bracket_only(self):
        text = "こんにちは）マスター"
        assert clean_japanese_parentheses(text) == "こんにちはマスター"

    def test_empty_and_whitespace(self):
        assert clean_japanese_parentheses("") == ""
        assert clean_japanese_parentheses("   ") == ""
        assert clean_japanese_parentheses(None) == ""

    def test_pure_text_unchanged(self):
        pure = "先生、準備は完了しました！いつでも出発できます。"
        assert clean_japanese_parentheses(pure) == pure



def test_tts_cleaner_strips_kaomoji_urls_markdown_laugh_w_and_inner_voice():
    """TTS cleaning removes kaomoji, URLs, Markdown wrappers, laugh w's, asterisk markup, and inner-voice labels."""
    # Kaomoji
    assert normalize_japanese_for_tts("(´・ω・｀)") == ""
    assert normalize_japanese_for_tts("(T_T)") == ""
    assert normalize_japanese_for_tts("(≧ω≦)") == ""
    assert normalize_japanese_for_tts("ごめんね (´・ω・｀)") == "ごめんね"
    assert normalize_japanese_for_tts("やったね！(≧ω≦)") == "やったね！"

    # Markdown links, standalone URLs, bold/italic/code wrappers, laugh w
    assert (
        normalize_japanese_for_tts("詳しくは[公式ガイド](https://example.com/guide)を見てね **めっちゃ簡単** www")
        == "詳しくは公式ガイドを見てね めっちゃ簡単"
    )
    assert normalize_japanese_for_tts("見てね https://example.com/guide だよ") == "見てね だよ"
    assert normalize_japanese_for_tts("https://example.com/guide") == ""
    assert normalize_japanese_for_tts("これは`テスト`と__強調__だよｗｗｗ！") == "これはテストと強調だよ！"
    assert normalize_japanese_for_tts("www") == ""

    # Single-asterisk emphasis vs known stage cues
    assert normalize_japanese_for_tts("*本当に*嬉しい！") == "本当に嬉しい！"
    assert normalize_japanese_for_tts("*ため息* もう知らない！") == "もう知らない！"
    assert normalize_japanese_for_tts("*微笑みながら* もう知らない！") == "もう知らない！"
    assert "*" not in normalize_japanese_for_tts("*頬を膨らませる* もう知らない！")

    # Inner voice label prefix (keep spoken monologue, drop label; bare stage cue still stripped)
    assert (
        normalize_japanese_for_tts("【心の声：本当はすごく嬉しい】ふん、付き合ってあげるわ。")
        == "本当はすごく嬉しいふん、付き合ってあげるわ。"
    )
    assert normalize_japanese_for_tts("（心声：其实我很开心）哼！") == "其实我很开心哼！"
    assert normalize_japanese_for_tts("心の声が聞こえる") == "心の声が聞こえる"


def test_inner_voice_monologue_starting_with_action_word_is_preserved():
    """Inner-voice monologues starting with action words like 顔/落ち着/看 must not be stripped as stage cues."""
    assert normalize_japanese_for_tts("【心の声：顔が熱い……！】ふん。") == "顔が熱い……！ふん。"
    assert normalize_japanese_for_tts("【心の声：落ち着け、私！】大丈夫。") == "落ち着け、私！大丈夫。"
    assert normalize_japanese_for_tts("（心声：看他这么努力，真好）加油。") == "看他这么努力，真好加油。"
    assert normalize_japanese_for_tts("【心の声：顔が熱い……！】") == "顔が熱い……！"
    assert normalize_japanese_for_tts("（心の声）") == ""
    assert normalize_japanese_for_tts("【心の声：……】") == ""


@pytest.mark.parametrize("text,expected", [
    ("おはよう！（早上好）", "おはよう！"),
    ("ばか（笨蛋）", "ばか"),
    ("待って（等一下）！", "待って！"),
    ("おはよう！（中文：早上好！）", "おはよう！"),
    ("大好き(翻译：最喜欢你)", "大好き"),
    ("のあ（乃愛）だよ", "のあだよ"),
    ("（小さな声で）ありがとう", "ありがとう"),
    ("（ずっと一緒だよ）", "ずっと一緒だよ"),
])
def test_chinese_gloss_in_brackets_is_not_read(text, expected):
    """A bracket of kanji only, or one labeled 中文：, glosses the line; the Japanese voice would misread it."""
    assert normalize_japanese_for_tts(text) == expected


@pytest.mark.parametrize("text,expected", [
    ("（中文：早上好！）", ""),
    ("「ばか（笨蛋）」", "ばか"),
    ("（おはよう）（早上好）", "おはよう"),
    ("「（大丈夫）」", "大丈夫"),
    ("（微笑んで）（秘密）", "秘密"),
    ("【ため息】（大丈夫）", "大丈夫"),
    ("[sigh]（誰？）", "誰？"),
])
def test_gloss_drop_only_applies_after_spoken_text_unless_labeled(text, expected):
    """Leading stage cues and quotes do not turn a standalone kanji bracket into a gloss."""
    assert normalize_japanese_for_tts(text) == expected


@pytest.mark.parametrize("text,expected", [
    ("うう>_<", "うう"),
    ("にゃん＞＜", "にゃん"),
    ("やだ><恥ずかしい", "やだ恥ずかしい"),
    ("ばか＞//＜", "ばか"),
    ("えへへ^^", "えへへ"),
    ("うん^_^;", "うん"),
    ("ありがと＾ω＾！", "ありがと！"),
    ("うぅ…T_T", "うぅ…"),
    ("ふぇぇ;;", "ふぇぇ"),
    ("3>2だよ", "3>2だよ"),
    ("<小声>ばか", "<小声>ばか"),
    ("やったね！www^^", "やったね！"),
    ("マジかw;;", "マジか"),
    ("やだ>_<www", "やだ"),
    (">_< www", ""),
    ("ＴＥＳＴ＿ＴＩＭＥ", "ＴＥＳＴ＿ＴＩＭＥ"),
])
def test_bare_emoticon_is_not_read(text, expected):
    """An emoticon without brackets has no reading; GPT-SoVITS would get >, <, ^, _ or ; as unknown tokens."""
    assert normalize_japanese_for_tts(text) == expected


@pytest.mark.parametrize("text,expected", [
    ("＊照れ＊ばか", "ばか"),
    ("＊ため息＊もう知らない！", "もう知らない！"),
    ("＊本当に＊嬉しい！", "本当に嬉しい！"),
])
def test_fullwidth_asterisk_action_is_not_read(text, expected):
    """A Chinese keyboard types ＊ for *; ＊照れ＊ is the same action cue as *照れ*."""
    assert normalize_japanese_for_tts(text) == expected


def test_fullwidth_asterisk_action_sets_the_emotion():
    from galgame2voice.services.emotion_classifier import classify_emotion, detect_emotion_cue, extract_bracketed_emotion
    from galgame2voice.services.streaming_parser import StreamingBilingualParser

    assert extract_stage_directions_and_emotion("＊照れ＊ばか")[1] == extract_stage_directions_and_emotion("*照れ*ばか")[1]
    assert extract_bracketed_emotion("＊ため息＊もう知らない！") == ("sad", "もう知らない！")
    assert detect_emotion_cue("", "＊ため息＊もう知らない！") == "sad"
    assert classify_emotion("才不是", "＊照れ＊ばか") == "shy"

    parser = StreamingBilingualParser()
    parser.feed_chunk('{"lines": [{"zh": "我不管了！", "ja": "＊ため息＊もう知らない！"}]}')
    parser.finalize()
    assert parser.normalized_lines()[0]["emotion"] == "sad"


def test_single_fullwidth_asterisk_in_title_does_not_pair_with_ascii_or_bracket_cue():
    assert normalize_japanese_for_tts("千恋＊万花が好き！*照れ*") == "せんれんばんかが好き！"
    assert extract_stage_directions_and_emotion("千恋＊万花が好き！*照れ*") == ("千恋＊万花が好き！", "shy")
    assert extract_stage_directions_and_emotion("千恋＊万花の笑顔が好き（ため息）") == ("千恋＊万花の笑顔が好き", "sad")


def test_laugh_w_cleaning_runs_after_kaomoji_and_respects_boundaries():
    """Laugh w cleaning handles trailing kaomoji, long vowel/punctuation boundaries, and preserves www domains."""
    assert normalize_japanese_for_tts("やったね！www (≧ω≦)") == "やったね！"
    assert normalize_japanese_for_tts("すげーwww マジで！") == "すげー マジで！"
    assert normalize_japanese_for_tts("えっ！？www ちょっと待って！") == "えっ！？ ちょっと待って！"
    # The laugh goes; the wave dash left alone after it has no word to draw out.
    assert normalize_japanese_for_tts("www～") == ""
    assert normalize_japanese_for_tts("詳しくは www.example.com を見てね") == "詳しくは www.example.com を見てね"
    assert normalize_japanese_for_tts("awww!") == "awww!"
    assert normalize_japanese_for_tts("www123") == "www123"


@pytest.mark.parametrize("text,expected", [
    ("おはよ…zzz", "おはよ…"),
    ("むにゃ…ZZZ。", "むにゃ…。"),
    ("すやすや zzZ", "すやすや"),
    ("ｚｚｚ…おやすみ", "…おやすみ"),
    ("Zzz…", "…"),
])
def test_sleeping_zzz_is_not_spelled_out(text, expected):
    assert normalize_japanese_for_tts(text) == expected


@pytest.mark.parametrize("text", ["jazzが好き", "buzzz", "zzz123"])
def test_a_latin_word_with_zz_is_kept(text):
    assert normalize_japanese_for_tts(text) == text


@pytest.mark.parametrize("text,expected", [
    ("マジかw", "マジか"),
    ("そうなんだｗ", "そうなんだ"),
    ("それなw。", "それな。"),
    ("ほんとw!?", "ほんと!?"),
    ("マジ？ｗ", "マジ？"),
    ("本当！w", "本当！"),
    ("えっ！？w。", "えっ！？。"),
])
def test_a_single_laughing_w_is_not_spelled_out(text, expected):
    assert normalize_japanese_for_tts(text) == expected


@pytest.mark.parametrize("text", ["新しいwebサイト", "これはwifi", "こんにちはworld", "Aw", "3w", "OK!w"])
def test_a_w_that_starts_or_ends_a_latin_word_is_kept(text):
    assert normalize_japanese_for_tts(text) == text


def test_fullwidth_alphanumeric_and_ideographic_zero_inside_brackets_are_preserved():
    assert normalize_japanese_for_tts("（ＯＫ！）") == "ＯＫ！"
    # Kept, as half-width digits: the engine reads ０ as a symbol, not a digit.
    assert normalize_japanese_for_tts("（１２３！）") == "123！"
    assert normalize_japanese_for_tts("（〇）") == "〇"


def test_furigana_preserves_kanji_on_stage_cues_and_long_compounds():
    """Inline furigana must not replace preceding kanji with bracketed stage cues or partial readings."""
    for laugh in ("ふふっ", "ふふふ", "うふふ", "ははは", "くすっ"):
        assert normalize_japanese_for_tts(f"先生（{laugh}）、今日もよろしくね。") == "先生、今日もよろしくね。"
    assert normalize_japanese_for_tts("これは秘密（ウインク）だよ！") == "これは秘密だよ！"
    assert normalize_japanese_for_tts("生徒会長白雪（しらゆき）です。") == "生徒会長白雪です。"
    assert normalize_japanese_for_tts("乃愛（のあ）だよ") == "のあだよ"


def test_longer_bracket_laugh_keeps_the_word_before_it():
    from galgame2voice.services.chat_pipelines.tts_pipeline import TtsStreamPipeline

    for laugh in ("うふふっ", "わははっ", "くすっと", "ははっ", "フフフ", "うふふっ…"):
        assert normalize_japanese_for_tts(f"先生（{laugh}）、今日もよろしくね。") == "先生、今日もよろしくね。"
    assert normalize_japanese_for_tts("（フフフ）どうしたの？") == "どうしたの？"
    assert normalize_japanese_for_tts("母（はは）は優しい") == "ははは優しい"
    assert not TtsStreamPipeline.is_vocal_sentence("（うふふっ）")


def test_halfwidth_katakana_line_is_voiced_as_fullwidth_kana():
    """A line written in half-width katakana (ｱﾘｶﾞﾄｳ) must be spoken, not dropped as silent."""
    from galgame2voice.services.chat_pipelines.tts_pipeline import TtsStreamPipeline
    from galgame2voice.utils.japanese_phonetics import has_vocal_text

    assert has_vocal_text("ｱﾘｶﾞﾄｳ！")
    assert TtsStreamPipeline.is_vocal_sentence("ﾎﾝﾄﾆ？")
    # Voiced marks join their kana, so the engine gets the normal spelling.
    assert normalize_japanese_for_tts("ｱﾘｶﾞﾄｳ、ﾊﾟﾊﾟ！") == "アリガトウ、パパ！"
    # Other half-width forms (ASCII, full-width digits) are left as they were.
    assert normalize_japanese_for_tts("ｶﾞﾝﾊﾞﾚ 123") == "ガンバレ 123"


def test_halfwidth_prolonged_mark_and_stage_cues_are_not_voiced():
    """Half-width prolonged marks, kaomoji, and half-width stage cues must stay silent."""
    from galgame2voice.services.chat_pipelines.tts_pipeline import TtsStreamPipeline
    from galgame2voice.utils.japanese_phonetics import (
        has_vocal_text,
        is_spoken_dialogue_inside_brackets,
    )

    assert not has_vocal_text("ｰｰｰ")
    assert not is_spoken_dialogue_inside_brackets("´ｰ｀")
    assert not TtsStreamPipeline.is_vocal_sentence("ｰｰｰ")
    assert not TtsStreamPipeline.is_vocal_sentence("(´ｰ｀)")
    assert clean_japanese_parentheses("（ﾄﾞｷﾄﾞｷ）") == ""
    assert not TtsStreamPipeline.is_vocal_sentence("（ﾄﾞｷﾄﾞｷ）")
    assert not TtsStreamPipeline.is_vocal_sentence("｡www")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("よろしくね(・∀・)ノ", "よろしくね"),
        ("おはようヽ(✿ﾟ▽ﾟ)ノ", "おはよう"),
        ("ありがと(*ﾉωﾉ)", "ありがと"),
        ("了解(｀・ω・´)ゞ", "了解"),
        ("やったーヾ(≧▽≦*)o", "やったー"),
        ("わーい＼(^o^)／", "わーい"),
        ("(・∀・)ノートを見て", "ノートを見て"),
        ("Σ(ﾟДﾟ)えっ", "えっ"),
        ("∑(ﾟДﾟ)", ""),
        ("えっ(゜ロ゜)", "えっ"),
        ("Σ(゜ロ゜;)マジで", "マジで"),
        ("(ロボ)が来た", "ロボが来た"),
        ("おやすみ(っ´ω`c)", "おやすみ"),
        ("(あっ)そうだ", "あっそうだ"),
        ("ありがとう！( ´∀｀ )b", "ありがとう！"),
        ("OK！d(^_^o)", "OK！"),
        ("えへ(*´艸`*)", "えへ"),
        ("m(_ _)m ごめんね", "ごめんね"),
        ("ごめんなさいm(_ _;)m", "ごめんなさい"),
        ("3m(メートル)", "3mメートル"),
        ("and(^_^)", "and"),
        ("(・∀・)bike", "bike"),
    ],
)
def test_kaomoji_arms_are_not_read_aloud(text, expected):
    # ノ / ゞ / ヾ around a kaomoji are its arms, not words for the engine to read.
    assert normalize_japanese_for_tts(text) == expected


@pytest.mark.parametrize("text,spoken", [
    ("乃愛《のあ》だよ", "のあだよ"), ("｜乃愛《のあ》", "のあ"), ("|乃愛《のあ》だよ", "のあだよ"),
    ("本気《マジ》で？", "マジで？"), ("生徒会長｜白雪《しらゆき》さん", "生徒会長しらゆきさん"), ("「今日《きょう》は」", "きょうは"),
])
def test_web_novel_ruby_is_read_once(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text,spoken", [
    ("王小明（ワン・シャオミン）さん", "ワン、シャオミンさん"),
    ("王小明(ワン・シャオミン)さん", "ワン、シャオミンさん"),
    ("王小明《ワン・シャオミン》さん", "ワン、シャオミンさん"),
    ("｜王小明《ワン・シャオミン》さん", "ワン、シャオミンさん"),
    ("白雪乃愛（しらゆき・のあ）", "しらゆき、のあ"),
])
def test_a_full_name_reading_with_a_middle_dot_replaces_the_kanji(text, spoken):
    # A Chinese player name is read in katakana with ・ between surname and given name;
    # the kanji must not be read as well.
    assert normalize_japanese_for_tts(text) == spoken


def test_ruby_shorter_than_its_kanji_run_keeps_the_kanji():
    # Without ｜ the base is the whole kanji run, so a short reading only drops the ruby.
    assert normalize_japanese_for_tts("生徒会長白雪《しらゆき》") == "生徒会長白雪"


@pytest.mark.parametrize("text,spoken", [
    ("待って（まって）", "まって"), ("行こう（いこう）", "いこう"), ("好き（すき）……だよ", "すき……だよ"), ("可愛い（かわいい）ね", "かわいいね"),
])
def test_furigana_over_a_word_with_okurigana_is_read_once(text, spoken):
    assert normalize_japanese_furigana(text) == spoken


@pytest.mark.parametrize("text", ["大好き（すき）", "私は待って（ずっと）いた"])
def test_a_bracket_that_does_not_cover_the_okurigana_is_left_alone(text):
    assert normalize_japanese_furigana(text) == text


@pytest.mark.parametrize("text,spoken", [
    ("ねぇ〜♪", "ねぇー"), ("うん♡", "うん"), ("★大好き★", "大好き"), ("ありがとう///", "ありがとう"),
    ("えへへ😊", "えへへ"), ("ハート❤️", "ハート"), ("えっと///その", "えっと、その"), ("大好き♪ずっと一緒だよ", "大好き、ずっと一緒だよ"),
    ("ごめんね🙇‍♀️許して", "ごめんね、許して"), ("❤️‍🔥", ""),
    ("お兄♡", "おにい"), ("お兄♡大好き", "おにい、大好き"),
    ("やったねwww😊", "やったね"), ("おはよ…zzz💤", "おはよ…"), ("www😊", ""), ("zzz💤", ""),
    ("大好き ♪ ♡ ずっと", "大好き 、 ずっと"), ("大好き ♪ !", "大好き !"),
    ("ねぇ〜♪ずっと一緒だよ", "ねぇー、ずっと一緒だよ"), ("えー///恥ずかしい", "えー、恥ずかしい"),
])
def test_symbols_with_no_reading_are_not_sent_to_the_voice(text, spoken):
    out = normalize_japanese_for_tts(text)
    assert out == spoken
    assert normalize_japanese_for_tts(out) == out


def test_laugh_or_sleep_mark_with_emoji_is_not_vocal():
    from galgame2voice.services.chat_pipelines.tts_pipeline import TtsStreamPipeline

    assert not TtsStreamPipeline.is_vocal_sentence("www😊")
    assert not TtsStreamPipeline.is_vocal_sentence("zzz💤")


@pytest.mark.parametrize("text,spoken", [("1/2", "1/2"), ("天使☆騒々", "てんしさわぎ"), ("さあ、行こう！", "さあ、行こう！")])
def test_text_without_decoration_is_unchanged(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


def test_a_heart_mark_or_gesture_sound_in_brackets_is_not_voiced():
    assert normalize_japanese_for_tts("お兄ちゃん（はぁと）") == "お兄ちゃん"
    # The quote marks are not voiced either.
    assert normalize_japanese_for_tts("「（ぷいっ）知らない！」") == "知らない！"
    assert normalize_japanese_for_tts("（ジーッ）……何？") == "……何？"
    assert normalize_japanese_for_tts("（もじもじ）あの、ね") == "あの、ね"
    # A sound inside a longer spoken bracket is still read.
    assert normalize_japanese_for_tts("（ぎゅっとしてほしいな）") == "ぎゅっとしてほしいな"
    assert normalize_japanese_for_tts("（ハートの形だね）") == "ハートの形だね"


@pytest.mark.parametrize("text,spoken", [
    ("（ニコッ）おはよう", "おはよう"), ("（にこにこ）", ""), ("（ニヤリ）まあね", "まあね"), ("（キョロキョロ）", ""),
    ("（ぽかーん）", ""), ("（しょぼん）", ""),
])
def test_a_bracketed_smile_or_glance_sound_is_not_voiced(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text,spoken", [
    ("（なでなで）いい子", "いい子"), ("（こくり）うん", "うん"), ("（うとうと）", ""), ("（キリッ）任せて", "任せて"),
    ("（しゅん）ごめん", "ごめん"), ("…(ぼそっ)", "…"), ("（ジトー）", ""), ("（チラッ）どうかな", "どうかな"),
    ("（しょんぼり）", ""), ("（くるっ）じゃあね", "じゃあね"), ("（ぽんぽん）大丈夫", "大丈夫"), ("（ビクッ）な、何？", "な、何？"),
])
def test_a_bracketed_word_for_a_gesture_is_not_voiced(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text", ["（ちゅっ）", "（てへっ）", "なでなでして"])
def test_a_sound_the_character_makes_is_still_voiced(text):
    assert normalize_japanese_for_tts(text) == text.strip("（）")


@pytest.mark.parametrize("text,spoken", [
    ("（頬を赤らめて）ありがとう", "ありがとう"), ("（小さく笑って）うん", "うん"),
    ("（そっと手を握る）大丈夫", "大丈夫"), ("（耳元で囁く）好き", "好き"),
    ("（頭を撫でる）よしよし", "よしよし"), ("（恥ずかしそうに目を伏せて）", ""),
    ("（ぎゅっと抱きしめる）", ""), ("（少し照れて）", ""),
])
def test_a_bracketed_stage_direction_is_not_voiced(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text", [
    "（待って）", "（行かないで）", "（少しだけでいいから、そばにいて）", "（頭が痛い）", "（優しくしてね）",
    "（頭を撫でてくれる？）",
])
def test_a_bracketed_line_that_is_speech_is_still_voiced(text):
    assert normalize_japanese_for_tts(text) == text[1:-1]


@pytest.mark.parametrize("text,spoken", [
    ("ふふっ（照）", "ふふっ"), ("えっ（焦）", "えっ"), ("うぅ（恥）", "うぅ"),
    ("（驚）本当？", "本当？"), ("ありがとう（嬉）", "ありがとう"), ("そっか（悲…）", "そっか"),
])
def test_a_one_kanji_mood_mark_in_brackets_is_not_voiced(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text,spoken", [
    ("見て（うなずいて）言った", "見て言った"),
    ("好き（ためいき）", "好き"),
])
def test_stage_cue_after_okurigana_keeps_preceding_word(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text,spoken", [
    ("まあね（ドヤ）", "まあね"), ("（真顔）本当に？", "本当に？"), ("えへ（てへぺろ）", "えへ"),
    ("（ドヤ顔）どう？", "どう？"), ("うん（困り顔）", "うん"), ("（涙目）ひどい……", "ひどい……"),
    ("（遠い目）そうだね", "そうだね"), ("（ふくれっ面）もう", "もう"), ("（得意げ）でしょ？", "でしょ？"),
    ("（棒読み）すごいすごい", "すごいすごい"),
])
def test_a_bracketed_look_or_tone_is_not_voiced(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text", [
    "（駄目）", "（三回目）", "（あなたの顔、見たい）", "（逃げて）", "（誰の顔？）", "（赤い目！）",
])
def test_a_spoken_bracket_ending_in_face_or_eye_is_still_voiced(text):
    assert normalize_japanese_for_tts(text) == text[1:-1]


@pytest.mark.parametrize("text,spoken", [
    ("（ぼそっと）ばか", "ばか"), ("（ボソッと）ばか", "ばか"), ("（ぽつりと）寂しいな", "寂しいな"),
    ("（ぽつり）寂しいな", "寂しいな"), ("（そっと）好き", "好き"), ("（にっこり）おはよう", "おはよう"),
    ("（ニヤリ）へえ", "へえ"), ("（こっそり）内緒だよ", "内緒だよ"), ("（ほっと）よかった", "よかった"),
])
def test_a_bracket_that_is_only_a_manner_word_is_not_voiced(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text,spoken", [
    ("（モノローグ）", ""), ("（回想）", ""), ("（内心）好き", "好き"), ("（心の中で）好き", "好き"),
    ("（翌朝）おはよう", "おはよう"), ("（数分後）お待たせ", "お待たせ"), ("（電話越しに）もしもし", "もしもし"),
])
def test_a_bracketed_scene_or_voice_label_is_not_voiced(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text,spoken", [
    ("（からかうように）へえ", "へえ"), ("（呆れたように）はぁ", "はぁ"), ("（いたずらっぽく）ふふ", "ふふ"),
    ("（真剣な表情で）聞いて", "聞いて"), ("（ふと思い出したように）あ", "あ"),
])
def test_a_bracketed_manner_phrase_is_not_voiced(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text", ["（会えますように）", "（忘れないように）", "（いつものように）", "（どんな顔で会えばいいの）"])
def test_a_spoken_wish_or_question_in_brackets_is_still_voiced(text):
    assert normalize_japanese_for_tts(text) == text[1:-1]


@pytest.mark.parametrize("text", ["（ちょっと）", "（きっと）", "（ずっと）", "（やっと）", "（もっと）", "（はっ）"])
def test_a_spoken_adverb_or_gasp_in_brackets_is_still_voiced(text):
    assert normalize_japanese_for_tts(text) == text[1:-1]


@pytest.mark.parametrize("text,spoken", [
    ("乃愛（のあ）", "のあ"), ("（はい）", "はい"), ("（嫌だ）", "嫌だ"),
])
def test_a_bracket_with_more_than_one_kanji_still_follows_the_usual_rules(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text,spoken", [
    ("（くすっと笑う）ふふ", "ふふ"), ("（にこっと笑って）うん", "うん"), ("（小さく微笑みながら）またね", "またね"),
])
def test_a_short_smiling_direction_in_brackets_is_not_voiced(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text,spoken", [
    ("（そんなに笑う？）", "そんなに笑う？"), ("（ふふ、笑っちゃう）", "ふふ、笑っちゃう"),
])
def test_a_spoken_laugh_line_in_brackets_is_still_voiced(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text,spoken", [
    ("（轻轻地笑了）ふふ", "ふふ"), ("（慢慢地伸出手）はい", "はい"), ("（小声地说）好き", "好き"), ("（悄悄地）", ""),
])
def test_a_chinese_manner_direction_in_a_japanese_line_is_not_voiced(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text", ["（意地悪）", "（地図）", "（人々）"])
def test_a_japanese_word_with_di_in_brackets_is_still_voiced(text):
    assert normalize_japanese_for_tts(text) == text[1:-1]


@pytest.mark.parametrize("text,spoken", [
    ("（そっぽを向く）ふん", "ふん"), ("（抱きしめる）大好き", "大好き"), ("（ドアを開ける）ただいま", "ただいま"),
    ("（涙を拭う）ありがとう", "ありがとう"), ("（身を乗り出す）本当？", "本当？"),
])
def test_an_action_on_a_thing_in_brackets_is_not_voiced(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text", ["（抱きしめたい…）", "（ドアの向こうに誰かいる？）", "（窓、開けておいてね）", "（体が熱い）"])
def test_a_thought_about_a_thing_in_brackets_is_still_voiced(text):
    assert normalize_japanese_for_tts(text) == text[1:-1]


@pytest.mark.parametrize("text,spoken", [
    ("（くるっと回って）じゃあね", "じゃあね"), ("（ぷくっと頬を膨らませて）", ""), ("（ちらっとこちらを見て）", ""),
    ("（ぺこりと頭を下げて）", ""), ("（ぽんと肩を叩いて）", ""), ("（すっと立ち上がる）", ""),
    ("（上目遣いで）だめ？", "だめ？"), ("（立ち止まって）", ""), ("（駆け寄って）先輩！", "先輩！"),
])
def test_a_mimetic_direction_in_brackets_is_not_voiced(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text", ["（ちょっと待って）", "（じっとしてて）", "（もっと撫でて）"])
def test_a_spoken_request_with_a_mimetic_word_is_still_voiced(text):
    assert normalize_japanese_for_tts(text) == text.strip("（）")


@pytest.mark.parametrize("text,spoken", [
    ("こんにちは（你好）", "こんにちは"), ("ありがとう（中文：谢谢你）", "ありがとう"), ("（这是秘密）内緒だよ", "内緒だよ"),
    ("おはよ（她揉了揉眼睛）", "おはよ"), ("（他看向窗外）綺麗だね", "綺麗だね"), ("（轻轻闭上眼）おやすみ", "おやすみ"),
])
def test_a_chinese_gloss_in_a_japanese_line_is_not_voiced(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text", ["（秘密）", "（大丈夫）", "（没頭）"])
def test_a_kanji_word_in_brackets_is_still_voiced(text):
    assert normalize_japanese_for_tts(text) == text[1:-1]


@pytest.mark.parametrize("text,spoken", [
    ("（誰？）", "誰？"),
    ("（嘘！）", "嘘！"),
    ("*私*が行くよ", "私が行くよ"),
    ("*嘘*でしょ！？", "嘘でしょ！？"),
])
def test_punctuated_or_emphasized_single_kanji_stays_voiced(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text,spoken", [
    ("（ゆっくり！）", "ゆっくり！"),
    ("コーヒー（ホット）", "コーヒーホット"),
    ("秘薬（くすり）を飲んで", "くすりを飲んで"),
    ("*ゆっくり*休んでね", "ゆっくり休んでね"),
])
def test_manner_word_preserves_punctuated_speech_loanwords_furigana_and_emphasis(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text,spoken", [
    ("（乃爱？）", "のあ？"),
    ("*乃爱*、おはよう", "のあ、おはよう"),
])
def test_simplified_galgame_name_in_brackets_or_asterisks_stays_voiced(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text,spoken", [
    ("瞼（まぶた）が重い", "まぶたが重い"),
    ("*優しく*してね", "優しくしてね"),
    ("*小さく*見えるよ", "小さく見えるよ"),
])
def test_direction_prefix_without_following_verb_stays_voiced(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text,spoken", [
    ("（電話越しに？）", "電話越しに？"),
    ("（えっ、翌朝？）", "えっ、翌朝？"),
    ("*翌日*また会おうね", "翌日また会おうね"),
    ("*内心*すごく嬉しいよ", "内心すごく嬉しいよ"),
])
def test_punctuated_or_emphasized_scene_label_words_stay_voiced(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text,spoken", [
    ("（意味深？）", "意味深？"),
    ("（棒読み！）", "棒読み！"),
    ("*棒読み*だよ！", "棒読みだよ！"),
    ("*寝顔*が可愛い", "寝顔が可愛い"),
])
def test_punctuated_or_emphasized_look_cues_stay_voiced(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text,spoken", [
    ("私と（ずっと）いてね", "私とずっといてね"),
    ("本当は（じつは）嬉しかった", "本当はじつは嬉しかった"),
    ("先生に（ほんとに）感謝してる", "先生にほんとに感謝してる"),
    ("今日も（いつも）ありがとう", "今日もいつもありがとう"),
    ("今日から（これから）よろしくね", "今日からこれからよろしくね"),
    ("駅まで（ここまで）来てくれたの？", "駅までここまで来てくれたの？"),
])
def test_particle_after_kanji_is_not_treated_as_okurigana_furigana(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


def test_japanese_phonetics_modules_stay_compact_and_decoupled() -> None:
    import ast
    from pathlib import Path

    utils_dir = Path(__file__).resolve().parents[1] / "galgame2voice" / "utils"
    for name in ("japanese_phonetics.py", "stage_direction_emotion.py", "japanese_tts_readings.py"):
        path = utils_dir / name
        src = path.read_text(encoding="utf-8")
        assert len(src.splitlines()) < 800, f"{name} exceeds 800 LOC"
        tree = ast.parse(src, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(("galgame2voice.services", "galgame2voice.routers"))
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith(("galgame2voice.services", "galgame2voice.routers"))


@pytest.mark.parametrize("line, voiced", [
    ("今日は七海と一緒だね", "今日はナナミと一緒だね"),
    ("憧子、起きて", "トーコ、起きて"),
])
def test_names_the_front_end_takes_apart_in_hiragana_stay_one_word(line, voiced):
    # Next to other hiragana these were read きょうハななみと and to-u-ko.
    assert normalize_japanese_for_tts(line) == voiced
