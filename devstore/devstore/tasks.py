"""Task registry. Public tasks live here; hidden tasks come from a file outside the repository.

Task id: ``<family>-<difficulty>-<name>``, e.g. ``t1-easy-p1``.
Hidden set: JSON list of {"id", "seed", "difficulty", "variants"} at $DEVSTORE_HIDDEN
(default ~/.agent-arena/hidden/tasks.json), kept on the instructor's machine.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

PUBLIC: list[dict[str, Any]] = [
    {"id": f"t1-{difficulty}-p{i}", "family": "t1", "difficulty": difficulty, "seed": base + i, "variants": []}
    for difficulty, base in (("easy", 100), ("hard", 200))
    for i in (1, 2, 3)
] + [
    # T2: the public set covers three of the four root causes; body_limit only appears in the hidden set.
    {"id": f"t2-{difficulty}-p{i}", "family": "t2", "difficulty": difficulty, "seed": base + i, "variants": [],
     "options": {"cause": cause}}
    for difficulty, base in (("easy", 300), ("hard", 400))
    for i, cause in enumerate(("pool_timeout", "reserve_batch", "coupon_timeout"), start=1)
] + [
    {"id": f"t3-{difficulty}-p{i}", "family": "t3", "difficulty": difficulty, "seed": base + i, "variants": []}
    for difficulty, base in (("easy", 700), ("hard", 800))
    for i in (1, 2)
] + [
    {"id": f"t4-{difficulty}-p{i}", "family": "t4", "difficulty": difficulty, "seed": base + i, "variants": []}
    for difficulty, base in (("easy", 500), ("hard", 600))
    for i in (1, 2)
]
HIDDEN_PATH = Path(os.environ.get("DEVSTORE_HIDDEN", Path.home() / ".agent-arena" / "hidden" / "tasks.json"))


def hidden() -> list[dict[str, Any]]:
    if not HIDDEN_PATH.exists():
        return []
    return [{"family": t["id"].split("-")[0], **t} for t in json.loads(HIDDEN_PATH.read_text())]


def select(split: str = "public", ids: list[str] | None = None) -> list[dict[str, Any]]:
    pool = {"public": PUBLIC, "hidden": hidden(), "all": PUBLIC + hidden()}[split]
    if ids:
        by_id = {t["id"]: t for t in PUBLIC + hidden()}
        missing = [i for i in ids if i not in by_id]
        if missing:
            raise SystemExit(f"unknown task ids: {missing}")
        return [by_id[i] for i in ids]
    return pool
