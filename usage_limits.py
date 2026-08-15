"""Read the subscription's rolling token windows (5-hour / weekly).

Source of truth is the same endpoint Claude Code's own ``/usage`` command hits:
``GET https://api.anthropic.com/api/oauth/usage`` authorised with the OAuth token
stored in ``~/.claude/.credentials.json``. It returns one object per window
(``five_hour``, ``seven_day``, ``seven_day_opus``, ...), each carrying
``utilization`` and ``resets_at``.

The endpoint is undocumented, so every failure here is non-fatal: the runner
falls back to reacting to rate-limit errors coming out of ``claude -p``.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

import requests

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
DEFAULT_CREDENTIALS_PATH = Path.home() / ".claude" / ".credentials.json"


def credentials_path() -> Path:
    """Resolved at call time so a CLAUDE_CREDENTIALS_PATH in .env is honoured.

    ``load_dotenv()`` runs after this module is imported, so reading the
    environment at import time would miss it.
    """
    override = os.environ.get("CLAUDE_CREDENTIALS_PATH", "").strip()
    return Path(override).expanduser() if override else DEFAULT_CREDENTIALS_PATH


# Windows we always treat as real limits, whatever else the payload contains.
KNOWN_WINDOW_PREFIXES = ("five_hour", "seven_day")


@dataclass
class Window:
    name: str
    utilization: float  # percent, 0-100
    resets_at: str = ""

    @property
    def enforced(self) -> bool:
        """A rolling limit window, as opposed to some other counter.

        The payload carries entries beyond the rate-limit windows; a real window
        always says when it resets, so an entry without a reset time is only
        reported, never used to stop work.
        """
        return bool(self.resets_at) or self.name.startswith(KNOWN_WINDOW_PREFIXES)


class UsageUnavailable(Exception):
    pass


def _read_token() -> str:
    path = credentials_path()
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        raise UsageUnavailable(f"{path} not found")
    except (OSError, ValueError) as exc:
        raise UsageUnavailable(f"cannot read {path}: {exc}")

    token = (data.get("claudeAiOauth") or {}).get("accessToken")
    if not token:
        raise UsageUnavailable(
            "no OAuth token in credentials (API-key auth has no 5h/weekly windows)"
        )
    return token


def _normalize(value: object) -> float | None:
    """Accept either 0-100 percentages or 0-1 fractions."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    pct = float(value)
    if 0.0 < pct <= 1.0:
        pct *= 100.0
    return pct


def parse_windows(data: dict) -> list[Window]:
    """Pull every ``{utilization, resets_at}`` object out of the usage payload."""
    windows: list[Window] = []
    for name, value in (data or {}).items():
        if not isinstance(value, dict):
            continue
        pct = _normalize(value.get("utilization"))
        if pct is None:
            continue
        windows.append(Window(name, pct, str(value.get("resets_at") or "")))
    return sorted(windows, key=lambda w: w.name)


def read_windows(timeout: int = 15) -> list[Window]:
    token = _read_token()
    try:
        resp = requests.get(
            USAGE_URL,
            headers={
                "Authorization": f"Bearer {token}",
                "anthropic-beta": "oauth-2025-04-20",
                "Content-Type": "application/json",
            },
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise UsageUnavailable(f"cannot reach the usage endpoint: {exc}")

    if resp.status_code == 401:
        raise UsageUnavailable(
            "OAuth token rejected (401) - run `claude` once interactively to refresh it"
        )
    if resp.status_code >= 400:
        raise UsageUnavailable(f"usage endpoint returned {resp.status_code}")

    try:
        data = resp.json()
    except ValueError:
        raise UsageUnavailable("usage endpoint returned non-JSON")

    windows = parse_windows(data)
    if not windows:
        raise UsageUnavailable(f"no usage windows in response: {str(data)[:200]}")
    return windows


def blocking_window(windows: list[Window], limit_pct: float) -> Window | None:
    """The most-used window at or above ``limit_pct``, if any."""
    over = [w for w in windows if w.enforced and w.utilization >= limit_pct]
    if not over:
        return None
    return max(over, key=lambda w: w.utilization)


class UsageChecker:
    """Stateful wrapper that warns once and then stays quiet if unavailable."""

    def __init__(self, limit_pct: float, log=print):
        self.limit_pct = float(limit_pct)
        self.log = log
        self.available = True

    def check(self) -> Window | None:
        """Return the window that blocks further work, or ``None`` to continue."""
        if not self.available:
            return None
        try:
            windows = read_windows()
        except UsageUnavailable as exc:
            self.available = False
            self.log(
                f"! token usage unavailable ({exc}); "
                "continuing and will stop on the first rate-limit error"
            )
            return None
        summary = ", ".join(
            f"{w.name} {w.utilization:.0f}%" for w in windows if w.enforced
        )
        self.log(f"  usage: {summary} (limit {self.limit_pct:.0f}%)")
        return blocking_window(windows, self.limit_pct)
