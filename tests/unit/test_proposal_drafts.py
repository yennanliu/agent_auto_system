"""proposal_drafts: parse pasted job posts and draft a proposal for each (no site access)."""
import json

import pytest

from src.automation import spec
from src.automation.flows import proposal_drafts_flow as pdf


def test_split_posts_titles_links_and_dedup():
    text = (
        "AI backend MVP\nhttps://contra.example/opportunity/a.\nBuild a FastAPI service.\n"
        "  -----  \n"
        "https://contra.example/opportunity/b\nLogo design\nFigma work.\n"
        "---\n\n---\n"
        "AI backend MVP\nhttps://contra.example/opportunity/a\n(dup)\n"
        "---\nNo link here\nJust text.\n"
        "---\nno link here\nsame title, different case\n"
    )
    posts = pdf.split_posts(text)
    assert [(p["title"], p["url"]) for p in posts] == [
        ("AI backend MVP", "https://contra.example/opportunity/a"),
        ("Logo design", "https://contra.example/opportunity/b"),
        ("No link here", ""),
    ]
    assert posts[0]["description"] == "https://contra.example/opportunity/a.\nBuild a FastAPI service."
    assert "Logo design" not in posts[1]["description"]


def test_split_posts_empty():
    assert pdf.split_posts("") == []
    assert pdf.split_posts("---\n  \n---") == []


class _Result:
    def __init__(self, raw):
        self.raw = raw


@pytest.fixture
def flow_env(mocker):
    mocker.patch.object(pdf, "append_log")
    mocker.patch("src.automation.harness.provider.resolve", return_value=(object(), "p", "m"))
    seen = []

    def kickoff_for(name):
        def crew(llm=None):
            class C:
                def kickoff(self, inputs):
                    seen.append((name, inputs))
                    if name == "GreenhouseRelevanceCrew":
                        return _Result(json.dumps({"relevant": "Sales" not in inputs["job_title"],
                                                   "reason": "not engineering"}))
                    if "Logo" in inputs["project_title"]:
                        return _Result("SKIP: no design experience")
                    return _Result(f"Proposal for {inputs['project_title']}. Question?")
            return type("Crew", (), {"crew": lambda self: C()})()
        return crew
    mocker.patch.object(pdf, "FreelancerProposalCrew", side_effect=kickoff_for("FreelancerProposalCrew"))
    mocker.patch.object(pdf, "GreenhouseRelevanceCrew", side_effect=kickoff_for("GreenhouseRelevanceCrew"))
    return seen


_POSTS = ("AI backend MVP\nhttps://contra.example/o/a\nFastAPI.\n---\n"
          "Logo design\nhttps://contra.example/o/b\nFigma.\n---\n"
          "Sales rep\nhttps://contra.example/o/c\nCold calls.\n")


def test_flow_drafts_declines_and_filters(flow_env):
    out = json.loads(pdf.ProposalDraftsFlow().kickoff(inputs={
        "jobs_text": _POSTS, "candidate_background": "Backend dev", "language": "Japanese",
        "task_filter": "engineering only"}))
    assert out["posts_found"] == 3
    assert out["drafted"] == [{"title": "AI backend MVP", "url": "https://contra.example/o/a",
                               "proposal": "Proposal for AI backend MVP. Question?"}]
    reasons = {s["url"]: s["reason"] for s in out["skipped"]}
    assert reasons["https://contra.example/o/b"] == "LLM declined: no design experience"
    assert reasons["https://contra.example/o/c"].startswith("filtered out")
    assert "Contra yourself" in out["note"]
    drafts = [i for name, i in flow_env if name == "FreelancerProposalCrew"]
    assert all(i["candidate_background"] == "Backend dev" for i in drafts)
    assert all(i["language"] == "Japanese" and i["platform"] == "Contra" for i in drafts)


def test_flow_caps_drafts(flow_env):
    out = json.loads(pdf.ProposalDraftsFlow().kickoff(inputs={
        "jobs_text": "A\n---\nB\n---\nC", "candidate_background": "dev", "max_drafts": 1}))
    assert [d["title"] for d in out["drafted"]] == ["A"]
    assert [s["reason"] for s in out["skipped"]] == ["max_drafts (1) reached"] * 2


def test_flow_requires_posts_and_background(mocker, tmp_path, monkeypatch):
    monkeypatch.setenv("CANDIDATE_BACKGROUND_FILE", str(tmp_path / "none.txt"))
    mocker.patch.object(pdf, "append_log")
    with pytest.raises(ValueError, match="candidate_background"):
        pdf.ProposalDraftsFlow().kickoff(inputs={"jobs_text": "A"})


def test_flow_rejects_unknown_language(mocker):
    mocker.patch.object(pdf, "append_log")
    with pytest.raises(ValueError, match="language"):
        pdf.ProposalDraftsFlow().kickoff(inputs={"jobs_text": "A", "candidate_background": "dev",
                                                 "language": "Klingon"})


def test_spec_is_side_effect_free():
    s = spec.REGISTRY["proposal_drafts"]
    assert s.side_effects == "none" and not s.browser
    ok, _ = s.validate({"drafted": [], "posts_found": 2})
    assert ok
    ok, why = s.validate({"drafted": [], "posts_found": 0})
    assert not ok and why == "no job posts parsed"


def test_empty_background_falls_back_to_saved_file(flow_env, tmp_path, monkeypatch):
    f = tmp_path / "bg.txt"
    f.write_text("  Saved backend background  \n", encoding="utf-8")
    monkeypatch.setenv("CANDIDATE_BACKGROUND_FILE", str(f))
    out = json.loads(pdf.ProposalDraftsFlow().kickoff(inputs={"jobs_text": "AI backend MVP"}))
    assert out["drafted_count"] == 1
    drafts = [i for name, i in flow_env if name == "FreelancerProposalCrew"]
    assert drafts[0]["candidate_background"] == "Saved backend background"


def test_explicit_background_wins_over_saved_file(flow_env, tmp_path, monkeypatch):
    f = tmp_path / "bg.txt"
    f.write_text("Saved", encoding="utf-8")
    monkeypatch.setenv("CANDIDATE_BACKGROUND_FILE", str(f))
    pdf.ProposalDraftsFlow().kickoff(inputs={"jobs_text": "A", "candidate_background": "Typed"})
    assert [i["candidate_background"] for n, i in flow_env if n == "FreelancerProposalCrew"] == ["Typed"]


def test_no_background_and_no_file_is_an_error(mocker, tmp_path, monkeypatch):
    mocker.patch.object(pdf, "append_log")
    monkeypatch.setenv("CANDIDATE_BACKGROUND_FILE", str(tmp_path / "missing.txt"))
    with pytest.raises(ValueError, match="candidate_background"):
        pdf.ProposalDraftsFlow().kickoff(inputs={"jobs_text": "A"})
