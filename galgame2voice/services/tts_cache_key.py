"""Canonical TTS cache key hashing, WAV integrity checks, and atomic file write helpers."""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from pathlib import Path
from collections.abc import Callable
from typing import Any

from galgame2voice.services.audio_identity import AudioIdentity, database_scope
from galgame2voice.services.tts_options import resolve_default_text_split_method, resolve_tts_options

def _is_corrupt_cached_wav(header: bytes, file_size: int) -> bool:
    if file_size <= 0 or header[:4] == b"\x00\x00\x00\x00":
        return True
    if header[:4] == b"RIFF" and header[8:12] == b"WAVE":
        riff_size = int.from_bytes(header[4:8], "little")
        return file_size < 44 or (0 < riff_size < 0x7FFFFFFF and file_size < riff_size + 8)
    return False


def _cached_wav_intact_sync(file_path: Path, file_size: int) -> bool:
    try:
        with open(file_path, "rb") as handle:
            if not _is_corrupt_cached_wav(handle.read(12), file_size):
                return True
        file_path.unlink(missing_ok=True)
    except OSError:
        pass
    return False

# v3 also includes database scope, effective endpoint and full file revisions.
# Keep earlier files playable from history without reusing them for new requests.
_CACHE_KEY_VERSION = 3

# Sentinel for "the previous cache row could not be read", which is distinct from
# None ("no previous row exists" = this write is an INSERT).
_STATS_UNKNOWN = object()
_MAX_FAILED_READS = 256
_DISK_STREAM_READ_BYTES = 65536


class CachedAudioReadError(OSError):
    """A cached stream failed after bytes had already reached its consumer."""


def _get_prof_val(prof: Any, attr: str, default: Any = "") -> Any:
    """Helper to extract attribute or key from voice profile object or dictionary."""
    if prof is None:
        return default
    if isinstance(prof, dict):
        return prof.get(attr, default)
    return getattr(prof, attr, default)


def _extract_voice_profile_cache_fields(
    opts: dict[str, Any],
    voice_profile: Any | None,
) -> dict[str, Any]:
    """Extracts voice profile parameters from opts or fallback voice_profile object."""
    voice_profile_id = opts.get("voice_profile_id") or _get_prof_val(voice_profile, "id", 1)
    gpt_weights = opts.get("gpt_weights_path", "")
    sovits_weights = opts.get("sovits_weights_path", "")
    ref_audio = opts.get("ref_audio_path") or opts.get("refer_audio_path", "")
    prompt_pinned = bool(opts.get("_profile_prompt_resolved")) and opts.get("prompt_text") is not None
    prompt_text = opts["prompt_text"] if prompt_pinned else opts.get("prompt_text") or opts.get("refer_text", "")
    prompt_lang = opts.get("prompt_lang") or opts.get("refer_language") or opts.get("prompt_language", "ja")
    text_lang = opts.get("text_lang") or opts.get("text_language", "ja")

    if voice_profile is not None:
        if not gpt_weights:
            gpt_weights = _get_prof_val(voice_profile, "gpt_weights_path", "")
        if not sovits_weights:
            sovits_weights = _get_prof_val(voice_profile, "sovits_weights_path", "")
        if not ref_audio:
            ref_audio = _get_prof_val(voice_profile, "ref_audio_path", "")
        if not prompt_text and not prompt_pinned:
            prompt_text = _get_prof_val(voice_profile, "prompt_text", "")
        if not prompt_lang:
            prompt_lang = _get_prof_val(voice_profile, "prompt_lang", "")
        if not text_lang:
            text_lang = _get_prof_val(voice_profile, "text_lang", "")

    return {
        "voice_profile_id": voice_profile_id,
        "gpt_weights": gpt_weights,
        "sovits_weights": sovits_weights,
        "ref_audio": ref_audio,
        "prompt_text": prompt_text,
        "prompt_lang": prompt_lang,
        "text_lang": text_lang,
    }


def _build_canonical_params_dict(
    opts: dict[str, Any],
    prof_fields: dict[str, Any],
    clean_text: str,
) -> dict[str, Any]:
    """Builds canonical parameter dictionary for cache key hashing."""
    # Apply the same alias precedence, preset defaults and numeric bounds as
    # the engine payload; raw options otherwise collide on speed/temp/preset.
    resolved = resolve_tts_options(opts)
    speed = resolved["speed_factor"]
    speed_str = f"{speed:.3f}"
    temperature = resolved["temperature"]
    temp_str = f"{temperature:.3f}"
    top_k = resolved["top_k"]
    top_p = resolved["top_p"]
    top_p_str = f"{top_p:.3f}"
    seed = resolved["seed"]
    batch_size = resolved["batch_size"]
    if any(isinstance(opts.get(k), str) and opts[k].strip() for k in ("text_split_method", "cut_option", "how_to_cut")):
        text_split_method = resolve_default_text_split_method(None, opts)
    else:
        text_split_method = "cut0" if len(clean_text) <= 80 else "cut2"
    fragment_interval = resolved["fragment_interval"]
    frag_str = f"{fragment_interval:.3f}"

    identity = opts.get("_audio_identity")
    if not isinstance(identity, AudioIdentity):
        identity = AudioIdentity.capture({**opts,
            "gpt_weights_path": prof_fields["gpt_weights"],
            "sovits_weights_path": prof_fields["sovits_weights"],
            "ref_audio_path": prof_fields["ref_audio"],
        })

    return {
        "voice_profile_id": prof_fields["voice_profile_id"],
        "gpt_weights": identity.gpt.fingerprint(),
        "sovits_weights": identity.sovits.fingerprint(),
        "ref_audio": identity.reference.fingerprint(),
        "engine_url": identity.engine_url,
        "prompt_text": str(prof_fields["prompt_text"]),
        "prompt_lang": str(prof_fields["prompt_lang"]).lower(),
        "text_lang": str(prof_fields["text_lang"]).lower(),
        "speed": speed_str,
        "temperature": temp_str,
        "top_k": top_k,
        "top_p": top_p_str,
        "seed": seed,
        "batch_size": batch_size,
        "text_split_method": text_split_method,
        "fragment_interval": frag_str,
    }



def _write_audio_file_sync(file_path: Path, audio_bytes: bytes) -> None:
    """Atomic write to file via unique temp file with Windows AV transient lock retries."""
    file_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = file_path.with_name(f"{uuid.uuid4().hex[:12]}.tmp.wav")
    try:
        with tmp_path.open("wb") as handle:
            handle.write(audio_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(5):
            try:
                tmp_path.replace(file_path)
                return
            except (PermissionError, OSError) as err:
                if attempt == 4:
                    tmp_path.unlink(missing_ok=True)
                    raise err
                time.sleep(0.005 * (attempt + 1))
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise



def compute_tts_cache_key(
    text: str,
    options: dict[str, Any] | None = None,
    voice_profile: Any | None = None,
    *,
    db_path: str | Path,
    normalize_fn: Callable[[str], str],
) -> tuple[str, str, str]:
    """Computes canonical SHA256 cache key from normalized text and inference parameters."""
    opts = dict(options or {})
    cached_clean = opts.get("_normalized_text")
    if isinstance(cached_clean, str) and (
        "_normalized_source_text" not in opts or opts["_normalized_source_text"] == text
    ):
        clean_text = cached_clean.strip()
    else:
        clean_text = normalize_fn(text).strip()

    prof_fields = _extract_voice_profile_cache_fields(opts, voice_profile)
    params_dict = _build_canonical_params_dict(opts, prof_fields, clean_text)
    params_dict["database"] = database_scope(db_path)

    params_json = json.dumps(params_dict, sort_keys=True, separators=(",", ":"))
    params_hash = hashlib.sha256(params_json.encode("utf-8")).hexdigest()

    canonical_payload = {
        "cache_key_version": _CACHE_KEY_VERSION,
        "clean_text": clean_text,
        "params": params_dict,
    }
    canonical_json = json.dumps(canonical_payload, sort_keys=True, separators=(",", ":"))
    cache_key = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()

    return cache_key, clean_text, params_hash
