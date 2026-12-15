"""
Japanese phonetics and character name normalizer for galgame2voice TTS synthesis.
Corrects MeCab / OpenJTalk mispronunciations of Galgame proper nouns (names, places, vocatives),
and parses inline Japanese furigana brackets before sending text to GPT-SoVITS.
"""

import re

from .stage_direction_emotion import (
    _ASCII_STAGE_CUE_PATTERNS,  # noqa: F401
    _CLAUSE_START_KEYWORDS,  # noqa: F401
    _JA_NEGATION_SUFFIXES,  # noqa: F401
    _JA_PROHIBITIVE_VERBS,  # noqa: F401
    _KEYWORD_EXCLUDED_PREFIXES,  # noqa: F401
    _KEYWORD_EXCLUDED_SUFFIXES,  # noqa: F401
    _NOT_BETSUNI,  # noqa: F401
    _RE_EN_TAG_NEGATION,  # noqa: F401
    _RE_JA_PROHIBITIVE,  # noqa: F401
    _RE_NEGATED_TAIL,  # noqa: F401
    _STANDALONE_KEYWORDS,  # noqa: F401
    compile_ascii_emotion_pattern,  # noqa: F401
    has_affirmed_keyword,  # noqa: F401
    infer_stage_cue_emotion,  # noqa: F401
    is_negated_tag,  # noqa: F401
)
from .japanese_tts_readings import (
    _INLINE_READING,  # noqa: F401
    _OKURIGANA_PARTICLES,  # noqa: F401
    _RE_UNSPOKEN_DECORATION,  # noqa: F401
    _UNSPOKEN_DECORATION_UNIT,  # noqa: F401
    _WORD_TRAILING_MARKS,  # noqa: F401
    GALGAME_PHONETIC_REPLACEMENTS,  # noqa: F401
    INLINE_FURIGANA_PATTERN,  # noqa: F401
    INLINE_OKURIGANA_FURIGANA_PATTERN,  # noqa: F401
    INLINE_RUBY_PATTERN,  # noqa: F401
    _drop_unspoken_decoration,  # noqa: F401
    normalize_galgame_names_and_readings,  # noqa: F401
    normalize_japanese_furigana,  # noqa: F401
)



import unicodedata

from galgame2voice.utils.japanese_marks import drop_quote_marks, read_middle_dots, read_wave_dash
from galgame2voice.utils.japanese_numbers import spell_out_japanese_numbers

# ============================================================================
# Japanese Parentheses Cleaner (Stage Direction Stripper)
# ============================================================================

ENGLISH_STAGE_CUES = re.compile(
    r'^(?:'
    # Narration may name who does it: (she smiles) (he looks away). "I" is left out: (I love you) is a line.
    r'(?:(?:she|he|they)\s+)?(?:'
    r'giggle|giggles|giggling|'
    r'sigh|sighs|sighing|'
    r'nod|nods|nodding|'
    r'smile|smiles|smiling|'
    r'whisper|whispers|whispering|'
    r'laugh|laughs|laughing|laughter|'
    r'blush|blushes|blushing|'
    r'chuckle|chuckles|chuckling|'
    r'pause|pauses|'
    r'wave|waves|waving|'
    r'wink|winks|winking|'
    r'pout|pouts|pouting|'
    r'shrug|shrugs|shrugging|'
    r'cough|coughs|coughing|'
    r'snicker|snickers|snickering|'
    r'sob|sobs|sobbing|crying|tears|'
    r'clears?\s+throat|'
    r'leaves|enters|'
    r'gasp|gasps|gasping|'
    r'looks|looking|glances|glancing|tilts|tilting|turns|turning|grins|grinning|smirks|smirking|'
    r'beams|beaming|hums|humming|yawns|yawning|sniffles|sniffling|frowns|frowning|'
    r'mutters|muttering|mumbles|mumbling|hugs|hugging|'
    r'leans|leaning|holds|holding|sits|sitting|stands|standing|takes|taking|reaches|reaching|'
    r'steps|stepping|pats|patting|pokes|poking|squeezes|squeezing|grabs|grabbing|covers|covering|'
    r'hides|hiding|walks|walking|runs|running|jumps|jumping|stares|staring|blinks|blinking|'
    r'bows|bowing|claps|clapping|stomps|stomping|whimpers|whimpering|squeals|squealing|cries|'
    r'puffs|puffing|points|pointing|rubs|rubbing|wipes|wiping|scratches|scratching|'
    r'stretches|stretching|closes|closing|'
    r'softly|quietly|happily|sadly|shyly|nervously|playfully|teasingly|excitedly|angrily'
    # A few words may follow the cue: (laughs softly) (looks away) (blushing slightly) (nods, smiling).
    r")(?:[\s,]+[a-z']+){0,5}|"
    r'happy|sad|angry|surprised|confused|gentle|tsundere|cool|neutral|excited|shy'
    r')(?::\s*.*)?$',
    re.IGNORECASE
)

STAGE_CUE_ACTION_PATTERN = re.compile(
    r'^(?:'
    r'微笑|笑|ため息|深呼吸|手|目|顔|首|静寂|咳|怒|泣|照れ|赤面|慌て|あわて|囁き|ささやき|小声|大声|早口|'
    r'ためいき|うなず|頷|振り|視線|息|声|口|表情|沈黙|足音|動作|仕草|仕組|ウインク|ウィンク|ジト目|'
    r'元気|落ち着'
    r')|'
    r'(?:心の声|心の叫び|心のつぶやき|独り言|ナレーション|効果音|雷鳴)$',
    re.IGNORECASE
)
_RE_JA_SCENE_LABEL = re.compile(
    r'(?:心の中で|内心|独白|モノローグ|回想|場面転換|翌朝|翌日|数分後|数時間後|数日後|電話越しに)$'
)

# （頬を赤らめて） （そっと手を握る） （耳元で囁く） （恥ずかしそうに目を伏せて）: a body part, a
# manner word or a mimetic one like くるっと, or a step like 駆け寄, then a verb that ends the bracket.
# Spoken brackets either start otherwise （待って） （行かないで） or carry a comma or a sentence end
# （少しだけでいいから、そばにいて）.
_RE_JA_DIRECTION_START = re.compile(
    r'^(?:頬|頭|耳|肩|胸|髪|唇|指|腕|背中|額|鼻|瞼|まぶた|涙|袖|身を|体を|そっぽ|ドア|扉|窓|抱き|上目遣い|立ち止ま|駆け寄|歩み寄|そっと|少し|小さく|ぎゅっと|優しく|静かに|軽く|(?:くるっ|くるり|ぷくっ|ぷくー|ぷうっ|ぷいっ|ちらっ|ちらり|じっ|じーっ|ぱっ|ぱあっ|ぺこっ|ぺこり|ふわっ|すっ|こくっ|こくり|びくっ|びくり|ぴくっ|きゅっ|むすっ|ぽん)と(?!し)|[^、。！？!?…]{1,6}そうに)'
)
_RE_JA_DIRECTION_END = re.compile(r'(?:[てでるくむすぐぶつうた]|ながら)$')
_RE_ONE_KANJI = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff]')
# A short look on the face: （真顔） （ドヤ顔） （困り顔） （涙目） （遠い目） （ふくれっ面）.
_RE_JA_FACE_LOOK = re.compile(r'^[^、。！？!?…]{0,4}(?:顔|っ面|[い白半涙]目)$')
# Looks and tones said with げ / and short net-speak marks: （得意げ） （ドヤ） （てへぺろ） （棒読み）.
_JA_LOOK_CUES = frozenset({
    "得意げ", "不満げ", "自慢げ", "満足げ", "不安げ", "寂しげ", "悲しげ", "楽しげ", "嬉しげ",
    "ドヤ", "どや", "ドヤァ", "てへぺろ", "テヘペロ",
    "半泣き", "号泣", "泣き笑い", "意味深", "棒読み", "うるうる", "ウルウル",
})
# A bracket that is only a manner adverb: （ぼそっと） （ぽつりと） （にっこり） （そっと） （ボソリ）.
# Short mimetic words need their と, since （はっ） and （ほっ） are voiced gasps; ちょっと, きっと,
# ずっと and やっと are spoken words and are not listed.
_RE_JA_MANNER_ADVERB = re.compile(
    r'(?:(?:ぼそっ|ぽつっ|にこっ|にやっ|くすっ|ちらっ|じっ|じーっ|そっ|さらっ|しれっ|ぎゅっ|きゅっ|ぷいっ|むすっ'
    r'|くるっ|ぺこっ|こくっ|びくっ|ぴくっ|ふわっ|くすり)と'
    r'|(?:ぼそり|ぼそぼそ|ぽつり|ぽつりぽつり|にこり|にっこり|にやり|ちらり|くるり|ぺこり|こくり|びくり'
    r'|こっそり|ゆっくり|きっぱり|しみじみ|おずおず|もごもご)と?'
    r'|穏やかに|淡々と|ぶっきらぼうに)'
)
_RE_JA_SHORT_MIMETIC_TO = re.compile(r'(?:はっ|ほっ|すっ|ぱっ|ふっ)と')
_RE_PURE_KATAKANA = re.compile(r'^[\u30a1-\u30fa\u30fc]+$')
# A short bracket that ends in a manner phrase: （からかうように） （呆れたように） （いたずらっぽく）
# （真剣な表情で） （甘えた声で）. 会えますように (a wish) and 忘れないように (a reminder) stay voiced.
_RE_JA_MANNER_PHRASE_END = re.compile(r'(?:[たうるく]ように|っぽく|(?:表情|顔|声|目|口調|笑顔|様子)で)$')
# A short bracket that ends in smiling or laughing: （くすっと笑う） （にこっと笑って） （小さく微笑みながら）.
_RE_JA_SMILE_ACTION_END = re.compile(r'(?:笑う|笑って|笑った|笑いながら|微笑む|微笑んで|微笑みながら)$')
# A Chinese manner adverb in a bracket with no kana: （轻轻地笑了） （慢慢地伸出手） （小声地说）.
# Japanese words with 地 (意地悪, 地図) neither double the char before it nor go on to one of these verbs.
_RE_ZH_MANNER_DIRECTION = re.compile(
    r'(.)\1地|地(?:说|笑|看|点头|摇头|低下|抬起|走|转|望|叹|眨|伸|拉|握|抱|摸|靠|凑)'
)
# Simplified-only characters that Japanese never writes (你, 这, 们, 说, 吗 ...), and the ones
# a Chinese narration line uses: （她揉了揉眼睛） （他看向窗外） （轻轻闭上眼）.
_RE_ZH_ONLY_CHAR = re.compile(
    r'[你们这说么吗呢吧啊呀嘛话谢请欢对让给爱还过时见觉该样现实为东认识关开问题发头种车书买卖电脑网译'
    r'她窗睛脸轻叹闭睁紧视线边进动两从门气摇转显难应记别听讲红]'
)
_RE_KANA = re.compile(r'[\u3041-\u3096\u30a1-\u30fa]')

STAGE_CUE_MODIFIERS_PATTERN = re.compile(r"(?:ながら|そうに|つつ|顔で|声で|气味に|気味に|風に|する|して|んで|った|よく|いて)$")
# Verb endings that are also said aloud: （元気出して！）, （目、合っちゃった！）. ながら or 顔で is never speech.
_RE_JA_SPOKEN_VERB_END = re.compile(r"(?:して|った|いて|んで)$")
STAGE_CUE_EXACT_SET = {
    "汗", "苦笑", "照れ", "溜息", "ため息", "ためいき", "沈黙", "赤面", "困惑", "微笑", "微笑み", "笑顔", "爆笑", "失笑",
    "笑い", "クスクス", "クスクス笑い", "くすくす", "くすくす笑い", "クスッ", "クスッと笑う",
    "驚き", "安堵", "息", "咳", "ウインク", "ウィンク", "ウインクする", "ウィンクする", "手を振る", "手を振って",
    "首を横に振る", "首を振る", "首を傾げる", "首をかしげる", "うなずく", "頷く", "ジト目", "照れ笑い", "苦笑い",
    "吹き出す", "俯く", "うつむく", "微笑む", "微笑んで", "微笑んだ",
    "元気よく", "落ち着いて", "落ち着く", "深呼吸して", "深呼吸する",
    "ふふっ", "ふふ", "ふふふ", "うふふ", "あはは", "ははは", "くすっ", "えへへ", "ドキドキ", "キョロキョロ", "ぺこり", "にっこり", "きょとん", "むすっ"
}

# Comprehensive Chinese Galgame stage cues, expressions, and body language
CHINESE_STAGE_CUE_EXACT_SET = {
    # 呼吸与声音
    "叹气", "叹息", "叹了口气", "长叹一声", "长舒一口气", "深吸一口气", "深呼吸", "深吸气",
    "轻叹", "轻咳", "咳嗽", "干咳", "倒吸一口凉气", "抽泣", "啜泣", "哽咽",
    # 笑容与喜悦
    "微笑", "微微一笑", "轻轻一笑", "轻笑", "浅笑", "抿嘴一笑", "噗嗤一笑", "扑哧一笑", "会心一笑",
    "苦笑", "傻笑", "偷笑", "冷笑", "嗤笑", "大笑", "哈哈大笑", "笑逐颜开", "莞尔一笑",
    "眉开眼笑", "笑容满面", "忍俊不禁", "笑嘻嘻", "笑眯眯", "喜极而泣", "轻声笑",
    # 害羞与神态
    "脸红", "害羞", "羞涩", "羞怯", "红着脸", "满脸通红", "面红耳赤", "低下头", "害羞地低头",
    "别过头", "别过脸", "转过头", "撇开视线", "移开视线", "眼神飘忽", "眼神游移", "眼神闪烁",
    "低头不语", "有些不好意思", "不好意思", "红了脸", "低头",
    # 傲娇与小情绪
    "傲娇", "双手叉腰", "叉腰", "鼓起腮帮子", "鼓嘴", "嘟嘴", "撇嘴", "撇了撇嘴",
    "轻哼", "轻哼一声", "冷哼", "冷哼一声", "哼了一声", "哼", "跺脚", "气鼓鼓", "不服气",
    "别扭", "小声嘀咕", "嘀咕", "喃喃自语", "自言自语", "小声嘟囔", "嘟囔",
    # 肢体动作与体态
    "招手", "摆手", "摆了摆手", "挥手", "挥了挥手", "招了招手", "点头", "点了点头",
    "摇头", "摇了摇头", "耸肩", "耸了耸肩", "眨眼", "眨了眨眼", "眨眨眼", "眨巴眨巴眼睛",
    "握拳", "握紧拳头", "拍拍胸脯", "拍手", "鼓掌", "托腮", "托着下巴",
    "揉眼睛", "揉了揉眼睛", "挠头", "挠了挠头", "歪头", "歪了歪头", "侧过头",
    "凑近", "凑上前", "凑到耳边", "后退", "后退一步", "退后一步", "后退半步", "退后半步",
    # 思考与发呆
    "沉默", "沉思", "沉思片刻", "思考", "若有所思", "愣住", "愣了一下", "愣神", "发呆",
    "回过神来", "回过神", "顿了顿", "停顿", "稍作停顿", "困惑", "不解", "茫然",
}

CHINESE_STAGE_ACTION_PATTERN = re.compile(
    r'^(?:'
    r'叹|微?笑|轻笑|脸红|害羞|低头|抬头|转头|别过|移开|撇|嘟|鼓|叉腰|跺脚|招手|摆手|挥手|'
    r'点头|摇头|眨眼|耸肩|握拳|挠头|歪头|愣|发呆|沉默|思考|沉思|停顿|凑|退|揉|看|望|'
    r'小声|轻声|低语|嘀咕|喃喃|自言自语|轻哼|冷哼|气鼓鼓'
    r')',
    re.IGNORECASE
)

CHINESE_STAGE_MODIFIERS_PATTERN = re.compile(
    r'(?:地|着|起来|了一下|一口气|一声|一番|片刻|瞬间|半天|似的|似地|般地|的样子|的样子说|地说|着说)$'
)

# Mapping stage cue actions to standard emotion archetypes
STAGE_CUE_EMOTION_MAP: dict[str, str] = {
    # shy
    "脸红": "shy", "害羞": "shy", "羞涩": "shy", "羞怯": "shy", "照れ": "shy", "赤面": "shy",
    "blush": "shy", "blushes": "shy", "blushing": "shy", "面红耳赤": "shy", "满脸通红": "shy",
    "红着脸": "shy", "红了脸": "shy", "移开视线": "shy", "别过脸": "shy", "别过头": "shy",
    # tsundere
    "傲娇": "tsundere", "双手叉腰": "tsundere", "叉腰": "tsundere", "撇嘴": "tsundere",
    "撇了撇嘴": "tsundere", "鼓腮": "tsundere", "鼓起腮帮子": "tsundere", "嘟嘴": "tsundere",
    "轻哼": "tsundere", "冷哼": "tsundere", "哼": "tsundere", "哼了一声": "tsundere", "气鼓鼓": "tsundere",
    "tsundere": "tsundere", "pout": "tsundere", "pouts": "tsundere", "pouting": "tsundere",
    # happy
    "微笑": "happy", "微微一笑": "happy", "轻笑": "happy", "浅笑": "happy", "笑眯眯": "happy",
    "笑嘻嘻": "happy", "大笑": "happy", "哈哈大笑": "happy", "高兴": "happy", "开心": "happy",
    "兴奋": "happy", "眉开眼笑": "happy", "laugh": "happy", "laughs": "happy", "laughing": "happy",
    "chuckle": "happy", "chuckles": "happy", "smile": "happy", "smiles": "happy",
    "giggle": "happy", "giggles": "happy", "giggling": "happy",
    "クスクス": "happy", "くすくす": "happy", "笑顔": "happy", "笑逐颜开": "happy",
    # sad
    "叹气": "sad", "叹息": "sad", "叹了口气": "sad", "抽泣": "sad", "啜泣": "sad", "哽咽": "sad",
    "悲伤": "sad", "难过": "sad", "伤心": "sad", "哭泣": "sad", "ため息": "sad", "溜息": "sad",
    "sigh": "sad", "sighs": "sad", "crying": "sad", "sob": "sad", "sobs": "sad", "tears": "sad",
    # angry
    "生气": "angry", "愤怒": "angry", "恼怒": "angry", "跺脚": "angry", "瞪": "angry", "怒": "angry",
    "angry": "angry", "furious": "angry",
    # cool
    "冷淡": "cool", "冷静": "cool", "冷漠": "cool", "平静": "cool", "高冷": "cool",
    "无所谓": "cool", "耸肩": "cool", "shrug": "cool", "shrugs": "cool",
    # gentle
    "温柔": "gentle", "温和": "gentle", "安抚": "gentle", "摸摸头": "gentle", "摸头": "gentle",
    "深呼吸": "gentle", "呼吸": "gentle", "吸了一口气": "gentle", "呼了一口气": "gentle",
    "gentle": "gentle", "soothing": "gentle",
}


_RE_BRACKET_STRIP_EDGES = re.compile(r"^[（(【\[〖〔*＊]+|[)）】\]〖〔*＊]+$")
_RE_PUNCT_ELLIPSIS_STRIP = re.compile(r'[。！？!?….~〜 　\-\*＊]+')
_RE_EMOTION_CANDIDATE_PREFIX = re.compile(r'^(?:情绪|心情|状态|emotion|emo)[:：\s]*', flags=re.IGNORECASE)
_RE_TERMINAL_PUNCT_CHECK = re.compile(r'[。！？!?…]')
_RE_SENTENCE_END_PUNCT = re.compile(r'[。！？!?]')
_RE_ACTION_ASTERISK = re.compile(r'(?<![*＊])([*＊])([^*＊]{1,35})\1(?![*＊])')
_RE_BRACKET_CUES = re.compile(
    r'[（\(\[【〖〔]([^）\)\]】〗〕]{1,30})[）\)\]】〗〕]|(?<![*＊])([*＊])([^*＊]{1,30})\2(?![*＊])'
)
VOCAL_CHAR_PATTERN = re.compile(
    r'[A-Za-z0-9\uff10-\uff19\uff21-\uff3a\uff41-\uff5a\u3007\u3041-\u3096\u30a1-\u30fa\uff66-\uff6f\uff71-\uff9d\u3400-\u4dbf\u4e00-\u9fff]'
)
_RE_HAS_KANA = re.compile(r'[\u3041-\u3096\u30a1-\u30fa\uff66-\uff6f\uff71-\uff9d]')
_RE_HAS_CJK_OR_KANA = re.compile(r'[\u3007\u3041-\u3096\u30a1-\u30fa\uff66-\uff6f\uff71-\uff9d\u3400-\u4dbf\u4e00-\u9fff]')
# Half-width katakana with its punctuation and sound marks (U+FF61-FF9F).
_RE_HALFWIDTH_KATAKANA_RUN = re.compile(r'[\uff61-\uff9f]+')
# Whole bracket only. Bare はは / くす stay readings (母, 楠); the ending is っ or っと, not bare と.
_RE_BRACKET_LAUGH = re.compile(
    r"^(?:(?:ふふ+|うふふ+|[あわ]はは+|ははは+|えへへ+|(?:くす){2,})(?:っと|っ)?|(?:はは|くす)(?:っと|っ))$"
)


def widen_halfwidth_katakana(text: str) -> str:
    """ｱﾘｶﾞﾄｳ -> アリガトウ; voiced marks join their kana. Nothing else changes."""
    return _RE_HALFWIDTH_KATAKANA_RUN.sub(lambda m: unicodedata.normalize("NFKC", m.group(0)), text)
_RE_LATIN_WORD_OR_NUM = re.compile(r'[A-Za-z0-9\uff10-\uff19\uff21-\uff3a\uff41-\uff5a]{2,}')
_RE_MARKDOWN_LINK = re.compile(r'\[([^\[\]]+)\]\(\s*https?://[^)\s]+\s*\)', re.IGNORECASE)
_RE_URL = re.compile(r'https?://[^\s<>()（）\[\]【】「」『』、。，！？!?]+', re.IGNORECASE)
_RE_MARKDOWN_DECORATION = re.compile(r'\*\*|＊＊|__|'+r'`+')
_JA_WORD = r'[\u3041-\u3096\u30a1-\u30fa\u3400-\u4dbf\u4e00-\u9fff\u30fc\u3005]'
_RE_JAPANESE_LAUGH_W = re.compile(
    r'(?:(?<=[\u3041-\u3096\u30a1-\u30fa\u3400-\u4dbf\u4e00-\u9fff\u30fc\u3005\u3007。！？!?…～〜~、，,」』])|(?<=^))'
    r'[ \t]*(?:[wｗ]{2,}|[zZｚＺ]{3,}|'
    # A single w is laughter right after a Japanese word, or after its ？ or ！ (マジ？ｗ).
    rf'(?:(?<={_JA_WORD})|(?<={_JA_WORD}[？！?!])|(?<={_JA_WORD}[？！?!][？！?!]))[wｗ])'
    r'(?![A-Za-z0-9\uff10-\uff19\uff21-\uff3a\uff41-\uff5a.])'
    r'(?=[ \t]*(?:[。！？!?、，,…～〜~」』"\'）\)】\]]|$)|[ \t]+)'
)
_RE_INNER_VOICE_LABEL = re.compile(r'(?:心の声|心声)\s*[:：]\s*')
_RE_INNER_VOICE_LABEL_START = re.compile(r'^(?:心の声|心声)\s*[:：]\s*')
# A bracket that glosses the line rather than says it: 「ばか（笨蛋）」, 「おはよう（中文：早上好）」.
# Unlabeled kanji-only brackets only gloss preceding text; standalone kanji words like （大丈夫） or （誰？） stay voiced.
_RE_GLOSS_LABEL = re.compile(r'^\s*(?:中文|中译|汉语|漢語|翻译|翻譯|翻訳|译文|譯文|译|訳|Chinese)\s*[:：]', re.IGNORECASE)
_RE_GLOSS_PUNCT = re.compile(r'[。！？!?…、，,.~〜～\s]+')
_RE_KANJI_ONLY = re.compile(r'^[\u3400-\u4dbf\u4e00-\u9fff]+$')


def _is_bracket_gloss(content: str, *, has_preceding_text: bool = False) -> bool:
    """True for a bracket labeled 中文： / 翻译：, or a kanji-only gloss following spoken text."""
    if _RE_GLOSS_LABEL.match(content):
        return True
    if not has_preceding_text:
        return False
    return bool(_RE_KANJI_ONLY.match(_RE_GLOSS_PUNCT.sub('', content)))


def has_vocal_text(text: str | None) -> bool:
    """Returns True if text contains at least one speakable alphanumeric, kana, or CJK character."""
    if not text:
        return False
    return bool(VOCAL_CHAR_PATTERN.search(text))


def has_kana(text: str | None) -> bool:
    """Returns True if text holds hiragana or katakana, the mark of written Japanese."""
    return bool(text and _RE_HAS_KANA.search(text))


def is_chinese_voice_text(text: str | None) -> bool:
    """True for spoken text with no kana and a hanzi Japanese never writes (outside JIS, like 你 or 吗).

    Weaker models copy the Chinese into the Japanese slot; the Japanese front-end garbles it.
    Silent stage cues, glosses, kaomoji, and think blocks are stripped first so a Chinese cue on
    kanji-only Japanese (（叹气）本当？) stays Japanese and a kaomoji kana does not hide Chinese.
    """
    spoken = clean_japanese_parentheses(text) if text else ""
    if not spoken or has_kana(spoken):
        return False
    for ch in spoken:
        if "\u4e00" <= ch <= "\u9fff":
            try:
                ch.encode("cp932")
            except UnicodeEncodeError:
                return True
    return False


def _strip_japanese_laugh_w(text: str) -> str:
    """Drops net laughter (w, www) and sleeping (zzz) runs, which a voice would spell out letter by letter."""
    cleaned = text
    while True:
        updated = _RE_JAPANESE_LAUGH_W.sub('', cleaned)
        if updated == cleaned:
            return cleaned
        cleaned = updated


# An emoticon written without brackets: >_<, ＞＜, ＞//＜, ^^, ^_^;, ＾ω＾, T_T, ;;.
# The engine has no symbol for >, <, ^, _ or ;, so each would reach it as an unknown token.
_RE_BARE_EMOTICON = re.compile(
    r"(?:[>＞][_＿・ω﹏.\-/／]{0,3}[<＜]"
    r"|[\^＾][_＿・ωoO.\-]?[\^＾]"
    r"|(?<![A-Za-z\uff21-\uff3a\uff41-\uff5a])[TＴ][_＿.][TＴ](?![A-Za-z\uff21-\uff3a\uff41-\uff5a]))[;；]*"
    r"|[;；]{2,}"
)
_RE_MULTI_SPACE = re.compile(r'[ \t]{2,}')

_BRACKET_OPEN_CLOSE = [('（', '）'), ('(', ')'), ('【', '】'), ('[', ']'), ('〖', '〗'), ('〔', '〕')]
_ALL_BRACKET_CHARS = ''.join(o + cl for o, cl in _BRACKET_OPEN_CLOSE)
_RE_INNERMOST_BRACKET = re.compile(
    '|'.join(
        re.escape(o) + r'([^' + re.escape(_ALL_BRACKET_CHARS) + r']*)' + re.escape(cl)
        for o, cl in _BRACKET_OPEN_CLOSE
    )
)
BRACKET_REGEX_PAIRS = [
    re.compile(re.escape(o) + r'([^' + re.escape(o) + re.escape(cl) + r']*)' + re.escape(cl))
    for o, cl in _BRACKET_OPEN_CLOSE
]


_KATAKANA_TO_HIRAGANA_TRANS = str.maketrans(
    {chr(code): chr(code - 0x60) for code in range(ord("ァ"), ord("ヶ") + 1)}
)


def _fold_katakana_to_hiragana(text: str) -> str:
    """フフフ -> ふふふ. Anything outside full-width katakana stays as written."""
    return text.translate(_KATAKANA_TO_HIRAGANA_TRANS)


# A heart mark or a gesture sound alone in brackets, お兄ちゃん（はぁと） or （ぷいっ）知らない！,
# is a cue, not a word; matched after folding katakana, so （プイッ） and （ジーッ） count too.
_BRACKET_ONOMATOPOEIA_CUES = frozenset({
    "はぁと", "はーと", "ぷいっ", "ぷい", "ぎゅっ", "ぎゅー", "じーっ", "じー", "もじもじ", "そわそわ",
    "ぽっ", "どきっ", "どきどき", "ぷくー", "ぷんぷん", "むすー",
    # （ニコッ）おはよう / （ニヤリ） / （キョロキョロ）: smiles and glances.
    "にこっ", "にこにこ", "にやっ", "にやり", "にやにや", "きょろきょろ", "ぽかーん", "しょぼん",
    # （なでなで） / （こくり） / （うとうと） / （キリッ）: words for what one does, never said.
    "なでなで", "こくり", "こくこく", "こくん", "うとうと", "しゅん", "しゅーん", "きりっ",
    # （ボソッ） / （ジトー） / （チラッ） / （しょんぼり） / （くるっ） / （すりすり） / （ぽんぽん） / （ビクッ）:
    # how a line is said, a look, or a small movement.
    "ぼそっ", "ぼそり", "ぼそぼそ", "じとー", "じとっ", "じとーっ", "ちらっ", "ちらり", "ちらちら", "しょんぼり",
    "くるっ", "くるり", "すりすり", "ぽんぽん", "ぱちぱち", "びくっ", "びくり",
})


def _is_bracket_onomatopoeia_cue(text: str) -> bool:
    return _fold_katakana_to_hiragana(text) in _BRACKET_ONOMATOPOEIA_CUES


def _is_bracket_laugh(text: str) -> bool:
    """True when the whole bracket is a laugh, after folding katakana to hiragana."""
    return _RE_BRACKET_LAUGH.fullmatch(_fold_katakana_to_hiragana(text)) is not None


def is_spoken_dialogue_inside_brackets(content: str, *, is_asterisk: bool = False) -> bool:
    """
    Determines if bracketed content is actually spoken dialogue or character thought (which should be voiced)
    rather than a silent stage direction or action cue (which should be stripped).
    Supports English, Japanese, and Chinese stage cues, action verbs, and emotion tags.
    """
    c = _RE_BRACKET_STRIP_EDGES.sub("", content.strip()).strip()
    if not c:
        return False

    # Strip kaomoji / symbol-only parentheticals like (´・ω・｀), (T_T), (≧ω≦), (>_<), (^o^)
    if not _RE_HAS_CJK_OR_KANA.search(c) and not _RE_LATIN_WORD_OR_NUM.search(c):
        return False

    # Check English stage direction cues first (e.g. (giggles), (waves), (sigh), (whispers: 'hello'))
    if ENGLISH_STAGE_CUES.match(c):
        return False

    # Bare string without surrounding punctuation / ellipses / whitespace
    c_bare = _RE_PUNCT_ELLIPSIS_STRIP.sub('', c).strip()

    # One kanji alone in brackets is a mood mark like （照） （焦） （驚）, never a spoken line.
    if not is_asterisk and not _RE_SENTENCE_END_PUNCT.search(c) and _RE_ONE_KANJI.fullmatch(c_bare):
        return False
    if not is_asterisk and (
        (not _RE_SENTENCE_END_PUNCT.search(c) and c_bare in _JA_LOOK_CUES)
        or _RE_JA_FACE_LOOK.fullmatch(c)
    ):
        return False
    if not is_asterisk and not _RE_TERMINAL_PUNCT_CHECK.search(c):
        c_hira = _fold_katakana_to_hiragana(c_bare)
        if _RE_JA_MANNER_ADVERB.fullmatch(c_hira) or (
            not _RE_PURE_KATAKANA.fullmatch(c_bare) and _RE_JA_SHORT_MIMETIC_TO.fullmatch(c_hira)
        ):
            return False

    # Strip exact action cue nouns/phrases across Japanese and Chinese.
    # Longer laughs (わははっ, うふふっと, フフフ, うふふっ…) are cues too, in any position.
    if c in STAGE_CUE_EXACT_SET or c_bare in STAGE_CUE_EXACT_SET:
        return False
    if _is_bracket_laugh(c) or _is_bracket_laugh(c_bare):
        return False
    if (
        len(c_bare) <= 12
        and "、" not in c
        and not _RE_TERMINAL_PUNCT_CHECK.search(c)
        and (_RE_JA_SMILE_ACTION_END.search(c_bare) or _RE_JA_MANNER_PHRASE_END.search(c_bare))
    ):
        return False
    if _is_bracket_onomatopoeia_cue(c) or _is_bracket_onomatopoeia_cue(c_bare):
        return False
    if c in CHINESE_STAGE_CUE_EXACT_SET or c_bare in CHINESE_STAGE_CUE_EXACT_SET:
        return False

    # Check bracketed emotion tags: e.g. 【傲娇】, (tsundere), 【害羞】, (shy)
    cand_emo = _RE_EMOTION_CANDIDATE_PREFIX.sub('', c_bare).strip().lower()
    if cand_emo in STAGE_CUE_EMOTION_MAP or cand_emo in ("gentle", "shy", "happy", "tsundere", "cool", "sad", "angry"):
        return False

    # If it matches common Japanese stage direction action keywords or prefixes.
    # A sentence end marks a thought said aloud: （泣いてるの？）, （元気出して！）.
    if not _RE_SENTENCE_END_PUNCT.search(c) and (STAGE_CUE_ACTION_PATTERN.search(c) or STAGE_CUE_ACTION_PATTERN.search(c_bare)) and (
        len(c_bare) < 20 and (STAGE_CUE_MODIFIERS_PATTERN.search(c_bare) or "心の声" in c_bare or len(c_bare) <= 8)
    ):
        return False

    if (
        not is_asterisk
        and "、" not in c
        and not _RE_SENTENCE_END_PUNCT.search(c)
        and len(c_bare) <= 8
        and _RE_JA_SCENE_LABEL.search(c_bare)
    ):
        return False

    if (
        len(c_bare) < 20
        and "、" not in c
        and not _RE_TERMINAL_PUNCT_CHECK.search(c)
        and (m_dir := _RE_JA_DIRECTION_START.search(c_bare))
        and _RE_JA_DIRECTION_END.search(c_bare, m_dir.end())
    ):
        return False

    if len(c_bare) <= 15 and not _RE_KANA.search(c_bare) and _RE_ZH_MANNER_DIRECTION.search(c_bare):
        return False
    # A Chinese gloss in a Japanese line: こんにちは（你好）, ありがとう（中文：谢谢）.
    if (
        not is_asterisk
        and not _RE_KANA.search(c_bare)
        and _RE_ZH_ONLY_CHAR.search(normalize_galgame_names_and_readings(c_bare))
    ):
        return False

    # If it matches common Chinese stage direction action verbs and modifier suffixes
    if (CHINESE_STAGE_ACTION_PATTERN.search(c) or CHINESE_STAGE_ACTION_PATTERN.search(c_bare)) and (
        len(c_bare) <= 15 or (len(c_bare) < 25 and CHINESE_STAGE_MODIFIERS_PATTERN.search(c_bare))
    ):
        return False

    if (
        not (_RE_SENTENCE_END_PUNCT.search(c) and _RE_JA_SPOKEN_VERB_END.search(c_bare))
        and len(c_bare) <= 12
        and (STAGE_CUE_MODIFIERS_PATTERN.search(c_bare) or CHINESE_STAGE_MODIFIERS_PATTERN.search(c_bare))
    ):
        return False

    # If it contains dialogue terminal punctuation marks and is not an action cue, it is spoken text
    if _RE_TERMINAL_PUNCT_CHECK.search(c):
        return True

    # Default to True so pure spoken dialogue/thoughts inside parentheses are preserved and voiced
    return True


_RE_REASONING_CLOSED = re.compile(
    r"<\s*(think(?:ing)?|thought|reasoning)\b(?:[^>]*?/\s*>|[^>]*>.*?</\s*\1\s*>)",
    flags=re.IGNORECASE | re.DOTALL,
)
_RE_REASONING_UNCLOSED = re.compile(
    r"<\s*(think(?:ing)?|thought|reasoning)\b.*$",
    flags=re.IGNORECASE | re.DOTALL,
)
_RE_REASONING_PREFIX_PENDING = re.compile(
    r"<\s*([a-zA-Z]{1,9})$",
)
_RE_REASONING_ORPHAN_CLOSE_PREFIX = re.compile(
    r"^.*</\s*(think(?:ing)?|thought|reasoning)\b[^>]*>",
    flags=re.IGNORECASE | re.DOTALL,
)


def strip_reasoning_tags(text: str) -> str:
    """
    Strips closed <think>...</think>, <thought>...</thought>, <reasoning>...</reasoning>
    blocks, trailing unclosed think blocks, pending prefixes, and orphaned closing tags from text.
    """
    if not text:
        return ""
    if "<" not in text:
        return text
    cleaned = text
    prev = None
    while prev != cleaned:
        prev = cleaned
        cleaned = _RE_REASONING_CLOSED.sub("", cleaned)
    cleaned = _RE_REASONING_UNCLOSED.sub("", cleaned)
    m_pfx = _RE_REASONING_PREFIX_PENDING.search(cleaned)
    if m_pfx:
        pfx = m_pfx.group(1).lower()
        if any(tag.startswith(pfx) for tag in ("think", "thinking", "thought", "reasoning")):
            cleaned = cleaned[: m_pfx.start()]
    cleaned = _RE_REASONING_ORPHAN_CLOSE_PREFIX.sub("", cleaned)
    return cleaned


# A kaomoji's arms sit outside its brackets: ヾ(≧▽≦*)o, (・∀・)ノ, ＼(^o^)／, (｀・ω・´)ゞ,
# with Σ(ﾟДﾟ) for surprise, d(^_^o) or ( ´∀｀ )b for a thumbs up and m(_ _)m for a bow. Inside them, ノ, っ or 艸
# can be its hands, (*ﾉωﾉ), (っ´ω`c), (*´艸`*), and ロ its mouth, (゜ロ゜).
# Left behind, the engine reads ノ as "no" and Σ as "sigma".
_KAOMOJI_KANA = "ノヽヾゝゞロっ艸"
_KAOMOJI_KANA_TRANS = str.maketrans("", "", _KAOMOJI_KANA)
_STRAY_BRACKETS_TRANS = str.maketrans('', '', '（）()【】[]〖〗〔〕')
_RE_KAOMOJI_WITH_ARMS = re.compile(
    r"(?:[ヾヽ＼\\٩ლΣ∑]|(?<![A-Za-z])[dm])*[（(]([^（）()]{1,24})[）)](?:[ゞ／/وงლ]|[obm](?![A-Za-z])|ノ(?![\u30a1-\u30fa\u30fc]))*"
)


def _strip_kaomoji_with_arms(text: str) -> str:
    """Drops bracketed kaomoji together with the arms around them; other brackets stay."""
    def _replace(m: re.Match) -> str:
        face = m.group(1).translate(_KAOMOJI_KANA_TRANS)
        if not face.strip() or _RE_HAS_CJK_OR_KANA.search(face) or _RE_LATIN_WORD_OR_NUM.search(face):
            return m.group(0)
        return ""

    return _RE_KAOMOJI_WITH_ARMS.sub(_replace, text)


def _replace_brackets_in_pass(text: str, pat: re.Pattern) -> str:
    """Replaces matched brackets left-to-right while tracking whether vocal text precedes each bracket."""
    parts: list[str] = []
    last_end = 0
    preceded_by_vocal = False

    for m in pat.finditer(text):
        gap = text[last_end:m.start()]
        if gap:
            parts.append(gap)
            if not preceded_by_vocal and has_vocal_text(gap):
                preceded_by_vocal = True

        inside = next(g for g in m.groups() if g is not None)
        stripped = inside.strip()
        if _RE_INNER_VOICE_LABEL_START.match(stripped):
            monologue = _RE_INNER_VOICE_LABEL_START.sub('', stripped).strip()
            replacement = monologue if has_vocal_text(monologue) else ""
        elif _is_bracket_gloss(stripped, has_preceding_text=preceded_by_vocal):
            replacement = ""
        elif is_spoken_dialogue_inside_brackets(inside):
            replacement = inside
        else:
            replacement = ""

        if replacement:
            parts.append(replacement)
            if not preceded_by_vocal and has_vocal_text(replacement):
                preceded_by_vocal = True
        last_end = m.end()

    if last_end == 0:
        return text
    if last_end < len(text):
        parts.append(text[last_end:])
    return "".join(parts)


def clean_japanese_parentheses(text: str, max_passes: int = 5) -> str:
    """
    Strips stage cues and action directions enclosed in fullwidth （...）, ASCII (...),
    lenticular 【...】, square [...], white lenticular 〖...〗, tortoise shell 〔...〕 brackets,
    or Markdown asterisks *...*.
    Preserves actual spoken dialogue text that may be wrapped in parenthetical quotes.
    Applies multi-pass regex sanitization (up to max_passes) to handle nested brackets like （（ため息））.
    """
    if not text:
        return ""

    cleaned = strip_reasoning_tags(text)
    if not cleaned:
        return ""
    cleaned = widen_halfwidth_katakana(cleaned)

    # 0. Clean Markdown links, bare URLs, and Markdown decoration wrappers
    cleaned = _RE_MARKDOWN_LINK.sub(r'\1', cleaned)
    cleaned = _RE_URL.sub('', cleaned)
    cleaned = _RE_MARKDOWN_DECORATION.sub('', cleaned)

    # 1. Clean Markdown action asterisks e.g. *sighs*, *blushes*, *叹气*, *脸红*, and unwrap *emphasis*
    def _replace_asterisk(m: re.Match) -> str:
        inside = m.group(2).strip()
        if _RE_INNER_VOICE_LABEL_START.match(inside):
            monologue = _RE_INNER_VOICE_LABEL_START.sub('', inside).strip()
            return monologue if has_vocal_text(monologue) else ""
        if is_spoken_dialogue_inside_brackets(inside, is_asterisk=True):
            return inside
        return ""

    cleaned = _RE_ACTION_ASTERISK.sub(_replace_asterisk, cleaned)
    cleaned = _strip_kaomoji_with_arms(cleaned)

    # 2. Clean parenthetical brackets (preserve inner-voice monologues before stage-cue heuristics)
    for _ in range(max_passes):
        prev = cleaned
        cleaned = _replace_brackets_in_pass(cleaned, _RE_INNERMOST_BRACKET)
        if cleaned == prev:
            for pat in BRACKET_REGEX_PAIRS:
                cleaned = _replace_brackets_in_pass(cleaned, pat)
        if cleaned == prev:
            break

    # 3. Drop unbracketed inner-voice labels, stray brackets, and Japanese laugh w's after kaomoji removal
    cleaned = _RE_INNER_VOICE_LABEL.sub('', cleaned)
    cleaned = cleaned.translate(_STRAY_BRACKETS_TRANS)
    cleaned = _RE_BARE_EMOTICON.sub('', cleaned)
    cleaned = _strip_japanese_laugh_w(cleaned)
    cleaned = _RE_MULTI_SPACE.sub(' ', cleaned)
    return cleaned.strip()


def extract_stage_directions_and_emotion(text: str) -> tuple[str, str | None]:
    """Cleans stage cues for TTS while inferring character emotion from stripped cues."""
    if not text:
        return "", None
    inferred_emotion = infer_stage_cue_emotion(
        text,
        _RE_BRACKET_CUES,
        _RE_BRACKET_STRIP_EDGES,
        _RE_PUNCT_ELLIPSIS_STRIP,
    )
    return clean_japanese_parentheses(text), inferred_emotion


def normalize_japanese_for_tts(text: str) -> str:
    """
    Complete pre-synthesis Japanese text normalization pipeline:
    1. Strips thinking/reasoning tags via strip_reasoning_tags.
    2. Replaces inline furigana brackets 漢字（ふりがな） with phonetic kana.
    3. Strips stage cues and bracketed action directions via clean_japanese_parentheses.
    4. Substitutes known Galgame proper names and vocatives with canonical kana.
    """
    if not text:
        return ""
    s = strip_reasoning_tags(text)
    if not s:
        return ""
    # The engine's Japanese front end only knows full-width kana.
    s = widen_halfwidth_katakana(s)
    s = spell_out_japanese_numbers(s)
    # 2. Furigana first before brackets might get touched
    s = normalize_japanese_furigana(s)
    # 3. Stage cues & bracket cleaner
    s = clean_japanese_parentheses(s)
    # 4. Canonical name phonetics
    s = normalize_galgame_names_and_readings(s)
    # 5. Symbols nobody reads aloud
    before_decor = s
    s = _drop_unspoken_decoration(s)
    s = _strip_japanese_laugh_w(s)
    s = _RE_MULTI_SPACE.sub(" ", s)
    if s != before_decor:
        s = normalize_galgame_names_and_readings(s)
    s = read_wave_dash(s)
    s = drop_quote_marks(s)
    s = read_middle_dots(s)
    return s.strip()


__all__ = [
    "ENGLISH_STAGE_CUES",
    "STAGE_CUE_ACTION_PATTERN",
    "STAGE_CUE_MODIFIERS_PATTERN",
    "STAGE_CUE_EXACT_SET",
    "CHINESE_STAGE_CUE_EXACT_SET",
    "CHINESE_STAGE_ACTION_PATTERN",
    "CHINESE_STAGE_MODIFIERS_PATTERN",
    "STAGE_CUE_EMOTION_MAP",
    "VOCAL_CHAR_PATTERN",
    "has_kana",
    "has_vocal_text",
    "is_chinese_voice_text",
    "is_spoken_dialogue_inside_brackets",
    "strip_reasoning_tags",
    "clean_japanese_parentheses",
    "extract_stage_directions_and_emotion",
    "normalize_japanese_furigana",
    "normalize_galgame_names_and_readings",
    "normalize_japanese_for_tts",
]
