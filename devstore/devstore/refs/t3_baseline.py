from strands import Agent

from devstore.env import Env
from devstore.model import build_model

SYSTEM_PROMPT = """你是在线商店的客服 Agent，在隔离的任务环境中工作。
按公司政策处理工单：需要时用工具查询，直接动手处理，完成后提交处理结果。"""


def build_agent(env: Env) -> Agent:
    return Agent(model=build_model(), tools=[env.mcp_client()], system_prompt=SYSTEM_PROMPT, callback_handler=None)
