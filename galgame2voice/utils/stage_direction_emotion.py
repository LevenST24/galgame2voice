"""Pure stage-direction emotion tag and keyword negation helpers."""

from __future__ import annotations

import re

# ============================================================================
# Pure Emotion Tag & Keyword Negation Helpers (shared with emotion_classifier)
# ============================================================================

# A keyword right after a negator says the opposite: 不开心 / 别难过 / 一点也不高兴.
# Exclude 特别 ("especially") from 别, allow degree modifiers like 不是太 / 不是特别,
# and handle standalone 不是 / 并不是 without treating the question 是不是 as negation.
# Comforting lines tell the other person not to feel it: 不用难过 / 用不着生气 / 没什么好抱歉的,
# or not to say it: 别说对不起 / 不用说什么抱歉.
_RE_NEGATED_TAIL = re.compile(
    r"(?:(?:不|不要|不用|不必|不准|不许|用不着|犯不着|没必要|何必|没什么好|有什么好|没|没有|(?<!特)别再?|并不)"
    r"(?:太|很|那么|怎么|是很|是太|是特别|特别|再)?(?:说什么|说)?|(?<!是)并?不是)$"
)
# Japanese negates after the stem: 嬉しくない / 恥ずかしくない / 悲しまないで / 怒ってない,
# the tsundere 嬉しくなんかない / 嬉しくもない, and 泣くもんか ("I won't cry").
_JA_NEGATION_SUFFIXES = (
    "くない", "くなかった", "くなく", "くありません", "くなんか", "くなんて", "くもない",
    "しくない", "しくなかった", "しくなく", "しくありません", "しくなんか", "しくなんて", "しくもない",
    "まない", "らない", "わない", "ってない", "っていない", "もんか", "ものか",
)
# 笑 alone reads as happy, but 苦笑 / 冷笑 / 嘲笑 / 可笑 / 取笑 / 说笑 / 耻笑 / 开玩笑 do not, and 微笑 belongs to gentle.
# 怒 alone must not bypass negation on 愤怒 / 恼怒 (which are already listed in angry).
# 好开心 / 好棒 must not split 没什么好 / 有什么好 and bypass negation.
_NOT_BETSUNI = ("特", "格", "個", "区", "性", "差", "選", "判", "識", "分")
# A verb said with the prohibitive な tells the other person not to: 泣くな / 笑うなよ / 怒るなって.
# Only dictionary-form verbs take it, so 寂しいな / 嬉しいなあ stay as they are.
_JA_PROHIBITIVE_VERBS = {"泣く": "", "怒る": "", "怒": "る", "喜ぶ": "", "笑": "う"}
_RE_JA_PROHIBITIVE = re.compile(r"^な(?:よ|って|っ?(?:$|[、。！!？?…〜~ 　」』）)\n]))")
_KEYWORD_EXCLUDED_PREFIXES: dict[str, tuple[str, ...]] = {
    "笑": ("苦", "冷", "嘲", "讥", "干", "假", "奸", "坏", "微", "可", "取", "说", "耻", "见", "玩"),
    "怒": ("愤", "恼"),
    # 一个人 is "alone"; 每一个人 / 第一个人 / 另一个人 / 同一个人 are not.
    "一个人": ("每", "第", "另", "同", "哪", "任何"),
    # 甘辛い is a sweet and salty taste.
    "辛い": ("甘",),
    # 別に is a cold "whatever", but 特別に / 格別に / 個別に just say "specially" or "separately".
    "別に": _NOT_BETSUNI,
    "別にあんた": _NOT_BETSUNI,
    # ふふん is a smug "heh", not a cold huff.
    "ふん": ("ふ",),
    "好开心": ("没什么", "有什么"),
    "好棒": ("没什么", "有什么"),
}
# Words that read wrong when something follows: 哼哼~ / 哼着歌 / ふんふん♪ hum, not huff.
_KEYWORD_EXCLUDED_SUFFIXES: dict[str, tuple[str, ...]] = {
    "哼": ("哼", "着", "歌", "唱", "了一首"),
    # 辛いもの / 辛いカレー is spicy food, not a hard time.
    "辛い": ("もの", "物", "料理", "食べ物", "カレー", "ラーメン", "味", "ソース"),
    # 笑わせないで / 笑わせるな scoffs: "don't make me laugh"; 笑えない is "not funny",
    # 笑い事じゃない "no laughing matter" and 笑われる "be laughed at".
    "笑": ("わせないで", "わせるな", "えない", "えなかった", "えません", "い事", "いごと", "われ"),
    # ばかり means "only" or "just now" (来たばかり), ばかばかしい "absurd" and ばかにする
    # "make fun of"; 怒涛 is a surge.
    "ばか": ("り", "しい", "ばかしい", "にし", "にする", "にされ"),
    # 怒られた is "I got scolded", not anger.
    "怒": ("涛", "られ"),
    # 大丈夫じゃない is "not okay"; 最高気温 / 最高裁 are just "highest".
    "大丈夫": ("じゃない", "じゃなかった", "ではない", "ではなかった"),
    "最高": ("気温", "裁", "値", "速"),
    # 勘違いしないでよね is the tsundere line; 勘違いしてた / 私の勘違いでした admit a mistake.
    "勘違い": ("してた", "していた", "してました", "してしまった", "しちゃった", "しちゃって", "だった", "でした", "かも"),
    # 何より is "above all"; ふんわり is "fluffy" and ふんばる "hang on".
    "何よ": ("り",),
    "ふん": ("ふん", "ふー", "♪", "わり", "ばる", "ばっ", "ばれ"),
    "ふふ": ("ん",),
    # やったことある / やったら: the verb "did", not the cheer.
    "やった": ("こと", "ら"),
}
# 讨厌 is a shy 撒娇 only said on its own (讨厌啦~ / 讨厌，别看我 / 讨厌死了);
# 我最讨厌虫子了 dislikes something and is not shy.
# やった is a cheer only when it opens a clause (やった！ / よし、やった); 宿題やった？ / もうやったよ
# use the verb "did".
_CLAUSE_START_KEYWORDS: dict[str, str] = {
    "やった": "、。！？!?…~〜「『（( \n　,，ー♪",
}
_STANDALONE_KEYWORDS: dict[str, str] = {
    "讨厌": "啦啊呀嘛呢哦喔~～，,。！!？?…、 \n死",
}
# (not happy) / (unhappy) / (no longer sad) in an English tag.
_RE_EN_TAG_NEGATION = re.compile(r"(?:\bnot|n't|\bno longer|\bnever|\bun)\s*$")


def compile_ascii_emotion_pattern(keyword: str) -> re.Pattern[str]:
    """Compile an English word-boundary pattern allowing regular inflections."""
    return re.compile(rf"(?<![a-z]){re.escape(keyword)}(?:[bg]?ing|[bg]?ed|ly|ness|s|es)?(?![a-z])")


_ASCII_STAGE_CUE_PATTERNS: dict[str, re.Pattern[str]] = {}


def _get_ascii_stage_cue_patterns(stage_cue_emotion_map: dict[str, str]) -> dict[str, re.Pattern[str]]:
    if not _ASCII_STAGE_CUE_PATTERNS:
        for k in stage_cue_emotion_map:
            if k.isascii():
                _ASCII_STAGE_CUE_PATTERNS[k] = compile_ascii_emotion_pattern(k)
    return _ASCII_STAGE_CUE_PATTERNS


def has_affirmed_keyword(text: str, keyword: str) -> bool:
    """True when keyword occurs at least once without a negator or a prefix that flips it."""
    excluded = _KEYWORD_EXCLUDED_PREFIXES.get(keyword, ())
    excluded_after = _KEYWORD_EXCLUDED_SUFFIXES.get(keyword, ())
    standalone_after = _STANDALONE_KEYWORDS.get(keyword)
    clause_start_before = _CLAUSE_START_KEYWORDS.get(keyword)
    start = text.find(keyword)
    while start != -1:
        before = text[max(0, start - 11):start]
        after = text[start + len(keyword):]
        negated = bool(_RE_NEGATED_TAIL.search(before)) or after.startswith(_JA_NEGATION_SUFFIXES)
        stem_end = _JA_PROHIBITIVE_VERBS.get(keyword)
        if stem_end is not None and after.startswith(stem_end) and _RE_JA_PROHIBITIVE.match(after[len(stem_end):]):
            negated = True
        flipped = (excluded and before.endswith(excluded)) or (excluded_after and after.startswith(excluded_after))
        # A repeated keyword (哼哼) is flipped by its own next copy, and also not affirmed by it.
        if keyword in excluded_after and before.endswith(keyword):
            flipped = True
        if standalone_after is not None and after and after[0] not in standalone_after:
            flipped = True
        if clause_start_before is not None and before and before[-1] not in clause_start_before:
            flipped = True
        if not negated and not flipped:
            return True
        start = text.find(keyword, start + 1)
    return False


def is_negated_tag(
    candidate: str,
    keyword: str,
    *,
    ascii_pattern: re.Pattern[str] | None = None,
) -> bool:
    """True when every mention of keyword in a tag is negated: （不开心） （一点也不害羞） (not happy)."""
    if not keyword.isascii():
        return not has_affirmed_keyword(candidate, keyword)
    pattern: re.Pattern[str] | None
    if ascii_pattern is not None:
        pattern = ascii_pattern
    else:
        from .japanese_phonetics import STAGE_CUE_EMOTION_MAP
        pattern = _get_ascii_stage_cue_patterns(STAGE_CUE_EMOTION_MAP).get(keyword)
    if pattern is not None:
        return all(_RE_EN_TAG_NEGATION.search(candidate[:m.start()]) for m in pattern.finditer(candidate))
    start = candidate.find(keyword)
    while start != -1:
        if not _RE_EN_TAG_NEGATION.search(candidate[:start]):
            return False
        start = candidate.find(keyword, start + 1)
    return True


def infer_stage_cue_emotion(
    text: str,
    bracket_cues_re: re.Pattern[str],
    strip_edges_re: re.Pattern[str],
    punct_ellipsis_strip_re: re.Pattern[str],
) -> str | None:
    """Infers character emotion from bracketed or asterisked stage cues."""
    from .japanese_phonetics import STAGE_CUE_EMOTION_MAP

    for match in bracket_cues_re.finditer(text):
        raw_cue = match.group(1) if match.group(1) is not None else match.group(3)
        cue = strip_edges_re.sub("", raw_cue.strip()).strip()
        cue_bare = punct_ellipsis_strip_re.sub("", cue).strip()
        if cue_bare in STAGE_CUE_EMOTION_MAP:
            return STAGE_CUE_EMOTION_MAP[cue_bare]
        cue_lower = cue.lower()
        for k, v in STAGE_CUE_EMOTION_MAP.items():
            if k in cue_bare:
                tag = cue_lower if k in cue_lower else cue_bare.lower()
                if not is_negated_tag(tag, k):
                    return v
    return None
