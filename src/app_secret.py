"""``APP_SECRET``: signs session cookies and derives the settings encryption key.

Unset, it falls back to a default that is public (it is in this repository), so
anyone who can reach the server could forge an admin session. That is fine for
local development only — ``LocalOnlyGuard`` therefore refuses every request that
does not come from this machine until a real secret is set. The check is per
request because the app cannot know at startup how it will be reached: uvicorn's
``--host``, a container port mapping or a tunnel are all decided outside it.
"""
import ipaddress
import json
import logging
import os

logger = logging.getLogger(__name__)

DEV_SECRET = "dev-insecure-change-me"
HOW_TO_FIX = (
    "APP_SECRET is not set (or is the public default), so this server only answers "
    "requests from its own machine. Set APP_SECRET in .env to a long random value "
    '(python -c "import secrets; print(secrets.token_urlsafe(48))") and restart.'
)


def get_app_secret() -> str:
    return os.getenv("APP_SECRET", "").strip() or DEV_SECRET


def is_insecure(secret: str) -> bool:
    return secret == DEV_SECRET


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)  # ::ffff:127.0.0.1
    return (mapped or ip).is_loopback


def _host_name(header: str) -> str:
    """The host of a ``Host`` header, without its port: ``[::1]:8000`` → ``::1``."""
    if header.startswith("["):
        return header[1:].partition("]")[0]
    return header.partition(":")[0]


# Added by reverse proxies and tunnels: the request came from somewhere else even
# though the connection (and maybe the rewritten Host) is local.
_FORWARDED = frozenset({b"forwarded", b"x-forwarded-for", b"x-forwarded-host", b"x-real-ip"})


def is_local_request(scope) -> bool:
    """True only when the peer AND the requested host are this machine and no
    proxy forwarded the request. Anything unknown counts as remote."""
    client = scope.get("client")
    if not client or not _is_loopback(client[0]):
        return False
    hosts = []
    for key, value in scope.get("headers") or ():
        if key in _FORWARDED:
            return False
        if key == b"host":
            hosts.append(_host_name(value.decode("latin-1")))
    return len(hosts) == 1 and _is_loopback(hosts[0])


class LocalOnlyGuard:
    """Pure-ASGI middleware (outermost): 503 for every non-local request."""

    def __init__(self, app):
        self.app = app
        self._logged = False

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan" or is_local_request(scope):
            await self.app(scope, receive, send)
            return
        if not self._logged:  # once: a health check would repeat it forever
            self._logged = True
            logger.error("Refused a non-local request. %s", HOW_TO_FIX)
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        body = json.dumps({"detail": HOW_TO_FIX}).encode()
        await send({"type": "http.response.start", "status": 503, "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})
