"""
Strip login credentials from text before a run stores or sends it.

A Playwright request error carries its whole call log, request headers included.
On 2026-12-29 one such error put the live LinkedIn session cookie into a run's
warnings, and from there into the database, the run log and the Langfuse trace.
Everything a run writes passes through ``append_log`` or the executor's result,
so both call ``redact`` rather than trusting each tool to trim its exceptions.
"""
import re
from typing import Any

MASK = "<redacted>"

# A header on a line of its own, as Playwright ("    - cookie: …") and raw HTTP
# dumps print it. Anchored to the line start so prose is left alone.
_HEADER = re.compile(
    r"^([ \t]*(?:-[ \t]*)?(?:set-cookie|cookie|(?:proxy-)?authorization|(?:x-)?csrf-token"
    r"|x-xsrf-token|x-api-key)[ \t]*:[ \t]*)[^\r\n]+",
    re.IGNORECASE | re.MULTILINE)
# The same secrets once the line breaks are gone, or quoted on their own.
_COOKIE = re.compile(r"\b(li_at|li_rm|JSESSIONID|sessionid|session)=(\"[^\"]*\"|[^\s;,\"']{8,})",
                     re.IGNORECASE)
_BEARER = re.compile(r"\b(Bearer)\s+[\w.~+/=-]{16,}", re.IGNORECASE)


def redact_text(text: str) -> str:
    text = _HEADER.sub(rf"\g<1>{MASK}", text)
    text = _COOKIE.sub(rf"\g<1>={MASK}", text)
    return _BEARER.sub(rf"\g<1> {MASK}", text)


def redact(value: Any) -> Any:
    """``value`` with credentials masked in every string, however deeply nested."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value
