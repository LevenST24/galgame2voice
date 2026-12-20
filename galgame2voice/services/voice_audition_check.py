"""
Static reference-audio diagnostics for the per-emotion voice audition bench.

Inspects package manifests and custom voice profiles strictly on disk without
contacting the GPT-SoVITS engine, reporting blocking issues and advisory speech-rate
mismatch warnings.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from pathlib import Path
from typing import Any

from galgame2voice.schemas.character_manifest import (
    CharacterManifest,
    SOVITS_LANGUAGES,
    read_manifest_text,
)
from galgame2voice.services.character_identity import identity_key, owned_package_for_profile
from galgame2voice.services.character_manager import MAX_REFERENCE_AUDIO_BYTES
from galgame2voice.services.character_package import CharacterPackage
from galgame2voice.services.tts_service import TtsService
from galgame2voice.utils.audio_spec import (
    REFERENCE_AUDIO_MAX_SECONDS,
    REFERENCE_AUDIO_MIN_SECONDS,
)
from galgame2voice.utils.path_guard import contains_traversal_payload, resolve_explicit_audio_path

logger = logging.getLogger("galgame2voice.services.voice_audition")

BLOCKING_ISSUE_CODES = frozenset({
    "missing",
    "unreadable",
    "too_short",
    "too_long",
    "text_empty",
})

# Conservative speech-rate bounds (effective spoken characters per second, after stripping
# whitespace, punctuation, symbols, and control chars) used to flag text_mismatch_suspect.
#
# Rationale (prefer false negatives over false positives; this is an advisory warning only):
# - Chinese (zh / yue): conversational speech is ~3.5-5.5 chars/s. Allowing dramatic pauses
#   or leading/trailing silence in a 3-10 s Galgame clip gives a safe lower bound of 0.8 chars/s,
#   and fast excited delivery gives a safe upper bound of 12.0 chars/s.
# - Japanese (ja): written Japanese mixes kanji (often 1.5-2.5 morae per char) and kana
#   (1 mora per char), averaging ~3.5-7.0 chars/s. Kanji-heavy slow phrases can drop below
#   1.0 char/s (safe lower bound: 0.7 chars/s), while fast kana-heavy lines can reach ~11 chars/s
#   (safe upper bound: 14.0 chars/s).
# - English (en): counted in alphabetic letters (~4.5-5 letters/word). Normal speech is
#   ~2-4 words/s (~9-20 letters/s); slow emotional speech with pauses can be ~2-4 letters/s
#   (safe lower bound: 2.0 chars/s), fast speech up to ~28 letters/s (safe upper bound: 32.0 chars/s).
SPEECH_RATE_BOUNDS: dict[str, tuple[float, float]] = {
    "zh": (0.8, 12.0),
    "ja": (0.7, 14.0),
    "en": (2.0, 32.0),
}

_LANG_ALIASES = {
    "jp": "ja", "japanese": "ja", "日文": "ja", "日语": "ja", "all_ja": "ja",
    "cn": "zh", "zh-cn": "zh", "chinese": "zh", "中文": "zh", "all_zh": "zh",
    "yue": "zh", "all_yue": "zh",
    "english": "en", "英文": "en", "英语": "en",
}

_HAS_CJK_KANA_HANGUL_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")


def normalize_lang(value: Any, default: str = "ja") -> str:
    raw = str(value or "").strip().lower()
    if not raw:
        return default
    mapped = _LANG_ALIASES.get(raw, raw)
    return mapped if mapped in SOVITS_LANGUAGES else default


def ui_lang_bucket(value: Any) -> str:
    norm = normalize_lang(value, default="ja")
    if norm in ("zh", "yue", "all_zh", "all_yue"):
        return "zh"
    if norm == "en":
        return "en"
    return "ja"


def _count_spoken_chars(text: str) -> tuple[int, bool]:
    spoken = [ch for ch in text if not ch.isspace() and unicodedata.category(ch)[0] in ("L", "N")]
    return len(spoken), bool(_HAS_CJK_KANA_HANGUL_RE.search("".join(spoken)))


def _speech_rate_bounds(lang: str, has_cjk: bool) -> tuple[float, float]:
    if lang in ("auto", "auto_yue", "ko", "all_ko"):
        return SPEECH_RATE_BOUNDS["ja"] if has_cjk else SPEECH_RATE_BOUNDS["en"]
    return SPEECH_RATE_BOUNDS.get(ui_lang_bucket(lang), SPEECH_RATE_BOUNDS["ja"] if has_cjk else SPEECH_RATE_BOUNDS["en"])


def _issue(code: str, label: str, message: str, *, severity: str = "error") -> dict[str, str]:
    return {"code": code, "severity": severity, "label": label, "message": message}


def evaluate_reference_entry(
    *,
    emotion: str,
    description: str,
    audio_display: str,
    resolved_audio: Path | None,
    lang: str,
    text: str,
    path_invalid: bool = False,
) -> dict[str, Any]:
    """Runs static checks on one reference audio entry without touching the TTS engine."""
    issues: list[dict[str, str]] = []
    duration_s: float | None = None

    if path_invalid or not audio_display:
        issues.append(_issue("missing", "缺失", "参考音频路径无效或缺失，无法试听。"))
    elif resolved_audio is None or not resolved_audio.is_file():
        issues.append(_issue("missing", "缺失", f"参考音频文件不存在（{audio_display}），无法试听。"))
    else:
        try:
            too_large = resolved_audio.stat().st_size > MAX_REFERENCE_AUDIO_BYTES
        except OSError:
            too_large = False
        dur = None if too_large else TtsService.get_audio_duration(resolved_audio)
        if dur is None:
            issues.append(_issue("unreadable", "无法读取", "无法读取参考音频时长（格式不受支持、文件损坏或过大），无法试听。"))
        else:
            duration_s = round(dur, 2)
            if dur < REFERENCE_AUDIO_MIN_SECONDS:
                issues.append(_issue(
                    "too_short", "太短",
                    f"参考音频时长 {dur:.1f} 秒，短于 {REFERENCE_AUDIO_MIN_SECONDS:g} 秒，GPT-SoVITS 引擎会拒绝。",
                ))
            elif dur > REFERENCE_AUDIO_MAX_SECONDS:
                issues.append(_issue(
                    "too_long", "太长",
                    f"参考音频时长 {dur:.1f} 秒，长于 {REFERENCE_AUDIO_MAX_SECONDS:g} 秒，GPT-SoVITS 引擎会拒绝。",
                ))

    stripped_text = text.strip()
    if not stripped_text:
        issues.append(_issue("text_empty", "文本为空", "参考文本为空，语音引擎需要对照文本才能正常合成。"))
    elif duration_s is not None and duration_s > 0:
        spoken_count, has_cjk = _count_spoken_chars(stripped_text)
        min_rate, max_rate = _speech_rate_bounds(lang, has_cjk)
        rate = spoken_count / duration_s
        if spoken_count == 0:
            issues.append(_issue(
                "text_mismatch_suspect", "可能不符",
                "参考文本仅包含标点或符号，与音频内容可能不符（仅供参考）。",
                severity="warning",
            ))
        elif rate < min_rate or rate > max_rate:
            hint = "文本可能偏短或与音频不符" if rate < min_rate else "文本可能偏长或与音频不符"
            issues.append(_issue(
                "text_mismatch_suspect", "可能不符",
                f"参考文本有效字数 {spoken_count} 字、音频长 {duration_s:.1f} 秒（约 {rate:.1f} 字/秒），{hint}（仅供参考）。",
                severity="warning",
            ))

    return {
        "emotion": emotion,
        "description": description,
        "audio": audio_display,
        "lang": lang,
        "text": text,
        "duration_s": duration_s,
        "playable": not any(item["code"] in BLOCKING_ISSUE_CODES for item in issues),
        "issues": issues,
        "_resolved_audio_path": str(resolved_audio.resolve()) if resolved_audio and resolved_audio.is_file() else None,
    }


def find_package_folder_for_profile(prof: Any, profiles: list[Any], char_mgr: Any) -> tuple[CharacterPackage | None, Path | None]:
    """Finds the character package (including partially invalid packages) owned by ``prof``."""
    char_mgr._ensure_discovered()
    pkg = owned_package_for_profile(prof, profiles, char_mgr)
    if pkg is not None:
        return pkg, Path(pkg.folder)

    target_pkg_id = identity_key(str(prof.package_id or ""))
    target_name = identity_key(str(prof.name or ""))
    chars_dir = Path(char_mgr.characters_dir)
    if not chars_dir.is_dir():
        return None, None

    for folder in sorted(chars_dir.iterdir(), key=lambda p: p.name):
        manifest_path = folder / "manifest.json"
        if not folder.is_dir() or not manifest_path.is_file():
            continue
        try:
            raw = json.loads(read_manifest_text(manifest_path))
        except Exception:
            continue
        if not isinstance(raw, dict):
            continue
        raw_id = identity_key(str(raw.get("id") or ""))
        raw_name = identity_key(str(raw.get("name") or ""))
        matched = bool(target_pkg_id and raw_id == target_pkg_id)
        if not matched and not target_pkg_id and target_name and raw_name == target_name:
            matched = not any(
                p.id != prof.id and identity_key(str(getattr(p, "package_id", "") or "")) == raw_id
                for p in profiles
            )
        if matched:
            dummy = CharacterPackage(
                folder_path=folder,
                manifest=CharacterManifest(
                    id=str(raw.get("id") or folder.name),
                    name=str(raw.get("name") or prof.name),
                ),
            )
            return dummy, folder
    return None, None


def inspect_package_emotions(pkg: CharacterPackage, folder: Path, prof: Any) -> tuple[list[dict[str, Any]], str]:
    """Reads manifest.json leniently so broken/empty-text emotions are still diagnosed."""
    manifest_path = folder / "manifest.json"
    raw_emotions: dict[str, Any] = {}
    default_emotion = ""
    if manifest_path.is_file():
        try:
            raw = json.loads(read_manifest_text(manifest_path))
            if isinstance(raw, dict):
                if isinstance(raw.get("emotions"), dict):
                    raw_emotions = raw["emotions"]
                default_emotion = str(raw.get("default_emotion") or "").strip()
        except Exception as exc:
            logger.debug("Failed reading raw manifest for audition inspection (%s): %s", folder, exc)

    if not raw_emotions and getattr(pkg, "manifest", None) and pkg.manifest.emotions:
        raw_emotions = {
            k: {"audio": v.audio, "text": v.text, "lang": v.lang, "description": v.description or ""}
            for k, v in pkg.manifest.emotions.items()
        }
        default_emotion = str(getattr(pkg.manifest, "default_emotion", "") or "").strip()

    fallback_lang = normalize_lang(prof.prompt_lang, "ja")
    entries: list[dict[str, Any]] = []
    for emo_key, emo_val in raw_emotions.items():
        if not isinstance(emo_val, dict):
            continue
        audio_raw = str(emo_val.get("audio") or "").strip().replace("\\", "/")
        path_invalid = bool(audio_raw and contains_traversal_payload(audio_raw))
        resolved_audio = pkg.find_audio_path(audio_raw)[0] if (audio_raw and not path_invalid) else None
        entries.append(evaluate_reference_entry(
            emotion=str(emo_key),
            description=str(emo_val.get("description") or "").strip(),
            audio_display=audio_raw,
            resolved_audio=resolved_audio,
            lang=normalize_lang(emo_val.get("lang"), default=fallback_lang),
            text=str(emo_val.get("text") or ""),
            path_invalid=path_invalid,
        ))

    default_lang_raw = prof.prompt_lang or "ja"
    if entries:
        matched_default = next(
            (e for e in entries if default_emotion and e["emotion"].lower() == default_emotion.lower()),
            entries[0],
        )
        default_lang_raw = matched_default["lang"]
    return entries, ui_lang_bucket(default_lang_raw)


def inspect_custom_voice(prof: Any) -> tuple[list[dict[str, Any]], str]:
    audio_raw = str(prof.ref_audio_path or "").strip().replace("\\", "/")
    path_invalid = bool(audio_raw and contains_traversal_payload(audio_raw))
    resolved_audio = None if (not audio_raw or path_invalid) else resolve_explicit_audio_path(audio_raw, None)
    lang = normalize_lang(prof.prompt_lang, default="ja")
    entry = evaluate_reference_entry(
        emotion="default",
        description="自定义参考音频",
        audio_display=audio_raw,
        resolved_audio=resolved_audio,
        lang=lang,
        text=str(prof.prompt_text or ""),
        path_invalid=path_invalid,
    )
    return [entry], ui_lang_bucket(lang)
