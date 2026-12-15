"""
Self-Contained Character Package Manager & Auto-Discovery Service for Galgame2Voice.

Handles character package auto-discovery in characters/, manifest validation,
audio duration verification ([3.0s, 10.0s]), dynamic emotion resolution,
and idempotent synchronization with SQLite voice_profiles persistence.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from pathlib import Path
from typing import Any

import aiosqlite
from galgame2voice.config import get_settings
from galgame2voice.schemas.character_manifest import (
    CHARACTER_IDENTITY_MAX_LENGTH,
    CharacterManifest,
    EmotionConfig,
    VoiceParamsConfig,
    clean_character_work,
    emotion_audio_duration_error,
    emotion_audio_missing_error,
    emotion_audio_unreadable_error,
    manifest_json_error,
    manifest_schema_error,
    no_emotions_error,
    read_manifest_text,
    text_encoding_error,
)
from galgame2voice.utils.audio_spec import (
    REFERENCE_AUDIO_MIN_SECONDS,
    REFERENCE_AUDIO_MAX_SECONDS,
)
from galgame2voice.text_encoding import decode_text
from galgame2voice.services.character_behavior import clear_behavior_config_cache
from galgame2voice.services.character_db_sync import (
    DELETED_PROFILE_ID_FILE as DELETED_PROFILE_ID_FILE,
    insert_new_profile,
    iter_default_emotion_candidates as _iter_default_emotion_candidates,
    resolve_package_profile_defaults,
    resolve_profile_reference,
    sync_with_db as _sync_with_db,
    weight_needs_healing,
)
from galgame2voice.services.character_package import (
    CharacterPackage,
    _AUDIO_PROBE_CACHE,
)
from galgame2voice.services.character_identity import (
    CharacterIndex,
    DuplicateCharacterId,
    identity_key,
)

logger = logging.getLogger("galgame2voice.services.character_manager")

MAX_REFERENCE_AUDIO_BYTES = 64 * 1024 * 1024  # 64 MiB


# ============================================================================
# Character Manager Service
# ============================================================================

def format_invalid_package_warning(invalid_packages: list[CharacterPackage]) -> str | None:
    """Chinese notice for rejected packages: the first three with their reasons, then the total."""
    if not invalid_packages:
        return None
    items = []
    for pkg in invalid_packages[:3]:
        folder = pkg.folder.name
        show_name = getattr(pkg, "has_manifest", True) and pkg.name and pkg.name != folder
        label = f"{folder}（{pkg.name}）" if show_name else folder
        items.append(f"角色包「{label}」不合格：{'；'.join(pkg.validation_errors)}。")
    if len(invalid_packages) > 3:
        items.append(f"另有 {len(invalid_packages) - 3} 个角色包不合格（共 {len(invalid_packages)} 个）。")
    return "".join(items)


def format_shared_name_warning(valid_packages: list[CharacterPackage]) -> str | None:
    """Chinese notice for valid packages whose display names collide; only one of them can be listed."""
    groups: dict[str, list[CharacterPackage]] = {}
    for pkg in sorted(valid_packages, key=lambda p: p.folder.name):
        key = identity_key(pkg.name)
        if key:
            groups.setdefault(key, []).append(pkg)
    items = []
    for group in groups.values():
        if len(group) > 1:
            folders = "".join(f"「{pkg.folder.name}」" for pkg in group)
            items.append(
                f"角色包{folders}的角色名都是「{group[0].name}」，请修改其中一个 manifest.json 中的 name，"
                "然后到「设置中心 → 角色与会话」点「扫描」。"
            )
    return "".join(items) or None


def format_duplicate_id_warning(groups: list[list[CharacterPackage]], skipped: bool) -> str:
    """Chinese notice naming every folder whose manifest id clashes (also by case or width)."""
    items = []
    for group in groups:
        folders = "".join(f"「{pkg.folder.name}」" for pkg in sorted(group, key=lambda p: p.folder.name))
        items.append(f"角色包{folders}的 ID 都是 {group[0].id}")
    held = "，这些角色包暂未加载" if skipped else ""
    return f"{'；'.join(items)}{held}；请修改其中一个 manifest.json 中的 id，然后到「设置中心 → 角色与会话」点「扫描」。"


class CharacterManager:
    """
    Singleton service that discovers character packages, validates manifests
    and audio durations, syncs with SQLite database, and resolves emotion audios.
    """

    _instance: CharacterManager | None = None

    def __init__(self, characters_dir: Path | None = None):
        if characters_dir is not None:
            self.characters_dir = Path(characters_dir).resolve()
        else:
            settings = get_settings()
            self.characters_dir = settings.characters_dir.resolve()

        self._packages: dict[str, CharacterPackage] = {}
        self._identity_index = CharacterIndex()
        self._default_id: str | None = None
        self._discovered = False
        self._catalog_warning: str | None = None
        self._discovery_lock = threading.RLock()
        self._catalog_lock = threading.Lock()

    @classmethod
    def get_instance(cls, characters_dir: Path | None = None) -> CharacterManager:
        if cls._instance is None:
            cls._instance = cls(characters_dir)
        elif characters_dir is not None and cls._instance.characters_dir != Path(characters_dir).resolve():
            cls._instance = cls(characters_dir)
        return cls._instance

    @classmethod
    def reset_instance(cls) -> None:
        cls._instance = None
        clear_behavior_config_cache()

    def discover_characters(self, characters_dir: Path | None = None) -> list[CharacterPackage]:
        """
        Discovers all character packages in the specified directory.
        Validates manifests and verifies reference audio files.
        """
        # Serialize writers, but keep readers on the last complete catalog while
        # file and audio validation run. A failed scan leaves it intact.
        with self._discovery_lock:
            try:
                return self._discover_characters(characters_dir)
            except DuplicateCharacterId as exc:
                with self._catalog_lock:
                    # 热扫描（保存人设、重新扫描）和冷启动一样留下警告。
                    # 已发布的角色目录保持不变，只补上这次失败的说明。
                    self._catalog_warning = str(exc)
                    if not self._discovered:
                        self._discovered = True
                raise

    def _discover_characters(self, characters_dir: Path | None) -> list[CharacterPackage]:
        target_dir = Path(characters_dir).resolve() if characters_dir else self.characters_dir
        packages: dict[str, CharacterPackage] = {}

        if not target_dir.exists() or not target_dir.is_dir():
            logger.debug("Characters directory does not exist: %s", target_dir)
            self._publish_catalog(target_dir, packages, None, [])
            return []

        discovered: list[CharacterPackage] = []
        invalid: list[CharacterPackage] = []
        by_identity: dict[str, list[CharacterPackage]] = {}

        for item in target_dir.iterdir():
            if not item.is_dir():
                continue

            manifest_path = item / "manifest.json"
            if not manifest_path.is_file():
                continue

            pkg = self._load_and_validate_package(item, manifest_path)
            by_identity.setdefault(identity_key(pkg.id), []).append(pkg)

        clashes = [group for group in by_identity.values() if len(group) > 1]
        duplicate_warning = None
        if clashes:
            # 热扫描保留上一次的目录；冷启动还没有目录可保留，先加载其余角色包。
            duplicate_warning = format_duplicate_id_warning(clashes, skipped=not self._discovered)
            if self._discovered:
                raise DuplicateCharacterId(duplicate_warning)
            logger.warning("%s", duplicate_warning)

        for group in by_identity.values():
            if len(group) > 1:
                continue
            pkg = group[0]
            packages[pkg.id] = pkg
            if pkg.is_valid:
                discovered.append(pkg)
            else:
                invalid.append(pkg)
                logger.warning(
                    "Character package '%s' at %s failed validation: %s",
                    pkg.id, pkg.folder, "; ".join(pkg.validation_errors)
                )

        invalid.sort(key=lambda pkg: pkg.folder.name)
        logger.info("Discovered %d valid character package(s) in %s", len(discovered), target_dir)
        default_id = None
        if discovered:
            discovered_sorted = sorted(
                discovered,
                key=lambda p: (
                    0 if getattr(p.manifest, "is_default", False) else 1,
                    p.name, p.id
                )
            )
            default_id = discovered_sorted[0].id
        self._publish_catalog(target_dir, packages, default_id, invalid, duplicate_warning)
        return discovered

    def _publish_catalog(
        self,
        characters_dir: Path,
        packages: dict[str, CharacterPackage],
        default_id: str | None,
        invalid_packages: list[CharacterPackage],
        duplicate_warning: str | None = None,
    ) -> None:
        identity_index = CharacterIndex(packages.values())
        warnings = (
            duplicate_warning,
            format_invalid_package_warning(invalid_packages),
            format_shared_name_warning([pkg for pkg in packages.values() if pkg.is_valid]),
        )
        catalog_warning = "".join(w for w in warnings if w) or None
        with self._catalog_lock:
            self.characters_dir = characters_dir
            self._packages = packages
            self._identity_index = identity_index
            self._default_id = default_id
            self._discovered = True
            self._catalog_warning = catalog_warning
        clear_behavior_config_cache()

    @staticmethod
    def _rejected_manifest(folder: Path, reason: str) -> CharacterPackage:
        raw_name = folder.name
        limit = CHARACTER_IDENTITY_MAX_LENGTH
        if len(raw_name) > limit:
            digest = hashlib.sha1(raw_name.encode("utf-8", errors="surrogatepass")).hexdigest()[:8]
            fallback_id = f"{raw_name[:limit - 9]}_{digest}"
            fallback_name = raw_name[:limit]
        else:
            fallback_id = raw_name
            fallback_name = raw_name
        dummy_manifest = CharacterManifest(id=fallback_id, name=fallback_name)
        return CharacterPackage(
            folder_path=folder,
            manifest=dummy_manifest,
            validation_errors=[reason],
            has_manifest=False,
        )

    def _load_and_validate_package(
        self, folder: Path, manifest_path: Path, *, package_only: bool = False
    ) -> CharacterPackage:
        """Loads and thoroughly validates a single character package folder."""
        errors: list[str] = []

        try:
            raw_text = read_manifest_text(manifest_path)
            raw_json = json.loads(raw_text)
        except Exception as exc:
            return self._rejected_manifest(folder, manifest_json_error(exc))

        try:
            manifest = CharacterManifest.model_validate(raw_json)
        except Exception as exc:
            return self._rejected_manifest(folder, manifest_schema_error(exc))

        # Resolve system prompt: prefer manifest.system_prompt, fallback to system_prompt.txt
        system_prompt = manifest.system_prompt or ""
        prompt_txt_path = folder / "system_prompt.txt"
        if not system_prompt and prompt_txt_path.is_file():
            try:
                system_prompt = decode_text(prompt_txt_path.read_bytes()).strip()
            except UnicodeDecodeError:
                errors.append(text_encoding_error("system_prompt.txt"))
            except Exception as exc:
                errors.append(f"无法读取 system_prompt.txt：{exc}")

        # Validate emotions and reference audio files
        if not manifest.emotions:
            errors.append(no_emotions_error())
        else:
            from galgame2voice.utils.path_guard import contains_traversal_payload

            pkg_container = CharacterPackage(
                folder_path=folder,
                manifest=manifest,
                system_prompt=system_prompt,
            )

            for wf in ("gpt_weights", "sovits_weights"):
                wval = getattr(manifest, wf, None)
                if wval:
                    if contains_traversal_payload(str(wval)):
                        errors.append(f"安全错误：「{wf}」包含路径穿越：{wval}")
                    elif not (weight_path := pkg_container.resolve_weight_path(wf)):
                        errors.append(f"安全错误：「{wf}」路径超出允许目录：{wval}")
                    elif self._is_empty_file(weight_path):
                        errors.append(f"「{wf}」模型文件是空的（0 字节），可能没复制完或解压失败，请重新复制或导入该角色包")

            self._validate_package_emotions(
                pkg_container, manifest, errors, package_only=package_only
            )

        return CharacterPackage(
            folder_path=folder,
            manifest=manifest,
            system_prompt=system_prompt,
            validation_errors=errors,
        )

    @staticmethod
    def _is_empty_file(path_str: str) -> bool:
        """An interrupted copy or extract leaves a 0-byte weight file that the engine cannot load."""
        path = Path(path_str)
        if not path.is_absolute():
            path = get_settings().project_root / path
        try:
            return path.is_file() and path.stat().st_size == 0
        except OSError:
            return False

    @staticmethod
    def _probe_audio_file(
        resolved_audio: Path,
        canonical_path: Path,
    ) -> tuple[str | None, float | None, Exception | None]:
        """Computes or retrieves cached MD5 hash and duration for an audio file."""
        from galgame2voice.services.tts_service import TtsService
        try:
            st = resolved_audio.stat()
            cache_key = (str(canonical_path), st.st_size, st.st_mtime)
        except Exception:
            st = None
            cache_key = None

        if st is not None and st.st_size > MAX_REFERENCE_AUDIO_BYTES:
            return None, None, ValueError("文件太大（超过 64 MiB），参考音频应为 3 到 10 秒")

        cached_probe = _AUDIO_PROBE_CACHE.get(cache_key) if cache_key else None
        if cached_probe is not None:
            return cached_probe[0], cached_probe[1], None

        try:
            file_hash = hashlib.md5(resolved_audio.read_bytes()).hexdigest()
        except Exception as exc:
            return None, None, exc

        duration = TtsService.get_audio_duration(resolved_audio)
        if cache_key:
            _AUDIO_PROBE_CACHE[cache_key] = (file_hash, duration)
        return file_hash, duration, None

    @classmethod
    def _validate_package_emotions(
        cls,
        pkg_container: CharacterPackage,
        manifest: CharacterManifest,
        errors: list[str],
        *,
        package_only: bool = False,
    ) -> None:
        """Validates package emotion audio references, paths, hashes, and durations."""
        from galgame2voice.utils.path_guard import contains_traversal_payload

        seen_audio_paths: dict[Path, str] = {}
        seen_audio_hashes: dict[str, str] = {}

        for emo_name, emo_cfg in manifest.emotions.items():
            audio_rel = emo_cfg.audio
            if contains_traversal_payload(audio_rel):
                errors.append(f"安全错误：情感 '{emo_name}' 的音频路径包含路径穿越：{audio_rel}")
                continue

            resolved_audio, case_ambiguous = pkg_container.find_audio_path(audio_rel, package_only=package_only)
            if not resolved_audio or not resolved_audio.is_file():
                error = emotion_audio_missing_error(emo_name, audio_rel)
                errors.append(f"{error}；文件名大小写不一致（Linux 区分大小写）" if case_ambiguous else error)
                continue

            # Check duplicate resolved physical path
            canonical_path = resolved_audio.resolve()
            if canonical_path in seen_audio_paths:
                errors.append(
                    f"情感 '{emo_name}' 与 '{seen_audio_paths[canonical_path]}' 指向同一个音频文件：{audio_rel}"
                )
            else:
                seen_audio_paths[canonical_path] = emo_name

            # Check duplicate MD5 hash across emotions in package and validate duration
            file_hash, duration, read_err = cls._probe_audio_file(resolved_audio, canonical_path)
            if read_err is not None:
                errors.append(f"无法读取音频文件 '{audio_rel}'：{read_err}")
                continue

            if file_hash is not None:
                if file_hash in seen_audio_hashes:
                    errors.append(
                        f"情感 '{emo_name}' 的音频 '{audio_rel}' 与情感 '{seen_audio_hashes[file_hash]}' 内容重复"
                    )
                else:
                    seen_audio_hashes[file_hash] = emo_name

            # Validate duration: must be in [3.0s, 10.0s]
            if duration is None:
                errors.append(emotion_audio_unreadable_error(emo_name, audio_rel))
            elif not (REFERENCE_AUDIO_MIN_SECONDS <= duration <= REFERENCE_AUDIO_MAX_SECONDS):
                errors.append(emotion_audio_duration_error(emo_name, duration, audio_rel))

    def _ensure_discovered(self) -> None:
        """Ensures character packages have been discovered at least once."""
        if not self._discovered:
            with self._discovery_lock:
                if not self._discovered:
                    try:
                        self.discover_characters()
                    except DuplicateCharacterId:
                        pass  # The cold-start empty catalog and warning are now published.

    @property
    def catalog_warning(self) -> str | None:
        # Read-only: the voice list must not start a scan just to report one.
        with self._catalog_lock:
            return self._catalog_warning

    def get_character(self, id_or_name: str) -> CharacterPackage | None:
        """Looks up a character package by ID or name/alias."""
        if not id_or_name or not id_or_name.strip():
            return None
        self._ensure_discovered()
        with self._catalog_lock:
            index, packages, default_id = self._identity_index, self._packages, self._default_id
        if identity_key(id_or_name) == "default":
            return packages.get(default_id) if default_id else None
        return index.resolve(id_or_name)

    def is_conflicting(self, id_or_name: str) -> bool:
        """Returns True if the identifier matches multiple conflicting character packages."""
        if not id_or_name or not id_or_name.strip():
            return False
        self._ensure_discovered()
        with self._catalog_lock:
            index = self._identity_index
        return index.is_conflicting(id_or_name)

    is_conflicting_identity = is_conflicting
    resolve_identity = get_character

    def get_default_character(self) -> CharacterPackage | None:
        """Returns the default character package, or None if none installed."""
        return self.get_character("default")

    def get_available_characters(self) -> list[CharacterPackage]:
        """Returns all valid, discovered character packages."""
        self._ensure_discovered()
        with self._catalog_lock:
            packages = self._packages
        seen = set()
        result = []
        for pkg in packages.values():
            if pkg.is_valid and pkg.id not in seen:
                seen.add(pkg.id)
                result.append(pkg)
        return result

    def resolve_emotion_audio_path(
        self,
        character_id_or_name: str,
        emotion: str | None,
        base_dir: Path | None = None,
    ) -> dict[str, str] | None:
        """
        Resolves emotion reference audio path, prompt text, and prompt language
        for a given character from its manifest.
        Falls back to default reference if the specific emotion is missing or invalid.
        """
        self._ensure_discovered()
        pkg = self.get_character(character_id_or_name) if character_id_or_name else None
        if not pkg or not pkg.is_valid:
            # Fall back to default character package if name was empty or 'default'
            if not character_id_or_name or character_id_or_name.lower() == "default":
                pkg = self.get_character("default")
            if not pkg or not pkg.is_valid:
                return None

        manifest = pkg.manifest
        emotions = manifest.emotions
        if not emotions:
            return None

        from galgame2voice.services.emotion_references import EMOTION_SYNONYMS
        cleaned_emo = str(emotion).strip().lower() if emotion else ""
        canonical_emo = EMOTION_SYNONYMS.get(cleaned_emo, "") if cleaned_emo else ""

        target_cfg, resolved_audio, matched_emo = self._select_emotion_config(
            pkg, emotions, canonical_emo, emotion
        )
        if target_cfg is None or resolved_audio is None:
            return None

        resolved_path = resolved_audio.resolve()
        if base_dir is not None:
            custom_file = Path(base_dir) / resolved_audio.name
            if custom_file.is_file():
                resolved_path = custom_file.resolve()

        res: dict[str, Any] = {
            "ref_audio_path": str(resolved_path),
            "prompt_text": target_cfg.text,
            "prompt_lang": target_cfg.lang,
            "emotion": matched_emo,
        }
        if target_cfg.voice_params is not None:
            res["voice_params"] = target_cfg.voice_params.model_dump()
        return res

    @staticmethod
    def _match_emotion_key(emotions: dict[str, Any], target: str | None) -> str | None:
        """Matches an emotion key in `emotions` exact-first, then case-insensitively."""
        if not emotions or not target:
            return None
        raw = str(target).strip()
        if not raw:
            return None
        if raw in emotions:
            return raw
        lowered = raw.lower()
        if lowered in emotions:
            return lowered
        for key in emotions:
            if str(key).strip().lower() == lowered:
                return key
        return None

    iter_default_emotion_candidates = staticmethod(_iter_default_emotion_candidates)

    @classmethod
    def _select_emotion_config(
        cls,
        pkg: CharacterPackage,
        emotions: dict[str, Any],
        canonical_emo: str,
        emotion: str | None,
    ) -> tuple[Any | None, Path | None, str]:
        """Resolves target emotion config and valid audio path with default_emotion/gentle/first fallback."""
        if not emotions:
            return None, None, ""

        matched_key = cls._match_emotion_key(emotions, emotion)
        if matched_key is None and canonical_emo:
            matched_key = cls._match_emotion_key(emotions, canonical_emo)

        matched_emo = matched_key or ""
        if matched_key is not None:
            target_cfg = emotions[matched_key]
            resolved_audio = pkg.resolve_audio_path(target_cfg.audio)
            if resolved_audio is not None and resolved_audio.is_file():
                return target_cfg, resolved_audio, matched_key

        for fallback_key, fallback_cfg in cls.iter_default_emotion_candidates(pkg.manifest, emotions):
            resolved_audio = pkg.resolve_audio_path(fallback_cfg.audio)
            if resolved_audio is not None and resolved_audio.is_file():
                return fallback_cfg, resolved_audio, fallback_key

        return None, None, matched_emo

    _weight_needs_healing = staticmethod(weight_needs_healing)
    _resolve_package_profile_defaults = staticmethod(resolve_package_profile_defaults)
    _resolve_profile_reference = staticmethod(resolve_profile_reference)
    _insert_new_profile = staticmethod(insert_new_profile)
    async def sync_with_db(self, conn: aiosqlite.Connection) -> int: return await _sync_with_db(self, conn)


def get_character_manager(characters_dir: Path | None = None) -> CharacterManager:
    """Returns singleton instance of CharacterManager."""
    return CharacterManager.get_instance(characters_dir)


def _voice_package(char_name: str, profiles: Any = None) -> CharacterPackage | None:
    """The valid package a voice of this name belongs to.

    With ``profiles``, a voice that only shares the package's alias or id while another voice carries
    the package's own name is a separate voice the player made, so it gets nothing from the package.
    """
    if not char_name:
        return None
    pkg = get_character_manager().get_character(char_name)
    if pkg is None or not pkg.is_valid:
        return None
    if profiles is not None:
        own_key = identity_key(pkg.manifest.name)
        if identity_key(char_name) != own_key and any(
            identity_key(getattr(row, "name", "") or "") == own_key for row in profiles
        ):
            return None
    return pkg


def get_character_work(char_name: str, *, profiles: Any = None) -> str | None:
    """The background work a character package declares; None when absent or invalid."""
    pkg = _voice_package(char_name, profiles)
    if pkg is None:
        return None
    return clean_character_work(getattr(pkg.manifest, "work", None))


def get_character_default_tts_speed(char_name: str, *, profiles: Any = None) -> float | None:
    """Manifest default speech speed; None when the package is missing or invalid."""
    pkg = _voice_package(char_name, profiles)
    if pkg is None:
        return None
    params = getattr(pkg.manifest, "default_voice_params", None)
    speed = getattr(params, "speed", None) if params is not None else None
    return float(speed) if speed is not None else None


__all__ = [
    "CharacterManager",
    "CharacterManifest",
    "CharacterPackage",
    "EmotionConfig",
    "VoiceParamsConfig",
    "_AUDIO_PROBE_CACHE",
    "get_character_default_tts_speed",
    "get_character_manager",
    "get_character_work",
]

