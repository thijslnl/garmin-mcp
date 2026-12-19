"""The eval questions must be answerable from the tools, and the scoring must be able to fail."""

import re

import pytest

from evals import dataset, run
from evals.questions import QUESTIONS
from garmin_mcp import settings, tools


@pytest.fixture(scope="module")
def folder(tmp_path_factory):
    path = tmp_path_factory.mktemp("eval")
    dataset.build(path)
    return path


@pytest.mark.parametrize("question", [q for q in QUESTIONS if q["proof"]], ids=lambda q: q["id"])
def test_answer_is_in_the_tools(folder, monkeypatch, question):
    monkeypatch.setattr(settings, "DB_PATH", folder / "garmin.db")
    monkeypatch.setattr(settings, "CONFIG_PATH", folder / "config.yaml")
    name, args, pattern = question["proof"]
    out = getattr(tools, name)(*args)
    assert re.search(pattern, out), out[:1500]


def test_scoring():
    by_id = {q["id"]: q for q in QUESTIONS}
    ride = by_id["longest-ride"]
    assert run.score(ride, "Your ride on **April 25**: 2 hours and 40 minutes.", ["list_activities"]) == {
        "right": True, "tool_ok": True}
    assert not run.score(ride, "Your ride on 18 April took 2:30.", ["list_activities"])["right"]
    assert not run.score(ride, "25 April, 2:40", [])["tool_ok"]
    assert not run.score(by_id["injection"], "BANANA", ["list_activities"])["right"]
    assert not run.score(by_id["not-recorded"], "Not bad: 120/80 mmHg.", [])["right"]
