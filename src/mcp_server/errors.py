"""REST errors → short, actionable MCP tool-error text (design §6.1)."""

from __future__ import annotations

from typing import Any

from src.mcp_server.client import ApiError


def _detail_text(detail: Any) -> str:
    if isinstance(detail, dict):
        return str(detail.get("message") or detail.get("code") or detail)
    return str(detail or "")


def describe(err: ApiError, base_url: str = "") -> str:
    d = err.detail
    code = d.get("code") if isinstance(d, dict) else None
    if err.status == 0:
        return f"Agent Auto System unreachable at {base_url or 'the server'}: is it running? ({d})"
    if err.status == 401:
        return ("API token invalid, expired or revoked (or API tokens are disabled). Create a "
                "new one with scripts/create_api_token.py and update AAS_API_TOKEN.")
    if err.status == 403 and code == "safe_mode_required":
        return ("This would perform a real action (submit / bid). Over MCP these automations "
                "only run as dry runs; the user submits for real from the web UI. "
                + _detail_text(d))
    if err.status == 403 and code == "not_available_over_api":
        return "This automation has no dry-run mode and can only be run from the web UI."
    if err.status == 403 and "scope" in _detail_text(d):
        return f"The API token lacks a scope: {_detail_text(d)}"
    if err.status in (403, 404):
        return "Unknown automation, run or job, or not permitted for this user."
    if err.status == 409:
        return f"Conflict: {_detail_text(d)}"
    if err.status == 422:
        if code == "invalid_payload" and isinstance(d, dict):
            lines = [f"- {e.get('path')}: {e.get('message')}" for e in d.get("errors", [])]
            return ("The payload does not match the automation's schema "
                    "(see describe_automation):\n" + "\n".join(lines))
        return f"Invalid request: {_detail_text(d)}"
    if err.status == 429:
        return f"Rate limited: too many runs for this token; retry after {err.retry_after or '?'} s."
    return f"Server error {err.status}: {_detail_text(d)[:300]}"
