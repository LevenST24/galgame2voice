"""Leaves out the emotions of a package being imported whose reference clip cannot be used, so the rest still works."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from galgame2voice.schemas.character_manifest import CharacterManifest, read_manifest_text
from galgame2voice.services.character_manager import CharacterManager, CharacterPackage
from galgame2voice.utils.path_guard import contains_traversal_payload

logger = logging.getLogger("galgame2voice.services.character_package_salvage")


def _drop_unusable_emotions(folder: Path) -> list[str]:
    """Rewrites the manifest without its unusable emotions; returns their names. The package stays untouched
    when every clip is fine, when none is, or when it has a problem of another kind."""
    manifest_path = folder / "manifest.json"
    try:
        raw = json.loads(read_manifest_text(manifest_path))
        manifest = CharacterManifest.model_validate(raw)
    except (OSError, ValueError):
        return []  # The import check explains it.
    if any(contains_traversal_payload(emo.audio) for emo in manifest.emotions.values()):
        return []  # Not a careless mistake: the whole package is refused.

    problems = CharacterManager.find_emotion_problems(CharacterPackage(folder, manifest), manifest)
    if not problems:
        return []
    kept = {name: value for name, value in raw["emotions"].items() if name not in problems}
    if not kept:
        return []  # Nothing left to speak with; the import check lists every reason.

    raw["emotions"] = kept
    default = str(raw.get("default_emotion") or "gentle")
    if CharacterManager._match_emotion_key(kept, default) is None:
        raw["default_emotion"] = CharacterManager._match_emotion_key(kept, "gentle") or next(iter(kept))
    manifest_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.warning(
        "导入角色包「%s」时跳过了 %d 种情绪：%s",
        manifest.name, len(problems), "；".join(reason for reasons in problems.values() for reason in reasons),
    )
    return list(problems)


def drop_unusable_emotions(staged: list[tuple[str, Path]]) -> dict[Path, list[str]]:
    """Runs over every staged package; returns the left-out emotions by unpacked folder."""
    return {folder: dropped for _name, folder in staged if (dropped := _drop_unusable_emotions(folder))}
