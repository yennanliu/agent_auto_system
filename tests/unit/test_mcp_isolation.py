"""The MCP server is a REST client only: importing it must not load the app."""

import subprocess
import sys

FORBIDDEN = ("crewai", "sqlmodel", "sqlalchemy", "playwright", "fastapi")


def test_mcp_server_does_not_import_the_app():
    code = (
        "import sys; import src.mcp_server.server, src.mcp_server.__main__; "
        "print('\\n'.join(sorted(sys.modules)))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         check=True).stdout.split()
    # Any src.* module outside the package itself is app code (settings_store,
    # side_effects, main, …), not just the obvious automation/database layers.
    leaked = [m for m in out
              if (m.startswith("src.") and not m.startswith("src.mcp_server"))
              or m.split(".")[0] in FORBIDDEN]
    assert leaked == [], f"src.mcp_server pulled in app modules: {leaked[:10]}"
