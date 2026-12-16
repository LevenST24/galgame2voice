"""
Dynamic TTS option parsing, JSON payload application, and fallback buffer
parsing helpers for StreamingBilingualParser.
"""

from typing import Any, Callable

from galgame2voice.services.emotion_classifier import (
    classify_emotion,
    detect_emotion_cue,
    extract_bracketed_emotion,
)
from galgame2voice.services.streaming_parser_text import (
    _RE_BOLD_SPAN,
    _normalize_valid_emotion,
    _trim_unclosed_sentence,
    extract_dynamic_tts_params,
    merge_adaptive_tts_options,
    resolve_fallback_bilingual_text,
)
from galgame2voice.utils.japanese_phonetics import extract_stage_directions_and_emotion
from galgame2voice.utils.prosody import clamp_dynamic_speed, clamp_dynamic_temperature
from galgame2voice.utils.text_splitter import split_japanese_sentences


def build_dynamic_tts_options(
    parser: Any,
    base_options: dict[str, Any] | None = None,
    adaptive_enabled: bool = True,
    sentence_text: str | None = None,
    emotion_override: str | None = None,
    *,
    strip_think_fn: Callable[[str], tuple[str, bool]],
) -> dict[str, Any]:
    """Merges base session TTS options with dynamic LLM parameters and adaptive prosody."""
    opts = dict(base_options or {})
    if "ai_adaptive_voice" in opts or not adaptive_enabled:
        opts["ai_adaptive_voice"] = bool(adaptive_enabled)
    if not adaptive_enabled:
        return opts

    has_dynamic_llm = any(
        v is not None
        for v in (
            parser.tts_speed, parser.tts_temperature, parser.tts_top_k,
            parser.tts_top_p, parser.tts_fragment_interval, parser.tts_emotion,
        )
    )
    has_explicit_emotion = bool(emotion_override or parser.tts_emotion or opts.get("emotion"))
    if not has_dynamic_llm and not has_explicit_emotion and not sentence_text and not parser.is_plain_text_fallback:
        return opts

    emo = emotion_override or parser.tts_emotion or opts.get("emotion")
    if not emo and sentence_text:
        _, text_emo = extract_stage_directions_and_emotion(sentence_text)
        emo = text_emo or emo
    effective_buf: str | None = None
    if not emo and parser.buffer:
        effective_buf, _ = strip_think_fn(parser.buffer)
        if effective_buf:
            _, text_emo = extract_stage_directions_and_emotion(effective_buf)
            emo = text_emo or emo
    emo = emo or parser.get_emotion()

    text_context = sentence_text or parser.japanese_extracted or parser.chinese_extracted
    if not text_context:
        if effective_buf is None:
            effective_buf, _ = strip_think_fn(parser.buffer)
        text_context = effective_buf
    user_options = (base_options or {}) if parser.line_scanner.format == "lines" else {}
    return merge_adaptive_tts_options(
        opts,
        text_context=text_context,
        emo=emo,
        user_options=user_options,
        tts_speed=parser.tts_speed,
        tts_temperature=parser.tts_temperature,
        tts_top_k=parser.tts_top_k,
        tts_top_p=parser.tts_top_p,
        tts_fragment_interval=parser.tts_fragment_interval,
    )


def parse_dynamic_tts_block(parser: Any, sanitized: str) -> None:
    """Extracts dynamic TTS parameters and emotion tags from regex matches in raw stream buffer."""
    params, tts_emotion, standalone_emotion = extract_dynamic_tts_params(sanitized)
    if "speed" in params:
        parser.tts_speed = params["speed"]
    if "temperature" in params:
        parser.tts_temperature = params["temperature"]
    if "top_k" in params:
        parser.tts_top_k = params["top_k"]
    if "top_p" in params:
        parser.tts_top_p = params["top_p"]
    if "fragment_interval" in params:
        parser.tts_fragment_interval = params["fragment_interval"]
    if params:
        parser.tts_params.update(params)
    if tts_emotion:
        parser.tts_emotion = tts_emotion
        parser.emotion_extracted = tts_emotion
        parser.tts_params["emotion"] = tts_emotion
    if standalone_emotion:
        parser.emotion_extracted = standalone_emotion


def consume_completed_lines(parser: Any, completed_lines: list[Any]) -> tuple[str, list[str]]:
    """Consumes completed LineScanner records and updates parser state."""
    if not parser._lines_started:
        parser._lines_started = True
        parser.chinese_extracted = ""
        parser.japanese_extracted = ""
        parser.is_plain_text_fallback = False
    delta = "".join(line.zh for line in completed_lines)
    parser.chinese_extracted += delta
    parser.japanese_extracted += "".join(line.ja for line in completed_lines)
    if parser.line_scanner.tts is not None:
        parser._apply_parsed_json_dict({"tts": parser.line_scanner.tts})
    elif not parser.emotion_extracted:
        for line in completed_lines:
            if line.emotion:
                parser.emotion_extracted = line.emotion
                break
    parser.emitted_chinese_len = len(parser.chinese_extracted)
    return delta, []


def apply_parsed_json_dict(parser: Any, parsed: dict[str, Any]) -> None:
    """Applies parsed JSON fields to extracted Chinese, Japanese, and TTS parameters."""
    if isinstance(parsed.get("chinese"), str):
        parser.chinese_extracted = parsed["chinese"]
    if isinstance(parsed.get("japanese"), str):
        parser.japanese_extracted = parsed["japanese"]
    if "emotion" in parsed:
        norm_e = _normalize_valid_emotion(parsed["emotion"])
        if norm_e:
            parser.emotion_extracted = norm_e
    if "tts" in parsed and isinstance(parsed["tts"], dict):
        t_dict = parsed["tts"]
        if "speed" in t_dict or "speed_factor" in t_dict:
            parser.tts_speed = clamp_dynamic_speed(t_dict.get("speed", t_dict.get("speed_factor")))
            parser.tts_params["speed"] = parser.tts_speed
        if "temp" in t_dict or "temperature" in t_dict:
            parser.tts_temperature = clamp_dynamic_temperature(t_dict.get("temp", t_dict.get("temperature")))
            parser.tts_params["temperature"] = parser.tts_params["temp"] = parser.tts_temperature
        if "emotion" in t_dict:
            norm_te = _normalize_valid_emotion(t_dict["emotion"])
            if norm_te:
                parser.tts_emotion = parser.emotion_extracted = parser.tts_params["emotion"] = norm_te


def apply_fallback_buffer_parsing(parser: Any, sanitized: str) -> None:
    """Extracts Chinese, Japanese, and TTS parameters using regex and heuristics on unclosed buffer."""
    parser._parse_dynamic_tts_block(sanitized)
    ch, ja, lead_emo, from_ch = resolve_fallback_bilingual_text(
        sanitized,
        chinese_extracted=parser.chinese_extracted,
        japanese_extracted=parser.japanese_extracted,
        emotion_extracted=parser.emotion_extracted,
        unlabeled_text_mode=parser._unlabeled_text_mode,
        emitted_japanese_len=parser.emitted_japanese_len,
    )
    parser.chinese_extracted = ch
    parser.japanese_extracted = ja
    if lead_emo:
        parser._set_lead_emotion(lead_emo)
    if from_ch:
        parser.japanese_from_chinese = True


def extract_trailing_bracketed_emotion(parser: Any) -> None:
    """Extracts and strips bracketed emotion from extracted Chinese or Japanese text if emotion is unset."""
    if parser.emotion_extracted:
        return
    lead_emo = None
    if parser.chinese_extracted:
        lead_emo, cl_ch = extract_bracketed_emotion(parser.chinese_extracted)
        if lead_emo and cl_ch:
            parser.chinese_extracted = cl_ch
            if parser.japanese_from_chinese:
                parser.japanese_extracted = cl_ch
    if not lead_emo and parser.japanese_extracted:
        lead_emo, cl_ja = extract_bracketed_emotion(parser.japanese_extracted)
        if lead_emo and cl_ja:
            parser.japanese_extracted = cl_ja
    if lead_emo:
        parser._set_lead_emotion(lead_emo)


def finalize_json_or_fallback(parser: Any, sanitized: str) -> tuple[str, str, list[str]]:
    """Finalizes non-lines JSON or fallback buffer and returns (zh, ja, remaining_sentences)."""
    parsed = parser._parse_json_payload(sanitized)
    if parsed is not None:
        parser._apply_parsed_json_dict(parsed)
    else:
        parser._apply_fallback_buffer_parsing(sanitized)

    parser._extract_trailing_bracketed_emotion()
    parser.emotion_extracted = classify_emotion(
        parser.chinese_extracted, parser.japanese_extracted, parser.emotion_extracted
    )

    remaining_sentences: list[str] = []
    if parser.japanese_extracted:
        remaining_sentences = parser._extract_new_ja_sentences(parser.japanese_extracted, is_closed=True)
        if parsed is None:
            parser.japanese_extracted = _RE_BOLD_SPAN.sub(r"\1", parser.japanese_extracted)

    from galgame2voice.services.chat_pipelines.line_scanner import show_asterisk_actions

    parser.chinese_extracted = show_asterisk_actions(parser.chinese_extracted)
    parser.japanese_extracted = show_asterisk_actions(parser.japanese_extracted)
    return parser.chinese_extracted, parser.japanese_extracted, remaining_sentences


def extract_new_ja_sentences(parser: Any, current_ja: str, is_closed: bool) -> list[str]:
    """Splits accumulated Japanese text into sentences and drains newly confirmed ones."""
    is_first = not parser.first_sentence_emitted
    all_sentences = split_japanese_sentences(current_ja, is_first_chunk=is_first)
    if not is_closed and not current_ja.rstrip(" \t\r").endswith("\n"):
        all_sentences = _trim_unclosed_sentence(all_sentences, is_first)
    return drain_new_ja_sentences(parser, all_sentences)


def drain_new_ja_sentences(parser: Any, confirmed_sentences: list[str]) -> list[str]:
    """Drain original sentence spans without joining away newline boundaries."""
    new_sentences = []
    search_from = 0
    for sentence in confirmed_sentences:
        start = parser.japanese_extracted.find(sentence, search_from)
        if start < 0:
            raise ValueError("Confirmed Japanese sentence has no source offset")
        end = start + len(sentence)
        search_from = end
        if end <= parser.emitted_japanese_len:
            continue
        remainder = parser.japanese_extracted[max(start, parser.emitted_japanese_len):end].strip()
        if remainder:
            new_sentences.append(remainder)
        parser.emitted_japanese_len = end
    if new_sentences:
        parser.first_sentence_emitted = True
    return new_sentences


def finalize_parser(
    parser: Any,
    *,
    strip_think_fn: Callable[..., tuple[str, bool]],
) -> tuple[str, str, list[str]]:
    """Flushes parser buffer at end of stream."""
    parser.is_thinking = False
    effective_buffer, is_inside_think = strip_think_fn(parser.buffer, is_final=True)
    if parser._scanner_deferred or parser._needs_effective_replay:
        parser._scanner_deferred = False
        parser._needs_effective_replay = False
        parser.line_scanner._reset_state()
        parser.line_scanner.feed(effective_buffer)

    scanned = parser.line_scanner.finish()
    if scanned.format == "lines":
        from galgame2voice.services.chat_pipelines.line_scanner import aggregate

        parser.lines_truncated = scanned.truncated
        parser.chinese_extracted, parser.japanese_extracted = aggregate(scanned.lines)
        if scanned.tts is not None:
            parser._apply_parsed_json_dict({"tts": scanned.tts})
        elif not parser.emotion_extracted:
            for line in scanned.lines:
                if line.emotion:
                    parser.emotion_extracted = line.emotion
                    break
        parser.emotion_extracted = parser.get_emotion()
        return parser.chinese_extracted, parser.japanese_extracted, []
    if is_inside_think or scanned.truncated:
        parser.lines_truncated = True

    sanitized = parser.clean_markdown_delimiters(effective_buffer).strip()
    if not sanitized:
        parser.chinese_extracted = parser.japanese_extracted = ""
        return "", "", []

    return finalize_json_or_fallback(parser, sanitized)


def build_normalized_lines(
    parser: Any, *, with_audio: bool = False, start_index: int = 0
) -> list[dict[str, Any]]:
    """Snapshot validated lines with server indexes and per-line emotion fallback."""
    result = []
    for index in range(start_index, len(parser.line_scanner.lines)):
        line = parser.line_scanner.lines[index]
        emotion = line.emotion or detect_emotion_cue(line.zh, line.ja) or parser.tts_emotion or "gentle"
        record = {
            "index": index, "zh": line.zh, "ja": line.ja,
            "emotion": emotion, "act": dict(line.act),
        }
        if with_audio:
            record["audio"] = {"status": "skipped", "chunks": []}
        result.append(record)
    return result
