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

import asyncio
import logging
import os
import time
from typing import Any, AsyncGenerator

import httpx

from galgame2voice.services.audio_identity import SourceFile, VoicePreparation, bind_audio_options
from galgame2voice.services.voice_resources import VoiceResourceGuard
from galgame2voice.services.engine_supervisor import get_managed_launch_for_url, mark_engine_launch_ready
from galgame2voice.services.gpt_sovits_errors import (
    ENGINE_CANNOT_READ_LOCAL_FILES_ERROR, MISSING_VOICE_FILE_ERROR, NON_AUDIO_RESPONSE_ERROR, TRANSIENT_TTS_ERRORS,
    _IncrementalWavPeakScanner, _NON_ZERO_BYTE_RE, _StreamAudioGate, _is_wav_payload, _tts_status_error,
    describe_engine_file_error, describe_sovits_api_error, describe_tts_synthesis_error, is_transient_tts_error,
    missing_character_voice_message,
)
from galgame2voice.services.gpt_sovits_payload import (
    ENDPOINT_CONTROL, ENDPOINT_SET_GPT_WEIGHTS, ENDPOINT_SET_REFER_AUDIO, ENDPOINT_SET_SOVITS_WEIGHTS, ENDPOINT_TTS,
    NO_REFERENCE_AUDIO_ERROR, PARAM_REFER_AUDIO_PATH, PARAM_STREAMING_MODE, PARAM_WEIGHTS_PATH,
    _resolve_cleaned_tts_text, build_tts_payload, resolve_payload_ref_audio,
)
from galgame2voice.services.gpt_sovits_switching import SWITCH_TIMEOUT, GptSovitsModelSwitchMixin
# Several names below are only re-exported for callers that import them from this module.
from galgame2voice.utils.audio_spec import (
    PCM_32KHZ_16BIT_MONO_BYTE_RATE, REFERENCE_AUDIO_MAX_SECONDS, REFERENCE_AUDIO_MIN_SECONDS, SILENT_AUDIO_ERROR,
    AudioSpec, AudioSpecCache, _AUDIO_SPEC_CACHE, _safe_resolve_path, async_probe_audio_duration_seconds,
    extract_wav_duration, is_silent_audio, probe_audio_duration_seconds, probe_audio_spec,
    resolve_reference_audio_path, speech_is_cut_off, validate_reference_audio, wav_is_silent, wav_peak_amplitude,
)
from galgame2voice.services.tts_options import (
    TTS_PRESETS, VoiceProfileWeightSpec, _TTS_NUMERIC_RANGES, _TTS_STRING_MAXLEN, _extract_weight_spec,
    resolve_tts_options, validate_user_tts_options,
)
from galgame2voice.utils.error_diagnostics import refused_by_local_service
from galgame2voice.utils.text_splitter import normalize_dialogue_prosody
from galgame2voice.utils.prosody import (
    DYNAMIC_SPEED_MIN, DYNAMIC_SPEED_MAX, DYNAMIC_TEMP_MIN, DYNAMIC_TEMP_MAX,
    clamp_dynamic_speed, clamp_dynamic_temperature,
)
from galgame2voice.services.dynamic_batcher import get_speed_tracker
from galgame2voice.utils.japanese_phonetics import (
    clean_japanese_parentheses, extract_stage_directions_and_emotion, normalize_japanese_for_tts,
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
HEALTH_TIMEOUT = httpx.Timeout(connect=1.0, read=2.5, write=2.5, pool=2.5)
# Failures of the connection itself. They depend on the address, not the path, so a
# health probe that hits one does not try another path on the same address.
HEALTH_CONNECTION_ERRORS = (httpx.NetworkError, httpx.ConnectTimeout, httpx.RemoteProtocolError)
# The player-engine watch only opens a TCP connection; see forget_models_if_engine_stopped.
ENGINE_WATCH_CONNECT_TIMEOUT = 1.0

STREAM_SILENCE_PRE_BUFFER_MAX_BYTES = 131072  # 128 KiB (~2.05s of 32kHz 16-bit mono audio)


class GptSovitsClient(GptSovitsModelSwitchMixin):
    """
    Asynchronous client for the GPT-SoVITS api_v2 service.

    One instance = one persistent httpx connection pool + one inference mutex.
    The whole application should share a single instance (see get_gpt_sovits_client)
    so that synthesis and model switching are globally serialized against the
    single GPU inference engine.

    Mock-server mode (`server=`) is preserved for the test suite.
    Weight loading and 3-step voice switching live in GptSovitsModelSwitchMixin.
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
            min_grace = float(TTS_TIMEOUT.read or 300.0) + 30.0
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
            server = self.server if (self.server is not None and hasattr(self.server, "handle_request")) else None
            client = None if server is not None else self._get_http_client()
            connection_errors = HEALTH_CONNECTION_ERRORS

            async def probe(path: str) -> httpx.Response:
                async def once() -> httpx.Response:
                    if server is not None:
                        return await server.handle_request("GET", path)
                    assert client is not None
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
    # Synthesis Endpoints (/tts)
    # ------------------------------------------------------------------

    @classmethod
    def _resolve_payload_ref_audio(cls, ref_audio: str, *, profile_resolved: bool = False) -> str:
        """Resolves reference audio path to absolute path checking project root fallback."""
        return resolve_payload_ref_audio(ref_audio, profile_resolved=profile_resolved)

    def _build_tts_payload(self, text: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        """Builds standardized GPT-SoVITS official /tts request payload (see gpt_sovits_payload)."""
        return build_tts_payload(
            text, options,
            current_refer_audio=self.current_refer_audio,
            current_refer_text=self.current_refer_text,
            current_refer_language=self.current_refer_language,
            resolve_ref_audio=self._resolve_payload_ref_audio,
        )

    @staticmethod
    def _is_transient(exc: Exception) -> bool:
        """Heuristic: network-level errors are transient; HTTP 4xx are not."""
        return is_transient_tts_error(exc)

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
        Retries once on transient network failures, and once when the speech was cut off.
        An engine that refuses the connection is not running, so that failure is not retried:
        on Windows each refused attempt costs about 2 s, all of it spent before the text shows.
        """
        opts = await bind_audio_options(dict(options or {}), self)
        async with self.lock:
            cleaned_text = _resolve_cleaned_tts_text(text, opts, normalize_japanese_for_tts)
            if not cleaned_text:
                raise ValueError("Text is empty after cleaning stage directions")

            opts[PARAM_STREAMING_MODE] = False
            payload = self._build_tts_payload(cleaned_text, opts)

            attempt = 0
            cut_off_take = None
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

                    # A fixed seed would only repeat the same take.
                    if cut_off_take is None and payload["seed"] < 0 and speech_is_cut_off(
                        resp.content, payload["text"], speed_factor=payload["speed_factor"],
                        trailing_pause=payload["fragment_interval"],
                    ):
                        logger.warning("TTS cut a %d-character line short, synthesizing it again", len(cleaned_text))
                        cut_off_take = resp.content
                        attempt = 0
                        continue

                    dur_est = extract_wav_duration(resp.content)
                    try:
                        get_speed_tracker().record(
                            char_count=len(cleaned_text),
                            elapsed_s=elapsed_s,
                            audio_dur_s=dur_est,
                        )
                    except Exception as exc:
                        logger.debug("Speed tracker record error: %s", exc)

                    return max(resp.content, cut_off_take or b"", key=len)
                except Exception as exc:
                    if attempt <= retries and self._is_transient(exc) and not refused_by_local_service(exc, self.base_url):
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
        cleaned_text = _resolve_cleaned_tts_text(text, options, normalize_japanese_for_tts)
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
        # Holds bytes back until a non-zero sample arrives (incremental O(N) peak scan).
        gate = _StreamAudioGate(STREAM_SILENCE_PRE_BUFFER_MAX_BYTES)
        total_bytes_streamed = 0

        try:
            while True:
                item = await queue.get()
                if item is sentinel:
                    break
                if isinstance(item, BaseException):
                    raise item
                was_open = gate.opened
                data = gate.feed(item)
                if data is None:
                    continue
                if not was_open and profiler and hasattr(profiler, "record_app_first_chunk"):
                    profiler.record_app_first_chunk()
                total_bytes_streamed += len(data)
                yield data

            held = gate.finish()
            if held is not None:
                if profiler and hasattr(profiler, "record_app_first_chunk"):
                    profiler.record_app_first_chunk()
                total_bytes_streamed += len(held)
                yield held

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
    "GptSovitsClient", "missing_character_voice_message", "get_gpt_sovits_client",
    "reload_gpt_sovits_client_base_url", "close_gpt_sovits_client", "clean_japanese_parentheses",
    "extract_stage_directions_and_emotion", "extract_wav_duration", "normalize_japanese_for_tts",
    "normalize_dialogue_prosody", "resolve_tts_options", "TTS_PRESETS", "_TTS_NUMERIC_RANGES", "_TTS_STRING_MAXLEN",
    "validate_user_tts_options", "VoiceProfileWeightSpec", "_extract_weight_spec", "DYNAMIC_SPEED_MIN",
    "DYNAMIC_SPEED_MAX", "DYNAMIC_TEMP_MIN", "DYNAMIC_TEMP_MAX", "clamp_dynamic_speed", "clamp_dynamic_temperature",
    "probe_audio_duration_seconds", "async_probe_audio_duration_seconds", "probe_audio_spec", "AudioSpec",
    "AudioSpecCache", "_AUDIO_SPEC_CACHE", "_GLOBAL_AUDIO_SPEC_CACHE", "validate_reference_audio",
    "REFERENCE_AUDIO_MIN_SECONDS", "REFERENCE_AUDIO_MAX_SECONDS", "resolve_reference_audio_path",
    "SILENT_AUDIO_ERROR", "STREAM_SILENCE_PRE_BUFFER_MAX_BYTES", "wav_peak_amplitude", "is_silent_audio",
    "wav_is_silent", "NON_AUDIO_RESPONSE_ERROR", "MISSING_VOICE_FILE_ERROR", "ENGINE_CANNOT_READ_LOCAL_FILES_ERROR",
    "TRANSIENT_TTS_ERRORS", "NO_REFERENCE_AUDIO_ERROR", "PARAM_STREAMING_MODE", "describe_sovits_api_error",
    "describe_engine_file_error", "describe_tts_synthesis_error", "is_transient_tts_error", "_tts_status_error",
    "_is_wav_payload", "_NON_ZERO_BYTE_RE", "_IncrementalWavPeakScanner", "_StreamAudioGate",
    "_resolve_cleaned_tts_text", "resolve_payload_ref_audio", "build_tts_payload", "_safe_resolve_path",
    "PCM_32KHZ_16BIT_MONO_BYTE_RATE", "SWITCH_TIMEOUT", "GptSovitsModelSwitchMixin", "ENDPOINT_SET_GPT_WEIGHTS",
    "ENDPOINT_SET_SOVITS_WEIGHTS", "ENDPOINT_SET_REFER_AUDIO", "ENDPOINT_CONTROL", "ENDPOINT_TTS",
    "PARAM_WEIGHTS_PATH", "PARAM_REFER_AUDIO_PATH",
]
