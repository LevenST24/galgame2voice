"""The scripted model, under the name that tests in open pull requests still import."""

from tests.companion_support import ScriptedModel


class MockStreamingLLMAdapter(ScriptedModel):
    def __init__(self, stream_chunks):
        super().__init__("".join(stream_chunks))
