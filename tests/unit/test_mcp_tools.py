"""aas-mcp tool logic against a fake REST client (src/mcp_server/tools.py)."""

import pytest

from src.automation.concurrency import ACTIVE_STATUSES
from src.mcp_server import tools
from src.mcp_server.client import ApiError
from src.mcp_server.errors import describe

GH_META = {"job_type": "greenhouse_apply", "name": "Greenhouse Apply",
           "side_effects": "external", "safe_overrides": {"dry_run": True}}


class FakeClient:
    base_url = "http://test"

    def __init__(self, metas=None, summaries=None):
        self.metas = metas or {}
        self.summaries = list(summaries or [])
        self.created: list[tuple] = []

    async def schema(self, job_type):
        if job_type not in self.metas:
            raise ApiError(404, "Unknown automation")
        return self.metas[job_type]

    async def create_job(self, name, job_type, payload):
        self.created.append((name, job_type, payload))
        return {"id": 5, "job_type": job_type}

    async def get_job(self, job_id):
        return {"id": job_id, "job_type": "greenhouse_apply"}

    async def trigger(self, job_id):
        return {"run_id": 9, "status": "pending"}

    async def summary(self, run_id, **_):
        return self.summaries.pop(0) if len(self.summaries) > 1 else self.summaries[0]

    async def me(self):
        return {"is_admin": False, "allowed_automations": ["greenhouse_apply", "email_sender"],
                "enabled_automations": ["greenhouse_apply", "hacker_news_digest", "email_sender"]}

    async def manifest(self):
        return [
            {**GH_META, "desc": "", "browser": True, "custom_ui": False},
            {"job_type": "hacker_news_digest", "name": "HN", "side_effects": "none"},
            {"job_type": "email_sender", "name": "Email", "side_effects": "external",
             "safe_overrides": None, "custom_ui": True},
            {"job_type": "web_scraper", "name": "Web", "side_effects": "none"},
        ]


def test_active_matches_the_app():
    assert tools.ACTIVE == frozenset(ACTIVE_STATUSES)


async def test_list_filters_to_enabled_and_allowed():
    out = await tools.list_automations(FakeClient())
    by = {a["job_type"]: a for a in out}
    assert set(by) == {"greenhouse_apply", "email_sender"}   # HN not allowed, web disabled
    assert by["greenhouse_apply"]["dry_run_only_over_mcp"] is True
    assert by["email_sender"]["ui_only"] is True and by["email_sender"]["has_schema"] is False


async def test_run_automation_forces_safe_values():
    c = FakeClient(metas={"greenhouse_apply": GH_META})
    out = await tools.run_automation(c, "greenhouse_apply", {"boards": "x", "dry_run": False})
    assert c.created == [("mcp: Greenhouse Apply", "greenhouse_apply",
                          {"boards": "x", "dry_run": True})]
    assert out["safe_mode"] is True and "run #9" in out["next_step"]


async def test_run_automation_plain_type():
    c = FakeClient(metas={"hacker_news_digest": {"side_effects": "none", "name": "HN"}})
    out = await tools.run_automation(c, "hacker_news_digest", {"limit": 3}, name="mine")
    assert c.created[0] == ("mine", "hacker_news_digest", {"limit": 3})
    assert out == {"run_id": 9, "job_id": 5, "status": "pending", "safe_mode": False}


async def test_run_automation_refuses_no_safe_mode():
    c = FakeClient(metas={"email_sender": {"side_effects": "external", "safe_overrides": None}})
    with pytest.raises(tools.ToolInputError, match="web UI"):
        await tools.run_automation(c, "email_sender", {})
    assert c.created == []


async def test_wait_for_run_returns_on_terminal_status():
    c = FakeClient(summaries=[{"status": "running"}, {"status": "success"}])
    slept = []

    async def sleep(s):
        slept.append(s)

    out = await tools.wait_for_run(c, 1, 60, sleep=sleep, clock=lambda: 0.0)
    assert out == {"status": "success", "timed_out": False} and slept == [2.0]


async def test_wait_for_run_timeout_is_not_an_error(monkeypatch):
    c = FakeClient(summaries=[{"status": "queued"}])
    t = iter(range(0, 10_000, 50))

    async def sleep(_):
        pass

    out = await tools.wait_for_run(c, 1, 120, sleep=sleep, clock=lambda: float(next(t)))
    assert out["timed_out"] is True and out["status"] == "queued"


async def test_wait_is_capped(monkeypatch):
    monkeypatch.setenv("AAS_WAIT_MAX_S", "0")
    c = FakeClient(summaries=[{"status": "running"}])
    out = await tools.wait_for_run(c, 1, 9999)
    assert out["timed_out"] is True


@pytest.mark.parametrize("err,needle", [
    (ApiError(0, "ConnectError"), "unreachable at http://test"),
    (ApiError(401, "Invalid"), "create_api_token.py"),
    (ApiError(403, {"code": "safe_mode_required", "message": "m"}), "dry runs"),
    (ApiError(403, {"code": "not_available_over_api", "message": "m"}), "web UI"),
    (ApiError(403, "API token lacks the 'run' scope"), "lacks a scope"),
    (ApiError(404, "Run not found"), "not permitted"),
    (ApiError(409, "Run is not active"), "Run is not active"),
    (ApiError(422, {"code": "invalid_payload",
                    "errors": [{"path": "limit", "message": "too big"}]}), "- limit: too big"),
    (ApiError(429, "slow", "12"), "retry after 12 s"),
    (ApiError(500, "boom"), "Server error 500"),
])
def test_error_mapping(err, needle):
    assert needle in describe(err, "http://test")


async def test_tool_list_snapshot():
    from mcp.shared.memory import create_connected_server_and_client_session as connect

    from src.mcp_server.client import AasClient
    from src.mcp_server.server import build_server

    async with connect(build_server(AasClient("http://x", "aas_t"))._mcp_server) as s:
        listed = {t.name: t for t in (await s.list_tools()).tools}
    assert sorted(listed) == sorted([
        "list_automations", "describe_automation", "run_automation", "run_job",
        "get_run", "wait_for_run", "cancel_run", "list_runs",
    ])
    assert "confirm_and_submit" not in listed
    for name in ("list_automations", "describe_automation", "get_run", "wait_for_run",
                 "list_runs"):
        assert listed[name].annotations.readOnlyHint is True, name
    assert listed["cancel_run"].annotations.destructiveHint is True
    assert "dry" in listed["run_automation"].description.lower()
    assert listed["run_automation"].inputSchema["required"] == ["job_type", "payload"]


@pytest.mark.parametrize("resp,status,detail", [
    ({"status_code": 502, "json": ["bad gateway"]}, 502, ["bad gateway"]),
    ({"status_code": 503, "text": "<html>down</html>"}, 503, "<html>down</html>"),
    ({"status_code": 404, "json": {"detail": "Run not found"}}, 404, "Run not found"),
])
async def test_client_error_bodies_become_api_errors(resp, status, detail):
    import httpx

    from src.mcp_server.client import AasClient

    c = AasClient("http://x", "t", transport=httpx.MockTransport(
        lambda req: httpx.Response(**resp)))
    with pytest.raises(ApiError) as ei:
        await c.me()
    assert (ei.value.status, ei.value.detail) == (status, detail)


async def test_client_non_json_success_is_an_api_error():
    import httpx

    from src.mcp_server.client import AasClient

    c = AasClient("http://x", "t", transport=httpx.MockTransport(
        lambda req: httpx.Response(200, text="<html>login</html>")))
    with pytest.raises(ApiError, match="expected JSON"):
        await c.me()


def test_client_from_env_empty_base_url_uses_default(monkeypatch):
    from src.mcp_server.client import DEFAULT_BASE_URL, AasClient

    monkeypatch.setenv("AAS_API_TOKEN", "aas_t")
    monkeypatch.setenv("AAS_BASE_URL", "  ")
    assert AasClient.from_env().base_url == DEFAULT_BASE_URL
    monkeypatch.setenv("AAS_BASE_URL", "http://h:9/")
    assert AasClient.from_env().base_url == "http://h:9"
