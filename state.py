"""Per-board persistent state: in-flight card, Claude sessions, consumed comments.

Lives in ``<workdir>/.claude_notion/state-<board>.json`` and is written atomically
so a kill mid-write cannot corrupt it. The file is per board because ``--directory``
lets several boards share one working directory.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

STATE_DIRNAME = ".claude_notion"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class State:
    def __init__(self, workdir: Path, slug: str):
        """``slug`` identifies the board; it must already be filesystem-safe."""
        self.dir = Path(workdir) / STATE_DIRNAME
        self.path = self.dir / f"state-{slug}.json"
        self.data: dict = {"in_flight": None, "sessions": {}, "consumed_comments": {}}
        self.load()

    # ------------------------------------------------------------------ io

    def load(self) -> None:
        try:
            loaded = json.loads(self.path.read_text())
        except (FileNotFoundError, ValueError):
            return
        if isinstance(loaded, dict):
            self.data.update(loaded)
        self.data.setdefault("sessions", {})
        self.data.setdefault("consumed_comments", {})

    def save(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.dir, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(self.data, fh, indent=2)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    # -------------------------------------------------------------- in-flight

    @property
    def in_flight(self) -> dict | None:
        value = self.data.get("in_flight")
        return value if isinstance(value, dict) else None

    def start(self, page_id: str, phase: str, title: str = "") -> None:
        self.data["in_flight"] = {
            "page_id": page_id,
            "phase": phase,
            "title": title,
            "started_at": _now(),
        }
        self.save()

    def finish(self) -> None:
        self.data["in_flight"] = None
        self.save()

    # --------------------------------------------------------------- sessions

    def session_for(self, page_id: str) -> str | None:
        return self.data["sessions"].get(page_id)

    def set_session(self, page_id: str, session_id: str) -> None:
        self.data["sessions"][page_id] = session_id
        self.save()

    # -------------------------------------------------------------- comments

    def consumed(self, page_id: str) -> set[str]:
        return set(self.data["consumed_comments"].get(page_id, []))

    def consume(self, page_id: str, comment_ids: list[str]) -> None:
        if not comment_ids:
            return
        seen = self.data["consumed_comments"].setdefault(page_id, [])
        for cid in comment_ids:
            if cid not in seen:
                seen.append(cid)
        self.save()

    # ------------------------------------------------------------ plan files

    def plan_path(self, page_id: str) -> Path:
        plans = self.dir / "plans"
        plans.mkdir(parents=True, exist_ok=True)
        return plans / f"{page_id}.md"
