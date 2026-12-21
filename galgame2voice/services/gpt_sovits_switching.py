"""
GPT-SoVITS model weight loading and 3-step atomic voice switching.

GptSovitsModelSwitchMixin is mixed into GptSovitsClient (gpt_sovits_client), which
owns the HTTP transport (``_request``), the inference mutex and the model-state
attributes declared below. Kept separate so the client module stays focused on
transport, health and synthesis.
"""

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import httpx

from galgame2voice.services.audio_identity import SourceFile
from galgame2voice.services.gpt_sovits_errors import describe_engine_file_error
from galgame2voice.services.gpt_sovits_payload import (
    ENDPOINT_SET_GPT_WEIGHTS, ENDPOINT_SET_REFER_AUDIO, ENDPOINT_SET_SOVITS_WEIGHTS, PARAM_REFER_AUDIO_PATH,
    PARAM_WEIGHTS_PATH,
)
from galgame2voice.services.tts_options import VoiceProfileWeightSpec, _extract_weight_spec
from galgame2voice.utils.audio_spec import resolve_reference_audio_path

# Log under the client's logger name so existing log filters keep matching.
logger = logging.getLogger("galgame2voice.services.gpt_sovits_client")

# Loading weights onto the GPU can take tens of seconds; connect still fails fast.
SWITCH_TIMEOUT = httpx.Timeout(connect=5.0, read=120.0, write=15.0, pool=15.0)


class GptSovitsModelSwitchMixin:
    """Weight endpoints, reference audio and transactional voice switching with rollback.

    Every attribute below is initialised by GptSovitsClient.__init__.
    """

    lock: asyncio.Lock
    active_profile: Any | None
    is_switching: bool
    current_gpt_weights: str | None
    current_sovits_weights: str | None
    current_refer_audio: str | None
    current_refer_text: str | None
    current_refer_language: str | None
    last_switch_error: str | None
    _loaded_gpt_source: SourceFile | None
    _loaded_sovits_source: SourceFile | None
    _loaded_refer_source: SourceFile | None
    _prompt_refer_source: SourceFile | None
    _model_state_uncertain: bool
    _endpoint_generation: int
    _model_state_revision: int

    if TYPE_CHECKING:
        async def _request(
            self, method: str, path: str, json_data: dict[str, Any] | None = None,
            params: dict[str, Any] | None = None, timeout: httpx.Timeout | None = None,
            client: httpx.AsyncClient | None = None,
        ) -> httpx.Response: ...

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

    async def _set_weights(
        self,
        endpoint: str,
        weights_path: str,
        *,
        label: str,
        weight_attr: str,
        source_attr: str,
    ) -> bool:
        async with self.lock:
            generation = self._endpoint_generation
            source = await asyncio.to_thread(SourceFile.capture, weights_path)
            was_uncertain = self._model_state_uncertain
            self._model_state_uncertain = True
            try:
                resp = await self._request_model_state(
                    endpoint, {PARAM_WEIGHTS_PATH: weights_path}, generation, SWITCH_TIMEOUT
                )
            except (Exception, asyncio.CancelledError):
                self._model_state_uncertain = True
                self.active_profile = None
                raise
            if resp.status_code == 200:
                setattr(self, weight_attr, weights_path)
                setattr(self, source_attr, source)
                self._model_state_uncertain = was_uncertain
                return True
            logger.error("Failed to set %s weights (%s): HTTP %d %s", label, weights_path, resp.status_code, resp.text)
            self._model_state_uncertain = True
            return False

    async def set_gpt_weights(self, weights_path: str) -> bool:
        """Sets GPT weights path. Loading onto GPU may take tens of seconds."""
        return await self._set_weights(
            ENDPOINT_SET_GPT_WEIGHTS, weights_path,
            label="GPT", weight_attr="current_gpt_weights", source_attr="_loaded_gpt_source",
        )

    async def set_sovits_weights(self, weights_path: str) -> bool:
        """Sets SoVITS weights path. Loading onto GPU may take tens of seconds."""
        return await self._set_weights(
            ENDPOINT_SET_SOVITS_WEIGHTS, weights_path,
            label="SoVITS", weight_attr="current_sovits_weights", source_attr="_loaded_sovits_source",
        )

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

        prev_uncertain = self._model_state_uncertain
        engine_mutated = False
        try:
            gpt_source = await asyncio.to_thread(SourceFile.capture, spec.gpt_weights_path)
            sovits_source = await asyncio.to_thread(SourceFile.capture, spec.sovits_weights_path)
            # Step 1: GPT weights (skip if identical weights already loaded and not force)
            needs_gpt_update = (force or not self.current_gpt_weights or self.current_gpt_weights != spec.gpt_weights_path
                                or self._loaded_gpt_source is not None and self._loaded_gpt_source != gpt_source)
            if needs_gpt_update:
                self._model_state_uncertain = True
                engine_mutated = True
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
                self._model_state_uncertain = True
                engine_mutated = True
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
                self._model_state_uncertain = True
                engine_mutated = True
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
            if engine_mutated or prev_uncertain:
                self._model_state_uncertain = True
                self.active_profile = None
            raise
        except Exception as exc:
            if isinstance(exc, httpx.ConnectError):
                # The engine is simply not running; a traceback would only hide other log lines.
                logger.warning("Voice profile switch to '%s' skipped: the engine is not reachable (%s)", spec.name, exc)
            else:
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
