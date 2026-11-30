import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Settings  # noqa: E402
from app.events.index import EventIndex  # noqa: E402
from app.llm import LlmClient, LlmUnavailable  # noqa: E402
from app.traces import TraceClient  # noqa: E402


def run(coro):
    return asyncio.run(coro)


class FakeLlm:
    """Scripted stand-in for LlmClient: returns canned completions/streams, records prompts."""

    def __init__(self, completions=(), stream_tokens=(), name="fake-llm", stream_error=None):
        self.enabled = True
        self.name = name
        self._completions = list(completions)
        self._stream_tokens = list(stream_tokens)
        self._stream_error = stream_error
        self.calls: list[list[dict]] = []

    async def complete(self, messages, *, json_mode=False, max_tokens=400):
        self.calls.append(messages)
        if not self._completions:
            raise AssertionError("FakeLlm.complete called with no scripted completions left")
        result = self._completions.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    async def stream(self, messages, *, max_tokens=600):
        self.calls.append(messages)
        if self._stream_error:
            for token in self._stream_tokens:
                yield token
            raise self._stream_error
        for token in self._stream_tokens:
            yield token


@pytest.fixture
def disabled_llm() -> LlmClient:
    return LlmClient(Settings(llm_base_url=""))


@pytest.fixture
def index(tmp_path) -> EventIndex:
    idx = EventIndex(tmp_path / "events.db")
    yield idx
    idx.close()


@pytest.fixture
def traces() -> TraceClient:
    # Nothing listens here; summarize() degrades to None on connection error.
    return TraceClient("http://127.0.0.1:1", timeout_s=0.2)


__all__ = ["run", "FakeLlm", "LlmUnavailable"]
