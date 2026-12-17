"""Classification rules for LiteLLM provider errors.

The provider's own HTTP status and error code decide when they are available.
LiteLLM rewrites both, so they are read from the original response in the
exception chain. Text rules cover errors that carry no response.

Isolates the ordered predicate table from litellm_service so the
precedence contract is pinned and testable in isolation. Import-light:
this module must not import litellm or any other heavy dependency.
"""

from dataclasses import dataclass
from enum import Enum
import json
from typing import Any, Dict, Optional, Type

from scrappy.infrastructure.exceptions.failure_kinds import FailureKind
from scrappy.infrastructure.exceptions.provider_errors import (
    AuthenticationError,
    NetworkError,
    ProviderError,
    ProviderExecutionError,
    RateLimitError,
    RequestTooLargeError,
    TimeoutError,
)


class LiteLLMErrorRule(Enum):
    """Classification outcomes for raw LiteLLM errors."""

    AUTH = "auth"
    PAYMENT = "payment"
    RATE_LIMIT = "rate_limit"
    REQUEST_TOO_LARGE = "request_too_large"
    CONNECTION = "connection"
    TIMEOUT = "timeout"
    CONTENT_FILTER = "content_filter"
    MODEL_NOT_FOUND = "model_not_found"
    SERVICE_UNAVAILABLE = "service_unavailable"
    BAD_REQUEST = "bad_request"
    SERVER_ERROR = "server_error"
    UNKNOWN = "unknown"


_RETIRED_MODEL_CODES = frozenset({"model_decommissioned", "model_not_found"})


@dataclass(frozen=True)
class ProviderResponse:
    """What the provider itself sent back for a failed request."""

    status: int
    code: str
    message: str


def extract_provider_response(error: BaseException) -> Optional[ProviderResponse]:
    """Return the provider's own error response, or None when it is not kept.

    LiteLLM wraps the provider's reply in its own exceptions and may put a
    stand-in or rewritten response on each of them. Within one request the
    deepest usable response is the one closest to HTTP, so it wins.

    A link stays within the request when it is ``__cause__``, when it is the
    exception's own ``original_exception``, or when a LiteLLM exception's
    ``__context__`` is a non-LiteLLM error: LiteLLM raises its mapped error
    while handling the provider's. Any other ``__context__`` link is
    incidental. It is followed only while nothing usable has been found, and
    never into a LiteLLM exception, which belongs to an earlier request.
    """
    found: Optional[ProviderResponse] = None
    current: Optional[BaseException] = error
    same_request = True
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        if not same_request and (
            found is not None or _is_litellm_error(current)
        ):
            break
        seen.add(id(current))
        found = _read_response(getattr(current, "response", None)) or found
        if current.__cause__ is not None:
            current, same_request = current.__cause__, True
        elif current.__suppress_context__:
            current = None
        else:
            source = current.__context__
            same_request = source is not None and (
                source is getattr(current, "original_exception", None)
                or (_is_litellm_error(current) and not _is_litellm_error(source))
            )
            current = source
    return found


def _is_litellm_error(error: BaseException) -> bool:
    return hasattr(error, "llm_provider")


def _read_response(response: Any) -> Optional[ProviderResponse]:
    """Read a failed HTTP response, or None when it has no usable body."""
    status = getattr(response, "status_code", None)
    if not isinstance(status, int) or status < 400:
        return None
    try:
        text = response.text
    except Exception:  # an unread stream has no body to classify
        return None
    if not isinstance(text, str) or not text.strip():
        return None

    try:
        body = json.loads(text)
    except ValueError:
        return ProviderResponse(status, "", "")
    if isinstance(body, list) and body:
        body = body[0]
    detail = body.get("error") if isinstance(body, dict) else None
    if not isinstance(detail, dict):
        return ProviderResponse(status, "", detail if isinstance(detail, str) else "")
    code = detail.get("code")
    message = detail.get("message")
    return ProviderResponse(
        status,
        code.lower() if isinstance(code, str) else "",
        message if isinstance(message, str) else "",
    )


def classify_litellm_error(error: Exception) -> LiteLLMErrorRule:
    """Classify a raw LiteLLM exception."""
    response = extract_provider_response(error)
    if response is not None:
        return _classify_response(response)
    return _classify_text(str(error), type(error).__name__)


def _classify_response(response: ProviderResponse) -> LiteLLMErrorRule:
    """Classify by provider status and code, using text only where they are vague."""
    status, code, message = response.status, response.code, response.message.lower()

    # A specific status wins over a code that contradicts it: a wrong "retired"
    # would remove a working model for a day.
    if status == 401:
        return LiteLLMErrorRule.AUTH
    if status == 413:
        return LiteLLMErrorRule.REQUEST_TOO_LARGE
    if status == 402 or (status < 500 and code == "insufficient_quota"):
        return LiteLLMErrorRule.PAYMENT
    if status == 429:
        return LiteLLMErrorRule.RATE_LIMIT
    if status == 408:
        return LiteLLMErrorRule.TIMEOUT
    if status == 503:
        return LiteLLMErrorRule.SERVICE_UNAVAILABLE
    if status >= 500:
        return LiteLLMErrorRule.SERVER_ERROR
    if code in _RETIRED_MODEL_CODES:
        return LiteLLMErrorRule.MODEL_NOT_FOUND
    if status in (400, 422):
        # Gemini reports a bad key as 400.
        if "api key not valid" in message:
            return LiteLLMErrorRule.AUTH
        if _is_content_filter(message):
            return LiteLLMErrorRule.CONTENT_FILTER
        return LiteLLMErrorRule.BAD_REQUEST
    if status == 404 and "model" in message:
        return LiteLLMErrorRule.MODEL_NOT_FOUND
    return _classify_text(response.message)


def _is_content_filter(message: str) -> bool:
    return "content" in message and (
        "filter" in message or "blocked" in message or "safety" in message
    )


def _classify_text(text: str, error_type: str = "") -> LiteLLMErrorRule:
    """Classify by message text and exception type name.

    The predicates and their order are a pinned contract: earlier rules
    win over later ones.
    """
    error_msg = text.lower()

    # Authentication errors
    if "auth" in error_type.lower() or "401" in text or "unauthorized" in error_msg:
        return LiteLLMErrorRule.AUTH

    # Payment/account errors
    if (
        "402" in text
        or "payment" in error_msg
        or "billing" in error_msg
        or "insufficient_quota" in error_msg
    ):
        return LiteLLMErrorRule.PAYMENT

    # Rate limiting
    if "rate" in error_type.lower() or "429" in text or "rate limit" in error_msg or "quota" in error_msg:
        return LiteLLMErrorRule.RATE_LIMIT

    # Connection errors
    if "connection" in error_type.lower() or "connection" in error_msg or "unreachable" in error_msg:
        return LiteLLMErrorRule.CONNECTION

    # Timeout errors
    if "timeout" in error_type.lower() or "timeout" in error_msg or "timed out" in error_msg:
        return LiteLLMErrorRule.TIMEOUT

    # Content filtering / safety errors
    if _is_content_filter(error_msg):
        return LiteLLMErrorRule.CONTENT_FILTER

    # Model not found
    if (
        "deprecated" in error_msg
        or ("model" in error_msg and ("not found" in error_msg or "unknown" in error_msg or "invalid" in error_msg))
    ):
        return LiteLLMErrorRule.MODEL_NOT_FOUND

    # Service unavailable
    if "503" in text or "service unavailable" in error_msg or "overloaded" in error_msg:
        return LiteLLMErrorRule.SERVICE_UNAVAILABLE

    # Bad request (400) - often malformed input
    if "400" in text or "bad request" in error_msg:
        return LiteLLMErrorRule.BAD_REQUEST

    # Server errors (500)
    if "500" in text or "internal server error" in error_msg:
        return LiteLLMErrorRule.SERVER_ERROR

    return LiteLLMErrorRule.UNKNOWN


RULE_TO_FAILURE_KIND: Dict[LiteLLMErrorRule, FailureKind] = {
    LiteLLMErrorRule.AUTH: FailureKind.AUTH,
    LiteLLMErrorRule.PAYMENT: FailureKind.PAYMENT_REQUIRED,
    LiteLLMErrorRule.RATE_LIMIT: FailureKind.RATE_LIMIT,
    LiteLLMErrorRule.REQUEST_TOO_LARGE: FailureKind.REQUEST_TOO_LARGE,
    LiteLLMErrorRule.CONNECTION: FailureKind.NETWORK,
    LiteLLMErrorRule.TIMEOUT: FailureKind.TIMEOUT,
    LiteLLMErrorRule.CONTENT_FILTER: FailureKind.CONTENT_REFUSED,
    LiteLLMErrorRule.MODEL_NOT_FOUND: FailureKind.DEPRECATED,
    LiteLLMErrorRule.SERVICE_UNAVAILABLE: FailureKind.SERVER_ERROR,
    LiteLLMErrorRule.BAD_REQUEST: FailureKind.UNKNOWN,
    LiteLLMErrorRule.SERVER_ERROR: FailureKind.SERVER_ERROR,
    LiteLLMErrorRule.UNKNOWN: FailureKind.UNKNOWN,
}

RULE_TO_EXCEPTION: Dict[LiteLLMErrorRule, Type[ProviderError]] = {
    LiteLLMErrorRule.AUTH: AuthenticationError,
    LiteLLMErrorRule.PAYMENT: ProviderExecutionError,
    LiteLLMErrorRule.RATE_LIMIT: RateLimitError,
    LiteLLMErrorRule.REQUEST_TOO_LARGE: RequestTooLargeError,
    LiteLLMErrorRule.CONNECTION: NetworkError,
    LiteLLMErrorRule.TIMEOUT: TimeoutError,
    LiteLLMErrorRule.CONTENT_FILTER: ProviderExecutionError,
    LiteLLMErrorRule.MODEL_NOT_FOUND: ProviderExecutionError,
    LiteLLMErrorRule.SERVICE_UNAVAILABLE: ProviderExecutionError,
    LiteLLMErrorRule.BAD_REQUEST: ProviderExecutionError,
    LiteLLMErrorRule.SERVER_ERROR: ProviderExecutionError,
    LiteLLMErrorRule.UNKNOWN: ProviderExecutionError,
}
