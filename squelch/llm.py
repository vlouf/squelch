"""
One LLM client for every feature (Q&A now; summaries, screenshots, plugins later).

  ollama   local, default. Uses Ollama's OpenAI-compatible streaming endpoint.
  litellm  cloud providers (OpenAI, Anthropic, Gemini...), API key from the
           provider's environment variable. Only used when the meeting has
           cloud explicitly allowed.

Every call is logged in the store (purpose, provider, model, characters sent).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

import httpx

from .config import LLMConfig
from .store import Store

SYSTEM_PROMPT = (
    "You are an assistant listening to a live meeting alongside the user. "
    "Lines marked 'Me' are the user; lines marked 'Them' are other participants. "
    "Answer concisely from the transcript. If it does not contain the answer, say so."
)


class LLMError(RuntimeError):
    pass


class LLMClient:
    def __init__(self, cfg: LLMConfig, store: Store):
        self.cfg = cfg
        self.store = store

    @property
    def is_cloud(self) -> bool:
        return self.cfg.provider != "ollama"

    async def ollama_models(self) -> list[str]:
        try:
            async with httpx.AsyncClient(timeout=3) as c:
                r = await c.get(f"{self.cfg.ollama_url}/api/tags")
                r.raise_for_status()
                return [m["name"] for m in r.json().get("models", [])]
        except Exception:
            return []

    async def _model(self) -> str:
        if self.cfg.model:
            return self.cfg.model
        if self.is_cloud:
            raise LLMError("No cloud model configured (Settings → LLM model).")
        models = await self.ollama_models()
        if not models:
            raise LLMError("Ollama is not running or has no models (try: ollama pull llama3.1:8b).")
        return models[0]

    async def stream(self, messages: list[dict], *, meeting_id: int | None, purpose: str,
                     cloud_allowed: bool) -> AsyncIterator[str]:
        if self.is_cloud and not cloud_allowed:
            raise LLMError("Cloud LLM is off for this meeting. Allow it in the meeting header, or use Ollama.")
        model = await self._model()
        self.store.log_llm_call(meeting_id, purpose, self.cfg.provider, model,
                                sum(len(m["content"]) for m in messages))
        if self.is_cloud:
            async for t in self._stream_litellm(model, messages):
                yield t
        else:
            async for t in self._stream_ollama(model, messages):
                yield t

    async def _stream_ollama(self, model: str, messages: list[dict]) -> AsyncIterator[str]:
        body = {
            "model": model,
            "messages": messages,
            "max_tokens": self.cfg.max_tokens,
            "temperature": self.cfg.temperature,
            "stream": True,
        }
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(120, connect=5)) as c:
                async with c.stream("POST", f"{self.cfg.ollama_url}/v1/chat/completions", json=body) as r:
                    if r.status_code != 200:
                        raise LLMError(f"Ollama returned HTTP {r.status_code}: {(await r.aread())[:200]!r}")
                    async for line in r.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        delta = json.loads(data)["choices"][0].get("delta", {}).get("content")
                        if delta:
                            yield delta
        except httpx.ConnectError as e:
            raise LLMError("Cannot reach Ollama. Is it running? (ollama serve)") from e
        except httpx.TimeoutException as e:
            raise LLMError("The model took too long to answer.") from e

    async def _stream_litellm(self, model: str, messages: list[dict]) -> AsyncIterator[str]:
        try:
            import litellm
        except ImportError as e:
            raise LLMError("Cloud support is not installed: pip install 'squelch[cloud]'") from e
        try:
            resp = await litellm.acompletion(model=model, messages=messages, stream=True,
                                             max_tokens=self.cfg.max_tokens, temperature=self.cfg.temperature)
            async for chunk in resp:
                delta = chunk.choices[0].delta.content
                if delta:
                    yield delta
        except Exception as e:
            raise LLMError(f"{type(e).__name__}: {e}") from e
