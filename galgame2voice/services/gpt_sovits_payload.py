"""
GPT-SoVITS /tts request text cleaning and payload construction.

Pure helpers with no client state: GptSovitsClient passes its currently loaded
reference prompt in and delegates _resolve_payload_ref_audio / _build_tts_payload
here, so subclass and test overrides of those methods keep working.
"""

import logging
from pathlib import Path
from typing import Any, Callable

from galgame2voice.config import get_settings
from galgame2voice.services.dynamic_batcher import get_batch_scheduler
from galgame2voice.services.tts_options import resolve_tts_options
from galgame2voice.utils.audio_spec import _safe_resolve_path, validate_reference_audio
from galgame2voice.utils.japanese_phonetics import normalize_japanese_for_tts
from galgame2voice.utils.path_guard import find_moved_engine_file, resolve_existing_audio_path
from galgame2voice.utils.text_splitter import normalize_dialogue_prosody

# Log under the client's logger name so existing log filters keep matching.
logger = logging.getLogger("galgame2voice.services.gpt_sovits_client")

# api_v2 request protocol: endpoint paths and query/body parameter names.
ENDPOINT_SET_GPT_WEIGHTS = "/set_gpt_weights"
ENDPOINT_SET_SOVITS_WEIGHTS = "/set_sovits_weights"
ENDPOINT_SET_REFER_AUDIO = "/set_refer_audio"
ENDPOINT_CONTROL = "/control"
ENDPOINT_TTS = "/tts"

PARAM_WEIGHTS_PATH = "weights_path"
PARAM_REFER_AUDIO_PATH = "refer_audio_path"
PARAM_STREAMING_MODE = "streaming_mode"

NO_REFERENCE_AUDIO_ERROR = "尚未配置角色包或参考音频，请在「设置中心 → 角色与会话」导入角色包或创建自定义音色后重试。"


def _resolve_cleaned_tts_text(
    text: str,
    options: dict[str, Any] | None,
    normalize: Callable[[str], str] | None = None,
) -> str:
    """Reuses pre-normalized text from internal pipeline options when its source matches.

    ``normalize`` lets the client pass its own module-level normalizer so patches of
    ``gpt_sovits_client.normalize_japanese_for_tts`` still apply.
    """
    if options:
        cached = options.get("_normalized_text")
        if isinstance(cached, str) and (
            "_normalized_source_text" not in options or options["_normalized_source_text"] == text
        ):
            return cached
    return (normalize or normalize_japanese_for_tts)(text)


def resolve_payload_ref_audio(ref_audio: str, *, profile_resolved: bool = False) -> str:
    """Resolves reference audio path to absolute path checking project root fallback."""
    if not ref_audio:
        return ""
    if profile_resolved:
        raw = str(ref_audio).strip().strip("'\"")
        if not raw:
            return ""
        try:
            p = Path(raw)
            if p.is_absolute() and p.is_file():
                return str(_safe_resolve_path(p))

            settings = get_settings()
            char_dir = getattr(settings, "characters_dir", None)
            if char_dir is None and hasattr(settings, "project_root"):
                char_dir = settings.project_root / "characters"

            bases = [settings.project_root, Path(settings.audio_dir)]
            if char_dir is not None:
                bases.append(Path(char_dir))

            for base in bases:
                cand = base / p
                if cand.is_file():
                    return str(_safe_resolve_path(cand))
            moved = find_moved_engine_file(raw)
            if moved is not None:
                return str(_safe_resolve_path(moved))
        except (OSError, ValueError):
            pass
        return raw

    found = resolve_existing_audio_path(ref_audio)
    if found is not None:
        return str(_safe_resolve_path(found))
    return ref_audio


def build_tts_payload(
    text: str,
    options: dict[str, Any] | None = None,
    *,
    current_refer_audio: str | None = None,
    current_refer_text: str | None = None,
    current_refer_language: str | None = None,
    resolve_ref_audio: Callable[..., str] = resolve_payload_ref_audio,
) -> dict[str, Any]:
    """Builds standardized GPT-SoVITS official /tts request payload.

    ``current_refer_*`` is the prompt the engine has loaded; it fills in whatever a
    request that was not resolved from a voice profile leaves out.
    """
    opts = options or {}
    resolved = resolve_tts_options(options)
    is_profile_resolved = bool(opts.get("_profile_prompt_resolved"))
    if is_profile_resolved:
        ref_audio = resolved.get("ref_audio_path") or ""
    else:
        ref_audio = resolved.get("ref_audio_path") or current_refer_audio or ""

    if is_profile_resolved and opts.get("prompt_text") is not None:
        ref_text = resolved.get("prompt_text", "")
    else:
        ref_text = resolved.get("prompt_text") or current_refer_text or ""

    has_explicit_lang = any(opts.get(k) is not None for k in ("prompt_lang", "prompt_language", "refer_language"))
    if not is_profile_resolved and not has_explicit_lang and current_refer_language:
        ref_lang = current_refer_language
    elif is_profile_resolved and opts.get("prompt_lang") is not None:
        ref_lang = opts.get("prompt_lang") or resolved.get("prompt_lang") or "ja"
    else:
        ref_lang = resolved.get("prompt_lang") or current_refer_language or "ja"

    if not ref_audio:
        raise ValueError(NO_REFERENCE_AUDIO_ERROR)

    ok, reason = validate_reference_audio(ref_audio)
    if not ok:
        logger.warning(
            "Reference audio '%s' validation warning: %s. Proceeding with specified path.",
            ref_audio,
            reason,
        )

    ref_audio = resolve_ref_audio(ref_audio, profile_resolved=is_profile_resolved)
    norm_text = normalize_dialogue_prosody(text) or text

    # Latency-driven dynamic batch size calculation
    final_batch_size = get_batch_scheduler().compute_batch_size(
        text=norm_text,
        is_streaming=bool(resolved.get(PARAM_STREAMING_MODE, False)),
        split_method=resolved["text_split_method"],
        user_batch_size=opts.get("batch_size"),
    )

    return {
        "text": norm_text,
        "text_lang": resolved["text_lang"],
        "ref_audio_path": ref_audio,
        "prompt_text": ref_text,
        "prompt_lang": ref_lang,
        "top_k": resolved["top_k"],
        "top_p": resolved["top_p"],
        "temperature": resolved["temperature"],
        "text_split_method": resolved["text_split_method"],
        "fragment_interval": resolved.get("fragment_interval", 0.3),
        "batch_size": final_batch_size,
        # With one fragment per batch the engine's batched decoder only adds per-step
        # mask and padding work; its one-by-one decoder makes the same speech faster
        # (about 0.4 s less per lead line on an RTX 4060 Laptop, docs/development/TODO.md T07).
        "parallel_infer": final_batch_size > 1,
        "speed_factor": resolved["speed_factor"],
        PARAM_STREAMING_MODE: resolved.get(PARAM_STREAMING_MODE, False),
        "seed": resolved["seed"],
    }
