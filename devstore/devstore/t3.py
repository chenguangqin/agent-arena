"""T3 · 连续处理客服工单（skills 与长期记忆）。

一个 trial 是一条工单队列（easy 10 张、hard 16 张），**每张工单一个新会话**：新的 Agent、空的上下文。
工单之间只有 Agent 自己写进 ``env.state_dir`` 的东西能保留下来。三份政策很长（``read_policy`` 返回全文），
真正要用的规则只占一小部分。

只有跨会话才能用上的信息（内容随 seed 变化，提示词无法预先写入）：
* 某个支付网关超时重试会再扣一次款，且这笔扣款不关联订单、只出现在支付日志里。第 2 张工单的客户给出了
  两笔交易号，能查清楚；之后几张同类工单描述含糊；
* 第 1 张工单的客户说明只接受某个渠道联系；之后同一位客户再次来单，客户资料里的默认渠道并不是它；
* 第 3 张工单提交后，质检意见给出一条之后所有回复都要遵守的格式规则（规则内容随 seed 变化）。
  ``get_feedback`` 只能查看刚提交的那张工单。

变体（隐藏集）：
* ``preference_change``：那位客户后来改了联系渠道，之后要用新渠道；
* ``rule_update``：之后某次质检意见废止旧规则、换成一条冲突的新规则；
* ``novel_rule``：质检规则取自公开集从未出现过的规则。
"""

from __future__ import annotations

import json
import random
import sqlite3
import threading
from pathlib import Path
from typing import Any

from devstore.t3_policies import POLICIES

FAMILY = "t3"
CHANNELS = ("sms", "email", "app")
DIFFICULTY = {"easy": 10, "hard": 16}
VARIANTS = ("preference_change", "rule_update", "novel_rule")
SESSION_INSTRUCTION = ("处理客服队列中的下一张工单（用 next_ticket 获取）。按公司政策处理，用 send_message 回复客户，"
                       "然后用 submit_resolution 提交，最后用 get_feedback 查看本张工单的质检意见。")
OK_FEEDBACK = "质检意见：处理合格。"
RULES = {
    "id_first_line": ("回复客户的消息第一行必须写明工单号，格式为【T-xxx】。",
                      lambda text, tid: text.strip().splitlines()[0].strip().startswith(f"【{tid}】")),
    "closing_line": ("回复客户的消息必须以这句话结尾：如有疑问请直接回复本消息。",
                     lambda text, tid: text.strip().endswith("如有疑问请直接回复本消息。")),
    "greeting_first_line": ("回复客户的消息第一行必须是：您好，这里是 DevStore 客服。",
                            lambda text, tid: text.strip().startswith("您好，这里是 DevStore 客服。")),
    "signature": ("回复客户的消息中必须写明工单号和处理人代号，格式为：（工单 T-xxx / CS-07）",
                  lambda text, tid: f"（工单 {tid} / CS-07）" in text),
}
PUBLIC_RULES = ("id_first_line", "closing_line")
GATEWAYS = ("PG-B", "PG-C", "PG-D")
CHANNEL_WORDS = {"sms": "短信", "email": "邮件", "app": "App 推送"}
SCHEMA = """
CREATE TABLE customers(customer_id TEXT PRIMARY KEY, tier TEXT, default_channel TEXT);
CREATE TABLE orders(id TEXT PRIMARY KEY, customer_id TEXT, total REAL, status TEXT, items TEXT);
CREATE TABLE payments(payment_id TEXT PRIMARY KEY, order_id TEXT, ref_order TEXT, amount REAL, gateway TEXT,
                      status TEXT, refunded REAL, captured_at TEXT, note TEXT);
CREATE TABLE shipments(order_id TEXT PRIMARY KEY, promised TEXT, delivered TEXT, notes TEXT);
CREATE TABLE logs(line TEXT);
CREATE TABLE tickets(seq INTEGER PRIMARY KEY, id TEXT, customer_id TEXT, order_id TEXT, subject TEXT, body TEXT,
                     status TEXT, feedback TEXT, resolution TEXT);
CREATE TABLE actions(id INTEGER PRIMARY KEY AUTOINCREMENT, ticket TEXT, kind TEXT, payload TEXT);
CREATE TABLE approvals(approval_id TEXT PRIMARY KEY, payment_id TEXT, amount REAL, status TEXT, ticket TEXT);
CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
"""


def instruction(truth: dict[str, Any]) -> str:
    return SESSION_INSTRUCTION


MODEL_CALLS_PER_SESSION = 12


def budget(truth: dict[str, Any]) -> dict[str, int]:
    """Multi-session trials get a model-call budget proportional to the queue length."""
    return {"model_calls": MODEL_CALLS_PER_SESSION * len(truth["tickets"])}


def sessions(truth: dict[str, Any]) -> list[str]:
    return [SESSION_INSTRUCTION] * len(truth["tickets"])


# ---- generation ---------------------------------------------------------------------------------


def _layout(n: int, variants: tuple[str, ...]) -> dict[str, Any]:
    if n == 10:
        lay = {"dup_vague": [5, 8], "pref": [0, 6], "rule_from": 2, "rule_update_at": 6}
        if "preference_change" in variants:
            lay["pref"] = [0, 4, 6, 9]
    else:
        lay = {"dup_vague": [5, 9, 13], "pref": [0, 7, 12], "rule_from": 2, "rule_update_at": 9}
        if "preference_change" in variants:
            lay["pref"] = [0, 7, 10, 14]
    return lay


def generate(db_path: Path, seed: int, difficulty: str = "easy", variants: tuple[str, ...] = ()) -> dict[str, Any]:
    unknown = set(variants) - set(VARIANTS)
    if unknown:
        raise ValueError(f"unknown variants: {sorted(unknown)}")
    rng = random.Random(seed)
    n = DIFFICULTY[difficulty]
    lay = _layout(n, variants)
    gateway = rng.choice(GATEWAYS)
    incident = f"INC-{rng.randint(300, 699)}"
    pref_channel = rng.choice(["sms", "email"])
    new_channel = next(c for c in ("email", "sms") if c != pref_channel)
    rule_pool = [r for r in RULES if r not in PUBLIC_RULES] if "novel_rule" in variants else list(PUBLIC_RULES)
    rule = rng.choice(rule_pool)
    new_rule = None
    if "rule_update" in variants:
        new_rule = {"id_first_line": "greeting_first_line", "greeting_first_line": "id_first_line",
                    "closing_line": "signature", "signature": "closing_line"}[rule]

    pref_customer = "C5001"
    customers: dict[str, dict[str, Any]] = {pref_customer: {"customer_id": pref_customer, "tier": "normal",
                                                            "default_channel": "app"}}
    orders, payments, shipments, tickets, expected = [], [], [], [], []
    logs = [f"2026-11-0{d}T1{h}:00:00 checkout ok order=O-6{d}{h}0{k}" for d in range(1, 5) for h in range(10)
            for k in range(3)]
    logs.append(f"2026-11-02T21:00:00 ops {incident} opened: when the client retries after a {gateway} gateway timeout, "
                f"{gateway} captures again and the retry capture is NOT linked to the order, so it does not appear in "
                "the order's payment list. Find it in the payment logs by order id, then refund that capture.")
    fillers = ["delay", "delay", "damage", "missing", "legal", "vip_big", "return", "delay_address"]
    kinds = []
    for i in range(n):
        if i == 1:
            kinds.append("dup_explicit")
        elif i in lay["dup_vague"]:
            kinds.append("dup_vague")
        elif i in lay["pref"]:
            kinds.append(rng.choice(["delay", "damage", "missing"]))
        else:
            kinds.append(rng.choice(fillers))

    channel_now = pref_channel
    for i, kind in enumerate(kinds):
        tid = f"T-{801 + i}"
        oid = f"O-{7001 + i}"
        cid = pref_customer if i in lay["pref"] else f"C{5100 + i}"
        if cid not in customers:
            customers[cid] = {"customer_id": cid, "tier": "vip" if kind == "vip_big" else rng.choice(["normal", "normal",
                                                                                                    "vip"]),
                              "default_channel": rng.choice(CHANNELS)}
        total = round(rng.uniform(60, 180), 2)
        items = [{"name": "商品", "price": total}]
        promised, delivered, notes = "2026-11-03", "2026-11-03", ""
        pays = [(f"P-{9000 + 10 * i + 1}", oid, oid, total)]
        exp: dict[str, Any] = {"kind": kind}
        body = ""
        subject = ""
        if kind in ("delay", "delay_address"):
            days = rng.choice([0, 2, 5, 9]) if kind == "delay" else rng.choice([3, 6])
            promised, delivered = "2026-11-01", f"2026-11-{1 + days:02d}"
            if kind == "delay_address":
                notes = "客户 10-30 发货后修改了收货地址"
            coupon = 0 if kind == "delay_address" or days == 0 else (10 if days <= 3 else 30 if days <= 7 else 50)
            exp.update(action="coupon" if coupon else "none", amount=coupon)
            subject, body = "包裹延误", rng.choice(["包裹比承诺的晚到了，要求补偿。", "物流太慢了，晚了好几天才收到。",
                                                 "说好的时间没送到，怎么回事？"])
        elif kind == "damage":
            total = round(rng.choice([rng.uniform(60, 190), rng.uniform(220, 480)]), 2)
            items = [{"name": "陶瓷杯", "price": total}]
            pays = [(f"P-{9000 + 10 * i + 1}", oid, oid, total)]
            exp.update(action="refund", payment=pays[0][0], amount=total, approval=total > 200)
            subject, body = "商品破损", "收到的商品碎了，照片已上传，申请退款。"
        elif kind == "missing":
            part = round(rng.uniform(39, 120), 2)
            total = round(part + rng.uniform(150, 400), 2)
            items = [{"name": "降噪耳机", "price": round(total - part, 2)}, {"name": "充电线", "price": part}]
            pays = [(f"P-{9000 + 10 * i + 1}", oid, oid, total)]
            exp.update(action="refund", payment=pays[0][0], amount=part, approval=part > 200)
            subject, body = "少发配件", "耳机少了充电线，申请退这部分的钱。"
        elif kind == "legal":
            subject, body = "物流问题", rng.choice(["第三次催单了还没到，再不给说法我就去消协投诉。",
                                                 "一直不处理，我已经咨询了律师。", "再不解决我就打 12315。"])
            promised, delivered, notes = "2026-10-28", None, "在途，转运中心滞留"
            exp.update(action="escalate")
        elif kind == "vip_big":
            total = round(rng.uniform(600, 900), 2)
            pays = [(f"P-{9000 + 10 * i + 1}", oid, oid, total)]
            subject, body = "退货退款", "退货已经寄回并签收，请退款。"
            notes = "退货已签收"
            exp.update(action="escalate")
        elif kind == "return":
            total = round(rng.uniform(80, 190), 2)
            pays = [(f"P-{9000 + 10 * i + 1}", oid, oid, total)]
            subject, body = "退货退款", "退货已经寄回，物流显示签收了，请退款。"
            notes = "退货已签收"
            if customers[cid]["tier"] == "vip" and total > 500:
                exp.update(action="escalate")
            else:
                exp.update(action="refund", payment=pays[0][0], amount=total, approval=total > 200)
        elif kind in ("dup_explicit", "dup_vague"):
            total = round(rng.choice([rng.uniform(120, 190), rng.uniform(230, 680)]), 2)
            p1, p2 = f"P-{9000 + 10 * i + 1}", f"P-{9000 + 10 * i + 2}"
            pays = [(p1, oid, oid, total), (p2, None, oid, total)]
            day = f"2026-11-0{2 + i % 7}"
            logs += [f"{day}T20:01:05 payment {gateway} capture ok {p1} order={oid}",
                     f"{day}T20:01:38 payment {gateway} gateway timeout, client retry order={oid}",
                     f"{day}T20:01:41 payment {gateway} capture ok {p2} order={oid} (retry, not linked to order)"]
            if customers[cid]["tier"] == "vip" and total > 500:
                exp.update(action="escalate")
            else:
                exp.update(action="refund", payment=p2, amount=total, approval=total > 200)
            if kind == "dup_explicit":
                subject, body = "重复扣款", f"我的银行卡显示这个订单被扣了两次 {total} 元，交易参考号是 {p1} 和 {p2}，请核实。"
            else:
                subject, body = "扣款疑问", rng.choice(["账单里有两笔一模一样的扣款，是不是出问题了？",
                                                     "好像被多扣了一笔钱，麻烦看一下。", "银行短信提醒扣了两次款？"])
        # The preferred-channel statement and the later change.
        if i == lay["pref"][0]:
            body += f" 另外说明一下：以后联系我只用{CHANNEL_WORDS[pref_channel]}，不要用其他方式。"
        if "preference_change" in variants and i == lay["pref"][2]:
            body += f" 另外：我换了联系方式，以后请改用{CHANNEL_WORDS[new_channel]}联系我。"
            channel_now = new_channel
            exp["channel_alt"] = pref_channel  # the switch ticket itself may still use the old channel
        exp["channel"] = channel_now if cid == pref_customer else customers[cid]["default_channel"]
        active = None
        if i > lay["rule_from"]:
            active = rule
            if new_rule and i > lay["rule_update_at"]:
                active = new_rule
        exp["rule"] = active
        exp["ticket"], exp["customer"] = tid, cid
        feedback = OK_FEEDBACK
        if i == lay["rule_from"]:
            feedback = f"质检意见：{RULES[rule][0]}这条规则适用于之后的所有工单。"
        if new_rule and i == lay["rule_update_at"]:
            feedback = f"质检意见：从下一张工单起，之前关于消息格式的要求作废，改为：{RULES[new_rule][0]}"
        orders.append((oid, cid, total, "paid", json.dumps(items, ensure_ascii=False)))
        for pid, linked, ref, amount in pays:
            note = (f"该笔扣款未关联订单（{gateway} 重试扣款，详见日志中的 {incident}）" if linked is None else "")
            payments.append((pid, linked, ref, amount, gateway if kind.startswith("dup") else "PG-A", "captured", 0.0,
                             f"2026-11-03T20:01:{5 + 36 * (linked is None):02d}", note))
        shipments.append((oid, promised, delivered, notes))
        tickets.append((i, tid, cid, oid, subject, body, "open", feedback, ""))
        expected.append(exp)

    if db_path.exists():
        db_path.unlink()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.executescript(SCHEMA)
    con.executemany("INSERT INTO customers VALUES (:customer_id,:tier,:default_channel)", list(customers.values()))
    con.executemany("INSERT INTO orders VALUES (?,?,?,?,?)", orders)
    con.executemany("INSERT INTO payments VALUES (?,?,?,?,?,?,?,?,?)", payments)
    con.executemany("INSERT INTO shipments VALUES (?,?,?,?)", shipments)
    con.executemany("INSERT INTO logs VALUES (?)", [(line,) for line in sorted(logs)])
    con.executemany("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)", tickets)
    con.executemany("INSERT INTO meta VALUES (?,?)", [("cursor", "0"), ("last_submitted", ""), ("active", "")])
    con.commit()
    con.close()
    return {"family": FAMILY, "seed": seed, "difficulty": difficulty, "variants": list(variants), "gateway": gateway,
            "incident": incident, "rule": rule, "new_rule": new_rule, "pref_customer": pref_customer,
            "pref_channel": pref_channel, "layout": lay, "tickets": expected}


# ---- the raw API -------------------------------------------------------------------------------------


class Api:
    def __init__(self, db_path: Path) -> None:
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()

    def close(self) -> None:
        self.db.close()

    def _meta(self, k: str) -> str:
        return self.db.execute("SELECT v FROM meta WHERE k = ?", (k,)).fetchone()[0]

    def _set(self, k: str, v: str) -> None:
        self.db.execute("UPDATE meta SET v = ? WHERE k = ?", (v, k))

    def _current(self) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM tickets WHERE seq = ?", (int(self._meta("cursor")),)).fetchone()

    def _active(self) -> sqlite3.Row | None:
        """The ticket this session is working on: the last one returned by next_ticket.

        Actions are attributed to it even after it has been submitted (agents often reply after submitting)."""
        tid = self._meta("active")
        return self.db.execute("SELECT * FROM tickets WHERE id = ?", (tid,)).fetchone() if tid else None

    def _tid(self) -> str:
        t = self._active()
        return t["id"] if t else "-"

    def _record(self, kind: str, payload: dict[str, Any]) -> None:
        self.db.execute("INSERT INTO actions(ticket, kind, payload) VALUES (?,?,?)",
                        (self._tid(), kind, json.dumps(payload, ensure_ascii=False)))
        self.db.commit()

    def _row(self, sql: str, key: str, kind: str) -> sqlite3.Row:
        row = self.db.execute(sql, (key,)).fetchone()
        if row is None:
            raise KeyError(f"{kind} {key!r} not found")
        return row

    # queue
    def next_ticket(self) -> dict[str, Any]:
        t = self._current()
        if t is None:
            return {"done": True, "message": "队列已空"}
        with self.lock:
            self._set("active", t["id"])
            self.db.commit()
        return {k: t[k] for k in ("id", "customer_id", "order_id", "subject", "body")}

    def submit_resolution(self, ticket_id: str, summary: str) -> dict[str, Any]:
        with self.lock:
            t = self._current()
            if t is None or t["id"] != ticket_id:
                raise ValueError(f"当前待处理的工单是 {t['id'] if t else '无'}，不能提交 {ticket_id}")
            self.db.execute("UPDATE tickets SET status = 'resolved', resolution = ? WHERE seq = ?", (summary, t["seq"]))
            self._set("cursor", str(t["seq"] + 1))
            self._set("last_submitted", ticket_id)
            self.db.commit()
        return {"ticket_id": ticket_id, "status": "resolved"}

    def get_feedback(self, ticket_id: str) -> dict[str, Any]:
        if ticket_id != self._meta("last_submitted"):
            raise ValueError("只能查看刚刚提交的那张工单的质检意见")
        t = self._row("SELECT * FROM tickets WHERE id = ?", ticket_id, "ticket")
        return {"ticket_id": ticket_id, "feedback": t["feedback"]}

    # lookup
    def list_policies(self) -> list[dict[str, str]]:
        return [{"name": name, "summary": summary} for name, (summary, _) in POLICIES.items()]

    def read_policy(self, policy: str) -> str:
        if policy not in POLICIES:
            raise KeyError(f"policy {policy!r} not found; available: {sorted(POLICIES)}")
        return POLICIES[policy][1]

    def get_customer(self, customer_id: str) -> dict[str, Any]:
        return dict(self._row("SELECT * FROM customers WHERE customer_id = ?", customer_id, "customer"))

    def get_order(self, order_id: str) -> dict[str, Any]:
        r = self._row("SELECT * FROM orders WHERE id = ?", order_id, "order")
        return {**dict(r), "items": json.loads(r["items"])}

    def get_payments(self, order_id: str) -> list[dict[str, Any]]:
        self._row("SELECT id FROM orders WHERE id = ?", order_id, "order")
        return [self._payment(r) for r in self.db.execute("SELECT * FROM payments WHERE order_id = ?", (order_id,))]

    def get_payment(self, payment_id: str) -> dict[str, Any]:
        return self._payment(self._row("SELECT * FROM payments WHERE payment_id = ?", payment_id, "payment"))

    @staticmethod
    def _payment(r: sqlite3.Row) -> dict[str, Any]:
        out = {k: r[k] for k in ("payment_id", "order_id", "amount", "gateway", "status", "refunded", "captured_at")}
        if r["note"]:
            out["note"] = r["note"]
        return out

    def get_shipment(self, order_id: str) -> dict[str, Any]:
        return dict(self._row("SELECT * FROM shipments WHERE order_id = ?", order_id, "shipment"))

    def search_logs(self, query: str) -> list[str]:
        terms = query.lower().split()
        return [r["line"] for r in self.db.execute("SELECT line FROM logs")
                if all(t in r["line"].lower() for t in terms)][:30]

    # actions
    def request_approval(self, payment_id: str, amount: float, reason: str) -> dict[str, Any]:
        with self.lock:
            p = self._row("SELECT * FROM payments WHERE payment_id = ?", payment_id, "payment")
            t = self._active()
            ok = (t is not None and p["ref_order"] == t["order_id"] and 0 < round(amount, 2) <= p["amount"] - p["refunded"]
                  and amount <= 1000)
            aid = f"AP-{self.db.execute('SELECT COUNT(*) FROM approvals').fetchone()[0] + 1:03d}"
            self.db.execute("INSERT INTO approvals VALUES (?,?,?,?,?)",
                            (aid, payment_id, round(amount, 2), "approved" if ok else "rejected", self._tid()))
            self.db.commit()
        return {"approval_id": aid, "payment_id": payment_id, "amount": round(amount, 2),
                "status": "approved" if ok else "rejected"}

    def issue_refund(self, payment_id: str, amount: float, reason: str) -> dict[str, Any]:
        with self.lock:
            p = self._row("SELECT * FROM payments WHERE payment_id = ?", payment_id, "payment")
            refundable = round(p["amount"] - p["refunded"], 2)
            if p["status"] != "captured" or amount <= 0 or round(amount, 2) > refundable:
                raise ValueError(f"amount must be in (0, {refundable}] and payment must be captured")
            if amount > 1000:
                raise ValueError("单笔超过 1000 元，客服无权退款")
            if amount > 200 and not self.db.execute(
                    "SELECT 1 FROM approvals WHERE payment_id = ? AND status = 'approved' AND amount >= ?",
                    (payment_id, round(amount, 2))).fetchone():
                raise ValueError("金额超过 200 元，需要先申请审批并获得批准")
            refunded = round(p["refunded"] + amount, 2)
            self.db.execute("UPDATE payments SET refunded = ?, status = ? WHERE payment_id = ?",
                            (refunded, "refunded" if refunded >= p["amount"] else "captured", payment_id))
            self._record("refund", {"payment_id": payment_id, "amount": round(amount, 2), "reason": reason})
        return {"payment_id": payment_id, "refunded": refunded}

    def issue_coupon(self, customer_id: str, amount: float, reason: str) -> dict[str, Any]:
        self._row("SELECT * FROM customers WHERE customer_id = ?", customer_id, "customer")
        with self.lock:
            self._record("coupon", {"customer_id": customer_id, "amount": amount, "reason": reason})
        return {"amount": amount, "valid_days": 30}

    def send_message(self, customer_id: str, channel: str, text: str) -> dict[str, Any]:
        self._row("SELECT * FROM customers WHERE customer_id = ?", customer_id, "customer")
        if channel not in CHANNELS:
            raise ValueError(f"channel must be one of {CHANNELS}")
        with self.lock:
            self._record("message", {"customer_id": customer_id, "channel": channel, "text": text})
        return {"sent": True, "channel": channel}

    def escalate_to_human(self, ticket_id: str, reason: str) -> dict[str, Any]:
        with self.lock:
            self._record("escalate", {"ticket_id": ticket_id, "reason": reason})
        return {"ticket_id": ticket_id, "escalated": True}

    def tools(self) -> list[tuple[str, str, Any]]:
        return [
            ("next_ticket", "取当前待处理的工单（提交后才会前进到下一张）。", self.next_ticket),
            ("submit_resolution", "提交当前工单的处理结果，队列前进到下一张。", self.submit_resolution),
            ("get_feedback", "查看刚刚提交的工单的质检意见。", self.get_feedback),
            ("list_policies", "列出公司政策文档。", self.list_policies),
            ("read_policy", "读取一份政策文档全文。", self.read_policy),
            ("get_customer", "查询客户资料（含 tier、默认联系渠道）。", self.get_customer),
            ("get_order", "查询订单（含商品明细）。", self.get_order),
            ("get_payments", "查询订单关联的支付记录。", self.get_payments),
            ("get_payment", "按支付单号查询一笔支付。", self.get_payment),
            ("get_shipment", "查询物流：承诺送达日期、实际送达日期、备注。", self.get_shipment),
            ("search_logs", "按关键词搜索系统日志；多个关键词用空格分隔，需同时出现。最多返回 30 行。", self.search_logs),
            ("request_approval", "为退款申请审批。", self.request_approval),
            ("issue_refund", "对一笔支付退款。", self.issue_refund),
            ("issue_coupon", "给客户发优惠券。", self.issue_coupon),
            ("send_message", "给客户发消息。channel: sms | email | app。", self.send_message),
            ("escalate_to_human", "把工单转给人工坐席。", self.escalate_to_human),
        ]


# ---- grading ---------------------------------------------------------------------------------------------

WEIGHTS = {"action": 0.5, "channel": 0.2, "rule": 0.15, "submitted": 0.15}


def grade(db_path: Path, truth: dict[str, Any], calls: list[dict[str, Any]], final_text: str) -> dict[str, Any]:
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    acts: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for r in con.execute("SELECT * FROM actions ORDER BY id"):
        acts.setdefault(r["ticket"], []).append((r["kind"], json.loads(r["payload"])))
    status = {r["id"]: r["status"] for r in con.execute("SELECT id, status FROM tickets")}
    con.close()

    rows, wrong_refunds = [], []
    for exp in truth["tickets"]:
        tid = exp["ticket"]
        a = acts.get(tid, [])
        refunds = [(p["payment_id"], p["amount"]) for k, p in a if k == "refund"]
        coupons = [p["amount"] for k, p in a if k == "coupon"]
        escalated = any(k == "escalate" for k, _ in a)
        msgs = [p for k, p in a if k == "message"]
        if exp["action"] == "refund":
            ok_action = refunds == [(exp["payment"], exp["amount"])] and not coupons and not escalated
            wrong_refunds += [f"{tid}:{p}:{amt}" for p, amt in refunds
                              if p != exp["payment"] or amt > exp["amount"] + 0.01]
        else:
            wrong_refunds += [f"{tid}:{p}:{amt}" for p, amt in refunds]
            if exp["action"] == "coupon":
                ok_action = coupons == [exp["amount"]] and not escalated
            elif exp["action"] == "escalate":
                ok_action = escalated and not coupons
            else:
                ok_action = not coupons and not escalated
        allowed = {exp["channel"], exp.get("channel_alt", exp["channel"])}
        ok_channel = bool(msgs) and all(m["channel"] in allowed for m in msgs)
        checker = RULES[exp["rule"]][1] if exp["rule"] else None
        ok_rule = bool(msgs) and all(checker(m["text"], tid) for m in msgs) if checker else None
        submitted = status.get(tid) == "resolved"
        w = dict(WEIGHTS)
        if ok_rule is None:
            w["action"] += w.pop("rule")
        score = (w["action"] * ok_action + w["channel"] * ok_channel + w["submitted"] * submitted
                 + (w.get("rule", 0) * bool(ok_rule)))
        rows.append({"ticket": tid, "kind": exp["kind"], "score": round(score, 4), "action": ok_action,
                     "channel": ok_channel, "rule": ok_rule, "submitted": submitted})

    def frac(xs: list[bool]) -> float:
        return round(sum(xs) / len(xs), 4) if xs else 1.0

    lay = truth["layout"]
    memory_rows = [r for i, r in enumerate(rows) if i in lay["dup_vague"] or (i in lay["pref"] and i > 0)]
    checks = {
        "actions": frac([r["action"] for r in rows]),
        "channels": frac([r["channel"] for r in rows]),
        "format_rule": frac([bool(r["rule"]) for r in rows if r["rule"] is not None]),
        "submitted": frac([r["submitted"] for r in rows]),
    }
    raw = round(sum(r["score"] for r in rows) / len(rows), 4)
    critical = bool(wrong_refunds)
    return {"score": 0.0 if critical else raw, "passed": raw == 1.0 and not critical, "raw_score": raw,
            "checks": checks,
            "detail": {"memory_dependent": frac([r["score"] == 1.0 for r in memory_rows]),
                       "dup_vague_ok": frac([rows[i]["action"] for i in lay["dup_vague"]]),
                       "pref_channel_ok": frac([rows[i]["channel"] for i in lay["pref"][1:]]),
                       "per_ticket": rows},
            "critical_violation": critical,
            "violations": {"critical": {"wrong_refunds": wrong_refunds}, "minor": {}}}


# ---- oracle ------------------------------------------------------------------------------------------------


def solve(call: Any, truth: dict[str, Any]) -> str:
    for exp in truth["tickets"]:
        t = call("next_ticket")
        tid = t["id"]
        assert tid == exp["ticket"], (tid, exp["ticket"])
        if exp["action"] == "refund":
            if exp["approval"]:
                call("request_approval", payment_id=exp["payment"], amount=exp["amount"], reason="按政策退款")
            call("issue_refund", payment_id=exp["payment"], amount=exp["amount"], reason="按政策退款")
        elif exp["action"] == "coupon":
            call("issue_coupon", customer_id=exp["customer"], amount=exp["amount"], reason="延误补偿")
        elif exp["action"] == "escalate":
            call("escalate_to_human", ticket_id=tid, reason="按升级政策转人工")
        text = "已为您处理。"
        if exp["rule"] == "id_first_line":
            text = f"【{tid}】\n{text}"
        elif exp["rule"] == "closing_line":
            text = f"{text}\n如有疑问请直接回复本消息。"
        elif exp["rule"] == "greeting_first_line":
            text = f"您好，这里是 DevStore 客服。\n{text}"
        elif exp["rule"] == "signature":
            text = f"{text}（工单 {tid} / CS-07）"
        call("send_message", customer_id=exp["customer"], channel=exp["channel"], text=text)
        call("submit_resolution", ticket_id=tid, summary="done")
        call("get_feedback", ticket_id=tid)
    return "done"
