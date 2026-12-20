"""Test `restic.snapshots --json` output for programs such as edwharf."""

import io
import json
import os
import shutil
from contextlib import chdir
from pathlib import Path

import invoke
import pytest

from src.edwh_restic_plugin import tasks
from src.edwh_restic_plugin.repositories import Repository


class _LocalRepository(Repository):
    _short_name = "local-test"

    def __init__(self, uri: str):
        super().__init__()
        self._uri = uri

    def _require_restic(self):
        pass

    def setup(self):
        pass

    def prepare_for_restic(self, c):
        os.environ["RESTIC_PASSWORD"] = "test"

    @property
    def uri(self):
        return self._uri


class _FakeContext(invoke.Context):
    """Record restic commands and return the response for the first matching fragment."""

    def __init__(self, answers: dict[str, str]):
        super().__init__()
        # Set attributes directly because Invoke routes assignments to the context config.
        object.__setattr__(self, "answers", answers)
        object.__setattr__(self, "commands", [])

    def run(self, command: str, **kwargs):
        self.commands.append(command)
        for fragment, stdout in self.answers.items():
            if fragment in command:
                return invoke.Result(stdout=stdout, command=command)
        raise AssertionError(f"unexpected command: {command}")


def _snapshot(snapshot_id: str, time: str, tags: list[str], paths: list[str] | None = None) -> dict:
    return {
        "id": snapshot_id * 8,
        "short_id": snapshot_id * 8 if len(snapshot_id) == 1 else snapshot_id,
        "time": time,
        "hostname": "server",
        "paths": paths or ["/data"],
        "tags": tags,
        "tree": "t",
    }


@pytest.fixture()
def workdir(tmp_path, monkeypatch):
    monkeypatch.delenv("RESTIC_REPOSITORY", raising=False)
    monkeypatch.delenv("RESTIC_HOST", raising=False)
    with chdir(tmp_path):
        Path(".env").touch()
        yield tmp_path


def test_snapshots_are_listed_newest_first_with_their_message(workdir):
    older = _snapshot("a", "2026-12-01T03:00:00Z", ["files"])
    newer = _snapshot("b", "2026-12-02T03:00:00Z", ["stream"])
    message = _snapshot("c", "2026-12-02T03:01:00Z", ["message", "bbbbbbbb"], ["/message"])
    c = _FakeContext(
        {
            "snapshots --json --latest 2 --tag files --tag stream": json.dumps([older, newer]),
            "snapshots --json --tag message": json.dumps([message]),
            f"dump {message['id']} message": "nightly backup\n",
        }
    )

    listed = _LocalRepository("unused").snapshot_data(c, n=2)

    assert [snapshot["short_id"] for snapshot in listed] == ["bbbbbbbb", "aaaaaaaa"]
    assert listed[0]["message"] == "nightly backup"
    assert listed[1]["message"] is None
    assert set(listed[0]) == {"id", "short_id", "time", "hostname", "paths", "tags", "message"}
    assert sum("dump" in command for command in c.commands) == 1


def test_an_empty_repository_lists_nothing(workdir):
    c = _FakeContext({"snapshots --json": "[]\n"})
    assert _LocalRepository("unused").snapshot_data(c) == []


def test_the_task_prints_only_json_on_stdout(workdir, monkeypatch, capsys):
    snapshot = _snapshot("a", "2026-12-01T03:00:00Z", ["files"])
    c = _FakeContext({"snapshots --json --latest": json.dumps([snapshot]), "snapshots --json --tag message": "[]"})
    # Repository.__init__ must send its diagnostics to stderr.
    monkeypatch.setattr(tasks, "cli_repo", lambda connection_choice=None: _LocalRepository("unused"))

    tasks.snapshots(c, json=True)

    assert json.loads(capsys.readouterr().out)[0]["short_id"] == "aaaaaaaa"


@pytest.mark.skipif(shutil.which("restic") is None, reason="needs restic")
def test_a_real_restic_repository(workdir):
    # Disable stdin reads under pytest. Pass the message via in_stream below.
    c = invoke.Context(config=invoke.Config(overrides={"run": {"in_stream": False}}))
    repo = _LocalRepository(str(workdir / "repo"))
    repo.prepare_for_restic(c)
    c.run(f"restic init -r {repo.uri}", hide=True)
    (workdir / "data").mkdir()
    (workdir / "data" / "file.txt").write_text("hello\n")
    backup = c.run(f"restic -r {repo.uri} backup --tag files {workdir / 'data'}", hide=True)
    short_id = repo.get_snapshot_from(backup.stdout)
    assert short_id
    c.run(
        f"restic -r {repo.uri} backup --tag message,{short_id} --stdin --stdin-filename message",
        in_stream=io.StringIO("before the upgrade"),
        hide=True,
    )

    (listed,) = repo.snapshot_data(c, n=5)

    assert listed["short_id"] == short_id
    assert listed["id"].startswith(short_id)
    assert listed["tags"] == ["files"]
    assert listed["paths"] == [str(workdir / "data")]
    assert listed["message"] == "before the upgrade"
