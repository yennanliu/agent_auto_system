from pathlib import Path

import yaml
from crewai import Agent, Crew, Process, Task

_CFG = Path(__file__).parent / "config"

with open(_CFG / "agents.yaml", encoding="utf-8") as _f:
    _AGENTS = yaml.safe_load(_f)
with open(_CFG / "tasks.yaml", encoding="utf-8") as _f:
    _TASKS = yaml.safe_load(_f)


def _single(agent_key: str, task_key: str, llm) -> Crew:
    agent = Agent(config=_AGENTS[agent_key], verbose=False, llm=llm)
    task = Task(config={**_TASKS[task_key], "agent": agent})
    return Crew(agents=[agent], tasks=[task], process=Process.sequential, verbose=False)


class PostingLocatorCrew:
    """Points at the lines of a page that are the job description. No tools."""

    def __init__(self, llm=None):
        self._llm = llm

    def crew(self) -> Crew:
        return _single("posting_locator", "locate_posting_task", self._llm)


class ResumeReviewCrew:
    """Scores a tailored résumé against its job. No tools; run it on another
    model than the one that wrote the résumé."""

    def __init__(self, llm=None):
        self._llm = llm

    def crew(self) -> Crew:
        return _single("resume_reviewer", "review_resume_task", self._llm)
