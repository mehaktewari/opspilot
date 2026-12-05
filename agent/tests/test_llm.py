"""Each provider's request shape, parsing and error handling, against a local fake server."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from opspilot_agent import llm

ANSWERS = {
    "gemini": {"candidates": [{"content": {"parts": [{"text": "thinking...", "thought": True},
                                                    {"text": "Gemini says hi"}]}}]},
    "claude": {"content": [{"type": "text", "text": "Claude says hi"}]},
    "openai": {"choices": [{"message": {"content": "OpenAI says hi"}}]},
    "ollama": {"message": {"content": "Ollama says hi"}},
}


class Server:
    def __init__(self, status=200, body=None):
        self.requests, self.status, self.body = [], status, body
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append({"path": self.path, "headers": dict(self.headers), "json": data})
                payload = outer.body if outer.body is not None else b""
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload if isinstance(payload, bytes) else json.dumps(payload).encode())

            def log_message(self, *a):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


@pytest.fixture
def server():
    servers = []

    def make(**kw):
        s = Server(**kw)
        servers.append(s)
        return s
    yield make
    for s in servers:
        s.close()


def cfg(provider, url, key="sk-test-SECRET"):
    return llm.LLMConfig(provider, llm.DEFAULT_MODELS[provider], key if provider in llm.KEY_VARS else "", url, 5)


@pytest.mark.parametrize("provider", ["gemini", "claude", "openai", "ollama"])
def test_each_provider_request_and_answer(server, provider):
    s = server(body=ANSWERS[provider])
    out = llm.complete(cfg(provider, s.url), "SYSTEM TEXT", "USER TEXT", max_tokens=123)
    assert out == f"{provider.capitalize() if provider != 'openai' else 'OpenAI'} says hi"
    r = s.requests[0]
    h = {k.lower(): v for k, v in r["headers"].items()}
    body = json.dumps(r["json"])
    assert "SYSTEM TEXT" in body and "USER TEXT" in body
    if provider == "gemini":
        assert r["path"] == "/v1beta/models/gemini-3.6-flash:generateContent"
        assert h["x-goog-api-key"] == "sk-test-SECRET"
        assert r["json"]["generationConfig"]["maxOutputTokens"] == 123
    elif provider == "claude":
        assert r["path"] == "/v1/messages"
        assert h["x-api-key"] == "sk-test-SECRET" and h["anthropic-version"] == "2023-06-01"
        assert r["json"]["model"] == "claude-haiku-5-5" and r["json"]["system"] == "SYSTEM TEXT"
    elif provider == "openai":
        assert r["path"] == "/v1/chat/completions"
        assert h["authorization"] == "Bearer sk-test-SECRET"
        assert r["json"]["max_completion_tokens"] == 123
    else:
        assert r["path"] == "/api/chat" and r["json"]["stream"] is False
        assert "authorization" not in h
    assert "SECRET" not in r["path"]          # keys only ever go in headers


@pytest.mark.parametrize("status,words", [(401, "key was rejected"), (404, "unknown model"),
                                          (429, "quota"), (500, "HTTP 500")])
def test_http_errors_are_explained_without_the_key(server, status, words):
    s = server(status=status, body={"error": "sk-test-SECRET is bad"})
    with pytest.raises(llm.LLMError) as e:
        llm.complete(cfg("gemini", s.url), "s", "u")
    assert words in str(e.value) and "SECRET" not in str(e.value)


@pytest.mark.parametrize("body", [{}, {"candidates": []}, b"not json",
                                  {"candidates": [{"content": {"parts": [{"text": "   "}]}}]}])
def test_odd_answers_are_errors(server, body):
    s = server(body=body)
    with pytest.raises(llm.LLMError):
        llm.complete(cfg("gemini", s.url), "s", "u")


def test_unreachable_provider():
    with pytest.raises(llm.LLMError) as e:
        llm.complete(cfg("ollama", "http://127.0.0.1:9"), "s", "u")
    assert "could not reach ollama" in str(e.value)


def test_config_from_env():
    assert llm.from_env({}) is None
    assert llm.from_env({"LLM_PROVIDER": "none"}) is None
    c = llm.from_env({"LLM_PROVIDER": "Gemini", "GEMINI_API_KEY": " k "})
    assert (c.provider, c.model, c.api_key, c.timeout) == ("gemini", "gemini-3.6-flash", "k", 60)
    assert llm.from_env({"LLM_PROVIDER": "ollama"}).base_url == "http://localhost:11434"
    assert llm.from_env({"LLM_PROVIDER": "openai", "OPENAI_API_KEY": "k", "LLM_MODEL": "gpt-x"}).model == "gpt-x"
    with pytest.raises(llm.LLMError, match="needs ANTHROPIC_API_KEY"):
        llm.from_env({"LLM_PROVIDER": "claude"})
    with pytest.raises(llm.LLMError, match="must be one of"):
        llm.from_env({"LLM_PROVIDER": "skynet"})


def test_key_never_in_repr():
    c = llm.LLMConfig("gemini", "m", "sk-test-SECRET", "u")
    assert "SECRET" not in repr(c) and "SECRET" not in str(c)


def test_slow_answer_says_so():
    import time
    s = Server(body=ANSWERS["ollama"])
    orig = s.httpd.RequestHandlerClass.do_POST

    def slow(self):
        time.sleep(1.5)
        orig(self)
    s.httpd.RequestHandlerClass.do_POST = slow
    try:
        c = llm.LLMConfig("ollama", "m", "", s.url, 0.5)
        with pytest.raises(llm.LLMError) as e:
            llm.complete(c, "s", "u")
        assert "took longer than 0.5s" in str(e.value) and "LLM_TIMEOUT" in str(e.value)
    finally:
        s.close()
