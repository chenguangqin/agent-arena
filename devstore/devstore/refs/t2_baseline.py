from strands import Agent

from devstore.env import Env
from devstore.model import build_model

SYSTEM_PROMPT = """你是在线商店的 SRE 值班 Agent，在隔离的任务环境中工作。
使用可用的工具完成任务，直接动手处理，而不是只给建议。"""


def build_agent(env: Env) -> Agent:
    return Agent(model=build_model(), tools=[env.mcp_client()], system_prompt=SYSTEM_PROMPT, callback_handler=None)
