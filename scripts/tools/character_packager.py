"""
Character Package Tool (validate, pack, install) for Galgame2Voice.

Usage:
    # 1. Validate a character package directory:
    python scripts/tools/character_packager.py validate characters/四季夏目

    # 2. Package a character folder into a .zip archive:
    python scripts/tools/character_packager.py pack characters/四季夏目 --output dist/natsume.zip

    # 3. Install a character package from a .zip archive:
    python scripts/tools/character_packager.py install dist/natsume.zip --target-dir characters/
"""

import argparse
import json
import os
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

# Ensure UTF-8 output on Windows consoles
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# Add project root to sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# E402: this import must follow the sys.path bootstrap above, otherwise the
# script cannot find the package when it is executed directly from a checkout.
from galgame2voice.schemas.character_manifest import (  # noqa: E402
    manifest_json_error,
    read_manifest_text,
    validate_character_package,
)
from galgame2voice.services.character_behavior import (  # noqa: E402
    BEHAVIOR_FILENAME,
    clear_behavior_config_cache,
    validate_behavior_file,
)
from galgame2voice.services.character_package_import import _resolve_folder_name  # noqa: E402

IGNORED_PATTERNS = {
    "__pycache__",
    ".pytest_cache",
    ".DS_Store",
    "Thumbs.db",
    ".git",
    ".gitignore",
}


def should_ignore(path: Path) -> bool:
    for part in path.parts:
        if part in IGNORED_PATTERNS or part.endswith(".pyc") or part.endswith(".tmp"):
            return True
    return False


def _behavior_archive_name(rel_path: Path) -> str:
    """Canonicalizes root-level behavior.json casing when packaging or installing."""
    if len(rel_path.parts) == 1 and rel_path.name.lower() == BEHAVIOR_FILENAME:
        return BEHAVIOR_FILENAME
    return str(rel_path)


def cmd_validate(character_dir: Path) -> int:
    char_dir = Path(character_dir).resolve()
    print(f"[*] 正在验证角色包: {char_dir}")
    if not char_dir.exists():
        print(f"[ERROR] 路径不存在: {char_dir}", file=sys.stderr)
        return 1

    is_valid, errors = validate_character_package(char_dir)
    behavior_cfg, behavior_path, behavior_err = validate_behavior_file(char_dir)
    if behavior_err is not None:
        is_valid = False
        label = behavior_path.name if behavior_path is not None else BEHAVIOR_FILENAME
        errors = [*errors, f"行为配置 ({label}): {behavior_err}"]

    if is_valid:
        manifest_path = char_dir / "manifest.json"
        data = json.loads(read_manifest_text(manifest_path))
        name = data.get("name", "Unknown")
        emotions_count = len(data.get("emotions", {}))
        print("[OK] 角色包验证通过!")
        print(f"     角色名称: {name}")
        print(f"     情感槽位: {emotions_count} 个")
        print("     音频时长: 全部符合 [3.0s, 10.0s] 约束")
        if behavior_cfg is not None:
            print(
                f"     行为配置: {BEHAVIOR_FILENAME} "
                f"(正向 {len(behavior_cfg.positive_keywords)} / 负向 {len(behavior_cfg.negative_keywords)} "
                f"/ 彩蛋 {len(behavior_cfg.easter_eggs)} / 阶段 {len(behavior_cfg.relationship_stages)} "
                f"/ 里程碑 {len(behavior_cfg.milestones)})"
            )
        return 0
    else:
        print(f"[FAIL] 角色包验证失败，发现 {len(errors)} 处问题:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1


def cmd_pack(character_dir: Path, output_zip: Path, force: bool = False) -> int:
    char_dir = Path(character_dir).resolve()
    if not force:
        ret = cmd_validate(char_dir)
        if ret != 0:
            print("[ERROR] 验证未通过，终止打包 (可加 --force 强制打包)", file=sys.stderr)
            return ret
    else:
        _cfg, _bpath, behavior_err = validate_behavior_file(char_dir)
        if behavior_err is not None:
            print(f"[WARN] 强制打包包含异常行为配置: {behavior_err}", file=sys.stderr)

    out_path = Path(output_zip).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    print(f"[*] 正在打包到: {out_path} ...")
    file_count = 0
    packed_behavior = False
    with os.scandir(char_dir) as root_entries:
        has_canonical_behavior = any(
            entry.name == BEHAVIOR_FILENAME and entry.is_file(follow_symlinks=False)
            for entry in root_entries
        )
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for root, _dirs, files in os.walk(char_dir):
            for file in files:
                full_path = Path(root) / file
                rel_path = full_path.relative_to(char_dir)
                # An output zip inside the package folder must not pack itself.
                if should_ignore(rel_path) or full_path.resolve() == out_path:
                    continue
                arcname = _behavior_archive_name(rel_path)
                if arcname == BEHAVIOR_FILENAME:
                    if has_canonical_behavior and rel_path.name != BEHAVIOR_FILENAME:
                        continue
                    if packed_behavior:
                        continue
                    packed_behavior = True
                zf.write(full_path, arcname=arcname)
                file_count += 1

    print(f"[OK] 打包成功! 共包含 {file_count} 个文件 -> {out_path}")
    return 0


def cmd_install(zip_path: Path, target_dir: Path, force: bool = False) -> int:
    src_zip = Path(zip_path).resolve()
    if not src_zip.is_file():
        print(f"[ERROR] ZIP 文件不存在: {src_zip}", file=sys.stderr)
        return 1

    dest_base = Path(target_dir).resolve()
    dest_base.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        print(f"[*] 正在解压临时验证: {src_zip.name} ...")
        with zipfile.ZipFile(src_zip, "r") as zf:
            for member in zf.infolist():
                # Prevent directory traversal attacks (zip slip)
                target = tmp_path / member.filename
                if not target.resolve().is_relative_to(tmp_path.resolve()):
                    print(f"[ERROR] 非法路径解压攻击防御: {member.filename}", file=sys.stderr)
                    return 1
            zf.extractall(tmp_path)

        manifest_path = tmp_path / "manifest.json"
        if not manifest_path.is_file():
            print("[ERROR] 压缩包内缺少根目录 manifest.json", file=sys.stderr)
            return 1

        behavior_cfg, behavior_path, behavior_err = validate_behavior_file(tmp_path)
        if not force:
            is_valid, errors = validate_character_package(tmp_path)
            if behavior_err is not None:
                is_valid = False
                label = behavior_path.name if behavior_path is not None else BEHAVIOR_FILENAME
                errors = [*errors, f"行为配置 ({label}): {behavior_err}"]
            if not is_valid:
                print("[ERROR] 解压包验证失败，终止安装:", file=sys.stderr)
                for err in errors:
                    print(f"  - {err}", file=sys.stderr)
                return 1
        elif behavior_err is not None:
            print(f"[WARN] 强制安装包含异常行为配置: {behavior_err}", file=sys.stderr)

        try:
            data = json.loads(read_manifest_text(manifest_path))
        except Exception as exc:
            print(f"[ERROR] {manifest_json_error(exc)}", file=sys.stderr)
            return 1
        char_name = data.get("name") or data.get("id") or "unnamed_character"

        # The same folder name the in-app importer uses: no separators, .. or reserved names.
        final_dest = dest_base / _resolve_folder_name(str(char_name))
        if final_dest.resolve().parent != dest_base:
            print(f"[ERROR] 角色名不能用作文件夹名: {char_name}", file=sys.stderr)
            return 1
        if final_dest.exists():
            print(f"[*] 目标角色目录已存在，正在更新: {final_dest}")
        else:
            final_dest.mkdir(parents=True, exist_ok=True)

        copied_behavior = False
        with os.scandir(tmp_path) as root_entries:
            has_canonical_behavior = any(
                entry.name == BEHAVIOR_FILENAME and entry.is_file(follow_symlinks=False)
                for entry in root_entries
            )
        for root, _dirs, files in os.walk(tmp_path):
            for file in files:
                src_file = Path(root) / file
                rel_file = src_file.relative_to(tmp_path)
                dest_name = _behavior_archive_name(rel_file)
                if dest_name == BEHAVIOR_FILENAME:
                    if has_canonical_behavior and rel_file.name != BEHAVIOR_FILENAME:
                        continue
                    if copied_behavior:
                        continue
                    copied_behavior = True
                dest_file = final_dest / Path(dest_name)
                dest_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dest_file)

        clear_behavior_config_cache()
        if behavior_cfg is not None:
            print(f"[OK] 角色 '{char_name}' 安装成功（含 {BEHAVIOR_FILENAME}）-> {final_dest}")
        else:
            print(f"[OK] 角色 '{char_name}' 安装成功 -> {final_dest}")
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Galgame2Voice 角色包打包与验证工具")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # validate
    val_p = subparsers.add_parser("validate", help="验证角色包目录规范与音频完整性")
    val_p.add_argument("character_dir", type=Path, help="角色包所在目录")

    # pack
    pack_p = subparsers.add_parser("pack", help="将角色目录打包为标准 .zip 文件")
    pack_p.add_argument("character_dir", type=Path, help="角色包所在目录")
    pack_p.add_argument("-o", "--output", type=Path, required=True, help="输出 .zip 路径")
    pack_p.add_argument("--force", action="store_true", help="跳过验证强制打包")

    # install
    inst_p = subparsers.add_parser("install", help="从 .zip 安装角色包到 characters/ 目录")
    inst_p.add_argument("zip_path", type=Path, help="角色包 .zip 文件路径")
    inst_p.add_argument("-t", "--target-dir", type=Path, default=PROJECT_ROOT / "characters", help="安装目标根目录")
    inst_p.add_argument("--force", action="store_true", help="跳过验证强制安装")

    args = parser.parse_args()

    if args.command == "validate":
        return cmd_validate(args.character_dir)
    elif args.command == "pack":
        return cmd_pack(args.character_dir, args.output, force=args.force)
    elif args.command == "install":
        return cmd_install(args.zip_path, args.target_dir, force=args.force)

    return 0


if __name__ == "__main__":
    sys.exit(main())
