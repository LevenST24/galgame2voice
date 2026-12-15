"""Furigana, Galgame proper-name readings, and unspoken decoration helpers."""

from __future__ import annotations

import re

# ============================================================================
# Furigana & Proper Name Normalization
# ============================================================================

# A reading in kana. A full name may put ・ between its parts: 王小明（ワン・シャオミン）.
_INLINE_READING = r'[ぁ-んァ-ヶー]+(?:・[ぁ-んァ-ヶー]+)*'
# Pattern to extract explicit inline furigana: 漢字（ふりがな） or 漢字(ふりがな) -> ふりがな
# e.g., 乃愛（のあ） -> のあ, 李空（りく） -> りく
INLINE_FURIGANA_PATTERN = re.compile(
    r'([一-龥々]+)[（\(](' + _INLINE_READING + r')[）\)]'
)
# Furigana over a word with okurigana: 待って（まって）, 行こう（いこう）. The reading covers the
# kana after the kanji too, so it ends with them.
INLINE_OKURIGANA_FURIGANA_PATTERN = re.compile(r'([一-龥々]+)([ぁ-ん]{1,4})[（\(]([ぁ-ん]+)[）\)]')
# Particles that follow a kanji noun and must not be mistaken for okurigana before a parenthetical aside.
_OKURIGANA_PARTICLES = frozenset({
    "は", "が", "を", "と", "の", "で", "へ", "や", "に", "も",
    "から", "まで", "より", "だけ", "でも", "ほど", "など", "こそ", "さえ", "すら",
    "には", "では", "とは", "にも", "への",
})
# Web-novel ruby: 乃愛《のあ》, ｜本気《マジ》. A ｜ marks where the base starts; without it the
# base is the kanji run before 《.
INLINE_RUBY_PATTERN = re.compile(
    r'[|｜]([^|｜《》\s]{1,20})《(' + _INLINE_READING + r')》|([一-龥々]+)《(' + _INLINE_READING + r')》'
)

# Canonical Galgame character name & vocative phonetic mappings for Yuzusoft titles
# (Tenshi Souzou RE-BOOT!, RIDDLE JOKER, Senren * Banka, Cafe Stella, Sanoba Witch, etc.)
# Note: Longer multi-kanji names must precede shorter substrings to prevent partial collisions.
GALGAME_PHONETIC_REPLACEMENTS: list[tuple[re.Pattern, str]] = [
    # --- Tenshi Souzou RE-BOOT! (天使☆騒々 RE-BOOT!) ---
    # 白雪乃愛 (Shirayuki Noa) - MeCab erroneously maps 乃愛 to リノ (rino)!
    (re.compile(r'白雪乃[愛爱]'), 'しらゆきのあ'),
    (re.compile(r'乃[愛爱]'), 'のあ'),
    # 谷風天音 (Tanikaze Amane) - MeCab reads 天音 alone as テンオン (ten-on)!
    (re.compile(r'谷[風风]天音'), 'たにかぜあまね'),
    (re.compile(r'天音'), 'あまね'),
    # 谷風李空 (Tanikaze Riku) - MeCab reads 李空 as リイソラ (riisora)!
    (re.compile(r'谷[風风]李空'), 'たにかぜりく'),
    (re.compile(r'李空'), 'りく'),
    # 小雲雀来海 (Kohibari Kurumi) - MeCab reads 来海 as ライウミ (raiumi)!
    (re.compile(r'小[雲云]雀来海'), 'こひばりくるみ'),
    (re.compile(r'小[雲云]雀'), 'こひばり'),
    # Skip 〜来 + 海 compounds (将来海外, 本来海, 未来海岸, 以来海, etc.),
    # while keeping 来海 after unrelated kanji adverbs like 今日来海 / 最近来海 / 将来来海.
    (re.compile(r'(?<![将未以従古元旧爾渡伝舶到往再飛襲招由])(?<!(?<![一-龥々])[本生外在近])来海'), 'くるみ'),
    # 星河輝耶 (Hoshikawa Kaguya) - MeCab reads 輝耶 as テル (teru)!
    (re.compile(r'星河[輝辉]耶'), 'ほしかわかぐや'),
    (re.compile(r'星河'), 'ほしかわ'),
    (re.compile(r'[輝辉]耶'), 'かぐや'),
    # 高楯オリエ (Takadate Orie) - MeCab reads 高楯 as コーダテ
    (re.compile(r'高楯オリエ'), 'たかだておりえ'),
    (re.compile(r'高楯[欧歐]麗[葉叶]'), 'たかだておりえ'),
    (re.compile(r'高楯'), 'たかだて'),
    # 西園寺風莉 (Saionji Fuuri) - MeCab reads 風莉 as カゼリ (kazeri)
    (re.compile(r'西[園园]寺[風风]莉'), 'さいおんじふうり'),
    (re.compile(r'[風风]莉'), 'ふうり'),
    # 仮屋和奏 (Kariya Wakana) - MeCab reads 和奏 as ワソー (waso)
    (re.compile(r'[仮假]屋和奏'), 'かりやわかな'),
    (re.compile(r'[仮假]屋'), 'かりや'),
    (re.compile(r'和奏'), 'わかな'),

    # --- RIDDLE JOKER ---
    # 在原七海 (Arihara Nanami) - MeCab reads 七海 alone as ナナウミ (nanaumi), 在原 as アリワラ
    (re.compile(r'在原七海'), 'ありはらななみ'),
    (re.compile(r'在原[暁晓]'), 'ありはらさとる'),
    (re.compile(r'在原'), 'ありはら'),
    (re.compile(r'七海'), 'ななみ'),
    # 三司あやせ (Mitsukasa Ayase) - MeCab reads 三司 as サンツカサ (santsukasa)
    (re.compile(r'三司あやせ'), 'みつかさあやせ'),
    (re.compile(r'三司[綾绫][瀬濑]'), 'みつかさあやせ'),
    (re.compile(r'三司'), 'みつかさ'),
    # 式部茉優 (Shikibe Mayu)
    (re.compile(r'式部茉[優优]'), 'しきぶまゆ'),
    (re.compile(r'茉[優优]'), 'まゆ'),
    # 二条院羽月 (Nijoin Hazuki) - MeCab reads 羽月 as ハツキ (hatsuki unvoiced)
    (re.compile(r'二条院羽月'), 'にじょういんはづき'),
    (re.compile(r'二条院'), 'にじょういん'),
    (re.compile(r'羽月'), 'はづき'),
    # 戸隠憧子 (Togakushi Toko) - MeCab reads 憧子 as ショーコ (shoko)
    (re.compile(r'[戸户][隠隐]憧子'), 'とがくしとうこ'),
    (re.compile(r'[戸户][隠隐]'), 'とがくし'),
    (re.compile(r'憧子'), 'とうこ'),

    # --- Senren * Banka (千恋＊万花) ---
    # 朝武芳乃 (Tomotake Yoshino) - MeCab reads 朝武 as アサタケ
    (re.compile(r'朝武芳乃'), 'ともたけよしの'),
    (re.compile(r'朝武'), 'ともたけ'),
    # 常陸茉子 (Hitachi Mako)
    (re.compile(r'常[陸陆]茉子'), 'ひたちまこ'),
    (re.compile(r'常[陸陆]'), 'ひたち'),
    (re.compile(r'茉子'), 'まこ'),
    # 幼刀ムラサメ / 叢雨 (Murasame) - MeCab reads 叢雨 as クサムラウ (kusamurau)
    (re.compile(r'[叢丛]雨'), 'むらさめ'),
    # 鞍馬小春 (Kurama Koharu) - MeCab reads 鞍馬 as アンバ
    (re.compile(r'鞍[馬马]小春'), 'くらまこはる'),
    (re.compile(r'鞍[馬马]'), 'くらま'),

    # --- Cafe Stella and the Reaper's Butterflies (喫茶ステラと死神の蝶) ---
    # 明月栞那 (Mayuzuki Kanna) - MeCab reads 栞那 as シオリアノ (shoriano)
    (re.compile(r'明月栞那'), 'めいげつかんな'),
    (re.compile(r'栞那'), 'かんな'),
    # 四季夏目 (Shiki Natsume)
    (re.compile(r'四季夏目'), 'しきなつめ'),

    # --- Sanoba Witch (サノバウィッチ) ---
    # 綾地寧々 (Ayachi Nene) - MeCab reads 綾地 as アヤジ
    (re.compile(r'[綾绫]地[寧宁][々宁]'), 'あやちねね'),
    (re.compile(r'[綾绫]地'), 'あやち'),
    # 椎葉紬 (Shiiba Tsumugi)
    (re.compile(r'椎[葉叶]紬'), 'しいばつむぎ'),

    # --- DRACU-RIOT! ---
    # 矢来美羽 (Yarai Miu) - MeCab reads 美羽 as ミワ (miwa)!
    (re.compile(r'矢来美羽'), 'やらいみう'),
    (re.compile(r'矢来'), 'やらい'),
    (re.compile(r'(?<![ぁ-んァ-ヶー\w])美羽(?![ぁ-んァ-ヶー\w])'), 'みう'),
    # 布良梓 (Mera Azusa) - MeCab reads 布良 as フリョウ
    (re.compile(r'布良梓'), 'めらあずさ'),
    (re.compile(r'布良'), 'めら'),
    # 稲叢莉音 (Inamura Rion)
    (re.compile(r'稲[叢丛]莉音'), 'いなむらりおん'),
    (re.compile(r'稲[叢丛]'), 'いなむら'),
    (re.compile(r'莉音'), 'りおん'),
    # エリナ・オレゴヴナ・アヴェーン (Erina)
    (re.compile(r'エリナ・オレゴヴナ・アヴェーン'), 'えりな'),
    (re.compile(r'(?i)DRACU-RIOT!?'), 'どらくりおっと'),

    # --- Tenjin Ranman (天神乱漫) ---
    # 千歳佐奈 (Chitose Sana)
    (re.compile(r'千[歳岁]佐奈'), 'ちとせさな'),
    # 竜胆ルリ (Rindou Ruri)
    (re.compile(r'[竜龍]胆ルリ'), 'りんどうるり'),
    (re.compile(r'[竜龍]胆[瑠璃]'), 'りんどうるり'),
    (re.compile(r'[竜龍]胆'), 'りんどう'),

    # --- Series & World Names ---
    (re.compile(r'千恋[＊\*]?万花'), 'せんれんばんか'),
    (re.compile(r'天使[☆\*]?騒々'), 'てんしさわぎ'),
    (re.compile(r'天色アイルノーツ'), 'あまいろあいるのーつ'),
    (re.compile(r'サノバウィッチ'), 'さのばうぃっち'),
    (re.compile(r'喫茶ステラと死神の蝶'), 'きっさてらとしにがみのちょう'),

    # --- Visual Novel Kinship & Honorific Vocatives ---
    # お兄様 (Oniisama) - MeCab reads as オアニサマ (oanisama)!
    (re.compile(r'お兄(?:様|さま)'), 'おにいさま'),
    # お兄 (Onii standalone) - MeCab reads as オアニ (oani)!
    # Any お兄 (お兄の, お兄だって, お兄なんて, お兄へ…), but not お兄ちゃん/さん/ぃ (MeCab reads
    # them right), お兄様/さま (rule above) or the compounds お兄貴/お兄上.
    (
        re.compile(
            r'(?<![ぁ-んァ-ヶー\w])お兄(?!ちゃん|さん|様|さま|貴|上|ぃ)'
        ),
        'おにい'
    ),
    # お姉様 (Oneesama) - MeCab reads as オアネサマ (oanesama)!
    (re.compile(r'お姉(?:様|さま)'), 'おねえさま'),
    # お姉 (Onee standalone) - MeCab reads as オアネ (oane)!
    # Same exclusions as お兄.
    (
        re.compile(
            r'(?<![ぁ-んァ-ヶー\w])お姉(?!ちゃん|さん|様|さま|貴|上|ぇ)'
        ),
        'おねえ'
    ),
    # 義妹 (Gimai) / 義兄 (Gikei)
    (re.compile(r'[義义]妹'), 'ぎまい'),
    (re.compile(r'[義义]兄'), 'ぎけい'),
]


def normalize_japanese_furigana(text: str) -> str:
    """
    Substitutes inline furigana bracket patterns with the target kana pronunciation.
    e.g., "乃愛（のあ）" -> "のあ"
          "李空(りく)" -> "りく"
          "乃愛《のあ》" / "｜本気《マジ》" -> "のあ" / "マジ"
          "待って（まって）" -> "まって"
    Preserves preceding kanji when the bracket is not spoken dialogue
    (a stage cue or laugh such as 先生（ふふっ）, 先生（うふふっ）)
    or the reading is shorter than the preceding kanji run
    (e.g. 生徒会長白雪（しらゆき）).
    """
    if not text:
        return ""
    from .japanese_phonetics import is_spoken_dialogue_inside_brackets

    def _replace_furigana(match: re.Match) -> str:
        kanji = match.group(1)
        kana = match.group(2)
        if not is_spoken_dialogue_inside_brackets(kana):
            return kanji
        if len(kanji) <= len(kana):
            return kana
        return kanji

    def _replace_ruby(match: re.Match) -> str:
        # The base is read as its ruby, so keep only one of them: 乃愛《のあ》 is のあ, not のあのあ.
        if match.group(1) is not None:
            return match.group(2)
        kanji, kana = match.group(3), match.group(4)
        return kana if len(kanji) <= len(kana) else kanji

    def _replace_okurigana_furigana(match: re.Match) -> str:
        # 待って（まって） is まって, not 待ってまって. Anything else is left for the bracket cleaner.
        kanji, okurigana, reading = match.group(1), match.group(2), match.group(3)
        if okurigana in _OKURIGANA_PARTICLES or not is_spoken_dialogue_inside_brackets(reading):
            return match.group(0)
        if reading.endswith(okurigana) and len(kanji) <= len(reading) - len(okurigana):
            return reading
        return match.group(0)

    text = INLINE_RUBY_PATTERN.sub(_replace_ruby, text)
    text = INLINE_OKURIGANA_FURIGANA_PATTERN.sub(_replace_okurigana_furigana, text)
    return INLINE_FURIGANA_PATTERN.sub(_replace_furigana, text)


def normalize_galgame_names_and_readings(text: str) -> str:
    """
    Normalizes Galgame proper names and vocatives to their canonical phonetic kana readings.
    Prevents pyopenjtalk / MeCab IPADic from misreading names (e.g. 乃愛 -> rino, 天音 -> ten-on).
    """
    if not text:
        return ""
    result = text
    for pattern, replacement in GALGAME_PHONETIC_REPLACEMENTS:
        result = pattern.sub(replacement, result)
    return result


# Marks with no reading (♪, ☆, ♡, the blush mark ///, emoji) reach the engine as unknown
# tokens and can come out as a glitch. Between two words they become a short pause.
_UNSPOKEN_DECORATION_UNIT = (
    r'(?:/{2,}|[\u2600-\u27bf\U0001f300-\U0001faff]\ufe0f?'
    r'(?:\u200d[\u2600-\u27bf\U0001f300-\U0001faff]\ufe0f?)*|\ufe0f)'
)
_RE_UNSPOKEN_DECORATION = re.compile(
    rf'{_UNSPOKEN_DECORATION_UNIT}(?:[ \t]*{_UNSPOKEN_DECORATION_UNIT})*'
)
_WORD_TRAILING_MARKS = "ー々〜～"


def _drop_unspoken_decoration(text: str) -> str:
    from .japanese_phonetics import has_vocal_text
    def _replace(m: re.Match) -> str:
        before = text[:m.start()].rstrip()
        after = text[m.end():].lstrip()
        before_stem = before.rstrip(_WORD_TRAILING_MARKS)
        if before_stem and after and has_vocal_text(before_stem[-1]) and has_vocal_text(after[0]):
            return "、"
        return ""

    return _RE_UNSPOKEN_DECORATION.sub(_replace, text)


