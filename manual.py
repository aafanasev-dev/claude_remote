"""The text printed by ``--man``."""

MANUAL = """\
notion_claude.py - drive Claude Code from a Notion board
========================================================

1. Create a Notion integration
------------------------------
  a. Open https://www.notion.so/my-integrations and click "New integration".
  b. Give it a name (e.g. "Claude Code"), pick your workspace, type "Internal".
  c. Under Capabilities enable ALL of:
       - Read content
       - Update content
       - Insert content
       - Read comments
       - Insert comments
     (Comments are how plans, questions and answers travel; without those two
     capabilities the workflow cannot run.)
  d. Copy the "Internal Integration Secret" (starts with `ntn_` or `secret_`).

2. Create the board
-------------------
  a. In Notion create a new page, add a Database -> Board view.
  b. Name the database exactly what you will pass to -b, e.g. "my-project".
     One board per project: the script creates a folder with the same name and
     runs Claude Code inside it.
  c. Open the page's "..." menu -> Connections -> add your integration.
     If you skip this the script cannot see the board at all.

3. Configure the script
-----------------------
  Copy .env.example to .env and set:

      NOTION_API_KEY=ntn_xxxxxxxxxxxxxxxxxxxxxxxxxxx

  Optional settings (defaults shown):

      NOTION_VERSION=2025-09-03
      NOTION_STATUS_PROPERTY=Status
      NOTION_PROMPT_PROPERTY=Prompt
      WORKSPACE_ROOT=.
      CLAUDE_MODEL=                        # empty = your Claude Code default
      CLAUDE_PERMISSION_MODE_IMPLEMENT=bypassPermissions
      CLAUDE_TIMEOUT_SECONDS=3600
      #CLAUDE_CREDENTIALS_PATH=            # only if your Claude Code
                                           # credentials are not in
                                           # ~/.claude/.credentials.json

  .env is read from the directory holding notion_claude.py, not from wherever
  you run the command.

4. First run
------------
      python notion_claude.py -b "my-project"

  The script checks that the board has a Status property with these columns:

      todo, in planing, need to clarify, clarified, plan ready,
      to implement, in implementation, done

  Missing ones are listed and created after you confirm. It also adds a text
  property named "Prompt" if it is not there yet.

  Claude Code runs in a folder named after the board, created under
  WORKSPACE_ROOT. Pass -d to work somewhere else - an existing checkout, for
  instance - and the board name is then only a name.

5. Day-to-day workflow
----------------------
  * You: create a card, write the task in its "Prompt" property, drop it in
    "todo".
  * Script: moves it to "in planing" and runs Claude Code in plan mode.
      - plan ready  -> posts a comment starting with #plan and moves the card
                       to "plan ready".
      - questions   -> posts a comment starting with #clarify and moves the
                       card to "need to clarify".
  * You (need to clarify): reply INSIDE the #clarify comment thread with your
    answers, then move the card to "clarified".
  * You (plan ready): read the plan. Happy -> move to "to implement".
    Needs changes -> add a new comment starting with #change describing them
    and move the card to "clarified".
  * Script: re-plans "clarified" cards using the same Claude Code session, so
    it remembers the earlier discussion.
  * Script: for "to implement" cards it takes the latest #plan comment, moves
    the card to "in implementation", applies the plan, then moves it to "done"
    with a #done summary comment.

6. Token limits
---------------
  Before taking a card the script reads your 5-hour and weekly usage windows
  and stops when any of them is at or above the -l threshold (default 70%).
  If it runs out mid-task it remembers the card and finishes it first on the
  next start. Usage is read from the same place the /usage command uses; if
  that is unavailable the script keeps going and stops on the first
  rate-limit error instead.

7. Command line
---------------
      -b, --board       Notion board (database) name. Required.
      -d, --directory   Working directory for this board's tasks. Defaults to a
                        folder named after the board, inside WORKSPACE_ROOT.
                        A relative path is taken from where you run the command,
                        and it is created if it does not exist.
      -l, --limit       Stop when a usage window reaches this percent.
                        Default 70.
          --man         Show this text.
          --once        Process a single card and exit.

  Point a board at an existing checkout like this:

      python notion_claude.py -b "my-project" -d ~/code/my-project

8. Several boards at once
-------------------------
  run_projects.sh takes a JSON config and runs each board in turn, creating the
  venv and installing requirements the first time:

      ./run_projects.sh projects.json

  See projects.example.json for the format. Each entry needs a "board" and may
  set "directory" and "limit"; a relative directory is resolved against the
  config file's own location. A board that stops at its limit does not stop the
  ones after it, while Ctrl-C ends the whole run.
"""
