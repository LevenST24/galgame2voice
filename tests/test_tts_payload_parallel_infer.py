"""A line decoded one fragment per batch asks the engine for its one-by-one decoder, which is faster for it."""

import pytest

from galgame2voice.services import gpt_sovits_payload as payload_mod


def _payload(text: str, **options):
    return payload_mod.build_tts_payload(
        text, {"ref_audio_path": "ref.wav", "prompt_text": "参考の台詞です。", "prompt_lang": "ja", **options},
        resolve_ref_audio=lambda ref, profile_resolved=False: ref,
    )


def test_single_line_without_split_uses_the_one_by_one_decoder():
    payload = _payload("今日は静かな夜だね。", text_split_method="cut0")

    assert payload["batch_size"] == 1
    assert payload["parallel_infer"] is False


@pytest.mark.parametrize(("batch_size", "parallel"), [(1, False), (2, True), (4, True)])
def test_batched_decoder_only_when_a_batch_holds_several_fragments(batch_size, parallel):
    payload = _payload("今日は静かな夜だね。雨が止むまで、もう少し話そう。", text_split_method="cut5", batch_size=batch_size)

    assert payload["batch_size"] == batch_size
    assert payload["parallel_infer"] is parallel
