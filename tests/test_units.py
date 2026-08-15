"""Tests for the pure logic: rich-text chunking, comment parsing, usage parsing."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import notion_api
import notion_claude as nc
import usage_limits
from claude_runner import ClaudeResult
from state import State


# ------------------------------------------------------------------ rich text


def test_chunking_respects_the_2000_char_cap():
    items = notion_api.text_to_rich_text("x" * 4500)
    assert [len(i["text"]["content"]) for i in items] == [2000, 2000, 500]
    assert "".join(i["text"]["content"] for i in items) == "x" * 4500


def test_chunking_of_empty_text_is_still_valid():
    assert notion_api.text_to_rich_text("") == [{"type": "text", "text": {"content": ""}}]


def test_chunking_caps_the_item_count():
    items = notion_api.text_to_rich_text("y" * (2000 * 150))
    assert len(items) == notion_api.MAX_RICH_TEXT_ITEMS


def test_rich_text_to_text_joins_parts():
    assert notion_api.rich_text_to_text(
        [{"plain_text": "ab"}, {"plain_text": "cd"}]
    ) == "abcd"
    assert notion_api.rich_text_to_text(None) == ""


def test_object_title_handles_every_shape():
    assert notion_api.object_title({"title": [{"plain_text": "board"}]}) == "board"
    assert notion_api.object_title({"name": "board"}) == "board"
    assert (
        notion_api.object_title(
            {"properties": {"Name": {"type": "title", "title": [{"plain_text": "card"}]}}}
        )
        == "card"
    )


# --------------------------------------------------------------------- tagging


def test_tag_matching_is_word_exact():
    assert nc.comment_has_tag("#plan\n\nsteps", nc.TAG_PLAN)
    assert nc.comment_has_tag("Here is the #PLAN", nc.TAG_PLAN)
    assert not nc.comment_has_tag("#planning notes", nc.TAG_PLAN)
    assert not nc.comment_has_tag("no tags here", nc.TAG_PLAN)


def test_strip_tag_removes_only_the_tag():
    assert nc.strip_tag("#plan\n\nstep one", nc.TAG_PLAN) == "step one"


def test_latest_tagged_picks_the_newest():
    comments = [
        {"text": "#plan v1", "id": "1"},
        {"text": "#plan v2", "id": "2"},
        {"text": "unrelated", "id": "3"},
    ]
    assert nc.latest_tagged(comments, nc.TAG_PLAN)["id"] == "2"
    assert nc.latest_tagged(comments, nc.TAG_CHANGE) is None


# ------------------------------------------------------------ comment gathering


def _c(cid, discussion, text):
    return {"id": cid, "discussion_id": discussion, "text": text, "created_time": cid}


def test_replies_under_a_clarify_thread_are_collected():
    comments = [
        _c("1", "d1", "#clarify\n\n1. Which database?"),
        _c("2", "d1", "Postgres"),
        _c("3", "d2", "unrelated chatter in another thread"),
    ]
    text, used = nc.collect_user_input(comments, consumed=set())
    assert "Postgres" in text
    assert "unrelated chatter" not in text
    assert used == ["2"]


def test_change_comments_are_collected_from_any_thread():
    comments = [
        _c("1", "d1", "#plan\n\nthe plan"),
        _c("2", "d2", "#change use pytest instead"),
    ]
    text, used = nc.collect_user_input(comments, consumed=set())
    assert "use pytest instead" in text
    assert "#change" not in text
    assert used == ["2"]


def test_consumed_comments_are_not_reused():
    comments = [
        _c("1", "d1", "#clarify\n\nquestion?"),
        _c("2", "d1", "answer"),
    ]
    text, used = nc.collect_user_input(comments, consumed={"2"})
    assert text == ""
    assert used == []


def test_our_own_comments_are_never_treated_as_user_input():
    comments = [
        _c("1", "d1", "#clarify\n\nquestion?"),
        _c("2", "d2", "#plan\n\nplan text"),
        _c("3", "d3", "#done\n\nsummary"),
    ]
    text, used = nc.collect_user_input(comments, consumed=set())
    assert (text, used) == ("", [])


def test_questions_are_numbered():
    assert nc.format_questions(["a", "b"]) == "1. a\n2. b"
    assert "no questions" in nc.format_questions([])


# ---------------------------------------------------------------- column order


def test_work_order_is_implement_then_clarified_then_todo():
    assert nc.WORK_ORDER == ["to implement", "clarified", "todo"]


def test_all_eight_columns_are_spelled_as_specified():
    assert nc.COLUMNS == [
        "todo",
        "in planing",
        "need to clarify",
        "clarified",
        "plan ready",
        "to implement",
        "in implementation",
        "done",
    ]


def test_folder_names_are_filesystem_safe():
    assert nc.sanitize_folder_name("my/project:v2") == "my-project-v2"
    assert nc.sanitize_folder_name("  ") == "board"


# ------------------------------------------------------------ working directory


def test_workdir_defaults_to_the_board_name_under_the_workspace_root(tmp_path):
    assert nc.resolve_workdir("my-project", None, tmp_path) == (tmp_path / "my-project").resolve()


def test_a_board_name_needing_sanitizing_still_gets_a_default_folder(tmp_path):
    assert nc.resolve_workdir("my/project", None, tmp_path) == (tmp_path / "my-project").resolve()


def test_an_explicit_directory_ignores_the_workspace_root(tmp_path):
    target = tmp_path / "elsewhere"
    assert nc.resolve_workdir("my-project", str(target), Path("/wherever")) == target.resolve()


def test_a_relative_directory_is_taken_from_the_current_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert nc.resolve_workdir("my-project", "sub/dir", Path("/wherever")) == (
        tmp_path / "sub" / "dir"
    ).resolve()


def test_a_tilde_directory_is_expanded():
    assert nc.resolve_workdir("b", "~/code/x", Path(".")) == (Path.home() / "code" / "x").resolve()


def test_resume_failure_detection():
    assert nc.resume_failed(ClaudeResult(False, "s", error="No conversation found"))
    assert not nc.resume_failed(ClaudeResult(False, "s", error="disk full"))
    assert not nc.resume_failed(ClaudeResult(True, "s"))


# ----------------------------------------------------------------------- usage


def test_windows_parse_from_percentages():
    windows = usage_limits.parse_windows(
        {
            "five_hour": {"utilization": 12, "resets_at": "t1"},
            "seven_day": {"utilization": 80.5, "resets_at": "t2"},
            "account_uuid": "not-a-window",
        }
    )
    assert [(w.name, w.utilization) for w in windows] == [
        ("five_hour", 12.0),
        ("seven_day", 80.5),
    ]


def test_fractional_utilization_is_scaled_to_percent():
    (window,) = usage_limits.parse_windows({"five_hour": {"utilization": 0.42}})
    assert window.utilization == 42.0


def test_blocking_window_is_the_most_used_one_over_the_limit():
    windows = [
        usage_limits.Window("five_hour", 75),
        usage_limits.Window("seven_day", 90),
        usage_limits.Window("seven_day_opus", 10),
    ]
    assert usage_limits.blocking_window(windows, 70).name == "seven_day"
    assert usage_limits.blocking_window(windows, 95) is None


def test_credentials_path_defaults_under_the_claude_directory(monkeypatch):
    monkeypatch.delenv("CLAUDE_CREDENTIALS_PATH", raising=False)
    assert usage_limits.credentials_path() == Path.home() / ".claude" / ".credentials.json"


def test_credentials_path_follows_the_environment(monkeypatch):
    monkeypatch.setenv("CLAUDE_CREDENTIALS_PATH", "~/elsewhere/creds.json")
    assert usage_limits.credentials_path() == Path.home() / "elsewhere" / "creds.json"


def test_the_credentials_override_is_read_after_import(monkeypatch, tmp_path):
    # Regression guard: the path used to be captured in a module-level constant,
    # so a value coming from .env (loaded after import) was silently ignored.
    missing = tmp_path / "no-such-creds.json"
    monkeypatch.setenv("CLAUDE_CREDENTIALS_PATH", str(missing))
    with pytest.raises(usage_limits.UsageUnavailable, match=str(missing)):
        usage_limits._read_token()


def test_counters_that_are_not_rolling_windows_never_block():
    # The live payload carries entries like this one alongside the real windows.
    counter = usage_limits.Window("nimbus_quill", 99.0, resets_at="")
    assert not counter.enforced
    assert usage_limits.blocking_window([counter], 70) is None
    assert usage_limits.Window("five_hour", 99.0, resets_at="").enforced


# ----------------------------------------------------------------------- state


def test_state_round_trips(tmp_path):
    state = State(tmp_path, "board")
    state.start("page-1", "planning", "title")
    state.set_session("page-1", "sess-1")
    state.consume("page-1", ["c1", "c2"])

    reloaded = State(tmp_path, "board")
    assert reloaded.in_flight["page_id"] == "page-1"
    assert reloaded.session_for("page-1") == "sess-1"
    assert reloaded.consumed("page-1") == {"c1", "c2"}

    reloaded.finish()
    assert State(tmp_path, "board").in_flight is None
    # Sessions outlive the in-flight record: a card can wait days for an answer.
    assert State(tmp_path, "board").session_for("page-1") == "sess-1"


def test_boards_sharing_a_directory_keep_separate_state(tmp_path):
    # Two boards can point at one directory now that -d exists.
    first = State(tmp_path, "front-end")
    first.start("page-1", "planning", "A")
    second = State(tmp_path, "back-end")

    assert second.in_flight is None
    second.start("page-2", "implementation", "B")
    assert State(tmp_path, "front-end").in_flight["page_id"] == "page-1"
    assert State(tmp_path, "back-end").in_flight["page_id"] == "page-2"


# --------------------------------------------------------------- .env.example


def test_env_example_documents_exactly_the_settings_the_code_reads():
    """Stops .env.example drifting away from Config and usage_limits."""
    known = {
        "NOTION_API_KEY",
        "NOTION_VERSION",
        "NOTION_STATUS_PROPERTY",
        "NOTION_PROMPT_PROPERTY",
        "WORKSPACE_ROOT",
        "CLAUDE_MODEL",
        "CLAUDE_PERMISSION_MODE_IMPLEMENT",
        "CLAUDE_TIMEOUT_SECONDS",
        "CLAUDE_CREDENTIALS_PATH",
    }
    text = (Path(__file__).resolve().parents[1] / ".env.example").read_text()
    documented = {
        line.lstrip("#").split("=", 1)[0].strip()
        for line in text.splitlines()
        if "=" in line and line.lstrip("#").split("=", 1)[0].strip().isupper()
    }
    assert documented == known


def test_corrupt_state_file_does_not_crash(tmp_path):
    (tmp_path / ".claude_notion").mkdir()
    (tmp_path / ".claude_notion" / "state-board.json").write_text("{not json")
    assert State(tmp_path, "board").in_flight is None
