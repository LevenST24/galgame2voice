"""Everyday words the engine's reader gets wrong. The expected sound of every line here was checked
with pyopenjtalk 0.4.1 and the user dictionary GPT-SoVITS ships."""

import pytest

from galgame2voice.utils.japanese_phonetics import normalize_japanese_for_tts


@pytest.mark.parametrize("line, voiced", [
    ("今日は何の日？", "今日はなんの日？"),
    ("それは何ですか", "それはなんですか"),
    ("君は何で笑ってるの", "君はなんで笑ってるの"),
    ("何でもない、気にしないで", "なんでもない、気にしないで"),
    ("今何て言った？", "今なんて言った？"),
    ("何とかなるって", "なんとかなるって"),
    ("何と何が欲しいの", "なにとなにが欲しいの"),
    ("何色が好き？", "なにいろが好き？"),
    ("何時までも一緒だよ", "いつまでも一緒だよ"),
    ("君の側にいるよ", "君のそばにいるよ"),
    ("側にいてほしい", "そばにいてほしい"),
    ("傍にいるからね", "そばにいるからね"),
    ("良いよ、行こう", "いいよ、行こう"),
    ("仲が良いね", "仲がいいね"),
    ("身体に気をつけて", "体に気をつけて"),
    ("貴女が好きです", "あなたが好きです"),
    ("他の人には内緒だよ", "ほかの人には内緒だよ"),
    ("角を曲がったところ", "かどを曲がったところ"),
    ("この間はありがとう", "このあいだはありがとう"),
    ("店が開いてるよ", "店があいてるよ"),
    ("嘘を吐いてごめん", "嘘をついてごめん"),
    ("お祖母ちゃん元気？", "おばあちゃん元気？"),
    ("今夜は帰さない", "今夜はかえさない"),
    ("額に手を当てる", "ひたいに手を当てる"),
    ("風邪薬を飲んで", "かぜぐすりを飲んで"),
    ("他にもあるよ", "ほかにもあるよ"),
    ("金を払う", "かねを払う"),
    ("火傷しないでね", "やけどしないでね"),
    ("一目で分かったよ", "ひと目で分かったよ"),
    ("この辺で休もう", "このへんで休もう"),
    ("雨が降りそう", "雨がふりそう"),
    ("絵を描いてあげる", "絵をかいてあげる"),
    ("布団に潜る", "布団にもぐる"),
    ("私の所為だ", "私のせいだ"),
    ("未だ寝ないの", "まだ寝ないの"),
    ("今日は暇だよ", "今日はひまだよ"),
    ("大分慣れてきた", "だいぶ慣れてきた"),
    ("辛かったね、もう大丈夫", "つらかったね、もう大丈夫"),
    ("辛い時は味方だよ", "つらい時は味方だよ"),
    ("このカレー、辛かったね", "このカレー、からかったね"),
    ("辛いものは苦手", "からいものは苦手"),
])
def test_everyday_words_are_read_as_people_say_them(line, voiced):
    once = normalize_japanese_for_tts(line)
    assert once == voiced
    assert normalize_japanese_for_tts(once) == once


@pytest.mark.parametrize("line", [
    "何かあったの？", "何を見てるの", "何時に起きたの", "何人いるの", "何時までやってるの",
    "右側に座って", "向こう側へ行こう", "傍から見ると", "良かったね", "良くないよ", "身体能力がすごい",
    "その他の人", "鬼の角", "息を吐いて", "百合子さん", "未だに忘れない", "休暇を取る", "お暇します",
    "大分県に行く", "大分で会おう", "何とぞよろしく", "恩恵を被る", "多額の金額を", "一目惚れだったの", "この辺りで休もう", "引き金を引く", "日本語上手だね",
    "その他にも", "右に曲がってから額縁を見る", "塩辛い", "今日は楽しかったね",
])
def test_words_that_are_already_right_or_open_are_left_alone(line):
    assert normalize_japanese_for_tts(line) == line


def test_a_line_spoken_in_chinese_is_left_alone():
    assert "身体" in normalize_japanese_for_tts("身体怎么样，你还好吗？")


def test_a_reading_the_model_gave_is_not_said_twice():
    assert normalize_japanese_for_tts("側（そば）にいて") == "そばにいて"


@pytest.mark.parametrize("line, voiced", [
    ("身長は160cmだよ", "身長は160センチだよ"),
    ("3kgも太った", "3キロも太った"),
    ("1.5km走ったよ", "1点5キロ走ったよ"),
    ("あと100mだよ", "あと100メートルだよ"),
    ("3km〜5kmくらい", "3キロから5キロくらい"),
    ("4Gが入らない", "4Gが入らない"),
    ("5mmの雨", "5ミリの雨"),
])
def test_units_after_a_number_are_said_in_japanese(line, voiced):
    assert normalize_japanese_for_tts(line) == voiced
