"""A refused or failed read is never reported as a fact about the board.

The behaviour tests run over every registered adapter, so a new one is covered the
day it is added. The source checks at the end name the function to use instead.
"""
import ast
import datetime
import json
from pathlib import Path

import httpx
import pytest

from src.http_status import TRANSIENT_STATUSES
from src.jobapply.core.board import BoardMissing, board_response
from src.jobapply.tools import ats_apply_tool as ats
from src.jobapply.tools import ats_resolver
from src.jobapply.tools.ats_router import BoardRef
from src.jobapply.tools.ats_workday import WorkdayAdapter
from src.jobapply.tools.greenhouse_board import discover_jobs

ROOT = Path(__file__).resolve().parents[2]
ADAPTERS = {**ats._adapters(), "workday": WorkdayAdapter(sleep=lambda _s: None)}
# Its API answers an unknown company with an empty list, so it can never say "missing".
NEVER_SAYS_MISSING = {"smartrecruiters"}


def _client(status: int | None) -> httpx.Client:
    """A client whose every request gets ``status``, or times out when None."""
    def handle(request):
        if status is None:
            raise httpx.ConnectTimeout("timed out", request=request)
        return httpx.Response(status, text="<html>", headers={"content-type": "text/html"})
    return httpx.Client(transport=httpx.MockTransport(handle))


def _ref(platform: str) -> BoardRef:
    return BoardRef(platform, "acme.wd1/Search" if platform == "workday" else "acme")


@pytest.mark.parametrize("status", [429, 500, 503, None])
@pytest.mark.parametrize("platform", sorted(ADAPTERS))
def test_a_failed_listing_is_not_a_missing_board(platform, status):
    with pytest.raises(Exception) as err:
        ADAPTERS[platform].discover(_client(status), _ref(platform))
    assert not isinstance(err.value, BoardMissing) and "no such" not in str(err.value)


@pytest.mark.parametrize("platform", sorted(set(ADAPTERS) - NEVER_SAYS_MISSING))
def test_an_unknown_board_is_reported_as_missing(platform):
    with pytest.raises(BoardMissing, match="no such"):
        ADAPTERS[platform].discover(_client(404), _ref(platform))


def test_greenhouse_apply_tells_the_two_apart():
    for status, missing in ((404, True), (503, False)):
        warnings: list[str] = []
        discover_jobs(_client(status), ["acme"], [], [], lambda _m: None, warnings)
        assert ("no such Greenhouse board" in warnings[0]) is missing, warnings


def test_board_response_returns_a_usable_answer():
    request = httpx.Request("GET", "https://x")
    ok = httpx.Response(200, request=request)
    assert board_response(ok, "Acme board") is ok
    with pytest.raises(httpx.HTTPStatusError):
        board_response(httpx.Response(403, request=request), "Acme board")


# ── the callers that act on it ───────────────────────────────────────────────

def _resolve(tmp_path, status):
    path = tmp_path / "resolver.json"
    lead = {"source": "himalayas", "company": "Acme", "title": "Engineer", "url": "https://b.example/acme",
            "source_url": "https://b.example/acme", "email": ""}
    ats_resolver.resolve_employers(_client(status), [lead], ADAPTERS, ats.discover_with_hint,
                                   cache_path=str(path), board_cache_paths=(), sleep=lambda _s: None,
                                   today=datetime.date(2026, 12, 28))
    return json.loads(path.read_text()) if path.exists() else {}


def test_the_resolver_remembers_a_miss_only_when_the_boards_said_so(tmp_path):
    """An outage used to be cached as "Acme has no board" for 30 days."""
    assert "acme" not in _resolve(tmp_path / "down", 503)
    assert "acme" not in _resolve(tmp_path / "timeout", None)
    assert _resolve(tmp_path / "unknown", 404)["acme"]["platform"] is None


def test_a_failed_job_lookup_is_not_reported_as_a_closed_job():
    class Adapter(ats.Adapter):
        platform = label = "ashby"

        def discover(self, client, ref):
            return []

        def listed_job_id(self, client, ref, jobs):
            raise RuntimeError("HTTP 503")

    warnings: list[str] = []
    ats._discover(None, [BoardRef("ashby", "acme", "j1")], {"ashby": Adapter()}, [], [],
                     lambda _m: None, warnings)
    assert "HTTP 503" in warnings[0] and "closed" not in warnings[0]


# ── one way to say it ────────────────────────────────────────────────────────

def _offences(source: str) -> list[tuple[int, str]]:
    out = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call) \
                and ast.unparse(node.exc.func) != "BoardMissing" \
                and any(isinstance(n, ast.Constant) and str(n.value).startswith("no such")
                        for a in node.exc.args for n in ast.walk(a)):
            out.append((node.lineno, "raise it with src.jobapply.core.board.board_response(resp, name)"))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == "startswith" and node.args \
                and isinstance(node.args[0], ast.Constant) and str(node.args[0].value).startswith("no such"):
            out.append((node.lineno, "catch src.jobapply.core.board.BoardMissing, not its message"))
        elif isinstance(node, (ast.Set, ast.Tuple, ast.List)) \
                and {403, 429} <= {e.value for e in node.elts if isinstance(e, ast.Constant)}:
            out.append((node.lineno, "use src.http_status.TRANSIENT_STATUSES"))
    return out


def test_failures_are_classified_in_one_place():
    owners = {ROOT / "src/http_status.py", ROOT / "src/jobapply/core/board.py"}
    found = [f"{path.relative_to(ROOT)}:{line}: {fix}"
             for top in ("src", "scripts") for path in sorted((ROOT / top).rglob("*.py"))
             if path not in owners
             for line, fix in _offences(path.read_text(encoding="utf-8"))]
    assert not found, "a failed read must not be classified by hand:\n" + "\n".join(found)
    assert {403, 429} <= TRANSIENT_STATUSES
