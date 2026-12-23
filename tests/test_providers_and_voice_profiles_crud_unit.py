"""Unit tests for providers and voice_profiles CRUD modules."""

import contextlib
import json
import sqlite3
from types import SimpleNamespace

import aiosqlite
import pytest

from galgame2voice.database.crud_modules.providers import (
    clear_provider_api_key,
    create_provider,
    delete_provider,
    get_active_provider,
    get_active_provider_raw,
    get_provider,
    get_provider_raw,
    is_masked_key,
    list_providers,
    mask_api_key,
    mask_custom_headers,
    same_url_origin,
    set_active_provider,
    update_provider,
)
from galgame2voice.database.crud_modules.voice_profiles import (
    _matches_profile_id,
    create_voice_profile,
    delete_voice_profile,
    get_active_voice_profile,
    get_voice_profile,
    get_voice_profile_by_name,
    list_voice_profiles,
    set_active_voice_profile,
    update_voice_profile,
)
from galgame2voice.database.models import (
    ProviderCreate,
    ProviderUpdate,
    VoiceProfileCreate,
    VoiceProfileUpdate,
)

_SCHEMA_SQL = """
CREATE TABLE providers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    api_base_url TEXT NOT NULL,
    api_key TEXT DEFAULT '',
    chat_model TEXT NOT NULL,
    stt_model TEXT DEFAULT '',
    is_active INTEGER DEFAULT 0,
    custom_headers TEXT DEFAULT '{}',
    reasoning_effort TEXT DEFAULT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    active_provider_id TEXT DEFAULT '',
    active_voice_profile_id INTEGER DEFAULT NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE voice_profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT DEFAULT '',
    gpt_weights_path TEXT DEFAULT '',
    sovits_weights_path TEXT DEFAULT '',
    ref_audio_path TEXT DEFAULT '',
    prompt_text TEXT DEFAULT '',
    prompt_lang TEXT DEFAULT 'zh',
    text_lang TEXT DEFAULT 'zh',
    system_prompt TEXT DEFAULT '',
    is_default INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE deleted_profiles (profile_id INTEGER PRIMARY KEY, name TEXT NOT NULL, session_ids TEXT NOT NULL DEFAULT '[]');
CREATE TABLE sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    voice_profile_id INTEGER DEFAULT NULL,
    settings_json TEXT DEFAULT NULL,
    updated_at TEXT DEFAULT '2025-01-01 00:00:00'
);
"""


@contextlib.asynccontextmanager
async def _open_db(schema: str = _SCHEMA_SQL):
    conn = await aiosqlite.connect(":memory:")
    try:
        await conn.executescript(schema)
        await conn.commit()
        yield conn
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# Pure helper tests: masking & URL origin
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ""),
        ("", ""),
        ("   ", ""),
        ("short", "********"),
        ("12345678", "********"),
        ("sk-1234567890abcdef", "sk-****cdef"),
        ("1234567890:ABCdefGhI", "123****fGhI"),
    ],
)
def test_mask_api_key(raw, expected):
    assert mask_api_key(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, False),
        ("", False),
        ("sk-12345678", False),
        ("sk-****cdef", True),
        ("****", True),
    ],
)
def test_is_masked_key(raw, expected):
    assert is_masked_key(raw) is expected


@pytest.mark.parametrize(
    ("url_a", "url_b", "expected"),
    [
        ("http://example.com/v1", "http://example.com:80/v2", True),
        ("https://example.com", "https://EXAMPLE.COM.:443/chat", True),
        ("http://example.com:8080", "http://example.com", False),
        ("http://example.com", "https://example.com", False),
        ("not-a-url", "http://example.com", False),
        (None, "http://example.com", False),
        ("", "http://example.com", False),
        ("http://[::1", "http://[::1", False),
    ],
)
def test_same_url_origin(url_a, url_b, expected):
    assert same_url_origin(url_a, url_b) is expected


def test_mask_custom_headers():
    assert mask_custom_headers(None) == {}
    assert mask_custom_headers({}) == {}
    assert mask_custom_headers("not-a-dict") == {}  # type: ignore[arg-type]

    headers = {
        "Authorization": "Bearer sk-1234567890abcdef",
        "X-Auth-Token": "tok-abcdef123456",
        "X-Signature": "sig123",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    masked = mask_custom_headers(headers)
    assert masked["Authorization"] == "Bea****cdef"
    assert masked["X-Auth-Token"] == "tok****3456"
    assert masked["X-Signature"] == "********"
    assert masked["Content-Type"] == "application/json"
    assert masked["Accept"] == "application/json"


# ---------------------------------------------------------------------------
# Provider CRUD tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_provider_create_get_list_and_masking():
    async with _open_db() as conn:
        created = await create_provider(
            conn,
            ProviderCreate(
                id="openai",
                name="OpenAI",
                api_base_url="https://api.openai.com/v1",
                api_key="sk-1234567890abcdef",
                chat_model="gpt-4o",
                is_active=True,
                custom_headers={"Authorization": "Bearer secret-token-value", "X-Tag": "ok"},
            ),
        )
        assert created.api_key == "sk-****cdef"
        assert created.custom_headers["Authorization"] == "Bea****alue"
        assert created.custom_headers["X-Tag"] == "ok"
        assert created.is_active is True

        raw = await get_provider_raw(conn, "openai")
        assert raw is not None
        assert raw.api_key == "sk-1234567890abcdef"

        unmasked = await get_provider(conn, "openai", mask=False)
        assert unmasked is not None
        assert unmasked.api_key == "sk-1234567890abcdef"

        listed = await list_providers(conn, mask=True)
        assert len(listed) == 1
        assert listed[0].id == "openai"

        assert await get_provider(conn, "missing") is None
        assert await get_provider_raw(conn, "missing") is None


@pytest.mark.asyncio
async def test_provider_update_origin_change_and_header_merge():
    async with _open_db() as conn:
        await create_provider(
            conn,
            ProviderCreate(
                id="custom",
                name="Custom",
                api_base_url="https://host-a.example.com/v1",
                api_key="sk-1234567890abcdef",
                chat_model="model-a",
                custom_headers={"X-API-Key": "secret-1234567890", "X-Keep": "v1"},
            ),
        )

        # Same origin with masked key keeps the saved key
        await update_provider(
            conn,
            "custom",
            ProviderUpdate(
                api_base_url="https://host-a.example.com:443/v2",
                api_key="sk-****cdef",
            ),
        )
        raw = await get_provider_raw(conn, "custom")
        assert raw is not None
        assert raw.api_key == "sk-1234567890abcdef"

        # Different origin without a new unmasked key drops the saved key
        await update_provider(
            conn,
            "custom",
            ProviderUpdate(
                api_base_url="https://host-b.example.com/v1",
                api_key="sk-****cdef",
                custom_headers={"X-API-Key": "sec****7890", "X-New": "v2"},
                reasoning_effort="high",
            ),
        )
        raw = await get_provider_raw(conn, "custom")
        assert raw is not None
        assert raw.api_key == ""
        assert raw.custom_headers["X-API-Key"] == "secret-1234567890"
        assert raw.custom_headers["X-Keep"] == "v1"
        assert raw.custom_headers["X-New"] == "v2"
        assert raw.reasoning_effort == "high"

        # Explicitly clearing reasoning_effort to None
        await update_provider(conn, "custom", ProviderUpdate(reasoning_effort=None))
        raw = await get_provider_raw(conn, "custom")
        assert raw is not None
        assert raw.reasoning_effort is None

        # Non-existent provider returns None
        assert await update_provider(conn, "missing", ProviderUpdate(name="X")) is None

        # Unsupported update column raises ValueError
        bad_update = SimpleNamespace(model_dump=lambda exclude_unset=True: {"unknown_col": 1}, is_active=None)
        with pytest.raises(ValueError, match="Unsupported provider update columns"):
            await update_provider(conn, "custom", bad_update)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_provider_active_fallback_clear_key_and_delete():
    async with _open_db() as conn:
        assert await get_active_provider(conn) is None
        assert await set_active_provider(conn, "missing") is False

        await create_provider(
            conn,
            ProviderCreate(
                id="p1",
                name="P1",
                api_base_url="https://p1.example.com",
                api_key="sk-1111111111111111",
                chat_model="m1",
            ),
        )
        await conn.execute("INSERT INTO settings (id, active_provider_id) VALUES (1, 'p1');")
        await conn.commit()

        # Fallback to settings.active_provider_id when is_active=0
        active_raw = await get_active_provider_raw(conn)
        assert active_raw is not None
        assert active_raw.id == "p1"

        assert await set_active_provider(conn, "p1") is True
        active = await get_active_provider(conn, mask=True)
        assert active is not None
        assert active.api_key == "sk-****1111"

        assert await clear_provider_api_key(conn, "p1") is True
        assert await clear_provider_api_key(conn, "missing") is False
        raw = await get_provider_raw(conn, "p1")
        assert raw is not None
        assert raw.api_key == ""

        assert await delete_provider(conn, "p1") is True
        assert await delete_provider(conn, "p1") is False


# ---------------------------------------------------------------------------
# Voice profile CRUD tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "profile_id", "expected"),
    [
        (True, 1, False),
        (False, 0, False),
        (5, 5, True),
        (5, 6, False),
        (" 42 ", 42, True),
        ("abc", 42, False),
        (None, 1, False),
    ],
)
def test_matches_profile_id(raw, profile_id, expected):
    assert _matches_profile_id(raw, profile_id) is expected


@pytest.mark.asyncio
async def test_voice_profile_crud_and_active_fallbacks():
    async with _open_db() as conn:
        assert await get_active_voice_profile(conn) is None

        p1 = await create_voice_profile(
            conn,
            VoiceProfileCreate(name="Alice", gpt_weights_path="a.ckpt", sovits_weights_path="a.pth", is_default=True),
        )
        p2 = await create_voice_profile(
            conn,
            VoiceProfileCreate(name="Bob", gpt_weights_path="b.ckpt", sovits_weights_path="b.pth", is_default=True),
        )

        # Creating p2 with is_default=True clears p1.is_default
        p1_refreshed = await get_voice_profile(conn, p1.id)
        assert p1_refreshed is not None
        assert p1_refreshed.is_default is False
        assert p2.is_default is True

        by_name = await get_voice_profile_by_name(conn, "Alice")
        assert by_name is not None and by_name.id == p1.id
        assert len(await list_voice_profiles(conn)) == 2

        # Fallback to is_default=1
        active = await get_active_voice_profile(conn)
        assert active is not None and active.id == p2.id

        # set_active_voice_profile returns False if settings row 1 does not exist
        assert await set_active_voice_profile(conn, p1.id) is False
        await conn.execute("INSERT INTO settings (id, active_voice_profile_id) VALUES (1, NULL);")
        await conn.commit()

        assert await set_active_voice_profile(conn, p1.id) is True
        active = await get_active_voice_profile(conn)
        assert active is not None and active.id == p1.id

        # Update profile
        updated = await update_voice_profile(conn, p1.id, VoiceProfileUpdate(name="Alice2", is_default=True))
        assert updated is not None
        assert updated.name == "Alice2"
        assert updated.is_default is True
        p2_refreshed = await get_voice_profile(conn, p2.id)
        assert p2_refreshed is not None and p2_refreshed.is_default is False
        assert await update_voice_profile(conn, 9999, VoiceProfileUpdate(name="Nope")) is None


@pytest.mark.asyncio
async def test_voice_profile_kv_settings_fallback():
    kv_schema = """
    CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE voice_profiles (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        description TEXT DEFAULT '',
        gpt_weights_path TEXT DEFAULT '',
        sovits_weights_path TEXT DEFAULT '',
        ref_audio_path TEXT DEFAULT '',
        prompt_text TEXT DEFAULT '',
        prompt_lang TEXT DEFAULT 'zh',
        text_lang TEXT DEFAULT 'zh',
        system_prompt TEXT DEFAULT '',
        is_default INTEGER DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """
    async with _open_db(kv_schema) as conn:
        p1 = await create_voice_profile(
            conn,
            VoiceProfileCreate(name="KVProfile", gpt_weights_path="kv.ckpt", sovits_weights_path="kv.pth"),
        )
        assert await set_active_voice_profile(conn, p1.id) is True
        active = await get_active_voice_profile(conn)
        assert active is not None and active.id == p1.id


@pytest.mark.asyncio
async def test_delete_voice_profile_unbinds_sessions_and_settings():
    async with _open_db() as conn:
        p1 = await create_voice_profile(
            conn,
            VoiceProfileCreate(name="ToDelete", gpt_weights_path="d.ckpt", sovits_weights_path="d.pth"),
        )
        await conn.execute("INSERT INTO settings (id, active_voice_profile_id) VALUES (1, ?);", (p1.id,))
        await conn.execute(
            "INSERT INTO sessions (id, voice_profile_id, settings_json, updated_at) VALUES (1, ?, ?, '2025-01-01 00:00:00');",
            (p1.id, json.dumps({"voiceProfileId": str(p1.id), "advOutfit": "casual"})),
        )
        await conn.execute(
            "INSERT INTO sessions (id, voice_profile_id, settings_json, updated_at) VALUES (2, ?, '{bad-json', '2025-01-01 00:00:00');",
            (p1.id,),
        )
        await conn.commit()

        assert await delete_voice_profile(conn, p1.id) is True
        assert await delete_voice_profile(conn, p1.id) is False

        cur = await conn.execute("SELECT voice_profile_id, settings_json, updated_at FROM sessions WHERE id = 1;")
        row1 = await cur.fetchone()
        assert row1[0] is None
        parsed = json.loads(row1[1])
        assert parsed["voiceProfileId"] is None
        assert parsed["advOutfit"] == ""
        assert row1[2] == "2025-01-01 00:00:00"

        cur = await conn.execute("SELECT active_voice_profile_id FROM settings WHERE id = 1;")
        s_row = await cur.fetchone()
        assert s_row[0] is None


def test_sqlite_closing_smoke():
    """Verify sqlite3.connect works cleanly with contextlib.closing."""
    with contextlib.closing(sqlite3.connect(":memory:")) as conn:
        assert conn.execute("SELECT 1;").fetchone() == (1,)
