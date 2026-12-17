"""Chat retries must not send the conversation to a provider chat cannot select.

Runs the real graph, orchestrator and selector. Only the LLM call is faked.
"""

from itertools import combinations
from typing import Any, Iterator, Optional
from unittest.mock import Mock

import pytest

from scrappy.graph.agent import create_agent_runner
from scrappy.graph.nodes.error import TIER_ESCALATION
from scrappy.graph.run_context import AgentRunContext
from scrappy.graph.state import AgentState
from scrappy.graph.tools import ToolAdapter
from scrappy.infrastructure.exceptions import FailureKind, NetworkError, RateLimitError
from scrappy.orchestrator.model_selection import (
    MODEL_PRIORITIES,
    ModelSelectionService,
    ModelSelectionType,
    SelectionExhaustedError,
)
from scrappy.orchestrator.provider_catalog import build_default_catalog
from scrappy.orchestrator.types import StreamChunk
from tests.orchestrator.test_core_model_fallback import make_orchestrator

GEMINI = "gemini/gemini-2.5-flash"


def _provider(model: str) -> str:
    return model.split("/", 1)[0]


class ScriptedLLM:
    """Gemini answers. Others fail twice in the given way, then are rate limited."""

    def __init__(self, failure: str) -> None:
        self.failure = failure
        self.calls: list[str] = []
        self.requests: list[list[dict]] = []

    def stream_completion_direct(
        self, model: str, messages: list[dict], **kwargs: Any
    ) -> Iterator[StreamChunk]:
        self.calls.append(model)
        self.requests.append(messages)
        provider = _provider(model)
        if provider == "gemini":
            yield StreamChunk(content="gemini answer", model=model, provider=provider)
        elif self.failure == "rate-limited" or len(self.calls) > 2:
            raise RateLimitError("limited", provider_name=provider, retry_after=60)
        elif self.failure == "dropped":
            yield StreamChunk(content="partial", model=model, provider=provider)
            raise NetworkError("dropped", provider_name=provider)
        else:
            yield StreamChunk(
                content="", model=model, provider=provider, finish_reason="length"
            )


def _run(
    llm: ScriptedLLM,
    tmp_path: Any,
    providers: set[str],
    tier: str = "chat",
    priorities: Optional[dict[ModelSelectionType, list[str]]] = None,
) -> dict[str, Any]:
    configured = {
        m for m in build_default_catalog().model_ids() if _provider(m) in providers
    }
    orchestrator = make_orchestrator(
        llm_service=llm,
        model_selector=ModelSelectionService(
            configured_models=configured, model_priorities=priorities
        ),
        delegation_manager=Mock(),
    )
    graph, _ = create_agent_runner(
        orchestrator,
        ToolAdapter.create_default(),
        run_mypy_check=False,
        enable_hitl=False,
    )
    state = AgentState.create_initial("private question", str(tmp_path)).model_copy(
        update={"current_tier": tier}
    )
    return graph.invoke(
        state,
        {
            "configurable": {"thread_id": "t", "run_context": AgentRunContext()},
            "recursion_limit": 60,
        },
    )


FAILURES = ["dropped", "empty", "rate-limited"]


@pytest.mark.parametrize("other", ["gemini", "cerebras"])
@pytest.mark.parametrize("failure", FAILURES)
def test_chat_retries_stay_with_groq(failure: str, other: str, tmp_path: Any) -> None:
    llm = ScriptedLLM(failure)

    result = _run(llm, tmp_path, {"groq", other})

    assert {_provider(m) for m in llm.calls} == {"groq"}
    assert result["current_tier"] == "chat"
    assert "rate limited" in result["last_error"]


@pytest.mark.parametrize("failure", FAILURES)
def test_chat_uses_gemini_when_chat_lists_it(failure: str, tmp_path: Any) -> None:
    """Adding Gemini to the chat list is what allows it, at the chat tier."""
    llm = ScriptedLLM(failure)
    priorities = {
        **MODEL_PRIORITIES,
        ModelSelectionType.CHAT: [*MODEL_PRIORITIES[ModelSelectionType.CHAT], GEMINI],
    }

    result = _run(llm, tmp_path, {"groq", "gemini"}, priorities=priorities)

    assert llm.calls[-1] == GEMINI
    assert result["current_tier"] == "chat"
    assert result["messages"][-1]["content"] == "gemini answer"


def test_partial_text_is_not_carried_into_the_retry(tmp_path: Any) -> None:
    llm = ScriptedLLM("dropped")

    _run(llm, tmp_path, {"groq", "gemini"})

    assert len(llm.requests) > 2
    assert not any(
        m.get("role") == "assistant" for request in llm.requests for m in request
    )


def test_agent_tier_can_still_fall_back_to_gemini(tmp_path: Any) -> None:
    llm = ScriptedLLM("rate-limited")

    _run(llm, tmp_path, {"groq", "gemini"}, tier="instruct")

    assert llm.calls[-1] == GEMINI


def test_gemini_answers_chat_first_when_it_is_the_only_provider(tmp_path: Any) -> None:
    """Chosen before anything is sent, not reached through failed attempts."""
    llm = ScriptedLLM("empty")

    result = _run(llm, tmp_path, {"gemini"})

    assert llm.calls == [GEMINI]
    assert result["current_tier"] == "chat"
    assert result["error_count"] == 0
    assert "[Error Recovery]" not in str(llm.requests)


@pytest.mark.parametrize("other", ["cerebras", "sambanova"])
def test_a_second_key_that_cannot_serve_chat_does_not_authorize_gemini(
    other: str, tmp_path: Any
) -> None:
    llm = ScriptedLLM("empty")

    result = _run(llm, tmp_path, {"gemini", other})

    assert llm.calls == []
    assert result["last_error"]


def test_no_chat_model_error_names_setup(tmp_path: Any) -> None:
    result = _run(ScriptedLLM("empty"), tmp_path, {"gemini", "sambanova"})

    assert "No chat model is available" in result["last_error"]
    assert "/setup" in result["last_error"]


def test_chat_returns_to_chat_models_when_a_groq_key_is_added() -> None:
    selector = ModelSelectionService(configured_models={GEMINI})
    assert selector.get_models_for_type(ModelSelectionType.CHAT) == [GEMINI]

    groq = {m for m in build_default_catalog().model_ids() if _provider(m) == "groq"}
    selector.update_configured({GEMINI} | groq)

    chat = selector.get_models_for_type(ModelSelectionType.CHAT)
    assert chat and {_provider(m) for m in chat} == {"groq"}


@pytest.mark.parametrize("other", ["groq", "sambanova"])
def test_unhealthy_second_provider_still_blocks_gemini(other: str) -> None:
    """The exception counts configured keys, not providers that are healthy now."""
    configured = {
        m
        for m in build_default_catalog().model_ids()
        if _provider(m) in {"gemini", other}
    }
    selector = ModelSelectionService(configured_models=configured)
    other_model = next(m for m in sorted(configured) if _provider(m) == other)
    selector.mark_unhealthy(other_model, FailureKind.AUTH)
    assert not any(
        selector.is_available(m) for m in configured if _provider(m) == other
    )

    with pytest.raises((ValueError, SelectionExhaustedError)):
        selector.select(ModelSelectionType.CHAT)


@pytest.mark.parametrize("other", ["groq", "sambanova"])
def test_fast_start_does_not_reach_gemini_with_two_keys(
    other: str, tmp_path: Any
) -> None:
    llm = ScriptedLLM("empty")

    result = _run(llm, tmp_path, {"gemini", other}, tier="fast")

    assert {_provider(m) for m in llm.calls} == {other}
    assert result["current_tier"] == "chat"


def test_fast_start_reaches_gemini_when_it_is_the_only_provider(tmp_path: Any) -> None:
    """Fast has no Gemini model, so this recipient comes from the step to chat."""
    llm = ScriptedLLM("empty")

    result = _run(llm, tmp_path, {"gemini"}, tier="fast")

    assert llm.calls == [GEMINI]
    assert result["current_tier"] == "chat"


def test_escalation_adds_a_provider_only_for_sole_gemini() -> None:
    """Compares what the selector returns, for every set of configured providers."""
    models = build_default_catalog().model_ids()
    names = sorted({_provider(m) for m in models})
    added = set()
    for size in range(1, len(names) + 1):
        for keys in combinations(names, size):
            selector = ModelSelectionService(
                configured_models={m for m in models if _provider(m) in keys}
            )
            for source, target in TIER_ESCALATION.items():
                before, after = (
                    {
                        _provider(m)
                        for m in selector.get_models_for_type(ModelSelectionType(tier))
                    }
                    for tier in (source, target)
                )
                if after - before:
                    added.add((keys, source, target))

    assert added == {(("gemini",), "fast", "chat")}
