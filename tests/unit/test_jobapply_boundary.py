"""The job-application package has an explicit boundary with the platform.

``src/jobapply`` (apply tools, ATS adapters, résumé tailoring, their flows and
crews) may import the platform only through ``ALLOWED_OUTBOUND``; the platform
may import ``src.jobapply`` only from ``ALLOWED_INBOUND``. Growing either list is
a deliberate edit here, not a side effect of a new import.
"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src"
PKG = SRC / "jobapply"

# Platform modules job-application code may depend on.
ALLOWED_OUTBOUND = {
    "src.automation.progress",          # run log + cancellation checkpoint
    "src.automation.human_code",        # the e-mailed code a person sends to a waiting run
    "src.automation.flows.base",        # BaseFlow / _run_crew
    "src.automation.flows.utils",       # LLM-output parsing helpers
    "src.automation.browser_session",   # storage-state / profile paths
    "src.automation.harness.provider",  # LLM resolution
    "src.http_status",                  # statuses that mean "refused for now"
    "src.settings_store",               # encrypted Workday password
    # tracker.py — the applications read model
    "src.models",
    "src.database",
    "src.automation.spec",              # which job types carry the result hook
    # Debt: ats_paste borrows the email reject rules from email_collect.
    "src.automation.tools.tw_association_tool",
}

# Platform files that may import src.jobapply. spec.py names it only by string
# (flow_module / result_hook).
ALLOWED_INBOUND = {
    "automation/browser_session.py",    # per-site "logged out?" checks
    "automation/harness/evalset.py",    # freelancer_bids eval fixture
    "routers/applications.py",          # serves the applications read model
    "routers/resume_reports.py",        # résumé diff + PDF for the Résumés page
}


def _imports(path: Path) -> set[str]:
    """Every ``src.*`` module a file imports, at any nesting depth."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(a.name for a in node.names if a.name.startswith("src."))
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            if node.module == "src" or node.module.startswith("src."):
                # ``from src.pkg import mod`` may name a submodule: record both forms.
                found.add(node.module)
                found.update(f"{node.module}.{a.name}" for a in node.names)
    return found


def _is_under(module: str, allowed: set[str]) -> bool:
    return any(module == a or module.startswith(a + ".") or a.startswith(module + ".")
               for a in allowed)


def test_jobapply_imports_only_the_declared_platform_surface():
    leaks = []
    for path in sorted(PKG.rglob("*.py")):
        for module in sorted(_imports(path)):
            if module.startswith("src.jobapply"):
                continue
            if not _is_under(module, ALLOWED_OUTBOUND):
                leaks.append(f"{path.relative_to(SRC)} -> {module}")
    assert leaks == [], "src.jobapply imports undeclared platform modules:\n" + "\n".join(leaks)


def test_platform_imports_jobapply_only_from_declared_files():
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel.startswith("jobapply/") or rel in ALLOWED_INBOUND:
            continue
        if any(m.startswith("src.jobapply") for m in _imports(path)):
            offenders.append(rel)
    assert offenders == [], f"platform files importing src.jobapply: {offenders}"


def test_allowlists_are_not_stale():
    """An entry nobody uses any more should be removed, so the lists stay honest."""
    used = {m for p in PKG.rglob("*.py") for m in _imports(p) if not m.startswith("src.jobapply")}
    unused = sorted(a for a in ALLOWED_OUTBOUND if not _is_under(a, used))
    assert unused == [], f"ALLOWED_OUTBOUND entries no longer imported: {unused}"
    missing = sorted(f for f in ALLOWED_INBOUND
                     if not any(m.startswith("src.jobapply") for m in _imports(SRC / f)))
    assert missing == [], f"ALLOWED_INBOUND files no longer import src.jobapply: {missing}"
