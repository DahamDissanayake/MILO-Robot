"""``python -m milo_brain.update``: bring a brain computer to the latest release.

A brain computer may also be the one Milo is developed on, so this refuses to
start when the repo holds unfinished work, and it only ever moves the checkout
with a plain ``git checkout``. It never reads or writes ``~/.milo-brain``.

Standard library only, so that it still runs when a new library is missing.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable

_RELEASE_TAG = re.compile(r"v(\d{4})\.(\d{1,2})\.(\d{1,2})\.(\d+)")
_UNFINISHED = {
    "MERGE_HEAD": "merge",
    "rebase-merge": "rebase",
    "rebase-apply": "rebase",
    "CHERRY_PICK_HEAD": "cherry-pick",
    "REVERT_HEAD": "revert",
    "BISECT_LOG": "bisect",
}


class UpdateError(Exception):
    """The update cannot go on; the message says why."""


def say(message: str) -> None:
    print(f"milo-brain update: {message}", flush=True)


# -- git ----------------------------------------------------------------------


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root

    def call(self, *args: str) -> subprocess.CompletedProcess:
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
        }
        env["GIT_TERMINAL_PROMPT"] = "0"
        try:
            return subprocess.run(
                ["git", "-C", str(self.root), *args],
                capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
            )
        except OSError as exc:
            raise UpdateError(f"git could not be run: {exc}") from exc

    def git(self, *args: str) -> str:
        result = self.call(*args)
        if result.returncode != 0:
            detail = result.stderr.strip() or f"exit code {result.returncode}"
            raise UpdateError(f"git {args[0]} failed: {detail}")
        return result.stdout.rstrip("\n")

    def head(self) -> str:
        return self.git("rev-parse", "HEAD")

    def branch(self) -> str | None:
        """The checked out branch, or None for a detached checkout."""
        result = self.call("symbolic-ref", "--quiet", "--short", "HEAD")
        return result.stdout.strip() if result.returncode == 0 else None

    def is_ancestor(self, commit: str, of: str) -> bool:
        return self.call("merge-base", "--is-ancestor", commit, of).returncode == 0


def check_repo(root: Path) -> Repo:
    repo = Repo(root)
    top = repo.call("rev-parse", "--show-toplevel")
    if (
        not (root / "brain" / "pyproject.toml").is_file()
        or top.returncode != 0
        or Path(top.stdout.strip()).resolve() != root.resolve()
    ):
        raise UpdateError(
            f"{root} is not a git checkout of MILO-Robot. This command updates a brain "
            "installed with 'git clone' and 'pip install -e'."
        )
    return repo


def check_no_unfinished_work(repo: Repo) -> None:
    for marker, operation in _UNFINISHED.items():
        if (repo.root / repo.git("rev-parse", "--git-path", marker)).exists():
            raise UpdateError(f"a git {operation} is in progress. Finish or cancel it first.")

    # Asked for by name, because a git setting can hide new files.
    changed = repo.git("status", "--porcelain", "--untracked-files=normal").splitlines()
    if changed:
        shown = "\n".join(f"  {line[3:]}" for line in changed[:10])
        more = f"\n  and {len(changed) - 10} more" if len(changed) > 10 else ""
        raise UpdateError(
            f"the repo has changed files:\n{shown}{more}\nCommit and push them, or move them "
            "somewhere else, then run the update again."
        )

    branch = repo.branch()
    if branch is None:
        tags = repo.git("tag", "--points-at", "HEAD").split()
        if not any(map(_RELEASE_TAG.fullmatch, tags)):
            raise UpdateError(
                "the checked out commit is not a release. Run 'git switch main' first."
            )
    elif branch != "main":
        raise UpdateError(
            f"the branch {branch} is checked out, and only main or a release is updated. "
            "When you are done on it, run 'git switch main'."
        )

    branches = repo.git("for-each-ref", "--format=%(refname:short)", "refs/heads").split()
    unpushed = [
        name
        for name in ["HEAD", *branches]
        if repo.git("rev-list", "--count", name, "--not", "--remotes") != "0"
    ]
    if unpushed:
        raise UpdateError(
            f"there are commits that have not been pushed, on: {', '.join(unpushed)}. "
            "Push them first (or delete a branch you no longer need)."
        )


def latest_release(repo: Repo) -> tuple[str, str]:
    """Fetch, then give (tag, commit) of the newest release tag on origin/main."""
    repo.git("fetch", "--quiet", "--tags", "origin")
    # Asked of origin itself: a tag that exists only here is not a release.
    commits: dict[str, str] = {}
    for line in repo.git("ls-remote", "--tags", "origin").splitlines():
        commit, ref = line.split("\t")
        name = ref.removeprefix("refs/tags/")
        if name.endswith("^{}"):  # the commit an annotated tag points at
            commits[name[:-3]] = commit
        else:
            commits.setdefault(name, commit)
    releases = sorted(
        (match for match in map(_RELEASE_TAG.fullmatch, commits) if match),
        key=lambda match: tuple(map(int, match.groups())),
        reverse=True,
    )
    for match in releases:
        if repo.is_ancestor(commits[match[0]], "refs/remotes/origin/main"):
            return match[0], commits[match[0]]
    raise UpdateError("there is no release on origin/main yet, so there is nothing to update to.")


# -- the installed libraries and the running app ------------------------------


def has_full_libraries() -> bool:
    try:
        importlib.metadata.version("faster-whisper")
    except importlib.metadata.PackageNotFoundError:
        return False
    return True


def install_command(root: Path, full: bool) -> list[str]:
    argv = [sys.executable, "-m", "pip", "install"]
    constraints = root / "tools" / "robot" / "constraints.txt"
    if constraints.is_file():
        argv += ["-c", str(constraints)]
    brain = f"{root / 'brain'}[full]" if full else str(root / "brain")
    return [*argv, "-e", str(root / "common"), "-e", brain]


def is_brain_app(command_line: str) -> bool:
    words = [quoted or bare for quoted, bare in re.findall(r'"([^"]*)"|(\S+)', command_line)]
    for option, module in zip(words, words[1:]):
        if option == "-m" and module in ("milo_brain", "milo_brain.__main__"):
            return True
    names = [re.split(r"[\\/]", word)[-1].lower() for word in words[:2]]
    scripts = ("milo-brain", "milo-brain.exe", "milo-brain-script.py")
    if not names:
        return False
    return names[0] in scripts or (
        len(names) > 1 and names[0].startswith("python") and names[1] in scripts
    )


def running_brain_apps() -> list[str]:
    """Process ids of running brain apps. Only Windows locks files in use."""
    if os.name != "nt":
        return []
    query = (
        "Get-CimInstance Win32_Process | "
        'ForEach-Object { "$($_.ProcessId)`t$($_.CommandLine)" }'
    )
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", query],
            capture_output=True, text=True, errors="replace", timeout=60, check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise UpdateError(f"could not check whether the brain app is running: {exc}") from exc
    found = []
    for line in result.stdout.splitlines():
        pid, _, command_line = line.partition("\t")
        if is_brain_app(command_line):
            found.append(pid)
    return found


# -- the update ---------------------------------------------------------------


def _install(pip: Callable[[list[str]], int], argv: list[str]) -> str | None:
    """Run pip. Returns why it failed, or None."""
    try:
        code = pip(argv)
    except KeyboardInterrupt:
        return "it was interrupted"
    except OSError as exc:
        return str(exc)
    return None if code == 0 else f"pip ended with exit code {code}"


def _by_hand(argv: list[str]) -> str:
    return subprocess.list2cmdline(argv)


def update(repo: Repo, pip: Callable[[list[str]], int], full: bool) -> int:
    check_no_unfinished_work(repo)
    say("looking for the latest release")
    tag, commit = latest_release(repo)

    before = repo.head()
    return_to = repo.branch() or before
    move = before != commit
    if move and repo.is_ancestor(commit, before):
        say(f"this checkout is already newer than {tag}, so the code is left as it is")
        move = False
    if move:
        say(f"moving to {tag}")
        repo.git("checkout", "--quiet", "--no-overwrite-ignore", "--detach", commit)

    say("installing the libraries" + (", including the full AI libraries" if full else ""))
    argv = install_command(repo.root, full)
    problem = _install(pip, argv)
    if problem is None:
        say(f"done, {tag} is installed. Start the brain app again to use it.")
        return 0

    say(f"installing failed: {problem}")
    if not move:
        say(f"the code was not changed. Fix the error above, then run by hand: {_by_hand(argv)}")
        return 1

    say(f"going back to the version from before ({return_to[:12]})")
    try:
        repo.git("checkout", "--quiet", "--no-overwrite-ignore", return_to)
    except UpdateError as exc:
        say(f"{exc}\nRun by hand: git checkout {return_to}, then: {_by_hand(argv)}")
        return 1
    argv = install_command(repo.root, full)
    problem = _install(pip, argv)
    if problem:
        say(
            f"the code is back, but reinstalling failed: {problem}. Fix the error above, "
            f"then run by hand: {_by_hand(argv)}"
        )
    else:
        say("the earlier version is installed again. Fix the error above and run the update again.")
    return 1


def main(
    argv: list[str] | None = None,
    *,
    root: Path | None = None,
    pip: Callable[[list[str]], int] | None = None,
    has_full: Callable[[], bool] = has_full_libraries,
    running_brains: Callable[[], list[str]] = running_brain_apps,
) -> int:
    argparse.ArgumentParser(
        prog="python -m milo_brain.update",
        description="Update this brain computer to the latest release and install its libraries.",
    ).parse_args(argv)
    root = root or Path(__file__).resolve().parents[2]
    try:
        repo = check_repo(root)
        if running_brains():
            raise UpdateError("the brain app is running. Please close the brain app first.")
        if pip is None:
            if importlib.util.find_spec("pip") is None:
                raise UpdateError(f"pip is not installed for {sys.executable}.")
            pip = subprocess.call
        return update(repo, pip, has_full())
    except UpdateError as exc:
        say(str(exc))
        return 1
    except KeyboardInterrupt:
        say("interrupted. Run the update again.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
