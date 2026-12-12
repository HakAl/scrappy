"""When chat selects a Groq model, the Router must not resend the prompt elsewhere.

This covers Router fallback only, not how delegate() picks its first model
(scrappy-dd1l).

Uses the real orchestrator, delegation manager, service and LiteLLM Router.
Only litellm's completion calls are faked.
"""

import asyncio
from typing import Any
from unittest.mock import Mock

import litellm
import pytest
from pydantic import BaseModel

from scrappy.orchestrator.delegation import DelegationManager
from scrappy.orchestrator.litellm_config import create_litellm_router, get_configured_models
from scrappy.orchestrator.litellm_service import LiteLLMService
from scrappy.orchestrator.model_selection import ModelSelectionService, ModelSelectionType
from tests.helpers import MockApiKeyService
from tests.orchestrator.test_core_model_fallback import make_orchestrator

GROQ_120B = "groq/openai/gpt-oss-120b"
GEMINI = "gemini/gemini-2.5-flash"


class Answer(BaseModel):
    text: str


@pytest.fixture
def calls(monkeypatch) -> list[str]:
    """Models that receive a prompt. Groq rejects every prompt as too long."""
    seen: list[str] = []

    def reply(*args: Any, **kwargs: Any) -> litellm.ModelResponse:
        model = kwargs["model"]
        seen.append(model)
        if model.startswith("groq/"):
            raise litellm.ContextWindowExceededError("too long", model=model, llm_provider="groq")
        message = {"role": "assistant", "content": "gemini answer"}
        return litellm.ModelResponse(
            model=model, choices=[{"index": 0, "finish_reason": "stop", "message": message}]
        )

    async def areply(*args: Any, **kwargs: Any) -> litellm.ModelResponse:
        return reply(*args, **kwargs)

    monkeypatch.setattr(litellm, "completion", reply)
    monkeypatch.setattr(litellm, "acompletion", areply)
    return seen


def _orchestrator() -> Any:
    keys = MockApiKeyService({"GROQ_API_KEY": "k", "GEMINI_API_KEY": "k"})
    service = LiteLLMService(
        router=create_litellm_router(), api_key_service=keys, output=Mock()
    )
    assert service.configure()
    augmenter = Mock()
    augmenter.augment.side_effect = lambda prompt, use_context=None: prompt
    return make_orchestrator(
        llm_service=service,
        model_selector=ModelSelectionService(
            configured_models={m.model_id for m in get_configured_models(keys)}
        ),
        delegation_manager=DelegationManager(
            llm_service=service,
            cache=Mock(),
            output=Mock(),
            prompt_augmenter=augmenter,
            batch_scheduler=Mock(),
        ),
    )


def _send(path: str, selection_type: ModelSelectionType) -> None:
    orchestrator = _orchestrator()
    options: dict[str, Any] = {"prompt": "private", "selection_type": selection_type}
    if path == "structured":
        orchestrator.delegate_structured(
            provider_name=selection_type.value, response_model=Answer, **options
        )
        return
    options.update(use_cache=False, use_context=False)
    if path == "sync":
        orchestrator.delegate(**options)
    elif path == "async":
        asyncio.run(orchestrator.delegate_async(provider_name="chat", **options))
    else:
        async def drain() -> None:
            async for _ in orchestrator.stream_delegate(**options):
                pass

        asyncio.run(drain())


@pytest.mark.parametrize("path", ["sync", "async", "stream", "structured"])
def test_chat_prompt_too_long_for_groq_is_not_resent_to_gemini(
    calls: list[str], path: str
) -> None:
    error = ""
    try:
        _send(path, ModelSelectionType.CHAT)
    except Exception as raised:
        error = str(raised)

    assert set(calls) == {GROQ_120B}
    assert "too long" in error


def test_instruct_prompt_too_long_for_groq_still_uses_gemini(calls: list[str]) -> None:
    """Instruct lists Gemini, so the Router may still choose it."""
    _send("sync", ModelSelectionType.INSTRUCT)

    assert calls == [GROQ_120B, GEMINI]


def test_chat_delegate_is_answered_by_groq(monkeypatch) -> None:
    """The Router needs an entry for the model chat selects (scrappy-hc2m)."""
    monkeypatch.setattr(
        litellm,
        "completion",
        lambda **kwargs: litellm.ModelResponse(
            model=kwargs["model"],
            choices=[{
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": kwargs["model"]},
            }],
        ),
    )

    response = _orchestrator().delegate(
        prompt="hi",
        selection_type=ModelSelectionType.CHAT,
        use_cache=False,
        use_context=False,
    )

    assert response.content == GROQ_120B
