"""Voices saved by 3.2.11 or earlier with a Chinese or English reference clip speak Japanese lines after upgrading."""

from contextlib import closing
import sqlite3

from galgame2voice.database import session


async def test_upgrade_sets_the_lines_language_back_to_japanese(tmp_path):
    path = tmp_path / "old.db"
    await session.init_db(path)
    with closing(sqlite3.connect(path)) as conn:
        # Up to 3.2.11 the reference clip's language was stored as the lines' language too.
        conn.executemany(
            "INSERT INTO voice_profiles (name, gpt_weights_path, sovits_weights_path, ref_audio_path, prompt_text,"
            " prompt_lang, text_lang) VALUES (?, 'g.ckpt', 's.pth', 'ref.wav', 'text', ?, ?)",
            [(lang, lang, lang) for lang in ("en", "ja", "zh")],
        )
        conn.commit()
    await session.init_db(path)
    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute("SELECT prompt_lang, text_lang FROM voice_profiles ORDER BY name").fetchall()
    assert rows == [("en", "ja"), ("ja", "ja"), ("zh", "ja")]
