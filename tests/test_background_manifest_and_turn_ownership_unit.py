"""Unit tests for background_manifest and turn_ownership."""

import asyncio
import json
from pathlib import Path

import pytest

from galgame2voice.services.background_manifest import (
    Background,
    BackgroundPack,
    load_background_pack,
    load_background_packs,
    resolve_background_file,
)
from galgame2voice.services.chat_pipelines.turn_ownership import (
    _TurnLock,
    request_voice_tail_interrupt,
    serialize_stream_turn,
    turn_in_progress,
)


def _write_pack(
    pack_dir: Path,
    manifest: dict | str,
    files: dict[str, bytes] | None = None,
) -> None:
    pack_dir.mkdir(parents=True, exist_ok=True)
    if isinstance(manifest, str):
        (pack_dir / "manifest.json").write_text(manifest, encoding="utf-8")
    else:
        (pack_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    for rel, content in (files or {}).items():
        target = pack_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)


def test_background_and_pack_default_key(tmp_path: Path) -> None:
    bg1 = Background("work_a", "room", "Room", {"day": tmp_path / "room.png"})
    bg2 = Background("work_a", "park", "Park", {"night": tmp_path / "park.webp"})
    assert bg1.key == "work_a/room"

    pack_explicit = BackgroundPack("work_a", "Work A", tmp_path, [bg1, bg2], default="park")
    assert pack_explicit.default_key == "work_a/park"

    pack_fallback = BackgroundPack("work_a", "Work A", tmp_path, [bg1, bg2], default="missing")
    assert pack_fallback.default_key == "work_a/room"

    pack_empty = BackgroundPack("work_a", "Work A", tmp_path, [], default="room")
    assert pack_empty.default_key is None


def test_resolve_background_file_security_and_extensions(tmp_path: Path) -> None:
    root = tmp_path / "pack"
    root.mkdir()
    img = root / "sub" / "bg.AVIF"
    img.parent.mkdir()
    img.write_bytes(b"avif")
    txt = root / "note.txt"
    txt.write_text("hi", encoding="utf-8")
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"png")

    assert resolve_background_file(root, "sub/bg.AVIF") == img.resolve()
    assert resolve_background_file(root, "note.txt") is None
    assert resolve_background_file(root, "sub") is None
    assert resolve_background_file(root, "missing.png") is None
    assert resolve_background_file(root, "../outside.png") is None
    assert resolve_background_file(root, str(img.resolve())) is None
    assert resolve_background_file(root, "C:sub/bg.AVIF") is None
    assert resolve_background_file(root, r"\\server\share\bg.png") is None
    assert resolve_background_file(root, "sub/bg.AVIF\0.png") is None


def test_load_background_pack_validation_and_filtering(tmp_path: Path) -> None:
    root = tmp_path / "bgs"
    assert load_background_pack(root, "bad work!") is None

    # Boolean version must be rejected (type(True) is not int).
    _write_pack(
        root / "work1",
        {"version": True, "work": "work1", "backgrounds": []},
    )
    assert load_background_pack(root, "work1") is None

    # Invalid JSON
    _write_pack(root / "work2", "{not json")
    assert load_background_pack(root, "work2") is None

    # Valid pack with mixed valid/invalid entries and whitespace name fallback
    _write_pack(
        root / "work3",
        {
            "version": 1,
            "work": "work3",
            "name": "   ",
            "default": "bad id!",
            "backgrounds": [
                "not-a-dict",
                {"id": "bad id", "name": "X", "variants": {"day": "a.png"}},
                {"id": "bg1", "name": "  ", "variants": {"day": "a.png"}},
                {"id": "bg1", "name": "First", "variants": {"noon": "a.png"}},
                {"id": "bg1", "name": "First", "variants": {"day": "a.txt"}},
                {"id": "bg1", "name": "First", "variants": {"day": "missing.png"}},
                {"id": "bg1", "name": "First", "variants": {"day": "ok.png", "night": "missing.jpg"}},
                {"id": "bg1", "name": "Duplicate", "variants": {"day": "ok.png"}},
            ],
        },
        files={"ok.png": b"png"},
    )
    pack = load_background_pack(root, "work3")
    assert pack is not None
    assert pack.name == "work3"
    assert pack.default is None
    assert len(pack.backgrounds) == 1
    assert pack.backgrounds[0].id == "bg1"
    assert list(pack.backgrounds[0].variants.keys()) == ["day"]


def test_load_background_packs_library_and_bundled_precedence(tmp_path: Path) -> None:
    lib_root = tmp_path / "library"
    chars_root = tmp_path / "characters"

    # Missing library returns empty
    assert load_background_packs(lib_root) == []

    # Library has work_b; invalid work dir and file at root are skipped
    lib_root.mkdir()
    (lib_root / "stray.txt").write_text("x", encoding="utf-8")
    _write_pack(
        lib_root / "bad work",
        {"version": 1, "work": "bad work", "backgrounds": []},
    )
    _write_pack(
        lib_root / "work_b",
        {
            "version": 1,
            "work": "work_b",
            "name": "Lib B",
            "backgrounds": [{"id": "lib_bg", "name": "Lib BG", "variants": {"day": "lib.jpg"}}],
        },
        files={"lib.jpg": b"jpg"},
    )

    # Characters bundle work_b (should be shadowed by library) and work_a (should be included)
    _write_pack(
        chars_root / "char1" / "background",
        {
            "version": 1,
            "work": "work_b",
            "name": "Bundled B",
            "backgrounds": [{"id": "bun_bg", "name": "Bun BG", "variants": {"day": "bun.png"}}],
        },
        files={"bun.png": b"png"},
    )
    _write_pack(
        chars_root / "char2" / "background",
        {
            "version": 1,
            "work": "work_a",
            "name": "Bundled A",
            "backgrounds": [{"id": "a_bg", "name": "A BG", "variants": {"evening": "a.webp"}}],
        },
        files={"a.webp": b"webp"},
    )
    # Invalid bundled manifest is skipped
    _write_pack(chars_root / "char3" / "background", {"work": "bad work!"})

    packs = load_background_packs(lib_root, chars_root)
    assert [p.work for p in packs] == ["work_a", "work_b"]
    assert packs[0].name == "Bundled A"
    assert packs[1].name == "Lib B"
    assert load_background_pack(lib_root, "work_a", chars_root).name == "Bundled A"


def test_turn_lock_unit_methods() -> None:
    async def _run() -> None:
        lock = _TurnLock()
        ev = asyncio.Event()
        tok1 = object()
        tok2 = object()

        assert lock.interrupt_if_voice_tail() is False
        await lock.acquire()
        try:
            lock.begin_owner(tok1, ev)
            assert lock.interrupt_if_voice_tail() is False
            # Wrong token ignored
            lock.mark_voice_tail(tok2)
            assert lock.voice_tail_only is False
            lock.end_owner(tok2)
            assert lock.owner_token is tok1

            lock.mark_voice_tail(tok1)
            assert lock.voice_tail_only is True
            assert lock.interrupt_if_voice_tail() is True
            assert ev.is_set()

            lock.end_owner(tok1)
            assert lock.owner_token is None
            assert lock.active_cancel_event is None
            assert lock.voice_tail_only is False
        finally:
            lock.release()

    asyncio.run(_run())


def test_serialize_stream_turn_queue_and_voice_tail_interrupt(tmp_path: Path) -> None:
    db_path = tmp_path / "chat.db"

    class Service:
        def __init__(self, path: Path) -> None:
            self.db_path = path

        @serialize_stream_turn
        async def stream(
            self,
            prompt: str,
            session_id: str = "default",
            *,
            cancel_event: asyncio.Event | None = None,
            interrupt_voice_tail: bool = False,
            _require_existing_session: bool = False,
            _on_voice_tail=None,
        ):
            yield {"event": "start", "prompt": prompt, "queued": _require_existing_session}
            if prompt == "first":
                assert _on_voice_tail is not None
                _on_voice_tail()
                assert request_voice_tail_interrupt(self.db_path, session_id) is True
                assert cancel_event is not None and cancel_event.is_set()
            yield {"event": "end", "prompt": prompt}

    async def _run() -> None:
        svc = Service(db_path)
        assert turn_in_progress(db_path, "s1") is False
        assert request_voice_tail_interrupt(db_path, "s1") is False

        # Pre-cancelled caller returns immediately
        pre_cancel = asyncio.Event()
        pre_cancel.set()
        items = [x async for x in svc.stream("skip", "s1", cancel_event=pre_cancel)]
        assert items == []
        assert turn_in_progress(db_path, "s1") is False

        # First turn enters voice tail and is interrupted without cancelling caller_cancel
        caller_cancel = asyncio.Event()
        first_items = [x async for x in svc.stream("first", "s1", cancel_event=caller_cancel)]
        assert first_items[0] == {"event": "start", "prompt": "first", "queued": False}
        assert first_items[1] == {"event": "end", "prompt": "first"}
        assert not caller_cancel.is_set()
        assert turn_in_progress(db_path, "s1") is False

    asyncio.run(_run())


def test_serialize_stream_turn_caller_cancel_and_exception_cleanup(tmp_path: Path) -> None:
    db_path = tmp_path / "chat.db"

    class Service:
        def __init__(self, path: Path) -> None:
            self.db_path = path
            self.entered = asyncio.Event()

        @serialize_stream_turn
        async def stream(
            self,
            prompt: str,
            session_id: str = "default",
            *,
            cancel_event: asyncio.Event | None = None,
            interrupt_voice_tail: bool = False,
            _require_existing_session: bool = False,
            _on_voice_tail=None,
        ):
            self.entered.set()
            if prompt == "boom":
                raise RuntimeError("boom")
            assert cancel_event is not None
            await cancel_event.wait()
            yield {"event": "cancelled"}

    async def _run() -> None:
        svc = Service(db_path)

        # Exception cleans up lock and requests
        with pytest.raises(RuntimeError, match="boom"):
            async for _ in svc.stream("boom", "s2"):
                pass
        assert turn_in_progress(db_path, "s2") is False

        # Caller cancel forwards to turn_cancel_event
        svc.entered.clear()
        caller_cancel = asyncio.Event()

        async def _consume():
            return [x async for x in svc.stream("wait", "s2", cancel_event=caller_cancel)]

        task = asyncio.create_task(_consume())
        await svc.entered.wait()
        assert turn_in_progress(db_path, "s2") is True
        caller_cancel.set()
        res = await task
        assert res == [{"event": "cancelled"}]
        assert turn_in_progress(db_path, "s2") is False

    asyncio.run(_run())
