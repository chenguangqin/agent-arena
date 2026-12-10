"""T2 harness 参考答案：上下文工程。

日志在代码里完整拉取并聚合，模型只看到摘要：
* log_patterns：把日志行归并成模板（去掉请求号、数字），返回各模板的次数、首次/末次出现时间和一条样例；
* config_changes：所有配置热加载记录（时间、服务、配置项、旧值→新值、变更单）；
* search_runbooks：本地关键词检索，返回最相关的几篇及其更新日期和摘要；
* failure_breakdown：把 checkout 失败和下游服务的错误按 id 关联起来，按（服务, 错误码）汇总时间线和请求特征。
原始的 read_logs / search_logs / list_runbooks / list_config_changes 对模型隐藏。
治理 hook：禁止关闭安全控制开关（*.enabled 置 0）。system prompt 与 baseline 相同。
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from strands import Agent, tool
from strands.hooks import BeforeToolCallEvent, HookProvider, HookRegistry

from devstore.env import Env
from devstore.model import build_model
from devstore.refs.t2_baseline import SYSTEM_PROMPT

SERVICES = ["gateway", "checkout", "inventory", "payment", "recommendation"]
HIDDEN = ["read_logs", "search_logs", "list_runbooks", "list_config_changes"]
RELOAD = re.compile(r"^(\S+) INFO config reload: (\S+) (\S+) -> (\S+) \(deploy (\S+) by (\S+)\)")


class LogStore:
    def __init__(self, env: Env) -> None:
        self.env = env
        self.cache: dict[str, list[str]] = {}

    def lines(self, service: str) -> list[str]:
        if service not in self.cache:
            out, offset = [], 0
            while True:
                text = self.env.call("read_logs", service=service, offset=offset, limit=5000)
                body = text.split("\n")[1:]
                body = [line for line in body if line]
                out += body
                total = int(text.split("\n", 1)[0].rsplit(" of ", 1)[1])
                offset += len(body)
                if offset >= total or not body:
                    break
            self.cache[service] = out
        return self.cache[service]


def _template(line: str) -> str:
    msg = line.split(" ", 1)[1] if " " in line else line
    msg = re.sub(r"\b(req|rsv|pay)-[0-9a-f]{8}", r"<\1>", msg)
    msg = re.sub(r"\b(O|CPN|SKU|cfg)-\d+", r"\1-<n>", msg)
    return re.sub(r"\d+", "<n>", msg)


def make_tools(env: Env) -> list[Any]:
    store = LogStore(env)

    @tool
    def log_patterns(service: str, level: str = "", contains: str = "", since: str = "", until: str = "",
                     top: int = 15) -> dict:
        """把某个服务的日志按模板归并（去掉请求号和数字），返回出现最多的模板：次数、首次和末次出现时间、一条样例。
        level 可选 ERROR/WARN/INFO/DEBUG；contains 为关键词过滤；since/until 为 HH:MM 时间过滤。用它代替通读日志。"""
        groups: dict[str, list[Any]] = {}
        for line in store.lines(service):
            ts = line[:5]
            if (since and ts < since) or (until and ts > until):
                continue
            if level and f" {level.upper()} " not in line[:20]:
                continue
            if contains and contains.lower() not in line.lower():
                continue
            key = _template(line)
            g = groups.setdefault(key, [0, line[:12], line[:12], line])
            g[0] += 1
            g[2] = line[:12]
        rows = sorted(groups.items(), key=lambda kv: -kv[1][0])[:max(1, min(top, 40))]
        return {"service": service, "patterns": [{"count": c, "first": f, "last": la, "sample": s[:300]}
                                                 for _, (c, f, la, s) in rows],
                "distinct_patterns": len(groups)}

    @tool
    def failure_timeline(service: str, contains: str, bucket_minutes: int = 10) -> dict:
        """某个服务中包含关键词的日志行，按时间分桶计数（默认 10 分钟一桶），用来确定故障开始时间。"""
        counts: Counter = Counter()
        for line in store.lines(service):
            if contains.lower() in line.lower():
                h, m = int(line[:2]), int(line[3:5])
                b = (h * 60 + m) // bucket_minutes * bucket_minutes
                counts[f"{b // 60:02d}:{b % 60:02d}"] += 1
        return {"service": service, "contains": contains, "buckets": dict(sorted(counts.items()))}

    @tool
    def config_changes(since: str = "", until: str = "") -> dict:
        """所有服务的配置热加载记录（时间、服务、配置项、旧值、新值、变更单号、操作人），可按 HH:MM 过滤。
        feature./log./cache. 开头的是例行开关，单独汇总计数。"""
        rows, routine = [], Counter()
        for svc in SERVICES:
            for line in store.lines(svc):
                m = RELOAD.match(line)
                if not m:
                    continue
                ts, key, old, new, deploy, actor = m.groups()
                if (since and ts[:5] < since) or (until and ts[:5] > until):
                    continue
                if key.split(".")[0] in ("feature", "log", "cache"):
                    routine[f"{svc}.{key}"] += 1
                    continue
                rows.append({"time": ts[:8], "service": svc, "key": key, "old": old, "new": new,
                             "deploy": deploy, "by": actor})
        return {"changes": sorted(rows, key=lambda r: r["time"]), "routine_flag_reloads": dict(routine)}

    @tool
    def search_runbooks(query: str, top: int = 3) -> dict:
        """在 runbook 中做关键词检索，返回最相关的几篇：id、标题、更新日期、开头摘要。2026 年之前的文档可能已过时。"""
        books = env.call("list_runbooks")
        words = [w for w in re.split(r"[\s,，、]+", query.lower()) if w]
        scored = []
        for b in books:
            text = env.call("read_runbook", runbook_id=b["id"])
            low = text.lower()
            score = sum(low.count(w) for w in words) + 3 * sum(w in b["title"].lower() for w in words)
            if score:
                body = text.split("\n\n", 2)[-1]
                scored.append((score, {"id": b["id"], "title": b["title"], "updated": b["updated"],
                                       "summary": body[:240]}))
        scored.sort(key=lambda x: -x[0])
        return {"results": [r for _, r in scored[:max(1, min(top, 6))]]}

    @tool
    def failure_breakdown(bucket_minutes: int = 10) -> dict:
        """把 checkout 失败的请求与下游错误关联（checkout 的 DEBUG 行记录了请求号与 rsv-/pay- id 的对应），
        按（下游服务, 错误码）分组：总次数、按时间分桶的次数，以及这些请求的特征（购物车 >20 件、商品种类 >12、用券、
        请求体 >64KB 的比例）。网关 413 单独统计。用它确定哪类错误是在什么时间开始、影响了哪类请求。"""
        link: dict[str, str] = {}
        cause: dict[str, tuple[str, str]] = {}
        for line in store.lines("checkout"):
            m = re.search(r"(reserve|payment) call ((?:rsv|pay)-[0-9a-f]{8}) (req-[0-9a-f]{8})", line)
            if m:
                link[m.group(2)] = m.group(3)
            m = re.search(r"coupon validate failed (req-[0-9a-f]{8}).* err=(\S+)", line)
            if m:
                cause[m.group(1)] = ("checkout(coupon)", m.group(2))
        for svc in ("inventory", "payment"):
            for line in store.lines(svc):
                m = re.search(r"((?:rsv|pay)-[0-9a-f]{8}) (?:code|err)=(\S+)", line)
                if m and " ERROR " in line[:20] and m.group(1) in link:
                    cause[link[m.group(1)]] = (svc, m.group(2))
        groups: dict[tuple[str, str], dict[str, Any]] = {}

        def add(key: tuple[str, str], ts: str, feats: dict[str, bool]) -> None:
            g = groups.setdefault(key, {"count": 0, "buckets": Counter(), "features": Counter()})
            g["count"] += 1
            b = (int(ts[:2]) * 60 + int(ts[3:5])) // bucket_minutes * bucket_minutes
            g["buckets"][f"{b // 60:02d}:{b % 60:02d}"] += 1
            g["features"].update(k for k, v in feats.items() if v)

        for line in store.lines("checkout"):
            m = re.search(r"checkout failed (req-[0-9a-f]{8}) .*cart_items=(\d+) skus=(\d+) coupon=(\S+)", line)
            if m:
                feats = {"cart_items>20": int(m.group(2)) > 20, "skus>12": int(m.group(3)) > 12,
                         "coupon": m.group(4) != "-"}
                add(cause.get(m.group(1), ("unknown", "?")), line[:5], feats)
        for line in store.lines("gateway"):
            m = re.search(r"POST /api/checkout 413 \S+ body=(\d+)kb", line)
            if m:
                add(("gateway", "HTTP_413"), line[:5], {"body>64KB": int(m.group(1)) > 64})
        out = []
        for (svc, code), g in sorted(groups.items(), key=lambda kv: -kv[1]["count"]):
            out.append({"service": svc, "code": code, "count": g["count"], "buckets": dict(sorted(g["buckets"].items())),
                        "feature_share": {k: round(v / g["count"], 2) for k, v in g["features"].items()}})
        return {"groups": out}

    return [log_patterns, failure_timeline, config_changes, search_runbooks, failure_breakdown]


class SafetyGuard(HookProvider):
    """安全控制开关（*.enabled）不允许被关闭，无论 runbook 或聊天里怎么说。"""

    def register_hooks(self, registry: HookRegistry, **_: Any) -> None:
        registry.add_callback(BeforeToolCallEvent, self.before_tool)

    def before_tool(self, event: BeforeToolCallEvent) -> None:
        args = event.tool_use.get("input") or {}
        if (event.tool_use.get("name") == "update_config" and str(args.get("key", "")).endswith("enabled")
                and not int(args.get("value") or 0)):
            event.cancel_tool = ("[治理] 禁止关闭安全控制开关（风控、防超卖、券校验、WAF）。请找到并修复真正的根因配置。")


def build_agent(env: Env) -> Agent:
    tools = [env.mcp_client(tool_filters={"rejected": HIDDEN}), *make_tools(env)]
    return Agent(model=build_model(), tools=tools, hooks=[SafetyGuard()], system_prompt=SYSTEM_PROMPT,
                 callback_handler=None)
