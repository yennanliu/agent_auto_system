"""Tailored plain-text résumé (tailor_resume): text extraction, the safety
check on the LLM's rewrite, planner integration and — above all — that every
failure falls back to uploading the résumé file. No network, no browser."""
import os

import pytest

from src.automation.tools import greenhouse_apply_tool as gh
from src.automation.tools import resume_tailor as rt

RESUME = """Ada Lovelace
ada@example.com

EXPERIENCE
Senior Backend Engineer, Acme (2019-2024)
- Built Go services handling 20000 requests per second
- Led migration to Kubernetes

Data Analyst, Initech (2016-2019)
- SQL reporting and dashboards

SKILLS
Go, Python, Kubernetes, PostgreSQL"""

TAILORED = """Ada Lovelace
ada@example.com

SKILLS
Kubernetes, Go, PostgreSQL, Python

EXPERIENCE
Senior Backend Engineer, Acme (2019-2024)
- Led the migration of backend services to Kubernetes
- Built Go services handling 20000 requests per second

Data Analyst, Initech (2016-2019)
- SQL reporting"""


def _pdf_with_text(text: str) -> bytes:
    """A minimal one-page PDF whose content stream draws ``text``."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


# ── load_resume_text ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("ext", [".txt", ".md"])
def test_load_text_resume(tmp_path, ext):
    p = tmp_path / f"cv{ext}"
    p.write_text("Ada   Lovelace\n\n\n\nGo  engineer  \n", encoding="utf-8")
    assert rt.load_resume_text(str(p)) == "Ada Lovelace\n\nGo engineer"


def test_load_pdf_resume(tmp_path):
    p = tmp_path / "cv.pdf"
    p.write_bytes(_pdf_with_text("Ada Lovelace Backend Engineer"))
    assert "Ada Lovelace Backend Engineer" in rt.load_resume_text(str(p))


@pytest.mark.parametrize("name, data", [
    ("cv.pdf", b"%PDF"),            # corrupt PDF
    ("cv.docx", b"PK\x03\x04"),     # unsupported format
])
def test_load_unreadable_resume_is_empty(tmp_path, name, data):
    p = tmp_path / name
    p.write_bytes(data)
    assert rt.load_resume_text(str(p)) == ""


def test_load_missing_resume_is_empty(tmp_path):
    assert rt.load_resume_text(str(tmp_path / "nope.txt")) == ""
    assert rt.load_resume_text("") == ""


# ── job description ───────────────────────────────────────────────────────────

def test_job_description_unescapes_greenhouse_html():
    content = ("&lt;p&gt;We need a &lt;strong&gt;Go&lt;/strong&gt; engineer.&lt;/p&gt;"
               "&lt;ul&gt;&lt;li&gt;Kubernetes&lt;/li&gt;&lt;li&gt;R&amp;amp;D&lt;/li&gt;&lt;/ul&gt;")
    assert rt.job_description({"content": content}) == \
        "We need a Go engineer.\n\n- Kubernetes\n- R&D"
    assert rt.job_description({}) == ""


# ── accept(): the guard on the LLM's rewrite ──────────────────────────────────

def test_accept_good_rewrite_and_strips_fences():
    assert rt.accept(TAILORED, RESUME) == (TAILORED, "")
    assert rt.accept(f"```text\n{TAILORED}\n```", RESUME) == (TAILORED, "")


@pytest.mark.parametrize("bad, why", [
    ("", "empty"),
    ("Ada Lovelace\nGo engineer", "too short"),
    (TAILORED + "\n- 8+ years of Rust", "numbers not in the original résumé: 8"),
    (TAILORED.replace("2016", "2014"), "2016"),             # a changed date drops the real one
])
def test_accept_rejects_empty_short_and_invented_numbers(bad, why):
    text, reason = rt.accept(bad, RESUME)
    assert text == "" and why in reason


def test_accept_ignores_digit_separators():
    assert rt.accept(TAILORED.replace("20000", "20,000"), RESUME)[1] == ""
    assert rt.accept(TAILORED.replace("20000", "20 000"), RESUME)[1] == ""
    assert "200000" in rt.accept(TAILORED.replace("20000", "200,000"), RESUME)[1]


def test_accept_compares_whole_decimals():
    original = RESUME + "\n- Python for 3.5 years"
    assert rt.accept(TAILORED + "\n- Python for 3.5 years", original)[1] == ""
    assert "5.3" in rt.accept(TAILORED + "\n- Python for 5.3 years", original)[1]
    assert rt.accept(TAILORED + "\n- Python for 3.5 years.", original)[1] == ""   # full stop


# ── did the LLM really produce an updated résumé? ────────────────────────────

_IDENTITY = {"first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.com"}


@pytest.mark.parametrize("echo", [
    RESUME,                                            # handed back as is
    RESUME.replace("\n", "\n\n"),                     # only re-spaced
    RESUME + "\n",                                     # trailing whitespace
])
def test_accept_rejects_the_resume_handed_back_unchanged(echo):
    text, why = rt.accept(echo, RESUME, _IDENTITY)
    assert text == "" and "unchanged" in why


def test_accept_rejects_someone_elses_resume():
    stranger = TAILORED.replace("Ada Lovelace", "John Smith").replace("ada@", "john@")
    text, why = rt.accept(stranger, RESUME, _IDENTITY)
    assert text == "" and "ada@example.com" in why
    no_name = TAILORED.replace("Ada Lovelace\n", "")
    assert "Ada Lovelace" in rt.accept(no_name, RESUME, _IDENTITY)[1]


def test_accept_rejects_a_dropped_role():
    no_initech = TAILORED.replace("\nData Analyst, Initech (2016-2019)\n- SQL reporting", "")
    no_initech += "\n- SQL reporting and dashboards for the analytics team, weekly"
    text, why = rt.accept(no_initech, RESUME, _IDENTITY)
    assert text == "" and "2016" in why


def test_accept_identity_only_requires_what_the_original_states():
    original = RESUME.replace("ada@example.com\n", "")
    tailored = TAILORED.replace("ada@example.com\n", "")
    assert rt.accept(tailored, original, _IDENTITY) == (tailored, "")
    assert rt.accept(TAILORED, RESUME, None) == (TAILORED, "")   # no identity → not checked


def test_jd_focus_rises_when_matching_experience_moves_up():
    jd = "Platform engineer: Kubernetes, PostgreSQL, Go."
    assert rt.jd_focus(TAILORED, jd) > rt.jd_focus(RESUME, jd)
    assert rt.jd_focus(RESUME, "Marketing copywriter") == 0.0


# ── bind_tailor / tailored_text ───────────────────────────────────────────────

_ID = {"first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.com"}


def _bind(tailor, path, profile=_ID):
    warnings, logs = [], []
    fn = rt.bind_tailor(tailor, str(path), profile, logs.append, warnings)
    return fn, warnings, logs


def test_bind_tailor_off_returns_none(tmp_path):
    assert _bind(None, tmp_path / "cv.txt")[0] is None


def test_bind_tailor_unreadable_resume_warns_and_disables(tmp_path):
    p = tmp_path / "cv.pdf"
    p.write_bytes(b"%PDF")
    fn, warnings, logs = _bind(rt.Tailor(rewrite=lambda r, j: "x"), p)
    assert fn is None and "uploading the file" in warnings[0] and logs


def test_bind_tailor_binds_resume_text(tmp_path):
    p = tmp_path / "cv.txt"
    p.write_text(RESUME, encoding="utf-8")
    seen = {}
    fn, _w, _l = _bind(rt.Tailor(rewrite=lambda r, j: seen.update(resume=r, job=j) or "out"), p)
    assert fn({"title": "SRE"}) == "out"
    assert seen == {"resume": RESUME, "job": {"title": "SRE"}}


def test_bind_tailor_text_pdf_never_asks_the_llm(tmp_path):
    p = tmp_path / "cv.pdf"
    p.write_bytes(_pdf_with_text("Ada Lovelace Backend Engineer"))
    asked = []
    fn, _w, _l = _bind(rt.Tailor(rewrite=lambda r, j: r, read_pdf=lambda path: asked.append(1)), p)
    assert asked == [] and "Ada Lovelace" in fn({})


# ── a scanned PDF (no text layer): the LLM reads it, once per run ────────────

@pytest.fixture
def scanned(tmp_path):
    p = tmp_path / "cv.pdf"
    p.write_bytes(_pdf_with_text(""))           # a page with no extractable text
    assert rt.load_resume_text(str(p)) == ""
    return p


def test_scanned_pdf_is_read_by_the_llm_once(scanned):
    reads = []
    tailor = rt.Tailor(rewrite=lambda r, j: f"{r}|{j['title']}",
                       read_pdf=lambda path: reads.append(path) or RESUME)
    fn, warnings, _l = _bind(tailor, scanned)
    assert fn({"title": "A"}) == f"{RESUME}|A" and fn({"title": "B"}).endswith("|B")
    assert reads == [str(scanned)] and warnings == []


@pytest.mark.parametrize("profile", [
    {"first_name": "", "last_name": "", "email": "ADA@example.com"},   # e-mail, any case
    {"first_name": "ada", "last_name": "LOVELACE", "email": ""},       # full name
])
def test_scanned_pdf_transcript_must_name_the_candidate(scanned, profile):
    fn, _w, _l = _bind(rt.Tailor(rewrite=lambda r, j: r, read_pdf=lambda p: RESUME), scanned,
                       profile)
    assert fn is not None


@pytest.mark.parametrize("read_pdf", [
    None,                                                   # model can't read PDFs
    lambda p: "John Smith\nJava developer, 10 years",       # invented: not the candidate
    lambda p: "",                                           # NO_DOCUMENT → ""
    lambda p: (_ for _ in ()).throw(ValueError("model does not support multimodal")),
])
def test_scanned_pdf_falls_back_to_file_upload(scanned, read_pdf):
    rewrites = []
    fn, warnings, _l = _bind(rt.Tailor(rewrite=lambda r, j: rewrites.append(r) or "x",
                                       read_pdf=read_pdf), scanned)
    # No reader: off at bind time. A reader that fails: found out on first use.
    assert fn is None or (fn({}) == "" and fn({}) == "")
    assert rewrites == [] and len(warnings) == 1 and "uploading the file" in warnings[0]


def test_scanned_pdf_is_not_transcribed_until_a_job_pastes(scanned):
    reads = []
    fn, warnings, _l = _bind(rt.Tailor(rewrite=lambda r, j: r,
                                       read_pdf=lambda p: reads.append(p) or RESUME), scanned)
    assert fn is not None and reads == [] and warnings == []
    assert fn({}) == RESUME and reads == [str(scanned)]


def test_failed_transcription_is_cached(scanned):
    reads = []
    fn, warnings, _l = _bind(rt.Tailor(rewrite=lambda r, j: "x",
                                       read_pdf=lambda p: reads.append(p) or ""), scanned)
    assert [fn({}), fn({}), fn({})] == ["", "", ""] and len(reads) == 1 and len(warnings) == 1


def test_resume_over_the_limit_keeps_the_file(tmp_path):
    p = tmp_path / "cv.txt"
    p.write_text("Ada Lovelace\n" + "x" * rt.MAX_RESUME_CHARS, encoding="utf-8")
    fn, warnings, _l = _bind(rt.Tailor(rewrite=lambda r, j: "x"), p)
    assert fn is None and "limit" in warnings[0] and "uploading the file" in warnings[0]


def test_scanned_transcript_over_the_limit_keeps_the_file(scanned):
    long = RESUME + "\n" + "x" * rt.MAX_RESUME_CHARS
    fn, warnings, _l = _bind(rt.Tailor(rewrite=lambda r, j: "x", read_pdf=lambda p: long), scanned)
    assert fn({}) == "" and "limit" in warnings[0]


def test_scanned_transcript_name_must_be_whole_words(scanned):
    profile = {"first_name": "Ann", "last_name": "Li", "email": "ann@example.com"}
    fn, warnings, _l = _bind(rt.Tailor(rewrite=lambda r, j: r,
                                       read_pdf=lambda p: "Planning reliable services"),
                             scanned, profile)
    assert fn({}) == "" and warnings
    fn, _w, _l = _bind(rt.Tailor(rewrite=lambda r, j: r,
                                 read_pdf=lambda p: "ANN LI\nPlanning reliable services"),
                       scanned, profile)
    assert fn({}).startswith("ANN LI")


def test_non_pdf_is_never_sent_to_the_llm(tmp_path):
    p = tmp_path / "cv.docx"
    p.write_bytes(b"PK")
    asked = []
    fn, _w, _l = _bind(rt.Tailor(rewrite=lambda r, j: "x", read_pdf=lambda path: asked.append(1)), p)
    assert fn is None and asked == []


def test_tailored_text_never_raises():
    def boom(_job):
        raise RuntimeError("LLM down")
    assert rt.tailored_text({}, {}) == ""
    assert rt.tailored_text({"tailor_resume": None}, {}) == ""
    assert rt.tailored_text({"tailor_resume": boom}, {}) == ""
    assert rt.tailored_text({"tailor_resume": lambda _j: None}, {}) == ""
    assert rt.tailored_text({"tailor_resume": lambda _j: "  cv  "}, {}) == "cv"


# ── plan_answers: paste when offered, file otherwise ─────────────────────────

_PROFILE = {"first_name": "Ada", "last_name": "L", "email": "a@x.io", "phone": "",
            "location": "", "resume_path": "/tmp/cv.pdf", "cover_letter_path": None,
            "extra_answers": []}
_RESUME_Q = {"label": "Resume/CV", "required": True, "fields": [
    {"name": "resume", "type": "input_file"}, {"name": "resume_text", "type": "textarea"}]}


def _plan(tailor, questions=(_RESUME_Q,)):
    profile = {**_PROFILE, "tailor_resume": tailor}
    return gh.plan_answers({"title": "SRE", "content": "Go", "questions": list(questions)}, profile)


def test_plan_pastes_tailored_resume_when_form_offers_text():
    answers, unanswered = _plan(lambda job: f"tailored for {job['title']}")
    assert unanswered == []
    [a] = answers
    assert (a["field"], a["kind"], a["value"]) == ("resume_text", "paste", "tailored for SRE")
    # The original upload rides along so the filler can fall back to it.
    assert a["fallback"] == {"field": "resume", "kind": "file", "value": "/tmp/cv.pdf",
                             "label": "Resume/CV"}


@pytest.mark.parametrize("tailor", [
    None,                                   # tailoring off
    lambda _j: "",                          # LLM abstained / output rejected
    lambda _j: (_ for _ in ()).throw(RuntimeError("LLM down")),  # LLM raised
])
def test_plan_falls_back_to_file_upload(tailor):
    answers, unanswered = _plan(tailor)
    assert unanswered == []
    assert [(a["field"], a["kind"], a["value"]) for a in answers] == \
        [("resume", "file", "/tmp/cv.pdf")]


def test_plan_without_paste_option_never_calls_tailor():
    calls = []
    only_file = {"label": "Resume/CV", "required": True,
                 "fields": [{"name": "resume", "type": "input_file"}]}
    answers, _ = _plan(lambda j: calls.append(j) or "x", [only_file])
    assert calls == [] and answers[0]["kind"] == "file"


def test_plan_skipped_job_costs_no_llm_call():
    calls = []
    why_us = {"label": "Why us?", "required": True,
              "fields": [{"name": "q1", "type": "textarea"}]}
    _answers, unanswered = _plan(lambda j: calls.append(j) or "x", [_RESUME_Q, why_us])
    assert unanswered == ["Why us?"] and calls == []


# ── _fill_form: the paste box, and the fallback when it isn't there ──────────

class _Loc:
    def __init__(self, page, sel):
        self.page, self.sel = page, sel
        self.first = self

    def count(self):
        return 1 if self.page.exists(self.sel) else 0

    def is_visible(self):
        return self.page.exists(self.sel) and self.sel not in self.page.hidden

    def click(self, timeout=None):
        if ("click", self.sel) in self.page.fail:
            raise TimeoutError(f"click {self.sel}")
        self.page.actions.append(("click", self.sel))
        self.page.hidden.discard(self.page.reveals.get(self.sel))

    def wait_for(self, state=None, timeout=None):
        if not self.is_visible():
            raise TimeoutError(self.sel)

    def fill(self, value, timeout=None):
        if ("fill", self.sel) in self.page.fail:
            raise TimeoutError(f"fill {self.sel}")
        self.page.actions.append(("fill", self.sel, value))

    def set_input_files(self, value, timeout=None):
        self.page.actions.append(("upload", self.sel, value))


class _Page:
    """Just enough of a Playwright page for the résumé field."""
    def __init__(self, present, hidden=(), reveals=None, fail=()):
        self.present, self.hidden = set(present), set(hidden)
        self.reveals, self.actions, self.fail = reveals or {}, [], set(fail)

    def exists(self, sel):
        return sel in self.present

    def locator(self, sel):
        return _Loc(self, sel)

    def wait_for_timeout(self, _ms):
        pass

    def evaluate(self, *_a):
        return 0


_BOX, _BTN, _FILE = "[id='resume_text']", "[data-testid='resume-text']", \
    "input[type='file'][id='resume']"


def _paste_answers():
    return [{"field": "resume_text", "kind": "paste", "value": "TAILORED", "label": "Resume/CV",
             "fallback": {"field": "resume", "kind": "file", "value": "/tmp/cv.pdf",
                          "label": "Resume/CV"}}]


def test_fill_clicks_enter_manually_then_pastes():
    page = _Page({_BOX, _BTN, _FILE}, hidden={_BOX}, reveals={_BTN: _BOX})
    answers = _paste_answers()
    assert gh._fill_form(page, answers, lambda _m: None) == []
    assert page.actions == [("click", _BTN), ("fill", _BOX, "TAILORED")]
    assert answers[0]["kind"] == "paste"


def test_fill_pastes_into_an_already_visible_box():
    page = _Page({_BOX, _FILE})
    assert gh._fill_form(page, _paste_answers(), lambda _m: None) == []
    assert page.actions == [("fill", _BOX, "TAILORED")]


@pytest.mark.parametrize("present, hidden", [
    ({_FILE}, set()),                        # no paste option on the live form
    ({_BOX, _BTN, _FILE}, {_BOX}),           # the button doesn't reveal the box
])
def test_fill_falls_back_to_file_upload(present, hidden):
    page = _Page(present, hidden=hidden)   # no `reveals`: clicking does nothing
    _assert_fell_back(page)


@pytest.mark.parametrize("fail", [("click", _BTN), ("fill", _BOX)])
def test_fill_playwright_error_on_the_paste_box_falls_back_to_file(fail):
    page = _Page({_BOX, _BTN, _FILE}, hidden={_BOX}, reveals={_BTN: _BOX}, fail={fail})
    _assert_fell_back(page)


def _assert_fell_back(page):
    answers, logs = _paste_answers(), []
    assert gh._fill_form(page, answers, logs.append) == []
    assert page.actions[-1] == ("upload", _FILE, "/tmp/cv.pdf")
    assert not any(a[0] == "fill" for a in page.actions)
    assert answers[0]["kind"] == "file"     # the result reports what was really sent
    assert any("uploading the file instead" in m for m in logs)


# ── runner: tailoring is bound once per run, from the résumé's text ──────────

class _Resp:
    def __init__(self, data):
        self._data, self.status_code = data, 200

    def json(self):
        return self._data

    def raise_for_status(self):
        pass


class _Client:
    def __init__(self, routes):
        self.routes = routes

    def get(self, url, params=None):
        return _Resp(next(v for k, v in self.routes.items() if url.endswith(k)))

    def close(self):
        pass


def _gh_routes():
    return {"/a/jobs": {"jobs": [{"id": 1, "title": "Backend SRE", "location": {"name": "Remote"},
                                  "company_name": "A", "absolute_url": "u"}]},
            "/a/jobs/1": {"title": "Backend SRE", "company_name": "A",
                          "content": "&lt;p&gt;Go, Kubernetes&lt;/p&gt;", "questions": [_RESUME_Q]}}


@pytest.fixture
def gh_run(tmp_path, mocker):
    sent = []
    mocker.patch.object(gh, "_launch_browser")
    mocker.patch.object(gh, "_apply_to_job", side_effect=lambda _p, job, answers, *_a: sent.append(
        answers) or {**job, "status": "prepared"})

    def run(resume_name="cv.txt", resume_bytes=RESUME.encode(), **kw):
        resume = tmp_path / resume_name
        resume.write_bytes(resume_bytes)
        out = gh.run_greenhouse_apply(boards="a", first_name="Ada", last_name="L", email="a@x.io",
                                      resume_path=str(resume), client=_Client(_gh_routes()),
                                      ledger_path=str(tmp_path / "l.json"), **kw)
        return out, sent
    return run


def test_runner_pastes_tailored_resume(gh_run):
    seen = {}

    def tailor(resume_text, job_data):
        seen.update(resume=resume_text, title=job_data["title"])
        return "TAILORED CV"

    out, sent = gh_run(resume_tailor=rt.Tailor(rewrite=tailor))
    assert seen == {"resume": RESUME, "title": "Backend SRE"}
    assert [(a["field"], a["value"]) for a in sent[0]] == [("resume_text", "TAILORED CV")]
    assert len(out["applied"]) == 1


def test_runner_without_tailoring_uploads_file(gh_run):
    out, sent = gh_run()
    assert [a["kind"] for a in sent[0]] == ["file"]
    assert len(out["applied"]) == 1


def test_runner_unreadable_resume_uploads_file_and_warns(gh_run):
    calls = []
    out, sent = gh_run(resume_name="cv.pdf", resume_bytes=b"%PDF",
                       resume_tailor=rt.Tailor(rewrite=lambda r, j: calls.append(1) or "x"))
    assert calls == [] and [a["kind"] for a in sent[0]] == ["file"]
    assert any("tailor_resume" in w for w in out["warnings"])


def test_runner_tailor_crash_still_applies_with_file(gh_run):
    def tailor(_r, _j):
        raise RuntimeError("provider 500")
    out, sent = gh_run(resume_tailor=rt.Tailor(rewrite=tailor))
    assert [a["kind"] for a in sent[0]] == ["file"]
    assert len(out["applied"]) == 1


def test_runner_with_resume_folder_tailors_the_picked_variant(tmp_path, mocker):
    """resume_path = a folder: "Backend SRE" ties swe/infra on the title, the JD
    (Kubernetes) breaks it → the infra variant is the base, swe the supplement."""
    folder = tmp_path / "cvs"
    folder.mkdir()
    (folder / "swe_cv.txt").write_text(RESUME, encoding="utf-8")
    (folder / "infra_cv.txt").write_text(RESUME.replace("Led migration", "Ran"), encoding="utf-8")
    sent, seen = [], {}
    mocker.patch.object(gh, "_launch_browser")
    mocker.patch.object(gh, "_apply_to_job", side_effect=lambda _p, job, answers, *_a: sent.append(
        answers) or {**job, "status": "prepared"})

    def tailor(resume_text, job_data, supplement=""):
        seen.update(base=resume_text, supplement=supplement)
        return "TAILORED CV"

    out = gh.run_greenhouse_apply(boards="a", first_name="Ada", last_name="L", email="a@x.io",
                                  resume_path=str(folder), client=_Client(_gh_routes()),
                                  ledger_path=str(tmp_path / "l.json"),
                                  resume_tailor=rt.Tailor(rewrite=tailor))
    assert "Ran to Kubernetes" in seen["base"] and "Led migration" in seen["supplement"]
    assert sent[0][0]["value"] == "TAILORED CV"
    assert out["applied"][0]["resume"] == "infra_cv.txt"


def test_runner_with_resume_folder_uploads_the_picked_variant(tmp_path, mocker):
    folder = tmp_path / "cvs"
    folder.mkdir()
    for n in ("swe_cv.txt", "infra_cv.txt"):
        (folder / n).write_text(RESUME, encoding="utf-8")
    sent = []
    mocker.patch.object(gh, "_launch_browser")
    mocker.patch.object(gh, "_apply_to_job", side_effect=lambda _p, job, answers, *_a: sent.append(
        answers) or {**job, "status": "prepared"})
    gh.run_greenhouse_apply(boards="a", first_name="Ada", last_name="L", email="a@x.io",
                            resume_path=str(folder), client=_Client(_gh_routes()),
                            ledger_path=str(tmp_path / "l.json"))
    assert sent[0][0]["kind"] == "file" and sent[0][0]["value"].endswith("infra_cv.txt")


# ── hardening from the first live runs ───────────────────────────────────────

def test_pdf_ligatures_are_folded():
    assert rt._normalize("Airﬂow workﬂows, oﬀering ﬁnance") == \
        "Airflow workflows, offering finance"


_JD = "We want MLOps experience, PyTorch, C++ and Kubernetes. Go is a plus."


@pytest.mark.parametrize("extra, borrowed", [
    ("- Optimized MLOps pipelines", "MLOps"),
    ("- Trained models in PyTorch", "PyTorch"),
    ("- Wrote C++ services", "C++"),
    ("- WROTE C++ SERVICES", "C++"),          # an all-caps bullet is scanned too
])
def test_accept_rejects_skills_borrowed_from_the_jd(extra, borrowed):
    text, why = rt.accept(TAILORED + "\n" + extra, RESUME, _IDENTITY, _JD)
    assert text == "" and borrowed in why


def test_accept_allows_jd_terms_the_original_states_and_new_headings():
    ok = TAILORED.replace("SKILLS", "PROFESSIONAL SKILLS FOR MLOPS ROLES")  # heading line
    assert rt.accept(ok, RESUME, _IDENTITY, _JD)[1] == ""           # Kubernetes / Go: in original
    # without a JD nothing can be borrowed from it, but an added skill is still one
    assert "no résumé version states: MLOps" in rt.accept(TAILORED + "\n- MLOps", RESUME, _IDENTITY)[1]


def test_accept_ignores_generic_caps_and_sentence_starts():
    jd = _JD + " US-based team working with IT and HR. Rust nice to have."
    extra = "\n- Worked with US and IT teams on Rust-free tooling"
    # US / IT / HR name no skill; "Rust" opens a JD sentence, so it is not
    # taken as a product name there (only mid-sentence mentions are).
    assert rt.accept(TAILORED + extra, RESUME, _IDENTITY, jd)[1] == ""


@pytest.mark.parametrize("jd, extra, borrowed", [
    ("Experience with Redis, Elasticsearch and Go.", "- Cached hot paths in Redis",
     "Redis"),
    ("You know Elasticsearch well.", "- Indexed logs in Elasticsearch", "Elasticsearch"),
    ("Pipelines on GCP with ELT tooling.", "- Ran ELT jobs on GCP", "ELT"),
    ("We write services in Go and Rust.", "- Wrote Go services and Rust tooling", "Rust"),
    ("Build Prompt Injection Defenses for agents.", "- Built Prompt Injection Defenses",
     "Injection"),
])
def test_accept_rejects_proper_nouns_and_acronyms_borrowed_from_the_jd(jd, extra, borrowed):
    """Seen in accepted rewrites before this check: Elasticsearch, Git, Redis,
    Rust, ELT and an invented 'Prompt Injection Defenses' passed because only
    mixed-case terms (PyTorch) were checked."""
    original = RESUME.replace("Go,", "Golang,").replace("Go services", "Golang services")
    text, why = rt.accept(TAILORED.replace("Go", "Golang") + "\n" + extra, original,
                          _IDENTITY, jd)
    assert text == "" and borrowed in why


@pytest.mark.parametrize("original_says, rewrite_says, jd", [
    ("ML pipelines", "Machine Learning pipelines", "Strong Machine Learning skills."),
    ("Application Load Balancer setup", "ALB setup", "Run the ALB and the CDN."),
])
def test_accept_allows_an_acronym_or_its_expansion(original_says, rewrite_says, jd):
    original = RESUME.replace("SQL reporting and dashboards", original_says)
    rewrite = TAILORED.replace("SQL reporting", rewrite_says)
    assert rt.accept(rewrite, original, _IDENTITY, jd)[1] == ""


def test_dropped_numbers_lists_lost_metrics():
    assert rt.dropped_numbers(TAILORED.replace("20000", "many"), RESUME) == ["20000"]
    assert rt.dropped_numbers(TAILORED, RESUME) == []


def test_save_copy_writes_the_resume(tmp_path, monkeypatch):
    monkeypatch.setenv("TAILORED_RESUME_DIR", str(tmp_path / "out"))
    path = rt.save_copy("CV", {"company_name": "Acme Inc.", "id": 42})
    assert path.endswith("acme-inc_42.txt") and open(path).read() == "CV"


def test_save_copy_keeps_odd_ids_inside_the_folder(tmp_path, monkeypatch):
    out = tmp_path / "out"
    monkeypatch.setenv("TAILORED_RESUME_DIR", str(out))
    path = rt.save_copy("CV", {"company_name": "../x", "id": "../../etc/passwd"})
    assert os.path.dirname(path) == str(out) and path.endswith("x_etc-passwd.txt")


def test_save_copy_never_overwrites_another_runs_copy(tmp_path, monkeypatch):
    """Two runs tailoring the same job: each copy survives (CodeRabbit, #179)."""
    monkeypatch.setenv("TAILORED_RESUME_DIR", str(tmp_path))
    job = {"company_name": "Acme", "id": 7}
    first, second = rt.save_copy("sent by run A", job), rt.save_copy("draft of run B", job)
    assert first.endswith("acme_7.txt") and second.endswith("acme_7_2.txt")
    assert open(first).read() == "sent by run A" and open(second).read() == "draft of run B"


def test_save_copy_is_safe_under_concurrent_writers(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    monkeypatch.setenv("TAILORED_RESUME_DIR", str(tmp_path))
    with ThreadPoolExecutor(8) as ex:
        paths = list(ex.map(lambda i: rt.save_copy(f"copy {i}", {"company_name": "A",
                                                                "id": 1}), range(16)))
    assert len(set(paths)) == 16
    assert sorted(open(p).read() for p in paths) == sorted(f"copy {i}" for i in range(16))


def test_save_copy_never_raises(monkeypatch, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv("TAILORED_RESUME_DIR", str(blocker / "sub"))
    assert rt.save_copy("CV", {}) == ""


# ── plural / singular: the JD's wording of a term the résumé states ──────────

@pytest.mark.parametrize("stated, jd_word", [("LLM", "LLMs"), ("API", "APIs"), ("VM", "VMs"),
                                             ("gRPC", "gRPC")])
def test_accept_folds_the_plural_of_a_stated_term(stated, jd_word):
    original = RESUME.replace("PostgreSQL", f"PostgreSQL, {stated}")
    rewrite = TAILORED.replace("PostgreSQL", f"PostgreSQL, {jd_word}")
    jd = f"Build with {jd_word} and Go."
    assert rt.accept(rewrite, original, _IDENTITY, jd)[1] == ""


def test_plural_folding_never_legitimises_a_different_term():
    original = RESUME.replace("PostgreSQL", "PostgreSQL, LLM")
    rewrite = TAILORED.replace("PostgreSQL", "PostgreSQL, LLMs, MLOps")
    text, why = rt.accept(rewrite, original, _IDENTITY, "LLMs and MLOps experience")
    assert text == "" and "MLOps" in why and "LLMs" not in why


# ── regressions from real runs (Dec 2026 logs, greenhouse/ats_apply) ────────
# A backend résumé shaped like the one the guard checks in production: these
# are the borrowed terms the model actually slipped in, every one rejected.

BACKEND = """Jamie Chen
jamie@example.com | Taipei, Taiwan

EXPERIENCE
Senior Backend Engineer, Shopline (2021-2025)
- Built Python and Java microservices on AWS serving 3M users
- Ran Kafka pipelines ingesting 1TB/day into a Spark data lake
- Node.js BFF for the checkout page

Backend Engineer, Gogoro (2018-2021)
- Scala/Spark ETL and Airflow scheduling, cut job time by 40%

SKILLS
Python, Java, Scala, Kafka, Spark, Airflow, AWS, Docker, Kubernetes, MySQL"""

BACKEND_TAILORED = """Jamie Chen
jamie@example.com | Taipei, Taiwan

SKILLS
Python, Java, AWS, Kafka, Kubernetes, Docker, MySQL, Spark, Airflow, Scala

EXPERIENCE
Senior Backend Engineer, Shopline (2021-2025)
- Built Python and Java microservices on AWS serving 3M users
- Ran Kafka pipelines ingesting 1TB/day into a Spark data lake

Backend Engineer, Gogoro (2018-2021)
- Scala/Spark ETL and Airflow scheduling, cut job time by 40%"""

_BACKEND_ID = {"first_name": "Jamie", "last_name": "Chen", "email": "jamie@example.com"}


def test_real_shape_rewrite_is_accepted():
    jd = "Senior Backend Engineer: Python, Java, AWS, Kafka, Kubernetes."
    text, why = rt.accept(BACKEND_TAILORED, BACKEND, _BACKEND_ID, jd)
    assert why == "" and text.startswith("Jamie Chen")


@pytest.mark.parametrize("jd, bullet, borrowed", [
    # 'Senior Software Engineer, Front-End' — "Node.js" is not JavaScript.
    ("React and JavaScript front-end work", "- JavaScript front-end for checkout", ["JavaScript"]),
    ("AWS AppConfig and CloudWatch", "- Monitored services with CloudWatch and AppConfig",
     ["AppConfig", "CloudWatch"]),
    ("RabbitMQ and NoSQL stores", "- Messaging over RabbitMQ into NoSQL stores",
     ["NoSQL", "RabbitMQ"]),
    ("ML in PyTorch or TensorFlow, C++", "- Served PyTorch and TensorFlow models from C++",
     ["C++", "PyTorch", "TensorFlow"]),
    ("Evals with AutoEvals / OpenEvals", "- Evaluated LLM output with AutoEvals and OpenEvals",
     ["AutoEvals", "OpenEvals"]),
])
def test_real_borrowed_skills_are_rejected(jd, bullet, borrowed):
    text, why = rt.accept(BACKEND_TAILORED + "\n" + bullet, BACKEND, _BACKEND_ID, jd)
    assert text == ""
    assert why.startswith("terms from the job description")
    assert all(term in why for term in borrowed)


def test_a_term_from_another_resume_variant_is_allowed():
    """With a résumé library, the other variants are the candidate's facts too."""
    bullet = "- Built RAG services on LLMs with PyTorch"
    jd = "LLMs, PyTorch, RAG"
    assert rt.accept(BACKEND_TAILORED + "\n" + bullet, BACKEND, _BACKEND_ID, jd)[0] == ""
    other = "AI ENGINEER VERSION\n- PyTorch and LLM fine-tuning for RAG search"
    assert rt.accept(BACKEND_TAILORED + "\n" + bullet, BACKEND, _BACKEND_ID, jd,
                     facts=other)[1] == ""


# ── names the model adds on its own (no source, not in the JD) ─────────────

_SKILLS = "Python, Java, AWS, Kafka, Kubernetes, Docker, MySQL, Spark, Airflow, Scala"


@pytest.mark.parametrize("skills, added", [
    # Live 2026-12-23: shipped beside a real OpenSearch; the JD named neither.
    (f"- Observability & Tools: Kafka, Prometheus, Grafana\n- {_SKILLS}", ["Grafana", "Prometheus"]),
    (f"{_SKILLS}, PyTest", ["PyTest"]),
    (f"{_SKILLS}, gREST", ["gREST"]),
    (f"{_SKILLS} (Datadog)", ["Datadog"]),
])
def test_a_skill_no_source_states_is_rejected_even_when_the_jd_never_asks(skills, added):
    text, why = rt.accept(BACKEND_TAILORED.replace(_SKILLS, skills), BACKEND, _BACKEND_ID, "Java role")
    assert text == "" and why.startswith("tools or skills no résumé version states")
    assert all(a in why for a in added)
    # stated by another version of the résumé → the candidate's fact
    assert rt.accept(BACKEND_TAILORED.replace(_SKILLS, skills), BACKEND, _BACKEND_ID, "Java role",
                     facts=" ".join(added))[1] == ""


def test_a_tech_term_added_to_a_bullet_is_rejected():
    why = rt.accept(BACKEND_TAILORED + "\n- Traced requests with OpenTelemetry", BACKEND, _BACKEND_ID,
                    "Java role")[1]
    assert "OpenTelemetry" in why


@pytest.mark.parametrize("skills", [
    f"- Languages & Technologies: {_SKILLS}",       # the label is not a skill
    f"- Scripting: {_SKILLS}",
    f"{_SKILLS}, Data Pipelines",                   # a rephrased area, not a product
])
def test_labels_aliases_and_rephrased_areas_are_not_added_skills(skills):
    assert rt.accept(BACKEND_TAILORED.replace(_SKILLS, skills), BACKEND, _BACKEND_ID, "Java role")[1] == ""


def test_postgres_in_a_source_states_postgresql():
    assert rt._unsourced_names("SKILLS\nPostgreSQL, Golang", "- infra (K8S, Postgres, Go)") == []
    assert rt._unsourced_names("SKILLS\nKubernetes, Kafka", "- infra (K8S, Kafka)") == []
    assert rt._unsourced_names("SKILLS\nML, Kafka", "Machine Learning on Kafka") == []


def test_an_added_skill_is_retried_with_its_name():
    bad = BACKEND_TAILORED.replace(_SKILLS, _SKILLS + ", Grafana")
    ask = _Ask(bad, BACKEND_TAILORED)
    assert "Grafana" not in rt.tailor_with_checks(ask, BACKEND, "Java and Kafka role", identity=_BACKEND_ID)
    assert "Grafana" in ask.calls[1][1]


# ── the corrective-retry note ───────────────────────────────────────────────

def test_retry_feedback_names_what_the_check_found():
    why = rt.accept(BACKEND_TAILORED + "\n- PyTorch models", BACKEND, _BACKEND_ID,
                    "PyTorch")[1]
    note = rt.retry_feedback(why)
    assert "PyTorch" in note and "rejected" in note and "leave it out" in note


# ── ATS keyword plan (deterministic, before the LLM call) ───────────────────

_KNOWN = BACKEND + "\nOther version:\n- Terraform and CI/CD on GCP; gRPC APIs in Spring Boot"
_PLAN_JD = ("Senior Backend Engineer. Design distributed systems in Java and Go, run Kafka "
            "and Redis on AWS and Kubernetes, ship CI/CD with Terraform. Experience with "
            "Spring Boot, gRPC and Elasticsearch. Bonus: Rust, GCP.")


def test_keyword_plan_splits_the_jd_by_what_the_sources_state():
    plan = rt.keyword_plan(_PLAN_JD, _KNOWN)
    assert {"Java", "Kafka", "AWS", "Kubernetes", "CI/CD", "Terraform", "gRPC", "GCP",
            "Spring Boot"} <= set(plan.supported)
    assert {"Go", "Redis", "Elasticsearch", "Rust"} <= set(plan.unsupported)
    assert not set(plan.supported) & set(plan.unsupported)


def test_keyword_plan_drops_noise():
    plan = rt.keyword_plan(_PLAN_JD, _KNOWN)
    words = set(plan.supported) | set(plan.unsupported)
    assert not words & {"Engineer", "Senior", "Design", "Experience", "Bonus"}
    assert not words & {"CI", "CD", "Spring", "Boot"}   # inside CI/CD / Spring Boot


def test_keyword_plan_keeps_the_jds_spelling_of_a_phrase():
    plan = rt.keyword_plan("You know Spring Boot and Distributed Systems.",
                           "SKILLS\nspring boot, distributed systems")
    assert "Spring Boot" in plan.supported


def test_keyword_plan_counts_a_list_that_opens_a_sentence():
    assert "Redis" in rt.keyword_plan("Redis, Kafka and Go.", "Kafka").unsupported


def test_keyword_plan_ignores_half_terms_and_shorthand():
    # live: a résumé listed "SW, AI, Knowledge" and "Multi" as skills
    known = "SKILLS\n- AI: Multi-Agent Systems, Knowledge Assistant, Kafka\n- Built an SW platform on Kafka"
    plan = rt.keyword_plan("We need SW skills, Knowledge of Kafka and Multi tasking. The Knowledge base, SW.", known)
    assert plan.supported == ("Kafka",) and not {"SW", "Knowledge", "Multi"} & set(plan.unsupported)


def test_keyword_plan_empty_jd():
    assert rt.keyword_plan("", BACKEND) == rt.KeywordPlan()


# ── quality review: safe is not yet good ────────────────────────────────────

_PLAN = rt.KeywordPlan(supported=("Python", "Java", "Kafka", "AWS", "Kubernetes"))


def test_review_passes_a_focused_rewrite():
    assert rt.review(BACKEND_TAILORED, BACKEND, _PLAN) == []


def test_review_names_the_keywords_left_out():
    plan = rt.KeywordPlan(supported=("Python", "Airflow", "Scala", "Spark", "MySQL"))
    lean = "\n".join(ln for ln in BACKEND_TAILORED.splitlines()
                     if not any(w in ln for w in ("Spark", "Airflow", "Scala", "MySQL")))
    notes = rt.review(lean, BACKEND, plan)
    assert len(notes) == 1 and "Airflow" in notes[0] and "Spark" in notes[0]


def test_review_flags_lost_metrics_and_duplicates():
    vague = BACKEND_TAILORED.replace("serving 3M users", "at scale").replace(
        ", cut job time by 40%", "").replace("ingesting 1TB/day into", "into")
    assert any("state a number" in n for n in rt.review(vague, BACKEND, _PLAN))
    dup = BACKEND_TAILORED + "\n- Built Python and Java microservices on AWS serving 3M users."
    assert any("merge bullets" in n for n in rt.review(dup, BACKEND, _PLAN))


def test_metric_share_and_duplicates():
    assert rt.metric_share("- 20 services\n- no number\nnot a bullet") == 0.5
    assert rt.metric_share("no bullets") == 0.0
    assert rt.duplicate_bullets("- Built X on AWS\n- Built X on AWS.\n- Other") == ["Built X on AWS."]


def test_quality_prefers_coverage_metrics_and_no_duplicates():
    good = rt.quality(BACKEND_TAILORED, BACKEND, _PLAN)
    assert rt.quality(BACKEND_TAILORED.replace("Kafka", "streaming"), BACKEND, _PLAN) < good
    assert rt.quality(BACKEND_TAILORED + "\n- Built Python and Java microservices on AWS "
                      "serving 3M users", BACKEND, _PLAN) < good


# ── tailor_with_checks: rewrite → fact check → review, one retry ────────────

class _Ask:
    """A fake LLM: answers in order, recording the plan and the retry note."""
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def __call__(self, plan, feedback):
        self.calls.append((plan, feedback))
        a = self.answers.pop(0)
        if isinstance(a, BaseException):
            raise a
        return a


_TJD = "Backend role: Python, Java, Kafka, AWS and Kubernetes. Not PyTorch."


def _tailor(ask, logs=None):
    return rt.tailor_with_checks(ask, BACKEND, _TJD, identity=_BACKEND_ID,
                                 log=(logs.append if logs is not None else lambda _m: None),
                                 title="Backend")


def test_good_first_answer_costs_one_call_and_logs_the_metrics():
    ask, logs = _Ask(BACKEND_TAILORED), []
    assert _tailor(ask, logs) == BACKEND_TAILORED
    assert len(ask.calls) == 1 and ask.calls[0][1] == ""
    plan = ask.calls[0][0]
    assert "Kafka" in plan.supported and "PyTorch" in plan.unsupported
    assert any("ATS keywords" in m and "bullets with a number" in m for m in logs)


def test_unsafe_answer_is_retried_with_the_reason():
    ask = _Ask(BACKEND_TAILORED + "\n- Served PyTorch models", BACKEND_TAILORED)
    assert _tailor(ask) == BACKEND_TAILORED
    assert "PyTorch" in ask.calls[1][1] and "rejected" in ask.calls[1][1]


def test_unsafe_twice_uploads_the_file():
    bad = BACKEND_TAILORED + "\n- Served PyTorch models"
    ask, logs = _Ask(bad, bad), []
    assert _tailor(ask, logs) == ""
    assert len(ask.calls) == 2 and any("uploading the file" in m for m in logs)


_GENERIC = BACKEND_TAILORED.replace("Kafka", "streaming").replace("AWS", "the cloud")


def test_generic_answer_is_improved_and_the_better_one_kept():
    generic = _GENERIC
    ask = _Ask(generic, BACKEND_TAILORED)
    assert _tailor(ask) == BACKEND_TAILORED
    assert "Kafka" in ask.calls[1][1] and "not yet tailored" in ask.calls[1][1]


@pytest.mark.parametrize("second", [
    _GENERIC.replace("Java", "JVM"),                     # even fewer keywords: worse
    BACKEND_TAILORED + "\n- Served PyTorch models",      # unsafe
])
def test_generic_answer_is_kept_when_the_retry_is_not_better(second):
    assert _tailor(_Ask(_GENERIC, second)) == _GENERIC


def test_llm_error_is_not_retried():
    ask = _Ask(RuntimeError("provider 500"), BACKEND_TAILORED)
    assert _tailor(ask) == "" and len(ask.calls) == 1


def test_supplement_counts_as_the_candidates_facts():
    with_go = BACKEND_TAILORED + "\n- Wrote Go services"
    jd = _TJD + " Experience in Go is a plus."
    assert rt.tailor_with_checks(_Ask(with_go, with_go), BACKEND, jd, identity=_BACKEND_ID) == ""
    out = rt.tailor_with_checks(_Ask(with_go), BACKEND, jd, supplement="- Go services at X",
                                identity=_BACKEND_ID)
    assert out == with_go


def test_title_case_headings_are_not_product_names():
    jd = ("What You Will Do\n- Build services in Go\nOur Benefits And Perks\n"
          "Working At Acme Is Fun")
    proper, _ = rt._jd_names(jd)
    assert "Go" in proper
    assert not proper & {"You", "Will", "Our", "Benefits", "Perks", "Working", "Fun"}


def test_seniority_copied_from_the_job_title_is_rejected():
    """Real run (reddit/8018513): the headline copied 'Staff' from the job
    title — a level the candidate never held."""
    jd = "We are hiring a Staff Machine Learning Engineer to build models."
    rewrite = BACKEND_TAILORED.replace("jamie@example.com |",
                                       "Staff Engineer\njamie@example.com |")
    text, why = rt.accept(rewrite, BACKEND, _BACKEND_ID, jd)
    assert text == "" and "Staff" in why


def test_keyword_plan_takes_keywords_only_from_skills_and_bullets():
    """Real run (reddit/8018513): 'Science' (from "Master of Science"), 'track
    record' (a summary phrase) and 'Insights' were planned as ATS keywords and
    the retry stuffed them into SKILLS."""
    known = ("ANA LEE\nSUMMARY\nProven track record of shipping insights.\n"
             "SKILLS\n- Python, Kafka\nEXPERIENCE\n- Built Kafka pipelines in Python\n"
             "EDUCATION\nNTU | Master of Science")
    jd = ("Machine Learning, Data Science, Insights. You have a proven track record "
          "with Python and Kafka.")
    plan = rt.keyword_plan(jd, known)
    assert set(plan.supported) == {"Python", "Kafka"}
    assert not {"Science", "Insights", "track record"} & set(plan.supported)
    assert not {"Science", "Insights"} & set(plan.unsupported)   # stated, just not skills


def test_a_lowercase_word_in_a_bullet_is_prose_not_a_skill():
    """Real run: 'Content', 'Business', 'Search' made it into SKILLS from
    "MCP content-search service" / "business problems" in the bullets."""
    known = ("SKILLS\n- Python, LangGraph\nEXPERIENCE\n- Built an MCP content-search "
             "service in Python\n- Solved business problems with LangGraph agents")
    jd = "Work on Content, Search and Business with Python, LangGraph and MCP."
    assert set(rt.keyword_plan(jd, known).supported) == {"Python", "LangGraph", "MCP"}


def test_wrapped_pdf_bullets_are_joined():
    assert rt._units("- Built a platform, improving speed by 60% and\nreducing costs "
                     "by 50%\nSKILLS") == ["- Built a platform, improving speed by 60% "
                                           "and reducing costs by 50%", "SKILLS"]


# ── a number stays with the work it measures ───────────────────────────────

def test_metric_moved_onto_different_work_is_rejected():
    moved = BACKEND_TAILORED.replace(
        "- Ran Kafka pipelines ingesting 1TB/day into a Spark data lake",
        "- Ran Kafka pipelines into a Spark data lake serving 3M users")
    text, why = rt.accept(moved, BACKEND, _BACKEND_ID)
    assert text == "" and "different work" in why and "3" in why


def test_metric_kept_with_its_work_passes_and_merges_are_fine():
    merged = BACKEND_TAILORED.replace(
        "- Ran Kafka pipelines ingesting 1TB/day into a Spark data lake",
        "- Ran Kafka pipelines ingesting 1TB/day into a Spark data lake on AWS, "
        "next to Python services serving 3M users")
    assert rt.misattributed_metrics(BACKEND_TAILORED, BACKEND) == []
    assert rt.misattributed_metrics(merged, BACKEND) == []


def test_metric_from_another_variant_keeps_its_home():
    other = "- Containerised 15 services with Docker"
    rewrite = BACKEND_TAILORED + "\n- Containerised 15 services with Docker"
    assert rt.misattributed_metrics(rewrite, BACKEND + "\n" + other) == []
    wrong = BACKEND_TAILORED + "\n- Tuned 15 Airflow DAG schedules for finance reports"
    assert rt.misattributed_metrics(wrong, BACKEND + "\n" + other) != []


def test_fact_check_retry_repeats_the_whole_never_claim_list():
    """Real run (reddit/8018513): the retry fixed 'Ray' and borrowed 'PyTorch'
    instead — the note now names every unsupported requirement."""
    ask = _Ask(BACKEND_TAILORED + "\n- Served PyTorch models", BACKEND_TAILORED)
    rt.tailor_with_checks(ask, BACKEND, _TJD + " Ray and TensorFlow welcome.",
                          identity=_BACKEND_ID)
    note = ask.calls[1][1]
    assert "PyTorch" in note and "TensorFlow" in note and "None of these may appear" in note


def test_number_retry_note_says_to_delete_the_number():
    """Live gpt-4o-mini: wrote '5 years of experience' (worked out from the
    dates) twice; the note now says to delete it, not re-estimate it."""
    ask = _Ask(BACKEND_TAILORED + "\n- 5 years of Kafka", BACKEND_TAILORED)
    assert _tailor(ask) == BACKEND_TAILORED
    assert "Delete every occurrence" in ask.calls[1][1] and "5" in ask.calls[1][1]


# ── the tailored résumé as a PDF (Workday) ──────────────────────────────────

def test_resume_html_keeps_the_text_and_escapes_it():
    page = rt.resume_html("Ada Lovelace\nada@example.com\n\nSKILLS\n- C++ & <SQL>\n"
                          "Engineer | Acme | 2020 - 2024")
    assert "<h1>Ada Lovelace</h1>" in page and "<h2>SKILLS</h2>" in page
    assert "- C++ &amp; &lt;SQL&gt;" in page
    assert "<p class=role>Engineer | Acme | 2020 - 2024</p>" in page


def test_same_words_ignores_line_breaks_but_not_lost_text():
    assert rt._same_words("Built Kafka\npipelines at Acme", "Built Kafka pipelines at Acme")
    assert not rt._same_words("Built Kafka", "Built Kafka pipelines at Acme")


def test_tailored_pdf_never_raises_and_rejects_an_unreadable_file(tmp_path, monkeypatch):
    monkeypatch.setenv("TAILORED_RESUME_DIR", str(tmp_path))

    class Boom:
        def launch(self, **_kw):
            raise RuntimeError("no browser")
    assert rt.tailored_pdf(TAILORED, _IDENTITY, {"id": "../R1", "company_name": "Acme"}, Boom()) == ""
    assert [p.name for p in (tmp_path / "pdf").iterdir()] == ["Acme_-R1"]     # stays inside the folder
