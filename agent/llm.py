"""Provider-neutral LLM layer.

Back-ends
  * ollama        - local models via Ollama's native /api/chat (sets num_ctx per request, auto-picks
                    an installed tool-capable model, JSON mode, thinking models supported)
  * gemini        - Google Gemini via its OpenAI-compatible endpoint, preserving Gemini 3+
                    `thought_signature`s on tool calls (required for multi-step tool use)
  * anthropic     - Claude models via the Anthropic API
  * openai        - OpenAI or any OpenAI-compatible server (vLLM, LM Studio, Groq, ...)
  * transformers  - a local Hugging Face model loaded in-process (no tool use)
  * FallbackLLM   - primary -> secondary automatically (e.g. Ollama, then Gemini if Ollama is down)

Conversation format used by the agent (independent of the provider):
  {"role": "user", "content": str}
  {"role": "assistant", "content": str, "tool_calls": [ToolCall], "raw": {"provider": name, "payload": native}}
  {"role": "tool", "tool_call_id": str, "name": str, "content": str, "is_error": bool}
A provider replays `raw` only if it produced it; otherwise it rebuilds the message from neutral fields.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from .config import Settings

log = logging.getLogger(__name__)


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class LLMResponse:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    raw: Any = None
    usage: dict = field(default_factory=dict)
    provider: str | None = None

    def as_message(self) -> dict:
        return {"role": "assistant", "content": self.text, "tool_calls": self.tool_calls, "raw": self.raw}


class LLMError(RuntimeError):
    pass


_THINK_RE = re.compile(r"<think>.*?</think>", re.S | re.I)


class LLMProvider:
    name = "base"
    supports_tools = True

    def __init__(self, model: str, max_tokens: int = 4096):
        self.model = model
        self.max_tokens = max_tokens

    def chat(self, system: str, messages: list[dict], tools: list[dict] | None = None,
             max_tokens: int | None = None, json_mode: bool = False) -> LLMResponse:  # pragma: no cover
        raise NotImplementedError

    def complete(self, system: str, prompt: str, max_tokens: int | None = None) -> str:
        return self.chat(system, [{"role": "user", "content": prompt}], None, max_tokens).text

    def describe(self) -> str:
        return f"{self.name}:{self.model}"

    def health(self) -> dict:
        return {"provider": self.name, "model": self.model, "ok": True}

    def _own_raw(self, m: dict) -> Any:
        raw = m.get("raw")
        if isinstance(raw, dict) and raw.get("provider") == self.name:
            return raw.get("payload")
        return None


def flatten_foreign_tool_history(messages: list[dict], provider_name: str) -> list[dict]:
    """When a conversation moves to another provider mid-way, tool-call turns produced by the
    previous provider (with its private metadata, e.g. Gemini thought signatures) are rewritten
    as plain text so the new provider accepts them."""
    out: list[dict] = []
    foreign_ids: set[str] = set()
    for m in messages:
        raw = m.get("raw")
        foreign = isinstance(raw, dict) and raw.get("provider") not in (None, provider_name)
        if m["role"] == "assistant" and foreign and m.get("tool_calls"):
            calls = "; ".join(f"{tc.name}({json.dumps(tc.arguments)})" for tc in m["tool_calls"])
            foreign_ids |= {tc.id for tc in m["tool_calls"]}
            out.append({"role": "assistant", "content": ((m.get("content") or "") + f"\n[called tools: {calls}]").strip()})
        elif m["role"] == "tool" and m.get("tool_call_id") in foreign_ids:
            out.append({"role": "user", "content": f"[result of {m.get('name')}]\n{m['content']}"})
        elif m["role"] == "assistant" and foreign:
            out.append({"role": "assistant", "content": m.get("content") or ""})
        else:
            out.append(m)
    # merge consecutive same-role text turns created by the rewrite
    merged: list[dict] = []
    for m in out:
        if merged and m["role"] in ("user", "assistant") and merged[-1]["role"] == m["role"] \
                and not m.get("tool_calls") and not merged[-1].get("tool_calls") and "raw" not in merged[-1]:
            merged[-1] = {**merged[-1], "content": f"{merged[-1]['content']}\n\n{m['content']}"}
        else:
            merged.append(m)
    return merged


# --------------------------------------------------------------------------- Ollama (native API)
class OllamaProvider(LLMProvider):
    """Local models through Ollama's native REST API (works with Ollama 0.40.x).

    Native API (not /v1) because it lets us set `num_ctx` per request: Ollama's default context
    window is small, and schema + plan + tool results would otherwise be silently truncated."""
    name = "ollama"
    # preference order when OLLAMA_MODEL=auto (first installed + tool-capable wins)
    PREFERRED = ("qwen3-coder", "qwen3", "qwen2.5-coder", "gpt-oss", "gemma4", "gemma3", "glm-4",
                 "devstral", "mistral-small", "llama3.3", "llama3.1", "qwen2.5", "mistral", "llama3.2")

    def __init__(self, base_url: str = "http://localhost:11434", model: str = "auto", num_ctx: int = 16384,
                 think: str | None = None, timeout_s: float = 300, keep_alive: str = "30m",
                 max_tokens: int = 4096):
        super().__init__(model, max_tokens)
        import httpx
        self._httpx = httpx
        base = base_url.rstrip("/")
        if base.endswith("/v1"):
            base = base[:-3]
        self.base_url = base
        self.num_ctx = num_ctx
        self.think = think
        self.keep_alive = keep_alive
        self.client = httpx.Client(timeout=httpx.Timeout(timeout_s, connect=5.0))
        self.version: str | None = None
        self.installed: list[str] = []
        self.capabilities: list[str] = []
        self._resolve_model(model)

    # ---- discovery
    def _get(self, path: str) -> dict:
        try:
            r = self.client.get(self.base_url + path)
            r.raise_for_status()
            return r.json()
        except self._httpx.HTTPError as e:
            raise LLMError(f"Ollama is not reachable at {self.base_url} ({type(e).__name__}). "
                           "Is the Ollama app running? (check OLLAMA_BASE_URL in .env)") from e

    def _show(self, model: str) -> dict:
        try:
            r = self.client.post(self.base_url + "/api/show", json={"model": model})
            return r.json() if r.status_code == 200 else {}
        except self._httpx.HTTPError:
            return {}

    def _resolve_model(self, wanted: str) -> None:
        self.version = (self._get("/api/version") or {}).get("version")
        self.installed = [m.get("name") or m.get("model") for m in self._get("/api/tags").get("models", [])]
        if not self.installed:
            raise LLMError("Ollama has no models installed. Run for example:  ollama pull qwen3:8b")
        wanted = (wanted or "auto").strip()
        if wanted.lower() != "auto":
            match = next((m for m in self.installed if m == wanted or m == f"{wanted}:latest"
                          or m.split(":")[0] == wanted), None)
            if not match:
                raise LLMError(f"Ollama model '{wanted}' is not installed. Run:  ollama pull {wanted}   "
                               f"(installed: {', '.join(self.installed)})")
            self.model = match
        else:
            ranked = sorted(self.installed, key=lambda m: next(
                (i for i, p in enumerate(self.PREFERRED) if m.split(":")[0].split("/")[-1].startswith(p)), 99))
            self.model = ranked[0]
            for m in ranked:  # prefer a model that declares tool support
                caps = self._show(m).get("capabilities")
                if caps is None or "tools" in caps:
                    self.model = m
                    break
        caps = self._show(self.model).get("capabilities")
        self.capabilities = list(caps or [])
        self.supports_tools = caps is None or "tools" in caps
        if "embedding" in self.capabilities and "completion" not in self.capabilities:
            raise LLMError(f"'{self.model}' is an embedding model; pick a chat model with OLLAMA_MODEL")

    def health(self) -> dict:
        try:
            v = self._get("/api/version").get("version")
            return {"provider": self.name, "model": self.model, "ok": True, "version": v,
                    "tools": self.supports_tools, "num_ctx": self.num_ctx}
        except LLMError as e:
            return {"provider": self.name, "model": self.model, "ok": False, "error": str(e)}

    def describe(self) -> str:
        return f"ollama:{self.model}" + (f" (v{self.version})" if self.version else "")

    # ---- chat
    def _native(self, system: str, messages: list[dict]) -> list[dict]:
        out: list[dict] = [{"role": "system", "content": system}]
        for m in messages:
            if m["role"] == "user":
                out.append({"role": "user", "content": m["content"]})
            elif m["role"] == "assistant":
                own = self._own_raw(m)
                if own:
                    out.append(own)
                else:
                    msg: dict[str, Any] = {"role": "assistant", "content": m.get("content") or ""}
                    if m.get("tool_calls"):
                        msg["tool_calls"] = [{"type": "function", "function": {"name": tc.name, "arguments": tc.arguments}}
                                             for tc in m["tool_calls"]]
                    out.append(msg)
            elif m["role"] == "tool":
                out.append({"role": "tool", "tool_name": m.get("name", ""), "content": m["content"]})
        return out

    def chat(self, system, messages, tools=None, max_tokens=None, json_mode=False) -> LLMResponse:
        payload: dict[str, Any] = {
            "model": self.model, "messages": self._native(system, messages), "stream": False,
            "keep_alive": self.keep_alive,
            "options": {"num_ctx": self.num_ctx, "temperature": 0, "num_predict": max_tokens or self.max_tokens},
        }
        if tools and self.supports_tools:
            payload["tools"] = [{"type": "function", "function": {
                "name": t["name"], "description": t["description"], "parameters": t["parameters"]}} for t in tools]
        elif json_mode:
            payload["format"] = "json"
        if self.think is not None:
            t = self.think.lower()
            payload["think"] = True if t == "true" else False if t == "false" else t
        try:
            r = self.client.post(self.base_url + "/api/chat", json=payload)
        except self._httpx.HTTPError as e:
            raise LLMError(f"Ollama request failed ({type(e).__name__}: {e}). Is Ollama running at {self.base_url}?") from e
        if r.status_code != 200:
            try:
                err = r.json().get("error", r.text)
            except ValueError:
                err = r.text
            if r.status_code == 404:
                err += f"  -> run:  ollama pull {self.model}"
            raise LLMError(f"Ollama error {r.status_code}: {err}")
        data = r.json()
        msg = data.get("message") or {}
        text = _THINK_RE.sub("", msg.get("content") or "").strip()
        calls = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {"_raw": args}
            calls.append(ToolCall(tc.get("id") or f"call_{uuid.uuid4().hex[:10]}", fn.get("name", ""), args))
        replay = {k: msg[k] for k in ("role", "content", "thinking", "tool_calls") if k in msg}
        replay.setdefault("role", "assistant")
        usage = {"input_tokens": int(data.get("prompt_eval_count") or 0), "output_tokens": int(data.get("eval_count") or 0)}
        if usage["input_tokens"] >= self.num_ctx * 0.95:
            log.warning("Ollama prompt (%s tokens) is at the num_ctx limit (%s): raise OLLAMA_NUM_CTX",
                        usage["input_tokens"], self.num_ctx)
        return LLMResponse(text, calls, {"provider": self.name, "payload": replay}, usage, self.name)


# --------------------------------------------------------------------------- Anthropic
class AnthropicProvider(LLMProvider):
    name = "anthropic"

    def __init__(self, model: str, api_key: str | None = None, max_tokens: int = 4096):
        super().__init__(model, max_tokens)
        try:
            import anthropic
        except ImportError as e:  # pragma: no cover
            raise LLMError("pip install anthropic") from e
        self.client = anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()

    def _native(self, messages: list[dict]) -> list[dict]:
        out: list[dict] = []
        for m in messages:
            role = m["role"]
            if role == "user":
                prev = out[-1] if out else None
                if prev and prev["role"] == "user":  # merge consecutive user turns
                    if isinstance(prev["content"], str):
                        prev["content"] = [{"type": "text", "text": prev["content"]}]
                    prev["content"].append({"type": "text", "text": m["content"]})
                else:
                    out.append({"role": "user", "content": m["content"]})
            elif role == "assistant":
                content = self._own_raw(m)
                if not content:
                    content = ([{"type": "text", "text": m["content"]}] if m.get("content") else []) + [
                        {"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.arguments}
                        for tc in m.get("tool_calls", [])]
                out.append({"role": "assistant", "content": content})
            elif role == "tool":
                block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
                if m.get("is_error"):
                    block["is_error"] = True
                prev = out[-1] if out else None
                if (prev and prev["role"] == "user" and isinstance(prev["content"], list)
                        and all(b.get("type") == "tool_result" for b in prev["content"])):
                    prev["content"].append(block)
                else:
                    out.append({"role": "user", "content": [block]})
        return out

    def chat(self, system, messages, tools=None, max_tokens=None, json_mode=False) -> LLMResponse:
        kwargs: dict[str, Any] = {
            "model": self.model, "max_tokens": max_tokens or self.max_tokens,
            "system": system, "messages": self._native(messages),
        }
        if tools:
            kwargs["tools"] = [{"name": t["name"], "description": t["description"],
                                "input_schema": t["parameters"]} for t in tools]
        try:
            resp = self.client.messages.create(**kwargs)
        except Exception as e:  # noqa: BLE001
            raise LLMError(f"Anthropic API error: {e}") from e
        text = "".join(getattr(b, "text", "") for b in resp.content if b.type == "text")
        calls = [ToolCall(b.id, b.name, dict(b.input or {})) for b in resp.content if b.type == "tool_use"]
        raw = [b.model_dump(exclude_none=True) for b in resp.content]
        usage = {}
        if getattr(resp, "usage", None):
            usage = {"input_tokens": resp.usage.input_tokens, "output_tokens": resp.usage.output_tokens}
        return LLMResponse(text, calls, {"provider": self.name, "payload": raw}, usage, self.name)


# --------------------------------------------------------------------------- OpenAI-compatible (+ Gemini)
class OpenAICompatibleProvider(LLMProvider):
    name = "openai"

    def __init__(self, model: str, api_key: str | None = None, base_url: str | None = None,
                 max_tokens: int = 4096, flavor: str = "openai", reasoning_effort: str | None = None,
                 timeout_s: float = 180):
        super().__init__(model, max_tokens)
        try:
            import openai
        except ImportError as e:  # pragma: no cover
            raise LLMError("pip install openai") from e
        self.flavor = flavor
        self.name = flavor
        self.reasoning_effort = reasoning_effort
        kw: dict[str, Any] = {"timeout": timeout_s, "max_retries": 2}
        if api_key:
            kw["api_key"] = api_key
        if base_url:
            kw["base_url"] = base_url
        self.client = openai.OpenAI(**kw)

    def _native(self, system: str, messages: list[dict]) -> list[dict]:
        out: list[dict] = [{"role": "system", "content": system}]
        for m in messages:
            if m["role"] == "user":
                out.append({"role": "user", "content": m["content"]})
            elif m["role"] == "assistant":
                own = self._own_raw(m)
                if own:  # replays provider-specific fields (Gemini: extra_content.google.thought_signature)
                    out.append(json.loads(json.dumps(own)))
                    continue
                msg: dict[str, Any] = {"role": "assistant", "content": m.get("content") or None}
                if m.get("tool_calls"):
                    msg["tool_calls"] = [{"id": tc.id, "type": "function",
                                          "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)}}
                                         for tc in m["tool_calls"]]
                out.append(msg)
            elif m["role"] == "tool":
                out.append({"role": "tool", "tool_call_id": m["tool_call_id"], "content": m["content"]})
        return out

    @staticmethod
    def _replayable(msg: Any) -> dict:
        """Keep only the fields needed to replay the assistant turn - including unknown provider
        extensions such as Gemini's `extra_content` on the message and on every tool call."""
        d = msg.model_dump(exclude_none=True) if hasattr(msg, "model_dump") else dict(msg)
        out: dict[str, Any] = {"role": "assistant"}
        if d.get("content") is not None:
            out["content"] = d["content"]
        if d.get("extra_content"):
            out["extra_content"] = d["extra_content"]
        if d.get("tool_calls"):
            out["tool_calls"] = []
            for tc in d["tool_calls"]:
                t = {"id": tc.get("id"), "type": tc.get("type", "function"),
                     "function": {"name": tc["function"]["name"], "arguments": tc["function"].get("arguments") or "{}"}}
                if tc.get("extra_content"):
                    t["extra_content"] = tc["extra_content"]
                out["tool_calls"].append(t)
            out.setdefault("content", None)
        return out

    def chat(self, system, messages, tools=None, max_tokens=None, json_mode=False) -> LLMResponse:
        kwargs: dict[str, Any] = {"model": self.model, "messages": self._native(system, messages)}
        if self.flavor == "openai":
            kwargs["max_completion_tokens"] = max_tokens or self.max_tokens
        else:
            kwargs["max_tokens"] = max_tokens or self.max_tokens
        if self.flavor not in ("openai", "gemini"):
            kwargs["temperature"] = 0
        if self.reasoning_effort:
            kwargs["reasoning_effort"] = self.reasoning_effort
        if tools:
            kwargs["tools"] = [{"type": "function", "function": {
                "name": t["name"], "description": t["description"], "parameters": t["parameters"]}} for t in tools]
        try:
            resp = self.client.chat.completions.create(**kwargs)
        except Exception as e:  # noqa: BLE001
            raise LLMError(f"{self.flavor} API error: {_api_error_detail(e)}") from e
        if not resp.choices:
            raise LLMError(f"{self.flavor} returned no choices (blocked by safety filters or quota?)")
        msg = resp.choices[0].message
        calls = []
        for tc in msg.tool_calls or []:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {"_raw": tc.function.arguments}
            calls.append(ToolCall(tc.id or f"call_{uuid.uuid4().hex[:10]}", tc.function.name, args))
        raw = self._replayable(msg)
        # Gemini can return tool calls without ids; give them stable ids so tool results match
        for i, tc in enumerate(raw.get("tool_calls", [])):
            if not tc.get("id"):
                tc["id"] = calls[i].id
        usage = {}
        if getattr(resp, "usage", None):
            usage = {"input_tokens": resp.usage.prompt_tokens or 0, "output_tokens": resp.usage.completion_tokens or 0}
        return LLMResponse(_THINK_RE.sub("", msg.content or "").strip(), calls,
                           {"provider": self.name, "payload": raw}, usage, self.name)


def _api_error_detail(e: Exception) -> str:
    """OpenAI-SDK errors hide list-shaped bodies (Gemini returns [{"error": {...}}]); dig the message out."""
    msg = str(e)
    resp = getattr(e, "response", None)
    try:
        body = resp.json() if resp is not None else getattr(e, "body", None)
    except Exception:  # noqa: BLE001
        body = getattr(resp, "text", None)
    if isinstance(body, list) and body:
        body = body[0]
    if isinstance(body, dict):
        err = body.get("error", body)
        if isinstance(err, dict) and err.get("message"):
            return f"{msg} - {err.get('status', '')} {err['message']}".strip()
    elif isinstance(body, str) and body:
        return f"{msg} - {body[:300]}"
    return msg


class GeminiProvider(OpenAICompatibleProvider):
    """Google Gemini through its OpenAI-compatible endpoint. Thought signatures returned on tool
    calls (tool_calls[i].extra_content.google.thought_signature) are replayed verbatim."""

    def __init__(self, model: str, api_key: str, base_url: str, max_tokens: int = 4096,
                 reasoning_effort: str | None = None):
        if not api_key:
            raise LLMError("GEMINI_API_KEY is not set (create one at https://aistudio.google.com/apikey)")
        super().__init__(model, api_key, base_url, max_tokens, flavor="gemini", reasoning_effort=reasoning_effort)


# --------------------------------------------------------------------------- local transformers
class TransformersProvider(LLMProvider):
    """Runs a local Hugging Face causal LM. Requires: pip install transformers torch accelerate."""
    name = "transformers"
    supports_tools = False

    def __init__(self, model: str, max_tokens: int = 1024):
        super().__init__(model, max_tokens)
        try:
            import torch
            from transformers import AutoModelForCausalLM, AutoTokenizer
        except ImportError as e:  # pragma: no cover
            raise LLMError("pip install transformers torch accelerate") from e
        self._torch = torch
        self.tok = AutoTokenizer.from_pretrained(model)
        device = "cuda" if torch.cuda.is_available() else ("mps" if torch.backends.mps.is_available() else "cpu")
        self.mdl = AutoModelForCausalLM.from_pretrained(model, torch_dtype="auto").to(device)
        self.device = device

    def chat(self, system, messages, tools=None, max_tokens=None, json_mode=False) -> LLMResponse:
        msgs = [{"role": "system", "content": system}] + [
            {"role": m["role"], "content": m["content"]} for m in messages if m["role"] in ("user", "assistant")]
        inputs = self.tok.apply_chat_template(msgs, add_generation_prompt=True, return_tensors="pt").to(self.device)
        with self._torch.no_grad():
            out = self.mdl.generate(inputs, max_new_tokens=max_tokens or self.max_tokens, do_sample=False,
                                    pad_token_id=self.tok.eos_token_id)
        text = self.tok.decode(out[0][inputs.shape[-1]:], skip_special_tokens=True)
        return LLMResponse(_THINK_RE.sub("", text).strip(), provider=self.name)


# --------------------------------------------------------------------------- lazy (late) connection
class LazyProvider(LLMProvider):
    """A provider that could not be created at start-up (e.g. the Ollama app was not running yet).
    Every use retries creating it, so the agent picks it up as soon as it becomes available."""

    def __init__(self, name: str, factory: Callable[[], LLMProvider], first_error: str):
        super().__init__("(not connected)")
        self.name = name
        self._factory = factory
        self._inner: LLMProvider | None = None
        self.last_error = first_error
        self._lock = threading.Lock()

    def _get(self) -> LLMProvider:
        with self._lock:
            if self._inner is None:
                try:
                    self._inner = self._factory()
                except LLMError as e:
                    self.last_error = str(e)
                    raise
                self.model = self._inner.model
                self.supports_tools = self._inner.supports_tools
            return self._inner

    def describe(self) -> str:
        return self._inner.describe() if self._inner else f"{self.name}:(not reachable yet)"

    def health(self) -> dict:
        try:
            return self._get().health()
        except LLMError as e:
            return {"provider": self.name, "ok": False, "error": str(e)}

    def chat(self, system, messages, tools=None, max_tokens=None, json_mode=False) -> LLMResponse:
        return self._get().chat(system, messages, tools, max_tokens, json_mode)


# --------------------------------------------------------------------------- fallback router
class FallbackLLM(LLMProvider):
    """Try the primary provider; on failure use the secondary and keep using it for `cooldown_s`
    (circuit breaker), then try the primary again. Tool-capable requests go straight to the
    secondary if the primary model cannot call tools."""
    name = "auto"

    def __init__(self, primary: LLMProvider, secondary: LLMProvider, cooldown_s: float = 120):
        super().__init__(f"{primary.model}|{secondary.model}", primary.max_tokens)
        self.primary, self.secondary = primary, secondary
        self.cooldown_s = cooldown_s
        self._down_until = 0.0
        self.last_error: str | None = None
        self.last_used: str | None = None
        self._lock = threading.Lock()

    @property
    def supports_tools(self) -> bool:  # type: ignore[override]
        return self.primary.supports_tools or self.secondary.supports_tools

    def describe(self) -> str:
        return f"{self.primary.describe()} -> fallback {self.secondary.describe()}"

    def health(self) -> dict:
        return {"provider": "auto", "primary": self.primary.health(), "secondary": self.secondary.health(),
                "primary_suspended_s": max(0, round(self._down_until - time.time())), "last_error": self.last_error}

    def chat(self, system, messages, tools=None, max_tokens=None, json_mode=False) -> LLMResponse:
        use_primary = time.time() >= self._down_until and (not tools or self.primary.supports_tools)
        if use_primary:
            try:
                r = self.primary.chat(system, flatten_foreign_tool_history(messages, self.primary.name),
                                      tools, max_tokens, json_mode)
                self.last_used = self.primary.name
                return r
            except LLMError as e:
                with self._lock:
                    self._down_until = time.time() + self.cooldown_s
                    self.last_error = str(e)
                log.warning("primary LLM %s failed, falling back to %s: %s",
                            self.primary.describe(), self.secondary.describe(), e)
        r = self.secondary.chat(system, flatten_foreign_tool_history(messages, self.secondary.name),
                                tools, max_tokens, json_mode)
        self.last_used = self.secondary.name
        return r


# --------------------------------------------------------------------------- scripted (tests / demo)
class ScriptedLLM(LLMProvider):
    """Deterministic stand-in used by the test-suite: `responder(system, messages, tools)` returns
    either a string or an LLMResponse."""
    name = "scripted"

    def __init__(self, responder: Callable[[str, list[dict], list[dict] | None], Any], supports_tools: bool = True):
        super().__init__("scripted")
        self.responder = responder
        self.supports_tools = supports_tools
        self.calls: list[dict] = []

    def chat(self, system, messages, tools=None, max_tokens=None, json_mode=False) -> LLMResponse:
        self.calls.append({"system": system, "messages": list(messages), "tools": tools, "json_mode": json_mode})
        r = self.responder(system, messages, tools)
        return r if isinstance(r, LLMResponse) else LLMResponse(str(r), provider=self.name)


# --------------------------------------------------------------------------- factory
def build_provider(s: Settings, provider: str) -> LLMProvider:
    p = (provider or "").lower().strip()
    if p == "ollama":
        return OllamaProvider(s.ollama_base_url, s.ollama_model, s.ollama_num_ctx, s.ollama_think,
                              s.ollama_timeout_s, s.ollama_keep_alive, s.llm_max_tokens)
    if p == "gemini":
        return GeminiProvider(s.gemini_model, s.gemini_api_key or "", s.gemini_base_url, s.llm_max_tokens,
                              s.llm_reasoning_effort)
    model = s.default_model(p)
    if p == "anthropic":
        key = s.llm_api_key if (s.llm_provider or "").lower() == "anthropic" else None
        if not (key or os.getenv("ANTHROPIC_API_KEY")):
            raise LLMError("ANTHROPIC_API_KEY is not set")
        return AnthropicProvider(model, key, s.llm_max_tokens)
    if p in ("openai", "vllm", "openai_compatible"):
        if not (s.llm_api_key or s.llm_base_url or os.getenv("OPENAI_API_KEY")):
            raise LLMError("OPENAI_API_KEY (or LLM_BASE_URL for a compatible server) is not set")
        return OpenAICompatibleProvider(model, s.llm_api_key, s.llm_base_url, s.llm_max_tokens,
                                        reasoning_effort=s.llm_reasoning_effort)
    if p in ("transformers", "hf", "huggingface"):
        return TransformersProvider(model, min(s.llm_max_tokens, 1024))
    raise LLMError(f"unknown LLM provider {p!r} (use ollama, gemini, anthropic, openai or transformers)")


def build_llms(s: Settings) -> tuple[dict[str, LLMProvider], dict[str, str]]:
    """Build every configured provider. Returns ({name: provider}, {name: error}). The key 'auto'
    is the primary (with automatic fallback if LLM_FALLBACK_PROVIDER is set and available)."""
    names = [s.llm_provider] + ([s.llm_fallback_provider] if s.llm_fallback_provider else [])
    if s.gemini_api_key and "gemini" not in [n.lower() for n in names]:
        names.append("gemini")  # a Gemini key alone makes Gemini selectable per question
    llms: dict[str, LLMProvider] = {}
    errors: dict[str, str] = {}
    for n in dict.fromkeys(x.lower() for x in names if x):
        try:
            llms[n] = build_provider(s, n)
        except Exception as e:  # noqa: BLE001 - one provider failing must not stop the agent
            errors[n] = str(e)
            if n == "ollama" and isinstance(e, LLMError) and "not reachable" in str(e):
                # Ollama app not started yet: keep retrying on use instead of giving up for good
                llms[n] = LazyProvider(n, lambda n=n: build_provider(s, n), str(e))
    prim = (s.llm_provider or "").lower()
    fb = (s.llm_fallback_provider or "").lower()
    if prim in llms and fb in llms and fb != prim and not isinstance(llms[fb], LazyProvider):
        llms["auto"] = FallbackLLM(llms[prim], llms[fb])
    elif prim in llms:
        llms["auto"] = llms[prim]
    elif fb in llms:  # primary unusable: run on the fallback
        llms["auto"] = llms[fb]
    elif llms:
        llms["auto"] = next(iter(llms.values()))
    return llms, errors


def get_llm(s: Settings) -> LLMProvider:
    """Backwards-compatible single-provider factory."""
    llms, errors = build_llms(s)
    if "auto" not in llms:
        raise LLMError("; ".join(f"{k}: {v}" for k, v in errors.items()) or "no LLM configured")
    return llms["auto"]


# --------------------------------------------------------------------------- parsing helpers
def extract_json(text: str, prefer_keys: tuple[str, ...] = ("sql", "rewrites", "clarification")) -> dict | None:
    """Pull a JSON object out of an LLM reply (handles <think> blocks, ```json fences and prose).
    Returns the first object containing one of `prefer_keys`, else the first valid object."""
    if not text:
        return None
    text = _THINK_RE.sub("", text)
    candidates: list[str] = [m.group(1) for m in re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)]
    i = text.find("{")
    while i != -1 and len(candidates) < 40:
        depth, in_str, esc = 0, False, False
        for j in range(i, len(text)):
            ch = text[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    candidates.append(text[i:j + 1])
                    break
        i = text.find("{", i + 1)
    first = None
    for c in candidates:
        try:
            obj = json.loads(c)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            if any(k in obj for k in prefer_keys):
                return obj
            first = first or obj
    return first


def extract_sql(text: str) -> str | None:
    """Fallback when a (small) model answers with a ```sql block or bare SQL instead of JSON."""
    if not text:
        return None
    text = _THINK_RE.sub("", text)
    m = re.search(r"```(?:sql|postgresql)?\s*(.+?)```", text, re.S | re.I)
    if m:
        return m.group(1).strip()
    m = re.search(r"((?:WITH|SELECT)\b.+)", text, re.S | re.I)
    return m.group(1).strip() if m else None
