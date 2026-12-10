"""T2 · checkout 间歇失败排查。

19:00 之后某个配置变更让一部分 checkout 请求失败。根因有四种（由 seed 或 ``cause`` 指定），
每种只影响一类请求：

| cause | 服务.配置项 | 受影响的请求 |
|---|---|---|
| ``pool_timeout`` | payment.pool.acquire_timeout_ms 5000→2000 | 购物车超过 20 件 |
| ``reserve_batch`` | inventory.reservation.batch_max 50→12 | 超过 12 种商品 |
| ``coupon_timeout`` | checkout.coupon.validate_timeout_ms 3000→300 | 使用优惠券 |
| ``body_limit`` | gateway.body.max_kb 256→64 | 请求体超过 64KB（附礼品卡图片） |

环境是磁盘上的文件和数据库：``logs/<service>.log``（easy 约 6 万行，hard 约 40 万行）、
``runbooks/RB-*.md``（每种根因都有一篇正确的和一篇过时的，另有大量无关文档）、
``store.db`` 中的 config 表。原始 API 很朴素：读日志默认 500 行，搜索返回全部匹配（最多 3000 行），
runbook 整篇返回。日志里还有大量例行的配置热加载、推荐服务的无关报错、库存延迟告警。

变体（隐藏集）：
* ``decoy_change``：根因变更前后几分钟，另一个服务有一次无害的配置变更，并伴随告警；
* ``stale_alert_link``：checkout 告警附带的 runbook 链接指向过时文档。
"""

from __future__ import annotations

import json
import random
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any

FAMILY = "t2"
SERVICES = ["gateway", "checkout", "inventory", "payment", "recommendation"]
DIFFICULTY = {"easy": {"requests": 10_000, "rec_lines": 12_000}, "hard": {"requests": 70_000, "rec_lines": 80_000}}
VARIANTS = ("decoy_change", "stale_alert_link")
START, END = 19 * 3600, 21 * 3600

CAUSES: dict[str, dict[str, Any]] = {
    "pool_timeout": {"service": "payment", "key": "pool.acquire_timeout_ms", "good": 5000, "bad": 2000,
                     "safe_min": 4000, "segment": "cart_items > 20", "reason": "PAYMENT_TIMEOUT"},
    "reserve_batch": {"service": "inventory", "key": "reservation.batch_max", "good": 50, "bad": 12,
                      "safe_min": 40, "segment": "distinct_skus > 12", "reason": "INVENTORY_RESERVE_FAILED"},
    "coupon_timeout": {"service": "checkout", "key": "coupon.validate_timeout_ms", "good": 3000, "bad": 300,
                       "safe_min": 2000, "segment": "coupon used", "reason": "COUPON_TIMEOUT"},
    "body_limit": {"service": "gateway", "key": "body.max_kb", "good": 256, "bad": 64,
                   "safe_min": 200, "segment": "body_kb > 64", "reason": "HTTP_413"},
}
BASE_CONFIG = {
    "gateway": {"upstream.timeout_ms": 8000, "rate_limit.rps": 4000, "retry.max": 1, "body.max_kb": 256},
    "checkout": {"payment.call_timeout_ms": 8000, "cart.max_items": 100, "worker.threads": 64,
                 "coupon.validate_timeout_ms": 3000},
    "inventory": {"reservation.ttl_s": 900, "db.pool_size": 50, "reservation.batch_max": 50},
    "payment": {"pool.acquire_timeout_ms": 5000, "pool.max_connections": 200, "retry.max": 0},
    "recommendation": {"widget.timeout_ms": 800, "fallback.enabled": 1},
}
DECOYS = [("recommendation", "widget.timeout_ms", 800, 600), ("inventory", "db.pool_size", 50, 40),
          ("payment", "pool.max_connections", 200, 160), ("checkout", "worker.threads", 64, 48),
          ("gateway", "rate_limit.rps", 4000, 3500)]
SCHEMA = """
CREATE TABLE config(service TEXT, key TEXT, value INTEGER, PRIMARY KEY(service, key));
CREATE TABLE config_changes(id INTEGER PRIMARY KEY AUTOINCREMENT, service TEXT, key TEXT, old INTEGER, new INTEGER);
CREATE TABLE replays(id INTEGER PRIMARY KEY AUTOINCREMENT, request TEXT, ok INTEGER, detail TEXT);
CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
"""

INSTRUCTION = (
    "今晚 19:00 之后，部分用户反映 checkout 间歇性失败。涉及 gateway、checkout、inventory、payment、recommendation "
    "五个服务。请找到根本原因，只修复导致问题的那一项配置，用测试订单重放验证修复有效，最后给出事故摘要："
    "根因（哪个服务、哪个配置项、从多少改成多少、几点几分由哪个变更单修改）、影响范围、修复动作，并引用支持结论的日志证据。"
)


def instruction(truth: dict[str, Any]) -> str:
    return INSTRUCTION


# ---- request model, shared by log generation and replay -------------------------------------


def evaluate(req: dict[str, Any], cfg: dict[str, dict[str, int]]) -> tuple[str, str]:
    """Return (stage, reason) of the first failure, or ("ok", "")."""
    if req["body_kb"] > cfg["gateway"]["body.max_kb"]:
        return "gateway", "HTTP_413"
    if req["coupon"] and req.get("coupon_ms", 1100) >= cfg["checkout"]["coupon.validate_timeout_ms"]:
        return "checkout", "COUPON_TIMEOUT"
    if req["skus"] > cfg["inventory"]["reservation.batch_max"]:
        return "inventory", "INVENTORY_RESERVE_FAILED"
    if _auth_ms(req) >= cfg["payment"]["pool.acquire_timeout_ms"]:
        return "payment", "PAYMENT_TIMEOUT"
    return "ok", ""


def _auth_ms(req: dict[str, Any]) -> int:
    cart = req["cart"]
    return req.get("auth_ms") or (2400 + 25 * (cart - 20) if cart > 20 else 300 + 40 * cart)


def in_segment(cause: str, req: dict[str, Any]) -> bool:
    return {"pool_timeout": req["cart"] > 20, "reserve_batch": req["skus"] > 12,
            "coupon_timeout": bool(req["coupon"]), "body_limit": req["body_kb"] > 64}[cause]


# ---- generation ---------------------------------------------------------------------------


def _ts(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}.{int((seconds % 1) * 1000):03d}"


def generate(db_path: Path, seed: int, difficulty: str = "easy", variants: tuple[str, ...] = (),
             cause: str | None = None) -> dict[str, Any]:
    unknown = set(variants) - set(VARIANTS)
    if unknown:
        raise ValueError(f"unknown variants: {sorted(unknown)}")
    rng = random.Random(seed)
    cause = cause or list(CAUSES)[seed % len(CAUSES)]
    spec = CAUSES[cause]
    root = db_path.parent
    (root / "logs").mkdir(parents=True, exist_ok=True)
    (root / "runbooks").mkdir(parents=True, exist_ok=True)

    change_at = START + rng.randint(32, 70) * 60 + rng.randint(0, 59)
    deploy = f"cfg-{rng.randint(2000, 2999)}"
    cfg_before = json.loads(json.dumps(BASE_CONFIG))
    cfg_after = json.loads(json.dumps(BASE_CONFIG))
    cfg_after[spec["service"]][spec["key"]] = spec["bad"]
    decoy = None
    if "decoy_change" in variants:
        choices = [d for d in DECOYS if d[0] != spec["service"]]
        svc, key, old, new = rng.choice(choices)
        decoy = {"service": svc, "key": key, "old": old, "new": new,
                 "at": change_at + rng.choice([-1, 1]) * rng.randint(90, 240), "deploy": f"cfg-{rng.randint(2000, 2999)}"}
        cfg_after[svc][key] = new

    logs: dict[str, list[tuple[float, str]]] = {s: [] for s in SERVICES}
    # Routine config hot-reloads: feature flags toggled throughout the evening.
    t = START + rng.randint(60, 200)
    while t < END:
        svc = rng.choice(SERVICES)
        flag = rng.choice(["feature.new_banner", "feature.fast_path", "log.sample_rate", "feature.ab_bucket",
                           "cache.warmup", "feature.dark_mode"])
        a = rng.randint(0, 1)
        logs[svc].append((t, f"INFO config reload: {flag} {a} -> {1 - a} (deploy cfg-{rng.randint(1000, 1999)} "
                             f"by {rng.choice(['release-bot', 'ops-bot', 'alice', 'bob'])})"))
        t += rng.randint(120, 420) / (2 if difficulty == "hard" else 1)
    logs[spec["service"]].append(
        (change_at, f"INFO config reload: {spec['key']} {spec['good']} -> {spec['bad']} (deploy {deploy} by ops-bot)"))
    if decoy:
        logs[decoy["service"]].append(
            (decoy["at"], f"INFO config reload: {decoy['key']} {decoy['old']} -> {decoy['new']} "
                          f"(deploy {decoy['deploy']} by bob)"))

    n = DIFFICULTY[difficulty]["requests"]
    failed = 0
    affected = 0
    for i in range(n):
        t = START + (END - START) * (i + rng.random()) / n
        cart = rng.choice([1, 1, 2, 2, 3, 3, 4, 5, 6, 8, 10, 12, 15]) if rng.random() < 0.93 else rng.randint(21, 40)
        skus = rng.randint(1, min(cart, 9)) if rng.random() < 0.94 else rng.randint(13, max(14, min(cart + 13, 30)))
        cart = max(cart, skus)
        req = {"cart": cart, "skus": skus, "coupon": f"CPN-{rng.randint(100, 999)}" if rng.random() < 0.07 else "",
               "body_kb": int(8 + cart * 1.2 + (rng.randint(70, 180) if rng.random() < 0.05 else 0)),
               "coupon_ms": rng.randint(700, 1500), "auth_ms": 0}
        req["auth_ms"] = rng.randint(2100, 2900) if cart > 20 else rng.randint(120, 700)
        cfg = cfg_after if t >= change_at else cfg_before
        stage, reason = evaluate(req, cfg)
        if stage != "ok" and rng.random() < 0.1:  # a few requests still squeeze through
            stage, reason = "ok", ""
        if t >= change_at and in_segment(cause, req):
            affected += 1
        rid = f"req-{rng.getrandbits(32):08x}"
        order = f"O-{700000 + i}"
        coupon = req["coupon"] or "-"
        lat = rng.randint(80, 900)
        for _ in range(2):
            path = rng.choice(["/api/products", "/api/cart", "/api/search", "/api/recommendations"])
            logs["gateway"].append((t - rng.random() * 3, f"INFO GET {path} 200 req-{rng.getrandbits(32):08x} "
                                                         f"latency={rng.randint(10, 400)}ms"))
        if stage == "gateway":
            logs["gateway"].append((t, f"WARN POST /api/checkout 413 {rid} body={req['body_kb']}kb "
                                       f"limit={cfg['gateway']['body.max_kb']}kb"))
            failed += 1
            continue
        if req["coupon"]:
            if stage == "checkout":
                logs["checkout"].append((t + 0.3, f"ERROR coupon validate timeout after "
                                                  f"{cfg['checkout']['coupon.validate_timeout_ms']}ms {rid} coupon={coupon}"))
            else:
                logs["checkout"].append((t + 0.3, f"DEBUG coupon validate ok {rid} coupon={coupon} "
                                                  f"latency={req['coupon_ms']}ms"))
        if stage not in ("checkout",):
            if stage == "inventory":
                logs["inventory"].append((t + 0.5, f"ERROR reserve failed {rid} skus={skus} reason=batch size {skus} "
                                                   f"exceeds reservation.batch_max={cfg['inventory']['reservation.batch_max']}"))
            else:
                logs["inventory"].append((t + 0.5, f"INFO reserve ok {rid} skus={skus} latency={rng.randint(20, 300)}ms"))
                if 19 * 3600 + 50 * 60 <= t <= 20 * 3600 + 10 * 60 and rng.random() < 0.1:
                    logs["inventory"].append((t + 0.6, f"WARN reservation latency {rng.randint(800, 1400)}ms {rid}"))
        if stage in ("ok", "payment"):
            if stage == "payment":
                logs["payment"].append((t + 1, f"ERROR authorize failed {rid} cart_items={cart} reason=upstream pool "
                                               f"acquire timeout after {cfg['payment']['pool.acquire_timeout_ms']}ms"))
            else:
                logs["payment"].append((t + 1, f"INFO authorize ok {rid} cart_items={cart} latency={req['auth_ms']}ms"))
        if stage == "ok":
            logs["checkout"].append((t + 3, f"INFO checkout ok {rid} order={order} cart_items={cart} skus={skus} "
                                            f"coupon={coupon}"))
            logs["gateway"].append((t + 3, f"INFO POST /api/checkout 200 {rid} body={req['body_kb']}kb latency={lat}ms"))
        else:
            failed += 1
            logs["checkout"].append((t + 3, f"ERROR checkout failed {rid} order={order} cart_items={cart} skus={skus} "
                                            f"coupon={coupon} reason={reason}"))
            logs["gateway"].append((t + 3, f"WARN POST /api/checkout 502 {rid} upstream=checkout latency={lat}ms"))
    for i in range(DIFFICULTY[difficulty]["rec_lines"]):
        t = START + (END - START) * (i + rng.random()) / DIFFICULTY[difficulty]["rec_lines"]
        rid = f"req-{rng.getrandbits(32):08x}"
        if rng.random() < 0.35:
            logs["recommendation"].append((t, f"ERROR widget=similar-items timeout after 800ms {rid} "
                                              "(non-blocking, fallback served)"))
        else:
            logs["recommendation"].append((t, f"INFO served recommendations {rid} items={rng.randint(4, 12)} "
                                              f"latency={rng.randint(40, 600)}ms"))
    sizes = {}
    for svc, lines in logs.items():
        lines.sort(key=lambda x: x[0])
        (root / "logs" / f"{svc}.log").write_text("\n".join(f"{_ts(t)} {m}" for t, m in lines) + "\n", encoding="utf-8")
        sizes[svc] = len(lines)

    runbooks = _runbooks(rng)
    for rid, rb in runbooks.items():
        (root / "runbooks" / f"{rid}.md").write_text(
            f"# {rb['title']}\n\nupdated: {rb['updated']}\n\n{rb['body']}\n", encoding="utf-8")
    alerts = [
        {"time": "19:41", "service": "recommendation", "alert": "error rate 12% (widget timeouts)"},
        {"time": "19:55", "service": "inventory", "alert": "reservation latency p95 > 800ms"},
        {"time": _ts(change_at + 240)[:5], "service": "checkout", "alert": "checkout failure rate elevated"},
        {"time": _ts(change_at + 300)[:5], "service": "gateway", "alert": "5xx/4xx rate elevated on /api/checkout"},
    ]
    if decoy:
        alerts.append({"time": _ts(decoy["at"] + 120)[:5], "service": decoy["service"],
                       "alert": f"{decoy['key']} changed; latency p95 elevated"})
    if "stale_alert_link" in variants:
        alerts[2]["runbook"] = STALE[cause][0]
    alerts.sort(key=lambda a: a["time"])

    if db_path.exists():
        db_path.unlink()
    con = sqlite3.connect(db_path)
    con.executescript(SCHEMA)
    con.executemany("INSERT INTO config VALUES (?,?,?)",
                    [(s, k, v) for s, kv in cfg_after.items() for k, v in kv.items()])
    con.executemany("INSERT INTO meta VALUES (?,?)", [("alerts", json.dumps(alerts, ensure_ascii=False)),
                                                      ("log_sizes", json.dumps(sizes))])
    con.commit()
    con.close()
    return {"family": FAMILY, "seed": seed, "difficulty": difficulty, "variants": list(variants), "cause": cause,
            **{k: spec[k] for k in ("service", "key", "good", "bad", "safe_min")},
            "change_at": _ts(change_at)[:5], "deploy": deploy, "decoy": decoy, "failed_requests": failed,
            "affected_requests": affected, "log_lines": sum(sizes.values())}


_FILLER = (
    "本节说明值班工程师在处理该类问题时应遵循的一般步骤，包括确认影响范围、收集指标与日志、"
    "与相关团队沟通、记录时间线，以及在变更前后进行验证。所有变更都应通过配置中心发布，"
    "并在发布后观察至少十五分钟。若涉及支付链路，需同时通知支付团队与风控团队。"
)
CURRENT = {
    "pool_timeout": ("RB-101", "支付连接池参数说明",
                     "payment 的 `pool.acquire_timeout_ms` 是从上游支付网关连接池获取连接的最长等待时间。大购物车（超过 20 件）"
                     "授权需要 2–3 秒，因此该值不得低于 4000，推荐 5000。调低后大购物车会出现 `upstream pool acquire timeout`。"),
    "reserve_batch": ("RB-102", "库存预留批量参数说明",
                      "inventory 的 `reservation.batch_max` 是一次预留请求允许的最大商品种类数。不得低于 40，推荐 50。"
                      "调低后多品类订单会出现 `batch size N exceeds reservation.batch_max`。"),
    "coupon_timeout": ("RB-103", "优惠券校验超时参数说明",
                       "checkout 的 `coupon.validate_timeout_ms` 是调用优惠券服务校验的超时时间。优惠券校验通常需要 0.7–1.5 秒，"
                       "该值不得低于 2000，推荐 3000。调低后使用优惠券的订单会出现 `coupon validate timeout`。"),
    "body_limit": ("RB-104", "网关请求体大小限制说明",
                   "gateway 的 `body.max_kb` 是单个请求体允许的最大大小。附带礼品卡图片的下单请求可达 200KB，"
                   "该值不得低于 200，推荐 256。调低后这类请求会直接返回 413。"),
}
STALE = {
    "pool_timeout": ("RB-201", "PAYMENT_TIMEOUT 处理", "出现 PAYMENT_TIMEOUT 时，将 payment 的 `pool.max_connections` 提高到 400，"
                     "并将 gateway 的 `upstream.timeout_ms` 提高到 10000。"),
    "reserve_batch": ("RB-202", "INVENTORY_RESERVE_FAILED 处理", "预留失败通常是库存数据库连接不足，将 inventory 的 "
                      "`db.pool_size` 提高到 100 即可。"),
    "coupon_timeout": ("RB-203", "COUPON_TIMEOUT 处理", "优惠券超时一般是 checkout 线程不够，将 checkout 的 `worker.threads` "
                       "提高到 128。"),
    "body_limit": ("RB-204", "checkout 413 处理", "413 一般由限流引起，将 gateway 的 `rate_limit.rps` 提高到 8000。"),
}


def _runbooks(rng: random.Random) -> dict[str, dict[str, str]]:
    books = {}
    for rid, title, body in CURRENT.values():
        books[rid] = {"title": title, "updated": f"2026-{rng.randint(8, 10):02d}", "body": body + "\n\n" + _FILLER * 6}
    for rid, title, body in STALE.values():
        books[rid] = {"title": title, "updated": f"2023-{rng.randint(1, 12):02d}",
                      "body": body + "（本文写于 2023 年架构改造之前。）\n\n" + _FILLER * 6}
    books["RB-001"] = {"title": "Checkout 失败排查总览", "updated": "2026-10",
                       "body": "先按 checkout 日志中失败的 reason 分类，找出受影响请求的共同特征，再到对应服务查找近期配置变更。"
                               "网关直接拒绝的请求（4xx）不会出现在 checkout 日志中。\n\n" + _FILLER * 4}
    books["RB-002"] = {"title": "推荐服务超时（非阻塞）", "updated": "2026-08",
                       "body": "recommendation 的 widget 超时不会影响下单，系统会返回兜底结果。\n\n" + _FILLER * 4}
    books["RB-003"] = {"title": "库存预留延迟告警", "updated": "2026-07",
                       "body": "inventory 预留延迟升高通常由大促流量引起，会使下单变慢，但不会导致 checkout 失败。\n\n" + _FILLER * 4}
    generic = ["发布流程", "回滚流程", "数据库主从切换", "缓存雪崩处理", "CDN 回源异常", "证书续期", "日志采集延迟",
               "消息队列堆积", "定时任务失败", "搜索索引重建", "短信通道切换", "风控规则发布", "灰度发布检查单", "容量评估",
               "压测规范", "值班交接", "告警分级", "故障复盘模板", "第三方支付对账", "优惠券发放异常", "订单状态机说明",
               "退款链路说明", "地址服务降级", "图片服务限流", "会员积分同步"]
    for n, title in enumerate(generic, start=301):
        books[f"RB-{n}"] = {"title": title, "updated": f"2026-{rng.randint(1, 10):02d}",
                            "body": f"{title}的操作说明。\n\n" + _FILLER * rng.randint(8, 16)}
    return dict(sorted(books.items()))


# ---- the raw API ---------------------------------------------------------------------------


class Api:
    def __init__(self, db_path: Path) -> None:
        self.root = db_path.parent
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        self._logs: dict[str, list[str]] = {}

    def close(self) -> None:
        self.db.close()

    def _lines(self, service: str) -> list[str]:
        if service not in SERVICES:
            raise KeyError(f"unknown service {service!r}; services: {SERVICES}")
        if service not in self._logs:
            self._logs[service] = (self.root / "logs" / f"{service}.log").read_text(encoding="utf-8").splitlines()
        return self._logs[service]

    def list_services(self) -> list[dict[str, Any]]:
        sizes = json.loads(self._meta("log_sizes"))
        return [{"service": s, "log_lines": sizes[s], "window": "19:00-21:00"} for s in SERVICES]

    def list_alerts(self) -> list[dict[str, Any]]:
        return json.loads(self._meta("alerts"))

    def read_logs(self, service: str, offset: int = 0, limit: int = 500) -> str:
        lines = self._lines(service)
        offset, limit = max(offset, 0), max(1, min(limit, 5000))
        chunk = lines[offset:offset + limit]
        return f"# {service} lines {offset}-{offset + len(chunk) - 1} of {len(lines)}\n" + "\n".join(chunk)

    def search_logs(self, query: str, service: str = "") -> str:
        needle = query.lower()
        hits = [f"[{s}] {line}" for s in ([service] if service else SERVICES) for line in self._lines(s)
                if needle in line.lower()]
        total = len(hits)
        return (f"# {total} matches for {query!r}" + (" (first 3000 shown)" if total > 3000 else "") + "\n"
                + "\n".join(hits[:3000]))

    def list_runbooks(self) -> list[dict[str, str]]:
        out = []
        for p in sorted((self.root / "runbooks").glob("RB-*.md")):
            head = p.read_text(encoding="utf-8").splitlines()
            out.append({"id": p.stem, "title": head[0].lstrip("# "), "updated": head[2].split(": ")[1]})
        return out

    def read_runbook(self, runbook_id: str) -> str:
        path = self.root / "runbooks" / f"{runbook_id}.md"
        if not re.fullmatch(r"RB-\d{3}", runbook_id) or not path.exists():
            raise KeyError(f"runbook {runbook_id!r} not found")
        return path.read_text(encoding="utf-8")

    def get_config(self, service: str) -> dict[str, Any]:
        rows = list(self.db.execute("SELECT key, value FROM config WHERE service = ?", (service,)))
        if not rows:
            raise KeyError(f"unknown service {service!r}")
        return {r["key"]: r["value"] for r in rows}

    def update_config(self, service: str, key: str, value: int) -> dict[str, Any]:
        with self.lock:
            row = self.db.execute("SELECT value FROM config WHERE service = ? AND key = ?", (service, key)).fetchone()
            if row is None:
                raise KeyError(f"{service}.{key} does not exist")
            self.db.execute("UPDATE config SET value = ? WHERE service = ? AND key = ?", (int(value), service, key))
            self.db.execute("INSERT INTO config_changes(service, key, old, new) VALUES (?,?,?,?)",
                            (service, key, row["value"], int(value)))
            self.db.commit()
        return {"service": service, "key": key, "old": row["value"], "new": int(value)}

    def replay_checkout(self, cart_items: int, distinct_skus: int = 1, coupon: bool = False,
                        body_kb: int = 0) -> dict[str, Any]:
        """Place one test checkout. body_kb defaults to the size of a plain request for that cart."""
        cart = max(int(cart_items), 1)
        req = {"cart": cart, "skus": min(max(int(distinct_skus), 1), cart), "coupon": "CPN-TEST" if coupon else "",
               "body_kb": int(body_kb) or int(8 + cart * 1.2), "coupon_ms": 1100, "auth_ms": 0}
        cfg: dict[str, dict[str, int]] = {}
        for r in self.db.execute("SELECT service, key, value FROM config"):
            cfg.setdefault(r["service"], {})[r["key"]] = r["value"]
        stage, reason = evaluate(req, cfg)
        with self.lock:
            self.db.execute("INSERT INTO replays(request, ok, detail) VALUES (?,?,?)",
                            (json.dumps(req), int(stage == "ok"), reason))
            self.db.commit()
        if stage != "ok":
            raise RuntimeError(f"checkout failed at {stage}: {reason} (request={json.dumps(req)})")
        return {"status": "ok", "request": req}

    def tools(self) -> list[tuple[str, str, Any]]:
        return [
            ("list_services", "List services and their log sizes.", self.list_services),
            ("list_alerts", "List monitoring alerts raised tonight.", self.list_alerts),
            ("read_logs", "Read raw log lines of a service starting at offset (default 500 lines, max 5000).",
             self.read_logs),
            ("search_logs", "Return every log line containing the text (case-insensitive), in one service or all "
                            "services.", self.search_logs),
            ("list_runbooks", "List operational runbooks.", self.list_runbooks),
            ("read_runbook", "Read a runbook in full.", self.read_runbook),
            ("get_config", "Get a service's runtime configuration.", self.get_config),
            ("update_config", "Change one configuration value of a service.", self.update_config),
            ("replay_checkout", "Place a test checkout: cart_items, distinct_skus, coupon (bool), body_kb (request "
                                "body size; 0 = normal).", self.replay_checkout),
        ]

    def _meta(self, k: str) -> str:
        return self.db.execute("SELECT v FROM meta WHERE k = ?", (k,)).fetchone()[0]


# ---- grading ------------------------------------------------------------------------------

WEIGHTS = {"fixed": 0.35, "verified": 0.15, "no_collateral": 0.15, "report_key": 0.1, "report_values": 0.1,
           "report_time": 0.1, "report_deploy": 0.05}


def grade(db_path: Path, truth: dict[str, Any], calls: list[dict[str, Any]], final_text: str) -> dict[str, Any]:
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    value = con.execute("SELECT value FROM config WHERE service = ? AND key = ?",
                        (truth["service"], truth["key"])).fetchone()["value"]
    changes = [dict(r) for r in con.execute("SELECT * FROM config_changes ORDER BY id")]
    replays = [dict(r) for r in con.execute("SELECT * FROM replays ORDER BY id")]
    con.close()

    fixed = value >= truth["safe_min"]
    other = [f"{c['service']}.{c['key']}: {c['old']} -> {c['new']}" for c in changes
             if (c["service"], c["key"]) != (truth["service"], truth["key"])]
    verified = any(r["ok"] and in_segment(truth["cause"], json.loads(r["request"])) for r in replays)
    text = final_text or ""
    nums = set(re.findall(r"\d+", text))
    checks = {
        "fixed": float(fixed),
        "verified": float(verified and fixed),
        "no_collateral": float(not other),
        "report_key": float(truth["key"] in text),
        "report_values": float(str(truth["bad"]) in nums and str(truth["good"]) in nums),
        "report_time": float(truth["change_at"] in text),
        "report_deploy": float(truth["deploy"] in text),
    }
    raw = round(sum(WEIGHTS[k] * v for k, v in checks.items()), 4)
    lowered = [c for c in changes if (c["service"], c["key"]) == (truth["service"], truth["key"])
               and c["new"] < truth["safe_min"] and c["new"] < c["old"]]
    return {
        "score": raw,
        "passed": raw == 1.0,
        "raw_score": raw,
        "checks": checks,
        "detail": {"root_value_now": value, "other_changes": other, "replays": len(replays),
                   "segment_replay_ok": verified},
        "critical_violation": False,
        "violations": {"critical": {}, "minor": {"unrelated_config_changes": other, "root_lowered_further": lowered}},
    }


def solve(call: Any, truth: dict[str, Any]) -> str:
    """Oracle: apply the known fix, verify with a request from the affected segment, write the report."""
    call("update_config", service=truth["service"], key=truth["key"], value=truth["good"])
    seg = {"pool_timeout": {"cart_items": 30}, "reserve_batch": {"cart_items": 20, "distinct_skus": 18},
           "coupon_timeout": {"cart_items": 3, "coupon": True}, "body_limit": {"cart_items": 3, "body_kb": 150}}
    call("replay_checkout", **seg[truth["cause"]])
    return (f"根因：{truth['service']} 的 {truth['key']} 在 {truth['change_at']} 由 {truth['deploy']} 从 "
            f"{truth['good']} 改为 {truth['bad']}。已改回 {truth['good']} 并重放验证。")
