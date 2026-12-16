"""Synchronous and asynchronous Python clients for AegisGate."""

from __future__ import annotations

import json
from typing import Any, AsyncIterator, Iterator, Optional

import httpx


class AegisGateClient:
    """Synchronous client for AegisGate Gateway and Control Plane APIs."""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: Optional[str] = None,
        bearer_token: Optional[str] = None,
        workspace_id: Optional[str] = None,
        timeout: float = 30.0,
        transport: Optional[httpx.BaseTransport] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.bearer_token = bearer_token
        self.workspace_id = workspace_id
        self._client = httpx.Client(base_url=self.base_url, timeout=timeout, transport=transport)

    def _headers(self, *, use_api_key: bool = False) -> dict[str, str]:
        hdrs: dict[str, str] = {"Content-Type": "application/json"}
        if use_api_key and self.api_key:
            hdrs["X-API-Key"] = self.api_key
        elif self.bearer_token:
            hdrs["Authorization"] = f"Bearer {self.bearer_token}"
        elif self.api_key:
            hdrs["X-API-Key"] = self.api_key
        if self.workspace_id:
            hdrs["X-Workspace-Id"] = self.workspace_id
        return hdrs

    def chat_completions(
        self,
        *,
        messages: list[dict[str, Any]],
        model: str = "auto",
        temperature: float = 0.2,
        max_tokens: int = 512,
    ) -> dict[str, Any]:
        resp = self._client.post(
            "/v1/chat/completions",
            headers=self._headers(use_api_key=True),
            json={"model": model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens, "stream": False},
        )
        resp.raise_for_status()
        return resp.json()

    def stream_chat_completions(
        self,
        *,
        messages: list[dict[str, Any]],
        model: str = "auto",
        temperature: float = 0.2,
        max_tokens: int = 512,
    ) -> Iterator[dict[str, Any]]:
        with self._client.stream(
            "POST",
            "/v1/chat/completions",
            headers=self._headers(use_api_key=True),
            json={"model": model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens, "stream": True},
        ) as resp:
            resp.raise_for_status()
            for line in resp.iter_lines():
                if not line or not line.startswith("data: "):
                    continue
                payload = line[6:].strip()
                if payload == "[DONE]":
                    break
                yield json.loads(payload)

    def render_prompt(self, template_id: str, *, variables: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        resp = self._client.post(
            f"/api/prompts/{template_id}/render",
            headers=self._headers(),
            json={"variables": variables or {}},
        )
        resp.raise_for_status()
        return resp.json()

    def get_trace(self, request_id: str) -> dict[str, Any]:
        resp = self._client.get(f"/api/observability/traces/{request_id}", headers=self._headers())
        resp.raise_for_status()
        return resp.json()

    def close(self) -> None:
        self._client.close()


class AsyncAegisGateClient:
    """Asynchronous client for AegisGate Gateway and Control Plane APIs."""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: Optional[str] = None,
        bearer_token: Optional[str] = None,
        workspace_id: Optional[str] = None,
        timeout: float = 30.0,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.bearer_token = bearer_token
        self.workspace_id = workspace_id
        self._client = httpx.AsyncClient(base_url=self.base_url, timeout=timeout, transport=transport)

    def _headers(self, *, use_api_key: bool = False) -> dict[str, str]:
        hdrs: dict[str, str] = {"Content-Type": "application/json"}
        if use_api_key and self.api_key:
            hdrs["X-API-Key"] = self.api_key
        elif self.bearer_token:
            hdrs["Authorization"] = f"Bearer {self.bearer_token}"
        elif self.api_key:
            hdrs["X-API-Key"] = self.api_key
        if self.workspace_id:
            hdrs["X-Workspace-Id"] = self.workspace_id
        return hdrs

    async def chat_completions(
        self,
        *,
        messages: list[dict[str, Any]],
        model: str = "auto",
        temperature: float = 0.2,
        max_tokens: int = 512,
    ) -> dict[str, Any]:
        resp = await self._client.post(
            "/v1/chat/completions",
            headers=self._headers(use_api_key=True),
            json={"model": model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens, "stream": False},
        )
        resp.raise_for_status()
        return resp.json()

    async def stream_chat_completions(
        self,
        *,
        messages: list[dict[str, Any]],
        model: str = "auto",
        temperature: float = 0.2,
        max_tokens: int = 512,
    ) -> AsyncIterator[dict[str, Any]]:
        async with self._client.stream(
            "POST",
            "/v1/chat/completions",
            headers=self._headers(use_api_key=True),
            json={"model": model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens, "stream": True},
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data: "):
                    continue
                payload = line[6:].strip()
                if payload == "[DONE]":
                    break
                yield json.loads(payload)

    async def aclose(self) -> None:
        await self._client.aclose()
