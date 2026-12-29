#!/usr/bin/python3
"""milo-update: install a version of Milo next to the running one, with undo.

Layout under ``~/milo`` (made by ``install.sh``)::

    releases/<version>/   source and its own .venv
    current               symlink to the version the service runs
    previous              symlink to the version before it
    pending.json          a switch that has not passed its health check yet

A version is prepared completely before ``current`` moves. After the restart the
service, the dashboard and the brain port are checked, and ``current`` goes back
if they do not come up. ``pending.json`` covers a power cut in between: the
service runs ``milo-update --recover`` before it starts.

Standard library only, and no import of any Milo package, so that it still works
when the bridge is broken.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

try:
    import fcntl
except ImportError:  # Windows, where only the tests run
    fcntl = None
    import msvcrt

REPO_URL = "https://github.com/DahamDissanayake/MILO-Robot.git"
SERVICE = "milo-bridge"
# install.sh allows exactly this command through sudo.
RESTART = ["sudo", "-n", "/usr/bin/systemctl", "restart", SERVICE]
MARKER = ".milo-release.json"  # written last: a folder without it is unfinished
ROLLBACK_TEST = "rollback-test"

MIN_FREE_BYTES = 500 * 1024 * 1024
HEALTH_TIMEOUT = 180.0
ROLLBACK_TEST_TIMEOUT = 60.0
STABLE_SECONDS = 30.0
POLL_SECONDS = 2.0
BACKUPS_KEPT = 3

GIT_TIMEOUT = 600
PIP_TIMEOUT = 3600
COMMAND_TIMEOUT = 300

_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")
_RELEASE_TAG = re.compile(r"v(\d{4})\.(\d{1,2})\.(\d{1,2})\.(\d+)")
_IN_PROGRESS = ("preparing", "switching", "testing_rollback")


class UpdateError(Exception):
    """A step failed; the message is what gets recorded."""


def say(message: str) -> None:
    try:
        print(f"milo-update: {message}", flush=True)
    except OSError:  # the SSH session went away
        pass


def _run_command(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, errors="replace", **kwargs)


def _http_ok(url: str) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=10) as response:
            return response.status == 200
    except (OSError, http.client.HTTPException):
        return False


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5):
            return True
    except (OSError, OverflowError):
        return False


def _monotonic() -> float:
    import time

    return time.monotonic()


def _sleep(seconds: float) -> None:
    import time

    time.sleep(seconds)


@dataclass
class Probes:
    """How the updater looks at the machine, apart from running commands."""

    http_ok: Callable[[str], bool] = _http_ok
    port_open: Callable[[int], bool] = _port_open
    clock: Callable[[], float] = _monotonic
    sleep: Callable[[float], None] = _sleep
    free_bytes: Callable[[Path], int] = lambda path: shutil.disk_usage(path).free


# -- files ------------------------------------------------------------------


def _symlink(target: str, link: Path) -> None:
    os.symlink(target, link, target_is_directory=True)


def _readlink(link: Path) -> str:
    return os.readlink(link)


def _sync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def link_name(link: Path) -> str | None:
    """The version a ``current`` or ``previous`` link points at."""
    try:
        return Path(_readlink(link)).name
    except OSError:
        return None


def set_link(link: Path, name: str) -> None:
    """Point ``link`` at ``releases/<name>`` in one step."""
    temporary = link.parent / f".{link.name}.new"
    temporary.unlink(missing_ok=True)
    _symlink(os.path.join("releases", name), temporary)
    os.replace(temporary, link)
    _sync_directory(link.parent)


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    _sync_directory(path.parent)


def read_json(path: Path) -> dict:
    """The object in ``path``, or ``{}``. The content is never printed."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


class UpdateLock:
    """``with UpdateLock(root) as held``: held is False if another run has it."""

    def __init__(self, root: Path) -> None:
        self.path = root / "update.lock"
        self._handle = None

    def __enter__(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+")
        try:
            if fcntl:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            handle.close()
            return False
        self._handle = handle
        return True

    def __exit__(self, *exc) -> None:
        if self._handle is None:
            return
        if not fcntl:
            self._handle.seek(0)
            msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
        self._handle.close()
        self._handle = None


@contextlib.contextmanager
def _uninterruptible():
    """Ignore further signals while the previous version is being put back."""
    names = ("SIGINT", "SIGTERM", "SIGHUP")
    numbers = [getattr(signal, name) for name in names if hasattr(signal, name)]
    saved = {}
    with contextlib.suppress(ValueError):  # not the main thread
        for number in numbers:
            saved[number] = signal.signal(number, signal.SIG_IGN)
    try:
        yield
    finally:
        for number, handler in saved.items():
            signal.signal(number, handler)


def _describe(exc: BaseException) -> str:
    if isinstance(exc, UpdateError):
        return str(exc)
    if isinstance(exc, KeyboardInterrupt):
        return "the update was interrupted"
    return f"{type(exc).__name__}: {exc}"


class Updater:
    def __init__(
        self,
        root: Path | None = None,
        state_dir: Path | None = None,
        run=_run_command,
        probes: Probes | None = None,
        repo_url: str = REPO_URL,
    ) -> None:
        self.root = Path(root or Path.home() / "milo")
        self.state_dir = Path(state_dir or Path.home() / ".milo")
        self.releases = self.root / "releases"
        self.current = self.root / "current"
        self.previous = self.root / "previous"
        self.pending = self.root / "pending.json"
        self.work = self.root / "work"
        self.status_path = self.state_dir / "update-status.json"
        self._run = run
        self.probes = probes or Probes()
        self.repo_url = repo_url
        self._info: dict = {}

    # -- commands -----------------------------------------------------------

    def update(self, ref: str | None = None) -> int:
        """Install the newest release, or the branch ``ref``. 0 on success."""
        if ref is not None and (not _REF.fullmatch(ref) or ".." in ref):
            say(f"not a branch name: {ref!r}")
            return 1
        with UpdateLock(self.root) as held:
            if not held:
                say("another update is running")
                return 1
            self._info = {"ref": ref, "version": None, "started_at": _now()}
            prepared = None
            try:
                self._recover(restart=True)
                self._status("preparing")
                self._preflight()
                self._remove_unfinished()
                self._check_disk()
                prepared = self._prepare(ref)
                if prepared is None:
                    message = f"{self._info['version']} is already installed"
                    say(message)
                    self._status("succeeded", message)
                    return 0
                self._backup_memory()
                return 0 if self._switch(*prepared) else 1
            except BaseException as exc:
                if prepared and prepared[1] and link_name(self.current) != prepared[0]:
                    self._remove_release(prepared[0])
                self._status("failed", _describe(exc))
                say(f"update failed: {_describe(exc)}")
                return 1

    def test_rollback(self) -> int:
        """Switch to a version that cannot start and check the undo works."""
        with UpdateLock(self.root) as held:
            if not held:
                say("another update is running")
                return 1
            self._info = {"ref": None, "version": ROLLBACK_TEST, "started_at": _now()}
            try:
                self._recover(restart=True)
                self._status("testing_rollback")
                self._preflight()
                self._remove_unfinished()
                say("checking that Milo is healthy now")
                problem = self._check_health()
                if problem:
                    raise UpdateError(f"not testing, Milo is not healthy now: {problem}")
                return 0 if self._switch_to_broken_version() else 1
            except BaseException as exc:
                self._status("failed", _describe(exc))
                say(f"rollback test failed: {_describe(exc)}")
                return 1

    def recover(self) -> int:
        """Run by the service before it starts; never restarts anything."""
        with UpdateLock(self.root) as held:
            if held:  # otherwise the running update is the one restarting us
                self._info = {}
                self._recover(restart=False)
        return 0

    def show_status(self) -> int:
        current = link_name(self.current)
        previous = link_name(self.previous)
        print(f"Installed: {current or 'none (run install.sh)'}")
        print(f"Previous:  {previous if previous and previous != current else 'none'}")
        status = read_json(self.status_path)
        if not status:
            print("Last update: none")
            return 0
        state = status.get("state", "unknown")
        if state in _IN_PROGRESS:
            with UpdateLock(self.root) as held:
                state = "interrupted" if held else f"{state} (running now)"
        print(f"Last update: {state} {status.get('version') or ''} {status.get('updated_at') or ''}".rstrip())
        if status.get("message"):
            print(f"  {status['message']}")
        return 0

    # -- preparing ----------------------------------------------------------

    def _preflight(self) -> None:
        name = link_name(self.current)
        if not name or not (self.releases / name).is_dir():
            raise UpdateError(f"{self.current} is not set up: run tools/robot/install.sh first")
        exec_start = self._do(
            ["systemctl", "show", SERVICE, "--property=ExecStart", "--value"], "systemctl show"
        )
        if f"{self.root}/current/" not in exec_start:
            raise UpdateError(
                f"{SERVICE} does not run from {self.current}: run tools/robot/install.sh first"
            )

    def _check_disk(self) -> None:
        free = self.probes.free_bytes(self.root)
        if free < MIN_FREE_BYTES:
            raise UpdateError(
                f"not enough free disk space: {free // 2**20} MB free, "
                f"{MIN_FREE_BYTES // 2**20} MB needed"
            )

    def _prepare(self, ref: str | None) -> tuple[str, bool] | None:
        """Get the version ready to run. Returns (name, made by this run)."""
        shutil.rmtree(self.work, ignore_errors=True)
        self.work.mkdir(parents=True)
        try:
            repo = self.work / "repo.git"
            say("fetching from GitHub")
            self._do(
                ["git", "clone", "--bare", "--quiet", self.repo_url, str(repo)],
                "git clone",
                timeout=GIT_TIMEOUT,
            )
            name, commit = self._resolve(repo, ref)
            self._info["version"] = name
            if name == link_name(self.current):
                return None
            self._status("preparing")
            release = self.releases / name
            if read_json(release / MARKER).get("commit") == commit:
                say(f"{name} is already prepared")
                self._smoke_test(release)
                return name, False
            self._build(repo, release, name, commit, ref)
            return name, True
        finally:
            shutil.rmtree(self.work, ignore_errors=True)

    def _resolve(self, repo: Path, ref: str | None) -> tuple[str, str]:
        git = ["git", "--git-dir", str(repo)]

        def commit_of(full_ref: str) -> str:
            return self._do(
                [*git, "rev-parse", "--verify", "--quiet", f"{full_ref}^{{commit}}"],
                f"finding {full_ref}",
            ).strip()

        if ref is not None:
            commit = commit_of(f"refs/heads/{ref}")
            return f"{re.sub(r'[^A-Za-z0-9._-]+', '-', ref)}-{commit[:12]}", commit

        listed = self._do([*git, "tag", "--list", "v*"], "listing releases").split()
        releases = [match for match in map(_RELEASE_TAG.fullmatch, listed) if match]
        if not releases:
            raise UpdateError("there is no release yet: use --ref to install a branch")
        tag = max(releases, key=lambda match: tuple(map(int, match.groups())))[0]
        commit = commit_of(f"refs/tags/{tag}")
        self._do(
            [*git, "merge-base", "--is-ancestor", commit, "refs/heads/main"],
            f"refusing {tag}, which is not on main; checking it",
        )
        return tag, commit

    def _build(self, repo: Path, release: Path, name: str, commit: str, ref: str | None) -> None:
        if release.exists():
            shutil.rmtree(release)
        release.mkdir(parents=True)
        try:
            archive = self.work / "source.tar"
            self._do(
                ["git", "--git-dir", str(repo), "archive", "--format=tar",
                 f"--output={archive}", commit],
                "git archive",
            )
            self._do(["tar", "-xf", str(archive), "-C", str(release)], "unpacking")

            say(f"creating the Python environment for {name}")
            venv = release / ".venv"
            # picamera2 comes from apt, so the venv must see the system packages.
            self._do(
                [sys.executable, "-m", "venv", "--system-site-packages", str(venv)],
                "creating the venv",
            )
            say("installing libraries (this takes several minutes on the Pi)")
            # /tmp may be held in memory, which the Pi Zero cannot spare.
            temporary = release / ".tmp"
            temporary.mkdir()
            pip = [str(venv / "bin" / "python"), "-m", "pip", "install", "--no-cache-dir"]
            constraints = release / "tools" / "robot" / "constraints.txt"
            if constraints.is_file():
                pip += ["-c", str(constraints)]
            pip += ["-e", str(release / "common"), "-e", f"{release / 'bridge'}[pi]"]
            self._do(pip, "pip install", timeout=PIP_TIMEOUT, env={"TMPDIR": str(temporary)})
            shutil.rmtree(temporary, ignore_errors=True)

            self._smoke_test(release)
            if hasattr(os, "sync"):
                os.sync()  # on disk before anything points at it
            write_json(
                release / MARKER,
                {"version": name, "ref": ref, "commit": commit, "installed_at": _now()},
            )
        except BaseException:
            self._remove_release(release.name)
            raise

    def _smoke_test(self, release: Path) -> None:
        say("test importing the bridge")
        # -I keeps the current directory off the path: only the new venv counts.
        self._do(
            [str(release / ".venv" / "bin" / "python"), "-I", "-c", "import milo_bridge.main"],
            "import milo_bridge.main",
        )

    def _config(self) -> dict:
        return read_json(self.state_dir / "config.json")

    def _backup_memory(self) -> None:
        data_dir = Path(self._config().get("data_dir") or self.state_dir)
        graph = data_dir / "graph.db"
        if not graph.exists():
            return
        say("backing up Milo's memory")
        folder = data_dir / "backups"
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        destination = folder / f"pre-update-{stamp}-{self._info['version']}.db"
        partial = destination.with_suffix(".part")
        try:
            with contextlib.closing(sqlite3.connect(f"{graph.resolve().as_uri()}?mode=ro", uri=True)) as source:
                with contextlib.closing(sqlite3.connect(partial)) as target:
                    source.backup(target)
            os.replace(partial, destination)
        except (OSError, sqlite3.Error) as exc:
            partial.unlink(missing_ok=True)
            raise UpdateError(f"backing up the memory failed: {exc}") from exc
        for old in sorted(folder.glob("pre-update-*.db"))[:-BACKUPS_KEPT]:
            old.unlink(missing_ok=True)

    # -- switching ----------------------------------------------------------

    def _switch(self, name: str, made: bool) -> bool:
        fallback = link_name(self.current)
        self._status("switching")
        say(f"switching from {fallback} to {name}")
        write_json(self.pending, {"target": name, "fallback": fallback})
        try:
            set_link(self.current, name)
            self._restart()
            say("checking that Milo came up (up to 3 minutes)")
            problem = self._check_health()
        except BaseException as exc:
            problem = _describe(exc)

        if problem is None:
            set_link(self.previous, fallback)
            self.pending.unlink()
            self._prune()
            self._status("succeeded", f"updated from {fallback} to {name}")
            say(f"{name} is running")
            return True

        say(f"{name} did not come up: {problem}")
        undo_problem = self._switch_back(fallback)
        # Not while current still points at it: there would be nothing to run.
        if made and link_name(self.current) != name:
            self._remove_release(name)
        if undo_problem:
            self._status("rollback_failed", f"{problem}; after going back to {fallback}: {undo_problem}")
            say(f"went back to {fallback}, but it is not healthy: {undo_problem}")
        else:
            self._status("rolled_back", f"{problem}; went back to {fallback}")
            say(f"went back to {fallback}")
        return False

    def _switch_back(self, fallback: str) -> str | None:
        """Run ``fallback`` again. Returns why it is not healthy, or None."""
        with _uninterruptible():
            try:
                set_link(self.current, fallback)
                # Only now: until the link is back, --recover must still undo it.
                self.pending.unlink(missing_ok=True)
                self._restart()
                return self._check_health()
            except Exception as exc:
                return _describe(exc)

    def _switch_to_broken_version(self) -> bool:
        fallback = link_name(self.current)
        python = self.releases / ROLLBACK_TEST / ".venv" / "bin" / "python"
        try:
            python.parent.mkdir(parents=True, exist_ok=True)
            python.write_text("#!/bin/sh\nexit 1\n")
            python.chmod(0o755)
            write_json(self.pending, {"target": ROLLBACK_TEST, "fallback": fallback})
            say("switching to a version that cannot start")
            try:
                set_link(self.current, ROLLBACK_TEST)
                self._restart()
                problem = self._check_health(ROLLBACK_TEST_TIMEOUT)
            finally:
                say(f"going back to {fallback}")
                undo_problem = self._switch_back(fallback)
        finally:
            if link_name(self.current) != ROLLBACK_TEST:
                self._remove_release(ROLLBACK_TEST)

        if undo_problem:
            self._status("rollback_failed", f"{fallback} is not healthy after the test: {undo_problem}")
            say(f"FAILED: {fallback} is not healthy: {undo_problem}")
        elif problem is None:
            self._status("failed", "the broken version passed the health check")
            say("FAILED: the broken version passed the health check")
        else:
            self._status("rollback_test_passed", f"noticed: {problem}; {fallback} is running again")
            say(f"the undo works: {fallback} is running again")
            return True
        return False

    def _recover(self, restart: bool) -> None:
        """Undo a switch that was cut off before its health check finished."""
        if not self.pending.exists():
            return
        pending = read_json(self.pending)
        target, fallback = pending.get("target"), pending.get("fallback")
        undo = (
            bool(fallback)
            and link_name(self.current) == target
            and (self.releases / str(fallback)).is_dir()
        )
        if undo:
            say(f"the switch to {target} was never checked, going back to {fallback}")
            set_link(self.current, fallback)
        self.pending.unlink(missing_ok=True)
        if undo:
            info, self._info = self._info, {"version": target}
            self._status(
                "rolled_back", f"interrupted before {target} was checked; went back to {fallback}"
            )
            self._info = info
            if restart:
                self._restart()

    def _restart(self) -> None:
        self._do(list(RESTART), "restart")

    def _service_state(self) -> dict[str, str]:
        output = self._do(
            ["systemctl", "show", SERVICE, "--property=ActiveState,NRestarts,MainPID"],
            "systemctl show",
        )
        return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)

    def _check_health(self, timeout: float = HEALTH_TIMEOUT) -> str | None:
        """None once everything has been up for 30 seconds, else what was not."""
        config = self._config()
        brain_port = config.get("robot_ws_port", 8765)
        web_ports = []
        if config.get("web_enabled", True):
            web_ports = list(dict.fromkeys([config.get("web_port", 80), 80, 8080]))
        start = self.probes.clock()
        stable_since = None
        process = None
        reason = "the health check did not finish"
        while True:
            state = self._service_state()
            now = self.probes.clock()
            seen = (state.get("MainPID"), state.get("NRestarts"))
            problem = None
            if state.get("ActiveState") != "active":
                problem = (
                    f"the service did not stay up (state {state.get('ActiveState')}, "
                    f"{state.get('NRestarts')} restarts)"
                )
            elif web_ports and not any(
                self.probes.http_ok(f"http://127.0.0.1:{port}/login") for port in web_ports
            ):
                problem = "the dashboard did not answer on /login"
            elif not self.probes.port_open(brain_port):
                problem = f"the brain port {brain_port} did not accept a connection"

            if problem:
                reason, stable_since = problem, None
            elif stable_since is None or seen != process:
                if stable_since is not None:
                    reason = "the service restarted during the check"
                stable_since = now
            process = seen

            if stable_since is not None and now - stable_since >= STABLE_SECONDS:
                return None
            # A start that came right at the limit still gets its 30 seconds.
            limit = timeout if stable_since is None else timeout + STABLE_SECONDS
            if now - start >= limit:
                return reason
            self.probes.sleep(POLL_SECONDS)

    # -- housekeeping -------------------------------------------------------

    def _kept(self) -> set[str | None]:
        return {link_name(self.current), link_name(self.previous)}

    def _remove_release(self, name: str) -> None:
        # rmtree removes a symlink inside (the old venv) without following it.
        shutil.rmtree(self.releases / name, ignore_errors=True)

    def _remove_unfinished(self) -> None:
        if not self.releases.is_dir():
            return
        for folder in self.releases.iterdir():
            if folder.name not in self._kept() and not (folder / MARKER).exists():
                self._remove_release(folder.name)

    def _prune(self) -> None:
        for folder in self.releases.iterdir():
            if folder.name not in self._kept():
                self._remove_release(folder.name)

    def _do(
        self,
        argv: list[str],
        what: str,
        timeout: int = COMMAND_TIMEOUT,
        env: dict[str, str] | None = None,
    ) -> str:
        environment = {
            key: value
            for key, value in os.environ.items()
            if key not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")
        }
        environment["GIT_TERMINAL_PROMPT"] = "0"
        environment.update(env or {})
        try:
            result = self._run(argv, env=environment, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise UpdateError(f"{what} failed: {exc}") from exc
        if result.returncode != 0:
            lines = (result.stderr or result.stdout or "").strip().splitlines()
            detail = " | ".join(lines[-5:]) or f"exit code {result.returncode}"
            raise UpdateError(f"{what} failed: {detail}")
        return result.stdout or ""

    def _status(self, state: str, message: str = "") -> None:
        data = {"state": state, "message": message, "updated_at": _now(), **self._info}
        try:
            write_json(self.status_path, data)
        except OSError as exc:  # a full disk must not stop the undo
            say(f"could not write {self.status_path}: {exc}")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _interrupt(signum, frame) -> None:
    raise KeyboardInterrupt


def main(argv: list[str] | None = None, updater: Updater | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="milo-update", description="Update Milo, and go back if the new version does not start."
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--ref", help="install this branch instead of the latest release")
    group.add_argument("--status", action="store_true", help="show the installed versions")
    group.add_argument("--test-rollback", action="store_true", help="prove that the undo works")
    group.add_argument("--recover", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if updater is None:
        if getattr(os, "geteuid", lambda: 1)() == 0:
            say("do not run as root or with sudo; run it as the user that runs Milo")
            return 1
        for name in ("SIGTERM", "SIGHUP"):
            # Leave a signal alone that nohup already ignores.
            if hasattr(signal, name) and signal.getsignal(getattr(signal, name)) != signal.SIG_IGN:
                signal.signal(getattr(signal, name), _interrupt)
        updater = Updater()

    if args.status:
        return updater.show_status()
    if args.recover:
        return updater.recover()
    if args.test_rollback:
        return updater.test_rollback()
    return updater.update(args.ref)


if __name__ == "__main__":
    sys.exit(main())
