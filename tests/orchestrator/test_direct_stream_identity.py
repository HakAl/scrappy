"""Direct streams keep the requested route as identity, through real conversion.

Only litellm.completion is faked. It returns litellm's own chunk type, with the
model name litellm reports for Groq: the "groq/" prefix is stripped.
"""

from unittest.mock import Mock

import litellm
import pytest
from litellm.types.utils import Delta, ModelResponseStream, StreamingChoices, Usage

from scrappy.graph.nodes.think import think_node
from scrappy.graph.nodes.think_delegator import LiteLLMThinkDelegator
from scrappy.graph.state import AgentState
from scrappy.orchestrator.litellm_service import LiteLLMService
from scrappy.orchestrator.model_selection import ModelSelectionService, ModelSelectionType
from tests.helpers import MockApiKeyService
from tests.orchestrator.test_core_model_fallback import make_orchestrator

GROQ_120B = "groq/openai/gpt-oss-120b"
GROQ_20B = "groq/openai/gpt-oss-20b"
TOOL_CALL = {
    "index": 0, "id": "call-1", "type": "function",
    "function": {"name": "read_file", "arguments": "{}"},
}


def chunk(reported_model, finish=None, usage=None, **delta):
    result = ModelResponseStream(
        model=reported_model,
        choices=[StreamingChoices(finish_reason=finish, delta=Delta(**delta))],
    )
    if usage is not None:
        result.usage = usage
    return result


def make_service():
    service = LiteLLMService(
        router=Mock(),
        output=Mock(),
        api_key_service=MockApiKeyService(keys={
            "GROQ_API_KEY": "k", "CEREBRAS_API_KEY": "k", "SAMBANOVA_API_KEY": "k",
        }),
    )
    assert service.configure()
    return service


def full_reply(reported_model):
    return [
        chunk(reported_model, role="assistant", reasoning_content="thinking"),
        chunk(reported_model, content="Hi"),
        chunk(reported_model, tool_calls=[TOOL_CALL]),
        chunk(reported_model, finish="tool_calls",
              usage=Usage(prompt_tokens=13107, completion_tokens=5, total_tokens=13112)),
    ]


@pytest.mark.parametrize("model", [GROQ_120B, GROQ_20B])
def test_groq_openai_models_resolve_context_for_the_status_line(monkeypatch, model):
    """13107 of 131072 tokens is 10 percent; a wrong label leaves it unset."""
    monkeypatch.setattr(
        litellm, "completion", lambda **kw: iter(full_reply(model.removeprefix("groq/")))
    )
    orchestrator = make_orchestrator(
        llm_service=make_service(),
        model_selector=ModelSelectionService(configured_models={model}),
        delegation_manager=Mock(),
    )
    state = AgentState.create_initial("hi", "/tmp").model_copy(
        update={"current_tier": "chat"}
    )

    result = think_node(state, LiteLLMThinkDelegator(orchestrator))

    assert result.last_model_display == f"groq: {model.removeprefix('groq/')}"
    assert result.last_context_percent == 10


@pytest.mark.parametrize("model, reported", [
    (GROQ_120B, "openai/gpt-oss-120b"),
    ("cerebras/gpt-oss-120b", "cerebras/gpt-oss-120b"),
    ("sambanova/Meta-Llama-3.3-70B-Instruct", "sambanova/Meta-Llama-3.3-70B-Instruct"),
])
def test_direct_stream_sets_identity_and_keeps_payload(monkeypatch, model, reported):
    monkeypatch.setattr(litellm, "completion", lambda **kw: iter(full_reply(reported)))

    chunks = list(make_service().stream_completion_direct(
        model, [{"role": "user", "content": "hi"}]
    ))

    assert {(c.model, c.provider) for c in chunks} == {(model, model.split("/", 1)[0])}
    assert [c.content for c in chunks] == ["", "Hi", "", ""]
    assert [f.name for c in chunks for f in c.tool_call_fragments] == ["read_file"]
    assert [c.finish_reason for c in chunks] == [None, None, None, "tool_calls"]
    assert (chunks[-1].input_tokens, chunks[-1].output_tokens) == (13107, 5)


def test_failure_after_reasoning_only_chunk_still_fails_over(monkeypatch):
    """Reasoning is not visible output, so the second model may still answer."""
    calls = []

    def completion(**kwargs):
        calls.append(kwargs["model"])
        if kwargs["model"] == GROQ_120B:
            yield chunk("openai/gpt-oss-120b", role="assistant", reasoning_content="thinking")
            raise litellm.RateLimitError("limited", llm_provider="groq", model=GROQ_120B)
        yield chunk("openai/gpt-oss-20b", content="answer")

    monkeypatch.setattr(litellm, "completion", completion)
    orchestrator = make_orchestrator(
        llm_service=make_service(),
        model_selector=ModelSelectionService(configured_models={GROQ_120B, GROQ_20B}),
        delegation_manager=Mock(),
    )

    text = "".join(c.content for c in orchestrator.stream_completion_with_fallback(
        messages=[{"role": "user", "content": "hi"}],
        selection_type=ModelSelectionType.CHAT,
    ))

    assert text == "answer"
    assert calls == [GROQ_120B, GROQ_20B]
