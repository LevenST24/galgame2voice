"""
Helper functions for GPT-SoVITS API client:
  - Health & TCP engine reachability probes
  - Audio option validation & prompt reference reloading
  - Synthesis response validation, speed tracking, and streaming chunk pipelines
"""

import asyncio
import logging
import time
from typing import Any, AsyncGenerator

import httpx

from galgame2voice.services.audio_identity import VoicePreparation, bind_audio_options
from galgame2voice.services.dynamic_batcher import get_speed_tracker
from galgame2voice.services.engine_supervisor import get_managed_launch_for_url, mark_engine_launch_ready
from galgame2voice.services.gpt_sovits_errors import (
    NON_AUDIO_RESPONSE_ERROR,
    _StreamAudioGate,
    _is_wav_payload,
    _tts_status_error,
    describe_sovits_api_error,
    missing_character_voice_message,
)
from galgame2voice.services.gpt_sovits_payload import (
    ENDPOINT_CONTROL,
    ENDPOINT_SET_REFER_AUDIO,
    ENDPOINT_TTS,
    PARAM_REFER_AUDIO_PATH,
    PARAM_STREAMING_MODE,
    _resolve_cleaned_tts_text,
)
from galgame2voice.utils.japanese_phonetics import normalize_japanese_for_tts
from galgame2voice.services.voice_resources import VoiceResourceGuard
from galgame2voice.utils.audio_spec import (
    PCM_32KHZ_16BIT_MONO_BYTE_RATE,
    SILENT_AUDIO_ERROR,
    extract_wav_duration,
    wav_is_silent,
)

logger = logging.getLogger("galgame2voice.services.gpt_sovits_client")


async def probe_engine_health(
    client_obj: Any,
    health_timeout: httpx.Timeout,
    health_connection_errors: tuple[type[Exception], ...],
    get_managed_launch_fn: Any = get_managed_launch_for_url,
) -> dict[str, Any]:
    """Probe GPT-SoVITS reachability via GET /control (with GET / fallback)."""
    base_url = client_obj.base_url
    before_launch = get_managed_launch_fn(base_url)
    generation = client_obj._endpoint_generation
    revision = client_obj._model_state_revision
    try:
        server = client_obj.server if (client_obj.server is not None and hasattr(client_obj.server, "handle_request")) else None
        client = None if server is not None else client_obj._get_http_client()

        async def probe(path: str) -> httpx.Response:
            async def once() -> httpx.Response:
                if server is not None:
                    return await server.handle_request("GET", path)
                assert client is not None
                return await client.get(f"{base_url}{path}", timeout=health_timeout)

            try:
                return await once()
            except health_connection_errors:
                try:
                    return await once()
                except health_connection_errors:
                    client_obj._observe_connection_loss(generation, revision)
                    raise

        try:
            resp = await probe(ENDPOINT_CONTROL)
        except health_connection_errors:
            raise
        except httpx.ReadTimeout:
            return {
                "connected": False,
                "status": "busy",
                "url": base_url,
                "error": "ReadTimeout: engine accepted the connection but is busy",
            }
        except Exception:
            resp = await probe("/")

        if resp.status_code in (200, 400):
            mark_engine_launch_ready(before_launch, base_url)
            return {
                "connected": True,
                "status": "running",
                "url": base_url,
                "http_status": resp.status_code,
                "current_gpt_weights": client_obj.current_gpt_weights if generation == client_obj._endpoint_generation else None,
                "current_sovits_weights": client_obj.current_sovits_weights if generation == client_obj._endpoint_generation else None,
            }
        return {
            "connected": False,
            "status": "unreachable",
            "url": base_url,
            "http_status": resp.status_code,
            "error": f"Unexpected status code: {resp.status_code}",
            "current_gpt_weights": client_obj.current_gpt_weights if generation == client_obj._endpoint_generation else None,
            "current_sovits_weights": client_obj.current_sovits_weights if generation == client_obj._endpoint_generation else None,
        }
    except Exception as exc:
        return {
            "connected": False,
            "status": "unreachable",
            "url": base_url,
            "error": f"{type(exc).__name__}: {exc}",
        }


async def probe_tcp_engine_alive(
    client_obj: Any,
    connect_timeout: float,
    get_managed_launch_fn: Any = get_managed_launch_for_url,
) -> None:
    """Detect a player-run engine going away via two consecutive failed TCP connects."""
    if client_obj.server is not None or client_obj.lock.locked():
        return
    if not (client_obj.current_gpt_weights or client_obj.current_sovits_weights):
        return
    base_url = client_obj.base_url
    if get_managed_launch_fn(base_url) is not None:
        return
    generation = client_obj._endpoint_generation
    revision = client_obj._model_state_revision
    url = httpx.URL(base_url)
    port = url.port or (443 if url.scheme == "https" else 80)
    for _ in range(2):
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(url.host, port, happy_eyeballs_delay=0.25),
                connect_timeout,
            )
        except (OSError, asyncio.TimeoutError):
            continue
        writer.close()
        return
    client_obj._observe_connection_loss(generation, revision)


async def validate_audio_options_locked(
    client_obj: Any,
    opts: dict[str, Any],
    ref_audio_path: str | None = None,
    resource_guard_cls: Any = VoiceResourceGuard,
) -> None:
    """Validate audio identity, switch voice profile if needed, and reload changed prompt refer."""
    identity = opts["_audio_identity"]
    preparation = opts.get("_voice_preparation")
    if isinstance(preparation, VoicePreparation):
        await asyncio.to_thread(identity.validate_sources, opts, client_obj)
        if not await asyncio.to_thread(identity.models_match, client_obj):
            await asyncio.to_thread(resource_guard_cls(engine_url=client_obj.base_url).check)
            if identity.engine_url and identity.engine_url != client_obj.base_url.rstrip("/"):
                raise ValueError("语音引擎地址已改变，请重新选择音色后重试。")
            target = {
                "id": opts.get("voice_profile_id"),
                "name": preparation.name,
                "gpt_weights_path": opts["gpt_weights_path"],
                "sovits_weights_path": opts["sovits_weights_path"],
                "ref_audio_path": opts.get("ref_audio_path") or opts.get("refer_audio_path", ""),
                "prompt_text": opts.get("prompt_text", ""),
                "prompt_lang": opts.get("prompt_lang", "ja"),
                "text_lang": opts.get("text_lang", "ja"),
            }
            if not await client_obj._switch_voice_profile_locked(target):
                missing = await asyncio.to_thread(missing_character_voice_message, target)
                raise ValueError(
                    missing
                    or client_obj.last_switch_error
                    or "语音引擎还没准备好，现在只有文字、没有声音。可在「运行状态」查看引擎。"
                )
    await asyncio.to_thread(identity.validate, opts, client_obj)
    if identity.engine_url and identity.engine_url != client_obj.base_url.rstrip("/"):
        raise ValueError("语音引擎地址已改变，请重新选择音色后重试。")
    prompt_source = client_obj._prompt_refer_source
    if prompt_source is not None and identity.reference.path == prompt_source.path and identity.reference != prompt_source:
        reload_path = ref_audio_path or client_obj.current_refer_audio
        if reload_path:
            resp = await client_obj._request_model_state(
                ENDPOINT_SET_REFER_AUDIO,
                {PARAM_REFER_AUDIO_PATH: reload_path},
                client_obj._endpoint_generation,
            )
            if resp.status_code != 200:
                raise ValueError(describe_sovits_api_error(resp.text) or "参考音频重新加载失败，请重新选择音色后重试。")
            client_obj._record_prompt_refer(identity.reference)


def record_synthesis_speed(
    cleaned_text: str,
    elapsed_s: float,
    audio_dur_s: float,
    *,
    stream: bool = False,
) -> None:
    """Record synthesis throughput in the global speed tracker without failing synthesis."""
    try:
        get_speed_tracker().record(
            char_count=len(cleaned_text),
            elapsed_s=elapsed_s,
            audio_dur_s=audio_dur_s,
        )
    except Exception as exc:
        label = "Stream speed tracker" if stream else "Speed tracker"
        logger.debug("%s record error: %s", label, exc)


def validate_synthesized_response(
    client_obj: Any,
    resp: httpx.Response,
    payload: dict[str, Any],
    opts: dict[str, Any],
    cleaned_text: str,
    elapsed_s: float,
    generation: int,
) -> bytes:
    """Validate non-streaming /tts response bytes, update prompt refer, and record speed."""
    if resp.status_code != 200:
        raise _tts_status_error(resp.status_code, resp.text[:300], payload)
    if not resp.content:
        raise RuntimeError("TTS synthesis returned empty audio payload")
    if not _is_wav_payload(resp.content):
        raise RuntimeError(NON_AUDIO_RESPONSE_ERROR)
    if generation == client_obj._endpoint_generation:
        client_obj._record_prompt_refer(opts["_audio_identity"].reference)
    if wav_is_silent(resp.content):
        raise RuntimeError(SILENT_AUDIO_ERROR)

    dur_est = extract_wav_duration(resp.content)
    record_synthesis_speed(cleaned_text, elapsed_s, dur_est, stream=False)
    return resp.content


async def synthesize_with_retries(
    client_obj: Any,
    text: str,
    options: dict[str, Any] | None = None,
    retries: int = 1,
    normalize_fn: Any = normalize_japanese_for_tts,
) -> bytes:
    """Execute non-streaming /tts synthesis under the inference lock with transient retries."""
    opts = await bind_audio_options(dict(options or {}), client_obj)
    async with client_obj.lock:
        cleaned_text = _resolve_cleaned_tts_text(text, opts, normalize_fn)
        if not cleaned_text:
            raise ValueError("Text is empty after cleaning stage directions")

        opts[PARAM_STREAMING_MODE] = False
        payload = client_obj._build_tts_payload(cleaned_text, opts)

        attempt = 0
        while True:
            attempt += 1
            try:
                await client_obj._validate_audio_options(opts, payload.get("ref_audio_path"))
                generation = client_obj._endpoint_generation
                t_synth_start = time.perf_counter()
                req_client = (
                    None
                    if (client_obj.server is not None and hasattr(client_obj.server, "handle_request"))
                    else client_obj._get_http_client()
                )
                client_obj._inc_inflight(req_client)
                try:
                    resp = await client_obj._request("POST", ENDPOINT_TTS, json_data=payload, client=req_client)
                finally:
                    client_obj._dec_inflight(req_client)
                elapsed_s = time.perf_counter() - t_synth_start
                return validate_synthesized_response(
                    client_obj, resp, payload, opts, cleaned_text, elapsed_s, generation
                )
            except Exception as exc:
                if attempt <= retries and client_obj._is_transient(exc):
                    logger.warning(
                        "TTS transient failure (attempt %d/%d, %d chars): %s — retrying",
                        attempt,
                        attempt + retries,
                        len(cleaned_text),
                        exc,
                    )
                    await asyncio.sleep(0.8 * attempt)
                    continue
                raise


async def stream_mock_server_chunks(
    client_obj: Any,
    payload: dict[str, Any],
    chunk_size: int,
    options: dict[str, Any] | None = None,
) -> AsyncGenerator[bytes, None]:
    """Stream synthesis from in-process mock server (used in test suite stubs)."""
    async with client_obj.lock:
        if options is not None:
            await client_obj._validate_audio_options(options, payload.get("ref_audio_path"))
        generation = client_obj._endpoint_generation
        resp = await client_obj._request("POST", ENDPOINT_TTS, json_data=payload)
        if resp.status_code != 200:
            raise _tts_status_error(resp.status_code, resp.text, payload)
        if options is not None and generation == client_obj._endpoint_generation:
            client_obj._record_prompt_refer(options["_audio_identity"].reference)
        audio_bytes = resp.content
        if wav_is_silent(audio_bytes):
            raise RuntimeError(SILENT_AUDIO_ERROR)
        for i in range(0, len(audio_bytes), chunk_size):
            yield audio_bytes[i:i + chunk_size]


async def produce_stream_tts_chunks(
    client_obj: Any,
    client: Any,
    url: str,
    payload: dict[str, Any],
    queue: asyncio.Queue,
    sentinel: object,
    profiler: Any | None,
    chunk_size: int,
    tts_timeout: httpx.Timeout,
    options: dict[str, Any] | None = None,
) -> None:
    """Pump streamed bytes from upstream GPT-SoVITS into queue with concurrency & inflight tracking."""
    try:
        async with client_obj.lock:
            if options is not None:
                await client_obj._validate_audio_options(options, payload.get("ref_audio_path"))
            base_url = url.removesuffix(ENDPOINT_TTS)
            before_launch = get_managed_launch_for_url(base_url)
            generation = client_obj._endpoint_generation
            revision = client_obj._model_state_revision
            client_obj._inc_inflight(client)
            try:
                async with client.stream("POST", url, json=payload, timeout=tts_timeout) as resp:
                    if resp.status_code in (200, 400):
                        mark_engine_launch_ready(before_launch, base_url)
                    if resp.status_code != 200:
                        err_bytes = await resp.aread()
                        raise _tts_status_error(resp.status_code, err_bytes.decode("utf-8", errors="ignore")[:300], payload)
                    if options is not None and generation == client_obj._endpoint_generation:
                        client_obj._record_prompt_refer(options["_audio_identity"].reference)
                    first_upstream_chunk = True
                    async for chunk in resp.aiter_bytes(chunk_size=chunk_size):
                        if chunk:
                            if first_upstream_chunk:
                                if profiler and hasattr(profiler, "record_upstream_first_byte"):
                                    profiler.record_upstream_first_byte()
                                first_upstream_chunk = False
                            await queue.put(chunk)
            except (httpx.NetworkError, httpx.ConnectTimeout, httpx.RemoteProtocolError):
                client_obj._observe_connection_loss(generation, revision)
                raise
            finally:
                client_obj._dec_inflight(client)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        await queue.put(exc)
    await queue.put(sentinel)


async def consume_stream_tts_queue(
    queue: asyncio.Queue,
    sentinel: object,
    profiler: Any | None,
    cleaned_text: str,
    t_stream_start: float,
    pre_buffer_max_bytes: int,
) -> AsyncGenerator[bytes, None]:
    """Consume queued upstream audio chunks through the silence gate and yield to caller."""
    gate = _StreamAudioGate(pre_buffer_max_bytes)
    total_bytes_streamed = 0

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
    record_synthesis_speed(
        cleaned_text,
        elapsed_s,
        total_bytes_streamed / PCM_32KHZ_16BIT_MONO_BYTE_RATE,
        stream=True,
    )
