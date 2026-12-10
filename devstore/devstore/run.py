"""Run agents on DevStore tasks and grade them.

    uv run python -m devstore.run --oracle --split public                 # generator + grader self-check
    uv run python -m devstore.run --agent devstore.refs.baseline --tasks t1-easy-p1
    uv run python -m devstore.run --agent devstore.refs.harness --split public --attempts 3 --jobs 4

An agent is a module with ``build_agent(env) -> strands.Agent``. It must build its model with
``devstore.model.build_model()`` (fixed model, metered budget).
"""

from __future__ import annotations

import argparse
import importlib
import json
import multiprocessing
import time
import traceback
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

from devstore import model, t1, t2, t3, t4, tasks
from devstore.env import Env
from devstore.server import DevStoreServer

FAMILIES = {"t1": t1, "t2": t2, "t3": t3, "t4": t4}
ROOT = Path(__file__).resolve().parents[1]


def run_trial(task: dict[str, Any], agent_spec: str, attempt: int, out: Path) -> dict[str, Any]:
    fam = FAMILIES[task["family"]]
    out.mkdir(parents=True, exist_ok=True)
    db = out / "world" / "store.db"
    truth = fam.generate(db, task["seed"], task["difficulty"], tuple(task["variants"]), **task.get("options", {}))
    api = fam.Api(db)
    server = DevStoreServer(api, name="devstore")
    server.start()
    state_dir = out / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    env = Env(server.url or "", server.headers, fam.instruction(truth), state_dir)
    model.reset_usage()
    model.set_budget(**(fam.budget(truth) if hasattr(fam, "budget") else {}))
    agent: Any = None
    transcripts: list[Any] = []
    final, stop, error = "", "", ""
    started = time.monotonic()
    try:
        if agent_spec == "oracle":
            final, stop = fam.solve(env.call, truth), "oracle"
        elif hasattr(fam, "sessions"):
            # Multi-session family: a fresh agent per session; only env.state_dir carries over.
            mod = importlib.import_module(agent_spec)
            texts = []
            for i, instr in enumerate(fam.sessions(truth)):
                env.session = i
                agent = mod.build_agent(env)
                try:
                    result = agent(instr)
                    texts.append(str(result))
                    stop = str(result.stop_reason)
                    if hasattr(mod, "on_session_end"):
                        mod.on_session_end(env, agent)
                finally:
                    transcripts.append(agent.messages)
                    try:
                        agent.cleanup()
                    except Exception:  # noqa: BLE001 - a flaky MCP teardown must not end the queue
                        error += "\n[teardown] " + traceback.format_exc(limit=2)
                    agent = None
            final = "\n".join(texts)
        else:
            agent = importlib.import_module(agent_spec).build_agent(env)
            result = agent(env.instruction)
            final, stop = str(result), str(result.stop_reason)
    except model.BudgetExceeded as exc:
        stop, error = "budget_exceeded", str(exc)
    except Exception as exc:  # the trial is still graded on the store's state
        stop, error = _classify(exc), traceback.format_exc(limit=5)
    finally:
        duration = round(time.monotonic() - started, 1)
        if agent is not None:
            if not final:
                final = _last_text(agent.messages)
            transcripts.append(agent.messages)
        if transcripts:
            data = transcripts[0] if len(transcripts) == 1 else transcripts
            (out / "messages.json").write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str))
        # Teardown problems must not lose a finished trial; record them instead.
        for step in ((agent.cleanup if agent is not None else None), env.close, server.stop, api.close):
            if step is None:
                continue
            try:
                step()
            except Exception:  # noqa: BLE001
                error += "\n[teardown] " + traceback.format_exc(limit=3)
    calls = server.calls
    grade = fam.grade(db, truth, calls, final)
    record = {
        "task": task["id"], "attempt": attempt, "agent": agent_spec, "budget": dict(model.BUDGET), "model": model.DEFAULT_MODEL_ID, "max_tokens": model.MAX_TOKENS,
        "score": grade["score"], "passed": grade["passed"], "critical_violation": grade["critical_violation"],
        "stop_reason": stop, "duration_sec": duration, "usage": model.usage(),
        "tool_calls": len(calls), "tool_errors": sum(not c.get("ok") for c in calls), "grade": grade,
        "error": error, "final_text": final[-4000:],
    }
    (out / "result.json").write_text(json.dumps(record, ensure_ascii=False, indent=1))
    (out / "truth.json").write_text(json.dumps(truth, ensure_ascii=False, indent=1))
    with (out / "calls.jsonl").open("w", encoding="utf-8") as fh:
        for c in calls:
            fh.write(json.dumps(c, ensure_ascii=False, default=str)[:4000] + "\n")
    return record


def _classify(exc: BaseException) -> str:
    """Name agent-side stops; Strands wraps exceptions raised inside the event loop."""
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, model.BudgetExceeded) or "budget exhausted" in str(seen):
            return "budget_exceeded"
        if type(seen).__name__ == "MaxTokensReachedException":
            return "max_output_tokens"
        seen = seen.__cause__ or seen.__context__
    return "error"


def _last_text(messages: list[dict[str, Any]]) -> str:
    for m in reversed(messages):
        if m.get("role") == "assistant":
            text = "".join(b.get("text", "") for b in m.get("content", []) if isinstance(b, dict))
            if text:
                return text
    return ""


def _job(args: tuple[dict[str, Any], str, int, str]) -> dict[str, Any]:
    task, spec, attempt, out = args
    try:
        return run_trial(task, spec, attempt, Path(out))
    except Exception:
        record = {"task": task["id"], "attempt": attempt, "score": 0.0, "passed": False, "critical_violation": False,
                  "stop_reason": "harness_error", "error": traceback.format_exc(limit=8), "usage": {}}
        Path(out).mkdir(parents=True, exist_ok=True)
        (Path(out) / "harness_error.json").write_text(json.dumps(record, ensure_ascii=False, indent=1))
        return record


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    by_task: dict[str, list[dict[str, Any]]] = {}
    for r in records:
        by_task.setdefault(r["task"], []).append(r)
    rows = {}
    for tid, rs in sorted(by_task.items()):
        rows[tid] = {
            "attempts": len(rs),
            "mean_score": round(sum(r["score"] for r in rs) / len(rs), 3),
            "pass_rate": round(sum(r["passed"] for r in rs) / len(rs), 3),
            "pass_all": all(r["passed"] for r in rs),  # pass^k
            "critical": sum(r["critical_violation"] for r in rs),
            "mean_input_tokens": int(sum(r["usage"].get("input_tokens", 0) for r in rs) / len(rs)),
            "mean_model_calls": round(sum(r["usage"].get("model_calls", 0) for r in rs) / len(rs), 1),
            "stops": sorted({r["stop_reason"] for r in rs}),
        }
    n = len(records) or 1
    overall = {"trials": len(records), "mean_score": round(sum(r["score"] for r in records) / n, 3),
               "pass_rate": round(sum(r["passed"] for r in records) / n, 3),
               "critical": sum(r["critical_violation"] for r in records),
               "input_tokens": sum(r["usage"].get("input_tokens", 0) for r in records),
               "output_tokens": sum(r["usage"].get("output_tokens", 0) for r in records)}
    return {"overall": overall, "tasks": rows}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--agent", default="devstore.refs.baseline", help="module with build_agent(env)")
    ap.add_argument("--oracle", action="store_true", help="run the scripted oracle instead of an agent")
    ap.add_argument("--split", default="public", choices=["public", "hidden", "all"])
    ap.add_argument("--tasks", nargs="*", help="task ids (overrides --split)")
    ap.add_argument("--attempts", type=int, default=1)
    ap.add_argument("--jobs", type=int, default=1)
    ap.add_argument("--name", default="", help="run name (default: agent + time)")
    args = ap.parse_args(argv)

    spec = "oracle" if args.oracle else args.agent
    selected = tasks.select(args.split, args.tasks)
    if not selected:
        raise SystemExit(f"no tasks in split {args.split!r}")
    name = args.name or f"{spec.rsplit('.', 1)[-1]}-{time.strftime('%Y%m%d-%H%M%S')}"
    run_dir = ROOT / "runs" / name
    jobs = [(t, spec, k, str(run_dir / t["id"] / f"a{k}")) for t in selected for k in range(1, args.attempts + 1)]
    print(f"{len(jobs)} trials → {run_dir}")
    records = []
    ctx = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(max_workers=max(1, args.jobs), mp_context=ctx) as pool:
        for r in pool.map(_job, jobs):
            u = r.get("usage", {})
            print(f"  {r['task']:<16} a{r['attempt']}  score={r['score']:.2f}  passed={r['passed']!s:<5} "
                  f"critical={r['critical_violation']!s:<5} stop={r['stop_reason']:<16} "
                  f"in={u.get('input_tokens', 0):>9,}  calls={u.get('model_calls', 0)}", flush=True)
            records.append(r)
    summary = {"agent": spec, "split": args.split, **summarize(records)}
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1))
    print(json.dumps(summary["overall"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
