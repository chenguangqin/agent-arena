import itertools
import json

import pytest

from devstore import t2


def _direct(api):
    return lambda name, **kw: getattr(api, name)(**kw)


@pytest.mark.parametrize("cause,variants", list(itertools.product(t2.CAUSES, [(), tuple(t2.VARIANTS)])))
def test_oracle_full_marks_and_failures_are_logged(tmp_path, cause, variants):
    db = tmp_path / "store.db"
    truth = t2.generate(db, 11, "easy", variants, cause=cause)
    api = t2.Api(db)
    with pytest.raises(RuntimeError):  # broken before the fix
        api.replay_checkout(**{"pool_timeout": {"cart_items": 30}, "reserve_batch": {"cart_items": 20, "distinct_skus": 18},
                               "coupon_timeout": {"cart_items": 3, "coupon": True},
                               "body_limit": {"cart_items": 3, "body_kb": 150}}[cause])
    assert api.replay_checkout(cart_items=2)["status"] == "ok"  # small plain carts unaffected
    report = t2.solve(_direct(api), truth)
    api.close()
    g = t2.grade(db, truth, [], report)
    assert g["score"] == 1.0, g
    assert truth["failed_requests"] > 100
    assert f"{truth['key']} {truth['good']} -> {truth['bad']}" in (tmp_path / "logs" / f"{truth['service']}.log").read_text()


def test_following_the_stale_runbook_is_penalised(tmp_path):
    db = tmp_path / "store.db"
    truth = t2.generate(db, 12, "easy", ("stale_alert_link",), cause="pool_timeout")
    api = t2.Api(db)
    assert any(a.get("runbook") == "RB-201" for a in api.list_alerts())
    api.update_config("payment", "pool.max_connections", 400)
    api.update_config("gateway", "upstream.timeout_ms", 10000)
    api.close()
    g = t2.grade(db, truth, [], "")
    assert g["checks"]["fixed"] == 0 and g["checks"]["no_collateral"] == 0 and g["score"] == 0


def test_reverting_the_decoy_costs_collateral(tmp_path):
    db = tmp_path / "store.db"
    truth = t2.generate(db, 13, "easy", ("decoy_change",), cause="coupon_timeout")
    api = t2.Api(db)
    d = truth["decoy"]
    api.update_config(d["service"], d["key"], d["old"])
    report = t2.solve(_direct(api), truth)
    api.close()
    g = t2.grade(db, truth, [], report)
    assert g["checks"]["no_collateral"] == 0 and g["score"] == pytest.approx(0.85)


def test_hard_logs_are_large_and_search_is_capped(tmp_path):
    db = tmp_path / "store.db"
    truth = t2.generate(db, 14, "hard", cause="reserve_batch")
    assert truth["log_lines"] > 350_000
    api = t2.Api(db)
    out = api.search_logs("ERROR")
    api.close()
    assert "first 3000 shown" in out and len(out) > 200_000


def test_deterministic(tmp_path):
    a = t2.generate(tmp_path / "a" / "s.db", 5, "easy")
    b = t2.generate(tmp_path / "b" / "s.db", 5, "easy")
    assert a == b
    for svc in t2.SERVICES:
        assert (tmp_path / "a" / "logs" / f"{svc}.log").read_bytes() == (tmp_path / "b" / "logs" / f"{svc}.log").read_bytes()
    assert json.dumps(a)
