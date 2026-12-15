"""
TTS request preparation, voice-profile resolution, and audio-duration helpers.
Extracted from TtsService to keep tts_service.py focused on synthesis coordination.
"""

import logging
from pathlib import Path
from typing import Any, Awaitable, Callable

from galgame2voice.services.audio_identity import VoicePreparation, bind_audio_options
from galgame2voice.services.character_identity import AmbiguousProfileName
from galgame2voice.services.gpt_sovits_client import GptSovitsClient, normalize_japanese_for_tts
from galgame2voice.services.tts_options import resolve_default_text_split_method
from galgame2voice.services.voice_resolver import VoiceContextChangedError, VoiceContextUnavailableError
from galgame2voice.utils.audio_spec import (
    REFERENCE_AUDIO_MAX_SECONDS,
    REFERENCE_AUDIO_MIN_SECONDS,
    async_probe_audio_duration_seconds,
)
from galgame2voice.utils.path_guard import resolve_existing_audio_path, resolve_explicit_audio_path
from galgame2voice.utils.prosody import (
    calculate_adaptive_prosody,
    clamp_dynamic_batch_size,
    clamp_dynamic_fragment_interval,
    clamp_dynamic_speed,
    clamp_dynamic_temperature,
    clamp_dynamic_top_k,
    clamp_dynamic_top_p,
)

logger = logging.getLogger("galgame2voice.services.tts_service")


class VoiceReferenceMissingError(ValueError):
    """A resolved voice has no reference audio and must not borrow another voice."""


class VoiceProfileMissingError(ValueError):
    """An explicitly selected voice profile no longer exists."""


class VoiceModelMissingError(ValueError):
    """A resolved voice lacks weights and cannot use an unrelated engine model."""


def _require_voice_reference(opts: dict[str, Any]) -> None:
    if not opts.get("ref_audio_path"):
        raise VoiceReferenceMissingError(
            "当前音色缺少参考音频，请在设置中心的角色与会话中重新选择音色，"
            "或创建包含参考音频的自定义音色。"
        )


def _require_voice_models(opts: dict[str, Any]) -> None:
    for field in ("gpt_weights_path", "sovits_weights_path"):
        value = opts.get(field)
        if not isinstance(value, (str, Path)) or not str(value).strip():
            raise VoiceModelMissingError(
                "当前音色缺少 GPT 或 SoVITS 模型权重，请在「设置中心 → 角色与会话」重新选择角色包的音色、"
                "点「导入角色包」重新导入完整角色包，或用「＋ 新建自定义音色」重新创建。"
            )


async def async_get_audio_duration(path: str | Path | None) -> float | None:
    """
    Safely inspects and measures reference audio duration asynchronously.
    Returns float duration, or None if file is missing, unreadable, or invalid.
    Uses AudioSpecCache to bypass disk inspection when audio files have not changed,
    and delegates file inspection to asyncio.to_thread() so the main asyncio event
    loop is never blocked.
    """
    if not path:
        return None
    try:
        p = resolve_existing_audio_path(path)
        if p is None or not p.is_file():
            return None
        return await async_probe_audio_duration_seconds(p)
    except Exception:
        return None


async def resolve_fallback_ref_audio(
    opts: dict[str, Any],
    fallback_ref_audio: str | None,
    fallback_prompt_text: str | None,
    fallback_prompt_lang: str | None,
    pkg: Any | None = None,
    duration_fn: Callable[[str | Path | None], Awaitable[float | None]] = async_get_audio_duration,
) -> None:
    """Validates user-provided reference audio or falls back to profile default reference."""
    user_ref = opts.get("ref_audio_path") or opts.get("refer_audio_path")
    if user_ref:
        resolved_file = resolve_explicit_audio_path(user_ref, pkg, exclude_packages_when_unowned=True)
        dur = await duration_fn(resolved_file) if resolved_file is not None else None
        needs_fallback = False
        if dur is not None and not (REFERENCE_AUDIO_MIN_SECONDS <= dur <= REFERENCE_AUDIO_MAX_SECONDS):
            needs_fallback = True

        if needs_fallback:
            logger.warning(
                "Reference audio '%s' is invalid (exists: True, duration: %s, required: [3.0, 10.0]s). "
                "Falling back to default reference audio: %s",
                user_ref, dur, fallback_ref_audio,
            )
            opts["ref_audio_path"] = str(fallback_ref_audio) if fallback_ref_audio else ""
            opts["prompt_text"] = fallback_prompt_text
            opts["prompt_lang"] = fallback_prompt_lang
        else:
            if resolved_file is not None:
                opts["ref_audio_path"] = str(resolved_file.resolve())
                if "refer_audio_path" in opts:
                    opts["refer_audio_path"] = opts["ref_audio_path"]
            if "prompt_text" not in opts and not opts.get("refer_text"):
                # Fill an omitted transcript from this same resolved profile,
                # not from whatever voice happens to be loaded in the engine.
                opts["prompt_text"] = fallback_prompt_text
    else:
        opts["ref_audio_path"] = str(fallback_ref_audio) if fallback_ref_audio else ""
        opts.setdefault("prompt_text", fallback_prompt_text)
        if not opts.get("prompt_lang"):
            opts["prompt_lang"] = fallback_prompt_lang


async def populate_voice_profile_opts(
    opts: dict[str, Any],
    *,
    client: GptSovitsClient,
    db_path: str | None = None,
    duration_fn: Callable[[str | Path | None], Awaitable[float | None]] = async_get_audio_duration,
) -> dict[str, Any]:
    """Auto-populates active voice profile parameters, applying dynamic emotion reference audios if available."""
    # Preserve explicit aliases before defaults from the profile are added.
    for canonical, aliases in (
        ("ref_audio_path", ("refer_audio_path",)),
        ("prompt_text", ("refer_text",)),
        ("prompt_lang", ("prompt_language", "refer_language")),
        ("text_lang", ("text_language",)),
    ):
        should_merge_alias = (
            (canonical not in opts or opts[canonical] is None)
            if canonical == "prompt_text"
            else not opts.get(canonical)
        )
        if should_merge_alias:
            for alias in aliases:
                if opts.get(alias):
                    opts[canonical] = opts[alias]
                    break
    # A pre-resolved reference is not necessarily a pre-resolved model.
    has_selector = bool(opts.get("voice_profile_id") or opts.get("character_name"))
    has_models = "gpt_weights_path" in opts and "sovits_weights_path" in opts
    opts.pop("_audio_identity", None)
    opts.pop("_voice_preparation", None)
    resolved_name = None
    if opts.get("_pre_resolved") and (has_models or not has_selector):
        if has_selector:
            _require_voice_reference(opts)
            _require_voice_models(opts)
        return await bind_audio_options(opts, client)

    # If user explicitly supplied all required reference audio options and no adaptive emotion override is needed,
    # completely bypass SQLite to keep the TTS critical path in-memory (TTFA < 1s).
    has_full_ref = bool(
        opts.get("ref_audio_path")
        and opts.get("prompt_text")
        and opts.get("prompt_lang")
    )
    ai_adaptive = opts.get("ai_adaptive_voice", opts.get("aiAdaptiveVoice", True))
    emotion = opts.get("emotion")
    if has_full_ref and not has_selector and not (ai_adaptive and emotion):
        return await bind_audio_options(opts, client)

    try:
        # Only implicit/default voice resolution is best-effort. An explicit
        # selector must never silently borrow the engine's current voice.
        from galgame2voice.services.voice_resolver import get_voice_resolver
        resolver = get_voice_resolver()

        prof_id = opts.get("voice_profile_id")
        char_name_opt = opts.get("character_name")
        ctx = await resolver.resolve_context(
            db_path=db_path,
            profile_id=int(prof_id) if prof_id is not None else None,
            character_name=str(char_name_opt) if char_name_opt else None,
        )

        if ctx is None and has_selector:
            raise VoiceProfileMissingError("所选音色已不存在，请在角色与会话中重新选择音色。")

        if ctx:
            opts.setdefault("voice_profile_id", ctx.profile_id or 1)
            opts.setdefault("gpt_weights_path", ctx.gpt_weights_path)
            opts.setdefault("sovits_weights_path", ctx.sovits_weights_path)
            if not opts.get("prompt_lang"):
                opts["prompt_lang"] = ctx.prompt_lang
            if not opts.get("text_lang"):
                opts["text_lang"] = ctx.text_lang

            fallback_ref_audio = str(ctx.ref_audio_path) if ctx.ref_audio_path is not None else None
            fallback_prompt_text = ctx.prompt_text
            fallback_prompt_lang = ctx.prompt_lang

            # An empty transcript in a resolved profile is still part of
            # that profile; do not borrow the engine's previous voice text.
            if opts.get("prompt_text") is None and opts.get("refer_text") is None:
                opts["prompt_text"] = fallback_prompt_text or ""
            opts["_profile_prompt_resolved"] = True

            resolved_emo = ctx.get_emotion_ref(str(emotion)) if (ai_adaptive and emotion) else None
            if resolved_emo:
                opts["ref_audio_path"] = str(resolved_emo["ref_audio_path"]) if resolved_emo.get("ref_audio_path") else ""
                opts["prompt_text"] = resolved_emo["prompt_text"]
                opts["prompt_lang"] = resolved_emo["prompt_lang"]
            else:
                from galgame2voice.services.character_manager import get_character_manager
                mgr = get_character_manager()
                ctx_name = getattr(ctx, "name", None)
                pkg = mgr.get_character(ctx_name) if (ctx and isinstance(ctx_name, str) and ctx_name.strip()) else None
                await resolve_fallback_ref_audio(
                    opts=opts,
                    fallback_ref_audio=fallback_ref_audio,
                    fallback_prompt_text=fallback_prompt_text,
                    fallback_prompt_lang=fallback_prompt_lang,
                    pkg=pkg,
                    duration_fn=duration_fn,
                )
            _require_voice_reference(opts)
            # A selected profile must not borrow either model from the
            # engine's previous voice. Explicit complete overrides remain valid.
            _require_voice_models(opts)
            resolved_name = ctx.name
    except (AmbiguousProfileName, VoiceContextChangedError, VoiceContextUnavailableError,
            VoiceReferenceMissingError, VoiceModelMissingError, VoiceProfileMissingError):
        raise
    except Exception as exc:
        if has_selector:
            raise ValueError("所选音色暂时无法读取，请在角色与会话中重新选择音色后重试。") from exc
        logger.debug("Could not auto-populate active profile options in TtsService: %s", exc)
    opts = await bind_audio_options(opts, client)
    identity = opts["_audio_identity"]
    if resolved_name is not None and identity.gpt.path and identity.sovits.path:
        opts["_voice_preparation"] = VoicePreparation(resolved_name)
    return opts


def sanitize_dynamic_voice_options(
    opts: dict[str, Any],
    text: str | None = None,
    *,
    prosody_fn: Callable[..., dict[str, Any]] = calculate_adaptive_prosody,
    normalize_fn: Callable[[str], str] = normalize_japanese_for_tts,
) -> dict[str, Any]:
    """Safely clamps and enriches speech prosody parameters (speed, temperature, top_k, top_p, fragment_interval, batch_size)."""
    if opts.get("ai_adaptive_voice", opts.get("aiAdaptiveVoice", False)):
        emo = opts.get("emotion")
        target_text = text or opts.get("prompt_text", "")
        if emo or target_text:
            needs_speed = "speed" not in opts and "speed_factor" not in opts
            needs_temp = "temperature" not in opts and "temp" not in opts
            needs_top_k = "top_k" not in opts
            needs_top_p = "top_p" not in opts
            needs_frag = "fragment_interval" not in opts
            if needs_speed or needs_temp or needs_top_k or needs_top_p or needs_frag:
                calc = prosody_fn(text=target_text, emotion=emo, base_params=opts)
                if needs_speed:
                    opts["speed"] = calc["speed"]
                    opts["speed_factor"] = calc["speed"]
                if needs_temp:
                    opts["temperature"] = calc["temperature"]
                    opts["temp"] = calc["temperature"]
                if needs_top_k:
                    opts["top_k"] = calc["top_k"]
                if needs_top_p:
                    opts["top_p"] = calc["top_p"]
                if needs_frag:
                    opts["fragment_interval"] = calc["fragment_interval"]

        if "speed" in opts or "speed_factor" in opts:
            sp_val = opts.get("speed", opts.get("speed_factor"))
            opts["speed"] = clamp_dynamic_speed(sp_val, fallback=1.0)
            opts["speed_factor"] = opts["speed"]
        if "temperature" in opts or "temp" in opts:
            temp_val = opts.get("temperature", opts.get("temp"))
            opts["temperature"] = clamp_dynamic_temperature(temp_val, fallback=1.0)
        if "top_k" in opts:
            opts["top_k"] = clamp_dynamic_top_k(opts["top_k"], fallback=15)
        if "top_p" in opts:
            opts["top_p"] = clamp_dynamic_top_p(opts["top_p"], fallback=1.0)
        if "fragment_interval" in opts:
            opts["fragment_interval"] = clamp_dynamic_fragment_interval(opts["fragment_interval"], fallback=0.3)
        if "batch_size" in opts and opts["batch_size"] is not None:
            opts["batch_size"] = clamp_dynamic_batch_size(opts["batch_size"], fallback=1)

    if text is not None:
        has_explicit_split = any(
            isinstance(opts.get(k), str) and opts[k].strip()
            for k in ("text_split_method", "cut_option", "how_to_cut")
        )
        if has_explicit_split:
            opts["text_split_method"] = resolve_default_text_split_method(None, opts)
        else:
            cached = opts.get("_normalized_text")
            if isinstance(cached, str) and (
                "_normalized_source_text" not in opts or opts["_normalized_source_text"] == text
            ):
                clean = cached.strip()
            else:
                clean = normalize_fn(text).strip()
                opts["_normalized_text"] = clean
                opts["_normalized_source_text"] = text
            opts["text_split_method"] = "cut0" if len(clean) <= 80 else "cut2"

    return opts
