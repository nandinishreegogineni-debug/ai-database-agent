"""In-process mock servers that mimic Ollama's native API and Gemini's OpenAI-compatible API closely
enough to test the providers end-to-end without network access or GPUs.

* Ollama:  GET /api/version, GET /api/tags, POST /api/show (capabilities), POST /api/chat
           (tool calls with object arguments and no id; tool results must carry `tool_name`;
           answers wrapped in <think> blocks like reasoning models)
* Gemini:  POST /v1beta/openai/chat/completions - checks the API key and, like real Gemini 3+,
           rejects (400) any request whose assistant tool calls lack the `thought_signature`
           it issued in extra_content.google.thought_signature.
The "model" behaviour itself comes from tests.conftest.scripted_responder.
"""
from __future__ import annotations

import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agent.llm import LLMResponse

GEMINI_KEY = "test-gemini-key"


class MockState:
    def __init__(self, responder):
        self.responder = responder
        self.ollama_down = False
        self.ollama_requests: list[dict] = []
        self.gemini_requests: list[dict] = []
        self.issued_signatures: dict[str, str] = {}


def _neutral(native_msgs: list[dict]) -> tuple[str, list[dict]]:
    system = ""
    out = []
    for m in native_msgs:
        if m["role"] == "system":
            system = m["content"]
        else:
            out.append({"role": m["role"], "content": m.get("content") or ""})
    return system, out


def make_handler(state: MockState):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # quiet
            pass

        def _send(self, code: int, obj: dict) -> None:
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")

        # ------------------------------------------------------------ GET
        def do_GET(self):
            if self.path == "/api/version":
                return self._send(200, {"version": "0.40.19"})
            if self.path == "/api/tags":
                return self._send(200, {"models": [{"name": "nomic-embed-text:latest"}, {"name": "llama3.2:3b"},
                                                   {"name": "qwen3:8b"}]})
            self._send(404, {"error": "not found"})

        # ------------------------------------------------------------ POST
        def do_POST(self):
            body = self._body()
            if self.path == "/api/show":
                caps = {"nomic-embed-text:latest": ["embedding"], "llama3.2:3b": ["completion", "tools"],
                        "qwen3:8b": ["completion", "tools", "thinking"]}.get(body.get("model"))
                return self._send(200, {"capabilities": caps}) if caps else self._send(404, {"error": "model not found"})
            if self.path == "/api/chat":
                return self._ollama_chat(body)
            if self.path.startswith("/v1beta/openai/chat/completions"):
                return self._gemini_chat(body)
            self._send(404, {"error": "not found"})

        def _ollama_chat(self, body: dict):
            state.ollama_requests.append(body)
            if state.ollama_down:
                return self._send(500, {"error": "llama runner process has terminated"})
            if body.get("model") not in ("qwen3:8b", "llama3.2:3b"):
                return self._send(404, {"error": f"model '{body.get('model')}' not found"})
            for m in body["messages"]:
                if m["role"] == "tool" and not m.get("tool_name"):
                    return self._send(400, {"error": "tool message without tool_name"})
            system, msgs = _neutral(body["messages"])
            r = state.responder(system, msgs, body.get("tools"))
            if isinstance(r, LLMResponse) and r.tool_calls:
                msg = {"role": "assistant", "content": "", "tool_calls": [
                    {"function": {"index": i, "name": tc.name, "arguments": tc.arguments}}
                    for i, tc in enumerate(r.tool_calls)]}
            else:
                text = r.text if isinstance(r, LLMResponse) else str(r)
                # reasoning models put a think block (with braces!) before the answer
                msg = {"role": "assistant", "content": "<think>The user wants {revenue}. Let me plan.</think>\n" + text}
            self._send(200, {"model": body["model"], "message": msg, "done": True, "done_reason": "stop",
                             "prompt_eval_count": 1200, "eval_count": 80})

        def _gemini_chat(self, body: dict):
            state.gemini_requests.append(body)
            if self.headers.get("Authorization") != f"Bearer {GEMINI_KEY}":
                return self._send(400, [{"error": {"code": 400, "message": "API key not valid.",
                                                   "status": "INVALID_ARGUMENT"}}])
            for i, m in enumerate(body["messages"]):
                if m["role"] == "assistant" and m.get("tool_calls"):
                    first = m["tool_calls"][0]
                    sig = ((first.get("extra_content") or {}).get("google") or {}).get("thought_signature")
                    if sig is None or state.issued_signatures.get(first.get("id")) != sig:
                        return self._send(400, [{"error": {"code": 400, "status": "INVALID_ARGUMENT",
                                                           "message": f"Function call is missing a thought_signature "
                                                                      f"in content block {i}."}}])
            msgs = []
            for m in body["messages"]:
                msgs.append(m)
            system, neutral = _neutral(msgs)
            r = state.responder(system, neutral, [t["function"] for t in body.get("tools", [])] or None)
            message: dict = {"role": "assistant"}
            finish = "stop"
            if isinstance(r, LLMResponse) and r.tool_calls:
                message["content"] = None
                message["tool_calls"] = []
                for j, tc in enumerate(r.tool_calls):
                    cid = f"gem_{uuid.uuid4().hex[:8]}"
                    call = {"id": cid, "type": "function",
                            "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)}}
                    if j == 0:  # Gemini signs only the first call of a parallel batch
                        sig = f"sig-{uuid.uuid4().hex}"
                        state.issued_signatures[cid] = sig
                        call["extra_content"] = {"google": {"thought_signature": sig}}
                    message["tool_calls"].append(call)
                finish = "tool_calls"
            else:
                message["content"] = r.text if isinstance(r, LLMResponse) else str(r)
            self._send(200, {"id": "chatcmpl-mock", "object": "chat.completion", "created": 0,
                             "model": body.get("model"), "choices": [{"index": 0, "message": message,
                                                                      "finish_reason": finish}],
                             "usage": {"prompt_tokens": 900, "completion_tokens": 60, "total_tokens": 960}})
    return H


class MockLLMServers:
    def __init__(self, responder):
        self.state = MockState(responder)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.state))
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def ollama_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def gemini_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1beta/openai/"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *a):
        self.httpd.shutdown()
