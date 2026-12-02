"""Ollama (native API) and Gemini (OpenAI-compatible, thought signatures) providers, fallback and
per-request model choice - against mock servers (see mock_llm_servers.py)."""
import dataclasses

import pytest

from agent.core import DBTuningAgent
from agent.llm import (FallbackLLM, GeminiProvider, LLMError, OllamaProvider, build_llms, extract_json,
                       flatten_foreign_tool_history)
from tests.conftest import REVENUE_SQL, scripted_responder
from tests.mock_llm_servers import GEMINI_KEY, MockLLMServers


@pytest.fixture(scope="module")
def mocks():
    with MockLLMServers(scripted_responder) as m:
        yield m


@pytest.fixture(scope="module")
def llm_settings(settings, mocks):
    return dataclasses.replace(settings, llm_provider="ollama", llm_fallback_provider="gemini",
                               ollama_base_url=mocks.ollama_url, ollama_model="auto",
                               gemini_api_key=GEMINI_KEY, gemini_base_url=mocks.gemini_url)


@pytest.fixture(scope="module")
def llm_agent(llm_settings):
    a = DBTuningAgent(llm_settings)
    yield a
    a.close()


# ------------------------------------------------------------------ Ollama discovery
def test_ollama_auto_picks_best_tool_model(mocks):
    p = OllamaProvider(mocks.ollama_url, "auto")
    assert p.model == "qwen3:8b" and p.supports_tools and p.version == "0.40.19"


def test_ollama_explicit_model_and_missing_model(mocks):
    assert OllamaProvider(mocks.ollama_url + "/v1", "llama3.2:3b").model == "llama3.2:3b"   # /v1 suffix tolerated
    with pytest.raises(LLMError, match="ollama pull codellama"):
        OllamaProvider(mocks.ollama_url, "codellama")


def test_ollama_unreachable():
    with pytest.raises(LLMError, match="not reachable"):
        OllamaProvider("http://127.0.0.1:9", "auto")


def test_extract_json_ignores_think_blocks():
    assert extract_json('<think>{maybe} {"x": 1</think> here: {"sql": "SELECT 1"}')["sql"] == "SELECT 1"
    assert extract_json('{"a": 1} then {"sql": "SELECT 2"}')["sql"] == "SELECT 2"


# ------------------------------------------------------------------ agent on Ollama
def test_agent_uses_ollama_with_gemini_fallback(llm_agent):
    assert isinstance(llm_agent.llm, FallbackLLM)
    names = {o["name"] for o in llm_agent.status()["llm_options"]}
    assert names == {"auto", "ollama", "gemini"}


def test_ask_via_ollama_end_to_end(llm_agent, mocks):
    mocks.state.ollama_requests.clear()
    r = llm_agent.ask("Which 5 countries generated the most delivered revenue in 2025?", llm_name="ollama")
    assert r["status"] == "ok", r.get("error")
    assert r["sql"] == REVENUE_SQL and r["generation"]["provider_used"] == "ollama"
    assert r["generation"]["attempts"] == 2                      # self-correction through Ollama
    req = mocks.state.ollama_requests[0]
    assert req["options"]["num_ctx"] == 16384 and req["format"] == "json" and req["stream"] is False
    assert r["tuning"]["ai_provider"] == "ollama"
    assert any(x.get("accepted") for x in r["tuning"]["rewrites"])


def test_chat_tool_loop_via_ollama(llm_agent, mocks):
    r = llm_agent.chat([{"role": "user", "content": "Why are customer lookups slow?"}], dba=True, llm_name="ollama")
    assert r["status"] == "ok", r.get("error")
    assert [t["tool"] for t in r["trace"]] == ["explain_sql", "run_sql", "run_sql"]
    assert "BLOCKED" in r["trace"][1]["result_preview"]
    tool_msgs = [m for m in mocks.state.ollama_requests[-1]["messages"] if m["role"] == "tool"]
    assert {m["tool_name"] for m in tool_msgs} == {"explain_sql", "run_sql"}


# ------------------------------------------------------------------ Gemini
def test_chat_tool_loop_via_gemini_preserves_thought_signatures(llm_agent, mocks):
    r = llm_agent.chat([{"role": "user", "content": "Why are customer lookups slow?"}], dba=True, llm_name="gemini")
    assert r["status"] == "ok", r.get("error")
    assert r["providers_used"] == ["gemini"] and len(r["trace"]) == 3
    last = mocks.state.gemini_requests[-1]["messages"]
    signed = [m["tool_calls"][0]["extra_content"]["google"]["thought_signature"]
              for m in last if m["role"] == "assistant" and m.get("tool_calls")]
    assert len(signed) == 2 and all(s.startswith("sig-") for s in signed)


def test_mock_gemini_really_rejects_missing_signature(mocks):
    p = GeminiProvider("gemini-3.8-flash", GEMINI_KEY, mocks.gemini_url)
    tools = [{"name": "run_sql", "description": "x", "parameters": {"type": "object", "properties": {}}}]
    first = p.chat("sys", [{"role": "user", "content": "Why are customer lookups slow?"}], tools)
    assert first.tool_calls
    stripped = {"role": "assistant", "content": "", "tool_calls": first.tool_calls}       # no raw -> no signature
    with pytest.raises(LLMError, match="thought_signature"):
        p.chat("sys", [{"role": "user", "content": "q"}, stripped,
                       {"role": "tool", "tool_call_id": first.tool_calls[0].id, "name": "explain_sql", "content": "{}"}],
               tools)


def test_gemini_bad_key(mocks):
    p = GeminiProvider("gemini-3.8-flash", "wrong", mocks.gemini_url)
    with pytest.raises(LLMError, match="API key not valid"):
        p.chat("sys", [{"role": "user", "content": "hi"}])


def test_gemini_requires_key():
    with pytest.raises(LLMError, match="GEMINI_API_KEY"):
        GeminiProvider("gemini-3.8-flash", "", "https://example.invalid/")


# ------------------------------------------------------------------ fallback
def test_fallback_to_gemini_when_ollama_fails(llm_agent, mocks):
    llm_agent.llm._down_until = 0
    mocks.state.ollama_down = True
    try:
        r = llm_agent.ask("Which 5 countries generated the most delivered revenue in 2025?")   # auto
        assert r["status"] == "ok", r.get("error")
        assert r["generation"]["provider_used"] == "gemini" and r["generation"]["fell_back"] is True
        assert "llama runner" in llm_agent.llm.last_error
    finally:
        mocks.state.ollama_down = False
        llm_agent.llm._down_until = 0


def test_ollama_down_at_startup_runs_on_gemini_then_recovers(llm_settings, mocks):
    s = dataclasses.replace(llm_settings, ollama_base_url="http://127.0.0.1:9")
    llms, errors = build_llms(s)
    assert "ollama" in errors and isinstance(llms["auto"], FallbackLLM)
    r = llms["auto"].chat("Reply OK", [{"role": "user", "content": "ping"}])
    assert r.provider == "gemini"                                    # Ollama off -> Gemini answers
    # the user starts the Ollama app: the next attempt after the cool-down uses Ollama again
    s.ollama_base_url = mocks.ollama_url
    llms["auto"]._down_until = 0
    r = llms["auto"].chat("Reply OK", [{"role": "user", "content": "ping"}])
    assert r.provider == "ollama" and llms["ollama"].describe().startswith("ollama:qwen3:8b")


def test_flatten_foreign_history():
    from agent.llm import ToolCall
    msgs = [{"role": "user", "content": "q"},
            {"role": "assistant", "content": "", "tool_calls": [ToolCall("a1", "run_sql", {"sql": "SELECT 1"})],
             "raw": {"provider": "ollama", "payload": {}}},
            {"role": "tool", "tool_call_id": "a1", "name": "run_sql", "content": "[[1]]"}]
    flat = flatten_foreign_tool_history(msgs, "gemini")
    assert [m["role"] for m in flat] == ["user", "assistant", "user"]
    assert "run_sql" in flat[1]["content"] and "[[1]]" in flat[2]["content"]
    assert flatten_foreign_tool_history(msgs, "ollama") == msgs
