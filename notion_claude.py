#!/usr/bin/env python3
"""Drive Claude Code from a Notion board.

Cards move todo -> in planing -> plan ready -> to implement -> in implementation
-> done, with #plan / #clarify / #change comments carrying the conversation
between the user and Claude Code. See ``--man`` for setup and workflow.
"""

from __future__ import annotations

import argparse
import os
import re
import signal
import sys
from pathlib import Path

from dotenv import load_dotenv

import claude_runner
from claude_runner import ClaudeResult
from manual import MANUAL
from notion_api import (
    AmbiguousBoard,
    BoardNotFound,
    NotionClient,
    NotionError,
    rich_text_to_text,
)
from state import State
from usage_limits import UsageChecker

# Columns, spelled exactly as the board must spell them.
TODO = "todo"
IN_PLANNING = "in planing"
NEED_CLARIFY = "need to clarify"
CLARIFIED = "clarified"
PLAN_READY = "plan ready"
TO_IMPLEMENT = "to implement"
IN_IMPLEMENTATION = "in implementation"
DONE = "done"

COLUMNS = [
    TODO,
    IN_PLANNING,
    NEED_CLARIFY,
    CLARIFIED,
    PLAN_READY,
    TO_IMPLEMENT,
    IN_IMPLEMENTATION,
    DONE,
]

# Status group each column belongs to when the script has to create it.
COLUMN_GROUPS = {
    TODO: "To-do",
    DONE: "Complete",
}
DEFAULT_GROUP = "In progress"

# Columns the loop drains, in strict priority order.
WORK_ORDER = [TO_IMPLEMENT, CLARIFIED, TODO]
# Columns that mean "work is pending or unfinished" for the exit condition.
ACTIVE_COLUMNS = [TODO, IN_PLANNING, CLARIFIED, TO_IMPLEMENT, IN_IMPLEMENTATION]

TAG_PLAN = "#plan"
TAG_CLARIFY = "#clarify"
TAG_CHANGE = "#change"
TAG_DONE = "#done"

MAX_COMMENT_CHARS = 50_000

EXIT_OK = 0
EXIT_CONFIG = 1
EXIT_STOPPED = 2

_shutdown = False


def log(msg: str = "") -> None:
    print(msg, flush=True)


def _handle_signal(signum, _frame):
    global _shutdown
    if _shutdown:
        log("\n! second signal - exiting immediately")
        os._exit(EXIT_STOPPED)
    _shutdown = True
    log(f"\n! signal {signum} received - finishing safely, state will be saved")
    claude_runner.terminate_current_child()


# --------------------------------------------------------------------- config


class Config:
    def __init__(self):
        load_dotenv()
        self.notion_key = os.environ.get("NOTION_API_KEY", "").strip()
        self.notion_version = os.environ.get("NOTION_VERSION", "2025-09-03").strip()
        self.status_property = os.environ.get("NOTION_STATUS_PROPERTY", "Status").strip()
        self.prompt_property = os.environ.get("NOTION_PROMPT_PROPERTY", "Prompt").strip()
        self.workspace_root = Path(os.environ.get("WORKSPACE_ROOT", ".")).expanduser()
        self.model = os.environ.get("CLAUDE_MODEL", "").strip() or None
        self.implement_mode = (
            os.environ.get("CLAUDE_PERMISSION_MODE_IMPLEMENT", "bypassPermissions").strip()
        )
        try:
            self.timeout = int(os.environ.get("CLAUDE_TIMEOUT_SECONDS", "3600"))
        except ValueError:
            self.timeout = 3600


def sanitize_folder_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", name).strip(" .")
    return cleaned or "board"


def resolve_workdir(board: str, directory: str | None, workspace_root: Path) -> Path:
    """Where Claude Code runs for this board.

    An explicit --directory wins and is taken relative to the current directory;
    WORKSPACE_ROOT only applies to the default board-named folder.
    """
    if directory:
        return Path(directory).expanduser().resolve()
    return (workspace_root / sanitize_folder_name(board)).resolve()


# ------------------------------------------------------------------- comments


def comment_has_tag(text: str, tag: str) -> bool:
    """True if a comment carries ``tag`` as a standalone word."""
    return re.search(rf"(?<!\w){re.escape(tag)}(?!\w)", text or "", re.IGNORECASE) is not None


def strip_tag(text: str, tag: str) -> str:
    return re.sub(
        rf"(?<!\w){re.escape(tag)}(?!\w)", "", text or "", flags=re.IGNORECASE
    ).strip()


def latest_tagged(comments: list[dict], tag: str) -> dict | None:
    tagged = [c for c in comments if comment_has_tag(c["text"], tag)]
    return tagged[-1] if tagged else None


def collect_user_input(comments: list[dict], consumed: set[str]) -> tuple[str, list[str]]:
    """Gather unread user input: replies under #clarify threads, plus #change comments.

    Returns the text to feed back to Claude and the comment ids it came from.
    """
    bot_ids = {
        c["id"]
        for c in comments
        if comment_has_tag(c["text"], TAG_CLARIFY)
        or comment_has_tag(c["text"], TAG_PLAN)
        or comment_has_tag(c["text"], TAG_DONE)
    }
    clarify_threads = {
        c["discussion_id"]
        for c in comments
        if c["id"] in bot_ids and comment_has_tag(c["text"], TAG_CLARIFY)
    }

    answers: list[str] = []
    changes: list[str] = []
    used: list[str] = []
    for c in comments:
        if c["id"] in consumed or c["id"] in bot_ids or not c["text"].strip():
            continue
        if comment_has_tag(c["text"], TAG_CHANGE):
            changes.append(strip_tag(c["text"], TAG_CHANGE))
            used.append(c["id"])
        elif c["discussion_id"] in clarify_threads:
            answers.append(c["text"].strip())
            used.append(c["id"])

    parts = []
    if answers:
        parts.append("Answers to your questions:\n" + "\n".join(f"- {a}" for a in answers))
    if changes:
        parts.append(
            "Requested changes to the plan:\n" + "\n".join(f"- {c}" for c in changes)
        )
    return "\n\n".join(parts), used


_RESUME_ERRORS = ("no conversation found", "session not found", "no session", "--resume")


def resume_failed(result: ClaudeResult) -> bool:
    """True when a run failed because the stored session id no longer exists."""
    if result.ok or result.is_rate_limited:
        return False
    error = result.error.lower()
    return any(phrase in error for phrase in _RESUME_ERRORS)


def format_questions(questions: list[str]) -> str:
    lines = [f"{i}. {q}" for i, q in enumerate(questions, 1)]
    return "\n".join(lines) if lines else "(no questions provided)"


# ---------------------------------------------------------------------- runner


class Runner:
    def __init__(
        self,
        cfg: Config,
        board: str,
        limit: float,
        once: bool,
        directory: str | None = None,
    ):
        self.cfg = cfg
        self.board = board
        self.directory = directory
        self.once = once
        self.client = NotionClient(cfg.notion_key, cfg.notion_version)
        self.usage = UsageChecker(limit, log=log)
        self.ds_id = ""
        self.workdir = Path()
        self.state: State | None = None

    # -------------------------------------------------------------- startup

    def setup(self) -> None:
        try:
            data_source = self.client.find_data_source(self.board)
        except BoardNotFound:
            log(f"Board '{self.board}' not found.")
            log("Either the name does not match, or the board is not shared with your")
            log("integration. In Notion open the board page -> '...' menu -> Connections")
            log("-> add your integration, then try again.  (`--man` has the full setup.)")
            sys.exit(EXIT_CONFIG)
        except AmbiguousBoard as exc:
            log(f"Several boards are named '{self.board}':")
            for match in exc.matches:
                log(f"  - {match.get('id')}  {match.get('url', '')}")
            log("Rename one of them so the name is unique.")
            sys.exit(EXIT_CONFIG)

        self.ds_id = data_source["id"]
        log(f"Board '{self.board}' -> data source {self.ds_id}")

        self.ensure_schema(data_source)

        self.workdir = resolve_workdir(self.board, self.directory, self.cfg.workspace_root)
        self.workdir.mkdir(parents=True, exist_ok=True)
        log(f"Working directory: {self.workdir}" + (" (from -d)" if self.directory else ""))
        self.state = State(self.workdir, sanitize_folder_name(self.board))

    def ensure_schema(self, data_source: dict) -> None:
        props = data_source.get("properties") or {}
        patch: dict = {}

        status_prop = props.get(self.cfg.status_property)
        if status_prop is None:
            log(f"The board has no '{self.cfg.status_property}' property.")
            if not self.confirm("Create it with all eight columns?"):
                sys.exit(EXIT_CONFIG)
            options = [
                {"name": name, "group": COLUMN_GROUPS.get(name, DEFAULT_GROUP)}
                for name in COLUMNS
            ]
            try:
                self.client.update_properties(
                    self.ds_id, {self.cfg.status_property: {"status": {"options": options}}}
                )
            except NotionError as exc:
                log(f"Notion refused to create the property: {exc}")
                log(
                    f"Add a Status property named '{self.cfg.status_property}' to the "
                    "board by hand, then re-run - the columns will be created for you."
                )
                sys.exit(EXIT_CONFIG)
            log("Status property created.\n")
            status_prop = self.client.get_data_source(self.ds_id)["properties"][
                self.cfg.status_property
            ]
        if status_prop.get("type") != "status":
            log(
                f"Property '{self.cfg.status_property}' is of type "
                f"'{status_prop.get('type')}', but a 'status' property is required."
            )
            sys.exit(EXIT_CONFIG)

        existing = status_prop.get("status", {}).get("options", [])
        existing_names = {opt["name"] for opt in existing}
        missing = [c for c in COLUMNS if c not in existing_names]
        if missing:
            log("\nThe board is missing these columns:")
            for name in missing:
                log(f"  - {name}")
            if not self.confirm("Create them now?"):
                log("Cannot run without the columns. Aborting.")
                sys.exit(EXIT_CONFIG)
            # Existing options must be resent or Notion deletes them.
            options = [{"id": opt["id"]} for opt in existing]
            options += [
                {"name": name, "group": COLUMN_GROUPS.get(name, DEFAULT_GROUP)}
                for name in missing
            ]
            patch[self.cfg.status_property] = {"status": {"options": options}}

        prompt_prop = props.get(self.cfg.prompt_property)
        if prompt_prop is None:
            log(f"\nThe board has no '{self.cfg.prompt_property}' text property.")
            if not self.confirm("Create it now?"):
                log("Cannot read task prompts without it. Aborting.")
                sys.exit(EXIT_CONFIG)
            patch[self.cfg.prompt_property] = {"rich_text": {}}
        elif prompt_prop.get("type") not in ("rich_text", "title"):
            log(
                f"Property '{self.cfg.prompt_property}' must be a text property, "
                f"but it is '{prompt_prop.get('type')}'."
            )
            sys.exit(EXIT_CONFIG)

        if patch:
            self.client.update_properties(self.ds_id, patch)
            log("Board updated.\n")

    @staticmethod
    def confirm(question: str) -> bool:
        if not sys.stdin.isatty():
            log(f"{question} [y/N] (no TTY, assuming no)")
            return False
        try:
            return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
        except EOFError:
            return False

    # ----------------------------------------------------------- card helpers

    def cards_in(self, column: str) -> list[dict]:
        return self.client.query(self.ds_id, self.cfg.status_property, column)

    def title_of(self, page: dict) -> str:
        for prop in (page.get("properties") or {}).values():
            if prop.get("type") == "title":
                return rich_text_to_text(prop.get("title")) or "(untitled)"
        return "(untitled)"

    def prompt_of(self, page: dict) -> str:
        prop = (page.get("properties") or {}).get(self.cfg.prompt_property) or {}
        if prop.get("type") == "rich_text":
            text = rich_text_to_text(prop.get("rich_text"))
        elif prop.get("type") == "title":
            text = rich_text_to_text(prop.get("title"))
        else:
            text = ""
        return text.strip()

    def move(self, page_id: str, column: str) -> None:
        self.client.set_status(page_id, self.cfg.status_property, column)

    def comment(self, page_id: str, tag: str, body: str) -> None:
        text = f"{tag}\n\n{body}".rstrip()
        if len(text) > MAX_COMMENT_CHARS:
            assert self.state is not None
            path = self.state.plan_path(page_id)
            path.write_text(body)
            text = (
                f"{tag}\n\n{body[:MAX_COMMENT_CHARS]}\n\n"
                f"[truncated - full text saved to {path}]"
            )
        self.client.add_comment(page_id, text)

    # ---------------------------------------------------------------- phases

    def handle_plan_result(self, page_id: str, result: ClaudeResult) -> None:
        """Route a planning result to the right column and comment."""
        assert self.state is not None
        if not result.ok:
            log(f"  planning failed: {result.error}")
            self.comment(
                page_id,
                TAG_CLARIFY,
                "Claude Code could not finish planning this task:\n\n"
                f"{result.error}\n\n"
                "Reply in this thread with guidance and move the card to "
                f"'{CLARIFIED}'.",
            )
            self.move(page_id, NEED_CLARIFY)
            return

        self.state.set_session(page_id, result.session_id)
        if result.status == "plan_ready":
            plan = str(result.payload.get("plan") or "").strip() or "(empty plan)"
            self.comment(page_id, TAG_PLAN, plan)
            self.move(page_id, PLAN_READY)
            log(f"  plan ready -> '{PLAN_READY}'")
        else:
            questions = result.payload.get("questions") or []
            self.comment(
                page_id,
                TAG_CLARIFY,
                format_questions([str(q) for q in questions])
                + f"\n\nReply in this thread, then move the card to '{CLARIFIED}'.",
            )
            self.move(page_id, NEED_CLARIFY)
            log(f"  questions asked -> '{NEED_CLARIFY}'")

    def plan_card(self, page: dict, resuming: bool = False) -> ClaudeResult:
        """Plan a card from ``todo`` (or re-enter a card left in ``in planing``)."""
        assert self.state is not None
        page_id = page["id"]
        title = self.title_of(page)
        prompt = self.prompt_of(page)
        if not prompt:
            log(f"  card '{title}' has an empty '{self.cfg.prompt_property}' property")
            self.comment(
                page_id,
                TAG_CLARIFY,
                f"This card has no text in its '{self.cfg.prompt_property}' property. "
                f"Add the task description there and move the card back to '{TODO}'.",
            )
            self.move(page_id, NEED_CLARIFY)
            return ClaudeResult(ok=True, session_id="", payload={"status": "skipped"})

        self.state.start(page_id, "planning", title)
        if not resuming:
            self.move(page_id, IN_PLANNING)

        # A fresh conversation every time: a pinned --session-id must not already
        # exist, and an aborted run may have left a half-written one behind.
        session_id = claude_runner.new_session_id()
        log(f"  planning (session {session_id[:8]})...")
        result = claude_runner.run_plan(
            str(self.workdir),
            f"{title}\n\n{prompt}",
            session_id=session_id,
            resume=False,
            model=self.cfg.model,
            timeout=self.cfg.timeout,
        )
        if result.is_rate_limited:
            return result
        self.handle_plan_result(page_id, result)
        self.state.finish()
        return result

    def replan_card(self, page: dict) -> ClaudeResult:
        """Feed the user's answers / change requests back into the same session."""
        assert self.state is not None
        page_id = page["id"]
        title = self.title_of(page)
        comments = self.client.list_comments(page_id)
        feedback, used_ids = collect_user_input(comments, self.state.consumed(page_id))

        if not feedback:
            log("  no new comments to act on")
            self.comment(
                page_id,
                TAG_CLARIFY,
                "I found no new input on this card. Reply in this thread (or add a "
                f"{TAG_CHANGE} comment) and move the card back to '{CLARIFIED}'.",
            )
            self.move(page_id, NEED_CLARIFY)
            return ClaudeResult(ok=True, session_id="", payload={"status": "skipped"})

        self.state.start(page_id, "planning", title)
        self.move(page_id, IN_PLANNING)

        session_id = self.state.session_for(page_id)
        log(f"  re-planning with user input (session {(session_id or 'new')[:8]})...")
        result = None
        if session_id:
            result = claude_runner.run_plan(
                str(self.workdir),
                feedback,
                session_id=session_id,
                resume=True,
                model=self.cfg.model,
                timeout=self.cfg.timeout,
            )
        if result is None or resume_failed(result):
            # No session, or the stored one is gone: start over from the original
            # prompt with the feedback appended, so nothing is lost.
            if result is not None:
                log("  stored session is gone; replanning from scratch")
            result = claude_runner.run_plan(
                str(self.workdir),
                f"{title}\n\n{self.prompt_of(page)}\n\n{feedback}",
                session_id=claude_runner.new_session_id(),
                model=self.cfg.model,
                timeout=self.cfg.timeout,
            )
        if result.is_rate_limited:
            return result
        self.state.consume(page_id, used_ids)
        self.handle_plan_result(page_id, result)
        self.state.finish()
        return result

    def implement_card(self, page: dict, resuming: bool = False) -> ClaudeResult:
        assert self.state is not None
        page_id = page["id"]
        title = self.title_of(page)
        comments = self.client.list_comments(page_id)
        plan_comment = latest_tagged(comments, TAG_PLAN)
        if not plan_comment:
            log(f"  no {TAG_PLAN} comment on '{title}'")
            self.comment(
                page_id,
                TAG_CLARIFY,
                f"This card has no {TAG_PLAN} comment, so there is nothing to "
                f"implement. Move it back to '{TODO}' to plan it first.",
            )
            self.move(page_id, NEED_CLARIFY)
            return ClaudeResult(ok=True, session_id="", payload={"status": "skipped"})

        plan = strip_tag(plan_comment["text"], TAG_PLAN)
        self.state.start(page_id, "implementation", title)
        if not resuming:
            self.move(page_id, IN_IMPLEMENTATION)

        session_id = self.state.session_for(page_id)
        log(f"  implementing (session {(session_id or 'new')[:8]})...")
        result = claude_runner.run_implement(
            str(self.workdir),
            plan,
            session_id=session_id,
            model=self.cfg.model,
            permission_mode=self.cfg.implement_mode,
            timeout=self.cfg.timeout,
        )
        if session_id and resume_failed(result):
            # The plan is self-contained, so a lost session is not fatal.
            log("  stored session is gone; implementing in a fresh session")
            result = claude_runner.run_implement(
                str(self.workdir),
                plan,
                model=self.cfg.model,
                permission_mode=self.cfg.implement_mode,
                timeout=self.cfg.timeout,
            )
        if result.is_rate_limited:
            return result

        if result.ok:
            self.state.set_session(page_id, result.session_id)
        if result.ok and result.status == "completed":
            summary = str(result.payload.get("summary") or "").strip()
            files = result.payload.get("files_changed") or []
            body = summary
            if files:
                body += "\n\nFiles changed:\n" + "\n".join(f"- {f}" for f in files)
            self.comment(page_id, TAG_DONE, body)
            self.move(page_id, DONE)
            log(f"  implemented -> '{DONE}'")
        else:
            reason = result.error or str(result.payload.get("summary") or "unknown failure")
            log(f"  implementation failed: {reason[:200]}")
            self.comment(
                page_id,
                TAG_CLARIFY,
                f"Implementation did not complete:\n\n{reason}\n\n"
                f"Reply in this thread and move the card to '{CLARIFIED}'.",
            )
            self.move(page_id, NEED_CLARIFY)
        self.state.finish()
        return result

    # ------------------------------------------------------------------ loop

    def stop_for_limit(self, window) -> None:
        log(
            f"\nStopping: {window.name} window is at {window.utilization:.0f}% "
            f"(limit {self.usage.limit_pct:.0f}%)."
        )
        if window.resets_at:
            log(f"It resets at {window.resets_at}.")
        log("State is saved; re-run after the window resets to continue.")

    def stop_for_rate_limit(self) -> None:
        log("\nStopping: Claude Code reported a rate limit.")
        log("State is saved; the aborted card is picked up first on the next run.")

    def recover(self) -> bool:
        """Finish work aborted by a previous shutdown. Returns False if stopped."""
        assert self.state is not None
        pending: list[tuple[dict, str]] = []

        in_flight = self.state.in_flight
        if in_flight:
            try:
                page = self.client.get_page(in_flight["page_id"])
                pending.append((page, in_flight.get("phase", "")))
            except NotionError as exc:
                log(f"! aborted card is unreadable ({exc}); clearing state")
                self.state.finish()

        # Cards stranded in a working column by a hard kill.
        known = {p["id"] for p, _ in pending}
        for column, phase in ((IN_PLANNING, "planning"), (IN_IMPLEMENTATION, "implementation")):
            for page in self.cards_in(column):
                if page["id"] not in known:
                    pending.append((page, phase))

        for page, phase in pending:
            if _shutdown:
                return False
            title = self.title_of(page)
            log(f"\nResuming aborted card: {title}")
            window = self.usage.check()
            if window:
                self.stop_for_limit(window)
                return False
            result = (
                self.implement_card(page, resuming=True)
                if phase == "implementation"
                else self.plan_card(page, resuming=True)
            )
            if result.is_rate_limited:
                self.stop_for_rate_limit()
                return False
        return True

    def next_card(self) -> tuple[dict, str] | None:
        for column in WORK_ORDER:
            cards = self.cards_in(column)
            if cards:
                return cards[0], column
        return None

    def has_active_work(self) -> bool:
        return any(self.cards_in(column) for column in ACTIVE_COLUMNS)

    def run(self) -> int:
        assert self.state is not None
        if not self.recover():
            return EXIT_STOPPED

        while not _shutdown:
            window = self.usage.check()
            if window:
                self.stop_for_limit(window)
                return EXIT_STOPPED

            nxt = self.next_card()
            if nxt is None:
                if self.has_active_work():
                    # Only in planing / in implementation left, and recover()
                    # already handled those - nothing actionable remains.
                    log("\nNothing left to do (remaining cards need user action).")
                else:
                    log("\nNothing left to do - the board is drained.")
                return EXIT_OK

            page, column = nxt
            log(f"\n[{column}] {self.title_of(page)}")
            if column == TO_IMPLEMENT:
                result = self.implement_card(page)
            elif column == CLARIFIED:
                result = self.replan_card(page)
            else:
                result = self.plan_card(page)

            if result.is_rate_limited:
                self.stop_for_rate_limit()
                return EXIT_STOPPED
            if self.once:
                log("\n--once given; stopping after one card.")
                return EXIT_OK

        log("\nShut down cleanly; state saved.")
        return EXIT_STOPPED


# ----------------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="notion_claude.py",
        description="Drive Claude Code from a Notion board.",
        add_help=True,
    )
    parser.add_argument("-b", "--board", help="Notion board (database) name")
    parser.add_argument(
        "-d",
        "--directory",
        help="working directory for this board's tasks "
        "(default: a folder named after the board)",
    )
    parser.add_argument(
        "-l",
        "--limit",
        type=float,
        default=70.0,
        help="stop when a usage window reaches this percent (default: 70)",
    )
    parser.add_argument("--man", action="store_true", help="show setup instructions")
    parser.add_argument("--once", action="store_true", help="process one card and exit")
    args = parser.parse_args(argv)

    if args.man:
        print(MANUAL)
        return EXIT_OK
    if not args.board:
        parser.error("the following arguments are required: -b/--board")
    if not 0 <= args.limit <= 100:
        parser.error("--limit must be between 0 and 100")

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    cfg = Config()
    if not cfg.notion_key:
        log("NOTION_API_KEY is not set.")
        log("Create a .env file next to this script with:")
        log("    NOTION_API_KEY=ntn_...")
        log("Run `python notion_claude.py --man` for the full setup instructions.")
        return EXIT_CONFIG

    runner = Runner(cfg, args.board, args.limit, args.once, args.directory)
    try:
        runner.setup()
        return runner.run()
    except NotionError as exc:
        if exc.code == "unauthorized":
            log("Notion rejected the API key (unauthorized). Check NOTION_API_KEY.")
        elif exc.code == "restricted_resource":
            log(
                "The integration lacks a capability it needs. Enable read/update/insert "
                "content and read/insert comments, then try again."
            )
        else:
            log(f"Notion API error: {exc}")
        return EXIT_CONFIG
    except KeyboardInterrupt:
        log("\nInterrupted.")
        return EXIT_STOPPED


if __name__ == "__main__":
    sys.exit(main())
