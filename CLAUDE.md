# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A Notion board is a work queue for Claude Code. `notion_claude.py` picks a card up, runs `claude -p`
headlessly to plan it, posts the plan back as a Notion comment, takes the user's answers from
comments, and — once the user approves — runs Claude Code again to implement it. `run_projects.sh`
does that for several boards in turn.

## Commands

```bash
# setup (run_projects.sh does this itself on first use)
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/pip install pytest pyflakes          # dev-only, not in requirements.txt

.venv/bin/python -m pytest tests/ -q                          # all tests (~0.15s, no network)
.venv/bin/python -m pytest tests/test_workflow.py -q          # one file
.venv/bin/python -m pytest tests/test_workflow.py::test_the_full_loop_drains_the_board -q
.venv/bin/python -m pyflakes *.py tests/*.py                  # lint
bash -n run_projects.sh                                       # shellcheck is not installed here

.venv/bin/python notion_claude.py --man                       # setup + workflow guide
.venv/bin/python notion_claude.py -b BOARD [-d DIR] [-l 70] [--once]
./run_projects.sh projects.json                               # every board in a config
```

`.env` (from `.env.example`) must sit next to `notion_claude.py` — python-dotenv resolves it relative
to the module, not the cwd, and `run_projects.sh` `cd`s to the script directory for that reason.

## Architecture

### The card lifecycle is the program

Everything else serves this state machine, spread across `notion_claude.py`'s phase handlers:

| Column | Handler | Outcome |
|---|---|---|
| `todo` | `plan_card` | `plan ready` + `#plan` comment, or `need to clarify` + `#clarify` |
| `clarified` | `replan_card` | same two, resuming the card's Claude session with the user's input |
| `to implement` | `implement_card` | `done` + `#done`, taking the plan from the newest `#plan` comment |

`run()` drains columns strictly in the order `to implement` → `clarified` → `todo`, one card at a
time. `recover()` runs first and finishes work aborted by a previous shutdown — both the `in_flight`
record in the state file and cards stranded in `in planing` / `in implementation` by a hard kill.

**Column names are spelled exactly as in `idea.txt`, typo included: `in planing`.** They are the
literal Notion option names; "fixing" the spelling breaks every existing board.

### Comments are the user-facing protocol

`#plan`, `#clarify`, `#change`, `#done`. Notion threads them by `discussion_id`, and that is what
makes clarification work: the user's answers are the comments *inside* the `#clarify` thread.
`collect_user_input` gathers those plus any top-level `#change` comment, skipping anything the bot
itself wrote and anything already in `consumed_comments`. Every failure path (empty prompt, missing
plan, Claude error, failed implementation) posts a `#clarify` comment and moves the card to
`need to clarify`, so nothing is ever left stuck in a working column.

### Control flow comes from structured output, never prose

`claude_runner.py` passes `--json-schema` and branches on `payload["status"]` — `plan_ready` /
`needs_clarification`, `completed` / `failed`. Planning runs `--permission-mode plan` (read-only);
implementation runs `bypassPermissions` (from `.env`) so it can edit files and run tests unattended.

Session rules, which are easy to get wrong:
- `plan_card` always generates a **fresh** session id — `--session-id` fails if the session exists.
- `replan_card` / `implement_card` use `--resume`, and fall back to a fresh session (with the
  original prompt re-attached) when `resume_failed()` sees the stored session is gone.
- `state.py` keeps `sessions` keyed by page id **outliving** the `in_flight` record: a card can sit
  in `need to clarify` for days and still needs its session to resume.

### Token limits are enforced twice

Proactively in `usage_limits.py` — `GET /api/oauth/usage` with the OAuth token from
`~/.claude/.credentials.json`, the same source as Claude Code's `/usage`. It is undocumented, so
every failure degrades to a warning and reactive-only mode. The live payload contains entries that
are *not* rate-limit windows (e.g. `nimbus_quill`), so only windows with a `resets_at` or a known
`five_hour`/`seven_day` prefix can block work.

Reactively in `claude_runner.py` — `ClaudeResult.is_rate_limited` inspects `api_error_status` and the
result text. Either way the state is saved and the process exits 2.

### Exit codes are a contract

`0` drained, `1` config error, `2` stopped (limit or signal), and `run_projects.sh` depends on them:
a project that exits 2 does **not** stop later projects (limits are per project), while Ctrl-C does —
the trap flag is what distinguishes a limit stop from a signal, since both exit 2.

## External API pitfalls (already paid for)

- **Notion status options**: `PATCH /v1/data_sources/{id}` deletes any option omitted from the array.
  Existing options must be re-sent with their ids and merged with the new ones.
- **Data sources**: API version `2025-09-03`+ queries `/v1/data_sources/{id}/query`, and `/v1/search`
  filters on `data_source`, not `database`. `notion_api.py` falls back to the legacy endpoints.
- **Rich text**: 2000 chars per item, 100 items per array. `text_to_rich_text` chunks; long plans are
  truncated in the comment and written to `<workdir>/.claude_notion/plans/<page_id>.md`.
- **`read_projects.py` → `run_projects.sh` uses `\x1f`, not a tab.** Tab is whitespace, so bash's
  `read` collapses runs of it and an omitted `directory` would shift `limit` into it.
- `CLAUDE_CREDENTIALS_PATH` and anything else from `.env` must be read *at call time* —
  `load_dotenv()` runs inside `Config.__init__`, after modules are imported.

## Tests

No network, no Notion account, no tokens. `tests/test_workflow.py` drives the whole card lifecycle
against an in-memory `FakeNotion` with `claude_runner.run_plan`/`run_implement` monkeypatched, and
its fixture sets `usage.available = False` so the live usage endpoint is never called. Pure logic
(comment parsing, chunking, path and config validation) lives in `tests/test_units.py` and
`tests/test_config.py`. A test asserts `.env.example` documents exactly the variables the code reads.
