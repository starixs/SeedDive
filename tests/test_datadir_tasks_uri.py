"""`stardive doctor` must not call a healthy tasks database broken.

datadir._tasks_problem opened it through a SQLite URI built by f-string:

    sqlite3.connect(f"file:{path}?mode=ro", uri=True)

A path is not a URI. A `#` in the data folder ends the URI's path there, so
SQLite is handed a different file and doctor prints "cannot be read" for a
database that is fine. `--data-dir` takes any folder, and a folder named for
a C# project or a tracker ticket is ordinary.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from freefall.datadir import _tasks_problem

NAMES = ["plain", "C# projects", "ticket #42", "100% done", "a b", "x & y"]


@pytest.fixture
def tasks_db(tmp_path):
    def make(folder: str):
        d = tmp_path / folder
        d.mkdir()
        p = d / "tasks.sqlite"
        db = sqlite3.connect(p)
        db.execute("CREATE TABLE tasks (id INTEGER)")
        db.commit()
        db.close()
        return p

    return make


@pytest.mark.parametrize("folder", NAMES)
def test_a_healthy_database_reports_no_problem(folder, tasks_db) -> None:
    assert _tasks_problem(tasks_db(folder)) == ""


@pytest.mark.parametrize("folder", NAMES)
def test_a_broken_database_is_still_reported(folder, tasks_db) -> None:
    # The check must stay a check: a file without the table still fails,
    # whatever the folder is called.
    p = tasks_db(folder)
    db = sqlite3.connect(p)
    db.execute("DROP TABLE tasks")
    db.commit()
    db.close()
    assert "cannot be read" in _tasks_problem(p)


def test_a_missing_database_is_not_a_problem(tmp_path) -> None:
    assert _tasks_problem(tmp_path / "nothing.sqlite") == ""


def test_a_relative_folder_is_still_read(tmp_path, monkeypatch) -> None:
    # `data_dir` goes through `Path(...).expanduser()` and nothing resolves it,
    # so a relative FREEFALL_DATA_DIR reaches here as given. as_uri refuses a
    # relative path with a ValueError that no caller catches, while the
    # f-string this replaced happened to handle one.
    folder = tmp_path / "local-data"
    folder.mkdir()
    db = sqlite3.connect(folder / "tasks.sqlite")
    db.execute("CREATE TABLE tasks (id INTEGER)")
    db.commit()
    db.close()
    monkeypatch.chdir(tmp_path)
    assert _tasks_problem(Path("local-data") / "tasks.sqlite") == ""
    assert _tasks_problem(Path(".") / "local-data" / "tasks.sqlite") == ""
