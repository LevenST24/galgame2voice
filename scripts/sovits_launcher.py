"""GPT-SoVITS hardware diagnostics, process spawning, and precision calibration."""

import subprocess
import sys
from pathlib import Path
from typing import Any

from galgame2voice.services.engine_supervisor import (
    _launch_sovits_process,
    build_gpt_sovits_env as _build_gpt_sovits_env,
    get_engine_supervisor,
)
from galgame2voice.utils.hardware import get_gpu_vram_status

def _run_server():
    from scripts import run_server
    return run_server


def detect_gpu_capability() -> tuple[bool, str, int | None]:
    """
    Detects GPU compute availability and primary device metadata.
    Re-exported from galgame2voice.utils.hardware for backward compatibility.
    """
    import galgame2voice.utils.hardware as hw

    return hw.detect_gpu_capability()


def get_system_memory_status() -> tuple[float | None, float | None]:
    """
    Returns (total_ram_gb, available_ram_gb) for the host system.
    Re-exported from galgame2voice.utils.hardware for backward compatibility.
    """
    import galgame2voice.utils.hardware as hw
    return hw.get_system_memory_status()


def build_gpt_sovits_env(
    sovits_dir: Path,
    is_half: bool = False,
    *,
    project_root: Path | None = None,
) -> dict[str, str]:
    """Constructs an isolated process environment for GPT-SoVITS."""
    root = _run_server()._resolve_project_root() if project_root is None else Path(project_root)
    return _build_gpt_sovits_env(sovits_dir, is_half=is_half, project_root=root)


def get_system_ram_gb() -> tuple[float, float]:
    """
    Returns (total_ram_gb, avail_ram_gb) for the host system.
    Re-exported backward-compatibility shim using galgame2voice.utils.hardware.
    """
    total, avail = get_system_memory_status()
    return total or 0.0, avail or 0.0


def run_hardware_diagnostics() -> dict[str, Any]:
    """
    Comprehensive pre-flight hardware and environment diagnostics.
    Inspects GPU availability via NVIDIA vendor-name matching, plus VRAM and system memory.
    Displays upfront commercial-grade notices and guidance.
    """
    diag: dict[str, Any] = {
        "cuda_available": False,
        "gpu_names": [],
        "total_ram_gb": 0.0,
        "avail_ram_gb": 0.0,
        "has_nvidia": False,
    }

    # 1. System Memory Check
    diag["total_ram_gb"], diag["avail_ram_gb"] = _run_server().get_system_ram_gb()

    # 2. GPU Detection
    gpu_avail, gpu_name, count = _run_server().detect_gpu_capability()
    gpu_names = [gpu_name] if gpu_name and gpu_name != "N/A" else []
    diag["gpu_names"] = gpu_names
    diag["cuda_available"] = gpu_avail

    all_gpu_str = " ".join(gpu_names).lower()
    diag["has_nvidia"] = gpu_avail or any(k in all_gpu_str for k in ["nvidia", "geforce", "rtx", "gtx", "quadro", "tesla"])

    # 3. Print upfront commercial-grade notices
    print("\n[环境巡检] 正在诊断系统硬件与运行环境...")

    if diag["has_nvidia"] or diag["cuda_available"]:
        nvidia_names = [g for g in gpu_names if any(k in g.lower() for k in ["nvidia", "geforce", "rtx", "gtx"])]
        detected_name = nvidia_names[0] if nvidia_names else (gpu_names[0] if gpu_names else "NVIDIA GPU")
        print(f"      [硬件就绪] 检测到独立显卡: {detected_name} (按厂商名匹配识别，实际推理设备与精度以引擎校准结果为准)")
        vram_total, vram_free = get_gpu_vram_status()
        if vram_total is not None:
            diag["vram_total_gb"] = vram_total
            diag["vram_free_gb"] = vram_free
            if vram_total <= 4.1:
                print(f"      [显存提示] 显卡物理显存为 {vram_total:.1f} GB (显存较紧凑)。")
                print("                长时间连续多轮对话或高并发时可能存在显存溢出(OOM)风险。")
                print(
                    "                若遇显存不足，可在「设置中心 → 语音服务 → 计算方式」选「CPU 模式」并在「运行状态」重启引擎，"
                    "或通过 `启动.bat --cpu`（Linux/macOS 下为 `bash run.sh --cpu`）启动。"
                )
            else:
                print(f"      [显存就绪] 显存容量: {vram_total:.1f} GB (当前空闲约 {vram_free:.1f} GB)")

        cached = _run_server().read_precision_cache(_run_server()._resolve_project_root())
        if cached and cached.get("device") == "cpu":
            print("      [推理模式] 已配置为 CPU 稳定模式推理 (免显存占用，利用大内存防爆显存)。")
        elif cached and cached.get("is_half") is False:
            print("      [精度校准] 已缓存校准结果: 此设备使用 FP32 单精度推理 (保证发声正常)。")
        else:
            print("      [精度校准] 引擎就绪后将自动校准 FP16/FP32 精度，无需手动配置。")
    else:
        print("      [硬件提示] 未检测到兼容的 NVIDIA 独立显卡或 CUDA 推理环境。")
        print("                系统将以 CPU 兼容模式运行。首次模型加载与推理耗时较长属于正常现象，建议在配置 NVIDIA 显卡的电脑上使用以获得最佳体验。")

    if diag["avail_ram_gb"] > 0:
        if diag["avail_ram_gb"] < 1.8:
            print(f"      [内存提示] 当前系统空闲物理内存约 {diag['avail_ram_gb']:.1f} GB (总计 {diag['total_ram_gb']:.1f} GB)。建议关闭高内存占用的后台应用以确保语音合成流畅。")
        elif diag["total_ram_gb"] < 4.0:
            print(f"      [内存提示] 本机物理内存较小 ({diag['total_ram_gb']:.1f} GB)，若并发较高可能受限，建议配置虚拟内存。")
        else:
            print(f"      [内存就绪] 系统物理内存充裕: 空闲 {diag['avail_ram_gb']:.1f} GB / 总计 {diag['total_ram_gb']:.1f} GB")

    print("      [巡检通过] 运行环境诊断完毕。\n")
    return diag


def _spawn_sovits_process(
    sovits_dir: Path,
    host: str,
    port: int,
    is_half: bool,
    device: str = "cuda",
    *,
    project_root: Path | None = None,
) -> subprocess.Popen:
    """Launches the GPT-SoVITS API daemon with the given precision and device, binding to launcher lifecycle."""
    root = _run_server()._resolve_project_root() if project_root is None else Path(project_root)
    proc, assigned = _launch_sovits_process(
        sovits_dir,
        host,
        port,
        is_half,
        device=device,
        project_root=root,
        warn_missing_runtime=True,
    )
    prec_label = "CPU" if str(device).lower() == "cpu" else ("FP16" if is_half else "FP32")
    print(f"      [OK] 已在后台启动 GPT-SoVITS (PID: {proc.pid}, {prec_label})")
    if sys.platform == "win32" and not assigned:
        print("      [提示] Windows 未允许绑定引擎进程；请用 Ctrl+C 正常退出以清理引擎。")
    return proc


def _find_custom_voice_ref_audio(
    default_text: str = "テスト、聞こえていますか。",
    default_lang: str = "ja",
) -> tuple[Path | None, str, str]:
    """
    Fallback when no character package is available: inspect SQLite voice_profiles.
    Prioritizes settings.active_voice_profile_id, then walks rows by is_default DESC, id ASC.
    Resolves relative reference audio files against the configured project root.
    Returns (ref_audio_path, prompt_text, prompt_lang) or (None, default_text, default_lang).
    """
    conn = None
    cur = None
    try:
        import sqlite3

        settings = _run_server().get_settings()
        db_path = getattr(settings, "db_path", None)
        if not db_path:
            return None, default_text, default_lang
        db_file = Path(db_path)
        if not db_file.is_file():
            return None, default_text, default_lang

        # 只读查询 SQLite (优先使用 mode=ro URI，失败则普通连接)
        try:
            from galgame2voice.database.backups import sqlite_readonly_uri

            conn = sqlite3.connect(sqlite_readonly_uri(db_file.resolve()), uri=True, timeout=2.0)
        except Exception:
            conn = sqlite3.connect(str(db_file), timeout=2.0)

        conn.row_factory = sqlite3.Row
        cur = conn.cursor()

        active_id = None
        try:
            cur.execute("SELECT active_voice_profile_id FROM settings WHERE id = 1;")
            s_row = cur.fetchone()
            if s_row and s_row["active_voice_profile_id"] is not None:
                active_id = s_row["active_voice_profile_id"]
        except sqlite3.OperationalError as e:
            if "locked" in str(e).lower() or "busy" in str(e).lower():
                return None, default_text, default_lang
        except Exception:
            pass

        if active_id is not None:
            cur.execute(
                "SELECT * FROM voice_profiles ORDER BY CASE WHEN id = ? THEN 0 ELSE 1 END, is_default DESC, id ASC;",
                (active_id,),
            )
        else:
            cur.execute("SELECT * FROM voice_profiles ORDER BY is_default DESC, id ASC;")

        candidates = cur.fetchall()
        project_root = _run_server()._resolve_project_root()

        for row in candidates:
            keys = row.keys()
            raw_ref = (
                row["ref_audio_path"]
                if "ref_audio_path" in keys and row["ref_audio_path"]
                else (row["refer_audio_path"] if "refer_audio_path" in keys else "")
            )
            if not raw_ref or not str(raw_ref).strip():
                continue

            p_ref = Path(str(raw_ref).strip())
            candidate = p_ref if p_ref.is_absolute() else project_root / p_ref
            resolved_file: Path | None = None
            try:
                if candidate.is_file():
                    resolved_file = candidate.resolve()
            except OSError:
                pass

            if resolved_file is not None:
                raw_text = (
                    row["prompt_text"]
                    if "prompt_text" in keys and row["prompt_text"]
                    else (row["refer_text"] if "refer_text" in keys else None)
                )
                raw_lang = (
                    row["prompt_lang"]
                    if "prompt_lang" in keys and row["prompt_lang"]
                    else (row["refer_language"] if "refer_language" in keys else None)
                )
                prompt_text = str(raw_text).strip() if raw_text and str(raw_text).strip() else default_text
                prompt_lang = str(raw_lang).strip() if raw_lang and str(raw_lang).strip() else default_lang
                return resolved_file, prompt_text, prompt_lang

    except Exception:
        return None, default_text, default_lang
    finally:
        if cur is not None:
            try:
                cur.close()
            except Exception:
                pass
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    return None, default_text, default_lang


def _probe_engine_identity(base_url: str, *, timeout: float = 3.0) -> str:
    """Asks a busy engine port whether GPT-SoVITS answers there.

    api_v2 answers GET /control without a command with 400 (some builds 200).
    Returns "engine" for that, "other" when something else answered or the
    connection broke, and "unknown" when nothing answered in time (a busy engine
    can be slow, so a timeout is not proof either way).
    """
    import http.client
    import socket as _socket
    import urllib.error
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(f"{base_url.rstrip('/')}/control", timeout=timeout) as resp:
            status = resp.status
    except urllib.error.HTTPError as exc:
        status = exc.code
    except (TimeoutError, _socket.timeout):
        return "unknown"
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, _socket.timeout)):
            return "unknown"
        return "other"
    except (http.client.HTTPException, OSError):
        return "other"
    return "engine" if status in (200, 400) else "other"


def _probe_synth_peak(host: str, port: int, timeout: float = 90.0) -> float | None:
    """
    Synthesizes one short test sentence via the engine's /tts endpoint and returns
    the WAV peak amplitude (0.0~1.0). Returns None when the probe is INCONCLUSIVE
    (timeout / connection / HTTP error / no reference audio) — None never means 'silent'.
    """
    import urllib.parse
    import urllib.request

    ref_audio: Path | None = None
    prompt_text = "テスト、聞こえていますか。"
    prompt_lang = "ja"

    # 1. 优先沿用角色包参考音频（优先 default 角色包，其次任意可用角色包）
    try:
        from galgame2voice.services.character_manager import get_character_manager
        mgr = get_character_manager()

        def _resolve_pkg_audio(pkg) -> tuple[Path | None, str, str]:
            if pkg and pkg.manifest and pkg.manifest.emotions:
                emo = pkg.manifest.emotions.get("gentle") or next(iter(pkg.manifest.emotions.values()), None)
                if emo:
                    resolved = pkg.resolve_audio_path(emo.audio)
                    if resolved and resolved.is_file():
                        return resolved, emo.text or prompt_text, emo.lang or prompt_lang
            return None, prompt_text, prompt_lang

        ref_audio, prompt_text, prompt_lang = _resolve_pkg_audio(mgr.get_default_character())
        if ref_audio is None:
            for p in mgr.get_available_characters():
                ref_audio, prompt_text, prompt_lang = _resolve_pkg_audio(p)
                if ref_audio is not None:
                    break
    except Exception:
        pass

    # 2. 未找到可用角色包时，回退读取 SQLite voice_profiles 中的自定义音色参考音频
    if ref_audio is None:
        try:
            ref_audio, prompt_text, prompt_lang = _find_custom_voice_ref_audio(prompt_text, prompt_lang)
        except Exception:
            pass

    # 3. 若既无角色包也无任何有效自定义参考音频文件，安全返回 None
    if ref_audio is None or not ref_audio.is_file():
        return None

    try:
        from galgame2voice.services.gpt_sovits_client import wav_peak_amplitude
    except Exception:
        from galgame2voice.utils.audio_spec import wav_peak_amplitude

    params = urllib.parse.urlencode({
        "text": "テスト、聞こえていますか。",
        "text_lang": "ja",
        "ref_audio_path": str(ref_audio),
        "prompt_text": prompt_text,
        "prompt_lang": prompt_lang,
    })
    url = f"http://{host}:{port}/tts?{params}"
    # 直接连接，绕过系统代理（本机回环地址不应走代理）
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            audio = resp.read()
    except Exception:
        return None
    if not audio:
        return None
    return wav_peak_amplitude(audio)


def calibrate_engine_precision(
    sovits_dir: Path,
    is_half: bool,
    probe_fn,
    restart_fn,
    *,
    project_root: Path | None = None,
) -> tuple[bool, bool]:
    """
    Evidence-based precision calibration: the engine proves which precision works
    on THIS machine, no GPU model names involved.

    Decision table (probe returns peak amplitude, or None = inconclusive):
      peak > 0     -> current precision verified; cache it.
      peak == 0    -> current precision produces silence:
          FP16     -> restart with FP32 and re-probe: audible -> FP32 verified + cached;
                      still silent/inconclusive -> keep FP32, no cache (deeper issue).
          FP32     -> keep FP32, no cache (deeper issue than precision).
      None         -> inconclusive; keep current setting, no cache.

    Returns (final_is_half, calibrated) where calibrated means a verified value was cached.
    """
    root = _run_server()._resolve_project_root() if project_root is None else Path(project_root)
    peak = probe_fn()
    if peak is None:
        print("      [精度校准] 探针未完成 (未配置参考音频或网络/超时)，跳过本次校准，沿用当前精度。")
        return is_half, False
    if peak > 0:
        _run_server().write_precision_cache(root, str(sovits_dir), is_half)
        return is_half, True

    # Silence on FP16: restart with FP32 and verify.
    if is_half:
        print("      [精度校准] FP16 探针结果为纯静音 —— 此设备半精度推理有缺陷，正在以 FP32 重启引擎...")
        new_proc = restart_fn(False)
        if new_proc is None:
            print("      [WARN] FP32 引擎重启失败，请查看 logs/gpt_sovits.log。")
            return False, False
        peak_fp32 = probe_fn()
        if peak_fp32 is not None and peak_fp32 > 0:
            _run_server().write_precision_cache(root, str(sovits_dir), False)
            print("      [OK] 精度校准完成: 此设备使用 FP32 单精度，语音输出正常。结果已缓存，下次启动直接生效。")
            return False, True
        print("      [WARN] FP32 探针仍为静音或未完成 —— 问题可能不在精度，请查看 logs/gpt_sovits.log。")
        return False, False

    # Silence on FP32: precision is not the culprit.
    print("      [WARN] FP32 探针为纯静音 —— 问题可能不在精度，请查看 logs/gpt_sovits.log。")
    return is_half, False


_PORT_READY_SETTLE_SECONDS = 2.0


def _wait_for_sovits_port(proc, host: str, port: int) -> bool:
    """Waits while proc stays alive until (host, port) starts accepting connections."""
    slow_hint_printed = False
    ticks = 0
    while proc is not None and proc.poll() is None:
        _run_server().time.sleep(0.5)
        ticks += 1
        if proc.poll() is not None:
            break
        if _run_server().is_port_in_use(port, host):
            return proc.poll() is None
        if not slow_hint_printed and ticks >= 240:
            print("\n      [提示] GPT-SoVITS 模型仍在后台加载中 (详见 logs/gpt_sovits.log)")
            slow_hint_printed = True
    return False


def _calibrate_precision_after_ready(
    sovits_dir: Path,
    host: str,
    port: int,
    is_half: bool,
    precision_source: str,
    device: str = "cuda",
) -> None:
    """Runs the calibration probe in the readiness-monitor thread once the engine answers."""
    if precision_source != "default" or device == "cpu":
        return  # an already-resolved precision (cli/env/db/cache/yaml) or CPU mode skips the probe

    root = _run_server()._resolve_project_root()

    def probe() -> float | None:
        return _run_server()._probe_synth_peak(host, port)

    def restart(new_is_half: bool):
        from galgame2voice.services.gpt_sovits_client import get_gpt_sovits_client
        from galgame2voice.services.sovits_endpoint import parse_sovits_endpoint

        supervisor = get_engine_supervisor()
        target_url = parse_sovits_endpoint(f"http://{host}:{port}", source="runtime").base_url
        with supervisor.restart_guard(target_url):
            try:
                get_gpt_sovits_client().invalidate_model_state()
            except Exception as exc:
                print(f"      [WARN] 作废客户端音色状态失败: {exc}")

            old = _run_server()._SPAWNED_SOVITS_PROC
            if old is not None:
                try:
                    _run_server().terminate_process_tree(old.pid)
                except Exception:
                    pass
            # Wait for the old engine to release the port before relaunching.
            port_released = False
            for _ in range(20):
                _run_server().time.sleep(0.5)
                if not _run_server().is_port_in_use(port, host):
                    port_released = True
                    break
            if old is not None:
                supervisor.clear_owned_process(project_root=root)
            if not port_released:
                print(f"      [WARN] 旧 GPT-SoVITS 进程未在 10 秒内释放端口 {port}，取消拉起新进程。")
                return None
            try:
                proc = supervisor.spawn_process(
                    sovits_dir,
                    host,
                    port,
                    new_is_half,
                    device=device,
                    project_root=root,
                )
            except Exception as exc:
                print(f"      [WARN] 引擎重启失败: {exc}")
                return None

        if not _run_server()._wait_for_sovits_port(proc, host, port):
            return None
        # Give the model a moment to finish loading weights after port bind.
        _run_server().time.sleep(_PORT_READY_SETTLE_SECONDS)
        return proc if proc.poll() is None else None

    # Give the model a moment to finish loading weights after port bind.
    _run_server().time.sleep(_PORT_READY_SETTLE_SECONDS)
    _, calibrated = _run_server().calibrate_engine_precision(
        sovits_dir, is_half, probe, restart, project_root=root,
    )
    if calibrated:
        cached_half = _run_server().read_precision_cache(root)
        if cached_half is not None and cached_half.get("is_half") is False:
            print("      [精度校准] 此设备已记录为 FP32 模式 (FP16 半精度输出纯静音)。")


def ensure_gpt_sovits_running(
    fp16: bool = False,
    fp32: bool = False,
    cpu: bool = False,
    precision: str | None = None,
):
    """
    Spawns the local GPT-SoVITS API daemon if it is not already running.
    Runs non-blocking parallel readiness checking in the background.

    The engine address comes from the unified resolver (explicit process env >
    SQLite > .env > built-in default). Remote endpoints are never managed by
    this launcher: no fallback to a local 127.0.0.1:9880 process is performed.
    """
    _run_server().sync_runtime_precision(
        fp16=fp16,
        fp32=fp32,
        cpu=cpu,
        precision=precision,
    )
    try:
        from galgame2voice.services.sovits_endpoint import (
            resolve_effective_sovits_endpoint_sync,
        )

        endpoint = resolve_effective_sovits_endpoint_sync()
        sovits_host, sovits_port = endpoint.host, endpoint.port
        sovits_is_local = endpoint.is_local
        sovits_base_url = endpoint.base_url
    except ValueError as exc:
        print(f"      [错误] GPT-SoVITS 配置地址无效 ({exc})，拒绝静默启动本地引擎。请检查配置。")
        return
    except Exception as exc:
        print(f"      [WARN] GPT-SoVITS 地址读取异常 ({exc})，回落到默认 127.0.0.1:9880")
        sovits_host, sovits_port = "127.0.0.1", 9880
        sovits_is_local = True
        sovits_base_url = "http://127.0.0.1:9880"
    print(f"[1/2] 正在检测 GPT-SoVITS 语音推理引擎 ({sovits_host}:{sovits_port})...")
    if _run_server().is_port_in_use(sovits_port, sovits_host):
        identity = _probe_engine_identity(sovits_base_url)
        if identity == "engine":
            print("      [OK] GPT-SoVITS 语音引擎已在运行")
        elif identity == "other":
            action = (
                "改为其他未占用的本机地址（如 http://127.0.0.1:9881）"
                if sovits_port == 9880
                else "改回 http://127.0.0.1:9880"
            )
            print(
                f"      [WARN] 端口 {sovits_port} 已被别的程序占用，那里运行的不是语音引擎。"
                f"请关闭占用这个端口的程序，或在「设置中心 → 语音服务」把「语音服务地址」{action}后重新启动。"
            )
        else:
            print(
                f"      [提示] 端口 {sovits_port} 已有程序在监听，但几秒内没有应答语音引擎的检测。"
                "如果是正在忙的语音引擎可以忽略；否则请关闭占用这个端口的程序后重新启动。"
            )
        return
    if not sovits_is_local:
        print(
            f"      [WARN] 配置的远端 GPT-SoVITS ({sovits_base_url}) 不可达；"
            "本启动器不会回退到本地 127.0.0.1:9880，请在远端主机上自行启动引擎后重试。"
        )
        return

    sovits_dir = _run_server().find_gpt_sovits_directory()
    if not sovits_dir:
        print("      [提示] 未自动定位到 GPT-SoVITS 目录，若已在其他终端运行请忽略。")
        return

    print(f"      [..] 定位到 GPT-SoVITS: {sovits_dir}")
    print("      [..] 正在后台拉起 GPT-SoVITS API 引擎...")

    # Precision and device resolution order:
    # 1. CLI explicit flags: --cpu, --fp16, --fp32, or --precision
    # 2. Environment variable: GPT_SOVITS_PRECISION / GPT_SOVITS_DEVICE
    # 3. Saved setting in SQLite database (SettingsInDB)
    # 4. Verified calibration cache: data/precision.json
    # 5. Existing engine config: tts_infer.yaml
    # 6. Default fallback: CUDA FP16 if GPU present, else CPU
    prec_opt = (precision or "").lower()
    root = _run_server()._resolve_project_root()
    if cpu or prec_opt == "cpu":
        device = "cpu"
        is_half = False
        precision_source = "cli"
        print("      [推理模式] 已指定 --cpu 稳定模式运行 (免显存占用，利用大内存防爆显存)。")
    elif fp16 or prec_opt == "fp16":
        device = "cuda"
        is_half = True
        precision_source = "cli"
        print("      [推理精度] 已指定 --fp16 半精度模式运行。")
    elif fp32 or prec_opt == "fp32":
        device = "cuda"
        is_half = False
        precision_source = "cli"
        print("      [推理精度] 已指定 --fp32 单精度模式运行。")
    else:
        device, is_half, precision_source = _run_server().resolve_initial_device_and_half(
            root, sovits_dir, db_path=_run_server().get_settings().db_path,
        )
        if device == "cpu":
            prec_str = "CPU 稳定模式"
        else:
            prec_str = "FP16 半精度" if is_half else "FP32 单精度"
        if precision_source == "env":
            print(f"      [推理精度] 已通过环境变量手动指定 {prec_str}。")
        elif precision_source == "db":
            print(f"      [推理精度] 使用控制台保存的配置: {prec_str} (来源: SQLite数据库设置)")
        elif precision_source == "cache":
            print(f"      [推理精度] 使用已验证的校准结果: {prec_str} (来源: data/precision.json)")
        elif precision_source == "yaml":
            print(f"      [推理精度] 使用现有引擎配置文件: {prec_str} (来源: tts_infer.yaml)")
        elif device == "cpu":
            print("      [推理精度] 未检测到 NVIDIA 显卡，语音引擎使用 CPU 模式（较慢）。")
        else:
            print("      [推理精度] 未指定固定精度，进入自动校准模式 (初始 FP16，就绪后验证发声)。")
    try:
        proc = get_engine_supervisor().spawn_process(
            sovits_dir, sovits_host, sovits_port, is_half, device=device, project_root=root,
        )

        # Non-blocking parallel readiness monitor (engine logs written to gpt_sovits.log)
        print("      [..] GPT-SoVITS 正在后台加载模型 (伴侣服务先行启动)...")

        def _wait_for_sovits_readiness_worker():
            if _run_server()._wait_for_sovits_port(proc, sovits_host, sovits_port):
                print(f"\n      [OK] GPT-SoVITS 语音引擎已就绪 (http://{sovits_host}:{sovits_port}/)")
                _run_server()._calibrate_precision_after_ready(sovits_dir, sovits_host, sovits_port, is_half, precision_source, device=device)
                return
            if proc is not None and proc.poll() is not None:
                print(f"\n      [WARN] GPT-SoVITS 异常退出 (退出码: {proc.returncode})，详见 logs/gpt_sovits.log")

        monitor_thread = _run_server().threading.Thread(
            target=_wait_for_sovits_readiness_worker,
            daemon=True,
            name="sovits-readiness-monitor",
        )
        monitor_thread.start()
    except Exception as e:
        print(f"      [WARN] 启动 GPT-SoVITS 失败: {e}")



