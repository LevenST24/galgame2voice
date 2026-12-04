import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate, VoiceProfileUpdate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app


def _profile_snapshot(profile) -> tuple:
    return (profile.name, profile.description, profile.gpt_weights_path, profile.sovits_weights_path,
            profile.ref_audio_path, profile.prompt_text, profile.updated_at)


def _api():
    return AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080")


async def _stored_profile(profile_id: int):
    async with get_db() as conn:
        profile = await crud.get_voice_profile(conn, profile_id)
    assert profile is not None
    return profile


@pytest.mark.parametrize(
    ("payload", "detail"),
    [
        ({"name": "   "}, "音色名称不能为空"),
        ({"gpt_weights_path": "   "}, "GPT 权重路径不能为空"),
        ({"sovits_weights_path": "   "}, "SoVITS 权重路径不能为空"),
        ({"gpt_weights_path": ""}, "GPT 权重路径不能为空"),
        ({"sovits_weights_path": " \t\n "}, "SoVITS 权重路径不能为空"),
        (
            {"name": "新名字", "description": "被拒绝的说明", "gpt_weights_path": "   "},
            "GPT 权重路径不能为空",
        ),
    ],
)
async def test_blank_profile_update_is_rejected_and_keeps_the_saved_row(payload, detail):
    async with _api() as client:
        created = await client.post("/api/voice/profiles", json={
            "name": "原音色", "description": "保持不变", "gpt_weights_path": "weights/original.ckpt",
            "sovits_weights_path": "weights/original.pth", "ref_audio_path": "audio/original.wav",
            "prompt_text": "こんにちは",
        })
        assert created.status_code == 201, created.text
        profile_id = created.json()["id"]
        before = _profile_snapshot(await _stored_profile(profile_id))

        updated = await client.put(f"/api/voice/profiles/{profile_id}", json=payload)
        assert updated.status_code == 422, updated.text
        assert updated.json()["detail"] == detail
        assert _profile_snapshot(await _stored_profile(profile_id)) == before


@pytest.mark.parametrize(
    ("field_overrides", "detail"),
    [
        ({"name": "   "}, "音色名称不能为空"),
        ({"gpt_weights_path": "   "}, "GPT 权重路径不能为空"),
        ({"gpt_weights_path": " \t\n "}, "GPT 权重路径不能为空"),
        ({"gpt_weights_path": ""}, None),
        ({"sovits_weights_path": "   "}, "SoVITS 权重路径不能为空"),
        ({"sovits_weights_path": " \t\n "}, "SoVITS 权重路径不能为空"),
        ({"sovits_weights_path": ""}, None),
    ],
)
async def test_blank_profile_create_is_rejected_and_leaves_no_row(field_overrides, detail):
    async with _api() as client:
        initial = await client.post("/api/voice/profiles", json={
            "name": "初始基准音色", "gpt_weights_path": "weights/base.ckpt", "sovits_weights_path": "weights/base.pth",
        })
        assert initial.status_code == 201, initial.text
        initial_id = initial.json()["id"]

        async with get_db() as conn:
            profiles_before = await crud.list_voice_profiles(conn)
            active_before = await crud.get_active_voice_profile(conn)

        response = await client.post("/api/voice/profiles", json={
            "name": "待测试音色", "description": "测试空白路径校验", "gpt_weights_path": "weights/valid.ckpt",
            "sovits_weights_path": "weights/valid.pth", "ref_audio_path": "audio/valid.wav", "prompt_text": "こんにちは",
            **field_overrides,
        })
        assert response.status_code == 422, response.text
        if detail is not None:
            assert response.json()["detail"] == detail

        async with get_db() as conn:
            profiles_after = await crud.list_voice_profiles(conn)
            active_after = await crud.get_active_voice_profile(conn)

        assert [p.id for p in profiles_after] == [p.id for p in profiles_before]
        assert (active_after.id if active_after else None) == (active_before.id if active_before else initial_id)


async def test_valid_profile_create_strips_paths_and_allows_nonexistent_local_files():
    async with _api() as client:
        cases = [
            ({"name": "  去空白音色  ", "description": "两侧带空白的合法路径", "gpt_weights_path": "  weights/trimmed.ckpt  ",
              "sovits_weights_path": "  weights/trimmed.pth  ", "ref_audio_path": "  audio/trimmed.wav  "},
             {"name": "去空白音色", "gpt_weights_path": "weights/trimmed.ckpt",
              "sovits_weights_path": "weights/trimmed.pth", "ref_audio_path": "audio/trimmed.wav"}),
            # Paths allowed by the path guard but absent locally (they may live on a remote engine).
            ({"name": "远端引擎文件系统音色", "gpt_weights_path": "weights/remote_engine_host_gpt.ckpt",
              "sovits_weights_path": "weights/remote_engine_host_sovits.pth"},
             {"name": "远端引擎文件系统音色", "gpt_weights_path": "weights/remote_engine_host_gpt.ckpt",
              "sovits_weights_path": "weights/remote_engine_host_sovits.pth"}),
        ]
        for payload, expected in cases:
            resp = await client.post("/api/voice/profiles", json=payload)
            assert resp.status_code == 201, resp.text
            stored = await _stored_profile(resp.json()["id"])
            assert {k: getattr(stored, k) for k in expected} == expected


@pytest.mark.asyncio
async def test_update_voice_profile_enforces_single_default(tmp_path):
    db_path = str(tmp_path / "voice_default_excl.db")
    await init_db(db_path)

    async with get_db(db_path) as conn:
        p1 = await crud.create_voice_profile(conn, VoiceProfileCreate(
            name="CharA", gpt_weights_path="models/a.ckpt", sovits_weights_path="models/a.pth", is_default=True,
        ))
        p2 = await crud.create_voice_profile(conn, VoiceProfileCreate(
            name="CharB", gpt_weights_path="models/b.ckpt", sovits_weights_path="models/b.pth", is_default=False,
        ))
        assert (p1.is_default, p2.is_default) == (True, False)
        updated_p2 = await crud.update_voice_profile(conn, p2.id, VoiceProfileUpdate(is_default=True))
        assert updated_p2 is not None and updated_p2.is_default is True
        refreshed_p1 = await crud.get_voice_profile(conn, p1.id)
        assert refreshed_p1 is not None and refreshed_p1.is_default is False
        assert [p.id for p in await crud.list_voice_profiles(conn) if p.is_default] == [p2.id]
