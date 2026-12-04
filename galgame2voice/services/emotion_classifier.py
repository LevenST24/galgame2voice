"""
Emotion Taxonomy & Deterministic Classifier for galgame2voice.
Decoupled from chat orchestration for clean architecture, high maintainability,
and isolated testing.
"""

import re

from galgame2voice.utils.japanese_phonetics import STAGE_CUE_EMOTION_MAP

# Archetype keyword lexicon mapping
# 注意：逐句情绪现在会驱动立绘差分切换（见 stream_coordinator 的 audio_chunk），
# 所以这里补了一批该角色高频说法；缺失只会退到 gentle，不会误报。
EMOTION_KEYWORDS: dict[str, list[str]] = {
    "tsundere": ["傲娇", "才不是", "才没有", "べ、別に", "勘違い", "ツン", "哼", "才不会", "別にあんた", "不要误会", "谁要你管",
                 "真是的", "别误会", "只是顺路", "顺路而已", "不是特意", "才不是特意", "特意等", "拿你没办法", "真拿你", "何よ", "しょうがない"],
    "shy": ["害羞", "脸红", "照れ", "恥ずか", "///", "……///", "笨蛋", "讨厌", "えっと", "ばか",
            "那、那个", "别看我", "言わないで", "見ないで", "ずるい", "心臓に悪い"],
    "happy": ["开心", "高兴", "嬉し", "わーい", "やった", "笑", "喜ぶ", "大好き", "太好了", "ありがとう", "耶", "哈哈", "好棒",
              "うれしい", "最高", "好开心", "嘿嘿"],
    "cool": ["冷笑", "冷淡", "高冷", "无聊", "くだらない", "別に", "静かに", "冷静", "ふん", "无所谓", "随你便", "关我什么事", "随便你"],
    "sad": ["不开心", "不高兴", "难过", "伤心", "悲し", "泣く", "寂しい", "抱歉", "ごめん", "辛い", "对不起", "呜呜", "痛い", "舍不得", "一个人"],
    "angry": ["生气", "愤怒", "气愤", "怒り", "怒る", "怒", "恼怒", "烦人", "讨厌死了", "吵死了", "うるさい", "ふざけるな", "怒りますよ"],
    "gentle": ["温柔", "ふふ", "大丈夫", "よしよし", "微笑", "慢点", "摸摸头", "乖", "優しい", "好的", "没关系", "请放心"],
}

VALID_EMOTIONS = {"gentle", "shy", "happy", "tsundere", "cool", "sad", "angry"}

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

# Besides the seven names, the labels models often write on a line instead
# (excited, embarrassed, 担心), so the line keeps its feeling rather than falling back.
EMOTION_NAME_MAP: dict[str, str] = {
    # Tsundere
    "傲娇": "tsundere",
    "ツンデレ": "tsundere",
    "ツン": "tsundere",
    "娇蛮": "tsundere",
    "不服": "tsundere",
    "吃醋": "tsundere",
    "jealous": "tsundere",
    "smug": "tsundere",
    "pouty": "tsundere",
    "tsundere": "tsundere",
    # Shy
    "害羞": "shy",
    "羞怯": "shy",
    "羞涩": "shy",
    "脸红": "shy",
    "照れ": "shy",
    "恥ずかしい": "shy",
    "てれ": "shy",
    "紧张": "shy",
    "慌张": "shy",
    "撒娇": "shy",
    "embarrassed": "shy",
    "nervous": "shy",
    "shy": "shy",
    # Happy
    "开心": "happy",
    "高兴": "happy",
    "喜悦": "happy",
    "兴奋": "happy",
    "快乐": "happy",
    "得意": "happy",
    "うれしい": "happy",
    "嬉しい": "happy",
    "喜び": "happy",
    "楽しい": "happy",
    "期待": "happy",
    "满足": "happy",
    "调皮": "happy",
    "excited": "happy",
    "cheerful": "happy",
    "joyful": "happy",
    "playful": "happy",
    "happy": "happy",
    # Cool
    "高冷": "cool",
    "冷淡": "cool",
    "冷静": "cool",
    "冷漠": "cool",
    "平静": "cool",
    "indifferent": "cool",
    "cool": "cool",
    # Sad
    "难过": "sad",
    "伤心": "sad",
    "悲伤": "sad",
    "沮丧": "sad",
    "哭泣": "sad",
    "悲しい": "sad",
    "寂しい": "sad",
    "担心": "sad",
    "委屈": "sad",
    "失落": "sad",
    "寂寞": "sad",
    "lonely": "sad",
    "worried": "sad",
    "sad": "sad",
    # Angry
    "生气": "angry",
    "愤怒": "angry",
    "气愤": "angry",
    "恼怒": "angry",
    "怒": "angry",
    "怒り": "angry",
    "おこ": "angry",
    "暴怒": "angry",
    "annoyed": "angry",
    "irritated": "angry",
    "angry": "angry",
    # Gentle
    "温柔": "gentle",
    "温和": "gentle",
    "柔和": "gentle",
    "亲切": "gentle",
    "微笑": "gentle",
    "安心": "gentle",
    "優しい": "gentle",
    "優しく": "gentle",
    "calm": "gentle",
    "tender": "gentle",
    "loving": "gentle",
    "affectionate": "gentle",
    "caring": "gentle",
    "neutral": "gentle",
    "normal": "gentle",
    "gentle": "gentle",
}

# Merge all stage cue emotion keywords into name map
for _cue_k, _cue_v in STAGE_CUE_EMOTION_MAP.items():
    if _cue_k not in EMOTION_NAME_MAP:
        EMOTION_NAME_MAP[_cue_k] = _cue_v

# Match ASCII aliases at English word boundaries (allowing regular inflections
# like excitedly / nervously / sobbing) so longer words such as scaring,
# uncaring, abnormal, bartender, or smuggling are not misread as emotion cues.
_ASCII_EMOTION_PATTERNS: dict[str, re.Pattern[str]] = {
    k: re.compile(rf"(?<![a-z]){re.escape(k)}(?:[bg]?ing|[bg]?ed|ly|ness|s|es)?(?![a-z])")
    for k in EMOTION_NAME_MAP
    if k.isascii()
}

_RE_PUNCT_STRIP = re.compile(r'[。！？!?….~〜 　\-\*＊]+')
_RE_EMOTION_PREFIX = re.compile(r'^(?:情绪|心情|状态|emotion|emo)[:：\s]*', flags=re.IGNORECASE)
_RE_WHITESPACE_COLLAPSE = re.compile(r'[ \t]{2,}')
_RE_LEADING_BRACKETED_EMOTION = re.compile(r'^\s*([「『"\'“]?\s*)([（\(\[【〖〔])([^）\)\]】〗〕]+)([）\)\]】〗〕])\s*')
_RE_ASTERISK_EMOTION = re.compile(r'(?<![*＊])([*＊])([^*＊]{1,30})\1(?![*＊])')
_RE_ANY_BRACKETED_EMOTION = re.compile(r'([（\(\[【〖〔])([^）\)\]】〗〕]+)([）\)\]】〗〕])')


def _match_emotion_candidate(raw_candidate: str, *, allow_substring: bool = True) -> str | None:
    """Matches candidate emotion text against aliases, exact keywords, or substrings."""
    candidate = raw_candidate.strip().lower()
    candidate_bare = _RE_PUNCT_STRIP.sub('', candidate).strip()

    if candidate in EMOTION_NAME_MAP:
        return EMOTION_NAME_MAP[candidate]
    if candidate_bare in EMOTION_NAME_MAP:
        return EMOTION_NAME_MAP[candidate_bare]
    if allow_substring:
        for k, v in EMOTION_NAME_MAP.items():
            if k.isascii():
                if _ASCII_EMOTION_PATTERNS[k].search(candidate) and not _is_negated_tag(candidate, k):
                    return v
            else:
                tag = candidate if k in candidate else candidate_bare
                if k in tag and not _is_negated_tag(tag, k):
                    return v
    return None


# (not happy) / (unhappy) / (no longer sad) in an English tag.
_RE_EN_TAG_NEGATION = re.compile(r"(?:\bnot|n't|\bno longer|\bnever|\bun)\s*$")


def _is_negated_tag(candidate: str, keyword: str) -> bool:
    """True when every mention of keyword in a tag is negated: （不开心） （一点也不害羞） (not happy)."""
    if not keyword.isascii():
        return not _has_affirmed_keyword(candidate, keyword)
    pattern = _ASCII_EMOTION_PATTERNS.get(keyword)
    if pattern is not None:
        return all(_RE_EN_TAG_NEGATION.search(candidate[:m.start()]) for m in pattern.finditer(candidate))
    start = candidate.find(keyword)
    while start != -1:
        if not _RE_EN_TAG_NEGATION.search(candidate[:start]):
            return False
        start = candidate.find(keyword, start + 1)
    return True


def extract_bracketed_emotion(text: str) -> tuple[str | None, str]:
    """
    Extracts emotion archetype from bracketed stage cues such as:
    【傲娇】才不是因为喜欢你呢！ -> ("tsundere", "才不是因为喜欢你呢！")
    「【傲娇】才不是因为喜欢你呢！」 -> ("tsundere", "「才不是因为喜欢你呢！」")
    (happy) こんにちは！ -> ("happy", "こんにちは！")
    （害羞）あの…… -> ("shy", "あの……")
    [cool] くだらない。 -> ("cool", "くだらない。")
    *blushes* べ、別に！ -> ("shy", "べ、別に！")
    *sighs* 困ったものですね -> ("sad", "困ったものですね")
    才不是因为喜欢你呢！【傲娇】 -> ("tsundere", "才不是因为喜欢你呢！")
    那个……【害羞】手をつないでもいい？ -> ("shy", "那个……手をつないでもいい？")
    Returns (detected_emotion_or_none, cleaned_text).
    """
    if not text:
        return None, ""

    # 1. Primary check: Leading bracketed emotion tag (preserving dialogue quote wrappers)
    m_lead = _RE_LEADING_BRACKETED_EMOTION.match(text)
    if m_lead:
        quote_prefix = m_lead.group(1).strip()
        inner_content = m_lead.group(3).strip()
        candidate = _RE_EMOTION_PREFIX.sub('', inner_content)
        detected = _match_emotion_candidate(candidate)

        if detected in VALID_EMOTIONS:
            cleaned = text[m_lead.end():].strip()
            if quote_prefix and not cleaned.startswith(quote_prefix):
                cleaned = f"{quote_prefix}{cleaned}"
            return detected, cleaned

    # 2. Markdown asterisk action cue at start or embedded: *blushes*, *sighs*, *叹气*, ＊照れ＊
    m_ast = _RE_ASTERISK_EMOTION.search(text)
    if m_ast:
        inner_content = m_ast.group(2).strip()
        detected = _match_emotion_candidate(inner_content)
        if detected in VALID_EMOTIONS:
            cleaned = f"{text[:m_ast.start()]}{text[m_ast.end():]}".strip()
            cleaned = _RE_WHITESPACE_COLLAPSE.sub(' ', cleaned)
            return detected, cleaned

    # 3. Secondary check: Embedded or trailing bracketed emotion tag
    for m in _RE_ANY_BRACKETED_EMOTION.finditer(text):
        inner_content = m.group(2).strip()
        candidate = _RE_EMOTION_PREFIX.sub('', inner_content)
        detected = _match_emotion_candidate(candidate)

        if detected in VALID_EMOTIONS:
            cleaned = f"{text[:m.start()]}{text[m.end():]}".strip()
            cleaned = _RE_WHITESPACE_COLLAPSE.sub(' ', cleaned)
            return detected, cleaned

    return None, text


_TAG_BRACKET_PAIRS = {"【": "】", "[": "]"}


def strip_leading_emotion_tag(text: str) -> tuple[str | None, str]:
    """
    Removes an emotion tag written in 【】 or [] before a line: 【恥ずかしい】あの…… -> ("shy", "あの……").
    Brackets whose content is not a feeling (【芳乃】, 【ピンポーン】) stay, and so does （寂しい…）,
    which is an inner thought the character says.
    Returns (detected_emotion_or_none, text_without_the_tag).
    """
    m = _RE_LEADING_BRACKETED_EMOTION.match(text)
    if not m or _TAG_BRACKET_PAIRS.get(m.group(2)) != m.group(4):
        return None, text
    detected = _match_emotion_candidate(
        _RE_EMOTION_PREFIX.sub('', m.group(3).strip()),
        allow_substring=False,
    )
    if detected not in VALID_EMOTIONS:
        return None, text
    quote_prefix = m.group(1).strip()
    cleaned = text[m.end():].strip()
    if quote_prefix and not cleaned.startswith(quote_prefix):
        cleaned = f"{quote_prefix}{cleaned}"
    return detected, cleaned


def classify_emotion(
    chinese: str = "",
    japanese: str = "",
    explicit_emotion: str | None = None,
) -> str:
    """
    Determines character emotion archetype ('gentle', 'shy', 'happy', 'tsundere', 'cool', 'sad', 'angry').
    Priority: explicit_emotion > leading bracketed emotion tag > deterministic keyword scan > 'gentle' fallback.
    """
    if explicit_emotion:
        clean = explicit_emotion.strip().lower()
        if clean in EMOTION_NAME_MAP:
            clean = EMOTION_NAME_MAP[clean]
        if clean in VALID_EMOTIONS:
            return clean

    return detect_emotion_cue(chinese, japanese) or "gentle"


def detect_emotion_cue(chinese: str = "", japanese: str = "") -> str | None:
    """
    Returns the emotion the text itself signals (bracketed tag, then keyword scan),
    or None when it carries no cue, so callers can fall back to a message-level emotion.
    """
    emo_ch, _ = extract_bracketed_emotion(chinese or "")
    if emo_ch:
        return emo_ch

    emo_ja, _ = extract_bracketed_emotion(japanese or "")
    if emo_ja:
        return emo_ja

    combined = f"{chinese or ''} {japanese or ''}".strip()
    for emo, keywords in EMOTION_KEYWORDS.items():
        if any(_has_affirmed_keyword(combined, kw) for kw in keywords):
            return emo

    return None


def _has_affirmed_keyword(text: str, keyword: str) -> bool:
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
