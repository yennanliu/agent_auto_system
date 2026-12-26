from datetime import UTC, datetime

from sqlmodel import Field, SQLModel


class User(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    username: str = Field(index=True, unique=True)
    password_hash: str | None = None  # None for SSO-only accounts (no password login)
    email: str | None = Field(default=None, index=True)  # verified email, when known
    oauth_provider: str | None = None  # "google" | "github" for SSO accounts
    oauth_sub: str | None = None  # provider's stable subject id (unique per provider)
    is_admin: bool = False
    is_active: bool = True
    allowed_automations: str = "[]"  # JSON list of job_type; "*" = all
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    last_login_at: datetime | None = None


class CustomAutomation(SQLModel, table=True):
    """An admin-authored, no-code automation (Phase 3G of the extensibility RFC).

    Runs as a single LLM agent with **no tools** — it transforms the declared
    text inputs into a JSON result per ``instructions``. The job type is
    ``custom:<slug>``. Everything flows through the normal harness (validate /
    evaluate / retry / cost). See doc/automation-extensibility-design.md §8.
    """

    id: int | None = Field(default=None, primary_key=True)
    slug: str = Field(index=True, unique=True)  # job_type == f"custom:{slug}"
    name: str
    icon: str = "✨"
    description: str = ""
    instructions: str  # the agent's task (what to produce from the inputs)
    output_hint: str = ""  # expected_output description for the judge + agent
    fields_json: str = "[]"  # JSON list of {name, label, type}
    temperature: float = 0.3
    enabled: bool = True
    created_by: int | None = Field(default=None, foreign_key="user.id")
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class Setting(SQLModel, table=True):
    key: str = Field(primary_key=True)  # e.g. "llm_key:openai", "enabled_automations"
    value: str  # JSON string; API-key values are Fernet-encrypted
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class Job(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    name: str
    job_type: str = "google_form_fill"
    payload: str  # JSON string
    schedule: str | None = None  # cron expression, e.g. "0 8 * * *"; None = manual only
    created_by: int | None = Field(default=None, foreign_key="user.id")  # owner (scheduled-run attribution)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    # "ui" (browser session) | "api" (created with a personal API token, e.g. by the MCP
    # server). API jobs are hidden from GET /api/jobs unless include_api=1.
    source: str = Field(default="ui", sa_column_kwargs={"server_default": "ui"})


class ApiToken(SQLModel, table=True):
    """A personal API token (``Authorization: Bearer aas_…``) — see src/api_tokens.py.

    Only the sha256 of the token is stored; the plain value is shown once at creation.
    A token never has more rights than its user; ``scopes`` narrow it further.
    """

    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    name: str
    token_hash: str = Field(index=True, unique=True)
    prefix: str  # first chars of the plain token, to recognise it in lists/logs
    scopes: str = "[]"  # JSON list, subset of api_tokens.SCOPES
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    last_used_at: datetime | None = None
    expires_at: datetime | None = None
    revoked_at: datetime | None = None


class Run(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    job_id: int = Field(foreign_key="job.id", index=True)
    user_id: int | None = Field(default=None, foreign_key="user.id", index=True)  # who triggered it
    status: str = Field(default="pending", index=True)  # pending | queued | running | success | failed
    result: str | None = None  # JSON string
    log: str | None = None  # JSON array of {ts, msg} progress entries
    started_at: datetime = Field(default_factory=lambda: datetime.now(UTC), index=True)
    finished_at: datetime | None = None
    # Harness fields
    llm_provider: str | None = None
    llm_model: str | None = None            # model requested (before fallback)
    served_model: str | None = None         # model that actually produced the result
    fallback_used: bool = False             # a cross-model fallback fired
    models_attempted: int = 1               # distinct models tried before success
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    retry_count: int = 0
    duration_secs: float | None = None      # wall-clock; stored to enable p50/p95
    # Quality gate (validator.py) outcome
    validation_passed: bool | None = None   # None = validation never ran (hard error)
    validation_reason: str | None = None    # why it failed the gate
    # Evaluation fields (LLM-as-judge quality score; informational only)
    eval_score: float | None = None        # 0-100 quality score
    eval_confidence: float | None = None    # 0-1 confidence in the score
    eval_notes: str | None = None           # short rationale
    eval_method: str | None = None          # "llm" | "heuristic"
    # Resumable runs (src/automation/checkpoint.py, resume.py)
    checkpoint: str | None = None           # JSON {step_key: data}; cleared when the run ends
    resume_count: int = 0                   # times re-launched after a restart (capped)
    # Audit: how the run was started. "manual" (UI) | "schedule" | "api" (API token)
    trigger: str = Field(default="manual", sa_column_kwargs={"server_default": "manual"})
    api_token_id: int | None = Field(default=None, foreign_key="apitoken.id")


class CanaryResult(SQLModel, table=True):
    """One read-only scraper drift probe (E7) — see src/automation/canary.py."""

    id: int | None = Field(default=None, primary_key=True)
    job_type: str = Field(index=True)
    # ok | failed | session_expired | skipped_no_session | error
    status: str
    detail: str = ""
    duration_ms: int = 0
    alert: str | None = None  # failing | failure_rate | recovered, when this probe raised one
    checked_at: datetime = Field(default_factory=lambda: datetime.now(UTC), index=True)


class Application(SQLModel, table=True):
    """One posting on one channel, and how far applying to it got (issue #208).

    A **read model**: rows are derived from run results and the per-site ledger
    files by ``src/jobapply/tracker.py``. The ledgers stay the only thing an apply
    tool consults before submitting — nothing here decides whether to apply.
    """

    id: int | None = Field(default=None, primary_key=True)
    channel: str = Field(index=True)        # job_type that reached it, e.g. "ats_apply"
    # Normalised "company|title" — the same posting has the same key on every channel
    # (and so do two openings of one role in different cities: not unique).
    posting_key: str = Field(index=True)
    company: str = ""
    title: str = ""
    location: str = ""
    url: str = ""
    # The site's own job id (a result's job_id, the last part of a ledger key). What
    # makes a row one job: tracker.py matches on it before posting_key.
    ext_ref: str = Field(default="", index=True)
    # applied | pending | drafted | manual | needs_answer | failed | dry_run
    status: str = Field(index=True)
    reason: str = ""                        # why it is not "applied" (unanswered questions, error…)
    run_id: int | None = Field(default=None, foreign_key="run.id")  # last run that changed it
    user_id: int | None = Field(default=None, foreign_key="user.id", index=True)
    applied_at: datetime | None = None      # when it became applied / pending / drafted
    first_seen_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC), index=True)
