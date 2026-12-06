"""Live smoke test of the aas-mcp server against a RUNNING app.

Drives the real MCP server (in process, over an in-memory MCP session) with a real
HTTP client and your API token: list → describe → (optionally) one HN digest run and
one Greenhouse **dry run** → wait → read. Nothing is ever submitted: the server
forces dry runs for apply types, and the REST guard enforces it.

    uv run python scripts/create_api_token.py --user admin --name smoke
    AAS_API_TOKEN=aas_… uv run python scripts/mcp_smoke.py            # with runs
    AAS_API_TOKEN=aas_… uv run python scripts/mcp_smoke.py --no-run   # read-only

Exit code 1 when a step fails.
"""

import argparse
import asyncio
import json
import os
import sys

from mcp.shared.memory import create_connected_server_and_client_session as connect

from src.mcp_server.client import DEFAULT_BASE_URL, AasClient
from src.mcp_server.server import build_server


async def _call(session, tool, /, **args):
    # `tool` is positional-only: run_automation itself takes a `name` argument.
    res = await session.call_tool(tool, args)
    if res.isError:
        raise RuntimeError(f"{tool}: {res.content[0].text if res.content else '?'}")
    return res.structuredContent


async def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base-url", default=os.getenv("AAS_BASE_URL", DEFAULT_BASE_URL))
    ap.add_argument("--no-run", action="store_true", help="only list/describe (no runs)")
    ap.add_argument("--boards", default="anthropic", help="Greenhouse board for the dry run")
    ap.add_argument("--wait", type=int, default=600, help="max seconds to wait per run")
    ap.add_argument("--resume", default=os.getenv("GREENHOUSE_RESUME_PATH", ""),
                    help="resume PDF/DOCX on the app's host for the Greenhouse dry run "
                         "(default: GREENHOUSE_RESUME_PATH); without one the dry run is skipped")
    args = ap.parse_args(argv)
    token = os.getenv("AAS_API_TOKEN", "").strip()
    if not token:
        print("AAS_API_TOKEN is not set", file=sys.stderr)
        return 1

    client = AasClient(args.base_url, token)
    failures = 0
    try:
        async with connect(build_server(client)._mcp_server) as s:
            autos = (await _call(s, "list_automations"))["items"]
            print(f"✓ list_automations: {len(autos)} automation(s)")
            types = {a["job_type"] for a in autos}
            hn = await _call(s, "describe_automation", job_type="hacker_news_digest")
            print(f"✓ describe_automation: {len(hn['schema']['properties'])} payload field(s)")
            if args.no_run:
                return 0
            plans = [("hacker_news_digest", {"limit": 3})]
            if "greenhouse_apply" in types and not args.resume:
                print("- greenhouse_apply: skipped (no --resume / GREENHOUSE_RESUME_PATH; "
                      "the flow fails without a resume file)")
            elif "greenhouse_apply" in types:
                plans.append(("greenhouse_apply", {
                    "boards": args.boards, "keywords": "engineer", "first_name": "Smoke",
                    "last_name": "Test", "email": "smoke@example.com", "max_applications": 1,
                    "resume_path": args.resume,
                    "dry_run": False,  # the MCP server must force this back to True
                }))
            for job_type, payload in plans:
                try:
                    started = await _call(s, "run_automation", job_type=job_type,
                                          payload=payload, name=f"mcp smoke: {job_type}")
                    summary = await _call(s, "wait_for_run", run_id=started["run_id"],
                                          timeout_s=args.wait)
                    q = summary["quality"]
                    ok = summary["status"] == "success" and q["validation_passed"]
                    if job_type == "greenhouse_apply" and not summary["safe_mode"]:
                        ok = False
                        print("✗ greenhouse_apply ran outside safe mode!", file=sys.stderr)
                    mark = "✓" if ok else "✗"
                    print(f"{mark} {job_type}: run #{started['run_id']} {summary['status']}"
                          f" validation_passed={q['validation_passed']} eval={q['eval_score']}"
                          f" safe_mode={summary['safe_mode']}"
                          f"{' (timed out)' if summary['timed_out'] else ''}")
                    print("   " + json.dumps(summary["result"].get("counts", {})))
                    failures += 0 if ok else 1
                except RuntimeError as exc:
                    print(f"✗ {exc}", file=sys.stderr)
                    failures += 1
    except RuntimeError as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 1
    finally:
        await client.aclose()
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
