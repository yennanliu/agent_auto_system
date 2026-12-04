"""The MCP server is a REST client only: importing it must not load the app."""

import subprocess
import sys

FORBIDDEN = ("src.automation", "src.database", "src.models", "src.routers", "src.auth",
             "crewai", "sqlmodel", "playwright")


def test_mcp_server_does_not_import_the_app():
    code = (
        "import sys; import src.mcp_server.server; "
        "print('\\n'.join(sorted(sys.modules)))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         check=True).stdout.split()
    leaked = [m for m in out if m.startswith(FORBIDDEN)]
    assert leaked == [], f"src.mcp_server pulled in app modules: {leaked[:10]}"
