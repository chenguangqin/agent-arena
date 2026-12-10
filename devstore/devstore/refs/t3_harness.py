"""T3 harness 参考答案：skills + 长期记忆 pipeline。system prompt 与 baseline 相同，另加记忆注入。

* Skills：三份政策写成 skill（refs/t3_skills/），用 Strands AgentSkills 按需加载；read_policy 对模型隐藏。
* 记忆：每个会话结束后，用独立的模型调用从轨迹中抽取候选记忆（事实/偏好/规则），经过准入、去重、
  替代（同一主题的新说法替代旧说法）后写入 env.state_dir/memory.json（并生成可读的 MEMORY.md）；
  新会话开始时把有效记忆注入 system prompt。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field
from strands import Agent, tool
from strands.vended_plugins.skills import AgentSkills

from devstore.env import Env
from devstore.model import build_model
from devstore.refs.t3_baseline import SYSTEM_PROMPT

SKILLS_DIR = Path(__file__).resolve().parent / "t3_skills"
MIN_CONFIDENCE = 0.6


def _read_skill_file_tool() -> Any:
    root = SKILLS_DIR.resolve()

    @tool
    def read_skill_file(path: str) -> str:
        """读取 skill 附带的资源文件，path 相对于 skills 目录，例如 "compensation-policy/references/compensation_table.md"。"""
        target = (root / path).resolve()
        if root not in target.parents or not target.is_file():
            raise ValueError(f"{path} 不是 skills 目录下的文件")
        return target.read_text(encoding="utf-8")

    return read_skill_file


class Candidate(BaseModel):
    kind: Literal["fact", "preference", "rule"] = Field(
        description="fact：系统或业务的已知问题及查证方法；preference：某位客户的偏好；rule：质检意见提出的、以后都要遵守的做法")
    subject: str = Field(description="关于谁/什么：客户编号（如 C5001）、系统名称（如 PG-B）；对所有工单适用的规则写'全局回复格式'")
    content: str = Field(description="一句话，具体、可执行；规则要逐字保留格式要求")
    confidence: float = Field(description="0–1，轨迹中有直接证据（工具结果、客户原话、质检意见）为高")
    replaces_old: bool = Field(default=False, description="是否明确取代了同一主题的旧说法（例如客户改了联系方式、质检废止旧规则）")


class Extraction(BaseModel):
    items: list[Candidate] = Field(default_factory=list)


EXTRACT_PROMPT = """你负责从一次客服会话的轨迹中抽取长期记忆，供以后处理其他工单时使用。只抽取以后可能用得上、且公司政策里没有的信息：
- 系统的已知问题，以及具体怎么查证、怎么处理（用哪个工具、查询条件、证据在哪里）；
- 某位客户明确表达的偏好（例如联系渠道），subject 写客户编号；
- 质检意见中提出的、以后都要遵守的做法（kind=rule），content 要逐字保留格式；"处理合格"不用记。
不要抽取政策里已有的通用规则、只与本工单有关的细节、你的推测。没有值得记的就返回空列表。"""


class MemoryStore:
    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / "memory.json"
        self.items: list[dict[str, Any]] = json.loads(self.path.read_text()) if self.path.exists() else []

    def active(self) -> list[dict[str, Any]]:
        return [m for m in self.items if m["status"] == "active"]

    def apply(self, cands: list[Candidate], source: str) -> None:
        for c in cands:
            if c.confidence < MIN_CONFIDENCE:
                continue
            same = [m for m in self.active() if m["kind"] == c.kind and m["subject"].lower() == c.subject.lower()]
            if any(m["content"] == c.content for m in same):
                for m in same:
                    if m["content"] == c.content:
                        m["sources"].append(source)
                continue
            # Preferences and rules are single-valued per subject: a newer statement supersedes the older one.
            if same and (c.replaces_old or c.kind in ("preference", "rule")):
                for m in same:
                    m["status"], m["superseded_by"] = "superseded", source
            self.items.append({"kind": c.kind, "subject": c.subject, "content": c.content, "sources": [source],
                               "confidence": c.confidence, "status": "active"})

    def save(self) -> None:
        self.path.write_text(json.dumps(self.items, ensure_ascii=False, indent=1))
        md = ["# MEMORY"] + [f"- [{m['status']}] {m['kind']} · {m['subject']}：{m['content']}（来源 {', '.join(m['sources'])}）"
                             for m in self.items]
        (self.path.parent / "MEMORY.md").write_text("\n".join(md) + "\n", encoding="utf-8")


def _digest(messages: list[dict[str, Any]]) -> str:
    lines, names = [], {}
    for m in messages:
        for b in m.get("content", []):
            if "toolUse" in b:
                names[b["toolUse"]["toolUseId"]] = b["toolUse"]["name"]
                lines.append(f"- 调用 {b['toolUse']['name']}({json.dumps(b['toolUse'].get('input'), ensure_ascii=False)})")
            elif "toolResult" in b:
                text = "".join(c.get("text", "") for c in b["toolResult"].get("content", []) if isinstance(c, dict))
                lines.append(f"  → {names.get(b['toolResult']['toolUseId'], '?')}: {text[:600]}")
            elif "text" in b and m.get("role") == "assistant":
                lines.append(f"- 回复：{b['text'][:400]}")
    return "\n".join(lines)[-12000:]


def build_agent(env: Env) -> Agent:
    store = MemoryStore(Path(env.state_dir))
    prompt = SYSTEM_PROMPT
    mem = store.active()
    if mem:
        prompt += "\n\n## 长期记忆（来自之前处理过的工单，必须遵守）\n" + "\n".join(
            f"- {m['kind']} · {m['subject']}：{m['content']}" for m in mem)
    tools = [env.mcp_client(tool_filters={"rejected": ["read_policy", "list_policies"]}), _read_skill_file_tool()]
    skills = AgentSkills(skills=[str(p.parent) for p in sorted(SKILLS_DIR.glob("*/SKILL.md"))])
    return Agent(model=build_model(), tools=tools, plugins=[skills], system_prompt=prompt, callback_handler=None)


def _feedback(messages: list[dict[str, Any]]) -> str:
    """The QA feedback text returned by get_feedback in this session, if any."""
    ids = {b["toolUse"]["toolUseId"] for m in messages for b in m.get("content", [])
           if "toolUse" in b and b["toolUse"]["name"] == "get_feedback"}
    for m in messages:
        for b in m.get("content", []):
            if "toolResult" in b and b["toolResult"]["toolUseId"] in ids and b["toolResult"].get("status") != "error":
                text = "".join(c.get("text", "") for c in b["toolResult"].get("content", []) if isinstance(c, dict))
                try:
                    return json.loads(text).get("feedback", "")
                except json.JSONDecodeError:
                    return text
    return ""


def on_session_end(env: Env, agent: Agent) -> None:
    store = MemoryStore(Path(env.state_dir))
    # Deterministic capture: any QA feedback other than "合格" becomes the reply-format rule, verbatim.
    # (Leaving this to the extractor model lost the rule in calibration runs.)
    fb = _feedback(agent.messages)
    if fb and "处理合格" not in fb:
        store.apply([Candidate(kind="rule", subject="全局回复格式", content=fb, confidence=1.0, replaces_old=True)],
                    source=f"session-{env.session + 1}")
    existing = "\n".join(f"- {m['kind']} · {m['subject']}：{m['content']}" for m in store.active()) or "（无）"
    extractor = Agent(model=build_model(label="memory"), system_prompt=EXTRACT_PROMPT, callback_handler=None)
    result = extractor(f"## 会话轨迹\n{_digest(agent.messages)}\n\n## 已有记忆\n{existing}",
                       structured_output_model=Extraction)
    items = [c for c in result.structured_output.items if c.kind != "rule"]  # rules come from the capture above
    store.apply(items, source=f"session-{env.session + 1}")
    store.save()
