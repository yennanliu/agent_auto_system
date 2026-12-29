"""Async HTTP client for the Agent Auto System REST API (Bearer token)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import httpx

DEFAULT_BASE_URL = "http://127.0.0.1:8000"


@dataclass
class ApiError(Exception):
    """A non-2xx answer (status > 0) or a connection failure (status == 0)."""

    status: int
    detail: Any = None
    retry_after: str | None = None

    def __str__(self) -> str:  # pragma: no cover — errors.py renders these
        return f"HTTP {self.status}: {self.detail}"


class AasClient:
    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        token: str = "",
        *,
        timeout_s: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {token}"} if token else {},
            timeout=httpx.Timeout(timeout_s, connect=5.0),
            transport=transport,
        )

    @classmethod
    def from_env(cls) -> AasClient:
        token = os.getenv("AAS_API_TOKEN", "").strip()
        if not token:
            raise SystemExit(
                "AAS_API_TOKEN is not set. Create one on the server with "
                "`uv run python scripts/create_api_token.py --user <name> --name <label>`."
            )
        return cls(
            os.getenv("AAS_BASE_URL", "").strip() or DEFAULT_BASE_URL,
            token,
            timeout_s=float(os.getenv("AAS_TIMEOUT_S", "30")),
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            resp = await self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise ApiError(0, f"{type(exc).__name__}: {exc}") from exc
        if resp.status_code >= 400:
            try:
                body = resp.json()
                # A proxy may answer with a JSON list/string, not FastAPI's {"detail": …}.
                detail = body.get("detail") if isinstance(body, dict) else body
            except ValueError:
                detail = resp.text[:500]
            raise ApiError(resp.status_code, detail, resp.headers.get("Retry-After"))
        if resp.status_code == 204 or not resp.content:
            return None
        try:
            return resp.json()
        except ValueError as exc:  # e.g. an HTML page from a proxy or the wrong host
            raise ApiError(resp.status_code, f"expected JSON, got: {resp.text[:200]}") from exc

    # ── typed endpoints ─────────────────────────────────────────────────────
    async def me(self) -> dict:
        return await self.request("GET", "/api/auth/me")

    async def manifest(self) -> list[dict]:
        return (await self.request("GET", "/api/automations/manifest"))["automations"]

    async def schema(self, job_type: str) -> dict:
        return await self.request("GET", f"/api/automations/{job_type}/schema")

    async def create_job(self, name: str, job_type: str, payload: dict) -> dict:
        return await self.request(
            "POST", "/api/jobs", json={"name": name, "job_type": job_type, "payload": payload}
        )

    async def get_job(self, job_id: int) -> dict:
        return await self.request("GET", f"/api/jobs/{job_id}")

    async def trigger(self, job_id: int) -> dict:
        return await self.request("POST", f"/api/jobs/{job_id}/run")

    async def summary(self, run_id: int, *, log_tail: int = 20, items: int = 10) -> dict:
        return await self.request(
            "GET", f"/api/runs/{run_id}/summary", params={"log_tail": log_tail, "items": items}
        )

    async def cancel(self, run_id: int) -> dict:
        return await self.request("POST", f"/api/runs/{run_id}/cancel")

    async def runs(self, **params: Any) -> list[dict]:
        clean = {k: v for k, v in params.items() if v is not None}
        return await self.request("GET", "/api/runs", params=clean)
