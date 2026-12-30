"""resume_tailor runs are copied to the résumé space — only the owner's, never fatally."""
import json

import pytest

from src.automation import spec
from src.jobapply import resume_space
from src.models import Job, Run

SCRIPT = """import json, pathlib, sys
result = json.load(sys.stdin)
if result.get("boom"):
    sys.exit("no network")
pathlib.Path("seen.json").write_text(json.dumps([sys.argv[1:], result]))
print("saved 1")
"""


@pytest.fixture
def space(tmp_path, monkeypatch, test_engine, mocker):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "templates").mkdir()
    (tmp_path / "scripts" / "space.py").write_text(SCRIPT)
    monkeypatch.setenv("RESUME_SPACE_DIR", str(tmp_path))
    mocker.patch.object(resume_space, "_engine", return_value=test_engine)
    return tmp_path


def _run(db_session, path):
    job = Job(name="t", job_type="resume_tailor", payload=json.dumps({"resume_path": str(path)}))
    db_session.add(job)
    db_session.commit()
    run = Run(job_id=job.id, status="success")
    db_session.add(run)
    db_session.commit()
    return run.id


def test_a_run_on_the_spaces_templates_is_saved(space, db_session, mocker):
    log = mocker.patch.object(resume_space, "append_log")
    run_id = _run(db_session, space / "templates")
    spec.run_result_hook("resume_tailor", run_id, {"jobs": [1]})
    args, result = json.loads((space / "seen.json").read_text())
    assert args[:3] == ["add", "--run", str(run_id)] and "--sync" in args and result == {"jobs": [1]}
    assert "saved 1" in log.call_args.args[1]


def test_other_resumes_and_an_unset_folder_are_left_alone(space, db_session, mocker, monkeypatch):
    mocker.patch.object(resume_space, "append_log")
    resume_space.save_run("resume_tailor", _run(db_session, space / "elsewhere"), {})
    resume_space.save_run("resume_tailor", _run(db_session, ""), {})
    monkeypatch.delenv("RESUME_SPACE_DIR")
    resume_space.save_run("resume_tailor", _run(db_session, space / "templates"), {})
    assert not (space / "seen.json").exists()


def test_a_failure_is_logged_and_never_raised(space, db_session, mocker):
    log = mocker.patch.object(resume_space, "append_log")
    run_id = _run(db_session, space / "templates")
    resume_space.save_run("resume_tailor", run_id, {"boom": True})
    assert "not saved: no network" in log.call_args.args[1]
    (space / "scripts" / "space.py").unlink()
    resume_space.save_run("resume_tailor", run_id, {})
    assert "is missing" in log.call_args.args[1]
    (space / "scripts" / "space.py").write_text(SCRIPT)
    mocker.patch.object(resume_space.subprocess, "run", side_effect=TimeoutError)
    resume_space.save_run("resume_tailor", run_id, {})
    assert "not saved (TimeoutError)" in log.call_args.args[1]
