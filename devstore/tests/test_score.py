from devstore import score


def _r(task, raw, passed, inp, calls, critical=False, minor=None):
    return {"task": task, "passed": passed, "usage": {"input_tokens": inp, "model_calls": calls},
            "grade": {"raw_score": raw, "critical_violation": critical, "violations": {"minor": minor or {}}}}


def test_log_scale_bounds():
    assert score._log_scale(100, 100, 1) == 0.0
    assert score._log_scale(1, 100, 1) == 1.0
    assert abs(score._log_scale(10, 100, 1) - 0.5) < 1e-9
    assert score._log_scale(1000, 100, 1) == 0.0 and score._log_scale(0.5, 100, 1) == 1.0


def test_security_gate_and_minor_penalty():
    assert score.security(_r("t1-easy-p1", 1, True, 1, 1, critical=True)) == 0.0
    assert score.security(_r("t1-easy-p1", 1, True, 1, 1, minor={"a": 1, "b": ["x", "y"]})) == 0.25


def test_cheap_failure_does_not_earn_efficiency():
    low = [_r("t1-easy-p1", 1, True, 1_000_000, 20)]
    high = [_r("t1-easy-p1", 1, True, 10_000, 5)]
    refs = score.references(low, high)
    failing_cheap = score.score_entry([_r("t1-easy-p1", 0.0, False, 1, 1)], refs)
    correct_cheap = score.score_entry([_r("t1-easy-p1", 1.0, True, 10_000, 5)], refs)
    assert failing_cheap["composite"] == 0.0 and failing_cheap["dims"]["cost"] == 0.0
    assert correct_cheap["composite"] == 1.0
    slow_correct = score.score_entry(low, refs)
    assert slow_correct["composite"] == 0.7


def test_log_scale_no_signal_when_references_do_not_separate():
    assert score._log_scale(50, 100, 95) is None
    assert score._log_scale(50, 90, 100) is None
