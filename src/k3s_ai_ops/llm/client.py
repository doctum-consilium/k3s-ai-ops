"""Client minimal pour une API compatible OpenAI (LiteLLM, Ollama, llama.cpp, API externe)."""

from typing import Any, Protocol

import httpx


class LLM(Protocol):
    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        """Rend le message de l'assistant : `content` et, s'il y en a, `tool_calls`."""


class OpenAICompatibleLLM:
    def __init__(
        self, base_url: str, model: str, api_key: str = "", client: httpx.Client | None = None
    ):
        self.url = f"{base_url.rstrip('/')}/chat/completions"
        self.model = model
        self.headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.http = client or httpx.Client(timeout=120)

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        payload = {"model": self.model, "messages": messages, "tools": tools, "temperature": 0}
        response = self.http.post(self.url, json=payload, headers=self.headers)
        response.raise_for_status()
        return response.json()["choices"][0]["message"]
