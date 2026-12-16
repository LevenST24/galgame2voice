"""
Voice context types, cache structures, and pure context-building helpers.
"""

from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import time
from typing import Any

from galgame2voice.config import get_settings
from galgame2voice.services.emotion_references import (
    EMOTION_SYNONYMS,
    resolve_emotion_reference,
)
from galgame2voice.services.gpt_sovits_client import probe_audio_duration_seconds
from galgame2voice.utils.audio_spec import (
    REFERENCE_AUDIO_MAX_SECONDS,
    REFERENCE_AUDIO_MIN_SECONDS,
)
from galgame2voice.utils.path_guard import resolve_weight_file_path

logger = logging.getLogger("galgame2voice.services.voice_resolver")

_PACKAGE_UNSET = object()


class VoiceContextChangedError(RuntimeError):
    """A stable committed voice snapshot could not be obtained in time."""


class VoiceContextUnavailableError(ValueError):
    """A voice context could not be read or built; absence is not established."""


DEFAULT_EMOTION_KEYS: tuple[str, ...] = (
    "gentle",
    "shy",
    "happy",
    "tsundere",
    "cool",
    "sad",
    "angry",
    "joy",
    "anger",
    "sorrow",
    "fun",
    "surprise",
    "fear",
    "shyness",
    "neutral",
    "yandere",
)


@dataclass
class ResolvedVoiceContext:
    """Pre-resolved snapshot of a committed voice profile and its references."""
    profile_id: int | None
    name: str
    gpt_weights_path: str
    sovits_weights_path: str
    ref_audio_path: str
    prompt_text: str
    prompt_lang: str
    text_lang: str
    emotions: dict[str, dict[str, str]] = field(default_factory=dict)
    resolved_at: float = field(default_factory=time.monotonic)

    def get_emotion_ref(self, emotion: str) -> dict[str, str] | None:
        """Returns pre-validated emotion reference audio options if available."""
        if not emotion:
            return None
        cleaned = str(emotion).strip().lower()
        canonical = EMOTION_SYNONYMS.get(cleaned, cleaned)
        return self.emotions.get(canonical) or self.emotions.get(cleaned)


def _extract_field(raw: Any, key: str, default: Any = "") -> Any:
    """Safely extracts a field from a model, dataclass, object or dict."""
    if hasattr(raw, key):
        return getattr(raw, key)
    if isinstance(raw, dict):
        return raw.get(key, default)
    return default


def database_scope(db_path: str | os.PathLike | None = None) -> str:
    """Use the same default DB as get_db, independent of selector and path spelling."""
    from galgame2voice.database.session import get_database_path

    return os.path.normcase(os.path.realpath(os.path.abspath(os.fspath(db_path or get_database_path()))))


@dataclass(frozen=True)
class _CacheEntry:
    expires_at: float
    context: ResolvedVoiceContext | None


@dataclass
class _ScopeGeneration:
    value: int = 0


def _resolve_explicit_audio_path(
    ref_audio: str,
    pkg: Any | None = None,
    other_folders: set[Path] | None = None,
) -> Path | None:
    """Resolves an audio path from explicit locations only (absolute, project_root, audio_dir, or pkg.folder).

    Never falls back to fuzzy/legacy searches across other character packages.
    """
    raw = str(ref_audio or "").strip().strip("\"'")
    if not raw:
        return None
    try:
        p = Path(raw)
        settings = get_settings()
        bases: list[Path] = []
        if p.is_absolute():
            bases.append(p)
        else:
            bases.extend([settings.project_root / p, Path(settings.audio_dir) / p])
            if pkg is not None and getattr(pkg, "folder", None):
                bases.append(Path(pkg.folder) / p)

        if other_folders is None and pkg is not None:
            try:
                from galgame2voice.services.character_manager import get_character_manager
                mgr = get_character_manager()
                if hasattr(mgr, "get_available_characters"):
                    pkg_id = getattr(pkg, "id", None)
                    other_folders = {
                        Path(other.folder).resolve()
                        for other in mgr.get_available_characters()
                        if getattr(other, "folder", None) and getattr(other, "id", None) != pkg_id
                    }
            except Exception:
                other_folders = set()

        for cand_path in bases:
            cand = cand_path.resolve()
            if cand.is_file():
                if other_folders and any(cand == of or cand.is_relative_to(of) for of in other_folders):
                    continue
                return cand
    except (OSError, ValueError):
        pass
    return None


def _pick_manifest_fallback_audio(pkg: Any) -> tuple[str, str, str] | None:
    """Pick the first valid emotion audio from a character package manifest."""
    if not (pkg.manifest and pkg.manifest.emotions):
        return None
    candidate_emotions = []
    seen_keys: set[str] = set()
    default_key = getattr(pkg.manifest, "default_emotion", None)
    for key in (default_key, "gentle"):
        if key and key not in seen_keys and key in pkg.manifest.emotions:
            candidate_emotions.append(pkg.manifest.emotions[key])
            seen_keys.add(key)
    for emo_key, emo_val in pkg.manifest.emotions.items():
        if emo_key not in seen_keys:
            candidate_emotions.append(emo_val)

    for emo in candidate_emotions:
        found_path = pkg.resolve_audio_path(emo.audio)
        if found_path and found_path.is_file():
            return str(found_path.resolve()), emo.text, emo.lang
    return None


def _resolve_reference_audio(
    ref_audio: str,
    prompt_text: str,
    prompt_lang: str,
    pkg: Any | None,
    other_packages: list[Any],
    is_conflicting: bool,
) -> tuple[str, str, str]:
    """Resolve reference audio path and prompt metadata against package ownership."""
    if pkg is not None and pkg.is_valid:
        from galgame2voice.services.character_manager import CharacterManager
        from galgame2voice.services.reference_origin import ReferenceOrigin, classify_reference_origin

        origin = classify_reference_origin(ref_audio, pkg, known_other_packages=other_packages)
        other_folders_set = {
            Path(other.folder).resolve() for other in other_packages if getattr(other, "folder", None)
        }
        if origin in (ReferenceOrigin.EMPTY, ReferenceOrigin.CROSS_PACKAGE):
            ref_audio = ""
            if origin == ReferenceOrigin.CROSS_PACKAGE:
                prompt_text = ""
            fallback = _pick_manifest_fallback_audio(pkg)
            if fallback is not None:
                ref_audio, prompt_text, prompt_lang = fallback
        elif origin == ReferenceOrigin.PACKAGE_OWNED:
            own_ref = CharacterManager._resolve_profile_reference(ref_audio, pkg, other_folders=other_folders_set)
            if own_ref is not None:
                ref_audio = str(own_ref.resolve())
            else:
                fallback = _pick_manifest_fallback_audio(pkg)
                if fallback is not None:
                    ref_audio, prompt_text, prompt_lang = fallback
        else:  # ReferenceOrigin.EXTERNAL_OR_CUSTOM
            cand = _resolve_explicit_audio_path(ref_audio, pkg, other_folders=other_folders_set)
            if cand is not None:
                ref_audio = str(cand.resolve())
    elif not is_conflicting:
        cand = _resolve_explicit_audio_path(ref_audio, None)
        if cand is not None:
            ref_audio = str(cand.resolve())

    return ref_audio, prompt_text, prompt_lang


def _build_emotions_map(pkg: Any | None, emotion_target: str) -> dict[str, dict[str, str]]:
    """Pre-resolve known emotion references for a character package."""
    emotions_map: dict[str, dict[str, str]] = {}
    if not emotion_target:
        return emotions_map

    keys_to_query: list[str] = list(DEFAULT_EMOTION_KEYS)
    if pkg and getattr(pkg, "manifest", None) and getattr(pkg.manifest, "emotions", None):
        for k in pkg.manifest.emotions:
            if k not in keys_to_query:
                keys_to_query.append(k)

    for emo_name in keys_to_query:
        raw_cand = str(emo_name).strip().lower()
        canonical_cand = EMOTION_SYNONYMS.get(raw_cand, raw_cand)
        if canonical_cand in emotions_map:
            continue

        ref = resolve_emotion_reference(emotion_target, emo_name)
        if not ref:
            continue

        canonical_key = ref.get("emotion") or emo_name
        canonical_key = str(canonical_key).strip().lower()
        canonical_key = EMOTION_SYNONYMS.get(canonical_key, canonical_key)

        if canonical_key in emotions_map:
            continue

        cand_audio = ref["ref_audio_path"]
        cand_dur = probe_audio_duration_seconds(cand_audio)
        if cand_dur is not None and REFERENCE_AUDIO_MIN_SECONDS <= cand_dur <= REFERENCE_AUDIO_MAX_SECONDS:
            emotions_map[canonical_key] = {
                "ref_audio_path": cand_audio,
                "prompt_text": ref["prompt_text"],
                "prompt_lang": ref["prompt_lang"],
            }

    return emotions_map


def build_voice_context(raw: Any, package: Any = _PACKAGE_UNSET) -> ResolvedVoiceContext:
    """Constructs a validated ResolvedVoiceContext from a raw DB model or dict.

    ``package`` is the package that owns this profile (None for a separate voice).
    """
    pid = _extract_field(raw, "id", None)
    name = (_extract_field(raw, "name", "Default") or "Default").strip()

    gpt_path = _extract_field(raw, "gpt_weights_path", "") or ""
    sovits_path = _extract_field(raw, "sovits_weights_path", "") or ""
    ref_audio = _extract_field(raw, "ref_audio_path", "") or ""
    prompt_text = _extract_field(raw, "prompt_text", "") or ""
    prompt_lang = _extract_field(raw, "prompt_lang", "ja") or "ja"
    text_lang = _extract_field(raw, "text_lang", "ja") or "ja"

    abs_gpt = resolve_weight_file_path(gpt_path)
    abs_sovits = resolve_weight_file_path(sovits_path)

    pkg = None
    is_conflicting = False
    other_packages: list[Any] = []
    try:
        from galgame2voice.services.character_manager import get_character_manager
        mgr = get_character_manager()
        pkg = mgr.get_character(name) if package is _PACKAGE_UNSET else package
        is_conflicting = bool(
            pkg is None
            and getattr(mgr, "_identity_index", None)
            and mgr._identity_index.is_conflicting(name)
        )
        if hasattr(mgr, "get_available_characters"):
            other_packages = [p for p in mgr.get_available_characters() if p is not pkg]
    except Exception as exc:
        logger.debug("Failed looking up character package for '%s': %s", name, exc)

    ref_audio, prompt_text, prompt_lang = _resolve_reference_audio(
        ref_audio, prompt_text, prompt_lang, pkg, other_packages, is_conflicting
    )

    display_name = pkg.name if (pkg and pkg.is_valid) else name
    emotion_target = pkg.id if (pkg and pkg.is_valid) else ""
    emotions_map = _build_emotions_map(pkg, emotion_target)

    return ResolvedVoiceContext(
        profile_id=pid,
        name=display_name,
        gpt_weights_path=abs_gpt,
        sovits_weights_path=abs_sovits,
        ref_audio_path=ref_audio,
        prompt_text=prompt_text,
        prompt_lang=prompt_lang,
        text_lang=text_lang,
        emotions=emotions_map,
    )
