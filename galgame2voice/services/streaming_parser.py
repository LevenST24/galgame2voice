"""
Streaming Bilingual Parser for galgame2voice.
Incremental state machine for parsing streaming LLM output tokens into
immediate Chinese delta text, dynamic voice prosody parameters, emotion state,
and completed Japanese sentence chunks.
"""

import logging
from typing import Any

from galgame2voice.services.emotion_classifier import (
    EMOTION_NAME_MAP,
    VALID_EMOTIONS,
    classify_emotion,
    extract_bracketed_emotion,
)
from galgame2voice.services.streaming_parser_json import (
    apply_fallback_buffer_parsing as _apply_fallback_buffer_parsing_impl,
    apply_parsed_json_dict as _apply_parsed_json_dict_impl,
    build_dynamic_tts_options as _build_dynamic_tts_options_impl,
    build_normalized_lines as _build_normalized_lines_impl,
    consume_completed_lines as _consume_completed_lines_impl,
    drain_new_ja_sentences as _drain_new_ja_sentences_impl,
    extract_new_ja_sentences as _extract_new_ja_sentences_impl,
    extract_trailing_bracketed_emotion as _extract_trailing_bracketed_emotion_impl,
    finalize_parser as _finalize_parser_impl,
    parse_dynamic_tts_block as _parse_dynamic_tts_block_impl,
)
from galgame2voice.services.streaming_parser_text import (
    CLAUSE_PUNCT_WITH_CLOSING, TERMINAL_PUNCT_WITH_CLOSING, TRAILING_PUNCT_AND_CLOSING,
    _RE_THINK_BLOCK_UNCLOSED, _before_japanese_label, _check_leading_think_open,
    _classify_reply_head, _extract_numeric_param, _fallback_sections, _has_unclosed_quote,
    _is_bracketed_japanese_line, _normalize_fallback_labels, _normalize_valid_emotion,
    _show_streaming_asterisk_actions, _strip_closed_think_blocks, _strip_streaming_bold,
    _strip_think_buffer as _strip_think_buffer_impl, _trim_partial_japanese_label,
    _trim_unclosed_sentence, _visible_fallback_chinese,
    clean_markdown_delimiters as _clean_markdown_delimiters, count_orphan_think_closes,
    extract_streaming_chinese_step, extract_streaming_japanese_step,
    parse_json_payload as _parse_json_payload_impl,
    strip_incomplete_escape as _strip_incomplete_escape_impl,
    unescape_json_string as _unescape_json_string_impl,
)
from galgame2voice.utils.japanese_phonetics import (
    STAGE_CUE_EXACT_SET, clean_japanese_parentheses, has_kana, is_chinese_voice_text,
)
from galgame2voice.utils.prosody import (
    calculate_adaptive_prosody, clamp_dynamic_fragment_interval, clamp_dynamic_speed,
    clamp_dynamic_temperature, clamp_dynamic_top_k, clamp_dynamic_top_p,
)
from galgame2voice.utils.text_splitter import (
    ends_inside_number, has_unclosed_cue_brackets, is_natural_clause_boundary,
    is_short_salutation,
)

logger = logging.getLogger("galgame2voice.services.streaming_parser")


def _strip_think_buffer(buffer: str, is_final: bool = False) -> tuple[str, bool, bool]:
    """Delegates to streaming_parser_text while preserving module-level monkeypatch hooks."""
    return _strip_think_buffer_impl(buffer, is_final=is_final, unclosed_pattern=_RE_THINK_BLOCK_UNCLOSED)


def _strip_and_check_think_buffer(buffer: str, is_final: bool = False) -> tuple[str, bool]:
    """Strips closed thinking blocks, orphaned close tags, and checks if inside/pending think."""
    effective, inside, _ = _strip_think_buffer(buffer, is_final)
    return effective, inside


class StreamingBilingualParser:
    """
    Incremental state machine for parsing streaming LLM output tokens into
    immediate Chinese delta text, emotion state, and completed Japanese sentence chunks.
    """

    def __init__(self, *, speaker_name: str | None = None):
        from galgame2voice.services.chat_pipelines.line_scanner import LineScanner

        self.line_scanner = LineScanner(speaker_name=speaker_name)
        self._lines_started = False
        self.lines_truncated = False
        self.buffer: str = ""
        self._think_frozen: tuple[str, bool] | None = None
        self._orphan_close_count: int = 0
        self.reply_generation: int = 0
        self._started_with_open_think: bool | None = None
        self._scanner_deferred: bool = False
        self._needs_effective_replay: bool = False
        self.is_thinking: bool = False
        self.chinese_extracted: str = ""
        self.japanese_extracted: str = ""
        self.emotion_extracted: str = ""
        self.emitted_chinese_len: int = 0
        self.emitted_japanese_len: int = 0
        self.first_sentence_emitted: bool = False
        self.is_plain_text_fallback: bool = False
        self.japanese_from_chinese: bool = False
        self._unlabeled_text_mode: bool = False
        self._chinese_separator: str = ""
        self.tts_speed: float | None = None
        self.tts_temperature: float | None = None
        self.tts_top_k: int | None = None
        self.tts_top_p: float | None = None
        self.tts_fragment_interval: float | None = None
        self.tts_emotion: str | None = None
        self.tts_params: dict[str, Any] = {}

    def _advance_chinese(self, current_ch: str) -> str:
        """Updates extracted Chinese buffer and returns new incremental delta text."""
        new_delta = ""
        if len(current_ch) > self.emitted_chinese_len:
            new_delta = self._chinese_separator + current_ch[self.emitted_chinese_len:]
            self._chinese_separator = ""
            self.emitted_chinese_len = len(current_ch)
        self.chinese_extracted = current_ch
        return new_delta

    def _leave_unlabeled_text_mode(self) -> None:
        """Restarts Chinese cursor when a streamed preamble gives way to structured fields."""
        if not self._unlabeled_text_mode:
            return
        self._unlabeled_text_mode = False
        self.is_plain_text_fallback = False
        if self.emitted_chinese_len:
            self._chinese_separator = "\n"
        self.emitted_chinese_len = 0
        self.chinese_extracted = ""

    def _set_lead_emotion(self, emo: str) -> None:
        """Sets lead extracted emotion and defaults TTS emotion parameter if unset."""
        self.emotion_extracted = emo
        if self.tts_emotion is None:
            self.tts_emotion = emo
            self.tts_params["emotion"] = emo

    def clean_markdown_delimiters(self, text: str) -> str:
        return _clean_markdown_delimiters(text)

    def _strip_incomplete_escape(self, s: str) -> str:
        return _strip_incomplete_escape_impl(s)

    def _unescape_json_string(self, raw_str: str) -> str:
        return _unescape_json_string_impl(raw_str)

    def get_emotion(self) -> str:
        return classify_emotion(self.chinese_extracted, self.japanese_extracted, self.emotion_extracted)

    def get_dynamic_tts_options(
        self,
        base_options: dict[str, Any] | None = None,
        adaptive_enabled: bool = True,
        sentence_text: str | None = None,
        emotion_override: str | None = None,
    ) -> dict[str, Any]:
        """Merges base session TTS options with dynamic LLM parameters and adaptive prosody."""
        return _build_dynamic_tts_options_impl(
            self,
            base_options=base_options,
            adaptive_enabled=adaptive_enabled,
            sentence_text=sentence_text,
            emotion_override=emotion_override,
            strip_think_fn=_strip_and_check_think_buffer,
        )

    def _parse_dynamic_tts_block(self, sanitized: str) -> None:
        _parse_dynamic_tts_block_impl(self, sanitized)

    def _consume_completed_lines(self, completed_lines: list[Any]) -> tuple[str, list[str]]:
        return _consume_completed_lines_impl(self, completed_lines)

    def _reset_after_orphan_close(self) -> None:
        """Discards any buffered state accumulated before an unmatched closing reasoning tag."""
        self.reply_generation += 1
        self._scanner_deferred = False
        self._needs_effective_replay = True
        self._think_frozen = None
        self.line_scanner._reset_state()
        self._lines_started = False
        self.chinese_extracted = self.japanese_extracted = self.emotion_extracted = ""
        self.emitted_chinese_len = self.emitted_japanese_len = 0
        self.first_sentence_emitted = self._unlabeled_text_mode = self.is_plain_text_fallback = False
        self._chinese_separator = ""

    def feed_chunk(self, chunk: str) -> tuple[str, list[str]]:
        """Feeds an incoming stream token chunk and returns (new_chinese_delta, new_japanese_sentences)."""
        if not chunk:
            return "", []

        self.buffer += chunk
        if self._started_with_open_think is None:
            self._started_with_open_think = _check_leading_think_open(self.buffer.lstrip())

        orphan_reset = False
        if self._lines_started and self.line_scanner.format == "lines":
            resets_before = self.line_scanner.orphan_resets
            completed_lines = self.line_scanner.feed(chunk)
            if self.line_scanner.orphan_resets == resets_before and self.line_scanner.format == "lines":
                self.is_thinking = False
                return self._consume_completed_lines(completed_lines)
            orphan_reset = True

        if ">" in chunk and "</" in self.buffer:
            new_orphan_count = count_orphan_think_closes(self.buffer, unclosed_pattern=_RE_THINK_BLOCK_UNCLOSED)
            if new_orphan_count > self._orphan_close_count:
                self._orphan_close_count = new_orphan_count
                orphan_reset = True

        if orphan_reset:
            self._reset_after_orphan_close()

        if self._scanner_deferred and ">" not in chunk:
            self.is_thinking = True
            return "", []

        if self._think_frozen is not None and ">" not in chunk:
            effective_buffer, is_inside_think = self._think_frozen
        else:
            effective_buffer, is_inside_think, frozen = _strip_think_buffer(self.buffer)
            self._think_frozen = (effective_buffer, is_inside_think) if frozen else None

        if is_inside_think and not effective_buffer.strip():
            self.is_thinking = True
            if not (self._scanner_deferred or self._needs_effective_replay):
                self.line_scanner.feed(chunk)
            return "", []

        head = _classify_reply_head(effective_buffer)
        if head == "wait":
            self.is_thinking = False
            self._needs_effective_replay = True
            return "", []
        if head == "prose" and not (self._started_with_open_think is True and self._orphan_close_count == 0):
            self._scanner_deferred = True
            self._needs_effective_replay = True
            self.is_thinking = True
            return "", []

        self.is_thinking = False
        if self._scanner_deferred or self._needs_effective_replay:
            self._scanner_deferred = False
            self._needs_effective_replay = False
            self.line_scanner._reset_state()
            completed_lines = self.line_scanner.feed(effective_buffer)
        else:
            completed_lines = self.line_scanner.feed(chunk)

        if self.line_scanner.format == "lines":
            return self._consume_completed_lines(completed_lines)

        sanitized = self.clean_markdown_delimiters(effective_buffer)
        labelled = _normalize_fallback_labels(sanitized)
        self._parse_dynamic_tts_block(sanitized)

        new_chinese_delta = ""
        current_ch, leave_unlabeled, set_fallback, enter_unlabeled = extract_streaming_chinese_step(
            sanitized,
            labelled,
            is_inside_think=is_inside_think,
            unlabeled_text_mode=self._unlabeled_text_mode,
            chinese_extracted=self.chinese_extracted,
        )
        if leave_unlabeled:
            self._leave_unlabeled_text_mode()
        if enter_unlabeled:
            self._unlabeled_text_mode = True
        if set_fallback:
            self.is_plain_text_fallback = True
        if current_ch is not None:
            new_chinese_delta = self._advance_chinese(current_ch)

        if not self.emotion_extracted:
            lead_emo = None
            if self.chinese_extracted:
                lead_emo, _ = extract_bracketed_emotion(self.chinese_extracted)
            if not lead_emo and self.japanese_extracted:
                lead_emo, _ = extract_bracketed_emotion(self.japanese_extracted)
            if lead_emo:
                self._set_lead_emotion(lead_emo)

        new_sentences: list[str] = []
        current_ja, is_ja_closed, check_ja_emo = extract_streaming_japanese_step(
            sanitized, labelled, is_plain_text_fallback=self.is_plain_text_fallback
        )
        if current_ja is not None:
            self.japanese_extracted = current_ja
            if check_ja_emo and not self.emotion_extracted:
                lead_emo_ja, _ = extract_bracketed_emotion(self.japanese_extracted)
                if lead_emo_ja:
                    self._set_lead_emotion(lead_emo_ja)
            new_sentences = self._extract_new_ja_sentences(current_ja, is_closed=is_ja_closed)

        return new_chinese_delta, new_sentences

    def _extract_new_ja_sentences(self, current_ja: str, is_closed: bool) -> list[str]:
        return _extract_new_ja_sentences_impl(self, current_ja, is_closed)

    def _drain_new_ja_sentences(self, confirmed_sentences: list[str]) -> list[str]:
        return _drain_new_ja_sentences_impl(self, confirmed_sentences)

    @staticmethod
    def _parse_json_payload(sanitized: str) -> dict[str, Any] | None:
        return _parse_json_payload_impl(sanitized)

    def _apply_parsed_json_dict(self, parsed: dict[str, Any]) -> None:
        _apply_parsed_json_dict_impl(self, parsed)

    def _apply_fallback_buffer_parsing(self, sanitized: str) -> None:
        _apply_fallback_buffer_parsing_impl(self, sanitized)

    def voice_text_lang(self, sentence: str) -> str | None:
        """The engine language for a sentence that is not Japanese, else None for the voice's own."""
        if has_kana(clean_japanese_parentheses(sentence)):
            return None
        if (
            self.japanese_from_chinese
            or is_chinese_voice_text(sentence)
            or is_chinese_voice_text(self.japanese_extracted)
        ):
            return "zh"
        return None

    def _extract_trailing_bracketed_emotion(self) -> None:
        _extract_trailing_bracketed_emotion_impl(self)

    def finalize(self) -> tuple[str, str, list[str]]:
        """Flushes parser buffer at end of stream."""
        return _finalize_parser_impl(self, strip_think_fn=_strip_and_check_think_buffer)

    def normalized_lines(self, *, with_audio: bool = False, start_index: int = 0) -> list[dict[str, Any]]:
        """Snapshot validated lines with server indexes and per-line emotion fallback."""
        return _build_normalized_lines_impl(self, with_audio=with_audio, start_index=start_index)


__all__ = [
    "StreamingBilingualParser", "EMOTION_NAME_MAP", "VALID_EMOTIONS", "STAGE_CUE_EXACT_SET",
    "TERMINAL_PUNCT_WITH_CLOSING", "CLAUSE_PUNCT_WITH_CLOSING", "TRAILING_PUNCT_AND_CLOSING",
    "calculate_adaptive_prosody", "clamp_dynamic_fragment_interval", "clamp_dynamic_speed",
    "clamp_dynamic_temperature", "clamp_dynamic_top_k", "clamp_dynamic_top_p",
    "ends_inside_number", "has_unclosed_cue_brackets", "is_natural_clause_boundary", "is_short_salutation",
    "_normalize_fallback_labels", "_strip_closed_think_blocks", "_check_leading_think_open",
    "_classify_reply_head", "_strip_and_check_think_buffer", "_strip_think_buffer",
    "_extract_numeric_param", "_has_unclosed_quote", "_trim_unclosed_sentence",
    "_normalize_valid_emotion", "_fallback_sections", "_before_japanese_label",
    "_trim_partial_japanese_label", "_strip_streaming_bold", "_show_streaming_asterisk_actions",
    "_is_bracketed_japanese_line", "_visible_fallback_chinese", "_RE_THINK_BLOCK_UNCLOSED",
]
