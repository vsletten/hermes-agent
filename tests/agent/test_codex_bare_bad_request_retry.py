"""Codex's nameless ``{"detail": "Bad Request"}`` 400 is a gateway fault: retry, don't abort.

Two fleet cron runs (2026-11-10, gpt-6.1-sol, ~110k/140k input at 99-100% cache hit) died on this
envelope seconds after the same prefix succeeded; replaying both dumped requests without their
redacted reasoning blobs succeeded, and a genuinely bad replay blob gets the distinct
``invalid_encrypted_content`` 400 instead. The verdict must stay narrow: provider, status and the
exact one-key body.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import openai
import pytest

from agent.error_classifier import FailoverReason, classify_api_error
from run_agent import AIAgent

_BARE = {"detail": "Bad Request"}


def _bad_request(body):
    request = httpx.Request("POST", "https://chatgpt.com/backend-api/codex/responses")
    response = httpx.Response(400, json=body, request=request)
    return openai.BadRequestError(f"Error code: 400 - {body}", response=response, body=body)


class TestClassifier:
    def test_codex_bare_bad_request_is_retryable_server_error(self):
        # Sizes from the 22:36 foreman tick: large enough that a generic 400 heuristic could
        # reach for compression, which would not help a gateway fault.
        result = classify_api_error(
            _bad_request(_BARE), provider="openai-codex", model="gpt-6.1-sol",
            approx_tokens=140185, context_length=500000, num_messages=87,
        )
        assert result.reason == FailoverReason.server_error
        assert result.retryable is True
        assert result.should_compress is False

    @pytest.mark.parametrize(("provider", "body", "expected"), [
        ("openai", _BARE, FailoverReason.format_error),
        ("openrouter", _BARE, FailoverReason.format_error),
        ("openai-codex", {"detail": "Bad Request", "param": "input"}, FailoverReason.format_error),
        ("openai-codex", {"detail": "Bad Request: input[3] is malformed"}, FailoverReason.format_error),
        ("openai-codex", {"error": {"message": "The encrypted content gAAA...-g== could not be verified. "
                                               "Reason: Encrypted content could not be decrypted or parsed.",
                                    "type": "invalid_request_error", "param": None,
                                    "code": "invalid_encrypted_content"}},
         FailoverReason.invalid_encrypted_content),
    ], ids=["openai", "openrouter", "extra-key", "descriptive-detail", "bad-replay-blob"])
    def test_verdict_stays_narrow(self, provider, body, expected):
        result = classify_api_error(_bad_request(body), provider=provider, model="gpt-6.1-sol")
        assert result.reason == expected


@pytest.fixture(autouse=True)
def _no_plugin_discovery(monkeypatch):
    monkeypatch.setattr("hermes_cli.plugins.discover_plugins", lambda: None)


def _agent(provider):
    with (
        patch("model_tools.get_tool_definitions", return_value=[{
            "type": "function",
            "function": {"name": "web_search", "description": "x", "parameters": {"type": "object", "properties": {}}},
        }]),
        patch("model_tools.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        agent = AIAgent(api_key="test-key-1234567890", base_url="https://openrouter.ai/api/v1",
                        quiet_mode=True, skip_context_files=True, skip_memory=True)
    agent.client = MagicMock()
    agent.provider = provider
    agent._cached_system_prompt = "You are helpful."
    agent._use_prompt_caching = False
    agent.compression_enabled = False
    agent.save_trajectories = False
    return agent


def _ok_response():
    msg = SimpleNamespace(content="done", tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="stop")], model="m", usage=None)


def _run(agent, side_effect):
    calls = []

    def fake_call(api_kwargs):
        calls.append(1)
        item = side_effect[len(calls) - 1]
        if isinstance(item, Exception):
            raise item
        return item

    with (
        patch.object(agent, "_interruptible_api_call", side_effect=fake_call),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("hello")
    return result, len(calls)


def test_turn_survives_one_bare_bad_request_on_codex():
    result, calls = _run(_agent("openai-codex"), [_bad_request(_BARE), _ok_response()])
    assert calls == 2
    assert result["completed"] is True
    assert result["final_response"] == "done"


def test_same_envelope_elsewhere_still_fails_fast():
    result, calls = _run(_agent("openrouter"), [_bad_request(_BARE), _ok_response()])
    assert calls == 1
    assert result["completed"] is False
