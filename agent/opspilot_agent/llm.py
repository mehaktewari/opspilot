"""Tiny clients for the AI providers OpsPilot can use to write explanations. Standard library only.

    LLM_PROVIDER = none | gemini | claude | openai | ollama | fake
    LLM_MODEL    = optional, overrides the default model below
    GEMINI_API_KEY / ANTHROPIC_API_KEY / OPENAI_API_KEY   (ollama and fake need no key)
    LLM_BASE_URL = optional, e.g. an Ollama on another machine, or a test server
    LLM_TIMEOUT  = seconds, default 60

Keys are sent in headers only (never in URLs) and never appear in error messages.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass

PROVIDERS = ("gemini", "claude", "openai", "ollama", "fake")

DEFAULT_MODELS = {
    "gemini": "gemini-3.6-flash",      # free tier in Google AI Studio; answers in ~10-30s
    "claude": "claude-haiku-5-5",
    "openai": "gpt-5.4-mini",
    "ollama": "llama3.2:3b",           # small enough for an 8 GB laptop
    "fake": "fake",
}
DEFAULT_URLS = {
    "gemini": "https://generativelanguage.googleapis.com",
    "claude": "https://api.anthropic.com",
    "openai": "https://api.openai.com",
    "ollama": "http://localhost:11434",
    "fake": "",
}
KEY_VARS = {"gemini": "GEMINI_API_KEY", "claude": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}


class LLMError(Exception):
    pass


@dataclass(frozen=True)
class LLMConfig:
    provider: str
    model: str
    api_key: str = ""
    base_url: str = ""
    timeout: float = 60.0

    def __repr__(self) -> str:  # never print the key
        return f"LLMConfig(provider={self.provider!r}, model={self.model!r}, base_url={self.base_url!r})"

    @property
    def label(self) -> str:
        return f"{self.provider}/{self.model}"


def from_env(env: dict | None = None) -> LLMConfig | None:
    """The configured provider, or None when AI explanations are switched off."""
    env = os.environ if env is None else env
    provider = (env.get("LLM_PROVIDER") or "none").strip().lower()
    if provider in ("", "none", "off"):
        return None
    if provider not in PROVIDERS:
        raise LLMError(f"LLM_PROVIDER must be one of none, {', '.join(PROVIDERS)} (got {provider!r})")
    key = (env.get(KEY_VARS.get(provider, ""), "") or "").strip()
    if provider in KEY_VARS and not key:
        raise LLMError(f"LLM_PROVIDER={provider} needs {KEY_VARS[provider]} (put it in .env)")
    return LLMConfig(provider, (env.get("LLM_MODEL") or DEFAULT_MODELS[provider]).strip(), key,
                     (env.get("LLM_BASE_URL") or DEFAULT_URLS[provider]).rstrip("/"),
                     float(env.get("LLM_TIMEOUT") or 60))


def _post(cfg: LLMConfig, url: str, body: dict, headers: dict) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=cfg.timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        hint = {400: "bad request (is LLM_MODEL right?)", 401: "the API key was rejected",
                403: "the API key is not allowed to use this model", 404: "unknown model (check LLM_MODEL)",
                429: "rate limit or free-tier quota reached, try again later"}.get(e.code, "")
        raise LLMError(f"{cfg.provider} returned HTTP {e.code}{': ' + hint if hint else ''}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        if isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError):
            raise LLMError(f"{cfg.provider} took longer than {cfg.timeout:g}s "
                           "(raise LLM_TIMEOUT in .env, or pick a faster LLM_MODEL)") from None
        raise LLMError(f"could not reach {cfg.provider} ({type(e).__name__})") from None
    except ValueError:
        raise LLMError(f"{cfg.provider} returned something that is not JSON") from None


def complete(cfg: LLMConfig, system: str, user: str, max_tokens: int = 800) -> str:
    """Send one prompt, return the model's text. Raises LLMError on any problem."""
    p = cfg.provider
    if p == "gemini":
        out = _post(cfg, f"{cfg.base_url}/v1beta/models/{cfg.model}:generateContent",
                    {"systemInstruction": {"parts": [{"text": system}]},
                     "contents": [{"role": "user", "parts": [{"text": user}]}],
                     # Gemini 3 models are tuned for their default temperature, so we leave it alone.
                     "generationConfig": {"maxOutputTokens": max_tokens,
                                          "thinkingConfig": {"thinkingLevel": "low"}}},
                    {"x-goog-api-key": cfg.api_key})
        try:
            parts = out["candidates"][0]["content"]["parts"]
            text = "".join(x.get("text", "") for x in parts if not x.get("thought"))
        except (KeyError, IndexError, TypeError):
            raise LLMError("gemini returned no text (blocked or empty answer)") from None
    elif p == "claude":
        out = _post(cfg, f"{cfg.base_url}/v1/messages",
                    {"model": cfg.model, "max_tokens": max_tokens, "temperature": 0.2, "system": system,
                     "messages": [{"role": "user", "content": user}]},
                    {"x-api-key": cfg.api_key, "anthropic-version": "2023-06-01"})
        try:
            text = "".join(b.get("text", "") for b in out["content"] if b.get("type") == "text")
        except (KeyError, TypeError):
            raise LLMError("claude returned no text") from None
    elif p == "openai":
        out = _post(cfg, f"{cfg.base_url}/v1/chat/completions",
                    {"model": cfg.model, "max_completion_tokens": max_tokens,
                     "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]},
                    {"Authorization": f"Bearer {cfg.api_key}"})
        try:
            text = out["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError):
            raise LLMError("openai returned no text") from None
    elif p == "ollama":
        out = _post(cfg, f"{cfg.base_url}/api/chat",
                    {"model": cfg.model, "stream": False, "options": {"temperature": 0.2, "num_predict": max_tokens},
                     "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}, {})
        try:
            text = out["message"]["content"] or ""
        except (KeyError, TypeError):
            raise LLMError("ollama returned no text") from None
    else:
        raise LLMError(f"provider {p!r} cannot be called over HTTP")
    if not text.strip():
        raise LLMError(f"{p} returned an empty answer")
    return text.strip()
