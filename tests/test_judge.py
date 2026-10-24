"""Judge tests (W-E1): parsing, clipping, scripted judge."""

import json

from harness.client import FakeClient
from harness.judge import _parse_score, judge_day


def test_parse_null_and_bad_score_fields():
    assert _parse_score('{"score": null}').score == 0.0
    assert _parse_score('{"score": "high"}').score == 0.0
    assert "unparseable" in _parse_score('{"score": "high"}').justification


def test_an_empty_reply_is_asked_once_more():
    """One of eight forked calls came back empty in the 2026-09-26 replay; an
    empty reply used to land a neutral 0.0 straight into her mood."""
    client = FakeClient(responses=["", json.dumps({"score": -0.5, "justification": "gone all day"})])
    fork = lambda rubric: ("SYS", [{"role": "system", "content": rubric}], None)  # noqa: E731
    result = judge_day("", client, fork=fork)
    assert (result.score, result.justification) == (-0.5, "gone all day")
    assert len(client.calls) == 2 and client.calls[0] == client.calls[1], (
        "the retry is the identical request"
    )


def test_a_second_failure_keeps_the_neutral_fallback():
    client = FakeClient(responses=["", "no json here"])
    result = judge_day("user: hi", client)
    assert result.score == 0.0 and len(client.calls) == 2
