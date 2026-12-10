"""What an agent sees of the task environment: the raw API over MCP, and the instruction.

The same object is handed to agents locally and in the Arena, so agent code never
depends on where the store runs.
"""

from __future__ import annotations

import json
import uuid
from typing import Any


class Env:
    def __init__(self, url: str, headers: dict[str, str], instruction: str, state_dir: Any = None) -> None:
        self.url = url
        self.headers = headers
        self.instruction = instruction
        # A per-trial writable directory that survives across sessions of the same trial (T3: memory).
        # It starts empty for every trial, so nothing leaks between trials.
        self.state_dir = state_dir
        self.session = 0
        self._client: Any = None

    def mcp_client(self, **kwargs: Any) -> Any:
        """A Strands MCPClient for the raw API; put it straight into Agent(tools=[...]).

        kwargs go to MCPClient, e.g. tool_filters={"rejected": ["refund_v1"]}.
        """
        from strands.tools.mcp import MCPClient

        return MCPClient(url=self.url, headers=dict(self.headers), **kwargs)

    def call(self, name: str, **arguments: Any) -> Any:
        """Call one raw API endpoint from Python code. Raises RuntimeError with the API's error text."""
        if self._client is None:
            from strands.tools.mcp import MCPClient

            self._client = MCPClient(url=self.url, headers=dict(self.headers))
            self._client.start()
        result = self._client.call_tool_sync(f"env-{uuid.uuid4().hex[:8]}", name, arguments)
        text = "\n".join(block.get("text", "") for block in result.get("content", []))
        if result.get("status") == "error":
            raise RuntimeError(text)
        structured = result.get("structuredContent")
        if isinstance(structured, dict) and set(structured) == {"result"}:
            return structured["result"]
        if structured is not None:
            return structured
        return json.loads(text)

    def close(self) -> None:
        if self._client is not None:
            self._client.stop(None, None, None)
            self._client = None

