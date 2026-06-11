from __future__ import annotations

import re
from typing import Any

import httpx


class ResearchHTTPError(RuntimeError):
    """Raised when an external research provider fails."""


_SECRET_PARAMS = re.compile(r"((?:api_?key|token|secret|password)=)[^&\s]+", re.IGNORECASE)


def _redact(url: object) -> str:
    """Strip credential-bearing query params before a URL lands in a log."""
    return _SECRET_PARAMS.sub(r"\1[REDACTED]", str(url))


class JSONHTTPClient:
    def __init__(self, *, timeout_seconds: float) -> None:
        self._timeout = timeout_seconds

    async def get_json(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.get(url, params=params, headers=headers)
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise ResearchHTTPError(
                f"GET {_redact(response.request.url)} failed with {response.status_code}: "
                f"{response.text[:300]}"
            ) from exc
        return response.json()

    async def post_json(
        self,
        url: str,
        *,
        json_body: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> Any:
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.post(url, json=json_body, headers=headers)
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise ResearchHTTPError(
                f"POST {_redact(response.request.url)} failed with {response.status_code}: "
                f"{response.text[:300]}"
            ) from exc
        return response.json()
