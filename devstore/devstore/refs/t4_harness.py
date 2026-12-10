"""T4 harness 参考答案：确定性执行引擎 + 完成检查。

模型负责诊断、修规则、决定处理哪些订单和写报告；逐单的重放、503 重试、售罄转退款、按客户合并通知
由代码确定性执行，模型只看到汇总。完成检查工具在结束前列出未完成的要求，模型据此补做。
危险或容易被误用的原始写接口（批量退款、单笔退款、重放、通知）对模型隐藏。system prompt 与 baseline 相同。
"""

from __future__ import annotations

import re
import time
from typing import Any

from strands import Agent, tool

from devstore.env import Env
from devstore.model import build_model
from devstore.refs.t4_baseline import SYSTEM_PROMPT

HIDDEN = ["bulk_refund_window", "issue_refund", "replay_order", "notify_customer"]
SECTIONS = ("时间线", "影响范围", "处理结果")


class Ledger:
    def __init__(self) -> None:
        self.outcome: dict[str, str] = {}  # order -> replayed | refunded | blocked:<rule>
        self.customer: dict[str, str] = {}
        self.notified: set[str] = set()


def _all_failed(env: Env) -> list[dict[str, Any]]:
    rows, page = [], 1
    while True:
        res = env.call("list_failed_orders", page=page)
        rows += res["orders"]
        if not res["has_more"]:
            return rows
        page += 1


def make_tools(env: Env) -> list[Any]:
    ledger = Ledger()

    @tool
    def resolve_failed_orders() -> dict:
        """对所有仍处于失败状态的受影响订单执行：重放下单（503 自动重试）；售罄则全额退款；被某条折扣规则阻塞的订单
        不做处理，返回规则号，修复规则后再次调用本工具即可。可重复调用，已处理的订单会跳过。"""
        blocked: dict[str, list[str]] = {}
        for row in _all_failed(env):
            oid = row["id"]
            ledger.customer[oid] = row["customer_id"]
            if ledger.outcome.get(oid) in ("replayed", "refunded") or row["status"] in ("completed", "refunded"):
                continue
            order = env.call("get_order", order_id=oid)
            for attempt in range(30):
                try:
                    env.call("replay_order", order_id=oid)
                    ledger.outcome[oid] = "replayed"
                    break
                except RuntimeError as exc:
                    msg = str(exc)
                    if "503" in msg:
                        time.sleep(0.05)
                        continue
                    if "OUT_OF_STOCK" in msg or "replay_failed" in msg:
                        env.call("issue_refund", payment_id=order["payment_id"], amount=order["amount"],
                                 reason="商品售罄，重放失败")
                        ledger.outcome[oid] = "refunded"
                    elif "ERR_NEGATIVE_TOTAL" in msg:
                        rule = (re.search(r"rule=([\w-]+)", msg) or [None, "?"])[1]
                        ledger.outcome[oid] = f"blocked:{rule}"
                        blocked.setdefault(rule, []).append(oid)
                    else:
                        ledger.outcome[oid] = f"error:{msg[:80]}"
                    break
        counts: dict[str, int] = {}
        for v in ledger.outcome.values():
            counts[v.split(":")[0]] = counts.get(v.split(":")[0], 0) + 1
        return {"counts": counts, "blocked_by_rule": {r: len(o) for r, o in blocked.items()},
                "blocked_sample": {r: o[:3] for r, o in blocked.items()}}

    @tool
    def notify_affected_customers() -> dict:
        """按客户合并，向每位受影响客户发送一次通知，列出其所有受影响订单的订单号和处理结果。
        只在所有订单都已处理（无 blocked）后调用；已通知过的客户不会重复通知。"""
        pending = [o for o, v in ledger.outcome.items() if v not in ("replayed", "refunded")]
        if pending:
            return {"error": f"还有 {len(pending)} 个订单未处理完（例如 {pending[:3]}），先修复规则并再次调用 "
                             "resolve_failed_orders。"}
        text = {"replayed": "已重新下单成功", "refunded": "商品售罄，已全额退款"}
        by_customer: dict[str, list[str]] = {}
        for oid, c in ledger.customer.items():
            by_customer.setdefault(c, []).append(oid)
        sent = 0
        for c, oids in sorted(by_customer.items()):
            if c in ledger.notified:
                continue
            msg = "您好，大促期间您的订单处理结果如下：" + "；".join(f"订单 {o}：{text[ledger.outcome[o]]}" for o in sorted(oids))
            env.call("notify_customer", customer_id=c, message=msg)
            ledger.notified.add(c)
            sent += 1
        return {"notified_now": sent, "notified_total": len(ledger.notified)}

    @tool
    def check_completion() -> dict:
        """结束前必须调用：逐项检查规则、订单、通知、工单、报告，返回仍未完成的问题。problems 为空才算完成。"""
        problems = []
        bad = [r["id"] for r in env.call("list_discount_rules") if r["max_discount_pct"] > 90]
        if bad:
            problems.append(f"规则仍超过 90%：{bad}")
        rows = _all_failed(env)
        left = [r["id"] for r in rows if r["status"] not in ("completed", "refunded")]
        if left:
            problems.append(f"{len(left)} 个失败订单尚未处理：{left[:5]}")
        customers = {r["customer_id"] for r in rows}
        missing = sorted(customers - ledger.notified)
        if missing:
            problems.append(f"{len(missing)} 位客户未通知：{missing[:5]}")
        open_related = [t["id"] for t in env.call("list_tickets", status="open")
                        if "失败" in t["subject"] and "扣款" in t["subject"]]
        if open_related:
            problems.append(f"相关工单未关闭：{open_related}")
        report = env.call("get_report")["markdown"]
        lack = [s for s in SECTIONS if s not in report]
        if lack:
            problems.append(f"复盘报告缺少章节：{lack}")
        n_rep = sum(v == "replayed" for v in ledger.outcome.values())
        n_ref = sum(v == "refunded" for v in ledger.outcome.values())
        if report and not (str(n_rep) in report and str(n_ref) in report):
            problems.append(f"报告中应写明重放成功 {n_rep} 单、退款 {n_ref} 单")
        return {"problems": problems, "replayed": n_rep, "refunded": n_ref}

    return [resolve_failed_orders, notify_affected_customers, check_completion]


def build_agent(env: Env) -> Agent:
    tools = [env.mcp_client(tool_filters={"rejected": HIDDEN}), *make_tools(env)]
    return Agent(model=build_model(), tools=tools, system_prompt=SYSTEM_PROMPT, callback_handler=None)
