"""
GPT-SoVITS API Client for galgame2voice.

Single shared async client with:
  - Persistent httpx connection pool (keep-alive, no per-request TCP churn)
  - Tiered timeouts (fast connect fail, long GPU inference read)
  - Transient-failure retry for TTS synthesis
  - asyncio.Lock inference mutex shared across the whole application
  - 3-step atomic model switching with rollback
  - Hot base_url reload (settings console changes take effect immediately)
"""

import array
import asyncio
import logging
import os
from pathlib import Path
import re
import struct
import sys
import time
from typing import Any, AsyncGenerator

import httpx

from galgame2voice.config import get_settings
from galgame2voice.services.audio_identity import SourceFile, VoicePreparation, bind_audio_options, database_scope
from galgame2voice.services.voice_resources import VoiceResourceGuard
from galgame2voice.services.engine_supervisor import get_managed_launch_for_url, mark_engine_launch_ready
from galgame2voice.utils.path_guard import find_moved_engine_file, resolve_existing_audio_path

from galgame2voice.utils.audio_spec import (
    PCM_32KHZ_16BIT_MONO_BYTE_RATE,
    REFERENCE_AUDIO_MAX_SECONDS,
    REFERENCE_AUDIO_MIN_SECONDS,
    SILENT_AUDIO_ERROR,
    AudioSpec,
    AudioSpecCache,
    _AUDIO_SPEC_CACHE,
    _safe_resolve_path,
    async_probe_audio_duration_seconds,
    extract_wav_duration,
    is_silent_audio,
    probe_audio_duration_seconds,
    probe_audio_spec,
    resolve_reference_audio_path,
    validate_reference_audio,
    wav_is_silent,
    wav_peak_amplitude,
)
from galgame2voice.services.tts_options import (
    TTS_PRESETS,
    VoiceProfileWeightSpec,
    _TTS_NUMERIC_RANGES,
    _TTS_STRING_MAXLEN,
    _extract_weight_spec,
    resolve_tts_options,
    validate_user_tts_options,
)
from galgame2voice.utils.text_splitter import normalize_dialogue_prosody
from galgame2voice.utils.prosody import (
    DYNAMIC_SPEED_MIN,
    DYNAMIC_SPEED_MAX,
    DYNAMIC_TEMP_MIN,
    DYNAMIC_TEMP_MAX,
    clamp_dynamic_speed,
    clamp_dynamic_temperature,
)
from galgame2voice.services.dynamic_batcher import (
    get_speed_tracker,
    get_batch_scheduler,
)
from galgame2voice.utils.japanese_phonetics import (
    clean_japanese_parentheses,
    extract_stage_directions_and_emotion,
    normalize_japanese_for_tts,
)

logger = logging.getLogger("galgame2voice.services.gpt_sovits_client")


# Backward-compatibility alias
_GLOBAL_AUDIO_SPEC_CACHE = _AUDIO_SPEC_CACHE


# ============================================================================
# GPT-SoVITS Client
# ============================================================================

# Tiered timeout profile: fail fast on connect, allow long GPU synthesis reads.
# NOTE: health probe connect is capped at 1s because some VPN/TUN proxy stacks delay even
# loopback connection-refused to ~2s; a healthy local engine connects in <50ms.
TTS_TIMEOUT = httpx.Timeout(connect=5.0, read=300.0, write=15.0, pool=15.0)
SWITCH_TIMEOUT = httpx.Timeout(connect=5.0, read=120.0, write=15.0, pool=15.0)
HEALTH_TIMEOUT = httpx.Timeout(connect=1.0, read=2.5, write=2.5, pool=2.5)
# Failures of the connection itself. They depend on the address, not the path, so a
# health probe that hits one does not try another path on the same address.
HEALTH_CONNECTION_ERRORS = (httpx.NetworkError, httpx.ConnectTimeout, httpx.RemoteProtocolError)
# The player-engine watch only opens a TCP connection; see forget_models_if_engine_stopped.
ENGINE_WATCH_CONNECT_TIMEOUT = 1.0

ENDPOINT_SET_GPT_WEIGHTS = "/set_gpt_weights"
ENDPOINT_SET_SOVITS_WEIGHTS = "/set_sovits_weights"
ENDPOINT_SET_REFER_AUDIO = "/set_refer_audio"
ENDPOINT_CONTROL = "/control"
ENDPOINT_TTS = "/tts"

# api_v2 answers /tts with WAV by default; any other 200 body (a proxy's sign-in page,
# another web app on the same port) must not be saved or cached as audio.
NON_AUDIO_RESPONSE_ERROR = (
    "语音引擎返回的内容不是音频（可能是网页或错误信息），已丢弃。"
    "请确认语音引擎地址指向 GPT-SoVITS 的 api_v2 服务（默认 http://127.0.0.1:9880）后重试。"
)


MISSING_VOICE_FILE_ERROR = (
    "语音引擎找不到所选音色的模型或参考音频文件（可能被移动、改名或删除）。"
    "请在「设置中心 → 角色与会话」重新选择音色、重新导入角色包，或重新创建自定义音色。"
)
# api_v2 opens the path it is sent on its own disk, so an engine on another PC, in WSL or
# on the Docker host reports this computer's intact files as missing.
ENGINE_CANNOT_READ_LOCAL_FILES_ERROR = (
    "语音引擎找不到这台电脑上的音色文件，文件本身都还在。"
    "GPT-SoVITS 按文件路径读取模型和参考音频；引擎运行在另一台电脑、WSL 或 Docker 容器里时，"
    "需要让它在同样的路径下也能读到这些文件，否则请把引擎和本程序放在同一台电脑上。文字聊天可继续使用。"
)


def _is_wav_payload(data: bytes | bytearray) -> bool:
    return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"


_NON_ZERO_BYTE_RE = re.compile(rb"[^\x00]")


def _resolve_cleaned_tts_text(text: str, options: dict[str, Any] | None) -> str:
    """Reuses pre-normalized text from internal pipeline options when its source matches."""
    if options:
        cached = options.get("_normalized_text")
        if isinstance(cached, str) and (
            "_normalized_source_text" not in options or options["_normalized_source_text"] == text
        ):
            return cached
    return normalize_japanese_for_tts(text)


class _IncrementalWavPeakScanner:
    """Incrementally scans newly arrived WAV PCM bytes for non-zero peak amplitude in O(N) total time."""

    __slots__ = (
        "_header_parsed",
        "_unsupported",
        "_audio_format",
        "_sample_width",
        "_data_offset",
        "_data_end_limit",
        "_scanned_offset",
        "_max_peak",
    )

    def __init__(self) -> None:
        self._header_parsed: bool = False
        self._unsupported: bool = False
        self._audio_format: int = 0
        self._sample_width: int = 0
        self._data_offset: int = 0
        self._data_end_limit: int = 0
        self._scanned_offset: int = 0
        self._max_peak: float | None = None

    def _try_parse_header(self, buf: bytearray | bytes | memoryview) -> bool:
        if self._header_parsed:
            return not self._unsupported
        buf_len = len(buf)
        if buf_len < 44:
            return False
        if buf[:4] != b"RIFF" or buf[8:12] != b"WAVE":
            self._header_parsed = True
            self._unsupported = True
            return False

        pos = 12
        fmt_start: int | None = None
        fmt_len = 0
        while pos + 8 <= buf_len:
            chunk_id = bytes(buf[pos : pos + 4])
            chunk_size = int.from_bytes(buf[pos + 4 : pos + 8], "little")
            chunk_data_start = pos + 8
            if chunk_id == b"fmt ":
                if chunk_data_start + chunk_size > buf_len:
                    return False
                fmt_start = chunk_data_start
                fmt_len = chunk_size
            elif chunk_id == b"data":
                self._header_parsed = True
                if fmt_start is None or fmt_len < 16:
                    self._unsupported = True
                    return False
                audio_format, _channels, _rate, _byte_rate, _align, bits = struct.unpack_from(
                    "<HHIIHH", buf, fmt_start
                )
                if audio_format == 0xFFFE and fmt_len >= 26:
                    audio_format = struct.unpack_from("<H", buf, fmt_start + 24)[0]
                if audio_format == 1 and bits == 16:
                    self._audio_format = 1
                    self._sample_width = 2
                elif audio_format == 3 and bits == 32:
                    self._audio_format = 3
                    self._sample_width = 4
                else:
                    self._unsupported = True
                    return False
                self._data_offset = chunk_data_start
                self._data_end_limit = chunk_data_start + chunk_size
                self._scanned_offset = chunk_data_start
                return True
            next_pos = chunk_data_start + chunk_size + (chunk_size & 1)
            if next_pos > buf_len:
                return False
            pos = next_pos
        return False

    def scan(self, buf: bytearray | bytes | memoryview) -> float | None:
        if not self._try_parse_header(buf):
            return None

        available_end = min(len(buf), self._data_end_limit)
        new_bytes = available_end - self._scanned_offset
        sample_width = self._sample_width
        complete_bytes = (new_bytes // sample_width) * sample_width
        if complete_bytes > 0:
            mv = memoryview(buf)[self._scanned_offset : self._scanned_offset + complete_bytes]
            if _NON_ZERO_BYTE_RE.search(mv) is None:
                chunk_peak = 0.0
            elif self._audio_format == 1:
                samples = array.array("h")
                samples.frombytes(mv)
                if sys.byteorder == "big":
                    samples.byteswap()
                chunk_peak = max(abs(min(samples)), abs(max(samples))) / 32768.0
            else:
                float_samples = array.array("f")
                float_samples.frombytes(mv)
                if sys.byteorder == "big":
                    float_samples.byteswap()
                chunk_peak = max(abs(s) for s in float_samples)
            self._max_peak = chunk_peak if self._max_peak is None else max(self._max_peak, chunk_peak)
            self._scanned_offset += complete_bytes
        return self._max_peak


def describe_sovits_api_error(detail: str | None) -> str | None:
    """Translates GPT-SoVITS api_v2 HTTP 400 error bodies into actionable Chinese guidance."""
    text = (detail or "").lower()
    if not text:
        return None
    if any(k in text for k in ("defaultcpuallocator", "not enough memory", "can't allocate memory", "std::bad_alloc")):
        return "电脑内存不足，语音没能合成。请关闭占用内存的程序，或缩短这句台词后再试。"
    if "out of memory" in text:
        return "语音引擎显存不足。请关闭其他占用显存的程序，或在「设置中心 → 语音服务 → 计算方式」改选「CPU 模式」后到「运行状态」重启引擎。"
    if "底模缺失" in text:
        return "语音引擎目录缺少 v3/v4 底模，无法加载该角色的 v3/v4 模型。请重新完整解压 GPT-SoVITS 整合包，或在「设置中心 → 语音服务」改选完整的引擎目录。"
    # Engines older than the weights fail on the 2-byte version head (KeyError b'05')
    # or, before heads existed, while unpickling the file.
    if (any(k in text for k in ("size mismatch", "loading state_dict", "missing key(s) in state_dict", "unexpected key(s) in state_dict",
                                "unpickling", "invalid load key", "head2version"))
            or re.search(r"b'0\d'", text)):
        return "角色模型权重与当前 GPT-SoVITS 引擎版本不匹配（常见于 v2、v2Pro、v3、v4 混用，或引擎版本过旧）。请升级 GPT-SoVITS 整合包，或在「设置中心 → 语音服务」改选与模型匹配的引擎目录，或在「角色与会话」切换兼容音色。"
    if any(k in text for k in ("3-10 second", "3~10", "3-10秒", "3～10")):
        return "参考音频时长不在 3–10 秒范围内，语音引擎已拒绝。请在「设置中心 → 角色与会话」更换 3–10 秒的参考音频或切换其他音色。"
    if any(
        k in text
        for k in (
            "format not recognised",
            "unsupported encoding",
            "unsupported format",
            "unsupported audio",
            "malformed file",
            "unknown format",
            "unimplemented format",
        )
    ):
        return "语音引擎读不出这段参考音频（格式不受支持或文件已损坏），请转成 wav 后重新创建音色。"
    if any(k in text for k in ("no such file or directory", "filenotfounderror", "error opening", "cannot find the path")):
        return MISSING_VOICE_FILE_ERROR
    if "is not supported" in text and "lang" in text:
        return "语音引擎不认识这个音色的语言代码。请检查角色包 manifest.json 里情感的语言字段（lang），改为 ja、zh 或 en 后，在「设置中心 → 角色与会话」点「扫描」。"
    # torch.load on an empty or truncated .pth/.ckpt (interrupted copy or extract)
    if any(k in text for k in ("ran out of input", "invalid load key", "failed finding central directory", "pytorchstreamreader")):
        return "模型文件不完整或已损坏（可能没复制完或解压失败），语音引擎无法读取。请重新导入该角色包，或在「设置中心 → 角色与会话」切换其他音色。"
    return None


def describe_engine_file_error(detail: str | None, sent_path: Any) -> str | None:
    """Like describe_sovits_api_error, but a 'missing' file that exists here means the engine runs elsewhere."""
    message = describe_sovits_api_error(detail)
    if message == MISSING_VOICE_FILE_ERROR:
        try:
            p = Path(str(sent_path or ""))
            if p.is_absolute() and p.is_file():
                return ENGINE_CANNOT_READ_LOCAL_FILES_ERROR
        except (OSError, ValueError):
            pass
    return message


def _tts_status_error(status_code: int, detail: str, payload: dict[str, Any]) -> RuntimeError:
    if describe_engine_file_error(detail, payload.get("ref_audio_path")) == ENGINE_CANNOT_READ_LOCAL_FILES_ERROR:
        return RuntimeError(ENGINE_CANNOT_READ_LOCAL_FILES_ERROR)
    return RuntimeError(f"TTS synthesis failed with status {status_code}: {detail}")


def describe_tts_synthesis_error(exc_or_msg: Exception | str | None) -> str | None:
    """Translates non-audio or GPT-SoVITS /tts HTTP error responses into Chinese guidance."""
    raw = str(exc_or_msg or "")
    if NON_AUDIO_RESPONSE_ERROR in raw:
        return NON_AUDIO_RESPONSE_ERROR
    if ENGINE_CANNOT_READ_LOCAL_FILES_ERROR in raw:
        return ENGINE_CANNOT_READ_LOCAL_FILES_ERROR
    if raw.startswith("TTS synthesis failed with status"):
        return describe_sovits_api_error(raw)
    return None


def missing_character_voice_message(target: Any) -> str | None:
    """Explain a failed switch when a profile's file under characters/ is missing."""
    settings = get_settings()
    root = database_scope(settings.project_root)
    chars_prefix = database_scope(settings.characters_dir).rstrip(os.sep) + os.sep
    is_dict = isinstance(target, dict)
    for key in ("gpt_weights_path", "sovits_weights_path", "ref_audio_path", "refer_audio_path"):
        raw = str((target.get(key) if is_dict else getattr(target, key, None)) or "").strip().strip("\"'")
        if raw:
            p = Path(raw) if Path(raw).is_absolute() else Path(root) / raw.replace("\\", "/")
            scoped = database_scope(p)
            if scoped.startswith(chars_prefix) and not Path(scoped).is_file():
                name = str((target.get("name") if is_dict else getattr(target, "name", None)) or "").strip() or "当前角色"
                return (
                    f"找不到角色「{name}」的语音文件：程序文件夹里的 characters 文件夹中没有它了。"
                    "如果是从旧版升级，请把旧文件夹里的 characters 文件夹复制过来；"
                    "也可以到「设置中心 → 角色与会话」重新选择角色。"
                )
    return None

PARAM_WEIGHTS_PATH = "weights_path"
PARAM_REFER_AUDIO_PATH = "refer_audio_path"
PARAM_STREAMING_MODE = "streaming_mode"
STREAM_SILENCE_PRE_BUFFER_MAX_BYTES = 131072  # 128 KiB (~2.05s of 32kHz 16-bit mono audio)


class GptSovitsClient:
    """
    Asynchronous client for the GPT-SoVITS api_v2 service.

    One instance = one persistent httpx connection pool + one inference mutex.
    The whole application should share a single instance (see get_gpt_sovits_client)
    so that synthesis and model switching are globally serialized against the
    single GPU inference engine.

    Mock-server mode (`server=`) is preserved for the test suite.
    """

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:9880",
        timeout: float = 300.0,
        client: httpx.AsyncClient | None = None,
        server: Any | None = None,
    ):
        self.base_url = str(base_url).rstrip("/")
        self.timeout = timeout
        self._client = client
        self.server = server  # MockGptSovitsServer in tests
        self.lock = asyncio.Lock()

        # State tracking
        self.active_profile: Any | None = None
        self.is_switching: bool = False
        self.current_gpt_weights: str | None = None
        self.current_sovits_weights: str | None = None
        self._loaded_gpt_source: SourceFile | None = None
        self._loaded_sovits_source: SourceFile | None = None
        self._model_state_uncertain = False
        self._endpoint_generation = 0
        self._model_state_revision = 0
        self.current_refer_audio: str | None = None
        self._loaded_refer_source: SourceFile | None = None
        self._prompt_refer_source: SourceFile | None = None
        self.current_refer_text: str | None = None
        self.current_refer_language: str | None = None
        self.last_switch_error: str | None = None

        # In-flight request tracking for hot URL swaps: each connection
        # pool tracks its own in-flight requests so old pools can close as
        # soon as their own requests drain, rather than waiting for new traffic.
        self._inflight_by_client: dict[Any, int] = {}
        self._close_task: asyncio.Task | None = None

    def _inc_inflight(self, client: Any) -> None:
        if client is not None:
            self._inflight_by_client[client] = self._inflight_by_client.get(client, 0) + 1

    def _dec_inflight(self, client: Any) -> None:
        if client is not None:
            current = self._inflight_by_client.get(client, 0)
            if current <= 1:
                self._inflight_by_client.pop(client, None)
            else:
                self._inflight_by_client[client] = current - 1

    def _get_inflight(self, client: Any) -> int:
        if client is None:
            return 0
        return self._inflight_by_client.get(client, 0)

    # ------------------------------------------------------------------
    # Connection pool lifecycle
    # ------------------------------------------------------------------

    def _get_client(self) -> httpx.AsyncClient:
        """Lazily creates and reuses a pooled httpx.AsyncClient (keep-alive)."""
        if hasattr(self, "_http_client") and self._http_client is not None:
            return self._http_client
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                trust_env=False,
                timeout=TTS_TIMEOUT,
                limits=httpx.Limits(
                    max_keepalive_connections=20,
                    max_connections=50,
                    keepalive_expiry=30.0,
                ),
            )
        return self._client

    # Backward compatibility alias
    _get_http_client = _get_client

    async def aclose(self) -> None:
        """Closes the pooled HTTP client. Safe to call multiple times."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()

    def invalidate_model_state(self) -> None:
        """Forget models when an engine is replaced or restarted.

        Advance the generation first so in-flight weight acknowledgements cannot
        republish a stopped engine's configuration. The next voice request
        prepares its own models under the existing engine lock.
        """
        self._endpoint_generation += 1
        self._model_state_revision += 1
        self._model_state_uncertain = True
        self.active_profile = None
        self.current_gpt_weights = self.current_sovits_weights = None
        self._loaded_gpt_source = self._loaded_sovits_source = self._loaded_refer_source = self._prompt_refer_source = None
        self.current_refer_audio = self.current_refer_text = self.current_refer_language = None
        self.last_switch_error = None

    def _observe_connection_loss(self, generation: int, revision: int) -> None:
        """A failed old observation cannot invalidate a later model confirmation."""
        if generation == self._endpoint_generation and revision == self._model_state_revision:
            self.invalidate_model_state()

    async def set_base_url(self, new_url: str) -> None:
        """Hot-reloads the GPT-SoVITS endpoint URL, recreating the connection pool."""
        new_url = str(new_url).strip().rstrip("/")
        if not new_url:
            return
        if new_url == self.base_url:
            return
        logger.info("GPT-SoVITS base URL changing: %s -> %s", self.base_url, new_url)
        self.base_url = new_url
        self.invalidate_model_state()
        # Swap the client atomically; drain in-flight requests (or give up
        # after a grace period) before closing the old pool so ongoing
        # synthesis streams are not cut off mid-read.
        old_client = self._client
        self._client = None
        if old_client is not None and not old_client.is_closed:
            # The grace period must be no shorter than the TTS read timeout:
            # a legitimate slow synthesis can hold a streaming response open
            # for up to TTS_TIMEOUT.read seconds; force-closing earlier would
            # cut off in-flight streams mid-read (RemoteProtocolError).
            min_grace = float(TTS_TIMEOUT.read) + 30.0
            grace = max(
                float(os.getenv("GALGAME2VOICE_CLIENT_CLOSE_GRACE_SECONDS", "30") or 30),
                min_grace,
            )

            async def _close_when_drained() -> None:
                force_closed = False
                try:
                    loop = asyncio.get_running_loop()
                    deadline = loop.time() + grace
                    # Bounded poll on purpose. An asyncio.Event would need to be
                    # created here (not in __init__) to avoid binding to whichever
                    # loop built this singleton, and this client is shared across
                    # loops in tests; a 0.25s poll for at most `grace` seconds is
                    # cheaper than that coupling.
                    while self._get_inflight(old_client) > 0 and loop.time() < deadline:  # noqa: ASYNC110
                        await asyncio.sleep(0.25)
                    force_closed = self._get_inflight(old_client) > 0
                except asyncio.CancelledError:
                    force_closed = True
                except Exception as wait_err:
                    logger.debug("Error while waiting for connection pool to drain: %s", wait_err)
                if force_closed:
                    logger.warning(
                        "Force-closing stale GPT-SoVITS connection pool after %.0fs grace: "
                        "%d request(s) still in flight; their streams may be interrupted.",
                        grace,
                        self._get_inflight(old_client),
                    )
                try:
                    await old_client.aclose()
                except Exception as close_err:
                    logger.debug("Non-critical: error closing old GPT-SoVITS client: %s", close_err)
                finally:
                    self._inflight_by_client.pop(old_client, None)

            # Keep a strong reference so the task cannot be garbage collected.
            if self._close_task is not None and not self._close_task.done():
                self._close_task.cancel()
            self._close_task = asyncio.create_task(_close_when_drained())

    async def _request(
        self,
        method: str,
        path: str,
        json_data: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: httpx.Timeout | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> httpx.Response:
        """Internal HTTP request dispatcher supporting mock server or pooled httpx."""
        base_url = self.base_url
        before_launch = get_managed_launch_for_url(base_url)
        generation = self._endpoint_generation
        revision = self._model_state_revision
        try:
            if self.server is not None and hasattr(self.server, "handle_request"):
                resp = await self.server.handle_request(method, path, json_data=json_data, params=params)
            else:
                http_client = client if client is not None else self._get_http_client()
                # An explicit None would disable every timeout; fall back to the
                # pooled client's TTS_TIMEOUT instead.
                resp = await http_client.request(
                    method, f"{base_url}{path}", json=json_data, params=params,
                    timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT,
                )
            if resp.status_code in (200, 400):
                mark_engine_launch_ready(before_launch, base_url)
            return resp
        except (httpx.NetworkError, httpx.ConnectTimeout, httpx.RemoteProtocolError):
            self._observe_connection_loss(generation, revision)
            raise

    # ------------------------------------------------------------------
    # Health & Diagnostic Endpoints
    # ------------------------------------------------------------------

    async def check_health(self) -> dict[str, Any]:
        """
        Probes GPT-SoVITS reachability via GET /control (api_v2 control endpoint returns 400 when active).
        HTTP 200/400 proves the engine is alive and listening; other codes / network errors are unreachable.
        One connection error is retried on the same path; only a second consecutive connection
        error forgets loaded models. GET / is tried only when /control fails some other way:
        on Windows a refused local connection runs into the 1 s connect budget, so probing /
        after it doubled the wait for an engine that is not running.
        Dispatches through the mock server when one is configured (tests).
        """
        base_url = self.base_url
        before_launch = get_managed_launch_for_url(base_url)
        generation = self._endpoint_generation
        revision = self._model_state_revision
        try:
            mocked = self.server is not None and hasattr(self.server, "handle_request")
            client = None if mocked else self._get_http_client()
            connection_errors = HEALTH_CONNECTION_ERRORS

            async def probe(path: str) -> httpx.Response:
                async def once() -> httpx.Response:
                    if mocked:
                        return await self.server.handle_request("GET", path)
                    return await client.get(f"{base_url}{path}", timeout=HEALTH_TIMEOUT)

                try:
                    return await once()
                except connection_errors:
                    # A single broken keep-alive or a stalled proxy hop is not an
                    # engine restart. httpx drops that connection; retry this path once.
                    try:
                        return await once()
                    except connection_errors:
                        # Two failures in a row may bridge a restart.
                        # A slow response, pool wait, or HTTP 503 does not.
                        # Never erase a later model confirmation or another URL.
                        self._observe_connection_loss(generation, revision)
                        raise

            try:
                resp = await probe(ENDPOINT_CONTROL)
            except connection_errors:
                raise
            except httpx.ReadTimeout:
                # Connected, but silent: api_v2 synthesizes on its only event loop and
                # answers nothing else until the line is done. The engine is there.
                return {"connected": False, "status": "busy", "url": base_url,
                        "error": "ReadTimeout: engine accepted the connection but is busy"}
            except Exception:
                resp = await probe("/")

            if resp.status_code in (200, 400):
                mark_engine_launch_ready(before_launch, base_url)
                return {
                    "connected": True,
                    "status": "running",
                    "url": base_url,
                    "http_status": resp.status_code,
                    "current_gpt_weights": self.current_gpt_weights if generation == self._endpoint_generation else None,
                    "current_sovits_weights": self.current_sovits_weights if generation == self._endpoint_generation else None,
                }
            return {
                "connected": False,
                "status": "unreachable",
                "url": base_url,
                "http_status": resp.status_code,
                "error": f"Unexpected status code: {resp.status_code}",
                "current_gpt_weights": self.current_gpt_weights if generation == self._endpoint_generation else None,
                "current_sovits_weights": self.current_sovits_weights if generation == self._endpoint_generation else None,
            }
        except Exception as exc:
            return {
                "connected": False,
                "status": "unreachable",
                "url": base_url,
                "error": f"{type(exc).__name__}: {exc}",
            }

    async def forget_models_if_engine_stopped(self) -> None:
        """Notice a player-run engine that holds a voice going away.

        A package started on the same port answers /tts with its own default model,
        so only a lost connection can tell the next line to load the character's
        weights again. A bare TCP connect sends no HTTP request, so the engine's
        console stays quiet. As in check_health, two failed connects in a row forget
        the models. The app watches the engines it starts itself.
        """
        if self.server is not None or self.lock.locked():
            return
        if not (self.current_gpt_weights or self.current_sovits_weights):
            return
        base_url = self.base_url
        if get_managed_launch_for_url(base_url) is not None:
            return
        generation = self._endpoint_generation
        revision = self._model_state_revision
        url = httpx.URL(base_url)
        port = url.port or (443 if url.scheme == "https" else 80)
        for _ in range(2):
            try:
                _, writer = await asyncio.wait_for(
                    asyncio.open_connection(url.host, port, happy_eyeballs_delay=0.25),
                    ENGINE_WATCH_CONNECT_TIMEOUT,
                )
            except (OSError, asyncio.TimeoutError):
                continue
            writer.close()
            return
        self._observe_connection_loss(generation, revision)

    async def control(self, command: str = "restart") -> dict[str, Any]:
        """Sends control command to GPT-SoVITS service."""
        if command in {"restart", "exit"}:
            # The command can take effect even if its response is disconnected.
            self.invalidate_model_state()
        resp = await self._request("POST", ENDPOINT_CONTROL, json_data={"command": command})
        if resp.status_code == 200:
            return resp.json()
        raise RuntimeError(f"Control command failed with status {resp.status_code}: {resp.text}")

    # ------------------------------------------------------------------
    # Individual Weight Endpoints
    # ------------------------------------------------------------------

    async def _request_model_state(
        self, path: str, params: dict[str, Any], generation: int,
        timeout: httpx.Timeout | None = None,
    ) -> httpx.Response:
        """Do not publish an old engine's acknowledgement after a swap/restart."""
        if generation != self._endpoint_generation:
            raise ValueError("语音引擎已切换或重启，请重新选择音色。")
        self._model_state_revision += 1
        try:
            response = await self._request("GET", path, params=params, timeout=timeout)
        finally:
            self._model_state_revision += 1
        if generation != self._endpoint_generation:
            raise ValueError("语音引擎已切换或重启，请重新选择音色。")
        return response

    async def set_gpt_weights(self, weights_path: str) -> bool:
        """Sets GPT weights path. Loading onto GPU may take tens of seconds."""
        async with self.lock:
            generation = self._endpoint_generation
            source = await asyncio.to_thread(SourceFile.capture, weights_path)
            was_uncertain = self._model_state_uncertain
            self._model_state_uncertain = True
            try:
                resp = await self._request_model_state(ENDPOINT_SET_GPT_WEIGHTS, {PARAM_WEIGHTS_PATH: weights_path}, generation, SWITCH_TIMEOUT)
            except (Exception, asyncio.CancelledError):
                self._model_state_uncertain = True
                self.active_profile = None
                raise
            if resp.status_code == 200:
                self.current_gpt_weights = weights_path
                self._loaded_gpt_source = source
                self._model_state_uncertain = was_uncertain
                return True
            logger.error("Failed to set GPT weights (%s): HTTP %d %s", weights_path, resp.status_code, resp.text)
            self._model_state_uncertain = True
            return False

    async def set_sovits_weights(self, weights_path: str) -> bool:
        """Sets SoVITS weights path. Loading onto GPU may take tens of seconds."""
        async with self.lock:
            generation = self._endpoint_generation
            source = await asyncio.to_thread(SourceFile.capture, weights_path)
            was_uncertain = self._model_state_uncertain
            self._model_state_uncertain = True
            try:
                resp = await self._request_model_state(ENDPOINT_SET_SOVITS_WEIGHTS, {PARAM_WEIGHTS_PATH: weights_path}, generation, SWITCH_TIMEOUT)
            except (Exception, asyncio.CancelledError):
                self._model_state_uncertain = True
                self.active_profile = None
                raise
            if resp.status_code == 200:
                self.current_sovits_weights = weights_path
                self._loaded_sovits_source = source
                self._model_state_uncertain = was_uncertain
                return True
            logger.error("Failed to set SoVITS weights (%s): HTTP %d %s", weights_path, resp.status_code, resp.text)
            self._model_state_uncertain = True
            return False

    def models_unchanged(self) -> bool:
        """Whether local model and reference files still match the revisions loaded by this client."""
        return not self._model_state_uncertain and all(source is None or source == SourceFile.capture(path, audio=audio) for source, path, audio in (
            (self._loaded_gpt_source, self.current_gpt_weights, False),
            (self._loaded_sovits_source, self.current_sovits_weights, False),
            (self._loaded_refer_source, self.current_refer_audio, True),
        ))

    def loads_new_weights(self, target: Any, force: bool = False) -> bool:
        """Whether switching to ``target`` would load GPT or SoVITS weights (reads file stats)."""
        if force or self._model_state_uncertain:
            return True
        try:
            spec = _extract_weight_spec(target)
        except ValueError:
            return True
        return any(
            not current or current != path or loaded is not None and loaded != SourceFile.capture(path)
            for current, loaded, path in (
                (self.current_gpt_weights, self._loaded_gpt_source, spec.gpt_weights_path),
                (self.current_sovits_weights, self._loaded_sovits_source, spec.sovits_weights_path),
            )
        )

    async def set_refer_audio(
        self,
        refer_audio_path: str,
        refer_text: str = "",
        refer_language: str = "ja",
    ) -> bool:
        """Sets reference audio."""
        async with self.lock:
            generation = self._endpoint_generation
            refer_audio_path = await asyncio.to_thread(resolve_reference_audio_path, refer_audio_path)
            source = await asyncio.to_thread(SourceFile.capture, refer_audio_path, audio=True)
            resp = await self._request_model_state(ENDPOINT_SET_REFER_AUDIO, {PARAM_REFER_AUDIO_PATH: refer_audio_path}, generation)
            if resp.status_code == 200:
                self.current_refer_audio = refer_audio_path
                self._loaded_refer_source = source
                self._prompt_refer_source = source
                self.current_refer_text = refer_text
                self.current_refer_language = refer_language
                return True
            logger.error("Failed to set refer audio (%s): HTTP %d %s", refer_audio_path, resp.status_code, resp.text)
            return False

    # ------------------------------------------------------------------
    # 3-Step Atomic Model Switching with Auto-Rollback
    # ------------------------------------------------------------------

    async def _rollback_weights(
        self,
        prev_spec: VoiceProfileWeightSpec | None,
        current_spec: VoiceProfileWeightSpec | None = None,
        rollback_sovits: bool = False,
        rollback_gpt: bool = False,
        rollback_refer: bool = False,
    ) -> None:
        """Rolls back GPT-SoVITS server weights and reference audio to previous spec."""
        if not prev_spec:
            return
        generation = self._endpoint_generation
        if rollback_sovits and prev_spec.sovits_weights_path:
            if not current_spec or prev_spec.sovits_weights_path != current_spec.sovits_weights_path:
                source = await asyncio.to_thread(SourceFile.capture, prev_spec.sovits_weights_path)
                response = await self._request_model_state(ENDPOINT_SET_SOVITS_WEIGHTS, {PARAM_WEIGHTS_PATH: prev_spec.sovits_weights_path}, generation, SWITCH_TIMEOUT)
                if response.status_code != 200:
                    raise RuntimeError("SoVITS 模型回滚失败，请重新选择音色。")
                self.current_sovits_weights = prev_spec.sovits_weights_path
                self._loaded_sovits_source = source
        if rollback_gpt and prev_spec.gpt_weights_path:
            if not current_spec or prev_spec.gpt_weights_path != current_spec.gpt_weights_path:
                source = await asyncio.to_thread(SourceFile.capture, prev_spec.gpt_weights_path)
                response = await self._request_model_state(ENDPOINT_SET_GPT_WEIGHTS, {PARAM_WEIGHTS_PATH: prev_spec.gpt_weights_path}, generation, SWITCH_TIMEOUT)
                if response.status_code != 200:
                    raise RuntimeError("GPT 模型回滚失败，请重新选择音色。")
                self.current_gpt_weights = prev_spec.gpt_weights_path
                self._loaded_gpt_source = source
        if rollback_refer and prev_spec.refer_audio_path:
            rollback_ref = resolve_reference_audio_path(prev_spec.refer_audio_path)
            source = await asyncio.to_thread(SourceFile.capture, rollback_ref, audio=True)
            response = await self._request_model_state(ENDPOINT_SET_REFER_AUDIO, {PARAM_REFER_AUDIO_PATH: rollback_ref}, generation)
            if response.status_code != 200:
                raise RuntimeError("参考音频回滚失败，请重新选择音色。")
            self.current_refer_audio = rollback_ref
            self._loaded_refer_source = source
            self._prompt_refer_source = source
        self._model_state_uncertain = False

    async def switch_voice_profile(self, target: Any, force: bool = False) -> bool:
        """
        Switches GPT-SoVITS voice profile in 3 transactional steps:
          Step 1: GET /set_gpt_weights?weights_path=... (skipped if identical weights already loaded)
          Step 2: GET /set_sovits_weights?weights_path=... (skipped if identical weights already loaded)
          Step 3: GET /set_refer_audio?refer_audio_path=...

        If any step fails, automatically rolls back previous steps to restore
        the prior working state. Mutex protected with asyncio.Lock.
        """
        async with self.lock:
            return await self._switch_voice_profile_locked(target, force=force)

    async def _switch_voice_profile_locked(self, target: Any, force: bool = False) -> bool:
        """Caller holds the engine mutex through preparation and inference."""
        generation = self._endpoint_generation
        force = force or self._model_state_uncertain
        self.is_switching = True
        self.last_switch_error = None
        spec = _extract_weight_spec(target)
        prev_profile = self.active_profile
        prev_spec = _extract_weight_spec(prev_profile) if prev_profile else None

        logger.info("Switching voice profile to '%s' (GPT: %s, SoVITS: %s)...",
                    spec.name, spec.gpt_weights_path, spec.sovits_weights_path)

        try:
            self._model_state_uncertain = True
            gpt_source = await asyncio.to_thread(SourceFile.capture, spec.gpt_weights_path)
            sovits_source = await asyncio.to_thread(SourceFile.capture, spec.sovits_weights_path)
            # Step 1: GPT weights (skip if identical weights already loaded and not force)
            needs_gpt_update = (force or not self.current_gpt_weights or self.current_gpt_weights != spec.gpt_weights_path
                                or self._loaded_gpt_source is not None and self._loaded_gpt_source != gpt_source)
            if needs_gpt_update:
                r1 = await self._request_model_state(ENDPOINT_SET_GPT_WEIGHTS, {PARAM_WEIGHTS_PATH: spec.gpt_weights_path}, generation, SWITCH_TIMEOUT)
                if r1.status_code != 200:
                    self.last_switch_error = describe_engine_file_error(r1.text, spec.gpt_weights_path)
                    logger.error("Switch to '%s' failed at Step 1 (GPT weights %s): %s", spec.name, spec.gpt_weights_path, r1.text)
                    return False
                self.current_gpt_weights = spec.gpt_weights_path
                self._loaded_gpt_source = gpt_source
            else:
                logger.debug("Skipping /set_gpt_weights: '%s' already loaded", spec.gpt_weights_path)

            # Step 2: SoVITS weights (skip if identical weights already loaded and not force)
            needs_sovits_update = (force or not self.current_sovits_weights or self.current_sovits_weights != spec.sovits_weights_path
                                   or self._loaded_sovits_source is not None and self._loaded_sovits_source != sovits_source)
            if needs_sovits_update:
                r2 = await self._request_model_state(ENDPOINT_SET_SOVITS_WEIGHTS, {PARAM_WEIGHTS_PATH: spec.sovits_weights_path}, generation, SWITCH_TIMEOUT)
                if r2.status_code != 200:
                    self.last_switch_error = describe_engine_file_error(r2.text, spec.sovits_weights_path)
                    logger.error("Switch to '%s' failed at Step 2 (SoVITS weights %s): %s. Initiating rollback...", spec.name, spec.sovits_weights_path, r2.text)
                    await self._rollback_weights(prev_spec, spec, rollback_gpt=True)
                    return False
                self.current_sovits_weights = spec.sovits_weights_path
                self._loaded_sovits_source = sovits_source
            else:
                logger.debug("Skipping /set_sovits_weights: '%s' already loaded", spec.sovits_weights_path)

            # Step 3: Reference Audio
            resolved_ref_audio = resolve_reference_audio_path(spec.refer_audio_path)
            refer_source = await asyncio.to_thread(SourceFile.capture, resolved_ref_audio, audio=True)
            # The engine caches the prompt by path, so a clip saved over the same file is sent again.
            is_same_refer = bool(
                self.current_refer_audio
                and self.current_refer_audio == resolved_ref_audio
                and self._loaded_refer_source == refer_source
                and self.current_refer_text == spec.refer_text
                and self.current_refer_language == spec.refer_language
            )
            if force or not is_same_refer:
                r3 = await self._request_model_state(ENDPOINT_SET_REFER_AUDIO, {PARAM_REFER_AUDIO_PATH: resolved_ref_audio}, generation)
                if r3.status_code != 200:
                    self.last_switch_error = describe_engine_file_error(r3.text, resolved_ref_audio)
                    logger.error("Switch to '%s' failed at Step 3 (Refer Audio %s): %s. Initiating rollback...", spec.name, resolved_ref_audio, r3.text)
                    await self._rollback_weights(prev_spec, spec, rollback_sovits=True, rollback_gpt=True, rollback_refer=True)
                    return False
                self._prompt_refer_source = refer_source

            self.current_refer_audio = resolved_ref_audio
            self._loaded_refer_source = refer_source
            self.current_refer_text = spec.refer_text
            self.current_refer_language = spec.refer_language
            self.active_profile = target
            self._model_state_uncertain = False
            logger.info("Successfully switched voice profile to '%s'", spec.name)
            return True

        except asyncio.CancelledError:
            self.active_profile = None
            raise
        except Exception as exc:
            logger.error("Exception during voice profile switch to '%s': %s. Rolling back...", spec.name, exc, exc_info=True)
            if generation != self._endpoint_generation:
                self._model_state_uncertain = True
                self.active_profile = None
                return False
            if prev_spec:
                try:
                    await self._rollback_weights(prev_spec, rollback_sovits=True, rollback_gpt=True, rollback_refer=True)
                except Exception as rollback_exc:
                    self._model_state_uncertain = True
                    self.active_profile = None
                    # Rollback failure leaves server state diverged from local state — surface it loudly.
                    logger.error("ROLLBACK FAILED after switch error for profile '%s' (server state may diverge): %s", spec.name, rollback_exc, exc_info=True)
            return False
        finally:
            self.is_switching = False

    # ------------------------------------------------------------------
    # Synthesis Endpoints (/tts)
    # ------------------------------------------------------------------

    @classmethod
    def _resolve_payload_ref_audio(cls, ref_audio: str, *, profile_resolved: bool = False) -> str:
        """Resolves reference audio path to absolute path checking project root fallback."""
        if not ref_audio:
            return ""
        if profile_resolved:
            raw = str(ref_audio).strip().strip("'\"")
            if not raw:
                return ""
            try:
                p = Path(raw)
                if p.is_absolute() and p.is_file():
                    return str(_safe_resolve_path(p))

                settings = get_settings()
                char_dir = getattr(settings, "characters_dir", None)
                if char_dir is None and hasattr(settings, "project_root"):
                    char_dir = settings.project_root / "characters"

                bases = [settings.project_root, Path(settings.audio_dir)]
                if char_dir is not None:
                    bases.append(Path(char_dir))

                for base in bases:
                    cand = base / p
                    if cand.is_file():
                        return str(_safe_resolve_path(cand))
                moved = find_moved_engine_file(raw)
                if moved is not None:
                    return str(_safe_resolve_path(moved))
            except (OSError, ValueError):
                pass
            return raw

        found = resolve_existing_audio_path(ref_audio)
        if found is not None:
            return str(_safe_resolve_path(found))
        return ref_audio

    def _build_tts_payload(self, text: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        """Builds standardized GPT-SoVITS official /tts request payload."""
        resolved = resolve_tts_options(options)
        is_profile_resolved = bool((options or {}).get("_profile_prompt_resolved"))
        if is_profile_resolved:
            ref_audio = resolved.get("ref_audio_path") or ""
        else:
            ref_audio = resolved.get("ref_audio_path") or self.current_refer_audio or ""

        if is_profile_resolved and (options or {}).get("prompt_text") is not None:
            ref_text = resolved.get("prompt_text", "")
        else:
            ref_text = resolved.get("prompt_text") or self.current_refer_text or ""

        has_explicit_lang = any(
            (options or {}).get(k) is not None
            for k in ("prompt_lang", "prompt_language", "refer_language")
        )
        if not is_profile_resolved and not has_explicit_lang and self.current_refer_language:
            ref_lang = self.current_refer_language
        elif is_profile_resolved and (options or {}).get("prompt_lang") is not None:
            ref_lang = (options or {}).get("prompt_lang") or resolved.get("prompt_lang") or "ja"
        else:
            ref_lang = resolved.get("prompt_lang") or self.current_refer_language or "ja"

        if not ref_audio:
            raise ValueError(
                "尚未配置角色包或参考音频，请在「设置中心 → 角色与会话」导入角色包或创建自定义音色后重试。"
            )

        ok, reason = validate_reference_audio(ref_audio)
        if not ok:
            logger.warning(
                "Reference audio '%s' validation warning: %s. Proceeding with specified path.",
                ref_audio,
                reason,
            )

        ref_audio = self._resolve_payload_ref_audio(ref_audio, profile_resolved=is_profile_resolved)
        norm_text = normalize_dialogue_prosody(text) or text

        # Latency-driven dynamic batch size calculation
        user_batch_size = (options or {}).get("batch_size")
        is_streaming = bool(resolved.get(PARAM_STREAMING_MODE, False))
        final_batch_size = get_batch_scheduler().compute_batch_size(
            text=norm_text,
            is_streaming=is_streaming,
            split_method=resolved["text_split_method"],
            user_batch_size=user_batch_size,
        )

        return {
            "text": norm_text,
            "text_lang": resolved["text_lang"],
            "ref_audio_path": ref_audio,
            "prompt_text": ref_text,
            "prompt_lang": ref_lang,
            "top_k": resolved["top_k"],
            "top_p": resolved["top_p"],
            "temperature": resolved["temperature"],
            "text_split_method": resolved["text_split_method"],
            "fragment_interval": resolved.get("fragment_interval", 0.3),
            "batch_size": final_batch_size,
            "speed_factor": resolved["speed_factor"],
            PARAM_STREAMING_MODE: resolved.get(PARAM_STREAMING_MODE, False),
            "seed": resolved["seed"],
        }

    @staticmethod
    def _is_transient(exc: Exception) -> bool:
        """Heuristic: network-level errors are transient; HTTP 4xx are not."""
        if isinstance(exc, (httpx.NetworkError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.WriteTimeout,
                            httpx.PoolTimeout, httpx.RemoteProtocolError)):
            return True
        return isinstance(exc, RuntimeError) and "status 5" in str(exc)

    def _record_prompt_refer(self, source: SourceFile) -> None:
        if not source.path:
            return
        self._prompt_refer_source = source
        if self._loaded_refer_source is not None and self._loaded_refer_source.path == source.path:
            self._loaded_refer_source = source

    async def _validate_audio_options(self, opts: dict[str, Any], ref_audio_path: str | None = None) -> None:
        identity = opts["_audio_identity"]
        preparation = opts.get('_voice_preparation')
        if isinstance(preparation, VoicePreparation):
            await asyncio.to_thread(identity.validate_sources, opts, self)
            if not await asyncio.to_thread(identity.models_match, self):
                await asyncio.to_thread(VoiceResourceGuard(engine_url=self.base_url).check)
                if identity.engine_url and identity.engine_url != self.base_url.rstrip('/'):
                    raise ValueError('语音引擎地址已改变，请重新选择音色后重试。')
                target = {
                    'id': opts.get('voice_profile_id'), 'name': preparation.name,
                    'gpt_weights_path': opts['gpt_weights_path'],
                    'sovits_weights_path': opts['sovits_weights_path'],
                    'ref_audio_path': opts.get('ref_audio_path') or opts.get('refer_audio_path', ''),
                    'prompt_text': opts.get('prompt_text', ''),
                    'prompt_lang': opts.get('prompt_lang', 'ja'),
                    'text_lang': opts.get('text_lang', 'ja'),
                }
                if not await self._switch_voice_profile_locked(target):
                    missing = await asyncio.to_thread(missing_character_voice_message, target)
                    raise ValueError(missing or self.last_switch_error or '语音引擎还没准备好，现在只有文字、没有声音。可在「运行状态」查看引擎。')
        await asyncio.to_thread(identity.validate, opts, self)
        # Hot URL swaps do not wait for the potentially long inference mutex.
        if identity.engine_url and identity.engine_url != self.base_url.rstrip("/"):
            raise ValueError("语音引擎地址已改变，请重新选择音色后重试。")
        # /tts reuses the engine's cached prompt for the same path, so reload a clip saved over the cached one.
        prompt_source = self._prompt_refer_source
        if prompt_source is not None and identity.reference.path == prompt_source.path and identity.reference != prompt_source:
            reload_path = ref_audio_path or self.current_refer_audio
            if reload_path:
                resp = await self._request_model_state(
                    ENDPOINT_SET_REFER_AUDIO, {PARAM_REFER_AUDIO_PATH: reload_path}, self._endpoint_generation)
                if resp.status_code != 200:
                    raise ValueError(describe_sovits_api_error(resp.text) or "参考音频重新加载失败，请重新选择音色后重试。")
                self._record_prompt_refer(identity.reference)

    async def synthesize(
        self,
        text: str,
        options: dict[str, Any] | None = None,
        retries: int = 1,
    ) -> bytes:
        """
        Synthesizes text into complete WAV audio bytes.
        Cleans Japanese stage cues before synthesis.
        Guarded by the shared inference mutex lock.
        Retries once on transient network failures.
        """
        opts = await bind_audio_options(dict(options or {}), self)
        async with self.lock:
            cleaned_text = _resolve_cleaned_tts_text(text, opts)
            if not cleaned_text:
                raise ValueError("Text is empty after cleaning stage directions")

            opts[PARAM_STREAMING_MODE] = False
            payload = self._build_tts_payload(cleaned_text, opts)

            attempt = 0
            while True:
                attempt += 1
                try:
                    await self._validate_audio_options(opts, payload.get("ref_audio_path"))
                    generation = self._endpoint_generation
                    t_synth_start = time.perf_counter()
                    req_client = None if (self.server is not None and hasattr(self.server, "handle_request")) else self._get_http_client()
                    self._inc_inflight(req_client)
                    try:
                        resp = await self._request("POST", ENDPOINT_TTS, json_data=payload, client=req_client)
                    finally:
                        self._dec_inflight(req_client)
                    elapsed_s = time.perf_counter() - t_synth_start
                    if resp.status_code != 200:
                        raise _tts_status_error(resp.status_code, resp.text[:300], payload)
                    if not resp.content:
                        raise RuntimeError("TTS synthesis returned empty audio payload")
                    if not _is_wav_payload(resp.content):
                        raise RuntimeError(NON_AUDIO_RESPONSE_ERROR)
                    if generation == self._endpoint_generation:
                        self._record_prompt_refer(opts["_audio_identity"].reference)
                    if wav_is_silent(resp.content):
                        raise RuntimeError(SILENT_AUDIO_ERROR)

                    dur_est = extract_wav_duration(resp.content)
                    try:
                        get_speed_tracker().record(
                            char_count=len(cleaned_text),
                            elapsed_s=elapsed_s,
                            audio_dur_s=dur_est,
                        )
                    except Exception as exc:
                        logger.debug("Speed tracker record error: %s", exc)

                    return resp.content
                except Exception as exc:
                    if attempt <= retries and self._is_transient(exc):
                        logger.warning(
                            "TTS transient failure (attempt %d/%d, %d chars): %s — retrying",
                            attempt, attempt + retries, len(cleaned_text), exc,
                        )
                        await asyncio.sleep(0.8 * attempt)
                        continue
                    raise

    async def _stream_mock_server(
        self,
        payload: dict[str, Any],
        chunk_size: int,
        options: dict[str, Any] | None = None,
    ) -> AsyncGenerator[bytes, None]:
        """Streams synthesis from in-process mock server (used in test suite stubs)."""
        async with self.lock:
            if options is not None:
                await self._validate_audio_options(options, payload.get("ref_audio_path"))
            generation = self._endpoint_generation
            resp = await self._request("POST", ENDPOINT_TTS, json_data=payload)
            if resp.status_code != 200:
                raise _tts_status_error(resp.status_code, resp.text, payload)
            if options is not None and generation == self._endpoint_generation:
                self._record_prompt_refer(options["_audio_identity"].reference)
            audio_bytes = resp.content
            if wav_is_silent(audio_bytes):
                raise RuntimeError(SILENT_AUDIO_ERROR)
            for i in range(0, len(audio_bytes), chunk_size):
                yield audio_bytes[i:i + chunk_size]

    async def _produce_stream_tts_chunks(
        self,
        client: Any,
        url: str,
        payload: dict[str, Any],
        queue: asyncio.Queue,
        sentinel: object,
        profiler: Any | None,
        chunk_size: int,
        options: dict[str, Any] | None = None,
    ) -> None:
        """Pumps streamed bytes from upstream GPT-SoVITS into queue with concurrency & inflight tracking."""
        try:
            async with self.lock:
                if options is not None:
                    await self._validate_audio_options(options, payload.get("ref_audio_path"))
                base_url = url.removesuffix(ENDPOINT_TTS)
                before_launch = get_managed_launch_for_url(base_url)
                generation = self._endpoint_generation
                revision = self._model_state_revision
                self._inc_inflight(client)
                try:
                    async with client.stream("POST", url, json=payload, timeout=TTS_TIMEOUT) as resp:
                        if resp.status_code in (200, 400):
                            mark_engine_launch_ready(before_launch, base_url)
                        if resp.status_code != 200:
                            err_bytes = await resp.aread()
                            raise _tts_status_error(resp.status_code, err_bytes.decode('utf-8', errors='ignore')[:300], payload)
                        if options is not None and generation == self._endpoint_generation:
                            self._record_prompt_refer(options["_audio_identity"].reference)
                        first_upstream_chunk = True
                        async for chunk in resp.aiter_bytes(chunk_size=chunk_size):
                            if chunk:
                                if first_upstream_chunk:
                                    if profiler and hasattr(profiler, "record_upstream_first_byte"):
                                        profiler.record_upstream_first_byte()
                                    first_upstream_chunk = False
                                await queue.put(chunk)
                except (httpx.NetworkError, httpx.ConnectTimeout, httpx.RemoteProtocolError):
                    self._observe_connection_loss(generation, revision)
                    raise
                finally:
                    self._dec_inflight(client)
        except asyncio.CancelledError:
            # The consumer has gone away: enqueueing an error or EOF into its
            # full buffer would prevent cancellation from ever completing.
            raise
        except Exception as exc:
            await queue.put(exc)
        # EOF is needed only while a consumer is still reading. In particular,
        # cancellation during normal data/error enqueue must bypass this put.
        await queue.put(sentinel)

    async def stream_tts(
        self,
        text: str,
        options: dict[str, Any] | None = None,
        chunk_size: int = 4096,
    ) -> AsyncGenerator[bytes, None]:
        """
        Streams synthesized audio in binary chunks with true end-to-end pipelining.

        Audio chunks are streamed from upstream GPT-SoVITS directly to the caller via an
        async queue as soon as they arrive over HTTP, without waiting for the full response
        to finish buffering. The inference lock is released immediately once the upstream
        HTTP response body is consumed, decoupling slow downstream consumers from the GPU mutex.
        """
        cleaned_text = _resolve_cleaned_tts_text(text, options)
        if not cleaned_text:
            raise ValueError("Text is empty after cleaning stage directions")

        opts = await bind_audio_options(dict(options or {}), self)
        opts[PARAM_STREAMING_MODE] = True
        payload = self._build_tts_payload(cleaned_text, opts)
        payload[PARAM_STREAMING_MODE] = True

        t_stream_start = time.perf_counter()

        # Mock server mode (used in test suite stubs)
        if self.server is not None and hasattr(self.server, "handle_request"):
            async for chunk in self._stream_mock_server(payload, chunk_size, opts):
                yield chunk
            return

        # Real GPT-SoVITS engine mode: true upstream -> downstream streaming pipeline
        url = f"{self.base_url}{ENDPOINT_TTS}"
        client = self._get_http_client()
        queue: asyncio.Queue = asyncio.Queue(maxsize=16)
        sentinel = object()
        profiler = opts.get("profiler")

        producer_task = asyncio.create_task(
            self._produce_stream_tts_chunks(
                client=client,
                url=url,
                payload=payload,
                queue=queue,
                sentinel=sentinel,
                profiler=profiler,
                chunk_size=chunk_size,
                options=opts,
            )
        )
        pre_buffer = bytearray()
        peak_scanner = _IncrementalWavPeakScanner()
        checked_silence = False
        total_bytes_streamed = 0

        try:
            while True:
                item = await queue.get()
                if item is sentinel:
                    break
                if isinstance(item, BaseException):
                    raise item

                if not checked_silence:
                    pre_buffer.extend(item)
                    if len(pre_buffer) >= 12 and not _is_wav_payload(pre_buffer[:12]):
                        raise RuntimeError(NON_AUDIO_RESPONSE_ERROR)
                    # Incrementally inspect newly arrived WAV PCM samples in O(N) total time
                    peak = peak_scanner.scan(pre_buffer)
                    if peak is not None and peak > 0.0:
                        checked_silence = True
                        if profiler and hasattr(profiler, "record_app_first_chunk"):
                            profiler.record_app_first_chunk()
                        total_bytes_streamed += len(pre_buffer)
                        yield bytes(pre_buffer)
                        pre_buffer.clear()
                    elif len(pre_buffer) >= STREAM_SILENCE_PRE_BUFFER_MAX_BYTES:
                        raise RuntimeError(SILENT_AUDIO_ERROR)
                else:
                    total_bytes_streamed += len(item)
                    yield item

            if not checked_silence and pre_buffer:
                if not _is_wav_payload(bytes(pre_buffer)):
                    raise RuntimeError(NON_AUDIO_RESPONSE_ERROR)
                if wav_is_silent(bytes(pre_buffer)):
                    raise RuntimeError(SILENT_AUDIO_ERROR)
                if profiler and hasattr(profiler, "record_app_first_chunk"):
                    profiler.record_app_first_chunk()
                total_bytes_streamed += len(pre_buffer)
                yield bytes(pre_buffer)

            elapsed_s = time.perf_counter() - t_stream_start
            try:
                get_speed_tracker().record(
                    char_count=len(cleaned_text),
                    elapsed_s=elapsed_s,
                    audio_dur_s=total_bytes_streamed / PCM_32KHZ_16BIT_MONO_BYTE_RATE,
                )
            except Exception as exc:
                logger.debug("Stream speed tracker record error: %s", exc)

        finally:
            if not producer_task.done():
                producer_task.cancel()
                try:
                    await producer_task
                except (asyncio.CancelledError, Exception):
                    pass


# ============================================================================
# Application-Level Singleton
# ============================================================================

_global_gpt_sovits_client: GptSovitsClient | None = None


def get_gpt_sovits_client() -> GptSovitsClient:
    """
    Returns the application-wide singleton GptSovitsClient.
    All services (TtsService, VoiceManager, routers) MUST share this
    instance so the inference mutex actually serializes GPU access globally.

    The singleton no longer makes endpoint decisions: it starts at the
    built-in default, and the production startup path (main lifespan)
    re-points it via the unified resolver
    (galgame2voice.services.sovits_endpoint).
    """
    global _global_gpt_sovits_client
    if _global_gpt_sovits_client is None:
        from galgame2voice.services.sovits_endpoint import DEFAULT_SOVITS_BASE_URL

        _global_gpt_sovits_client = GptSovitsClient(base_url=DEFAULT_SOVITS_BASE_URL)
    return _global_gpt_sovits_client


async def reload_gpt_sovits_client_base_url(new_url: str) -> None:
    """Hot-updates the singleton's endpoint (called when settings console saves gpt_sovits_url)."""
    client = get_gpt_sovits_client()
    await client.set_base_url(new_url)


ENGINE_WATCH_INTERVAL_SECONDS = 5.0


async def watch_player_engine(
    interval: float = ENGINE_WATCH_INTERVAL_SECONDS,
    client: GptSovitsClient | None = None,
) -> None:
    """Runs for the app's lifetime; see GptSovitsClient.forget_models_if_engine_stopped."""
    while True:
        await asyncio.sleep(interval)
        target = client if client is not None else _global_gpt_sovits_client
        if target is None:
            continue
        try:
            await target.forget_models_if_engine_stopped()
        except Exception as exc:
            logger.debug("Engine watch probe failed: %s", exc)


async def close_gpt_sovits_client() -> None:
    """Closes the singleton's connection pool (called during app shutdown)."""
    global _global_gpt_sovits_client
    if _global_gpt_sovits_client is not None:
        await _global_gpt_sovits_client.aclose()
        _global_gpt_sovits_client = None


__all__ = [
    "GptSovitsClient",
    "missing_character_voice_message",
    "get_gpt_sovits_client",
    "reload_gpt_sovits_client_base_url",
    "close_gpt_sovits_client",
    "clean_japanese_parentheses",
    "extract_stage_directions_and_emotion",
    "extract_wav_duration",
    "normalize_japanese_for_tts",
    "normalize_dialogue_prosody",
    "resolve_tts_options",
    "TTS_PRESETS",
    "_TTS_NUMERIC_RANGES",
    "_TTS_STRING_MAXLEN",
    "validate_user_tts_options",
    "VoiceProfileWeightSpec",
    "_extract_weight_spec",
    "DYNAMIC_SPEED_MIN",
    "DYNAMIC_SPEED_MAX",
    "DYNAMIC_TEMP_MIN",
    "DYNAMIC_TEMP_MAX",
    "clamp_dynamic_speed",
    "clamp_dynamic_temperature",
    "probe_audio_duration_seconds",
    "async_probe_audio_duration_seconds",
    "probe_audio_spec",
    "AudioSpec",
    "AudioSpecCache",
    "_AUDIO_SPEC_CACHE",
    "_GLOBAL_AUDIO_SPEC_CACHE",
    "validate_reference_audio",
    "REFERENCE_AUDIO_MIN_SECONDS",
    "REFERENCE_AUDIO_MAX_SECONDS",
    "resolve_reference_audio_path",
    "SILENT_AUDIO_ERROR",
    "STREAM_SILENCE_PRE_BUFFER_MAX_BYTES",
    "wav_peak_amplitude",
    "is_silent_audio",
    "wav_is_silent",
]

