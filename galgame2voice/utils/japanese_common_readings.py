"""Everyday words that the engine's Japanese front end (OpenJTalk) reads wrongly in spoken lines.

Its dictionary is made for written text: 何で comes out as なにで, 側にいて as がわにいて, 良いよ as よいよ.
Only words and contexts with one natural reading in speech are listed; anything open is left alone.
Every entry was checked against pyopenjtalk 0.4.1 with the user dictionary that GPT-SoVITS ships.
"""

from __future__ import annotations

import re

_KANJI = "一-龥々"
_ALONE = f"(?<![{_KANJI}])"
_END = f"(?![{_KANJI}])"

_HOT_FOOD = re.compile(r"カレー|ラーメン|キムチ|スープ|ソース|スパイス|わさび|唐辛子|麻婆|料理|味(?!方)|食べ(?!られ)|舌|甘口|辛口|激辛")
_HOT_WORD = "もの|物|カレー|ラーメン|料理|食べ|味|スープ|お菓子|やつ|の(?:が|は|も)?(?:好き|苦手|平気|得意|駄目|ダメ|大丈夫)"

_COMMON_READINGS: list[tuple[re.Pattern[str], str]] = [(re.compile(pattern), reading) for pattern, reading in (
    # 何だよ, 何ですか, 何で, 何の話, 何なの, 何て, 何とか. 何が, 何を, 何か stay なに.
    ("(?<![幾如誰])何(?=[だでのなて]|と(?!何|ぞ))", "なん"),
    ("何と何(?=[がをはに])", "なにとなに"),
    ("何色", "なにいろ"),
    ("何気に", "なにげに"),
    ("何時(?=までも|でも|も)", "いつ"),
    # Beside someone. 右側に, こっち側に, 向こう側に stay がわ.
    (r"(?:(?<=[のはもおと、。！？!?…\s「])|^)側(?=[にでをへ])", "そば"),
    (f"{_ALONE}傍(?=[にでをへ])", "そば"),
    (f"{_ALONE}良い", "いい"),
    (f"{_ALONE}好い", "いい"),
    (f"{_ALONE}身体{_END}", "体"),
    (f"{_ALONE}貴女{_END}", "あなた"),
    (f"{_ALONE}(?<!その)(?<!この)他の(?=人|子|女|男|誰|事|こと|物|もの|所|ところ|方法|日|話|お|み)", "ほかの"),
    ("(?<![^はがもをにでと、。！？!?…\\s「])他(?=は|も|にも|には|を)", "ほか"),
    (f"{_ALONE}(?<!引き)金(?=[をがはも])", "かね"),
    ("火傷", "やけど"),
    ("一目(?=で|見|会|逢)", "ひと目"),
    (f"(?<=この)辺(?!り){_END}", "へん"),
    ("(?<=[雨雪])(が|も)降り(?=そう)", r"\1ふり"),
    ("(?<=[絵画図]を)描(?=[いかきくけこ])", "か"),
    ("(?<=[海山]の)幸", "さち"),
    ("(?<=に)潜(?=[っらりるれろ])", "もぐ"),
    ("二人部屋", "ふたりべや"),
    ("(?<!の)表(?=に出)", "おもて"),
    ("明後日", "あさって"),
    ("二十歳", "はたち"),
    ("度々", "たびたび"),
    ("此処", "ここ"),
    ("其処", "そこ"),
    ("如何(?=して|し(?:た|よう))", "どう"),
    ("如何(?=です|でしょ)", "いかが"),
    ("従兄妹", "いとこ"),
    ("捻くれ", "ひねくれ"),
    ("角(?=を曲)", "かど"),
    (f"{_ALONE}人気(?=のない(?:道|場所|所|ところ|路地|公園|廊下|教室))", "ひとけ"),
    ("(?<=この)間(?=[はの、。！？!?…]|$)", "あいだ"),
    ("(?<=その)間に", "あいだに"),
    ("(?<=[店窓鍵穴蓋口])(が|は|も)開い(?=[てた])", r"\1あい"),
    ("(?<=ドア)(が|は|も)開い(?=[てた])", r"\1あい"),
    ("(?<![害失惑益恵響]を)被(?=[っるらりれろ])", "かぶ"),
    ("(?<=嘘)(を?)吐(?=[いかきくけこ])", r"\1つ"),
    (f"{_ALONE}百合{_END}", "ゆり"),
    ("蒲公英", "たんぽぽ"),
    (f"{_ALONE}帰さ(?=な|せ|ず)", "かえさ"),
    (r"(?:(?<=[のに、。\s「])|^)(?<!金の)額(?=を|に(?!入れ|飾))", "ひたい"),
    ("風邪薬", "かぜぐすり"),
    ("想い人", "おもいびと"),
    ("お祖母(?=ちゃん|さん|様|さま)", "おばあ"),
    ("お祖父(?=ちゃん|さん|様|さま)", "おじい"),
    ("お御籤", "おみくじ"),
    ("有り?難う", "ありがとう"),
    (f"{_ALONE}所為{_END}", "せい"),
    ("未だ(?![にか嘗曾])", "まだ"),
    (f"{_ALONE}居(?=りま[すし])", "お"),
    (f"{_ALONE}暇{_END}(?!を(?:頂|いただ|もら|出)|(?<=お暇)(?:し|致|いた))", "ひま"),
    ("大分(?![県市駅弁のへで出空]|に行|から)", "だいぶ"),
    # Empty stomachs and trains are すく; seats, time and holes are あく.
    ("(腹|おなか)([がもは、]?)空(?=[いかくきけ])", r"\1\2す"),
    ("(電車|バス|道|店内)([がもは]?)空(?=[いき])", r"\1\2す"),
    (r"(?:(?<=[、。！？!?…\s「])|^)他に", "ほかに"),
    (f"いい人(?![{_KANJI}])", "いいひと"),
    (f"あの方(?![{_KANJI}]|が(?:いい|良|よ|ずっと|もっと))", "あのかた"),
    (r"(?<=の)上(?=[、。！？!?…〜～\s」だねよか]|って|$)", "うえ"),
    ("綿飴", "わたあめ"),
    ("一本道", "いっぽんみち"),
    (f"宝物{_END}", "たからもの"),
    ("夜風", "よかぜ"),
    (f"{_ALONE}狡(?=[いくかさ])", "ずる"),
    ("(お茶|[酒水湯]|ジュース|コーヒー|珈琲|紅茶|ビール|ワイン)(を?)注(?=[いがぎぐげご])", r"\1\2つ"),
)]


def _read_tsurai_karai(match: re.Match[str]) -> str:
    # 辛い is からい about food and つらい about everything else. OpenJTalk picks by the ending:
    # 辛かった is always からかった.
    text = match.string
    hot = re.match(_HOT_WORD, text[match.end():]) or _HOT_FOOD.search(text)
    return ("から" if hot else "つら") + match.group(1)


_RE_TSURAI = re.compile(f"{_ALONE}辛(い|かっ|く|そう|さ|けれ)")


def read_common_words(text: str) -> str:
    """Writes the words OpenJTalk gets wrong in kana. A text without them comes back unchanged."""
    for pattern, reading in _COMMON_READINGS:
        text = pattern.sub(reading, text)
    return _RE_TSURAI.sub(_read_tsurai_karai, text)
