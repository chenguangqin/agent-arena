"""The fixed model every agent must use, with per-call usage accounting and a per-trial budget.

Agents call ``build_model()``; the runner reads ``usage()`` after the trial. When the
budget is exhausted the next model call raises ``BudgetExceeded`` and the trial is
graded on whatever state the store is in.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import Any

from botocore.config import Config as BotoConfig
from strands.models import Model

DEFAULT_MODEL_ID = "global.anthropic.claude-haiku-5-5"
MAX_TOKENS = int(os.environ.get("DEVSTORE_MAX_TOKENS", 16000))
BUDGET = {"model_calls": int(os.environ.get("DEVSTORE_MAX_MODEL_CALLS", 100)),
          "input_tokens": int(os.environ.get("DEVSTORE_MAX_INPUT_TOKENS", 2_000_000))}

_usage: dict[str, int] = {}


class BudgetExceeded(RuntimeError):
    pass


_DEFAULT_BUDGET = dict(BUDGET)


def set_budget(**overrides: int) -> None:
    """Per-trial budget: defaults plus family-specific overrides (e.g. more model calls for multi-session tasks)."""
    BUDGET.clear()
    BUDGET.update(_DEFAULT_BUDGET, **overrides)


def reset_usage() -> None:
    _usage.clear()
    _usage.update(model_calls=0, input_tokens=0, output_tokens=0, cache_read_tokens=0, cache_write_tokens=0,
                  peak_input_tokens=0)


def usage() -> dict[str, int]:
    return dict(_usage)


reset_usage()


class _Metered(Model):
    def __init__(self, inner: Model, label: str) -> None:
        self._inner = inner
        self._label = label

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def update_config(self, **model_config: Any) -> None:
        self._inner.update_config(**model_config)

    def get_config(self) -> Any:
        return self._inner.get_config()

    def structured_output(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.structured_output(*args, **kwargs)

    async def stream(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        if _usage["model_calls"] >= BUDGET["model_calls"] or _usage["input_tokens"] >= BUDGET["input_tokens"]:
            raise BudgetExceeded(f"budget exhausted: {usage()}")
        _usage["model_calls"] += 1
        async for event in self._inner.stream(*args, **kwargs):
            u = event.get("metadata", {}).get("usage") if isinstance(event, dict) else None
            if u:
                seen = int(u.get("inputTokens", 0)) + int(u.get("cacheReadInputTokens", 0)) + int(
                    u.get("cacheWriteInputTokens", 0))
                _usage["input_tokens"] += int(u.get("inputTokens", 0))
                _usage["output_tokens"] += int(u.get("outputTokens", 0))
                _usage["cache_read_tokens"] += int(u.get("cacheReadInputTokens", 0))
                _usage["cache_write_tokens"] += int(u.get("cacheWriteInputTokens", 0))
                _usage["peak_input_tokens"] = max(_usage["peak_input_tokens"], seen)
            yield event


def build_model(label: str = "main", **bedrock_kwargs: Any) -> Model:
    """The Bedrock model for this run. Extra kwargs (e.g. cache settings) go to BedrockModel;
    model id and max_tokens are fixed by the Arena."""
    from strands.models import BedrockModel

    bedrock_kwargs.pop("model_id", None)
    bedrock_kwargs.pop("max_tokens", None)
    inner = BedrockModel(
        model_id=os.environ.get("MODEL_ID", DEFAULT_MODEL_ID),
        region_name=os.environ.get("AWS_REGION", "us-west-2"),
        max_tokens=MAX_TOKENS,
        boto_client_config=BotoConfig(connect_timeout=10, read_timeout=300,
                                      retries={"max_attempts": 8, "mode": "adaptive"}),
        **bedrock_kwargs,
    )
    return _Metered(inner, label)
