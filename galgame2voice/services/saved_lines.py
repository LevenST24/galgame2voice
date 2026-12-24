"""Lines the player starred: a copy of the text and the voice, kept until the star is taken off."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import aiosqlite

from galgame2voice.database.commit_hooks import after_commit
from galgame2voice.database.session import immediate_transaction
from galgame2voice.utils.audio_concat import concat_wav_files

logger = logging.getLogger(__name__)

SAVED_AUDIO_DIR = "favorites"
# A reply from before lines were stored one by one is starred as a whole.
WHOLE_REPLY = -1
MAX_SAVED_LINES = 2000


class LineGoneError(LookupError):
    """The line to star is not in the chat any more."""


async def _read_line(conn: aiosqlite.Connection, message_id: int, line_index: int) -> dict[str, Any]:
    async with conn.execute(
        """
        SELECT m.session_id, m.content_chinese, m.content_japanese, m.audio_url, m.lines_json, m.created_at,
               COALESCE(v.name, '') AS character_name
        FROM messages m JOIN sessions s ON s.id = m.session_id
        LEFT JOIN voice_profiles v ON v.id = s.voice_profile_id
        WHERE m.id = ? AND m.role = 'assistant'
        """,
        (message_id,),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        raise LineGoneError
    session_id, zh, ja, audio_url, lines_json, said_at, name = tuple(row)
    urls = [audio_url]
    if lines_json is not None:
        try:
            lines = [line for line in json.loads(lines_json) if isinstance(line, dict)]
        except (TypeError, ValueError):
            lines = []
        # A whole reply whose voice was made again later is stored as its first line.
        line = next((item for item in lines if item.get("index") == max(line_index, 0)), None)
        if line is None:
            raise LineGoneError
        audio = line.get("audio") if isinstance(line.get("audio"), dict) else {}
        zh, ja, name = line.get("zh"), line.get("ja"), (line.get("act") or {}).get("by") or name or audio.get("voice_name")
        chunks = audio.get("chunks") if audio.get("status") == "ready" else None
        urls = [chunk.get("audio_url") for chunk in chunks or [] if isinstance(chunk, dict)]
    elif line_index != WHOLE_REPLY:
        raise LineGoneError
    return {
        "session_id": session_id, "character_name": name or "", "zh": zh or "", "ja": ja or "",
        "said_at": said_at, "urls": [url for url in urls if isinstance(url, str) and url],
    }


def _voice_files(audio_dir: Path, urls: list[str]) -> list[Path]:
    """The files behind ``/audio/`` addresses, or nothing when a part of the line is missing."""
    root = audio_dir.resolve()
    files = []
    for url in urls:
        path = unquote(urlsplit(url).path)
        file = (root / path.removeprefix("/audio/")).resolve()
        if not path.startswith("/audio/") or not file.is_relative_to(root) or not file.is_file():
            return []
        files.append(file)
    return files


def _copy_voice(audio_dir: Path, urls: list[str]) -> str:
    """Copies a line's voice where the cleaner does not look. Returns the new file's name, or ''."""
    sources = _voice_files(audio_dir, urls)
    if not sources:
        return ""
    folder = audio_dir / SAVED_AUDIO_DIR
    target = folder / f"{uuid.uuid4().hex}{sources[0].suffix.lower() if len(sources) == 1 else '.wav'}"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        if len(sources) == 1:
            shutil.copyfile(sources[0], target)
        elif not concat_wav_files(list(sources), target):
            raise OSError("could not join the parts of the line")
    except Exception as exc:
        logger.warning("Could not keep the voice of a starred line: %s", exc)
        target.unlink(missing_ok=True)
        return ""
    return target.name


def _delete_voice(audio_dir: Path, name: str) -> None:
    if name:
        try:
            (audio_dir / SAVED_AUDIO_DIR / Path(name).name).unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Could not delete the voice of a line no longer starred: %s", exc)


async def _saved_voice(conn: aiosqlite.Connection, message_id: int, line_index: int) -> str | None:
    async with conn.execute(
        "SELECT audio_file FROM saved_lines WHERE message_id = ? AND line_index = ?", (message_id, line_index)
    ) as cursor:
        row = await cursor.fetchone()
    return None if row is None else row[0]


async def save_line(conn: aiosqlite.Connection, audio_dir: Path, message_id: int, line_index: int) -> None:
    """Stars a line, or takes over its present voice when it already has a star."""
    line = await _read_line(conn, message_id, line_index)
    voice = await asyncio.to_thread(_copy_voice, audio_dir, line["urls"])
    replaced = ""
    try:
        async with immediate_transaction(conn):
            replaced = await _saved_voice(conn, message_id, line_index) or ""
            await conn.execute(
                """
                INSERT INTO saved_lines (message_id, line_index, session_id, character_name, zh, ja, audio_file, said_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(message_id, line_index) DO UPDATE SET
                    audio_file = CASE WHEN excluded.audio_file <> '' THEN excluded.audio_file ELSE audio_file END
                """,
                (message_id, line_index, line["session_id"], line["character_name"], line["zh"], line["ja"], voice,
                 line["said_at"]),
            )
    except BaseException:
        await asyncio.to_thread(_delete_voice, audio_dir, voice)
        raise
    if voice:
        await asyncio.to_thread(_delete_voice, audio_dir, replaced)


async def refresh_saved_voice(conn: aiosqlite.Connection, audio_dir: Path, message_id: int, line_index: int) -> None:
    """After 「重念」: a starred line keeps the new voice instead of the one it replaced."""
    async with conn.execute(
        "SELECT line_index FROM saved_lines WHERE message_id = ? AND line_index IN (?, ?)",
        (message_id, line_index, WHOLE_REPLY if line_index == 0 else line_index),
    ) as cursor:
        starred = [row[0] for row in await cursor.fetchall()]
    for index in starred:
        await save_line(conn, audio_dir, message_id, index)


async def reword_saved_line(
    conn: aiosqlite.Connection, audio_dir: Path, message_id: int, line_index: int, zh: str, ja: str
) -> None:
    """After 「改台词」: a starred line takes the new words, and lets go of the voice that says the old ones.

    The caller holds the transaction.
    """
    voice = await _saved_voice(conn, message_id, line_index)
    if voice is None:
        return
    await conn.execute(
        "UPDATE saved_lines SET zh = ?, ja = ?, audio_file = '' WHERE message_id = ? AND line_index = ?",
        (zh, ja, message_id, line_index),
    )
    after_commit(conn, lambda: _delete_voice(audio_dir, voice))


async def list_star_marks(conn: aiosqlite.Connection) -> list[dict[str, Any]]:
    """Which lines of the present chats are starred, for the backup file."""
    async with conn.execute(
        "SELECT l.message_id, l.line_index FROM saved_lines l JOIN messages m ON m.id = l.message_id "
        "ORDER BY l.saved_at, l.message_id, l.line_index"
    ) as cursor:
        return [{"id": f"m_{row[0]}", "line": row[1]} for row in await cursor.fetchall()]


async def restore_star(conn: aiosqlite.Connection, message_id: int, line_index: int) -> bool:
    """Stars a line of a chat that was just imported. The caller holds the transaction."""
    try:
        line = await _read_line(conn, message_id, line_index)
    except LineGoneError:
        return False
    # The chat was deleted here and comes back from its backup: its star still has the voice.
    async with conn.execute(
        "SELECT message_id FROM saved_lines WHERE line_index = ? AND zh = ? AND ja = ? AND datetime(said_at) IS datetime(?) "
        "AND message_id NOT IN (SELECT id FROM messages) LIMIT 1",
        (line_index, line["zh"], line["ja"], line["said_at"]),
    ) as cursor:
        orphan = await cursor.fetchone()
    if orphan is not None:
        await conn.execute(
            "UPDATE saved_lines SET message_id = ?, session_id = ? WHERE message_id = ? AND line_index = ?",
            (message_id, line["session_id"], orphan[0], line_index),
        )
        return True
    await conn.execute(
        "INSERT INTO saved_lines (message_id, line_index, session_id, character_name, zh, ja, said_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (message_id, line_index, line["session_id"], line["character_name"], line["zh"], line["ja"], line["said_at"]),
    )
    return True


async def remove_line(conn: aiosqlite.Connection, audio_dir: Path, message_id: int, line_index: int) -> None:
    async with immediate_transaction(conn):
        voice = await _saved_voice(conn, message_id, line_index)
        await conn.execute(
            "DELETE FROM saved_lines WHERE message_id = ? AND line_index = ?", (message_id, line_index)
        )
    await asyncio.to_thread(_delete_voice, audio_dir, voice or "")


async def list_lines(conn: aiosqlite.Connection, audio_dir: Path) -> list[dict[str, Any]]:
    """Every starred line, the latest star first."""
    # Starred before its voice was made: take the voice now, while it is still in the cache.
    async with conn.execute(
        "SELECT message_id, line_index FROM saved_lines WHERE audio_file = '' ORDER BY saved_at DESC LIMIT 50"
    ) as cursor:
        silent = [tuple(row) for row in await cursor.fetchall()]
    for message_id, line_index in silent:
        try:
            if (await _read_line(conn, message_id, line_index))["urls"]:
                await save_line(conn, audio_dir, message_id, line_index)
        except LineGoneError:
            continue
    async with conn.execute(
        """
        SELECT l.message_id, l.line_index, l.character_name, l.zh, l.ja, l.audio_file, l.said_at,
               m.session_id AS session_id, COALESCE(s.title, '') AS session_title
        FROM saved_lines l
        LEFT JOIN messages m ON m.id = l.message_id LEFT JOIN sessions s ON s.id = m.session_id
        ORDER BY l.saved_at DESC, l.message_id DESC, l.line_index DESC LIMIT ?
        """,
        (MAX_SAVED_LINES,),
    ) as cursor:
        rows = [dict(zip([column[0] for column in cursor.description], tuple(row), strict=True))
                for row in await cursor.fetchall()]
    for row in rows:
        name = row.pop("audio_file")
        row["audio_url"] = f"/audio/{SAVED_AUDIO_DIR}/{name}" if name else None
    return rows
