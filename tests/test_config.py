"""Tests for the multi-board config read by run_projects.sh."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import read_projects
from read_projects import ConfigError, Project, load_projects


def write_config(tmp_path, data, name="projects.json"):
    path = tmp_path / name
    path.write_text(json.dumps(data) if not isinstance(data, str) else data)
    return path


def test_a_full_config_parses(tmp_path):
    path = write_config(
        tmp_path,
        {
            "projects": [
                {"board": "a", "directory": "/abs/dir", "limit": 60},
                {"board": "b", "limit": 80},
                {"board": "c"},
            ]
        },
    )
    assert load_projects(path) == [
        Project("a", "/abs/dir", 60.0),
        Project("b", None, 80.0),
        Project("c", None, None),
    ]


def test_a_relative_directory_follows_the_config_file(tmp_path, monkeypatch):
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    path = write_config(config_dir, {"projects": [{"board": "a", "directory": "../work"}]})
    monkeypatch.chdir(tmp_path)  # cwd must not matter

    (project,) = load_projects(path)
    assert project.directory == str((tmp_path / "work").resolve())


def test_a_tilde_directory_is_expanded(tmp_path):
    path = write_config(tmp_path, {"projects": [{"board": "a", "directory": "~/code/x"}]})
    (project,) = load_projects(path)
    assert project.directory == str(Path.home() / "code" / "x")


def test_board_names_are_stripped(tmp_path):
    path = write_config(tmp_path, {"projects": [{"board": "  spaced  "}]})
    assert load_projects(path)[0].board == "spaced"


# ------------------------------------------------------------------- failures


@pytest.mark.parametrize(
    "data, expected",
    [
        ({}, "no 'projects' key"),
        ({"projects": {}}, "must be an array"),
        ({"projects": []}, "is empty"),
        ([], "must be a JSON object"),
        ({"projects": ["a"]}, "projects[0]: must be an object"),
        ({"projects": [{}]}, "projects[0]: 'board' is required"),
        ({"projects": [{"board": "  "}]}, "projects[0]: 'board' is required"),
        ({"projects": [{"board": 3}]}, "projects[0]: 'board' is required"),
        ({"projects": [{"board": "a", "dir": "x"}]}, "unknown key(s) dir"),
        ({"projects": [{"board": "a", "limit": "60"}]}, "must be a number"),
        ({"projects": [{"board": "a", "limit": True}]}, "must be a number"),
        ({"projects": [{"board": "a", "limit": 150}]}, "between 0 and 100"),
        ({"projects": [{"board": "a", "directory": ""}]}, "'directory' must be"),
        ({"projects": [{"board": "a\tb"}]}, "must not contain tabs"),
        ({"projects": [{"board": "a", "directory": "x\ny"}]}, "must not contain tabs"),
        ({"projects": [{"board": "a\x1fb"}]}, "must not contain tabs"),
    ],
)
def test_bad_configs_are_rejected_with_a_specific_message(tmp_path, data, expected):
    path = write_config(tmp_path, data)
    with pytest.raises(ConfigError) as exc:
        load_projects(path)
    assert expected in str(exc.value)


def test_the_offending_entry_is_named(tmp_path):
    path = write_config(
        tmp_path, {"projects": [{"board": "ok"}, {"board": "ok2"}, {"board": ""}]}
    )
    with pytest.raises(ConfigError, match=r"projects\[2\]"):
        load_projects(path)


def test_malformed_json_reports_the_file(tmp_path):
    path = write_config(tmp_path, "{not json", name="broken.json")
    with pytest.raises(ConfigError) as exc:
        load_projects(path)
    assert "broken.json is not valid JSON" in str(exc.value)


def test_a_missing_file_is_reported(tmp_path):
    with pytest.raises(ConfigError, match="cannot read"):
        load_projects(tmp_path / "nope.json")


# ---------------------------------------------------------------- script mode


def test_script_output_keeps_empty_fields_in_place(tmp_path, capsys):
    # A tab separator would make bash collapse the empty middle field and read
    # the limit as the directory, so the separator must not be whitespace.
    path = write_config(
        tmp_path,
        {"projects": [{"board": "a", "directory": "/d", "limit": 60}, {"board": "b", "limit": 80}]},
    )
    assert read_projects.main([str(path)]) == 0
    assert capsys.readouterr().out == "a\x1f/d\x1f60\nb\x1f\x1f80\n"


def test_script_mode_reports_config_errors(tmp_path, capsys):
    path = write_config(tmp_path, {"projects": []})
    assert read_projects.main([str(path)]) == 1
    assert "config error" in capsys.readouterr().err


def test_script_mode_needs_exactly_one_argument(capsys):
    assert read_projects.main([]) == 2
    assert "usage" in capsys.readouterr().err
