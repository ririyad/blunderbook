"""Updating from the page (M22): the footer's routes. ``update.py``'s git and uv steps are
stubbed (test_update.py runs them on temp repos), and the restart is only recorded."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from blunderbook import __version__, ext, update
from blunderbook.api import jobs as jobs_module
from blunderbook.api.app import create_app
from blunderbook.api.routes_update import NO_RESTART
from blunderbook.ext import Installed

URL = "http://127.0.0.1"
FOLDER = Path("/apps/blunderbook")
SAME = {"Origin": URL}
ELSEWHERE = {"Origin": "https://example.com"}


class Git:
    """What the stubbed update steps were asked to do."""

    def __init__(self) -> None:
        self.new: tuple[str, ...] = ("bbb2222 Second", "aaa1111 First")
        self.applied: list[Path] = []
        self.restarts: list[str] = []
        self.fail: str | None = None


@pytest.fixture
def git(monkeypatch: pytest.MonkeyPatch) -> Git:
    seen = Git()

    def check(folder: Path) -> update.Pending:
        assert folder == FOLDER
        if seen.fail is not None:
            raise update.UpdateError(seen.fail)
        return update.Pending(head="abc1234", upstream="def5678", new=seen.new)

    monkeypatch.setattr(update, "availability", lambda: None)
    monkeypatch.setattr(update, "source", lambda: FOLDER)
    monkeypatch.setattr(update, "program", lambda name: name)
    monkeypatch.setattr(update, "check", check)
    monkeypatch.setattr(update, "apply", lambda folder: seen.applied.append(folder) or "def5678")
    monkeypatch.setattr(update, "gone", lambda: ["library"])
    monkeypatch.setattr(update, "WINDOWS", False)
    monkeypatch.setattr(
        ext,
        "installed",
        lambda: [
            Installed("journal", "blunderbook-journal", "1"),
            Installed("library", None, None),
        ],
    )
    return seen


@pytest.fixture
def client(db_file: Path, git: Git) -> Iterator[TestClient]:
    app = create_app(db_file, restart=git.restarts.append)
    with TestClient(app, base_url=URL) as test_client:
        yield test_client


def test_the_state(client: TestClient) -> None:
    got = client.get("/api/update").json()
    assert got["version"] == __version__
    assert got["reason"] is None and got["windows"] is False
    assert len(got["boot"]) == 16
    assert client.get("/api/update").json()["boot"] == got["boot"]  # one per start


def test_a_new_start_has_a_new_boot(db_file: Path, git: Git) -> None:
    boots = {
        TestClient(create_app(db_file, restart=git.restarts.append), base_url=URL)
        .get("/api/update")
        .json()["boot"]
        for _ in range(2)
    }
    assert len(boots) == 2


def test_why_it_cant_update(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    dev = "This is a development copy: run git pull, then uv sync, in its folder."
    monkeypatch.setattr(update, "availability", lambda: dev)
    assert client.get("/api/update").json()["reason"] == dev


def test_without_serve_it_cant_update(db_file: Path, git: Git) -> None:
    with TestClient(create_app(db_file), base_url=URL) as plain:
        assert plain.get("/api/update").json()["reason"] == NO_RESTART
        answer = plain.post("/api/update", headers=SAME)
    assert answer.status_code == 503 and answer.json()["detail"] == NO_RESTART
    assert git.applied == []


# ---------------------------------------------------------------- check


def test_check_lists_what_is_new(client: TestClient, git: Git) -> None:
    got = client.post("/api/update/check", headers=SAME)
    assert got.status_code == 200
    assert got.json() == {
        "head": "abc1234",
        "upstream": "def5678",
        "new": ["bbb2222 Second", "aaa1111 First"],
        "more": 0,
        "extensions": ["journal"],  # the Library has left: it's in gone, not kept
        "gone": ["library"],
    }
    assert git.applied == [] and git.restarts == []  # changes nothing


def test_a_long_list_is_cut(client: TestClient, git: Git) -> None:
    git.new = tuple(f"{n:07x} change {n}" for n in range(update.SHOWN + 3))
    got = client.post("/api/update/check", headers=SAME).json()
    assert len(got["new"]) == update.SHOWN and got["more"] == 3


def test_a_refusal_is_a_409(client: TestClient, git: Git) -> None:
    git.fail = "You have changes in /apps/blunderbook. Nothing was updated."
    got = client.post("/api/update/check", headers=SAME)
    assert got.status_code == 409 and got.json()["detail"] == git.fail


@pytest.mark.parametrize("path", ["/api/update/check", "/api/update"])
def test_another_website_cant(client: TestClient, git: Git, path: str) -> None:
    assert client.post(path, headers=ELSEWHERE).status_code == 403
    assert git.applied == [] and git.restarts == []


# ---------------------------------------------------------------- update


def test_update_applies_then_restarts(client: TestClient, git: Git) -> None:
    got = client.post("/api/update", headers=SAME)
    assert got.status_code == 202
    assert got.json() == {"upstream": "def5678", "windows": False}
    assert git.applied == [FOLDER] and git.restarts == ["def5678"]
    jobs: jobs_module.ImportJobs = client.app.state.jobs  # type: ignore[attr-defined]
    with pytest.raises(jobs_module.Busy, match="stopping"), jobs.engine_slot():
        pass  # no import starts while it goes down


def test_up_to_date_still_reinstalls(client: TestClient, git: Git) -> None:
    git.new = ()
    assert client.post("/api/update", headers=SAME).status_code == 202
    assert git.applied == [] and git.restarts == ["def5678"]


def test_not_while_an_import_runs(client: TestClient, git: Git) -> None:
    jobs: jobs_module.ImportJobs = client.app.state.jobs  # type: ignore[attr-defined]
    with jobs.engine_slot():
        got = client.post("/api/update", headers=SAME)
    assert got.status_code == 409 and "import is running" in got.json()["detail"]
    assert git.applied == [] and git.restarts == []


def test_a_refused_update_lets_imports_go_on(client: TestClient, git: Git) -> None:
    git.fail = "The branch in /apps/blunderbook has no upstream to update from."
    got = client.post("/api/update", headers=SAME)
    assert got.status_code == 409 and got.json()["detail"] == git.fail
    assert git.restarts == []
    jobs: jobs_module.ImportJobs = client.app.state.jobs  # type: ignore[attr-defined]
    with jobs.engine_slot():
        pass  # open again
