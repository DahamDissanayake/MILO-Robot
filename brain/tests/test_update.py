"""`python -m milo_brain.update`, run against temporary git repositories.

Git is real; pip and the process list are stand-ins.
"""

import subprocess
import sys
from pathlib import Path

import pytest

from milo_brain import update

BRAIN_DIR = Path(__file__).resolve().parents[1]
FIRST, SECOND = "v2026.01.05.1", "v2026.02.10.1"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture(autouse=True)
def isolated_git(tmp_path, monkeypatch):
    config = tmp_path / "gitconfig"
    config.write_text("[user]\n\tname = Test\n\temail = test@example.invalid\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def commit(repo: Path, name: str, text: str) -> str:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", f"change {name}")
    return git(repo, "rev-parse", "HEAD")


class Repos:
    """An origin with one release, a brain computer cloned from it, and then a
    second release pushed by someone else."""

    def __init__(self, tmp_path: Path) -> None:
        self.origin = tmp_path / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        self.author = tmp_path / "author"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.author)], check=True,
                       capture_output=True)
        git(self.author, "switch", "-qc", "main")
        commit(self.author, ".gitignore", "*.egg-info/\n")
        commit(self.author, "common/pyproject.toml", "one\n")
        self.old = commit(self.author, "brain/pyproject.toml", "one\n")
        self.release(FIRST)
        self.brain = tmp_path / "computer"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.brain)], check=True)
        self.new = commit(self.author, "brain/pyproject.toml", "two\n")
        self.release(SECOND)

    def release(self, tag: str) -> None:
        git(self.author, "tag", "-a", tag, "-m", tag)
        git(self.author, "push", "-q", "origin", "main", tag)

    def head(self) -> str:
        return git(self.brain, "rev-parse", "HEAD")

    def branch(self) -> str:
        return git(self.brain, "rev-parse", "--abbrev-ref", "HEAD")

    def snapshot(self) -> tuple:
        files = {
            str(path.relative_to(self.brain)): path.read_bytes()
            for path in self.brain.rglob("*")
            if path.is_file() and ".git" not in path.relative_to(self.brain).parts
        }
        return self.head(), self.branch(), git(self.brain, "for-each-ref"), files


@pytest.fixture
def repos(tmp_path):
    return Repos(tmp_path)


class Pip:
    """Records each install with the version checked out while it ran."""

    def __init__(self, repos: Repos, *results) -> None:
        self.repos, self.results, self.calls = repos, list(results), []

    def __call__(self, argv: list[str]) -> int:
        self.calls.append((argv, self.repos.head()))
        result = self.results.pop(0) if self.results else 0
        if isinstance(result, BaseException):
            raise result
        return result


def run(repos, pip=None, full=False, running=()):
    pip = pip or Pip(repos)
    code = update.main(
        [], root=repos.brain, pip=pip, has_full=lambda: full, running_brains=lambda: list(running)
    )
    return code, pip


def assert_refused(repos, capsys, *words, **kwargs):
    before = repos.snapshot()
    code, pip = run(repos, **kwargs)
    out = capsys.readouterr().out
    assert code == 1
    assert pip.calls == []
    assert repos.snapshot() == before
    for word in words:
        assert word in out


# -- refusing -------------------------------------------------------------


def test_a_changed_file_stops_the_update_and_nothing_changes(repos, capsys):
    (repos.brain / "brain" / "pyproject.toml").write_text("my work\n")
    assert_refused(repos, capsys, "changed files", "brain/pyproject.toml")


def test_a_new_file_that_git_was_told_to_hide_still_stops_the_update(repos, capsys):
    git(repos.brain, "config", "status.showUntrackedFiles", "no")
    (repos.brain / "idea.py").write_text("x = 1\n")
    assert_refused(repos, capsys, "changed files", "idea.py")


def test_an_unpushed_commit_stops_the_update(repos, capsys):
    commit(repos.brain, "brain/new.py", "x = 1\n")
    assert_refused(repos, capsys, "not been pushed", "main")


def test_an_unpushed_commit_on_another_branch_stops_the_update(repos, capsys):
    git(repos.brain, "switch", "-qc", "task/MILO-99-idea")
    commit(repos.brain, "brain/new.py", "x = 1\n")
    git(repos.brain, "switch", "-q", "main")
    assert_refused(repos, capsys, "not been pushed", "task/MILO-99-idea")


def test_a_task_branch_stops_the_update_even_with_nothing_on_it(repos, capsys):
    git(repos.brain, "switch", "-qc", "task/MILO-99-idea")
    assert_refused(repos, capsys, "task/MILO-99-idea", "git switch main")


def test_a_detached_commit_that_is_not_a_release_stops_the_update(repos, capsys):
    commit(repos.author, "brain/pyproject.toml", "not released\n")
    git(repos.author, "push", "-q", "origin", "main")
    git(repos.brain, "pull", "-q", "--no-tags")
    git(repos.brain, "checkout", "-q", "--detach")
    assert_refused(repos, capsys, "not a release", "git switch main")


def test_an_unfinished_git_operation_stops_the_update(repos, capsys):
    git(repos.brain, "checkout", "-q", "--detach", FIRST)
    git(repos.brain, "bisect", "start")
    assert_refused(repos, capsys, "bisect")


def test_a_running_brain_app_stops_the_update(repos, capsys):
    assert_refused(repos, capsys, "close the brain app", running=["1234"])


def test_a_folder_that_is_not_the_repo_is_refused(tmp_path, capsys):
    pip_calls = []
    code = update.main([], root=tmp_path, pip=pip_calls.append)
    assert code == 1
    assert pip_calls == []
    assert "git clone" in capsys.readouterr().out


def test_no_release_on_origin_is_reported(repos, capsys):
    git(repos.author, "push", "-q", "origin", f":refs/tags/{FIRST}", f":refs/tags/{SECOND}")
    before = repos.head()
    code, pip = run(repos)
    assert code == 1
    assert pip.calls == []
    assert repos.head() == before
    assert "no release" in capsys.readouterr().out


# -- updating -------------------------------------------------------------


def test_updates_to_the_newest_release_and_installs_it(repos):
    code, pip = run(repos)
    assert code == 0
    assert repos.head() == repos.new
    [(argv, installed_at)] = pip.calls
    assert installed_at == repos.new
    assert argv == [
        sys.executable, "-m", "pip", "install",
        "-e", str(repos.brain / "common"), "-e", str(repos.brain / "brain"),
    ]
    assert git(repos.brain, "rev-parse", "main") == repos.old  # the branch is left alone


def test_keeps_the_full_libraries_when_they_were_installed(repos):
    code, pip = run(repos, full=True)
    assert code == 0
    assert pip.calls[0][0][-1] == f"{repos.brain / 'brain'}[full]"


def test_uses_the_version_limits_a_release_ships(repos):
    limits = repos.author / "tools" / "robot" / "constraints.txt"
    commit(repos.author, "tools/robot/constraints.txt", "mcp<2\n")
    repos.release("v2026.03.01.1")
    code, pip = run(repos)
    assert code == 0 and limits.is_file()
    argv = pip.calls[0][0]
    assert argv[argv.index("-c") + 1] == str(repos.brain / "tools" / "robot" / "constraints.txt")


def test_versions_are_compared_as_numbers(repos):
    newest = commit(repos.author, "brain/pyproject.toml", "ten\n")
    repos.release("v2026.02.10.10")
    commit(repos.author, "brain/pyproject.toml", "nine\n")
    git(repos.author, "reset", "-q", "--hard", "HEAD~1")
    git(repos.author, "tag", "v2026.02.10.9", repos.new)
    git(repos.author, "push", "-q", "origin", "v2026.02.10.9")
    assert run(repos)[0] == 0
    assert repos.head() == newest


def test_a_tag_that_is_not_on_main_or_not_on_origin_is_ignored(repos):
    git(repos.author, "switch", "-qc", "side")
    commit(repos.author, "brain/pyproject.toml", "side\n")
    git(repos.author, "tag", "v2027.01.01.1")
    git(repos.author, "push", "-q", "origin", "side", "v2027.01.01.1")
    git(repos.brain, "tag", "v2028.01.01.1")  # made here, never pushed
    assert run(repos)[0] == 0
    assert repos.head() == repos.new


def test_a_release_checkout_can_be_updated_again(repos):
    assert run(repos)[0] == 0
    third = commit(repos.author, "brain/pyproject.toml", "three\n")
    repos.release("v2026.03.01.1")
    assert run(repos)[0] == 0
    assert repos.head() == third


def test_never_goes_back_from_a_main_that_is_ahead_of_the_release(repos, capsys):
    ahead = commit(repos.author, "brain/pyproject.toml", "three\n")
    git(repos.author, "push", "-q", "origin", "main")
    git(repos.brain, "pull", "-q", "--no-tags")
    code, pip = run(repos)
    assert code == 0
    assert (repos.head(), repos.branch()) == (ahead, "main")
    assert len(pip.calls) == 1
    assert "newer than" in capsys.readouterr().out


# -- undoing --------------------------------------------------------------


@pytest.mark.parametrize("failure", [1, KeyboardInterrupt(), OSError("no pip")])
def test_a_failed_install_goes_back_and_reinstalls(repos, capsys, failure):
    code, pip = run(repos, pip=Pip(repos, failure, 0))
    out = capsys.readouterr().out
    assert code == 1
    assert (repos.head(), repos.branch()) == (repos.old, "main")
    assert [installed_at for _, installed_at in pip.calls] == [repos.new, repos.old]
    assert "run the update again" in out


def test_a_failed_reinstall_says_which_command_to_run(repos, capsys):
    code, pip = run(repos, pip=Pip(repos, 1, 1))
    out = capsys.readouterr().out
    assert code == 1
    assert repos.head() == repos.old
    assert " ".join(pip.calls[1][0][1:4]) in out
    assert "by hand" in out


def test_going_back_from_a_release_checkout_returns_to_that_release(repos):
    git(repos.brain, "checkout", "-q", "--detach", FIRST)
    assert run(repos, pip=Pip(repos, 1, 0))[0] == 1
    assert (repos.head(), repos.branch()) == (repos.old, "HEAD")


# -- the machine ----------------------------------------------------------


@pytest.mark.parametrize("line", [
    r'C:\v\Scripts\python.exe -m milo_brain',
    '"C:\\Program Files\\Python\\python.exe" -m milo_brain --headless',
    r'C:\v\Scripts\milo-brain.exe',
    r'"C:\v\Scripts\python.exe" "C:\v\Scripts\milo-brain.exe"',
    r'python -m milo_brain.__main__',
])
def test_recognises_the_running_brain_app(line):
    assert update.is_brain_app(line)


@pytest.mark.parametrize("line", [
    r'C:\v\Scripts\python.exe -m milo_brain.update',
    r'python -m pytest brain/tests',
    r'code.exe --wait D:\work\milo-brain',
    r'python -m milo_bridge.main',
    "",
])
def test_other_programs_are_not_the_brain_app(line):
    assert not update.is_brain_app(line)


def test_runs_with_only_the_standard_library():
    # -S leaves every installed package off the path, as if one were missing.
    code = f"import sys; sys.path.insert(0, {str(BRAIN_DIR)!r}); import milo_brain.update"
    subprocess.run([sys.executable, "-I", "-S", "-c", code], check=True)
