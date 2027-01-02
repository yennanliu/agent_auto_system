"""
Platform-neutral core shared by the ATS auto-apply tools (Phase 0 of
``doc/job-platforms-automation-plan.md``).

Moved out of ``greenhouse_apply_tool.py`` unchanged in behaviour, so every ATS
adapter (Greenhouse today; Lever / Ashby / Workable / SmartRecruiters next)
answers forms by the same rules. An adapter only has to:

  1. discover jobs                 → ``[{..., "title", "location", "url"}]``
  2. turn its form into questions  → ``[Question(key, label, kind, required, options)]``
  3. fill the planned answers into the page and submit.

Everything between 2 and 3 — profile / rule answers, option matching, the
sponsorship-vs-authorization split, spoken / programming languages, the
optional LLM ``answer_fn`` for required questions, and the "skip the job
rather than guess a required answer" policy — lives here, along with the
title / location matcher, the local "already applied" ledger, profile-field
parsing and the stealth browser helpers.

The answer-planning half is pure (no I/O) and unit-tested.

The code lives in ``src/jobapply/core/`` (``asked``, ``matching``, ``options``, ``geo``, ``rules``,
``planning``, ``profile``, ``ledger``, ``browser``); this module re-exports all of it so
existing imports keep working. New code should import from ``core`` directly.
"""
from src.jobapply.core.asked import asked_text, saved_answer, saved_answers  # noqa: F401
from src.jobapply.core.browser import (  # noqa: F401
    STEALTH_ARGS,
    STEALTH_IGNORE,
    captcha_challenge,
    captcha_wait_s,
    close_quietly,
    first_visible,
    headless_run,
    launch_browser,
    noop,
    off_loop,
    page_alive,
    save_evidence,
    url_path_has,
    visible_text,
    wait_for_code,
    wait_for_human,
)
from src.jobapply.core.geo import (  # noqa: F401
    _ANYWHERE,
    _CITIES,
    _COUNTRIES,
    _US_STATE,
    countries_in,
    job_countries,
)
from src.jobapply.core.ledger import (  # noqa: F401
    _LEDGER_LOCK,
    CLAIM_TTL_SECS,
    LedgerClaim,
    _claim_is_live,
    _DryRunClaim,
    _locked,
    _now,
    _write_ledger,
    ledger_claim,
    ledger_entry_blocks,
    load_ledger,
    record_applied,
)
from src.jobapply.core.matching import (  # noqa: F401
    _PERMANENT,
    _SCOPE_ALIASES,
    _SCOPE_ANYWHERE,
    _TITLE_TYPES,
    _TYPE_INPUT,
    _TYPE_RULES,
    EMPLOYMENT_TYPES,
    NO_FILTER,
    ROLE_ALIASES,
    ListingFilter,
    expand_keywords,
    interleave,
    match_title,
    normalize_job_types,
    parse_employment_types,
    phrase_in,
    scope_matches,
    split_list,
    title_excluded,
)
from src.jobapply.core.options import (  # noqa: F401
    _AGREE_RE,
    _AMOUNT_RE,
    _CURRENCIES,
    _DECLINE_RE,
    _DEGREE_LEVELS,
    _LOWER_RE,
    _MONTH_RE,
    _PAY_FILLER_RE,
    _SOURCE_PREFS,
    _UPPER_RE,
    _UPPER_STRICT_RE,
    _YEAR_RE,
    _currency,
    _period,
    amounts,
    degree_level,
    degree_option,
    match_option,
    pay_option,
    range_option,
    years_option,
    yes_no,
)
from src.jobapply.core.planning import (  # noqa: F401
    _AUTH_BASIS_Q,
    _LOCATED_OR_RELOCATE_Q,
    _NEEDS_SPONSOR_OPT,
    _NO_SPONSOR_OPT,
    _PLAIN_YES_NO,
    _YES_NO_Q,
    DEMOGRAPHIC_RE,
    Question,
    QuestionKind,
    _located_or_relocate_option,
    answer_question,
    call_answer_fn,
    decline_option,
    plan_questions,
    to_option,
    to_options,
)
from src.jobapply.core.profile import (  # noqa: F401
    _MONTHS,
    _NOTICE_RE,
    _OTHER_DATE_Q,
    _STANDARD_LABELS,
    _START_DATE_Q,
    DEFAULT_ANSWERS_PATH,
    build_profile,
    date_answer,
    default_answers,
    parse_amount,
    parse_extra_answers,
    parse_start,
    parse_years,
    standard_for_label,
    standard_value,
    start_date_from_notice,
    with_job_location,
)
from src.jobapply.core.rules import (  # noqa: F401
    _CONTENT_Q,
    _LEGAL_SUFFIX,
    _LEVEL_RE,
    _LOCATED_IN_JOB_Q,
    _NUM_WORDS,
    _OR_ENGAGED,
    _PRIOR_AT,
    _PROGRAMMING_Q,
    _RESIDENCE_Q,
    _SPOKEN,
    _UNKNOWN,
    _URL_SITES,
    _URL_WORDS,
    _US_TARGET,
    _YEARS_GENERIC,
    _YEARS_Q,
    _authorized_for,
    _home_countries,
    _language_options,
    _norm,
    _prior_employment,
    _profile_answer,
    _programming_options,
    _skill_specific,
    _spoken_key,
    _sponsor_free,
    _years_required,
    bare_number,
    clean_company_name,
    company_names,
    company_site_option,
    company_source_option,
    home_country,
    location_parts,
    profile_url_field,
    rule_answer,
    source_option,
)
