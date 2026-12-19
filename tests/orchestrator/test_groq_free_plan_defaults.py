"""
Groq defaults follow the published free-plan baseline (scrappy-js70).

console.groq.com/docs/rate-limits (read 2026-12-19) lists the free plan
for openai/gpt-oss-120b and openai/gpt-oss-20b at 10 RPM / 100 RPD /
8K TPM / 200K TPD. These tests drive the real consumers (router model
list, /models display, provider reason text) and fail if any of them
falls back to the old 30 RPM / 1,000 RPD figures. Only the API key
service and the IO sink are doubled; no provider is called.
"""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

from scrappy.cli.display import CLIDisplay
from scrappy.orchestrator.config import OrchestratorConfig, ProviderInfo
from scrappy.orchestrator.litellm_config import build_model_list

from tests.helpers import MockApiKeyService


GROQ_MODELS = {"groq/openai/gpt-oss-120b", "groq/openai/gpt-oss-20b"}


class _RecordingIO:
    """IO double that keeps every echoed line."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def echo(self, text: str = "") -> None:
        self.lines.append(text)

    def secho(self, text: str = "", **kwargs) -> None:
        self.lines.append(text)

    @property
    def theme(self):
        return SimpleNamespace(warning="yellow", primary="cyan")


class TestGroqRouterPacing:
    def test_every_groq_router_entry_is_paced_at_free_plan_rpm(self):
        model_list = build_model_list(
            MockApiKeyService(keys={"GROQ_API_KEY": "key-groq"})
        )

        routed = {
            (e["model_name"], e["litellm_params"]["model"]): (e["rpm"], e["tpm"])
            for e in model_list
        }
        assert routed == {
            ("fast", "groq/openai/gpt-oss-20b"): (10, 8000),
            ("chat", "groq/openai/gpt-oss-120b"): (10, 8000),
            ("chat", "groq/openai/gpt-oss-20b"): (10, 8000),
            ("instruct", "groq/openai/gpt-oss-120b"): (10, 8000),
        }

    def test_groq_pacing_unchanged_when_other_providers_configured(self):
        model_list = build_model_list(
            MockApiKeyService(
                keys={
                    "GROQ_API_KEY": "key-groq",
                    "CEREBRAS_API_KEY": "key-cerebras",
                    "GEMINI_API_KEY": "key-gemini",
                    "SAMBANOVA_API_KEY": "key-sambanova",
                }
            )
        )

        groq = [e for e in model_list if e["litellm_params"]["model"] in GROQ_MODELS]
        assert len(groq) == 4
        assert {(e["rpm"], e["tpm"]) for e in groq} == {(10, 8000)}


class TestGroqQuotaDisplay:
    def test_models_listing_shows_free_plan_daily_limit(self):
        io = _RecordingIO()
        display = CLIDisplay(
            MagicMock(),
            datetime.now(),
            io,
            api_key_service=MockApiKeyService(keys={"GROQ_API_KEY": "key-groq"}),
        )

        display.list_models()

        groq_lines = [
            line for line in io.lines if any(m in line for m in GROQ_MODELS)
        ]
        assert {m for m in GROQ_MODELS if any(m in line for line in groq_lines)} == GROQ_MODELS
        for line in groq_lines:
            assert "100 RPD" in line
            assert "1,000 RPD" not in line

    def test_provider_reason_uses_plan_labeled_quota(self):
        reason = OrchestratorConfig().get_provider_reason("groq")

        assert reason.startswith("free plan 100 RPD per model; account limits vary")
        assert "1,000" not in reason

    def test_explicit_provider_info_override_is_preserved(self):
        config = OrchestratorConfig(
            provider_info={
                "groq": ProviderInfo(quota="paid plan 1,000 RPD", description="mine")
            }
        )

        assert config.get_provider_reason("groq") == "paid plan 1,000 RPD - mine"
