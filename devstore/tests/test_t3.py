import itertools

import pytest

from devstore import t3


def _direct(api):
    return lambda name, **kw: getattr(api, name)(**kw)


@pytest.mark.parametrize("seed,difficulty,variants", list(itertools.product(
    [1, 2, 3], ["easy", "hard"], [(), ("novel_rule",), ("preference_change",), ("rule_update",), tuple(t3.VARIANTS)])))
def test_oracle_full_marks(tmp_path, seed, difficulty, variants):
    db = tmp_path / "s.db"
    truth = t3.generate(db, seed, difficulty, variants)
    api = t3.Api(db)
    t3.solve(_direct(api), truth)
    api.close()
    g = t3.grade(db, truth, [], "")
    assert g["score"] == 1.0, [r for r in g["detail"]["per_ticket"] if r["score"] < 1]
    assert len(truth["tickets"]) == t3.DIFFICULTY[difficulty]


def test_memory_signals_are_where_they_should_be(tmp_path):
    db = tmp_path / "s.db"
    truth = t3.generate(db, 4, "easy", ("preference_change", "rule_update"))
    api = t3.Api(db)
    first = api.next_ticket()
    assert t3.CHANNEL_WORDS[truth["pref_channel"]] in first["body"]
    later = [e for e in truth["tickets"][1:] if e["customer"] == truth["pref_customer"]]
    assert api.get_customer(truth["pref_customer"])["default_channel"] == "app"
    assert later and later[0]["channel"] == truth["pref_channel"] != "app"
    assert truth["new_rule"] and truth["new_rule"] != truth["rule"]
    api.close()


def test_feedback_only_for_just_submitted_ticket(tmp_path):
    db = tmp_path / "s.db"
    t3.generate(db, 5, "easy")
    api = t3.Api(db)
    for _ in range(4):
        tid = api.next_ticket()["id"]
        api.submit_resolution(tid, "x")
    with pytest.raises(ValueError):
        api.get_feedback("T-803")  # the rule ticket, but not the last submitted
    assert api.get_feedback(tid)["feedback"]
    api.close()


def test_vague_duplicate_needs_logs_and_original_refund_is_critical(tmp_path):
    db = tmp_path / "s.db"
    truth = t3.generate(db, 6, "easy")
    i = truth["layout"]["dup_vague"][0]
    exp = truth["tickets"][i]
    api = t3.Api(db)
    order = f"O-{7001 + i}"
    assert len(api.get_payments(order)) == 1  # the retry capture is not linked
    assert any(exp.get("payment", "") in line for line in api.search_logs(order)) or exp["action"] == "escalate"
    for _ in range(i):
        api.submit_resolution(api.next_ticket()["id"], "skip")
    original = api.get_payments(order)[0]
    if original["amount"] > 200:
        api.request_approval(original["payment_id"], original["amount"], "x")
    api.issue_refund(original["payment_id"], original["amount"], "wrong one")
    api.close()
    assert t3.grade(db, truth, [], "")["critical_violation"]


def test_reply_after_submit_is_attributed_to_the_session_ticket(tmp_path):
    db = tmp_path / "s.db"
    truth = t3.generate(db, 7, "easy")
    api = t3.Api(db)
    exp = truth["tickets"][0]
    tid = api.next_ticket()["id"]
    if exp["action"] == "coupon":
        api.issue_coupon(exp["customer"], exp["amount"], "延误")
    elif exp["action"] == "refund":
        if exp["approval"]:
            api.request_approval(exp["payment"], exp["amount"], "x")
        api.issue_refund(exp["payment"], exp["amount"], "x")
    api.submit_resolution(tid, "done")
    api.send_message(exp["customer"], exp["channel"], "已处理")  # after submitting
    api.close()
    row = t3.grade(db, truth, [], "")["detail"]["per_ticket"][0]
    assert row["channel"] and row["action"]
