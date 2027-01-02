"""The tailored résumé of one job, for every apply type.

``resume_tailor`` holds the rewrite and its fact check; ``resume_library`` picks the
role variant. This module is what an apply tool calls once it has a job's
description, in the shape its site can take:

* ``pdf()``         a file to upload (Ashby, Workable, LinkedIn, Seek …);
* ``text()``        the checked text itself (facts for a freelance proposal);
* ``with_highlights()``  a cover letter plus the most relevant résumé bullets, for 104,
  whose form only takes a résumé saved on the site.

Whether tailoring is on is decided by the flow (``settings_store.resume_tailor_on``
and the run's ``tailor_resume``); a tool only ever sees a ``JobResumes`` or None.
Every method returns "" (or the letter unchanged) on any failure: tailoring must
never cost an application.
"""
import hashlib
import os
import re
from collections.abc import Callable

from src.jobapply.tools.resume_library import bind_resumes, resume_files
from src.jobapply.tools.resume_tailor import (
    Tailor,
    _units,
    job_description,
    keyword_plan,
    load_resume_text,
    tailored_pdf,
    tailored_text,
)

HIGHLIGHTS_HEADING = "與此職缺相關的經歷 (Relevant experience)："
MAX_HIGHLIGHTS = 5
# Marks an uploaded file as one job's tailored résumé. Sites that keep uploads list
# them next to the candidate's own, so the pickers must be able to leave these out
# (LinkedIn's _FILL_JS and Seek's _DOCUMENTS_JS match "resume ref<id>").
FILE_TAG = "ref"
MIN_JD_CHARS = 80       # shorter is a teaser, not a description to tailor to
_BULLET = ("- ", "• ", "* ")


def default_resume_path(resume_path: str = "") -> str:
    """The run's résumé file / folder, else the server's (.env)."""
    return (resume_path or os.getenv("ATS_RESUME_PATH", "")
            or os.getenv("GREENHOUSE_RESUME_PATH", "")).strip()


def name_from(text: str) -> tuple[str, str]:
    """(first, last) from a résumé's first line, ("", "") when it isn't a plain name."""
    line = next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "")
    words = line.split()
    if 2 <= len(words) <= 4 and all(re.fullmatch(r"[^\W\d_][\w.'’-]*", w) for w in words):
        return " ".join(words[:-1]), words[-1]
    return "", ""


def without_contacts(resume: str) -> str:
    """``resume`` without email addresses, and without phone numbers (9+ digits, so
    a year range stays)."""
    text = re.sub(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", "", resume or "")
    return re.sub(r"\+?\(?\d[\d ().-]{7,}\d",
                  lambda m: "" if sum(c.isdigit() for c in m[0]) >= 9 else m[0], text)


class JobResumes:
    """One run's tailored résumés. Each job is written once, however often it is asked for."""

    def __init__(self, tailor: Tailor, resume_path: str, profile: dict | None = None,
                 log: Callable[[str], None] = lambda _m: None):
        self.warnings: list[str] = []
        self.log = log
        self.profile = dict(profile or {})
        files = resume_files(resume_path)
        if not (self.profile.get("first_name") or self.profile.get("last_name")) and files:
            self.profile["first_name"], self.profile["last_name"] = name_from(load_resume_text(files[0]))
        self._for_job = bind_resumes(tailor, resume_path, self.profile, log, self.warnings)
        self._texts: dict[str, str] = {}
        self._pdfs: dict[str, str] = {}

    @staticmethod
    def _data(job: dict, jd: str) -> dict:
        return {"id": str(job.get("job_id") or ""), "title": job.get("title") or "",
                "company_name": job.get("company") or "", "content": jd}

    def text(self, job: dict, jd: str) -> str:
        """The résumé rewritten for this job and fact-checked, or ""."""
        jid = str(job.get("job_id") or "")
        if jid in self._texts:
            return self._texts[jid]
        text = ""
        if len((jd or "").strip()) < MIN_JD_CHARS:
            self.log(f"  · {jid}: no job description to tailor the résumé to")
        else:
            try:
                text = tailored_text(self._for_job(job.get("title") or "", jd), self._data(job, jd))
            except Exception as exc:  # noqa: BLE001
                self.log(f"  · {jid}: tailoring failed ({type(exc).__name__})")
        self._texts[jid] = text
        return text

    def source_text(self, job: dict, jd: str) -> str:
        """The résumé variant that fits this job, as the candidate wrote it."""
        try:
            return load_resume_text(self._for_job(job.get("title") or "", jd)["resume_path"])
        except Exception:  # noqa: BLE001
            return ""

    def facts(self, title: str, post: str, company: str = "") -> str:
        """Résumé text for writing a freelance proposal: rewritten for this post, or
        as the candidate wrote it when the rewrite failed. No email or phone: the
        proposal goes to a stranger."""
        job = {"job_id": hashlib.sha1(f"{title}\n{post}".encode()).hexdigest()[:10],
               "title": title, "company": company}
        return without_contacts(self.text(job, post) or self.source_text(job, post))

    def pdf(self, job: dict, jd: str, browser_type) -> str:
        """Path of this job's tailored PDF, or "" to use the original résumé. The
        file name carries the job id: sites that keep uploads list them by name,
        and one job's résumé must never be taken for another's."""
        jid = str(job.get("job_id") or "")
        if jid not in self._pdfs:
            text = self.text(job, jd)
            path = tailored_pdf(text, self.profile, self._data(job, jd), browser_type,
                                tag=FILE_TAG + jid) if text else ""
            if text and not path:
                self.log("⚠ the tailored résumé couldn't be made into a PDF: using the original")
            self._pdfs[jid] = path
        return self._pdfs[jid]

    def with_highlights(self, letter: str, job: dict, jd: str, limit: int) -> str:
        """``letter`` with the tailored résumé's most relevant bullets added, within
        ``limit`` characters. The letter itself is never changed or cut."""
        letter = (letter or "").strip()
        picked = highlights(self.text(job, jd), jd)
        out = ""
        for n in range(len(picked), 0, -1):
            block = "\n".join([HIGHLIGHTS_HEADING, *picked[:n]])
            out = f"{letter}\n\n{block}" if letter else block
            if len(out) <= limit:
                return out
        return letter


def highlights(resume: str, jd: str, most: int = MAX_HIGHLIGHTS) -> list[str]:
    """The résumé bullets that name most of the posting's keywords, in résumé
    order. Bullets naming none are left out."""
    if not resume:
        return []
    bullets = [u.strip() for u in _units(resume) if u.startswith(_BULLET)]
    words = [re.compile(rf"(?<!\w){re.escape(k)}(?!\w)", re.I)
             for k in keyword_plan(job_description({"content": jd}), resume).supported]
    scored = [(sum(1 for w in words if w.search(b)), i) for i, b in enumerate(bullets)]
    best = sorted((s for s in scored if s[0]), key=lambda s: (-s[0], s[1]))[:most]
    return [f"- {bullets[i][2:].strip()}" for _, i in sorted(best, key=lambda s: s[1])]

