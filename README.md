# notion_claude

Drive Claude Code from a Notion board. You write a task on a card and drop it in
`todo`; the script plans it with Claude Code, posts the plan back as a comment,
takes your feedback from comments, and — once you approve — implements it.

## Install

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env      # then put your Notion integration secret in it
```

The integration needs read/update/insert content **and** read/insert comments —
plans, questions and answers all travel as comments — and the board has to be
shared with it (••• → Connections). `--man` walks through the whole setup.

Claude Code must be installed and logged in (`claude` on your PATH).

## Use

```bash
.venv/bin/python notion_claude.py --man          # full setup + workflow guide
.venv/bin/python notion_claude.py -b my-project  # drain the board
.venv/bin/python notion_claude.py -b my-project -l 50   # stop at 50% of any window
.venv/bin/python notion_claude.py -b my-project -d ~/code/my-project   # existing checkout
```

The board needs a `Status` property with these columns and a `Prompt` text
property — the script offers to create anything missing on first run:

```
todo → in planing → plan ready → to implement → in implementation → done
              ↘ need to clarify → clarified ↗
```

Work is taken from `to implement`, then `clarified`, then `todo`, one card at a
time. Before each card the script reads your 5-hour and weekly usage windows and
stops when either is at or above `--limit` (default 70%). A card interrupted by a
limit or by Ctrl-C is recorded in `<board folder>/.claude_notion/state.json` and
finished first on the next run.

By default each board gets its own folder (named after the board, under
`WORKSPACE_ROOT`) that Claude Code uses as its working directory. Pass `-d` to
use a specific directory instead — an existing checkout, say; a relative path is
taken from where you run the command, and it is created if missing. State is kept
per board (`.claude_notion/state-<board>.json`), so several boards can share one
directory.

## Several boards

`run_projects.sh` runs a list of boards one after another, creating the venv and
installing requirements on first use:

```bash
./run_projects.sh projects.json
```

The config (see `projects.example.json`) is a `projects` array; `directory` and
`limit` are optional, and a relative `directory` is resolved against the config
file's own location:

```json
{
  "projects": [
    { "board": "my-project",   "directory": "~/code/my-project", "limit": 60 },
    { "board": "side-project", "limit": 80 }
  ]
}
```

A board that stops at its own limit does not stop the ones after it — each has
its own threshold and re-checks usage for itself. Ctrl-C stops the whole run
after the current board saves its state. The script ends with a per-board summary
and exits 0 (all drained), 2 (some stopped at a limit), 1 (something failed) or
130 (interrupted).

## Layout

| File | Role |
|---|---|
| `notion_claude.py` | CLI, startup checks, main loop, phase handlers |
| `notion_api.py` | Notion REST client (search, schema, query, pages, comments) |
| `claude_runner.py` | `claude -p` invocations and structured-output parsing |
| `usage_limits.py` | 5-hour / weekly window lookup |
| `state.py` | in-flight card, Claude sessions, consumed comments |
| `manual.py` | the `--man` text |
| `run_projects.sh` | venv bootstrap + runs every board in a config, one by one |
| `read_projects.py` | parses and validates that config |

## Tests

```bash
.venv/bin/python -m pytest tests/ -q
```

`tests/test_units.py` covers the pure logic; `tests/test_workflow.py` runs the
whole card lifecycle against an in-memory Notion.
