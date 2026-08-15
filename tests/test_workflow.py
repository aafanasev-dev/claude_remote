"""Workflow tests: card transitions, comments and state, with Notion faked out.

These cover the orchestration that cannot be exercised without a live board:
which column a card lands in, which comment gets posted, and what survives a
shutdown.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import claude_runner
import notion_claude as nc
from claude_runner import ClaudeResult
from state import State


class FakeNotion:
    """In-memory stand-in for the bits of NotionClient the Runner uses."""

    def __init__(self):
        self.pages: dict[str, dict] = {}
        self.comments: dict[str, list[dict]] = {}
        self._counter = 0

    def add_card(self, page_id, title, prompt, status):
        self.pages[page_id] = {
            "id": page_id,
            "properties": {
                "Name": {"type": "title", "title": [{"plain_text": title}]},
                "Prompt": {"type": "rich_text", "rich_text": [{"plain_text": prompt}]},
                "Status": {"type": "status", "status": {"name": status}},
            },
        }
        self.comments.setdefault(page_id, [])
        return self.pages[page_id]

    def add_user_comment(self, page_id, text, discussion_id="d-user"):
        self._counter += 1
        cid = f"c{self._counter}"
        self.comments[page_id].append(
            {
                "id": cid,
                "discussion_id": discussion_id,
                "created_time": f"t{self._counter:03d}",
                "text": text,
            }
        )
        return cid

    # ---- NotionClient surface

    def query(self, _ds_id, _status_property, status_value):
        return [
            p
            for p in self.pages.values()
            if p["properties"]["Status"]["status"]["name"] == status_value
        ]

    def get_page(self, page_id):
        return self.pages[page_id]

    def set_status(self, page_id, _status_property, value):
        self.pages[page_id]["properties"]["Status"]["status"]["name"] = value

    def list_comments(self, page_id):
        return list(self.comments.get(page_id, []))

    def add_comment(self, page_id, text):
        # Our own comments each open their own discussion thread, like Notion's.
        self._counter += 1
        self.comments[page_id].append(
            {
                "id": f"bot{self._counter}",
                "discussion_id": f"d{self._counter}",
                "created_time": f"t{self._counter:03d}",
                "text": text,
            }
        )

    # ---- assertions helpers

    def status_of(self, page_id):
        return self.pages[page_id]["properties"]["Status"]["status"]["name"]

    def comments_tagged(self, page_id, tag):
        return [c for c in self.comments[page_id] if nc.comment_has_tag(c["text"], tag)]


@pytest.fixture
def runner(tmp_path, monkeypatch):
    monkeypatch.setattr(nc, "load_dotenv", lambda *a, **k: None, raising=False)
    monkeypatch.setenv("NOTION_API_KEY", "test")
    cfg = nc.Config()
    r = nc.Runner(cfg, "test-board", limit=70, once=False)
    r.client = FakeNotion()
    r.ds_id = "ds"
    r.workdir = tmp_path
    r.state = State(tmp_path, "test-board")
    r.usage.available = False  # never call the live usage endpoint in tests
    return r


def fake_claude(monkeypatch, plan_result=None, impl_result=None):
    calls = []

    def _plan(workdir, prompt, session_id=None, resume=False, **kwargs):
        calls.append({"phase": "plan", "prompt": prompt, "resume": resume})
        result = plan_result or ClaudeResult(
            True, session_id or "sess", {"status": "plan_ready", "plan": "THE PLAN"}
        )
        result.session_id = result.session_id or session_id or "sess"
        return result

    def _implement(workdir, plan, session_id=None, **kwargs):
        calls.append({"phase": "implement", "plan": plan, "session_id": session_id})
        return impl_result or ClaudeResult(
            True, session_id or "sess", {"status": "completed", "summary": "did it"}
        )

    monkeypatch.setattr(claude_runner, "run_plan", _plan)
    monkeypatch.setattr(claude_runner, "run_implement", _implement)
    return calls


# --------------------------------------------------------------------- setup


def _setup_with(runner, monkeypatch, directory):
    """Run Runner.setup with the Notion lookups stubbed out."""
    runner.directory = directory
    monkeypatch.setattr(runner.client, "find_data_source", lambda name: {"id": "ds"}, raising=False)
    monkeypatch.setattr(nc.Runner, "ensure_schema", lambda self, ds: None)
    runner.setup()


def test_directory_overrides_the_board_named_folder(runner, monkeypatch, tmp_path):
    target = tmp_path / "existing-checkout"
    _setup_with(runner, monkeypatch, str(target))

    assert runner.workdir == target.resolve()
    assert target.is_dir()  # created for us
    assert runner.state.path == target / ".claude_notion" / "state-test-board.json"


def test_without_the_flag_the_board_named_folder_is_still_used(runner, monkeypatch, tmp_path):
    runner.cfg.workspace_root = tmp_path
    _setup_with(runner, monkeypatch, None)

    assert runner.workdir == (tmp_path / "test-board").resolve()


# ------------------------------------------------------------------- planning


def test_todo_card_ends_in_plan_ready_with_a_plan_comment(runner, monkeypatch):
    fake_claude(monkeypatch)
    page = runner.client.add_card("p1", "Task", "do the thing", nc.TODO)

    runner.plan_card(page)

    assert runner.client.status_of("p1") == nc.PLAN_READY
    (comment,) = runner.client.comments_tagged("p1", nc.TAG_PLAN)
    assert "THE PLAN" in comment["text"]
    assert runner.state.session_for("p1")
    assert runner.state.in_flight is None


def test_questions_send_the_card_to_need_to_clarify(runner, monkeypatch):
    fake_claude(
        monkeypatch,
        plan_result=ClaudeResult(
            True, "s1", {"status": "needs_clarification", "questions": ["Which DB?"]}
        ),
    )
    page = runner.client.add_card("p1", "Task", "vague", nc.TODO)

    runner.plan_card(page)

    assert runner.client.status_of("p1") == nc.NEED_CLARIFY
    (comment,) = runner.client.comments_tagged("p1", nc.TAG_CLARIFY)
    assert "1. Which DB?" in comment["text"]


def test_a_card_without_a_prompt_is_sent_back_for_clarification(runner, monkeypatch):
    calls = fake_claude(monkeypatch)
    page = runner.client.add_card("p1", "Task", "", nc.TODO)

    runner.plan_card(page)

    assert calls == []  # no tokens spent on an empty card
    assert runner.client.status_of("p1") == nc.NEED_CLARIFY


def test_planning_failure_is_reported_on_the_card(runner, monkeypatch):
    fake_claude(monkeypatch, plan_result=ClaudeResult(False, "s1", error="boom"))
    page = runner.client.add_card("p1", "Task", "do it", nc.TODO)

    runner.plan_card(page)

    assert runner.client.status_of("p1") == nc.NEED_CLARIFY
    assert "boom" in runner.client.comments_tagged("p1", nc.TAG_CLARIFY)[0]["text"]


# ------------------------------------------------------------------ clarifying


def test_answers_are_resumed_into_the_same_session_and_consumed(runner, monkeypatch):
    calls = fake_claude(monkeypatch)
    page = runner.client.add_card("p1", "Task", "do it", nc.TODO)
    runner.plan_card(page)
    session = runner.state.session_for("p1")

    # The bot's question thread, then the user's reply inside it.
    clarify = runner.client.comments_tagged("p1", nc.TAG_PLAN)[0]  # not the thread
    runner.client.add_comment("p1", "#clarify\n\n1. Which DB?")
    thread = runner.client.comments_tagged("p1", nc.TAG_CLARIFY)[0]["discussion_id"]
    reply_id = runner.client.add_user_comment("p1", "Postgres", discussion_id=thread)
    runner.client.set_status("p1", "Status", nc.CLARIFIED)

    runner.replan_card(runner.client.get_page("p1"))

    replan = [c for c in calls if c["phase"] == "plan"][-1]
    assert replan["resume"] is True
    assert "Postgres" in replan["prompt"]
    assert runner.state.session_for("p1") == session
    assert reply_id in runner.state.consumed("p1")
    assert runner.client.status_of("p1") == nc.PLAN_READY
    assert clarify  # sanity: the original plan comment is still there


def test_change_requests_reach_the_replan(runner, monkeypatch):
    calls = fake_claude(monkeypatch)
    page = runner.client.add_card("p1", "Task", "do it", nc.TODO)
    runner.plan_card(page)
    runner.client.add_user_comment("p1", "#change use pytest instead")
    runner.client.set_status("p1", "Status", nc.CLARIFIED)

    runner.replan_card(runner.client.get_page("p1"))

    assert "use pytest instead" in [c for c in calls if c["phase"] == "plan"][-1]["prompt"]


def test_the_same_answer_is_not_replayed_twice(runner, monkeypatch):
    calls = fake_claude(monkeypatch)
    page = runner.client.add_card("p1", "Task", "do it", nc.TODO)
    runner.plan_card(page)
    runner.client.add_user_comment("p1", "#change use pytest")
    runner.client.set_status("p1", "Status", nc.CLARIFIED)
    runner.replan_card(runner.client.get_page("p1"))

    runner.client.set_status("p1", "Status", nc.CLARIFIED)
    before = len(calls)
    runner.replan_card(runner.client.get_page("p1"))

    assert len(calls) == before  # nothing new to say, so no Claude run
    assert runner.client.status_of("p1") == nc.NEED_CLARIFY


def test_a_lost_session_falls_back_to_a_fresh_one(runner, monkeypatch):
    calls = fake_claude(
        monkeypatch, plan_result=ClaudeResult(False, "s1", error="No conversation found")
    )
    runner.client.add_card("p1", "Task", "the original prompt", nc.TODO)
    runner.state.set_session("p1", "gone")
    runner.client.add_user_comment("p1", "#change do it differently")
    runner.client.set_status("p1", "Status", nc.CLARIFIED)

    runner.replan_card(runner.client.get_page("p1"))

    plans = [c for c in calls if c["phase"] == "plan"]
    assert [p["resume"] for p in plans] == [True, False]
    assert "the original prompt" in plans[-1]["prompt"]  # nothing was lost


# -------------------------------------------------------------- implementing


def test_to_implement_uses_the_latest_plan_and_finishes_done(runner, monkeypatch):
    calls = fake_claude(monkeypatch)
    runner.client.add_card("p1", "Task", "do it", nc.TO_IMPLEMENT)
    runner.client.add_comment("p1", "#plan\n\nold plan")
    runner.client.add_comment("p1", "#plan\n\nnew plan")
    runner.state.set_session("p1", "sess-1")

    runner.implement_card(runner.client.get_page("p1"))

    impl = [c for c in calls if c["phase"] == "implement"][-1]
    assert impl["plan"] == "new plan"
    assert impl["session_id"] == "sess-1"
    assert runner.client.status_of("p1") == nc.DONE
    assert "did it" in runner.client.comments_tagged("p1", nc.TAG_DONE)[0]["text"]


def test_implementation_without_a_plan_comment_is_not_attempted(runner, monkeypatch):
    calls = fake_claude(monkeypatch)
    runner.client.add_card("p1", "Task", "do it", nc.TO_IMPLEMENT)

    runner.implement_card(runner.client.get_page("p1"))

    assert calls == []
    assert runner.client.status_of("p1") == nc.NEED_CLARIFY


def test_failed_implementation_goes_back_to_the_user(runner, monkeypatch):
    fake_claude(
        monkeypatch,
        impl_result=ClaudeResult(True, "s", {"status": "failed", "summary": "tests fail"}),
    )
    runner.client.add_card("p1", "Task", "do it", nc.TO_IMPLEMENT)
    runner.client.add_comment("p1", "#plan\n\nthe plan")

    runner.implement_card(runner.client.get_page("p1"))

    assert runner.client.status_of("p1") == nc.NEED_CLARIFY
    assert "tests fail" in runner.client.comments_tagged("p1", nc.TAG_CLARIFY)[0]["text"]


# ----------------------------------------------------------- loop and recovery


def test_columns_are_drained_in_priority_order(runner, monkeypatch):
    fake_claude(monkeypatch)
    runner.client.add_card("p-todo", "T", "x", nc.TODO)
    runner.client.add_card("p-clar", "C", "x", nc.CLARIFIED)
    runner.client.add_card("p-impl", "I", "x", nc.TO_IMPLEMENT)

    page, column = runner.next_card()
    assert (page["id"], column) == ("p-impl", nc.TO_IMPLEMENT)

    runner.client.set_status("p-impl", "Status", nc.DONE)
    assert runner.next_card()[1] == nc.CLARIFIED

    runner.client.set_status("p-clar", "Status", nc.DONE)
    assert runner.next_card()[1] == nc.TODO

    runner.client.set_status("p-todo", "Status", nc.DONE)
    assert runner.next_card() is None


def test_the_full_loop_drains_the_board(runner, monkeypatch):
    fake_claude(monkeypatch)
    runner.client.add_card("p1", "A", "x", nc.TODO)
    runner.client.add_card("p2", "B", "x", nc.TODO)

    assert runner.run() == nc.EXIT_OK
    assert runner.client.status_of("p1") == nc.PLAN_READY
    assert runner.client.status_of("p2") == nc.PLAN_READY


def test_an_aborted_card_is_finished_before_anything_else(runner, monkeypatch):
    calls = fake_claude(monkeypatch)
    runner.client.add_card("aborted", "Aborted", "x", nc.IN_PLANNING)
    runner.client.add_card("waiting", "Waiting", "x", nc.TODO)
    runner.state.start("aborted", "planning", "Aborted")

    runner.run()

    assert calls[0]["prompt"].startswith("Aborted")
    assert runner.client.status_of("aborted") == nc.PLAN_READY


def test_a_card_stranded_by_a_hard_kill_is_picked_up(runner, monkeypatch):
    # No state entry at all - the process died before writing one.
    fake_claude(monkeypatch)
    runner.client.add_card("stranded", "Stranded", "x", nc.IN_IMPLEMENTATION)
    runner.client.add_comment("stranded", "#plan\n\nthe plan")

    runner.run()

    assert runner.client.status_of("stranded") == nc.DONE


def test_the_run_stops_before_taking_a_card_when_a_window_is_over_the_limit(
    runner, monkeypatch
):
    calls = fake_claude(monkeypatch)
    runner.client.add_card("p1", "A", "x", nc.TODO)
    runner.usage.available = True
    monkeypatch.setattr(nc.UsageChecker, "check", lambda self: _window())

    assert runner.run() == nc.EXIT_STOPPED
    assert calls == []  # stopped before spending anything
    assert runner.client.status_of("p1") == nc.TODO


def test_a_rate_limited_run_saves_state_and_stops(runner, monkeypatch):
    fake_claude(
        monkeypatch,
        plan_result=ClaudeResult(False, "s1", error="usage limit reached", is_rate_limited=True),
    )
    runner.client.add_card("p1", "A", "x", nc.TODO)

    assert runner.run() == nc.EXIT_STOPPED
    # The card stays in the working column and is remembered for the next start.
    assert runner.state.in_flight["page_id"] == "p1"
    assert runner.client.status_of("p1") == nc.IN_PLANNING


def _window():
    from usage_limits import Window

    return Window("five_hour", 99.0, "2026-01-01T00:00:00Z")
