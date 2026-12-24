"""Pre-export validation for character packages (/api/characters/{character_id}/check & /export)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any, Literal

from pydantic import ValidationError

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.schemas.character_manifest import (
    CharacterManifest,
    emotion_audio_duration_error,
    emotion_audio_missing_error,
    emotion_audio_unreadable_error,
    manifest_json_error,
    manifest_schema_error,
    no_emotions_error,
    read_manifest_text,
)
from galgame2voice.services.builtin_characters import is_builtin_profile
from galgame2voice.services.character_behavior import BEHAVIOR_FILENAME, validate_behavior_file
from galgame2voice.services.character_manager import CharacterManager, get_character_manager
from galgame2voice.services.character_package import CharacterPackage
from galgame2voice.services.character_package_manifest import (
    WEIGHT_FIELDS,
    _build_normalized_manifest,
    _display_filename,
    _normalize_relative_asset_ref,
    resolve_pack_weight,
)
from galgame2voice.services.chat_pipelines.context_builder import _is_lookalike_voice
from galgame2voice.services.chat_pipelines.line_validation import EMOTIONS as CHAT_EMOTIONS
from galgame2voice.services.emotion_classifier import EMOTION_NAME_MAP
from galgame2voice.services.portrait_manifest import (
    _extract_raw_costumes,
    _find_missing_layers,
    _read_object,
    _resolve_valid_sprite_filename,
    _validate_v3,
)
from galgame2voice.utils.audio_spec import REFERENCE_AUDIO_MAX_SECONDS, REFERENCE_AUDIO_MIN_SECONDS
from galgame2voice.utils.path_guard import contains_traversal_payload

Severity = Literal["error", "warning"]

_SUPPORTED_MANIFEST_MAJORS = frozenset({1, 2})
_MANIFEST_VERSION_RE = re.compile(r"^(\d+)(?:\.\d+)*$")
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
_MAX_LISTED_MISSING_PORTRAIT_FILES = 3
_CHAT_EMOTION_SET = frozenset(CHAT_EMOTIONS)
_CHAT_EMOTION_LIST_TEXT = "、".join(CHAT_EMOTIONS)


@dataclass(frozen=True)
class PackCheckIssue:
    """Single validation issue reported for a character package."""

    severity: Severity
    code: str
    message: str
    path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"severity": self.severity, "code": self.code, "message": self.message, "path": self.path}


@dataclass(frozen=True)
class PackCheckReport:
    """Structured pre-export validation report for a character package."""

    character_id: int
    issues: tuple[PackCheckIssue, ...]
    weights_bytes: int = 0  # voice weight files the export will carry

    @property
    def errors(self) -> int:
        return sum(1 for item in self.issues if item.severity == "error")

    @property
    def warnings(self) -> int:
        return sum(1 for item in self.issues if item.severity == "warning")

    @property
    def ok(self) -> bool:
        return self.errors == 0

    @property
    def summary(self) -> str:
        err_items = [item for item in self.issues if item.severity == "error"]
        if not err_items:
            return "角色包检查通过"
        if len(err_items) == 1:
            return f"角色包导出前检查未通过：{err_items[0].message}"
        return f"角色包导出前检查未通过，发现 {len(err_items)} 个必须先改的问题：{err_items[0].message}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "character_id": self.character_id,
            "ok": self.ok,
            "errors": self.errors,
            "warnings": self.warnings,
            "issues": [item.to_dict() for item in self.issues],
            "weights_bytes": self.weights_bytes,
        }


def _add(issues: list[PackCheckIssue], severity: Severity, code: str, message: str, path: str | None = None) -> None:
    issues.append(PackCheckIssue(severity=severity, code=code, message=message, path=path))


def _find_manifest_entry(pack_root: Path) -> Path | None:
    exact = pack_root / "manifest.json"
    if exact.exists() or exact.is_symlink():
        return exact
    try:
        for entry in sorted(pack_root.iterdir(), key=lambda p: p.name.lower()):
            if entry.name.lower() == "manifest.json":
                return entry
    except OSError:
        return None
    return None


def _check_manifest_file(pack_root: Path, issues: list[PackCheckIssue]) -> tuple[dict[str, Any] | None, str]:
    entry = _find_manifest_entry(pack_root)
    if entry is None:
        _add(issues, "error", "manifest_missing", "角色包缺少 manifest.json，请补充合法的 manifest.json 后再导出。", "manifest.json")
        return None, "manifest.json"

    rel = entry.name
    if entry.is_symlink():
        _add(issues, "error", "pack_symlink", "manifest.json 不能是符号链接，请替换为普通文件后再导出。", rel)
        return None, rel

    try:
        resolved = entry.resolve()
    except OSError as exc:
        _add(issues, "error", "pack_path_escape", f"无法解析 {rel} 路径（{exc}），请确认文件位于角色包目录内。", rel)
        return None, rel

    if not resolved.is_relative_to(pack_root) or not resolved.is_file():
        _add(issues, "error", "pack_path_escape", f"{rel} 路径超出角色包目录或不是普通文件，请移回角色包根目录。", rel)
        return None, rel

    try:
        raw_data = json.loads(read_manifest_text(resolved))
    except Exception as exc:
        _add(issues, "error", "manifest_invalid_json", f"{manifest_json_error(exc)}，请修正 JSON 语法并以 UTF-8 编码保存。", rel)
        return None, rel

    if not isinstance(raw_data, dict):
        _add(issues, "error", "manifest_invalid_json", "manifest.json 根节点必须是 JSON 对象（{ ... }），请检查文件结构。", rel)
        return None, rel

    return dict(raw_data), rel


def _check_manifest_versions(raw_manifest: dict[str, Any], rel: str, issues: list[PackCheckIssue]) -> None:
    raw_mv = raw_manifest.get("manifest_version")
    # A missing manifest_version needs nothing from the author: the export writes 2.0.
    if raw_mv is not None and not (isinstance(raw_mv, str) and not raw_mv.strip()):
        mv_text = str(raw_mv).strip() if not isinstance(raw_mv, bool) else ""
        match = _MANIFEST_VERSION_RE.fullmatch(mv_text)
        major = int(match.group(1)) if match else None
        if major not in _SUPPORTED_MANIFEST_MAJORS:
            _add(
                issues,
                "error",
                "unsupported_manifest_version",
                f"manifest_version「{raw_mv}」的主版本不受当前程序支持（仅支持 1.x / 2.x），请将 manifest_version 改为 2.0。",
                rel,
            )

    if "version" in raw_manifest:
        raw_ver = raw_manifest.get("version")
        if not isinstance(raw_ver, str) or not _SEMVER_RE.fullmatch(raw_ver.strip()):
            _add(
                issues,
                "warning",
                "version_format",
                f"manifest.json 中的版本号「{raw_ver}」不是 x.y.z 格式（例如 1.0.0），建议改为三位语义化版本号。",
                rel,
            )


def _check_manifest_schema(raw_manifest: dict[str, Any], rel: str, issues: list[PackCheckIssue], *, empty_text_emotions: set[str]) -> None:
    try:
        CharacterManifest.model_validate(raw_manifest)
    except ValidationError as exc:
        other = [
            e for e in exc.errors()
            if not (len(e.get("loc", ())) == 3 and e["loc"][0] == "emotions" and str(e["loc"][1]) in empty_text_emotions and e["loc"][2] == "text")
        ]
        if other:
            _add(issues, "error", "manifest_invalid_schema", f"{manifest_schema_error(exc)}，请修正 manifest.json 中的对应字段。", rel)
    except Exception as exc:
        _add(issues, "error", "manifest_invalid_schema", f"{manifest_schema_error(exc)}，请修正 manifest.json 中的对应字段。", rel)


def _check_weights(
    profile: Any,
    raw_manifest: dict[str, Any],
    pack_root: Path | None,
    rel: str,
    issues: list[PackCheckIssue],
    *,
    include_assets: bool,
) -> int:
    """Reports weight problems; returns how many bytes of weights the export will carry."""
    resolved_weights = {
        field_key: resolve_pack_weight(field_key, raw_manifest, profile, pack_root)
        for field_key, _profile_attr in WEIGHT_FIELDS
    }
    configured = {k: item for k, item in resolved_weights.items() if item.status != "unconfigured"}
    if not configured:
        _add(issues, "warning", "text_only_no_weights", "未配置 GPT / SoVITS 语音权重，导出后只能文字聊天，无法合成语音。", rel if pack_root is not None else None)
        return 0
    if len(configured) == 1:
        present_key, present_item = next(iter(configured.items()))
        missing_key = "sovits_weights" if present_key == "gpt_weights" else "gpt_weights"
        prefix = "manifest.json " if present_item.source == "manifest" else ""
        _add(issues, "warning", "text_only_no_weights", f"{prefix}仅配置了单侧语音权重（缺少 {missing_key}），导出后可能无法合成语音，请补齐两项权重或均留空作为纯文字角色。", rel if pack_root is not None else None)
    if not include_assets:
        return 0

    labels = {"gpt_weights": "GPT 权重", "sovits_weights": "SoVITS 权重"}
    for field_key, item in configured.items():
        label = labels[field_key]
        if item.source == "manifest":
            if pack_root is None:
                continue
            raw_val = item.raw_value or ""
            if item.status == "outside_pack":
                # Weights often live in the GPT-SoVITS folder. The export drops paths that lead outside
                # the pack (host paths, ../) and the result still imports as a pack without that model.
                _add(
                    issues,
                    "warning",
                    "weight_outside_pack",
                    f"{label}「{raw_val}」不在角色包目录内，导出的角色包不含该权重，对方需要自己配置。想一起带上，就把文件放进角色包目录，再到「角色与会话」的「语音权重」里重新选一次。",
                    raw_val.replace("\\", "/"),
                )
            elif item.status == "path_escape":
                _add(issues, "error", "pack_path_escape", f"{label}路径「{raw_val}」包含越界路径，请改为角色包内的相对路径。", raw_val.replace("\\", "/"))
            elif item.status == "missing":
                rel_weight = item.manifest_ref or raw_val
                _add(issues, "error", "weight_missing", f"manifest.json 引用的 {label}文件不存在（{rel_weight}），请补齐该文件或清空 {field_key} 字段。", rel_weight)
            elif item.status == "in_pack" and item.resolved_file is not None and CharacterManager._is_empty_file(str(item.resolved_file)):
                rel_weight = item.manifest_ref or raw_val
                _add(issues, "error", "weight_empty", f"{label}文件「{rel_weight}」是空文件（0 字节），请重新放入完整的模型文件。", rel_weight)
            continue

        filename = item.display_name or _display_filename(item.raw_value or "")
        if item.status == "bundled":
            size_mb = max(1, round(item.resolved_file.stat().st_size / (1024 * 1024))) if item.resolved_file else 1
            _add(
                issues,
                "warning",
                "weight_bundled",
                f"导出时会带上正在使用的 {label}「{filename}」（约 {size_mb} MB），对方导入后就能出声。不想分享声音，请勾选「轻量包」。",
                filename,
            )
        elif item.status == "outside_pack":
            _add(
                issues,
                "warning",
                "weight_outside_pack",
                f"角色音色中配置的 {label}「{filename}」不在角色包目录内，导出的角色包不含该权重，对方需要自己配置。想一起带上，就把文件放进角色包目录，再到「角色与会话」的「语音权重」里重新选一次。",
                filename,
            )
        elif item.status == "missing":
            _add(
                issues,
                "warning",
                "profile_weight_missing",
                f"角色音色中配置的 {label}文件「{filename}」找不到，导出的角色包不含该权重。",
                filename,
            )
        elif item.status == "in_pack" and item.resolved_file is not None and CharacterManager._is_empty_file(str(item.resolved_file)):
            rel_weight = item.manifest_ref or filename
            _add(issues, "error", "weight_empty", f"{label}文件「{rel_weight}」是空文件（0 字节），请重新放入完整的模型文件。", rel_weight)

    carried = {i.resolved_file for i in configured.values() if i.status in ("in_pack", "bundled") and i.resolved_file is not None}
    return sum(path.stat().st_size for path in carried)


def _check_emotions(raw_manifest: dict[str, Any], pack_root: Path | None, rel: str, issues: list[PackCheckIssue], *, include_assets: bool) -> set[str]:
    empty_text_emotions: set[str] = set()
    raw_emotions = raw_manifest.get("emotions")
    if not isinstance(raw_emotions, dict) or not raw_emotions:
        if pack_root is not None and include_assets and raw_manifest.get("text_only") is not True:
            _add(issues, "error", "no_emotions", f"{no_emotions_error()}，请在 manifest.json 中至少配置一个情绪及其参考音频。", rel)
        return empty_text_emotions

    raw_default_emo = raw_manifest.get("default_emotion")
    if isinstance(raw_default_emo, str) and raw_default_emo.strip() and CharacterManager._match_emotion_key(raw_emotions, raw_default_emo) is None:
        _add(issues, "warning", "default_emotion_missing", f"manifest.json 中的默认情绪「{raw_default_emo}」不在 emotions 列表中，请修改 default_emotion 或补充对应情绪配置。", rel)

    pkg_container: CharacterPackage | None = None
    if pack_root is not None and include_assets:
        dummy = CharacterManifest(
            id=str(raw_manifest.get("id") or pack_root.name or "pack")[:100],
            name=str(raw_manifest.get("name") or pack_root.name or "pack")[:100],
        )
        pkg_container = CharacterPackage(folder_path=pack_root, manifest=dummy)

    seen_paths: dict[Path, str] = {}
    seen_hashes: dict[str, str] = {}
    valid_emo_map = {k: v for k, v in raw_emotions.items() if isinstance(k, str) and isinstance(v, dict)}
    default_candidates = CharacterManager.iter_default_emotion_candidates(
        SimpleNamespace(default_emotion=raw_default_emo), valid_emo_map
    )
    effective_default_emo = default_candidates[0][0] if default_candidates else None
    for emo_name, emo_val in raw_emotions.items():
        if not isinstance(emo_name, str) or not isinstance(emo_val, dict):
            continue
        emo_stripped = emo_name.strip()
        emo_lower = emo_stripped.lower()
        if emo_lower not in _CHAT_EMOTION_SET and emo_name != effective_default_emo:
            suggested = EMOTION_NAME_MAP.get(emo_stripped) or EMOTION_NAME_MAP.get(emo_lower)
            if suggested in _CHAT_EMOTION_SET:
                _add(
                    issues,
                    "warning",
                    "emotion_name_unused",
                    f"情绪「{emo_name}」不是聊天使用的情绪名，聊天里不会用到这段音频；把名字改成 {suggested} 即可。",
                    rel,
                )
            else:
                _add(
                    issues,
                    "warning",
                    "emotion_name_unused",
                    f"情绪「{emo_name}」不是聊天使用的情绪名，聊天里不会用到这段音频；聊天仅使用这 7 种情绪名：{_CHAT_EMOTION_LIST_TEXT}。",
                    rel,
                )
        raw_text = emo_val.get("text")
        if not isinstance(raw_text, str) or not raw_text.strip():
            empty_text_emotions.add(emo_name)
            _add(issues, "error", "emotion_text_empty", f"情绪「{emo_name}」的参考文本为空，语音引擎无法对齐参考音频，请在 manifest.json 中填写对应的参考文本。", rel)
        if not include_assets or pkg_container is None or pack_root is None:
            continue

        raw_audio = emo_val.get("audio")
        if not isinstance(raw_audio, str) or not raw_audio.strip():
            _add(issues, "error", "emotion_audio_missing", f"情绪「{emo_name}」未填写参考音频路径，请在 manifest.json 中补充 audio 字段。", rel)
            continue
        if contains_traversal_payload(raw_audio):
            _add(issues, "error", "pack_path_escape", f"情绪「{emo_name}」的参考音频路径「{raw_audio}」包含越界路径，请改为包内相对路径。", raw_audio.replace("\\", "/"))
            continue
        norm_audio = _normalize_relative_asset_ref(raw_audio, pack_root)
        if norm_audio is None:
            _add(issues, "error", "emotion_audio_missing", f"情绪「{emo_name}」的参考音频路径「{raw_audio}」不在角色包目录内，请将音频放入角色包并改用相对路径。", raw_audio.replace("\\", "/"))
            continue

        resolved_audio, case_amb = pkg_container.find_audio_path(norm_audio, package_only=True)
        if resolved_audio is None or not resolved_audio.is_file():
            detail = emotion_audio_missing_error(emo_name, norm_audio) + ("（存在仅大小写不同的同名文件）" if case_amb else "")
            _add(issues, "error", "emotion_audio_missing", f"{detail}，请补齐该音频文件或修正 manifest.json 中的路径。", norm_audio)
            continue

        canonical = resolved_audio.resolve()
        if canonical in seen_paths:
            _add(issues, "error", "emotion_audio_duplicate", f"情绪「{emo_name}」与「{seen_paths[canonical]}」指向同一个参考音频文件，导入时会报错，请为不同情绪准备独立的参考音频。", norm_audio)
        else:
            seen_paths[canonical] = emo_name

        file_hash, duration, read_err = CharacterManager._probe_audio_file(resolved_audio, canonical)
        if read_err is not None:
            _add(issues, "error", "emotion_audio_unreadable", f"情绪「{emo_name}」的参考音频无法读取（{read_err}），请更换有效的音频文件。", norm_audio)
            continue
        if file_hash is not None:
            if file_hash in seen_hashes and seen_hashes[file_hash] != emo_name:
                _add(issues, "error", "emotion_audio_duplicate", f"情绪「{emo_name}」的参考音频与「{seen_hashes[file_hash]}」内容完全重复，导入时会报错，请更换不同的参考音频。", norm_audio)
            else:
                seen_hashes[file_hash] = emo_name

        if duration is None:
            _add(issues, "error", "emotion_audio_unreadable", f"{emotion_audio_unreadable_error(emo_name, norm_audio)}，请检查文件是否损坏或重新转为 wav 格式。", norm_audio)
        elif not (REFERENCE_AUDIO_MIN_SECONDS <= duration <= REFERENCE_AUDIO_MAX_SECONDS):
            _add(issues, "error", "emotion_audio_duration", f"{emotion_audio_duration_error(emo_name, duration, norm_audio)}，语音引擎会拒收，请裁剪或更换为 3–10 秒的音频。", norm_audio)

    return empty_text_emotions


def _check_behavior(pack_root: Path, issues: list[PackCheckIssue]) -> bytes | None:
    cfg, behavior_path, behavior_err = validate_behavior_file(pack_root)
    if behavior_err is not None:
        if behavior_path is not None and (
            behavior_path.is_symlink() or "符号链接" in behavior_err or "超出" in behavior_err
        ):
            code = "pack_symlink" if (behavior_path.is_symlink() or "符号链接" in behavior_err) else "pack_path_escape"
            _add(issues, "error", code, f"{behavior_err}，请替换为角色包目录内的普通文件。", BEHAVIOR_FILENAME)
        else:
            _add(issues, "warning", "behavior_invalid", f"behavior.json 无效（{behavior_err}），导出时会被略去，请修正后再导出。", BEHAVIOR_FILENAME)
        return None
    if cfg is None:
        return None
    return (json.dumps(cfg.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _format_missing_portrait_files(missing_paths: list[str], *, kind: str) -> str:
    if len(missing_paths) <= _MAX_LISTED_MISSING_PORTRAIT_FILES:
        return f"立绘引用的{kind}文件缺失（{'、'.join(missing_paths)}），显示时对应立绘会缺失，请补齐文件或更新立绘清单。"
    sample = "、".join(missing_paths[:_MAX_LISTED_MISSING_PORTRAIT_FILES])
    return f"立绘共有 {len(missing_paths)} 个{kind}文件缺失（例如 {sample} 等），显示时部分立绘会缺失，请补齐文件或更新立绘清单。"


def _check_manifest_portrait_defaults(manifest_portrait: Any, costume_ids: set[str], face_ids: set[str] | None, issues: list[PackCheckIssue]) -> None:
    if not isinstance(manifest_portrait, dict):
        return
    m_costume = manifest_portrait.get("default_costume")
    if isinstance(m_costume, str) and m_costume.strip() and m_costume not in costume_ids:
        _add(issues, "warning", "portrait_default_missing", f"manifest.json 指定的默认立绘服装「{m_costume}」在立绘清单中不存在，请检查 portrait 配置。", "manifest.json")
    if face_ids is not None:
        m_face = manifest_portrait.get("default_face") or manifest_portrait.get("default_expression")
        if isinstance(m_face, str) and m_face.strip() and m_face not in face_ids:
            _add(issues, "warning", "portrait_default_missing", f"manifest.json 指定的默认立绘表情「{m_face}」在立绘清单中不存在，请检查 portrait 配置。", "manifest.json")


def _check_portrait_v3(portrait_dir: Path, manifest_portrait: Any, issues: list[PackCheckIssue], *, include_assets: bool) -> None:
    raw_v3 = _read_object(portrait_dir / "layers.json")
    if raw_v3 is None:
        _add(issues, "warning", "portrait_manifest_invalid", "立绘清单 portrait/layers.json 不是合法的 JSON 对象，导出后立绘无法加载，请修正文件。", "portrait/layers.json")
        return
    valid, reason = _validate_v3(portrait_dir, raw_v3)
    if not valid:
        is_def = any(k in reason for k in ("defaultOutfit", "defaultPose", "defaultFace"))
        msg = f"立绘清单 portrait/layers.json 中的默认服装或默认表情配置无效（{reason}），请修正。" if is_def else f"立绘清单 portrait/layers.json 校验失败（{reason}），导出后立绘可能无法显示。"
        _add(issues, "warning", "portrait_default_missing" if is_def else "portrait_manifest_invalid", msg, "portrait/layers.json")
        return
    _check_manifest_portrait_defaults(manifest_portrait, set(raw_v3["outfits"]), set(raw_v3["faces"]), issues)
    if include_assets:
        missing_ids = _find_missing_layers(portrait_dir, raw_v3["layers"])
        if missing_ids:
            missing_paths = sorted(f"portrait/{raw_v3['layers'][lid]['file']}" for lid in missing_ids)
            _add(issues, "warning", "portrait_assets_missing", _format_missing_portrait_files(missing_paths, kind="图层"), missing_paths[0] if len(missing_paths) == 1 else "portrait/layers")


def _check_portrait_whole(portrait_dir: Path, filename: str, is_legacy: bool, manifest_portrait: Any, issues: list[PackCheckIssue], *, include_assets: bool) -> None:
    rel_manifest = f"portrait/{filename}"
    raw_p = _read_object(portrait_dir / filename)
    if raw_p is None:
        _add(issues, "warning", "portrait_manifest_invalid", f"立绘清单 {rel_manifest} 不是合法的 JSON 对象，导出后立绘无法加载，请修正文件。", rel_manifest)
        return
    costumes = _extract_raw_costumes(raw_p, legacy=is_legacy)
    if costumes is None:
        _add(issues, "warning", "portrait_manifest_invalid", f"立绘清单 {rel_manifest} 缺少有效的 costumes 或 sprites 定义，导出后立绘无法加载。", rel_manifest)
        return

    costume_ids = {c["id"] for c in costumes}
    raw_def_costume = raw_p.get("default_costume")
    if isinstance(raw_def_costume, str) and raw_def_costume.strip() and raw_def_costume not in costume_ids:
        _add(issues, "warning", "portrait_default_missing", f"立绘清单中的默认服装「{raw_def_costume}」不在 costumes 列表中，请修正 default_costume。", rel_manifest)

    declared_faces: set[str] = set()
    if not is_legacy:
        raw_faces, raw_pools = raw_p.get("faces"), raw_p.get("expression_sets")
        if not isinstance(raw_faces, dict) or not raw_faces or not isinstance(raw_pools, dict) or not raw_pools:
            _add(issues, "warning", "portrait_manifest_invalid", f"立绘清单 {rel_manifest} 缺少有效的 faces 或 expression_sets 定义，导出后立绘无法加载。", rel_manifest)
            return
        declared_faces.update(str(k) for k in raw_faces)
    elif isinstance(raw_p.get("sprites"), dict):
        for entries in raw_p["sprites"].values():
            if isinstance(entries, dict):
                declared_faces.update(str(k) for k in entries)

    raw_def_face = raw_p.get("default_face") or raw_p.get("default_expression")
    if isinstance(raw_def_face, str) and raw_def_face.strip() and raw_def_face not in declared_faces:
        _add(issues, "warning", "portrait_default_missing", f"立绘清单中的默认表情「{raw_def_face}」不存在，请修正 {rel_manifest}。", rel_manifest)
    _check_manifest_portrait_defaults(manifest_portrait, costume_ids, declared_faces, issues)

    if include_assets:
        resolved_portrait = portrait_dir.resolve()
        missing_sprites: list[str] = []
        for costume in costumes:
            cid = costume["id"]
            entries = raw_p["sprites"].get(cid) if is_legacy else costume.get("sprites")
            if not isinstance(entries, dict):
                continue
            for face_id, sprite in entries.items():
                if isinstance(sprite, dict) and _resolve_valid_sprite_filename(portrait_dir, resolved_portrait, cid, sprite.get("file")) is None:
                    file_label = str(sprite.get("file") or face_id).replace("\\", "/").rsplit("/", 1)[-1]
                    missing_sprites.append(f"portrait/{cid}/{file_label}")
        if missing_sprites:
            missing_sprites.sort()
            _add(issues, "warning", "portrait_assets_missing", _format_missing_portrait_files(missing_sprites, kind="图片"), missing_sprites[0] if len(missing_sprites) == 1 else "portrait")


def _check_portrait(
    pack_root: Path,
    raw_manifest: dict[str, Any],
    issues: list[PackCheckIssue],
    *,
    include_assets: bool,
) -> None:
    manifest_portrait = raw_manifest.get("portrait")
    if isinstance(manifest_portrait, dict) and manifest_portrait.get("enabled") is False:
        return

    portrait_dir = pack_root / "portrait"
    if not portrait_dir.exists() or portrait_dir.is_symlink() or not portrait_dir.is_dir():
        if manifest_portrait and include_assets:
            _add(issues, "warning", "portrait_manifest_invalid", "manifest.json 配置了立绘，但角色包内缺少 portrait/ 目录与立绘清单，导出后将不显示立绘。", "portrait")
        return

    if (portrait_dir / "layers.json").is_file():
        _check_portrait_v3(portrait_dir, manifest_portrait, issues, include_assets=include_assets)
        return
    for filename, is_legacy in (("expressions.json", False), ("manifest.json", True)):
        if (portrait_dir / filename).is_file():
            _check_portrait_whole(portrait_dir, filename, is_legacy, manifest_portrait, issues, include_assets=include_assets)
            return

    if manifest_portrait and include_assets:
        _add(issues, "warning", "portrait_manifest_invalid", "manifest.json 启用了立绘，但 portrait/ 目录下缺少 layers.json、expressions.json 或 manifest.json。", "portrait")


def _check_tree_and_export_limits(
    profile: Any,
    existing_manifest: dict[str, Any],
    pack_root: Path | None,
    behavior_bytes: bytes | None,
    issues: list[PackCheckIssue],
    *,
    include_assets: bool,
    include_weights: bool = True,
    max_files: int,
    max_bytes: int,
) -> None:
    from galgame2voice.services import character_package_export as cpe

    manifest_dict = _build_normalized_manifest(
        profile,
        existing_manifest,
        pack_root,
        include_assets=include_assets,
        include_weights=include_weights,
    )
    manifest_bytes = (json.dumps(manifest_dict, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    virtual_sizes = [len(manifest_bytes), *([len(behavior_bytes)] if behavior_bytes is not None else [])]

    asset_entries: list[tuple[str, Path, int]] = []
    if include_assets and pack_root is not None:
        try:
            asset_entries = cpe._collect_export_assets(
                pack_root, existing_manifest, profile, include_weights=include_weights
            )
        except cpe.CharacterExportUnsafePackError as exc:
            msg = str(exc)
            is_symlink = "符号链接" in msg
            rel_path = msg.rsplit("：", 1)[-1].strip() if (is_symlink and "：" in msg) else None
            _add(issues, "error", "pack_symlink" if is_symlink else "pack_path_escape", f"{msg}，请删除符号链接或移出越界文件后再导出。", rel_path or None)
            return

    total_files = len(virtual_sizes) + len(asset_entries)
    if total_files > max_files:
        _add(issues, "error", "export_too_many_files", f"角色包文件数量超过导出上限（{total_files} > {max_files}），请清理多余文件后再导出。")

    total_bytes = sum(virtual_sizes) + sum(size for _, _, size in asset_entries)
    if total_bytes > max_bytes:
        _add(issues, "error", "export_too_large", f"角色包总大小超过导出上限（{total_bytes} 字节 > {max_bytes} 字节），请精简资源文件后再导出。")


def check_character_package_sync(
    character_id: int,
    profile: Any,
    pack_folder: Path | None,
    characters_dir: Path,
    *,
    include_assets: bool = True,
    include_weights: bool = True,
    max_files: int | None = None,
    max_bytes: int | None = None,
) -> PackCheckReport:
    """Runs synchronous pre-export checks against a character profile and optional local pack folder."""
    from galgame2voice.services import character_package_export as cpe

    eff_max_files = cpe.MAX_EXPORT_FILES if max_files is None else max_files
    eff_max_bytes = cpe.MAX_EXPORT_UNCOMPRESSED_BYTES if max_bytes is None else max_bytes
    issues: list[PackCheckIssue] = []

    if is_builtin_profile(profile):
        _add(issues, "error", "builtin_character", f"内置角色「{profile.name}」不支持导出为角色包，请改选本地角色包。")
        return PackCheckReport(character_id=character_id, issues=tuple(issues))

    pack_root: Path | None = None
    if pack_folder is not None:
        try:
            pack_root = cpe._validate_pack_root(pack_folder, characters_dir)
        except cpe.CharacterExportUnsafePackError as exc:
            msg = str(exc)
            _add(issues, "error", "pack_symlink" if "符号链接" in msg else "pack_path_escape", f"{msg}，请将角色包作为普通目录放在 characters/ 下。")
            return PackCheckReport(character_id=character_id, issues=tuple(issues))

    weights_bytes = 0
    raw_manifest: dict[str, Any] = {}
    manifest_rel = "manifest.json"
    if pack_root is not None:
        parsed, manifest_rel = _check_manifest_file(pack_root, issues)
        if parsed is not None:
            raw_manifest = parsed
            _check_manifest_versions(raw_manifest, manifest_rel, issues)
            empty_text = _check_emotions(raw_manifest, pack_root, manifest_rel, issues, include_assets=include_assets)
            _check_manifest_schema(raw_manifest, manifest_rel, issues, empty_text_emotions=empty_text)
            if include_weights:
                weights_bytes = _check_weights(profile, raw_manifest, pack_root, manifest_rel, issues, include_assets=include_assets)
            _check_portrait(pack_root, raw_manifest, issues, include_assets=include_assets)
    elif include_weights:
        weights_bytes = _check_weights(profile, raw_manifest, None, manifest_rel, issues, include_assets=include_assets)

    behavior_bytes = _check_behavior(pack_root, issues) if pack_root is not None else None
    _check_tree_and_export_limits(
        profile, raw_manifest, pack_root, behavior_bytes, issues,
        include_assets=include_assets, include_weights=include_weights,
        max_files=eff_max_files, max_bytes=eff_max_bytes,
    )
    return PackCheckReport(character_id=character_id, issues=tuple(issues), weights_bytes=weights_bytes)


def _resolve_pack_folder_for_check(profile: Any, character_manager: CharacterManager) -> Path | None:
    pkg = character_manager.get_character(profile.name)
    if pkg is None and getattr(profile, "package_id", None):
        pkg = character_manager.get_character(str(profile.package_id))
    folder = getattr(pkg, "folder", None) if pkg is not None else None
    return Path(folder) if folder is not None else None


async def check_character_package(
    character_id: int,
    *,
    include_assets: bool = True,
    include_weights: bool = True,
    character_manager: CharacterManager | None = None,
    max_files: int | None = None,
    max_bytes: int | None = None,
) -> PackCheckReport:
    """Checks a character package by DB profile ID before export."""
    from galgame2voice.services import character_package_export as cpe

    if character_id < 1:
        raise cpe.CharacterExportNotFoundError(f"Character with ID {character_id} not found")

    async with get_db() as conn:
        profile = await crud.get_voice_profile(conn, character_id)
        if profile is None:
            raise cpe.CharacterExportNotFoundError(f"Character with ID {character_id} not found")
        if is_builtin_profile(profile):
            mgr_dir = (character_manager or get_character_manager()).characters_dir
            return check_character_package_sync(
                character_id, profile, None, mgr_dir,
                include_assets=include_assets, include_weights=include_weights,
                max_files=max_files, max_bytes=max_bytes,
            )
        is_lookalike = await _is_lookalike_voice(conn, profile.name, profile)

    mgr = character_manager if character_manager is not None else cpe.get_character_manager()
    pack_folder = None if is_lookalike else await asyncio.to_thread(_resolve_pack_folder_for_check, profile, mgr)
    return await asyncio.to_thread(
        check_character_package_sync,
        character_id, profile, pack_folder, mgr.characters_dir,
        include_assets=include_assets, include_weights=include_weights,
        max_files=max_files, max_bytes=max_bytes,
    )


__all__ = [
    "PackCheckIssue",
    "PackCheckReport",
    "check_character_package",
    "check_character_package_sync",
]
