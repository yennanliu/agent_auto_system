"""A job-tailored, plain-text résumé for forms that accept a pasted one.

Greenhouse forms offer "Enter manually" beside the résumé upload (the
``resume_text`` field). With ``tailor_resume`` on, the planner asks the run's
``tailor(job_data) -> str`` for the candidate's résumé rewritten toward that
job's description and pastes it instead of uploading the file.

Résumé text comes from pypdf (or .txt / .md); a PDF without a text layer is
transcribed once per run by the run's LLM when it can read PDFs.

Every failure falls back to the original behaviour — upload the file: no
readable résumé text, no job description, an LLM error, or an answer that fails
``accept()`` (too short, or states a number the original résumé doesn't).
"""
import html
import os
import re
import threading
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from difflib import SequenceMatcher

from src.automation.tools.ats_common import off_loop

MAX_JD_CHARS = 6000
MAX_RESUME_CHARS = 12000


def _normalize(text: str) -> str:
    # NFKC folds the ligature glyphs PDFs often extract (ﬂ ﬁ ﬀ → fl fi ff):
    # left in, "airﬂow" misses an ATS keyword search for "airflow".
    text = unicodedata.normalize("NFKC", text or "")
    lines = (re.sub(r"[ \t ]+", " ", ln).strip() for ln in (text or "").splitlines())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _shredded(text: str) -> bool:
    """Extraction came out (nearly) one word per line — not readable prose."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return len(lines) >= 40 and sum(len(ln.split()) for ln in lines) / len(lines) < 2.5


def load_resume_text(path: str) -> str:
    """Plain text of a .txt / .md / .pdf résumé; "" when it can't be read.
    Not truncated — a résumé over ``MAX_RESUME_CHARS`` is the caller's call."""
    ext = os.path.splitext(path or "")[1].lower()
    try:
        if ext in (".txt", ".md"):
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        elif ext == ".pdf":
            from pypdf import PdfReader
            pages = PdfReader(path).pages
            text = "\n".join(p.extract_text() or "" for p in pages)
            if _shredded(text):
                # Some exporters (Canva, Google Docs) place every word as its own
                # text run: plain extraction puts one word per line. Layout mode
                # rebuilds the lines from glyph positions.
                text = "\n".join(p.extract_text(extraction_mode="layout") or "" for p in pages)
        else:
            return ""
    except Exception:  # noqa: BLE001 — unreadable → caller uploads the file instead
        return ""
    return _normalize(text)


def job_description(job_data: dict) -> str:
    """The posting's description as plain text (the Greenhouse API returns it
    as entity-escaped HTML)."""
    raw = html.unescape(job_data.get("content") or "")
    raw = re.sub(r"<\s*(br|/p|/ul|/ol|/h\d|/div)[^>]*>", "\n", raw, flags=re.I)
    raw = re.sub(r"<\s*li[^>]*>", "\n- ", raw, flags=re.I)
    return _normalize(html.unescape(re.sub(r"<[^>]+>", " ", raw)))[:MAX_JD_CHARS]


_FENCE = re.compile(r"^```[a-z]*\n|\n?```$", re.I)
_NUMBER = re.compile(r"\d+(?:\.\d+)?")  # 3.5 is one number (not 3 and 5)
_SEPARATOR = re.compile(r"(?<=\d)[,\u00a0 ](?=\d{3}(?!\d))")  # 20,000 / 20 000 → 20000
_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
_UNCHANGED = 0.97  # line-level similarity at/above which the "rewrite" is the original


def _numbers(text: str) -> set[str]:
    return set(_NUMBER.findall(_SEPARATOR.sub("", text)))


_TOKEN = re.compile(r"(?<![\w+#])[A-Za-z][A-Za-z0-9]*[+#]*(?![\w+#])")


def _is_term(w: str) -> bool:
    """A technology / skill name as résumés and JDs write it: mixed case with an
    inner capital (MLOps, PyTorch, gRPC, LLMs), a digit (K8s), or a +/# suffix
    (C++, C#). Plain or all-caps words (Rust, US, IT, a "SKILLS" heading) are not."""
    if w[-1] in "+#" or any(c.isdigit() for c in w):
        return True
    return any(c.isupper() for c in w[1:]) and any(c.islower() for c in w)


def _has_word(text: str, word: str) -> bool:
    return re.search(rf"(?<![\w+#]){re.escape(word.lower())}(?![\w+#])", text.lower()) is not None


def _stated(original: str, word: str) -> bool:
    """``word`` — or its singular / plural — is in ``original``: a résumé
    saying "LLM" or "API" states "LLMs" / "APIs" (the JD's wording)."""
    forms = {word}
    if word[-1] == "s" and len(word) > 2:      # VMs → VM
        forms.add(word[:-1])
    elif word[-1].isalpha():
        forms.add(word + "s")
    return any(_has_word(original, f) for f in forms)


def _injected_terms(text: str, original: str, jd: str) -> list[str]:
    """Skill / tech names the rewrite took from the job description that the
    original résumé never states — the model claiming what the job asks for.
    Every line is scanned, all-caps bullets included."""
    if not jd:
        return []
    return sorted({w for w in _TOKEN.findall(text)
                   if _is_term(w) and _has_word(jd, w) and not _stated(original, w)})


def dropped_numbers(text: str, original: str) -> list[str]:
    """Numbers (metrics, counts) the original states that the rewrite lost —
    allowed when a whole unrelated bullet goes, so evidence for the log only."""
    return sorted(_numbers(original) - _numbers(text), key=lambda n: (len(n), n))


def _lines(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if ln.strip()]


def _has_name(text: str, name: str) -> bool:
    """Every token of ``name`` appears in ``text`` as a whole word — "Ann Li"
    is not in "Planning reliable services". Case-insensitive. A token with
    non-ASCII letters (e.g. CJK, written without spaces) matches as a substring."""
    words = name.lower().split()
    if not words:
        return False
    t = text.lower()
    return all(
        re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", t) if w.isascii() else w in t
        for w in words)


def _lost_identity(text: str, original: str, identity: dict | None) -> str:
    """The candidate's e-mail / name that the original states but the rewrite
    dropped — the sign of a model that wrote someone else's résumé (or none)."""
    t, o = text.lower(), original.lower()
    email = ((identity or {}).get("email") or "").strip().lower()
    name = " ".join(((identity or {}).get(k) or "").strip() for k in ("first_name", "last_name")).strip()
    if email and email in o and email not in t:
        return email
    if name and _has_name(original, name) and not _has_name(text, name):
        return name
    return ""


def accept(tailored: str, original: str, identity: dict | None = None,
           jd: str = "", facts: str = "") -> tuple[str, str]:
    """``(text, "")`` when the LLM really produced a tailored version of THIS
    résumé that is safe to send, else ``("", why)``:

    - not empty, and not truncated (at least 40 % of the original's length);
    - actually rewritten — not the original handed back (near-)unchanged;
    - still the candidate's — keeps the e-mail / name the original states
      (``identity``: first_name / last_name / email);
    - every role kept — every year the original states is still there;
    - no invented facts — numbers are cheap to check: a year, a percentage or a
      "5+ years" the original doesn't contain (digit separators ignored);
    - no borrowed skills — a tech name (MLOps, PyTorch, C++) the job
      description (``jd``) asks for but the original never states.

    ``facts`` — the candidate's other résumé variants (``resume_library``):
    a number or skill they state counts as stated, so the rewrite may borrow a
    bullet from them; the structural checks still compare to ``original``."""
    text = _normalize(_FENCE.sub("", (tailored or "").strip()))
    if not text:
        return "", "empty answer"
    if len(text) < 0.4 * len(original):
        return "", f"too short ({len(text)} of {len(original)} chars)"
    if SequenceMatcher(None, _lines(original), _lines(text)).ratio() >= _UNCHANGED:
        return "", "not tailored: the résumé came back unchanged"
    lost = _lost_identity(text, original, identity)
    if lost:
        return "", f"not the candidate's résumé any more (dropped '{lost}')"
    dropped = sorted(set(_YEAR.findall(original)) - set(_YEAR.findall(text)))
    if dropped:
        return "", "dropped dates (a role?) the original states: " + ", ".join(dropped[:5])
    known = f"{original}\n{facts}" if facts else original
    invented = sorted(_numbers(text) - _numbers(known))
    if invented:
        return "", "numbers not in the original résumé: " + ", ".join(invented[:5])
    borrowed = _injected_terms(text, known, jd)
    if borrowed:
        return "", "skills from the job description the original never states: " + \
            ", ".join(borrowed[:5])
    return text, ""


def retry_feedback(why: str) -> str:
    """The note for the one corrective retry after ``accept()`` rejected a
    rewrite: what the fact check found, so the model fixes exactly that. Most
    rejections are a single borrowed term — the rest of the rewrite was fine."""
    return ("IMPORTANT: your previous version was rejected by an automated fact "
            f"check: {why}. Write it again and fix exactly that — every skill, "
            "number, date, name and e-mail must appear in the base résumé or the "
            "other versions above; if the job asks for something the candidate "
            "doesn't state, leave it out.")


_WORD = re.compile(r"[a-z][a-z0-9+#.-]{2,}")


def jd_focus(resume: str, jd: str) -> float:
    """Share of the job-description terms the résumé mentions that already
    appear in its top 40 % — tailoring should raise it. Evidence for the run
    log, never a gate (0.0 when they share no terms)."""
    def words(t: str) -> set[str]:
        return {w.rstrip(".") for w in _WORD.findall(t.lower())}
    shared = words(jd) & words(resume)
    if not shared:
        return 0.0
    return len(shared & words(resume[:int(len(resume) * 0.4)])) / len(shared)


@dataclass(frozen=True)
class Tailor:
    """A run's LLM steps for tailoring, built by the flow.

    ``rewrite(resume_text, job_data)`` returns the tailored résumé ("" to keep
    the file); with a résumé library it is called as ``rewrite(resume_text,
    job_data, supplement=<the other variants' text>)``. ``read_pdf(path)`` transcribes a PDF pypdf gets no text from (a
    scanned / image-only résumé); None when the run's model can't read PDFs."""
    rewrite: Callable[[str, dict], str]
    read_pdf: Callable[[str], str] | None = None


def _is_candidates(text: str, profile: dict) -> bool:
    """The transcript names the candidate (e-mail, or first + last name). A
    model that never received the PDF (some clients drop attachments silently)
    can only invent a résumé — and it won't contain these."""
    email = (profile.get("email") or "").strip().lower()
    first, last = ((profile.get(k) or "").strip() for k in ("first_name", "last_name"))
    return bool(email and email in text.lower()) or \
        bool(first and last and _has_name(text, f"{first} {last}"))


def _read_pdf_with_llm(tailor: Tailor, path: str, profile: dict,
                       log: Callable[[str], None]) -> str:
    """The résumé PDF transcribed by the run's LLM; "" on any failure or when
    the transcript isn't recognisably the candidate's."""
    log("Résumé PDF has no text layer — asking the LLM to read it (once per run)...")
    try:
        text = _normalize(off_loop(tailor.read_pdf, path) or "")
    except Exception as exc:  # noqa: BLE001
        log(f"⚠ LLM could not read the résumé PDF ({type(exc).__name__}: {exc})")
        return ""
    if not _is_candidates(text, profile):
        log("⚠ LLM transcript of the résumé doesn't name the candidate — discarded")
        return ""
    return text


def _can_read_pdf(tailor: Tailor, path: str) -> bool:
    return tailor.read_pdf is not None and os.path.splitext(path or "")[1].lower() == ".pdf"


def _usable(text: str, resume_path: str, log: Callable[[str], None],
            warnings: list[str]) -> bool:
    """The résumé text can stand in for the file: some text, and all of it —
    a rewrite of a truncated résumé could drop a later role unnoticed."""
    name = os.path.basename(resume_path or "")
    if not text:
        msg = (f"tailor_resume: no text could be read from '{name}' "
               "(use a .pdf, .txt or .md; a scanned PDF needs a model that reads PDFs) "
               "— uploading the file as is")
    elif len(text) > MAX_RESUME_CHARS:
        msg = (f"tailor_resume: '{name}' is {len(text)} chars of text, over the "
               f"{MAX_RESUME_CHARS}-char limit — uploading the file as is")
    else:
        log(f"tailor_resume on: forms with a paste-résumé option get a JD-tailored version "
            f"({len(text)} chars of résumé text)")
        return True
    warnings.append(msg)
    log(f"⚠ {msg}")
    return False


def bind_tailor(tailor: Tailor | None, resume_path: str, profile: dict,
                log: Callable[[str], None], warnings: list[str],
                supplement: str = "") -> Callable[[dict], str] | None:
    """``tailor.rewrite`` bound to the résumé's text, ready for
    ``profile["tailor_resume"]``; None (file upload only) when tailoring is off
    or no usable text can be had from the résumé.

    pypdf / .txt is read now. A scanned PDF is transcribed by the LLM only when
    the first job that would paste it asks — a run that pastes nothing pays
    for no transcription — and the result (or the failure) is cached for the
    rest of the run; a failed read then returns "" (keep the file).

    ``supplement``: the candidate's other résumé variants, passed to
    ``rewrite`` as extra facts (see ``resume_library``)."""
    if tailor is None:
        return None

    def call(text: str, job_data: dict) -> str:
        if supplement:
            return tailor.rewrite(text, job_data, supplement=supplement)
        return tailor.rewrite(text, job_data)
    resume_text = load_resume_text(resume_path)
    if resume_text or not _can_read_pdf(tailor, resume_path):
        if not _usable(resume_text, resume_path, log, warnings):
            return None
        return lambda job_data: call(resume_text, job_data)

    lock, cache = threading.Lock(), {}

    def rewrite(job_data: dict) -> str:
        with lock:
            if "text" not in cache:
                text = _read_pdf_with_llm(tailor, resume_path, profile, log)
                cache["text"] = text if _usable(text, resume_path, log, warnings) else ""
        return call(cache["text"], job_data) if cache["text"] else ""
    return rewrite


DEFAULT_COPY_DIR = "data/tailored_resumes"


def save_copy(text: str, job_data: dict) -> str:
    """Keep the tailored résumé on disk (``TAILORED_RESUME_DIR``, default
    data/tailored_resumes — git-ignored) so you can read exactly what was sent
    under your name; the run result doesn't carry it. Returns the path, "" on
    any failure (never raises).

    Never overwrites: a second copy for the same job (a re-run, or two runs
    racing on one job) is ``<company>_<id>_2.txt`` and so on — created
    exclusively, so one run can't replace the copy of what another sent.
    The run result's ``answers`` stay the record of what each run submitted."""
    try:
        folder = os.getenv("TAILORED_RESUME_DIR", DEFAULT_COPY_DIR)
        company = re.sub(r"[^a-z0-9]+", "-", (job_data.get("company_name") or "job").lower()).strip("-")
        job_id = re.sub(r"[^A-Za-z0-9_-]+", "-", str(job_data.get("id") or "")).strip("-")
        stem = os.path.join(folder, f"{company or 'job'}_{job_id or 'unknown'}")
        os.makedirs(folder, exist_ok=True)
        for n in range(1, 1000):
            path = f"{stem}.txt" if n == 1 else f"{stem}_{n}.txt"
            try:
                with open(path, "x", encoding="utf-8") as fh:
                    fh.write(text)
                return path
            except FileExistsError:
                continue
        return ""
    except Exception:  # noqa: BLE001 — an audit copy must never cost the application
        return ""


def tailored_text(profile: dict, job_data: dict) -> str:
    """The tailored résumé for this job, or "" to keep the file upload. Never raises."""
    tailor = profile.get("tailor_resume")
    if tailor is None:
        return ""
    try:
        return (off_loop(tailor, job_data) or "").strip()
    except Exception:  # noqa: BLE001 — tailoring must never cost the application
        return ""
