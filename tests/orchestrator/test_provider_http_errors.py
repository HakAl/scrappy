"""Provider HTTP errors, through LiteLLM's real conversion, to what Scrappy does.

A loopback server plays the provider, so LiteLLM builds its own exceptions from
real responses. The same status and code is sent with more than one error.type,
because LiteLLM picks its exception from that field.
"""

import hashlib
import itertools
import json
import socket
import sys
import threading
from dataclasses import dataclass, field
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import Mock

import httpx
import litellm
import pytest

from scrappy.graph.agent import create_agent_runner
from scrappy.graph.run_context import AgentRunContext
from scrappy.graph.state import AgentState
from scrappy.graph.tools import ToolAdapter
from scrappy.infrastructure.exceptions import FailureKind, ProviderError, RequestTooLargeError
from scrappy.infrastructure.exceptions.suggestions import REQUEST_TOO_LARGE_SUGGESTION
from scrappy.orchestrator import litellm_service
from scrappy.orchestrator.failure_policy import FailureRecord
from scrappy.orchestrator.litellm_service import LiteLLMService
from scrappy.orchestrator.model_selection import (
    ModelAvailabilityTracker,
    ModelSelectionService,
    ModelSelectionType,
    SelectionExhaustedError,
)
from scrappy.orchestrator.provider_error_classification import (
    LiteLLMErrorRule,
    classify_litellm_error,
    extract_provider_response,
)
from tests.helpers import MockApiKeyService
from tests.orchestrator.test_core_model_fallback import make_orchestrator

GROQ_120B = "groq/openai/gpt-oss-120b"
GROQ_20B = "groq/openai/gpt-oss-20b"
CEREBRAS = "cerebras/gpt-oss-120b"
GEMINI = "gemini/gemini-2.5-flash"
TYPES = ["invalid_request_error", "tokens"]
TOO_LARGE = "Request too large for model. Limit 8000, requested 10446."
B120, B20 = "openai/gpt-oss-120b", "openai/gpt-oss-20b"
ANSWER = (
    'data: {"id":"1","object":"chat.completion.chunk","created":1,"model":"m",'
    '"choices":[{"index":0,"delta":{"role":"assistant","content":"the answer"},'
    '"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
)
TOOL_CALL = (
    'data: {"id":"2","object":"chat.completion.chunk","created":1,"model":"m",'
    '"choices":[{"index":0,"delta":{"role":"assistant","content":null,"tool_calls":'
    '[{"index":0,"id":"call_1","type":"function","function":{"name":"read_file",'
    '"arguments":"{\\"path\\": \\"note.txt\\"}"}}]},"finish_reason":"tool_calls"}]}'
    '\n\ndata: [DONE]\n\n'
)


@dataclass
class Provider:
    """The replies to send, per model or by default, and the models that were called."""

    status: int = 500
    body: str = ""
    models: list[str] = field(default_factory=list)
    replies: dict[str, tuple[int, str] | list[tuple[int, str]]] = field(default_factory=dict)

    def fails_with(self, status, message, code=None, kind="invalid_request_error"):
        self.status, self.body = error_reply(status, message, code, kind)


def handler_for(provider):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            sent = self.rfile.read(int(self.headers["content-length"]))
            model = json.loads(sent).get("model", "gemini")
            provider.models.append(model)
            reply = provider.replies.get(model, (provider.status, provider.body))
            if isinstance(reply, list):
                status, text = reply.pop(0) if len(reply) > 1 else reply[0]
            else:
                status, text = reply
            body = text.encode()
            self.send_response(status)
            self.send_header(
                "content-type",
                "text/event-stream" if status == 200 else "application/json",
            )
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler


def error_reply(status, message, code=None, kind="invalid_request_error"):
    return status, json.dumps(
        {"error": {"message": message, "type": kind, "code": code}}
    )


# tiktoken names its cache file for cl100k_base by the SHA-1 of this URL and
# rejects content that does not match this SHA-256 (tiktoken_ext.openai_public).
CL100K_URL = "https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken"
CL100K_SHA256 = "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7"


@pytest.fixture(scope="session")
def tokenizer_cache(tmp_path_factory):
    """A private tiktoken cache holding the cl100k_base file LiteLLM ships.

    LiteLLM counts tokens with this file. If its cache misses, tiktoken
    downloads the file, which the network guard rejects. The copy is checked
    against tiktoken's hash, so the tests use the real tokenizer data, never
    download it, and never write to the installed package.
    """
    name = hashlib.sha1(CL100K_URL.encode()).hexdigest()
    bundled = Path(litellm.__file__).parent / "litellm_core_utils" / "tokenizers" / name
    assert bundled.is_file(), "LiteLLM no longer ships cl100k_base"
    # On Windows the installed copy has CRLF line endings, so tiktoken would
    # reject it by hash. Only CRLF is converted; any other difference fails.
    data = bundled.read_bytes().replace(b"\r\n", b"\n")
    assert hashlib.sha256(data).hexdigest() == CL100K_SHA256, (
        "LiteLLM's cl100k_base file does not match tiktoken's hash"
    )
    cache = tmp_path_factory.mktemp("tiktoken")
    (cache / name).write_bytes(data)
    return cache


@pytest.fixture
def provider(monkeypatch, tokenizer_cache):
    real_connect = socket.socket.connect

    def loopback_only(sock, address):
        local_socket = sock.family == getattr(socket, "AF_UNIX", None)
        if local_socket:
            target = "local"
        elif address[0] in ("127.0.0.1", "::1"):
            target = "loopback"
        else:
            target = "rejected"
        family = getattr(sock.family, "name", "other")
        sys.stderr.write(f"guard connect family={family} target={target}\n")
        if target == "rejected":
            raise AssertionError(f"test tried to reach {address}")
        return real_connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", loopback_only)
    # LiteLLM sets TIKTOKEN_CACHE_DIR itself when it first loads its encoding,
    # from CUSTOM_TIKTOKEN_CACHE_DIR when that is set, so both point at the copy.
    monkeypatch.setenv("CUSTOM_TIKTOKEN_CACHE_DIR", str(tokenizer_cache))
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tokenizer_cache))
    fake = Provider()
    server = HTTPServer(("127.0.0.1", 0), handler_for(fake))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(
        litellm, "completion",
        partial(
            litellm.completion,
            api_base=f"http://127.0.0.1:{server.server_port}", max_retries=0,
        ),
    )
    monkeypatch.setattr(litellm_service, "PROVIDER_THROTTLE_DELAYS", {})
    monkeypatch.setattr(litellm_service, "DEFAULT_THROTTLE_DELAY", 0)
    yield fake
    server.shutdown()
    server.server_close()
    thread.join()


def make_service():
    service = LiteLLMService(
        router=Mock(),
        output=Mock(),
        api_key_service=MockApiKeyService(keys={
            "GROQ_API_KEY": "k", "CEREBRAS_API_KEY": "k", "GEMINI_API_KEY": "k",
        }),
    )
    assert service.configure()
    return service


def failure(model):
    with pytest.raises(ProviderError) as caught:
        list(make_service().stream_completion_direct(
            model, [{"role": "user", "content": "hi"}]
        ))
    error = caught.value
    raw = getattr(error, "original_error", None) or error.__cause__
    if raw is not None:
        sys.stderr.write(f"raw chain: {chain_summary(raw)}\n")
    return error


def chain_summary(error):
    """Name each exception in a chain by class, errno and raising function only.

    No messages, arguments or paths are printed, so the summary is safe in
    public CI logs and still tells a refused connection from a guard rejection
    or a failure inside LiteLLM before any request.
    """
    parts, seen = [], set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        part = f"{type(error).__module__}.{type(error).__qualname__}"
        if isinstance(error, OSError) and error.errno is not None:
            part += f" errno={error.errno}"
        frame = error.__traceback__
        while frame is not None and frame.tb_next is not None:
            frame = frame.tb_next
        if frame is not None:
            code = frame.tb_frame.f_code
            part += f" in {frame.tb_frame.f_globals.get('__name__')}.{code.co_name}"
        parts.append(part)
        error = error.__cause__ or error.__context__
    return " <- ".join(parts)


@pytest.mark.parametrize("kind", TYPES)
@pytest.mark.parametrize("model", [GROQ_120B, CEREBRAS, GEMINI])
@pytest.mark.parametrize("status, code, message, expected", [
    (400, "model_decommissioned", "It has been decommissioned.", FailureKind.DEPRECATED),
    (404, "model_not_found", "It does not exist.", FailureKind.DEPRECATED),
    (400, "unsupported_value", "Tool schema rejected for this model.", FailureKind.UNKNOWN),
    (401, "invalid_api_key", "Invalid API Key", FailureKind.AUTH),
    (413, "rate_limit_exceeded", TOO_LARGE, FailureKind.REQUEST_TOO_LARGE),
    (413, None, "Request Entity Too Large", FailureKind.REQUEST_TOO_LARGE),
    (429, "rate_limit_exceeded", "Slow down.", FailureKind.RATE_LIMIT),
    (429, "insufficient_quota", "Slow down.", FailureKind.PAYMENT_REQUIRED),
    (500, None, "Internal error", FailureKind.SERVER_ERROR),
    (503, None, "Come back later", FailureKind.SERVER_ERROR),
])
def test_status_and_code_decide_the_failure(
    provider, model, status, code, message, expected, kind
):
    provider.fails_with(status, message, code, kind)

    assert failure(model).failure_kind is expected


@pytest.mark.parametrize("status, message, expected", [
    (404, "models/x is not found for API version v1beta", FailureKind.DEPRECATED),
    (400, "API key not valid. Please pass a valid API key.", FailureKind.AUTH),
    (429, "You exceeded your current quota, check your plan and billing details.",
     FailureKind.RATE_LIMIT),
])
def test_google_error_shape(provider, status, message, expected):
    """Google sends a numeric code and a status name instead of a code string."""
    provider.status = status
    provider.body = json.dumps(
        {"error": {"code": status, "message": message, "status": "SOME_STATUS"}}
    )

    assert failure(GEMINI).failure_kind is expected


@pytest.mark.parametrize("body", ["<html>too large</html>", "[]", '{"error": "big"}'])
def test_status_is_enough_when_the_body_has_no_error_object(provider, body):
    provider.status, provider.body = 413, body

    assert failure(GROQ_120B).failure_kind is FailureKind.REQUEST_TOO_LARGE


def test_response_from_an_earlier_request_is_not_used(provider):
    """Escalation retries inside an except block, which chains the two errors."""
    provider.fails_with(401, "Invalid API Key", "invalid_api_key")
    with pytest.raises(litellm.APIConnectionError) as caught:
        try:
            litellm.completion(
                model=GROQ_120B, api_key="k", messages=[{"role": "user", "content": "hi"}]
            )
        except Exception:
            raise litellm.APIConnectionError("dropped", llm_provider="groq", model=GROQ_120B)

    assert classify_litellm_error(caught.value) is LiteLLMErrorRule.CONNECTION


class FakeError(Exception):
    def __init__(self, status=None, body="", code="invalid_api_key"):
        super().__init__("boom")
        if status is not None:
            text = body or json.dumps({"error": {"message": "m", "code": code}})
            self.response = httpx.Response(status, text=text)


def chained(error, *, cause=None, context=None, suppress=False):
    error.__context__ = context
    if cause is not None:
        error.__cause__ = cause
    error.__suppress_context__ = suppress or cause is not None
    return error


def test_explicit_cause_is_read_before_context():
    error = chained(FakeError(), cause=FakeError(413), context=FakeError(401))

    assert extract_provider_response(error).status == 413


def litellm_error(status=None, *, original=None):
    """A FakeError marked the way LiteLLM marks its own exceptions."""
    error = FakeError(status)
    error.llm_provider = "groq"
    if original is not None:
        error.original_exception = original
    return error


def test_deepest_response_wins_over_a_rewritten_outer_status():
    """LiteLLM maps a provider 413 to its own 429 while handling it."""
    error = chained(litellm_error(429), context=FakeError(413))

    assert extract_provider_response(error).status == 413


def test_litellm_wrapper_reached_by_cause_is_the_same_request():
    inner = chained(litellm_error(), cause=FakeError(503))
    error = chained(litellm_error(), cause=inner)

    assert extract_provider_response(error).status == 503


def test_litellm_error_kept_as_original_exception_is_the_same_request():
    """A mid-stream fallback chains the error it wraps as context."""
    inner = chained(litellm_error(), cause=FakeError(500))
    error = chained(litellm_error(original=inner), context=inner)

    assert extract_provider_response(error).status == 500


def test_other_litellm_error_reached_by_context_is_not_read():
    earlier = litellm_error(401)
    error = chained(litellm_error(original=litellm_error()), context=earlier)

    assert extract_provider_response(error) is None


def test_usable_response_is_not_replaced_by_an_incidental_context():
    """A current 413 raised while handling an older 401 keeps its own status."""
    error = chained(FakeError(413), context=FakeError(401))

    assert extract_provider_response(error).status == 413


def test_network_guard_does_not_need_unix_sockets(provider, monkeypatch):
    """Windows has no socket.AF_UNIX; the guard must still allow loopback only."""
    monkeypatch.delattr(socket, "AF_UNIX", raising=False)
    provider.fails_with(413, "Request too large for model.")

    assert failure(GROQ_120B).failure_kind is FailureKind.REQUEST_TOO_LARGE
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        with pytest.raises(AssertionError, match="tried to reach"):
            sock.connect(("192.0.2.1", 80))


def test_suppressed_context_is_not_read():
    error = chained(FakeError(), context=FakeError(401), suppress=True)

    assert extract_provider_response(error) is None


def test_cyclic_chain_ends():
    first, second = FakeError(), FakeError()
    chained(first, context=second)
    chained(second, context=first)

    assert extract_provider_response(first) is None


@pytest.mark.parametrize("response", [
    httpx.Response(413), httpx.Response(413, text="  "), httpx.Response(200, text="{}"),
])
def test_response_without_a_failure_body_falls_back_to_text(response):
    error = FakeError()
    error.response = response

    assert extract_provider_response(error) is None
    assert classify_litellm_error(error) is LiteLLMErrorRule.UNKNOWN


@pytest.mark.parametrize("code", ["model_not_found", "model_decommissioned"])
@pytest.mark.parametrize("status, expected", [
    (401, LiteLLMErrorRule.AUTH),
    (402, LiteLLMErrorRule.PAYMENT),
    (413, LiteLLMErrorRule.REQUEST_TOO_LARGE),
    (429, LiteLLMErrorRule.RATE_LIMIT),
    (500, LiteLLMErrorRule.SERVER_ERROR),
    (503, LiteLLMErrorRule.SERVICE_UNAVAILABLE),
])
def test_specific_status_wins_over_a_retired_model_code(status, expected, code):
    assert classify_litellm_error(FakeError(status, code=code)) is expected


@pytest.mark.parametrize("status, expected", [
    (401, LiteLLMErrorRule.AUTH),
    (413, LiteLLMErrorRule.REQUEST_TOO_LARGE),
    (408, LiteLLMErrorRule.PAYMENT),
    (429, LiteLLMErrorRule.PAYMENT),
    (500, LiteLLMErrorRule.SERVER_ERROR),
])
def test_quota_code_means_billing_unless_the_status_rules_it_out(status, expected):
    error = FakeError(status, code="insufficient_quota")

    assert classify_litellm_error(error) is expected


def run_chat(tmp_path, models=(GROQ_120B, GROQ_20B), tier="chat", selector=None):
    selector = selector or ModelSelectionService(configured_models=set(models))
    orchestrator = make_orchestrator(
        llm_service=make_service(), model_selector=selector, delegation_manager=Mock(),
    )
    graph, _ = create_agent_runner(
        orchestrator, ToolAdapter.create_default(),
        run_mypy_check=False, enable_hitl=False,
    )
    state = AgentState.create_initial("hi", str(tmp_path)).model_copy(
        update={"current_tier": tier}
    )
    result = graph.invoke(state, {
        "configurable": {"thread_id": "t", "run_context": AgentRunContext()},
        "recursion_limit": 60,
    })
    return result, selector


@pytest.mark.parametrize("kind", TYPES)
@pytest.mark.parametrize("status, code, message, calls", [
    (400, "model_decommissioned", "It has been decommissioned.", [B120, B20]),
    (401, "invalid_api_key", "Invalid API Key", [B120]),
    (413, "rate_limit_exceeded", TOO_LARGE, [B120, B20]),
])
def test_chat_turn_calls_each_model_at_most_once(
    provider, tmp_path, status, code, message, calls, kind
):
    """Gemini has a key too, but chat may not send the conversation there."""
    provider.fails_with(status, message, code, kind)

    run_chat(tmp_path, models=(GROQ_120B, GROQ_20B, GEMINI))

    assert provider.models == calls


@pytest.mark.parametrize("kind", TYPES)
def test_rejected_request_does_not_retire_the_model(provider, tmp_path, kind):
    provider.fails_with(400, "Tool schema rejected for this model.", "unsupported_value", kind)

    _, selector = run_chat(tmp_path)

    assert selector.is_available(GROQ_120B)
    assert set(provider.models) == {B120}


@pytest.mark.parametrize("kind", TYPES)
def test_too_large_everywhere_says_so_and_the_next_turn_works(provider, tmp_path, kind):
    provider.fails_with(413, TOO_LARGE, "rate_limit_exceeded", kind)

    result, selector = run_chat(tmp_path)

    assert result["last_error"] == "Request is too large for groq"
    assert "Waiting will not help" in result["error_suggestion"]

    provider.models.clear()
    provider.replies = {B120: (200, ANSWER)}
    result, _ = run_chat(tmp_path, selector=selector)

    assert provider.models == [B120]
    assert result["messages"][-1]["content"] == "the answer"


def test_second_model_answers_what_the_first_found_too_large(provider, tmp_path):
    provider.replies = {
        B120: error_reply(413, TOO_LARGE, "rate_limit_exceeded"),
        B20: (200, ANSWER),
    }

    result, selector = run_chat(tmp_path)
    run_chat(tmp_path, selector=selector)

    assert result["messages"][-1]["content"] == "the answer"
    assert provider.models == [B120, B20, B120, B20]


def test_too_large_for_groq_is_still_offered_to_gemini_in_the_agent_tier(
    provider, tmp_path
):
    provider.fails_with(413, TOO_LARGE, "rate_limit_exceeded")

    run_chat(tmp_path, models=(GROQ_120B, GEMINI), tier="instruct")

    assert provider.models == [B120, "gemini"]


SECRET = "PRIVATE-MARKER"
LEAKY_413 = error_reply(
    413, f"Too large: {SECRET} \x1b[31m\x07\r\n" + SECRET * 500, "rate_limit_exceeded"
)
OTHERS = {
    "limited": (error_reply(429, "Slow down.", "rate_limit_exceeded"), "rate_limit"),
    "bad-key": (error_reply(401, "Invalid API Key", "invalid_api_key"), "auth"),
    "retired": (error_reply(404, "It does not exist.", "model_not_found"), "deprecated"),
    "decommissioned": (
        error_reply(400, "It has been decommissioned.", "model_decommissioned"), "deprecated"
    ),
}


def test_provider_text_for_a_too_large_request_is_not_shown(provider, tmp_path):
    provider.status, provider.body = LEAKY_413

    result, _ = run_chat(tmp_path)

    assert result["last_error"] == "Request is too large for groq"
    assert SECRET not in repr(result)


@pytest.mark.parametrize("too_large_first", [True, False])
@pytest.mark.parametrize("other", list(OTHERS))
def test_mixed_failures_report_the_other_cause_without_provider_text(
    provider, tmp_path, other, too_large_first
):
    reply, kind = OTHERS[other]
    first, second = (LEAKY_413, reply) if too_large_first else (reply, LEAKY_413)
    provider.replies = {B120: first, B20: second}

    result, _ = run_chat(tmp_path)

    assert result["last_error"] == "No chat models are currently available."
    assert f"groq: {kind}" in result["error_suggestion"]
    assert ("Wait" in result["error_suggestion"]) is (other == "limited")
    assert SECRET not in repr(result)
    assert len(provider.models) <= 4
    if other == "bad-key" and not too_large_first:
        assert provider.models == [B120]


PLAIN_413 = error_reply(413, TOO_LARGE, "rate_limit_exceeded")
LIMITED = error_reply(429, "Slow down.", "rate_limit_exceeded")
GONE = error_reply(404, "It does not exist.", "model_not_found")
DECOMMISSIONED = error_reply(400, "It has been decommissioned.", "model_decommissioned")
MIXED = {
    "413,429": (PLAIN_413, LIMITED),
    "429,413": (LIMITED, PLAIN_413),
    "413,404": (PLAIN_413, GONE),
    "404,413": (GONE, PLAIN_413),
    "413,400dec": (PLAIN_413, DECOMMISSIONED),
    "400dec,413": (DECOMMISSIONED, PLAIN_413),
}


@pytest.mark.parametrize("case", list(MIXED))
def test_failed_chat_turn_does_not_resend_to_a_model_that_found_it_too_large(
    provider, tmp_path, case
):
    first, second = MIXED[case]
    provider.replies = {B120: first, B20: second}

    run_chat(tmp_path)

    assert provider.models == [B120, B20]


@pytest.mark.parametrize("case", list(MIXED))
def test_failed_mixed_chat_turn_never_spills_to_gemini(provider, tmp_path, case):
    first, second = MIXED[case]
    provider.replies = {B120: first, B20: second}

    run_chat(tmp_path, models=(GROQ_120B, GROQ_20B, GEMINI))

    assert "gemini" not in provider.models


def test_next_turn_may_use_the_model_that_found_the_last_turn_too_large(
    provider, tmp_path
):
    provider.replies = {B120: PLAIN_413, B20: LIMITED}
    _, selector = run_chat(tmp_path)
    provider.models.clear()
    provider.replies = {B120: (200, ANSWER)}

    result, _ = run_chat(tmp_path, selector=selector)

    assert provider.models[0] == B120
    assert result["messages"][-1]["content"] == "the answer"


def chain_then_tool_then_answer(provider, tmp_path):
    """One turn: a failed mixed chain, a tool step, then the excluded model answers.

    Every tracker read advances the clock 61s, so the 60s rate-limit cooldown has
    expired by the next think step, while the model that found the request too
    large stays excluded until a think step succeeds.
    """
    (tmp_path / "note.txt").write_text("hello")
    clock = (1_000_000.0 + 61.0 * n for n in itertools.count()).__next__
    provider.replies = {
        B120: [PLAIN_413, (200, ANSWER)],
        B20: [LIMITED, (200, TOOL_CALL), LIMITED],
    }
    return ModelSelectionService(
        configured_models={GROQ_120B, GROQ_20B},
        availability_tracker=ModelAvailabilityTracker(now=clock),
    )


def assert_excluded_until_success_then_offered_again(provider, result):
    calls = provider.models
    tool_results = [
        m for m in result["messages"]
        if m.get("role") == "tool" and m.get("tool_call_id") == "call_1"
    ]
    assert calls[:2] == [B120, B20]
    assert calls[2:3] == [B20]
    assert len(tool_results) == 1 and "hello" in tool_results[0]["content"]
    assert calls[-1] == B120
    assert result["messages"][-1]["content"] == "the answer"


def test_model_found_too_large_is_offered_again_after_a_successful_think_step(
    provider, tmp_path
):
    selector = chain_then_tool_then_answer(provider, tmp_path)

    result, _ = run_chat(tmp_path, selector=selector)

    assert_excluded_until_success_then_offered_again(provider, result)


def test_hitl_enabled_graph_runs_the_failed_chain_tool_and_answer_without_interrupt(
    provider, tmp_path
):
    selector = chain_then_tool_then_answer(provider, tmp_path)
    orchestrator = make_orchestrator(
        llm_service=make_service(), model_selector=selector, delegation_manager=Mock(),
    )
    graph, _ = create_agent_runner(
        orchestrator, ToolAdapter.create_default(),
        run_mypy_check=False, enable_hitl=True,
    )
    config = {
        "configurable": {"thread_id": "h", "run_context": AgentRunContext()},
        "recursion_limit": 60,
    }
    state = AgentState.create_initial("hi", str(tmp_path)).model_copy(
        update={"current_tier": "chat"}
    )

    result = graph.invoke(state, config)

    assert graph.get_state(config).next == ()
    assert_excluded_until_success_then_offered_again(provider, result)


def stream_chat(selector, **kwargs):
    orchestrator = make_orchestrator(
        llm_service=make_service(), model_selector=selector, delegation_manager=Mock(),
    )
    return list(orchestrator.stream_completion_with_fallback(
        messages=[{"role": "user", "content": "hi"}],
        selection_type=ModelSelectionType.CHAT,
        **kwargs,
    ))


def test_exhaustion_names_the_model_that_found_the_request_too_large(provider):
    selector = ModelSelectionService(configured_models={GROQ_120B, GROQ_20B})
    selector.mark_unhealthy(GROQ_20B, FailureKind.RATE_LIMIT, retry_after=30)

    caught = None
    try:
        stream_chat(selector, too_large_models=frozenset({GROQ_120B}))
    except Exception as error:
        caught = error

    assert provider.models == []
    assert isinstance(caught, SelectionExhaustedError)
    summary = caught.failure_summary
    assert set(summary) == {GROQ_120B, GROQ_20B}
    assert summary[GROQ_120B] == FailureRecord(
        kind=FailureKind.REQUEST_TOO_LARGE,
        provider="groq",
        retry_after=None,
        message="groq/openai/gpt-oss-120b unavailable due to request_too_large",
    )
    assert summary[GROQ_20B].kind == FailureKind.RATE_LIMIT


def assert_too_large_without_sending(provider, error):
    assert provider.models == []
    assert error.message == "Request is too large for groq"
    assert error.suggestion == REQUEST_TOO_LARGE_SUGGESTION
    assert str(error) == (
        "Request is too large for groq\nSuggestion: " + REQUEST_TOO_LARGE_SUGGESTION
    )


def test_request_every_chat_model_found_too_large_is_not_sent_again(provider):
    selector = ModelSelectionService(configured_models={GROQ_120B, GROQ_20B})

    caught = None
    try:
        stream_chat(selector, too_large_models=frozenset({GROQ_120B, GROQ_20B}))
    except Exception as error:
        caught = error

    assert provider.models == []
    assert isinstance(caught, RequestTooLargeError)
    assert_too_large_without_sending(provider, caught)


def test_request_is_not_sent_to_a_named_model_that_found_it_too_large(provider):
    selector = ModelSelectionService(configured_models={GROQ_120B, GROQ_20B})

    with pytest.raises(RequestTooLargeError) as caught:
        stream_chat(selector, model=GROQ_120B, too_large_models=frozenset({GROQ_120B}))

    assert_too_large_without_sending(provider, caught.value)


def test_fallback_after_a_later_rate_limit_skips_the_model_that_found_it_too_large(
    provider, tmp_path
):
    """The 429 model recovers between think steps; the 413 model must stay skipped."""
    clock = (1_000_000.0 + 61.0 * n for n in itertools.count()).__next__
    provider.replies = {B120: [PLAIN_413, (200, ANSWER)], B20: [LIMITED]}
    selector = ModelSelectionService(
        configured_models={GROQ_120B, GROQ_20B},
        availability_tracker=ModelAvailabilityTracker(now=clock),
    )

    result, _ = run_chat(tmp_path, selector=selector)

    calls = provider.models
    assert calls.count(B120) == 1
    assert calls[:2] == [B120, B20]
    assert len(calls) > 2 and set(calls[2:]) == {B20}
    assert "the answer" not in [m.get("content") for m in result["messages"]]
    assert result["last_error"]
