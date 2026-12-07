"""``aas-mcp``: an MCP server (stdio) over the Agent Auto System REST API.

A pure REST client — it must never import flows, crews, tools, the database or the
models (``tests/unit/test_mcp_isolation.py``). Every safety and permission rule
lives in the FastAPI app; this package only adds conveniences (safe defaults,
waiting, trimming). See doc/mcp-server-design.md.

Run: ``uv run python -m src.mcp_server`` with ``AAS_API_TOKEN`` (and optionally
``AAS_BASE_URL``, default ``http://127.0.0.1:8000``) in the environment.
"""
