"""Unit tests for emotion_classifier and character_identity."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from galgame2voice.services.character_identity import (
    UNBOUND_CHARACTER_ID,
    AmbiguousProfileName,
    CharacterIndex,
    DuplicateCharacterId,
    identity_key,
    memory_owner_id,
    own_voice_name,
    owned_package_for_profile,
    resolve_profile_for_query,
    select_profile,
)
from galgame2voice.services.emotion_classifier import (
    classify_emotion,
    detect_emotion_cue,
    extract_bracketed_emotion,
    strip_leading_emotion_tag,
)


def _make_pkg(
    pkg_id: str,
    name: str,
    aliases: tuple[str, ...] = (),
    *,
    is_valid: bool = True,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=pkg_id,
        name=name,
        is_valid=is_valid,
        manifest=SimpleNamespace(aliases=list(aliases)),
    )


class TestEmotionClassifier:
    @pytest.mark.parametrize(
        ("text", "expected_emo", "expected_cleaned"),
        [
            ("", None, ""),
            ("【傲娇】才不是因为喜欢你呢！", "tsundere", "才不是因为喜欢你呢！"),
            ("「【傲娇】才不是因为喜欢你呢！」", "tsundere", "「才不是因为喜欢你呢！」"),
            ("(happy) こんにちは！", "happy", "こんにちは！"),
            ("（害羞）あの……", "shy", "あの……"),
            ("[cool] くだらない。", "cool", "くだらない。"),
            ("【情绪：生气】别吵了！", "angry", "别吵了！"),
            ("*blushes* べ、別に！", "shy", "べ、別に！"),
            ("＊照れ＊ そんなことない", "shy", "そんなことない"),
            ("才不是因为喜欢你呢！【傲娇】", "tsundere", "才不是因为喜欢你呢！"),
            ("那个……【害羞】手をつないでもいい？", "shy", "那个……手をつないでもいい？"),
        ],
    )
    def test_extract_bracketed_emotion_variants(
        self, text: str, expected_emo: str | None, expected_cleaned: str
    ) -> None:
        emo, cleaned = extract_bracketed_emotion(text)
        assert emo == expected_emo
        assert cleaned == expected_cleaned

    @pytest.mark.parametrize(
        "text",
        [
            "（不开心）算了",
            "(not happy) whatever",
            "（一点也不害羞）哼",
            "(scaring) boo",
            "(uncaring) hmm",
            "(abnormal) weird",
            "(bartender) welcome",
            "【芳乃】早上好",
        ],
    )
    def test_extract_bracketed_emotion_ignores_negated_and_non_emotion(self, text: str) -> None:
        emo, cleaned = extract_bracketed_emotion(text)
        assert emo is None
        assert cleaned == text

    def test_strip_leading_emotion_tag_only_strips_square_and_lenticular_exact_tags(self) -> None:
        assert strip_leading_emotion_tag("【恥ずかしい】あの……") == ("shy", "あの……")
        assert strip_leading_emotion_tag("[happy] やった！") == ("happy", "やった！")
        assert strip_leading_emotion_tag("「【angry】うるさい！」") == ("angry", "「うるさい！」")
        # Parentheses are inner thoughts and must stay.
        assert strip_leading_emotion_tag("（寂しい…）") == (None, "（寂しい…）")
        # Non-emotion or substring-only tags must stay.
        assert strip_leading_emotion_tag("【芳乃】早上好") == (None, "【芳乃】早上好")
        assert strip_leading_emotion_tag("【really happy】hello") == (None, "【really happy】hello")

    def test_classify_emotion_priority_and_fallback(self) -> None:
        # Explicit emotion wins over text cues and maps aliases.
        assert classify_emotion("【生气】哼", "うるさい", explicit_emotion="开心") == "happy"
        assert classify_emotion("【生气】哼", explicit_emotion="  excited ") == "happy"
        # Invalid explicit emotion falls back to text cues.
        assert classify_emotion("（害羞）那个", explicit_emotion="unknown_mood") == "shy"
        # Keyword scan fallback.
        assert classify_emotion("真是拿你没办法", "") == "tsundere"
        # Default gentle fallback.
        assert classify_emotion("今天天气不错", "いい天気ですね") == "gentle"

    def test_detect_emotion_cue_returns_none_when_neutral(self) -> None:
        assert detect_emotion_cue("今天天气不错", "いい天気ですね") is None
        assert detect_emotion_cue("", "（照れ）えっと") == "shy"


class TestCharacterIdentity:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (None, UNBOUND_CHARACTER_ID),
            (0, UNBOUND_CHARACTER_ID),
            (-5, UNBOUND_CHARACTER_ID),
            ("abc", UNBOUND_CHARACTER_ID),
            ("0", UNBOUND_CHARACTER_ID),
            (7, 7),
            ("42", 42),
        ],
    )
    def test_memory_owner_id(self, raw: object, expected: int) -> None:
        assert memory_owner_id(raw) == expected

    def test_identity_key_normalizes_nfkc_case_and_whitespace(self) -> None:
        assert identity_key("  ＡＢＣ \t def ") == "abcdef"
        assert identity_key("ムラサメ") == identity_key("ﾑﾗｻﾒ")

    def test_own_voice_name_reserves_and_increments(self) -> None:
        taken = {identity_key("芳乃")}
        first = own_voice_name("芳乃", taken)
        second = own_voice_name("芳乃", taken)
        third = own_voice_name("芳乃", taken)
        assert first == "芳乃（自建）"
        assert second == "芳乃（自建2）"
        assert third == "芳乃（自建3）"
        assert identity_key(third) in taken

    def test_select_profile_ranking_and_ambiguity(self) -> None:
        rows = [
            {"id": 1, "name": "Yoshino(芳乃)"},
            {"id": 2, "name": "Yoshino"},
            {"id": 3, "name": "芳乃"},
        ]
        assert select_profile(rows, "芳乃", ["Yoshino"])["id"] == 3
        assert select_profile(rows[:2], "芳乃", ["Yoshino"])["id"] == 2
        assert select_profile(rows[:1], "芳乃", ["Yoshino"])["id"] == 1
        # Unknown parenthetical suffix is not a bilingual label.
        assert select_profile([{"id": 4, "name": "芳乃(新)"}], "芳乃", ["Yoshino"]) is None
        # Object attribute access works too.
        obj_row = SimpleNamespace(id=9, name="芳乃")
        assert select_profile([obj_row], "芳乃", []) is obj_row

        with pytest.raises(AmbiguousProfileName):
            select_profile([{"id": 1, "name": "芳乃"}, {"id": 2, "name": " 芳乃 "}], "芳乃", [])

    def test_character_index_resolution_and_conflicts(self) -> None:
        pkg_a = _make_pkg("pkg_a", "芳乃", ("Yoshino", "shared"))
        pkg_b = _make_pkg("pkg_b", "茉子", ("Mako", "shared"))
        pkg_invalid = _make_pkg("pkg_inv", "芳乃", ("InvalidAlias",), is_valid=False)
        index = CharacterIndex([pkg_a, pkg_b, pkg_invalid])

        assert index.resolve("pkg_a") is pkg_a
        assert index.resolve("芳乃") is pkg_a
        assert index.resolve("Yoshino(芳乃)") is pkg_a
        assert index.resolve("芳乃(未知)") is None
        assert not index.is_conflicting("芳乃(未知)")

        assert index.is_conflicting("shared")
        assert index.resolve("shared") is None
        assert index.is_conflicting("芳乃(茉子)")
        assert index.resolve("芳乃(茉子)") is None

        # Invalid package is still reachable by its own unique alias/id.
        assert index.resolve("InvalidAlias") is pkg_invalid

        with pytest.raises(DuplicateCharacterId):
            CharacterIndex([_make_pkg("dup", "A"), _make_pkg(" DUP ", "B")])

    def test_owned_package_and_resolve_profile_for_query(self) -> None:
        pkg = _make_pkg("pkg_yoshino", "芳乃", ("Yoshino",))
        index = CharacterIndex([pkg])
        manager = SimpleNamespace(
            resolve_identity=index.resolve,
            is_conflicting_identity=index.is_conflicting,
        )
        rows = [{"id": 1, "name": "Yoshino"}, {"id": 2, "name": "Other"}]

        assert owned_package_for_profile(rows[0], rows, manager) is pkg
        assert owned_package_for_profile(rows[1], rows, manager) is None
        assert owned_package_for_profile({"id": 3, "name": " "}, rows, manager) is None

        assert resolve_profile_for_query(rows, "   ", manager) == (None, None, False)
        matched, resolved_pkg, conflicting = resolve_profile_for_query(rows, "芳乃", manager)
        assert matched == rows[0]
        assert resolved_pkg is pkg
        assert conflicting is False

        with pytest.raises(AmbiguousProfileName):
            resolve_profile_for_query(
                [{"id": 1, "name": "芳乃"}, {"id": 2, "name": "芳乃"}],
                "芳乃",
                manager,
            )
