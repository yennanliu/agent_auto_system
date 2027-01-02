"""Proposal drafts: AI-tailored proposals for job posts the user pastes in.

For freelance sites whose terms forbid bots and scrapers (e.g. Contra), or that
have no usable API. The user copies the job posts they are interested in; this
flow never touches the site. For each post the LLM optionally judges relevance
(``task_filter``) and then drafts a proposal from the user's own
``candidate_background``, or declines when the background doesn't fit. The user
reviews each draft and submits it on the site themselves, so nothing here acts
on the outside world (``side_effects="none"``).
"""
import json
import os
import re
from typing import ClassVar

from crewai.flow.flow import Flow, listen, start
from pydantic import BaseModel

from src.automation.flows.base import FlowMixin
from src.automation.flows.utils import UsageMeter, kickoff_crew
from src.automation.progress import append_log
from src.jobapply.crews.freelancer_proposal_crew.crew import FreelancerProposalCrew
from src.jobapply.crews.greenhouse_relevance_crew.crew import GreenhouseRelevanceCrew
from src.jobapply.flows.freelancer_bids_flow import parse_proposal, with_resume
from src.jobapply.flows.greenhouse_apply_flow import _parse_verdict, job_resumes

MAX_POSTS = 25
_SEPARATOR_RE = re.compile(r"^\s*-{3,}\s*$", re.M)
_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")
_LANGUAGES = {"English", "Japanese", "Korean", "Traditional Chinese"}
# Used when the run leaves candidate_background empty. Git-ignored (data/), so a
# personal résumé summary never lands in the repo.
DEFAULT_BACKGROUND_PATH = "data/candidate_background.txt"


def default_background() -> tuple[str, str]:
    """(text, path) of the saved background file, or ("", path) when absent/empty."""
    path = os.getenv("CANDIDATE_BACKGROUND_FILE", DEFAULT_BACKGROUND_PATH)
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip(), path
    except OSError:
        return "", path


def split_posts(text: str) -> list[dict]:
    """Pasted text → ``[{title, url, description}]``.

    Posts are separated by a line of three or more dashes. The first non-empty
    line is the title; the first URL anywhere in the post is its link. Posts
    repeating an earlier URL (or, without one, an earlier title) are dropped.
    """
    posts: list[dict] = []
    seen: set[str] = set()
    for chunk in _SEPARATOR_RE.split(text or ""):
        lines = [ln.rstrip() for ln in chunk.strip().splitlines()]
        lines = [ln for ln in lines if ln.strip()]
        if not lines:
            continue
        m = _URL_RE.search(chunk)
        url = m.group(0).rstrip(".,;") if m else ""
        title_line = lines[0].strip()
        if _URL_RE.fullmatch(title_line) and len(lines) > 1:
            title_line = lines[1].strip()  # a post that starts with its link
        title = title_line[:200]
        key = url.lower() or title.lower()
        if key in seen:
            continue
        seen.add(key)
        description = "\n".join(ln for ln in lines if ln.strip() != title_line).strip()
        posts.append({"title": title, "url": url, "description": description})
    return posts


def _brief(post: dict) -> dict:
    return {"title": post["title"], "url": post["url"]}


class ProposalDraftsState(BaseModel):
    jobs_text: str = ""                # pasted posts, separated by "---" lines (required)
    candidate_background: str = ""     # the only facts the drafts may use (required)
    platform: str = "Contra"           # where the posts are from (wording only)
    language: str = "English"          # language of the drafts
    # Rewrite the résumé for each post and give it to the proposal writer as facts.
    # None = the admin switch.
    tailor_resume: bool | None = None
    resume_path: str = ""              # résumé file / folder (default ATS_RESUME_PATH)
    tailor_job_type: ClassVar[str] = "proposal_drafts"
    proposal_template: str = ""        # optional reusable text (links / sign-off kept)
    task_filter: str = ""              # optional LLM relevance gate
    max_drafts: int = 10
    run_id: int = 0
    usage: dict = {}
    llm_provider: str = ""
    llm_model: str = ""
    previous_error: str = ""


class ProposalDraftsFlow(FlowMixin, Flow[ProposalDraftsState]):

    @start()
    def validate_payload(self):
        st = self.state
        if not st.candidate_background.strip():
            text, path = default_background()
            if text:
                st.candidate_background = text
                append_log(st.run_id, f"Using the saved background from {path}")
        self._check_required("jobs_text", "candidate_background")
        if st.language not in _LANGUAGES:
            raise ValueError(f"language must be one of {sorted(_LANGUAGES)}")
        append_log(st.run_id,
                   f"Payload validated — platform {st.platform or '?'}, language {st.language}, "
                   f"max {st.max_drafts} draft(s)")
        return st.model_dump()

    @listen(validate_payload)
    def execute_drafts(self, _):
        st = self.state
        log = lambda m: append_log(st.run_id, m)  # noqa: E731
        posts = split_posts(st.jobs_text)
        warnings: list[str] = []
        if len(posts) > MAX_POSTS:
            warnings.append(f"{len(posts)} posts pasted; only the first {MAX_POSTS} were read")
            posts = posts[:MAX_POSTS]
        log(f"Parsed {len(posts)} job post(s)")
        drafted: list[dict] = []
        skipped: list[dict] = []
        meter = UsageMeter()

        from src.automation.harness.provider import resolve as resolve_llm
        llm, _p, _m = resolve_llm(st.llm_provider or None, st.llm_model or None, temperature=0.5)

        meter.track(llm)
        resumes = job_resumes(st, lambda: llm, meter)

        def _kick(crew_cls, inputs):
            result = kickoff_crew(crew_cls(llm=llm).crew(), inputs)
            meter.add(result)
            return (result.raw if hasattr(result, "raw") else str(result)) or ""

        max_drafts = max(1, min(int(st.max_drafts or 10), MAX_POSTS))
        platform = st.platform.strip() or "freelance"
        for post in posts:
            if len(drafted) >= max_drafts:
                skipped.append({**_brief(post), "reason": f"max_drafts ({max_drafts}) reached"})
                continue
            if st.task_filter.strip():
                try:
                    verdict = _parse_verdict(_kick(GreenhouseRelevanceCrew, {
                        "task_filter": st.task_filter, "job_title": post["title"],
                        "job_meta": (f"{platform} job post\n"
                                     f"Description: {post['description'][:1500] or '(none)'}")}))
                except Exception as exc:  # noqa: BLE001 — fail open
                    verdict = None
                    log(f"Relevance judge failed ({exc}); keeping post.")
                if verdict is not None and not verdict.get("relevant"):
                    skipped.append({**_brief(post), "filtered": True,
                                    "reason": f"filtered out: {verdict.get('reason') or 'task_filter'}"})
                    log(f"↷ {post['title'][:60]}: filtered out")
                    continue
            try:
                text = _kick(FreelancerProposalCrew, {
                    "platform": platform, "language": st.language,
                    "project_title": post["title"],
                    "project_budget": "(see the description)",
                    "project_skills": "(not tagged; see the description)",
                    "project_description": post["description"][:3000] or "(no description)",
                    "candidate_background": with_resume(
                        st.candidate_background, resumes, post["title"], post["description"]),
                    "proposal_template": st.proposal_template.strip() or "(none)",
                    "previous_error": st.previous_error or "(none)"})
            except Exception as exc:  # noqa: BLE001 — one post never sinks the run
                skipped.append({**_brief(post), "reason": f"drafting failed ({type(exc).__name__})"})
                continue
            proposal, why = parse_proposal(text)
            if not proposal:
                skipped.append({**_brief(post), "reason": f"LLM declined: {why or 'empty draft'}"})
                log(f"↷ {post['title'][:60]}: declined — {why}")
                continue
            drafted.append({**_brief(post), "proposal": proposal})
            log(f"✓ drafted: {post['title'][:60]}")

        if resumes:
            warnings.extend(resumes.warnings)
        st.usage = meter.total
        summary = (f"{len(posts)} post(s) read, {len(drafted)} proposal(s) drafted, "
                   f"{len(skipped)} skipped.")
        log("Proposal drafting complete, formatting result...")
        return json.dumps({
            "summary": summary, "posts_found": len(posts),
            "drafted_count": len(drafted), "skipped_count": len(skipped),
            "drafted": drafted, "skipped": skipped, "warnings": warnings,
            "note": f"Draft-only: review each proposal and submit it on {platform} yourself.",
        }, ensure_ascii=False)
