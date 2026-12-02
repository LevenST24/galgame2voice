import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from httpx import AsyncClient, ASGITransport

from galgame2voice.main import create_app
from galgame2voice.config import get_settings
from galgame2voice.services.sovits_endpoint import parse_sovits_endpoint
from galgame2voice.services.engine_runtime import EngineLaunch
from galgame2voice.utils.precision import (
    read_precision_cache,
    write_precision_cache,
    resolve_initial_device_and_half,
)
from galgame2voice.routers.health import _collect_hardware_telemetry_sync
import scripts.run_server as rs


class TestPrecisionCLI:
    @pytest.mark.parametrize(
        ("argv", "expected"),
        [
            ([], {"precision": None, "fp16": False, "fp32": False, "cpu": False}),
            (["--cpu"], {"precision": None, "fp16": False, "fp32": False, "cpu": True}),
            (["--fp16"], {"precision": None, "fp16": True, "fp32": False, "cpu": False}),
            (["--fp32"], {"precision": None, "fp16": False, "fp32": True, "cpu": False}),
            (["--precision", "fp16"], {"precision": "fp16", "fp16": False, "fp32": False, "cpu": False}),
            (["--precision", "fp32"], {"precision": "fp32", "fp16": False, "fp32": False, "cpu": False}),
            (["--precision", "cpu"], {"precision": "cpu", "fp16": False, "fp32": False, "cpu": False}),
            (["--precision", "auto"], {"precision": "auto", "fp16": False, "fp32": False, "cpu": False}),
        ],
    )
    def test_parse_args_precision_flags_and_choices(self, argv, expected):
        args = rs.parse_args(argv)
        for attr, val in expected.items():
            assert getattr(args, attr) == val

    def test_parse_args_invalid_precision_exits(self):
        with pytest.raises(SystemExit):
            rs.parse_args(["--precision", "int8"])

    def test_sync_runtime_precision_pure_mapping(self):
        env = {}
        assert rs.sync_runtime_precision(environ=env) is None
        assert env == {}
        missing = object()
        steps = [
            # (kwargs, preset device, returned, env precision, env device)
            ({"cpu": True}, None, "cpu", "cpu", "cpu"),
            ({"fp16": True}, None, "fp16", "fp16", missing),
            ({"fp32": True}, None, "fp32", "fp32", None),
            ({"precision": "auto"}, "cpu", "auto", "auto", missing),
            ({"precision": "cpu"}, None, "cpu", "cpu", "cpu"),
            ({"precision": "FP16"}, None, "fp16", "fp16", missing),
            ({"precision": "FP32"}, None, "fp32", "fp32", None),
            ({"precision": "AUTO"}, None, "auto", "auto", None),
        ]
        for kwargs, preset_device, returned, env_precision, env_device in steps:
            if preset_device:
                env["GPT_SOVITS_DEVICE"] = preset_device
            assert rs.sync_runtime_precision(**kwargs, environ=env) == returned
            assert env["GPT_SOVITS_PRECISION"] == env_precision
            if env_device is missing:
                assert "GPT_SOVITS_DEVICE" not in env
            elif env_device:
                assert env["GPT_SOVITS_DEVICE"] == env_device

        # Precedence: cpu > fp16 > fp32 > auto
        assert rs.sync_runtime_precision(cpu=True, fp16=True, fp32=True, precision="auto", environ=env) == "cpu"
        assert rs.sync_runtime_precision(fp16=True, fp32=True, precision="auto", environ=env) == "fp16"
        assert rs.sync_runtime_precision(fp32=True, precision="auto", environ=env) == "fp32"

    def test_spawn_sovits_process_cpu_logs_cpu_not_fp32(self, tmp_path, monkeypatch, capsys):
        fake_engine = tmp_path / "dummy_sovits"
        fake_engine.mkdir()
        (tmp_path / "logs").mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(rs, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(rs, "find_engine_python", lambda s: Path(sys.executable))
        monkeypatch.setattr(rs, "prepare_engine_entrypoint", lambda s, b: tmp_path / "dummy_entry.py")
        monkeypatch.setattr(rs, "write_sovits_yaml_config", lambda *args, **kwargs: None)
        monkeypatch.setattr(rs, "setup_windows_job_object", lambda: None)
        monkeypatch.setattr(rs, "assign_process_to_job", lambda proc: True)

        class FakeProc:
            pid = 1234
            def poll(self):
                return None

        monkeypatch.setattr("subprocess.Popen", lambda *args, **kwargs: FakeProc())

        try:
            rs._spawn_sovits_process(fake_engine, "127.0.0.1", 9880, is_half=False, device="cpu")
            captured = capsys.readouterr().out
            assert "CPU" in captured and "FP32" not in captured
        finally:
            rs._SPAWNED_SOVITS_PROC = None
            rs._SPAWNED_SOVITS_LAUNCH = None
            rs._SPAWNED_SOVITS_STARTED_AT = None
            (tmp_path / "gptsovits.pid").unlink(missing_ok=True)

    def test_sync_runtime_precision_override_helper(self):
        from galgame2voice.utils.precision import sync_runtime_precision_override

        env = {}
        sync_runtime_precision_override("fp16", environ=env)
        assert env == {}
        env["GPT_SOVITS_PRECISION"] = "fp32"
        sync_runtime_precision_override("fp16", environ=env)
        assert env == {"GPT_SOVITS_PRECISION": "fp16"}
        env.update(GPT_SOVITS_PRECISION="cpu", GPT_SOVITS_DEVICE="cpu")
        sync_runtime_precision_override("fp32", environ=env)
        assert env == {"GPT_SOVITS_PRECISION": "fp32"}
        env.update(GPT_SOVITS_PRECISION="cpu", GPT_SOVITS_DEVICE="cpu")
        sync_runtime_precision_override("auto", environ=env)
        assert env == {}


def _setup_sovits_project(
    tmp_path: Path,
    monkeypatch,
    *,
    create_engine: bool = True,
    marker: str = "# dummy",
) -> Path | None:
    settings = get_settings()
    monkeypatch.setattr(settings, "project_root", tmp_path)
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    if not create_engine:
        (tmp_path / "data" / "sovits_dir.txt").write_text("D:/dummy_sovits", encoding="utf-8")
        return None
    fake_engine = tmp_path / "dummy_sovits"
    fake_engine.mkdir()
    (fake_engine / "api_v2.py").write_text(marker)
    (fake_engine / "GPT_SoVITS" / "configs").mkdir(parents=True)
    (fake_engine / "GPT_SoVITS" / "configs" / "tts_infer.yaml").write_text("custom:\n  device: cuda\n  is_half: true\n")
    (fake_engine / "GPT_SoVITS" / "pretrained_models" / "chinese-hubert-base").mkdir(parents=True)
    (tmp_path / "data" / "sovits_dir.txt").write_text(str(fake_engine), encoding="utf-8")
    return fake_engine


def _patch_sovits_resolver(monkeypatch, url: str = "http://127.0.0.1:9880") -> None:
    async def _local_custom_resolver():
        return parse_sovits_endpoint(url, source="db")

    monkeypatch.setattr(
        "galgame2voice.routers.health.resolve_effective_sovits_endpoint",
        _local_custom_resolver,
    )


def _patch_fake_spawn(monkeypatch, *, track_launch: bool = False):
    spawn_calls = []
    captured_envs = []

    class FakeProc:
        pid = 9999

        def poll(self):
            return None

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(rs, "_SPAWNED_SOVITS_PROC", None)
    monkeypatch.setattr(rs, "is_port_in_use", lambda *args: False)
    if track_launch:
        monkeypatch.setattr(rs, "terminate_process_tree", lambda pid: None)

    def _fake_spawn(s_dir, host, port, is_half, device="cuda"):
        spawn_calls.append((host, port, is_half, device))
        captured_envs.append(dict(os.environ))
        proc = FakeProc()
        if track_launch:
            rs._SPAWNED_SOVITS_PROC = proc
            rs._SPAWNED_SOVITS_LAUNCH = EngineLaunch(proc, host, port, device, is_half, 1.0)
        return proc

    monkeypatch.setattr(rs, "_spawn_sovits_process", _fake_spawn)
    return (spawn_calls, captured_envs) if track_launch else spawn_calls


def _api_client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080")


async def _get_json(client, path):
    resp = await client.get(path)
    assert resp.status_code == 200
    return resp.json()


async def _restart(client, payload):
    if payload is None:
        resp = await client.post("/api/system/restart_sovits")
    else:
        resp = await client.post("/api/system/restart_sovits", json=payload)
    assert resp.status_code == 200
    return resp.json()


@pytest.mark.asyncio
class TestPrecisionAPI:
    @pytest.fixture(autouse=True)
    def clean_precision_env(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rs, "PROJECT_ROOT", tmp_path)
        os.environ.pop("GPT_SOVITS_PRECISION", None)
        os.environ.pop("GPT_SOVITS_DEVICE", None)
        names = ("_SPAWNED_SOVITS_PROC", "_SPAWNED_SOVITS_LAUNCH", "_SPAWNED_SOVITS_STARTED_AT")
        for name in names:
            setattr(rs, name, None)
        yield
        os.environ.pop("GPT_SOVITS_PRECISION", None)
        os.environ.pop("GPT_SOVITS_DEVICE", None)
        for name in names:
            setattr(rs, name, None)

    async def test_precision_config_save_syncs_cache_but_auto_keeps_launcher_calibration(self, tmp_path, monkeypatch):
        _setup_sovits_project(tmp_path, monkeypatch, create_engine=False)
        write_precision_cache(tmp_path, "D:/dummy_sovits", is_half=False, device="cuda")

        async with _api_client() as client:
            resp = await client.post(
                "/api/config", json={"settings": {"audio_retention_minutes": 60, "inference_precision": "auto"}}
            )
            assert resp.status_code == 200
            assert resp.json()["settings"]["audio_retention_minutes"] == 60
            assert resp.json()["settings"]["inference_precision"] == "auto"
            cache = read_precision_cache(tmp_path)
            assert cache["is_half"] is False and cache["device"] == "cuda"

            for precision, cached_half in (("fp16", True), ("fp32", False), ("auto", None)):
                resp = await client.post("/api/config", json={"settings": {"inference_precision": precision}})
                assert resp.status_code == 200
                assert resp.json()["settings"]["inference_precision"] == precision
                cache = read_precision_cache(tmp_path)
                assert cache is None if cached_half is None else cache["is_half"] is cached_half

    async def test_restart_sovits_endpoint_missing_sovits_dir(self, tmp_path, monkeypatch):
        monkeypatch.setattr(get_settings(), "project_root", tmp_path)
        async with _api_client() as client:
            resp = await client.post("/api/system/restart_sovits")
            assert resp.status_code == 400
            assert "选择文件夹" in resp.json()["detail"]

    async def test_restart_sovits_endpoint_with_explicit_precision(self, tmp_path, monkeypatch):
        _setup_sovits_project(tmp_path, monkeypatch, marker="# test engine marker\n")
        _patch_sovits_resolver(monkeypatch, "http://127.0.0.1:9999")
        spawn_calls = _patch_fake_spawn(monkeypatch)

        async with _api_client() as client:
            for precision, is_half, device, label in (
                ("fp32", False, "cuda", "FP32"), ("fp16", True, "cuda", "FP16"), ("cpu", False, "cpu", "CPU"),
            ):
                data = await _restart(client, {"precision": precision})
                assert data["is_half"] is is_half
                assert data["precision"] == label
                assert label in data["message"]
                if device == "cpu":
                    assert data["device"] == "cpu"
                assert spawn_calls[-1] == ("127.0.0.1", 9999, is_half, device)
                cache = read_precision_cache(tmp_path)
                assert cache["is_half"] is is_half
                if device == "cpu":
                    assert cache["device"] == "cpu"

    async def test_restart_sovits_auto_preserves_calibrated_cache_and_clears_on_manual_switch(
        self, tmp_path, monkeypatch
    ):
        fake_engine = _setup_sovits_project(tmp_path, monkeypatch, marker="# test engine marker\n")
        monkeypatch.setattr("galgame2voice.utils.hardware.detect_gpu_capability", lambda: (True, "Mock NVIDIA GPU", 0))
        _patch_sovits_resolver(monkeypatch, "http://127.0.0.1:9880")
        spawn_calls = _patch_fake_spawn(monkeypatch)
        write_precision_cache(tmp_path, str(fake_engine), is_half=False, device="cuda")

        async with _api_client() as client:
            # The first auto restart runs before the settings row is written, the second after.
            for _ in range(2):
                data = await _restart(client, {"precision": "auto"})
                assert (data["is_half"], data["precision"], data["device"]) == (False, "FP32", "cuda")
                assert spawn_calls[-1] == ("127.0.0.1", 9880, False, "cuda")
                cache = read_precision_cache(tmp_path)
                assert cache["is_half"] is False and cache["device"] == "cuda"

            await _restart(client, {"precision": "fp32"})
            assert spawn_calls[-1] == ("127.0.0.1", 9880, False, "cuda")
            assert read_precision_cache(tmp_path)["is_half"] is False

            data = await _restart(client, {"precision": "auto"})
            assert read_precision_cache(tmp_path) is None
            assert (data["is_half"], data["precision"], data["device"]) == (True, "FP16", "cuda")
            assert spawn_calls[-1] == ("127.0.0.1", 9880, True, "cuda")

    async def test_restart_sovits_endpoint_remote_returns_409(self, monkeypatch):
        _patch_sovits_resolver(monkeypatch, "http://10.0.0.20:9880")
        spawn_calls = []
        monkeypatch.setattr(rs, "_spawn_sovits_process", lambda *a, **k: spawn_calls.append((a, k)))

        async with _api_client() as client:
            resp = await client.post("/api/system/restart_sovits", json={"precision": "fp32"})
            assert resp.status_code == 409
            detail = resp.json()["detail"]
            assert detail["code"] == "REMOTE_SOVITS_NOT_MANAGED"
            assert detail["base_url"] == "http://10.0.0.20:9880"
            assert spawn_calls == []

    async def test_sync_runtime_precision_telemetry_cpu_and_fp32(self, tmp_path, monkeypatch):
        _setup_sovits_project(tmp_path, monkeypatch)

        async with _api_client() as client:
            # Seed SQLite with manual fp16 to ensure CLI flags override stale DB entries
            resp = await client.post("/api/config", json={"settings": {"inference_precision": "fp16"}})
            assert resp.status_code == 200

        endpoint = parse_sovits_endpoint("http://127.0.0.1:9880", source="default")
        proc = MagicMock()
        proc.poll.return_value = None
        monkeypatch.setattr(rs, "_SPAWNED_SOVITS_PROC", proc)
        for flag, device, configured, label in (("cpu", "cpu", "cpu", "CPU"), ("fp32", "cuda", "fp32", "FP32")):
            os.environ.pop("GPT_SOVITS_PRECISION", None)
            os.environ.pop("GPT_SOVITS_DEVICE", None)
            rs.sync_runtime_precision(**{flag: True})
            monkeypatch.setattr(rs, "_SPAWNED_SOVITS_LAUNCH", EngineLaunch(proc, "127.0.0.1", 9880, device, False))
            telem = _collect_hardware_telemetry_sync(endpoint, gpu_snapshot=(True, "NVIDIA GeForce RTX 3060"))
            assert telem.configured_precision == configured
            assert telem.inference_precision == label
            assert telem.next_inference_precision == label
            assert telem.precision_pending_restart is False

    async def test_cli_precision_auto_skips_db_and_retains_cache(self, tmp_path, monkeypatch):
        fake_engine = _setup_sovits_project(tmp_path, monkeypatch)

        async with _api_client() as client:
            resp = await client.post("/api/config", json={"settings": {"inference_precision": "fp16"}})
            assert resp.status_code == 200

            write_precision_cache(tmp_path, str(fake_engine), is_half=False, device="cuda")
            assert read_precision_cache(tmp_path)["is_half"] is False

            rs.sync_runtime_precision(precision="auto")

            assert resolve_initial_device_and_half(
                tmp_path, fake_engine, db_path=get_settings().db_path, gpu_available=True
            ) == ("cuda", False, "cache")

            endpoint = parse_sovits_endpoint("http://127.0.0.1:9880", source="default")
            telem_auto = _collect_hardware_telemetry_sync(endpoint, gpu_snapshot=(True, "NVIDIA GeForce RTX 3060"))
            assert telem_auto.configured_precision == "auto"

            cfg_resp = await client.get("/api/config")
            assert cfg_resp.status_code == 200
            assert cfg_resp.json()["settings"]["inference_precision"] == "auto"

            spawn_calls = _patch_fake_spawn(monkeypatch)

            data = await _restart(client, None)
            assert data["is_half"] is False
            assert data["precision"] == "FP32"
            assert spawn_calls[-1] == ("127.0.0.1", 9880, False, "cuda")

    async def test_cli_fp32_runtime_override_via_config_api(self, tmp_path, monkeypatch):
        _setup_sovits_project(tmp_path, monkeypatch)

        rs.sync_runtime_precision(fp32=True)
        assert os.environ.get("GPT_SOVITS_PRECISION") == "fp32"

        async with _api_client() as client:
            assert (await _get_json(client, "/api/config"))["settings"]["inference_precision"] == "fp32"
            for precision in ("fp16", "auto"):
                r_post = await client.post("/api/config", json={"settings": {"inference_precision": precision}})
                assert r_post.status_code == 200
                assert r_post.json()["settings"]["inference_precision"] == precision
                assert (await _get_json(client, "/api/config"))["settings"]["inference_precision"] == precision
                hw = (await _get_json(client, "/api/system/status"))["hardware"]
                assert hw["configured_precision"] == precision
                if precision == "fp16":
                    assert hw["next_inference_precision"] == "FP16"

    @pytest.mark.parametrize(
        ("cli_kwargs", "expected_env_precision", "expected_env_device"),
        [
            ({"fp32": True}, "fp32", None),
            ({"cpu": True}, "cpu", "cpu"),
        ],
    )
    async def test_cli_restart_with_explicit_precision_and_subsequent_default_restart(
        self, tmp_path, monkeypatch, cli_kwargs, expected_env_precision, expected_env_device
    ):
        _setup_sovits_project(tmp_path, monkeypatch)
        monkeypatch.setattr(
            "galgame2voice.utils.hardware.detect_gpu_capability",
            lambda: (True, "Mock NVIDIA GPU", 0),
        )
        monkeypatch.setattr(
            "galgame2voice.routers.health._get_gpu_telemetry_cached",
            lambda: (True, "Mock NVIDIA GPU"),
        )
        _patch_sovits_resolver(monkeypatch, "http://127.0.0.1:9880")
        spawn_calls, captured_envs = _patch_fake_spawn(monkeypatch, track_launch=True)

        rs.sync_runtime_precision(**cli_kwargs)
        assert os.environ.get("GPT_SOVITS_PRECISION") == expected_env_precision
        assert os.environ.get("GPT_SOVITS_DEVICE") == expected_env_device

        async with _api_client() as client:
            for payload in ({"precision": "fp16"}, {}, {"precision": "auto"}):
                assert (await _restart(client, payload))["precision"] == "FP16"
                assert spawn_calls[-1] == ("127.0.0.1", 9880, True, "cuda")
                if payload == {"precision": "fp16"}:
                    assert captured_envs[-1].get("GPT_SOVITS_DEVICE") != "cpu"
                if payload != {}:
                    hw = (await _get_json(client, "/api/system/status"))["hardware"]
                    assert hw["inference_precision"] == "FP16"
                    assert hw["next_inference_precision"] == "FP16"
                    assert hw["precision_pending_restart"] is False


@pytest.mark.asyncio
async def test_invalid_sovits_url_and_params_return_chinese_guidance(tmp_path, monkeypatch):
    _setup_sovits_project(tmp_path, monkeypatch, create_engine=False)
    async with _api_client() as client:
        bad_url = await client.post("/api/config", json={"settings": {"gpt_sovits_url": "127.0.0.1:9880"}})
        assert bad_url.status_code == 400
        detail = bad_url.json()["detail"]
        assert "语音引擎地址格式无效" in detail
        assert "http://127.0.0.1:9880" in detail
        assert "Invalid gpt_sovits_url" not in detail

        bad_param = await client.post(
            "/api/config", json={"settings": {"audio_retention_minutes": "not-a-number"}}
        )
        assert bad_param.status_code == 422
        param_detail = bad_param.json()["detail"]
        assert "全局配置参数格式或范围无效" in param_detail

        too_long = await client.post("/api/config", json={"settings": {"audio_retention_minutes": 999999}})
        assert too_long.status_code == 422
        assert "全局配置参数格式或范围无效" in too_long.json()["detail"]
        assert "Invalid configuration parameters" not in param_detail
