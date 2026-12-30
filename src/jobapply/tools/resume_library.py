"""Several role-specific résumés, one picked per job.

``resume_path`` may name one file (the old behaviour) or a **folder** (or a
comma-separated list of files) of role variants of the same person's résumé —
e.g. ``swe_template.pdf``, ``ai_eng_template.pdf``, ``infra_eng_template.pdf``.
For each job the variant whose role best matches the job title (then the job
description, when the ATS gives one) is the résumé that job gets:

- forms that take a **file** upload the picked variant (every adapter reads
  ``profile["resume_path"]``);
- forms with a **paste** box (Greenhouse "Enter manually") get, with
  ``tailor_resume`` on, the picked variant rewritten toward the job — and the
  other variants are passed as supplementary facts the rewrite may borrow a
  bullet or skill from (still checked by ``resume_tailor.accept()`` against the
  union of the variants: a number or a JD skill none of them states is refused).

Picking is deterministic keyword scoring: no LLM call, free, explainable in the
run log. A variant's role comes from its file name (``ai`` / ``infra`` /
``swe`` …), else from the headline of its text.
"""
import os
import re
from collections.abc import Callable
from dataclasses import dataclass

from src.jobapply.tools.resume_tailor import Tailor, bind_tailor, load_resume_text

RESUME_EXTS = (".pdf", ".docx", ".doc", ".txt", ".md")
MAX_SUPPLEMENT_CHARS = 30000

# role → (file-name tokens, job-title / JD phrases). Order is the tie-break
# order for the file-name match only.
ROLES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "ai": (("ai", "ml", "llm", "genai", "mle", "ds"),
           ("ai", "ml", "machine learning", "llm", "llms", "genai", "gen ai", "generative",
            "deep learning", "nlp", "computer vision", "mlops", "data scientist",
            "applied scientist", "research engineer", "forward deployed", "fde", "agent",
            "agents", "agentic", "rag", "prompt")),
    "infra": (("infra", "sre", "devops", "platform", "cloud", "ops", "sysdev"),
              ("infra", "infrastructure", "sre", "site reliability", "reliability", "devops",
               "platform", "cloud", "kubernetes", "k8s", "terraform", "observability",
               "production engineer", "systems engineer", "system development", "network",
               "devsecops", "release engineer", "build engineer")),
    "swe": (("swe", "sde", "backend", "be", "fullstack", "fs", "software", "dev"),
            ("backend", "back end", "back-end", "software engineer", "software developer",
             "swe", "sde", "full stack", "fullstack", "full-stack", "api", "microservices",
             "distributed systems")),
}
# A narrower résumé beside a general one: (its general role, file-name tokens, title
# phrases). It gets the jobs whose title says so; without one the general file does.
SPECIALISTS: dict[str, tuple[str, tuple[str, ...], tuple[str, ...]]] = {
    "fde": ("ai", ("fde",), ("forward deployed", "forward deployment", "fde")),
    "sre": ("infra", ("sre",), ("sre", "site reliability", "reliability", "production engineer")),
    "fullstack": ("swe", ("fullstack", "fs", "stack"), ("full stack", "fullstack", "full-stack")),
    "backend": ("swe", ("backend", "be"), ("backend", "back end", "back-end")),
}
DEFAULT_ROLE = "swe"  # a generic job ("Engineer III") gets the general résumé


@dataclass(frozen=True)
class Variant:
    path: str
    role: str
    text: str = ""

    @property
    def name(self) -> str:
        return os.path.basename(self.path)


def _has(text: str, phrase: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])", text) is not None


def _hits(text: str, phrases) -> list[str]:
    t = (text or "").lower()
    return [p for p in phrases if _has(t, p)]


def _family(role: str) -> str:
    return SPECIALISTS[role][0] if role in SPECIALISTS else role


def role_of(path: str, text: str = "") -> str:
    """The role a résumé file is for: its file name's tokens first
    (``ai_eng_template.pdf`` → ai), else its headline (the first ~300 chars)."""
    stem = os.path.splitext(os.path.basename(path))[0].lower()
    tokens = set(re.split(r"[^a-z0-9]+", stem))
    general = next((role for role, (names, _) in ROLES.items() if tokens & set(names)), None)
    for role, (family, names, _) in SPECIALISTS.items():
        if tokens & set(names) and (general in (None, family) or role == "fde"):
            return role                  # "ai_backend" stays an AI résumé
    if general:
        return general
    head = (text or "")[:300]
    scores = {role: len(_hits(head, terms)) for role, (_, terms) in ROLES.items()}
    best = max(scores, key=scores.get)
    return best if scores[best] else DEFAULT_ROLE


def resume_files(resume_path: str) -> list[str]:
    """The résumé files ``resume_path`` names: a file, a comma-separated list of
    files, or a folder's résumé files (not recursive). Missing files dropped."""
    path = (resume_path or "").strip()
    if not path:
        return []
    if os.path.isdir(path):
        return sorted(os.path.join(path, f) for f in os.listdir(path)
                      if f.lower().endswith(RESUME_EXTS) and not f.startswith(".")
                      and os.path.isfile(os.path.join(path, f)))
    if os.path.isfile(path):
        return [path]
    return [p for p in (s.strip() for s in path.split(",")) if p and os.path.isfile(p)]


def available(resume_path: str) -> bool:
    return bool(resume_files(resume_path))


class ResumeLibrary:
    """The role variants of one candidate's résumé."""

    def __init__(self, variants: list[Variant]):
        self.variants = variants

    @classmethod
    def load(cls, resume_path: str) -> "ResumeLibrary":
        variants = []
        for p in resume_files(resume_path):
            text = load_resume_text(p)
            variants.append(Variant(path=p, role=role_of(p, text), text=text))
        return cls(variants)

    def pick(self, title: str, jd: str = "") -> tuple[Variant, str]:
        """``(variant, why)`` for a job: most role phrases in the title wins,
        then in the description; nothing matched → the general (swe) variant."""
        if len(self.variants) == 1:
            return self.variants[0], "only résumé"
        fde = next((v for v in self.variants if v.role == "fde"), None)
        named = _hits(title, SPECIALISTS["fde"][2])
        if fde and named:                    # however many AI or infra words the title has
            return fde, f"title: {named[0]}"
        best, best_key, why = None, None, ""
        # A tie goes to the family listed first, so "Software Engineer, Infrastructure" is infra.
        order = [*ROLES]
        for v in sorted(self.variants, key=lambda v: order.index(_family(v.role))
                        if _family(v.role) in order else len(order)):
            terms = ROLES.get(_family(v.role), ((), ()))[1]
            in_title, in_jd = _hits(title, terms), _hits(jd, terms)
            key = (len(in_title), min(len(in_jd), 10))
            if best_key is None or key > best_key:
                best, best_key = v, key
                why = (f"title: {', '.join(in_title[:3])}" if in_title
                       else f"description: {', '.join(in_jd[:3])}" if in_jd else "")
        if best_key == (0, 0):
            best = next((v for v in self.variants if _family(v.role) == DEFAULT_ROLE), self.variants[0])
            why = "no role signal — general résumé"
        return self._narrowest(_family(best.role), title) or best, why

    def _narrowest(self, family: str, title: str) -> Variant | None:
        """Inside one family: the specialist the title names, else the general file."""
        mine = {v.role: v for v in reversed(self.variants) if _family(v.role) == family}
        for role, (_, _, phrases) in SPECIALISTS.items():
            if role in mine and _hits(title, phrases):
                return mine[role]
        return mine.get(family)

    def supplement(self, chosen: Variant) -> str:
        """The other variants' text, as extra facts for a rewrite of ``chosen``."""
        # Role files share most bullets; said once is enough, and leaves room for all.
        seen, parts = {ln.strip() for ln in chosen.text.splitlines()}, []
        for v in self.variants:
            if v is chosen or not v.text:
                continue
            kept = []
            for line in v.text.splitlines():
                bullet = line.strip()[:2] in ("- ", "• ", "* ")
                if not (bullet and line.strip() in seen):
                    kept.append(line)
                if bullet:
                    seen.add(line.strip())
            parts.append(f"[{v.name}]\n" + "\n".join(kept))
        return "\n\n".join(parts)[:MAX_SUPPLEMENT_CHARS]


def bind_resumes(tailor: Tailor | None, resume_path: str, profile: dict,
                 log: Callable[[str], None], warnings: list[str]
                 ) -> Callable[[str, str], dict]:
    """``for_job(title, jd="") -> profile`` — the profile a job's form is
    filled from: ``resume_path`` set to the picked variant and
    ``tailor_resume`` bound to it (None when tailoring is off).

    One file: the same profile for every job (tailor bound once, as before).
    The variants' tailors are bound lazily, the first time a job picks one."""
    files = resume_files(resume_path)
    if len(files) <= 1:
        profile["resume_path"] = files[0] if files else resume_path
        profile["tailor_resume"] = bind_tailor(tailor, profile["resume_path"], profile,
                                               log, warnings)
        return lambda _title, _jd="": profile

    library = ResumeLibrary.load(resume_path)
    log("Résumé library: " + ", ".join(f"{v.name} ({v.role})" for v in library.variants)
        + " — one picked per job")
    # Anything that reads the shared profile outside a job sees a real file.
    profile["resume_path"] = library.pick("")[0].path
    profile["tailor_resume"] = None
    roles = [v.role for v in library.variants]
    dupes = sorted({r for r in roles if roles.count(r) > 1})
    if dupes:
        warnings.append(f"résumé library: several files for role(s) {', '.join(dupes)} — "
                        "name them with ai / infra / swe so each role has one")
    bound: dict[str, Callable[[dict], str] | None] = {}

    def for_job(title: str, jd: str = "") -> dict:
        variant, why = library.pick(title, jd)
        log(f"📄 résumé for '{title[:60]}': {variant.name}" + (f" ({why})" if why else ""))
        if variant.path not in bound:
            supplement = library.supplement(variant)
            bound[variant.path] = bind_tailor(tailor, variant.path, profile, log, warnings,
                                              supplement=supplement)
        return {**profile, "resume_path": variant.path, "resume_variant": variant.name,
                "tailor_resume": bound[variant.path]}
    return for_job
