"""Résumé library (resume_path = a folder of role variants): role detection,
the per-job pick, the per-job profile, the supplement plumbing into the
tailor and accept(), and the layout-mode re-read of shredded PDFs."""
import pytest

from src.jobapply.tools import resume_library as rl
from src.jobapply.tools import resume_tailor as rt

BASE = """Ada Lovelace
ada@example.com
{headline}

EXPERIENCE
Senior Engineer, Acme (2019-2024)
- {bullet}

SKILLS
{skills}"""

VARIANTS = {
    "swe_template.txt": dict(headline="Backend Software Engineer",
                             bullet="Built Go APIs serving 20000 requests per second",
                             skills="Go, Python, PostgreSQL"),
    "ai_eng_template.txt": dict(headline="AI Engineer",
                                bullet="Shipped RAG agents evaluated on 300 cases",
                                skills="Python, LangGraph, PyTorch"),
    "infra_eng_template.txt": dict(headline="Infrastructure / SRE",
                                   bullet="Ran Kubernetes on 500 clusters",
                                   skills="Kubernetes, Terraform, AWS"),
}


@pytest.fixture
def lib_dir(tmp_path):
    for name, parts in VARIANTS.items():
        (tmp_path / name).write_text(BASE.format(**parts), encoding="utf-8")
    (tmp_path / ".DS_Store").write_bytes(b"\0")
    (tmp_path / "notes.json").write_text("{}")
    return tmp_path


# ── files and roles ───────────────────────────────────────────────────────────

def test_resume_files_folder_list_and_single(lib_dir):
    files = rl.resume_files(str(lib_dir))
    assert [p.rsplit("/", 1)[1] for p in files] == sorted(VARIANTS)  # no dotfiles / json
    one = str(lib_dir / "swe_template.txt")
    assert rl.resume_files(one) == [one]
    two = f"{one}, {lib_dir / 'ai_eng_template.txt'}, /nope.pdf"
    assert len(rl.resume_files(two)) == 2
    assert rl.resume_files("") == [] and not rl.available("/does/not/exist")


@pytest.mark.parametrize("name, text, role", [
    ("ai_eng_template.pdf", "", "ai"),
    ("resume_ML.pdf", "", "ai"),
    ("infra_eng_template.pdf", "", "infra"),
    ("cv-sre.pdf", "", "sre"),
    ("swe_template.pdf", "", "swe"),
    ("resume_BE_V17.pdf", "", "backend"),
    ("cv.pdf", "Jane Doe\nSite Reliability Engineer", "infra"),  # headline fallback
    ("cv.pdf", "Jane Doe", "swe"),                                # nothing → default
])
def test_role_of(name, text, role):
    assert rl.role_of(f"/x/{name}", text) == role


# ── pick ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("title, want", [
    ("Senior Backend Engineer", "swe_template.txt"),
    ("Machine Learning Engineer", "ai_eng_template.txt"),
    ("Forward Deployed Engineer", "ai_eng_template.txt"),
    ("Site Reliability Engineer", "infra_eng_template.txt"),
    ("Platform Engineer, Kubernetes", "infra_eng_template.txt"),
    ("Staff Engineer", "swe_template.txt"),          # no signal → general
    ("Remaining in Maintenance", "swe_template.txt"),  # "ai" only as a whole word
])
def test_pick_by_title(lib_dir, title, want):
    v, why = rl.ResumeLibrary.load(str(lib_dir)).pick(title)
    assert v.name == want and why


def test_pick_uses_description_when_title_is_generic(lib_dir):
    lib = rl.ResumeLibrary.load(str(lib_dir))
    v, why = lib.pick("Senior Engineer", "You will run Kubernetes and Terraform for our cloud")
    assert v.name == "infra_eng_template.txt" and why.startswith("description")


def test_supplement_is_the_other_variants(lib_dir):
    lib = rl.ResumeLibrary.load(str(lib_dir))
    swe = next(v for v in lib.variants if v.role == "swe")
    sup = lib.supplement(swe)
    assert "500 clusters" in sup and "300 cases" in sup and "20000" not in sup


# ── bind_resumes ──────────────────────────────────────────────────────────────

def _profile():
    return {"first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.com"}


def test_bind_single_file_keeps_old_behaviour(lib_dir):
    calls = []
    tailor = rt.Tailor(rewrite=lambda r, j: calls.append((r, j)) or "x")
    profile, logs, warnings = _profile(), [], []
    path = str(lib_dir / "swe_template.txt")
    for_job = rl.bind_resumes(tailor, path, profile, logs.append, warnings)
    jp = for_job("Machine Learning Engineer")
    assert jp is profile and jp["resume_path"] == path
    assert jp["tailor_resume"]({"title": "t"}) == "x"
    assert calls[0][0].startswith("Ada Lovelace")  # two positional args, no supplement


def test_bind_library_picks_per_job_and_passes_supplement(lib_dir):
    calls = []

    def rewrite(resume, job, supplement=""):
        calls.append((resume, supplement))
        return "tailored"

    profile, logs, warnings = _profile(), [], []
    for_job = rl.bind_resumes(rt.Tailor(rewrite=rewrite), str(lib_dir), profile,
                              logs.append, warnings)
    assert profile["resume_path"].endswith("swe_template.txt")  # shared profile: a real file
    ai = for_job("LLM Engineer")
    infra = for_job("SRE")
    assert ai["resume_path"].endswith("ai_eng_template.txt")
    assert infra["resume_path"].endswith("infra_eng_template.txt")
    assert ai["resume_variant"] == "ai_eng_template.txt"
    assert profile["resume_path"].endswith("swe_template.txt")  # not mutated per job
    assert ai["tailor_resume"]({"title": "LLM Engineer"}) == "tailored"
    base, sup = calls[0]
    assert "RAG agents" in base and "500 clusters" in sup and "RAG agents" not in sup
    assert any("résumé for 'LLM Engineer': ai_eng_template.txt" in m for m in logs)
    assert any(m.startswith("Résumé library:") for m in logs) and not warnings
    assert for_job("LLM Engineer")["tailor_resume"] is ai["tailor_resume"]  # bound once


def test_bind_library_without_tailor_still_picks_files(lib_dir):
    for_job = rl.bind_resumes(None, str(lib_dir), _profile(), lambda m: None, [])
    jp = for_job("DevOps Engineer")
    assert jp["resume_path"].endswith("infra_eng_template.txt") and jp["tailor_resume"] is None


def test_bind_library_warns_on_duplicate_roles(tmp_path):
    for n in ("ai_a.txt", "ai_b.txt"):
        (tmp_path / n).write_text("Ada Lovelace\nAI", encoding="utf-8")
    warnings = []
    rl.bind_resumes(None, str(tmp_path), _profile(), lambda m: None, warnings)
    assert warnings and "ai" in warnings[0]


# ── accept(facts=…) ───────────────────────────────────────────────────────────

ORIGINAL = BASE.format(**VARIANTS["swe_template.txt"])
OTHER = BASE.format(**VARIANTS["infra_eng_template.txt"])
JD = "We want Kubernetes and Terraform experience."
BORROWED = """Ada Lovelace
ada@example.com
Backend Software Engineer

SKILLS
Go, Kubernetes, Terraform, PostgreSQL

EXPERIENCE
Senior Engineer, Acme (2019-2024)
- Ran Kubernetes on 500 clusters
- Built Go APIs serving 20000 requests per second"""


def test_accept_allows_facts_from_the_other_variants():
    assert rt.accept(BORROWED, ORIGINAL, _profile(), JD)[0] == ""  # alone: refused
    text, why = rt.accept(BORROWED, ORIGINAL, _profile(), JD, facts=OTHER)
    assert why == "" and "500 clusters" in text


def test_accept_with_facts_still_refuses_what_no_variant_states():
    bad = BORROWED.replace("500 clusters", "900 clusters")
    assert "900" in rt.accept(bad, ORIGINAL, _profile(), JD, facts=OTHER)[1]
    bad = BORROWED.replace("Terraform", "Terraform, PyTorch")
    why = rt.accept(bad, ORIGINAL, _profile(), JD + " PyTorch", facts=OTHER)[1]
    assert "PyTorch" in why


# ── shredded PDF text ─────────────────────────────────────────────────────────

def test_shredded_detection():
    assert rt._shredded("\n".join(["word"] * 100))
    assert not rt._shredded("\n".join(["a real line of résumé text here"] * 100))
    assert not rt._shredded("one\nword\nlines")  # too short to judge


def test_a_forward_deployed_title_gets_the_fde_variant_when_there_is_one(tmp_path):
    for name in ("ai_eng", "fde", "swe"):
        (tmp_path / f"{name}_template.txt").write_text(f"Ann Lee\n{name}")
    lib = rl.ResumeLibrary.load(str(tmp_path))
    jd = "LLM agents, RAG, machine learning, NLP"

    def pick(title):
        return lib.pick(title, jd)[0].name
    assert pick("Forward Deployed Engineer") == "fde_template.txt"
    assert pick("AI Engineer - FDE (Agentic, LLM)") == "fde_template.txt"
    assert pick("AI Engineer") == "ai_eng_template.txt"
    assert pick("Backend Software Engineer") == "swe_template.txt"
    (tmp_path / "fde_template.txt").unlink()
    lib = rl.ResumeLibrary.load(str(tmp_path))
    assert pick("Forward Deployed Engineer") == "ai_eng_template.txt"


def test_a_narrower_file_gets_the_titles_that_name_it(tmp_path):
    names = ("ai_eng", "backend", "fde", "fullstack", "infra_eng", "sre", "swe")
    for name in names:
        (tmp_path / f"{name}_template.txt").write_text(f"Ann Lee\n{name}\n- Shared bullet\n- Only {name}")
    lib = rl.ResumeLibrary.load(str(tmp_path))
    for title, want in {
        "Senior Backend Engineer": "backend",
        "Senior Backend Engineer (SRE / Reliability)": "sre", "Full Stack Engineer (Backend Leaning)": "fullstack",
        "Site Reliability Engineer": "sre", "Software Engineer, Infrastructure": "infra_eng",
        "Software Engineer": "swe", "Engineer III": "swe", "Machine Learning Engineer": "ai_eng",
        "Forward Deployed Engineer, Infrastructure": "fde",
    }.items():
        assert lib.pick(title)[0].name == f"{want}_template.txt", title
    extra = lib.supplement(lib.variants[0])
    assert "Shared bullet" not in extra and all(f"Only {n}" in extra for n in names[1:])


def test_a_lone_narrow_file_still_serves_its_whole_family(tmp_path):
    for name in ("backend", "infra", "ai_backend"):
        (tmp_path / f"{name}.txt").write_text("x")
    lib = rl.ResumeLibrary.load(str(tmp_path))
    assert {v.name: v.role for v in lib.variants} == {
        "ai_backend.txt": "ai", "backend.txt": "backend", "infra.txt": "infra"}
    assert lib.pick("Software Engineer")[0].name == "backend.txt"
