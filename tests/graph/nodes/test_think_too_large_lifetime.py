"""How long the think node keeps the models that found a request too large."""

from scrappy.graph.nodes.mock_think_delegator import MockThinkDelegator
from scrappy.graph.nodes.think import think_node
from scrappy.graph.protocols import ThinkResult
from scrappy.graph.state import AgentState

B120, B20 = "groq/openai/gpt-oss-120b", "groq/openai/gpt-oss-20b"


def exhausted(*too_large):
    return ThinkResult(
        error="No chat models are currently available.",
        recovery_action="fallback",
        error_category="rate_limit",
        too_large_models=too_large,
    )


def test_too_large_models_build_up_until_a_think_step_succeeds(tmp_path):
    delegator = MockThinkDelegator([
        exhausted(B120),
        exhausted(B20, B120),
        ThinkResult(content="the answer", model_display="groq: gpt-oss-20b"),
        ThinkResult(content="again", model_display="groq: gpt-oss-120b"),
    ])
    state = AgentState.create_initial("hi", str(tmp_path))

    state = think_node(state, delegator)
    assert state.too_large_models == (B120,)
    state = think_node(state, delegator)
    assert state.too_large_models == (B120, B20)
    state = think_node(state, delegator)
    assert state.too_large_models == ()
    think_node(state, delegator)

    assert delegator.too_large_models_calls == [
        frozenset(), frozenset({B120}), frozenset({B120, B20}), frozenset(),
    ]
