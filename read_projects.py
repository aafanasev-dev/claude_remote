"""Read and validate the multi-board config used by ``run_projects.sh``.

The config is a JSON object with a ``projects`` array; each entry names a board
and optionally a working directory and a token limit:

    {"projects": [{"board": "my-project", "directory": "~/code/x", "limit": 60}]}

Run as a script it prints one ``board FS directory FS limit`` line per project
for the shell to read; imported, ``load_projects`` returns the parsed entries.

The field separator is US (0x1f) rather than a tab because bash's ``read``
collapses runs of whitespace separators, which would swallow an empty middle
field and shift ``limit`` into ``directory``.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path

ALLOWED_KEYS = {"board", "directory", "limit"}
FIELD_SEPARATOR = "\x1f"


class ConfigError(Exception):
    """A config the user needs to fix, described in the message."""


@dataclass
class Project:
    board: str
    directory: str | None = None
    limit: float | None = None


def _check_printable(where: str, field: str, value: str) -> None:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ConfigError(
            f"{where}: '{field}' must not contain tabs, newlines or control characters"
        )


def _parse_entry(entry: object, where: str, base_dir: Path) -> Project:
    if not isinstance(entry, dict):
        raise ConfigError(f"{where}: must be an object, got {type(entry).__name__}")

    unknown = sorted(set(entry) - ALLOWED_KEYS)
    if unknown:
        raise ConfigError(
            f"{where}: unknown key(s) {', '.join(unknown)}; "
            f"allowed keys are {', '.join(sorted(ALLOWED_KEYS))}"
        )

    board = entry.get("board")
    if not isinstance(board, str) or not board.strip():
        raise ConfigError(f"{where}: 'board' is required and must be a non-empty string")
    _check_printable(where, "board", board)

    directory = entry.get("directory")
    if directory is not None:
        if not isinstance(directory, str) or not directory.strip():
            raise ConfigError(f"{where}: 'directory' must be a non-empty string")
        _check_printable(where, "directory", directory)
        # Relative paths follow the config file, so a config stays portable.
        expanded = Path(directory).expanduser()
        if not expanded.is_absolute():
            expanded = base_dir / expanded
        directory = str(expanded.resolve())

    limit = entry.get("limit")
    if limit is not None:
        if isinstance(limit, bool) or not isinstance(limit, (int, float)):
            raise ConfigError(f"{where}: 'limit' must be a number between 0 and 100")
        if not 0 <= limit <= 100:
            raise ConfigError(f"{where}: 'limit' must be between 0 and 100, got {limit}")
        limit = float(limit)

    return Project(board=board.strip(), directory=directory, limit=limit)


def load_projects(config_path: str | Path) -> list[Project]:
    path = Path(config_path).expanduser()
    try:
        raw = path.read_text()
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}")

    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ConfigError(f"{path} is not valid JSON: {exc}")

    if not isinstance(data, dict):
        raise ConfigError(f"{path}: the config must be a JSON object")
    if "projects" not in data:
        raise ConfigError(f"{path}: no 'projects' key")
    if not isinstance(data["projects"], list):
        raise ConfigError(f"{path}: 'projects' must be an array")
    if not data["projects"]:
        raise ConfigError(f"{path}: 'projects' is empty - nothing to run")

    base_dir = path.resolve().parent
    return [
        _parse_entry(entry, f"projects[{i}]", base_dir)
        for i, entry in enumerate(data["projects"])
    ]


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: read_projects.py <config.json>", file=sys.stderr)
        return 2
    try:
        projects = load_projects(args[0])
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1
    for project in projects:
        limit = "" if project.limit is None else f"{project.limit:g}"
        print(FIELD_SEPARATOR.join([project.board, project.directory or "", limit]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
