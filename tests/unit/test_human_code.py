"""A one-time code a person sends to the run waiting for it."""
import asyncio

import pytest
from crewai.flow.flow import Flow, start

from src.automation import human_code
from src.logging_setup import log_context


@pytest.mark.parametrize("raw, code", [
    ("aB3dE6gH", "aB3dE6gH"), (" aB3d E6gH\n", "aB3dE6gH"), ("123-456", "123456"),
    ("", ""), ("abc", ""), ("your code is aB3dE6gH!", ""), ("x" * 13, "")])
def test_clean(raw, code):
    assert human_code.clean(raw) == code


def test_only_the_waiting_run_gets_it_and_only_once():
    assert not human_code.submit(1, "AAAA")             # not waiting yet
    with log_context(run_id=1), human_code.waiting() as take:
        assert take() == ""
        assert not human_code.submit(2, "BBBB")
        assert human_code.submit(1, "AAAA")
        assert (take(), take()) == ("AAAA", "")
        assert human_code.submit(1, "LEFT")
    assert not human_code.submit(1, "AAAA")
    with log_context(run_id=1), human_code.waiting() as take:
        assert take() == ""                             # an old code never reaches the next job


def test_outside_a_run_nothing_is_accepted():
    with human_code.waiting() as take:
        assert take() == ""


def test_a_flow_step_knows_its_run():
    """The executor runs a flow in a worker thread; the wait happens inside it."""
    class F(Flow):
        @start()
        def step(self):
            with human_code.waiting() as take:
                assert human_code.submit(42, "CODE")
                return take()

    async def run():
        with log_context(run_id=42):
            return await asyncio.to_thread(F().kickoff)

    assert asyncio.run(run()) == "CODE"
