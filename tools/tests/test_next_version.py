import importlib.util
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclass looks its module up here
    spec.loader.exec_module(module)
    return module


nv = _load("milo_next_version", ROOT / "tools" / "next_version.py")
updater = _load("milo_update_for_versions", ROOT / "tools" / "robot" / "milo_update.py")

TODAY = date(2026, 3, 5)


def test_the_first_release_of_all_is_number_1() -> None:
    assert nv.next_version(tags=[], containing=[], today=TODAY) == "v2026.03.05.1"


def test_an_earlier_release_on_the_same_day_counts_up() -> None:
    tags = ["v2026.03.05.1", "v2026.03.05.2"]
    assert nv.next_version(tags=tags, containing=[], today=TODAY) == "v2026.03.05.3"


def test_counts_from_the_highest_number_not_from_how_many_there_are() -> None:
    tags = ["v2026.03.05.10", "v2026.03.05.9"]
    assert nv.next_version(tags=tags, containing=[], today=TODAY) == "v2026.03.05.11"


def test_a_new_day_starts_again_at_1() -> None:
    tags = ["v2026.03.04.7", "v2025.03.05.4"]
    assert nv.next_version(tags=tags, containing=[], today=TODAY) == "v2026.03.05.1"


def test_other_tags_are_ignored() -> None:
    tags = ["v1.0", "v2026.03.05.x", "v2026.03.05.4-rc1", "nightly"]
    assert nv.next_version(tags=tags, containing=tags, today=TODAY) == "v2026.03.05.1"


def test_a_commit_that_already_has_a_release_gets_none() -> None:
    tags = ["v2026.03.04.1"]
    assert nv.next_version(tags=tags, containing=tags, today=TODAY) is None


@pytest.mark.parametrize("day", [date(2026, 3, 5), date(2026, 11, 30)])
def test_the_updater_accepts_the_version(day: date) -> None:
    version = nv.next_version(tags=[], containing=[], today=day)
    assert updater._RELEASE_TAG.fullmatch(version)


class Repo:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.git("init", "--quiet", "--initial-branch=main")

    def git(self, *args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        off = ["-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false"]
        return subprocess.run(
            ["git", *identity, *off, *args],
            cwd=self.path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    def commit(self, message: str) -> None:
        self.git("commit", "--quiet", "--allow-empty", "-m", message)


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Repo:
    monkeypatch.chdir(tmp_path)
    repo = Repo(tmp_path)
    repo.commit("first")
    return repo


def run_script(capsys) -> str:
    assert nv.main(today=TODAY) == 0
    return capsys.readouterr().out


def test_reads_the_tags_of_the_checkout(repo, capsys) -> None:
    repo.git("tag", "v2026.03.05.1")
    repo.commit("second")
    assert run_script(capsys) == "v2026.03.05.2\n"


def test_prints_nothing_when_run_again_for_a_released_commit(repo, capsys) -> None:
    repo.git("tag", "v2026.03.04.1")
    assert run_script(capsys) == ""


def test_prints_nothing_for_a_commit_older_than_a_release(repo, capsys) -> None:
    # A late rerun must not release old code under the newest number.
    repo.commit("second")
    repo.git("tag", "v2026.03.05.1")
    repo.git("checkout", "--quiet", "HEAD~1")
    assert run_script(capsys) == ""
