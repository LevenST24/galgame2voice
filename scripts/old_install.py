"""First start of a new version: offers to bring over what the version next to it holds.

Every release is unpacked into a folder of its own, so without this the chats, characters and
settings stay behind until four folders are copied by hand. The old install is only read.
"""

from datetime import datetime
import os
from pathlib import Path
import shutil
import sys

APP_EXE = "Galgame2Voice.exe"
DATABASE = "galgame2voice.db"
FOLDERS = ("characters", "backgrounds", "audio", "data")
# What only means something to the old install, or is made again when needed. The database is copied last, on its own.
_LEAVE_IN_DATA = {
    DATABASE, f"{DATABASE}-wal", f"{DATABASE}-shm", f"{DATABASE}-journal", "desktop_instance.json", "instance.lock",
    "engine_cache", "character_import", "character_create",
}
_SPARE_BYTES = 500 * 1024 * 1024


def _last_used(install: Path) -> float:
    """When the install last wrote to its database; the write-ahead file is newer while it was not closed cleanly.

    Reading the database can leave an empty write-ahead file, which says nothing.
    """
    database, ahead = install / "data" / DATABASE, install / "data" / f"{DATABASE}-wal"
    written = [database.stat()] + ([ahead.stat()] if ahead.is_file() else [])
    return max((item.st_mtime for item in written if item.st_size), default=0.0)


def find_old_install(root: Path) -> Path | None:
    """The install used last among those unpacked beside this one, with a database this version can read.

    「全部解压」 puts the program folder into one named after the zip, so installs can also be a level apart.
    """
    from galgame2voice.database.backups import validate_backup
    from galgame2voice.database.migrations import CURRENT_SCHEMA_VERSION

    found: dict[Path, float] = {}
    for base in {root.parent, root.parent.parent}:
        try:
            beside = [folder for folder in base.iterdir() if folder.is_dir()]
        except OSError:
            continue
        for folder in beside:
            for install in (folder, folder / "Galgame2Voice"):
                try:
                    if (install / APP_EXE).is_file() and (install / "data" / DATABASE).is_file() and not install.samefile(root):
                        found[install] = _last_used(install)
                except OSError:
                    continue
    for install in sorted(found, key=lambda item: found[item], reverse=True):
        try:
            if validate_backup(install / "data" / DATABASE) <= CURRENT_SCHEMA_VERSION:
                return install
        except Exception:
            continue
    return None


def _left_out(install: Path):
    data = os.path.normcase(install / "data")
    return lambda folder, names: _LEAVE_IN_DATA.intersection(names) if os.path.normcase(folder) == data else set()


def _size(install: Path, name: str) -> int:
    total, left_out = 0, _left_out(install)
    for folder, folders, files in os.walk(install / name):
        skipped = left_out(folder, folders + files)
        folders[:] = [item for item in folders if item not in skipped]
        for file in files:
            if file not in skipped:
                try:
                    total += os.path.getsize(os.path.join(folder, file))
                except OSError:
                    pass
    return total


def _size_label(size: int) -> str:
    return f"{size / 1024 ** 3:.1f} GB" if size >= 1024 ** 3 else f"{max(1, size // 1024 ** 2)} MB"


def copy_old_install(install: Path, root: Path, sizes: dict[str, int]) -> None:
    """The database goes last: while it is missing, the next start offers to copy again."""
    from galgame2voice.config import get_settings
    from galgame2voice.database.backups import _snapshot
    from galgame2voice.services.sovits_installation import read_sovits_directory, write_sovits_directory_hint

    for name in FOLDERS:
        if (install / name).is_dir():
            if sizes[name]:
                print(f"  正在复制 {name}（{_size_label(sizes[name])}）……", flush=True)
            shutil.copytree(install / name, root / name, ignore=_left_out(install), dirs_exist_ok=True)
    if (install / ".env").is_file() and not (root / ".env").exists():
        shutil.copy2(install / ".env", root / ".env")
        get_settings.cache_clear()
    # An engine beside the old folder is kept as a path from there, which can lead elsewhere from here.
    engine = read_sovits_directory(install)
    if engine is not None and engine.is_dir():
        write_sovits_directory_hint(root, engine)
    pending = root / "data" / ".old_install.db"
    pending.unlink(missing_ok=True)
    try:
        _snapshot(install / "data" / DATABASE, pending)
        pending.replace(root / "data" / DATABASE)
    finally:
        pending.unlink(missing_ok=True)


def offer_old_install(root: Path) -> bool:
    """Asks once, before the first start creates a database. False when the start should not go on."""
    if (root / "data" / DATABASE).exists() or sys.stdin is None or not sys.stdin.isatty():
        return True
    install = find_old_install(root)
    if install is None:
        return True
    from scripts.desktop_instance import DesktopInstance

    sizes = {name: _size(install, name) for name in FOLDERS}
    total = sum(sizes.values()) + (install / "data" / DATABASE).stat().st_size
    used = datetime.fromtimestamp(_last_used(install))
    print(f"找到你之前用的版本：{install}")
    print(f"（上次使用：{used.year}年{used.month}月{used.day}日 {used:%H:%M}）")
    print(f"要把里面的聊天、角色、设置和语音复制到新版本吗？旧文件夹不会改动，需要 {_size_label(total)} 空间。")
    try:
        if input("直接按回车就复制；不需要就输入 n 再按回车：").strip().lower() in ("n", "no", "否", "不"):
            print("好的，这次从头开始。旧文件夹还在原处。")
            return True
        free = shutil.disk_usage(root).free
        if free < total + _SPARE_BYTES:
            print(f"磁盘空间不够：需要 {_size_label(total + _SPARE_BYTES)}，现在只剩 {_size_label(free)}。")
            print("请先清理这个磁盘，再重新双击「启动.bat」，到时会再问一次。")
            return False
        old = DesktopInstance(install)
        try:
            while not old.acquire():
                old.close()
                input("旧版本还开着。请先关闭它的启动窗口，再回到这里按回车：")
            copy_old_install(install, root, sizes)
        finally:
            old.close()
    except EOFError:
        return True  # The Windows NUL device reports isatty() but has nobody to answer.
    except Exception as exc:
        print(f"没有复制完：{exc}")
        print("旧文件夹没有改动。请重新双击「启动.bat」再试一次，到时会再问；想从头开始就输入 n。")
        return False
    print("复制好了。确认新版本里的聊天和角色都在之后，就可以删掉旧文件夹。")
    return True
