"""The safe-mode guard for API-token requests (doc/mcp-server-design.md §4.4.1).

v1 rule: a request authenticated with an API token may only start runs that cannot
act on the outside world. For a ``side_effects="external"`` automation that means
every ``safe_overrides`` value must be **explicitly present** in the payload (e.g.
``dry_run: true``) — a flow default does not count, because defaults can change.
External types without a safe mode (``email_sender``, ``google_form_fill``) are
refused outright. ``pipeline`` is checked step by step.

Browser-session requests are not affected. A token the owner created with the
``run:external`` scope is not checked here either (``api_tokens.may_submit``,
applied by the routers): that scope is the explicit grant of real submits.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from src.automation import spec

SAFE_MODE_REQUIRED = "safe_mode_required"
NOT_AVAILABLE = "not_available_over_api"


@dataclass(frozen=True)
class Decision:
    allowed: bool
    code: str = ""
    reason: str = ""


ALLOW = Decision(True)


def _is_safe(overrides: dict, payload: dict) -> bool:
    # Strict equality *and* type: "true" or 1 is not a safe True.
    return all(
        k in payload and type(payload[k]) is type(v) and payload[k] == v
        for k, v in overrides.items()
    )


def decide(job_type: str, payload: Any, *, _depth: int = 0) -> Decision:
    """Whether an API-token request may run ``job_type`` with ``payload``."""
    if job_type == "pipeline":
        steps = payload.get("steps") if isinstance(payload, dict) else None
        if _depth > 3:
            return Decision(False, NOT_AVAILABLE, "pipelines nested too deep")
        for i, step in enumerate(steps or []):
            if not isinstance(step, dict):
                continue
            d = decide(step.get("job_type", ""), step.get("payload") or {}, _depth=_depth + 1)
            if not d.allowed:
                return Decision(False, d.code, f"pipeline step {i + 1}: {d.reason}")
        return ALLOW

    s = spec.REGISTRY.get(job_type)
    if s is None or s.side_effects != "external":
        return ALLOW
    if s.safe_overrides is None:
        return Decision(
            False, NOT_AVAILABLE,
            f"'{job_type}' has no dry-run mode, so it can only be run from the web UI",
        )
    if isinstance(payload, dict) and _is_safe(s.safe_overrides, payload):
        return ALLOW
    wanted = ", ".join(f"{k}={v!r}" for k, v in s.safe_overrides.items())
    return Decision(
        False, SAFE_MODE_REQUIRED,
        f"API runs of '{job_type}' must be dry runs: set {wanted} explicitly. "
        "Submit for real from the web UI, or with a token that has the run:external scope.",
    )


def is_safe_mode(job_type: str, payload: Any) -> bool:
    """True when ``job_type`` is external and ``payload`` carries its safe values."""
    s = spec.REGISTRY.get(job_type)
    if s is None or s.side_effects != "external" or s.safe_overrides is None:
        return False
    return isinstance(payload, dict) and _is_safe(s.safe_overrides, payload)
