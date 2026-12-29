"""The dashboard's Update button: find new releases, make Milo safe, start the updater.

The bridge never installs anything itself, because installing restarts the
bridge. It writes an empty request file; the ``milo-update.path`` unit that
``tools/robot/install.sh`` sets up sees it and runs ``milo-update`` in its own
service. The request carries no version or command: the updater always picks the
latest release itself. Progress and results come from the updater's
``update-status.json``.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import aiohttp

try:
    import fcntl
except ImportError:  # Windows, where only development and the tests run
    fcntl = None
    import msvcrt

from .webapp.control import SAFE_MODE_ERROR
from .webapp.motion import MotionService

log = logging.getLogger(__name__)

# Every tag, in one unpaged answer. tools/robot/milo_update.py installs the
# highest one of this form.
TAGS_URL = "https://api.github.com/repos/DahamDissanayake/MILO-Robot/git/matching-refs/tags/v"
_RELEASE_TAG = re.compile(r"v(\d{4})\.(\d{1,2})\.(\d{1,2})\.(\d+)")
_IN_PROGRESS = ("preparing", "switching", "testing_rollback")

CHECK_EVERY_S = 3600.0
FETCH_TIMEOUT_S = 5.0
POLL_S = 1.0
START_TIMEOUT_S = 60.0
# A little longer than milo-update.service's TimeoutStartSec, so systemd stops a
# stalled updater before Milo takes its motion commands back.
LIMIT_S = 95 * 60.0

NO_CHECK = "could not check for updates: no internet, or GitHub did not answer"


async def fetch_tags(url: str = TAGS_URL) -> list[str]:
    """The release tag names on GitHub. Nothing about this robot is sent."""
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=FETCH_TIMEOUT_S),
        headers={"User-Agent": "milo-dashboard", "Accept": "application/vnd.github+json"},
    ) as session:
        async with session.get(url, raise_for_status=True) as response:
            refs = await response.json()
    return [ref["ref"].removeprefix("refs/tags/") for ref in refs]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _release_number(name: str | None) -> tuple[int, ...] | None:
    match = _RELEASE_TAG.fullmatch(name or "")
    return tuple(map(int, match.groups())) if match else None


def _is_newer(latest: str | None, installed: str | None) -> bool:
    if latest is None or installed is None:
        return False
    current = _release_number(installed)
    # "legacy" or a test branch is not a release, so the latest one replaces it.
    return current is None or _release_number(latest) > current


@dataclass
class UpdaterHost:
    """Where milo-update lives on this machine, and how releases are looked up."""

    root: Path
    state_dir: Path
    command: Path
    path_unit: Path
    fetch_tags: Callable[[], Awaitable[list[str]]] = fetch_tags
    installed: Callable[[], str | None] | None = None

    @classmethod
    def default(cls) -> "UpdaterHost":
        return cls(
            root=Path.home() / "milo",
            state_dir=Path.home() / ".milo",
            command=Path("/usr/local/bin/milo-update"),
            path_unit=Path("/etc/systemd/system/milo-update.path"),
        )

    @property
    def request_path(self) -> Path:
        # milo-update.path watches exactly this file.
        return self.state_dir / "update-request"

    def installed_version(self) -> str | None:
        if self.installed is not None:
            return self.installed()
        try:
            return Path(os.readlink(self.root / "current")).name
        except OSError:
            return None

    def is_installed(self) -> bool:
        return self.command.is_file() and self.path_unit.is_file()

    def status(self) -> dict:
        try:
            data = json.loads((self.state_dir / "update-status.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def updater_running(self) -> bool:
        """milo-update holds ``update.lock`` from start to finish, whoever ran it."""
        try:
            with open(self.root / "update.lock", "r+") as handle:
                try:
                    if fcntl:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    else:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    return True
                if not fcntl:  # closing the file is enough for flock
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:  # no updater has ever run here
            pass
        return False

    def progress(self) -> dict:
        """The status, as interrupted if it says running and no updater is."""
        status = self.status()
        if status.get("state") not in _IN_PROGRESS or self.updater_running():
            return status
        # It may have written its result and exited since the status was read.
        status = self.status()
        if status.get("state") in _IN_PROGRESS:
            status["state"] = "interrupted"
        return status

    def discard_request(self) -> None:
        """A request nobody picked up must not start an update later."""
        with contextlib.suppress(OSError):
            self.request_path.unlink()


class UpdateService:
    """Runs one update: safe mode, lie down, message, request, wait.

    Safe mode ends when the updater reports a result without having restarted
    the bridge (a restart ends it by itself), when the updater does not start or
    stops part way, or after ``limit_s`` at the latest.
    """

    def __init__(
        self,
        deps,
        host: UpdaterHost | None = None,
        on_change: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        poll_s: float = POLL_S,
        start_timeout_s: float = START_TIMEOUT_S,
        limit_s: float = LIMIT_S,
    ):
        self._deps = deps
        self.host = host or deps.updater_host or UpdaterHost.default()
        self._on_change = on_change
        self._clock = clock
        self._poll_s = poll_s
        self._start_timeout_s = start_timeout_s
        self._limit_s = limit_s
        self._task: asyncio.Task | None = None
        self._phase = "idle"
        self._error: str | None = None
        self._check: tuple[float, str | None, str | None] | None = None
        self._check_lock = asyncio.Lock()

    # -- what the dashboard shows -------------------------------------------
    async def latest_release(self) -> tuple[str | None, str | None]:
        """(tag, why there is none). GitHub is asked at most once an hour."""
        async with self._check_lock:
            if self._check is None or self._clock() - self._check[0] >= CHECK_EVERY_S:
                latest, error = None, None
                try:
                    tags = [t for t in await self.host.fetch_tags() if _release_number(t)]
                    latest = max(tags, key=_release_number, default=None)
                    if latest is None:
                        error = "there is no release yet"
                except Exception as exc:
                    log.info("release check failed: %s: %s", type(exc).__name__, exc)
                    error = NO_CHECK
                self._check = (self._clock(), latest, error)
            return self._check[1], self._check[2]

    def last_result(self) -> dict | None:
        status = self.host.progress()
        if not status:
            return None
        return {key: status.get(key) for key in ("state", "message", "version", "updated_at")}

    async def info(self) -> dict:
        latest, check_error = await self.latest_release()
        installed = self.host.installed_version()
        broker = self._deps.broker
        return {
            "installed": installed,
            "latest": latest,
            "available": _is_newer(latest, installed),
            "check_error": check_error,
            "updater_installed": self.host.is_installed(),
            "safe_mode": bool(broker and broker.safe_mode),
            "phase": self._phase,
            "error": self._error,
            "last": self.last_result(),
        }

    # -- starting -----------------------------------------------------------
    def _refusal(self, client_id: str) -> str | None:
        broker = self._deps.broker
        if broker is not None and broker.safe_mode:
            return SAFE_MODE_ERROR
        if broker is None or not broker.is_web_controller(client_id):
            return "not-controlling"
        return None

    async def start(self, client_id: str, confirm: bool) -> dict:
        if error := self._refusal(client_id):
            return {"error": error}
        if not confirm:
            return {"error": "not-confirmed"}
        if not self.host.is_installed():
            return {"error": "updater-not-installed"}
        last = self.last_result()
        if last and last["state"] in _IN_PROGRESS:
            return {"error": "update-running"}
        latest, check_error = await self.latest_release()
        if latest is None:
            return {"error": check_error}
        if not _is_newer(latest, self.host.installed_version()):
            return {"error": "no-update"}
        # Control may have changed hands while GitHub was answering.
        if error := self._refusal(client_id):
            return {"error": error}
        self._error = None
        self._phase = "lying_down"
        self._deps.broker.enter_safe_mode()
        self._changed()
        self._task = asyncio.ensure_future(self._run())
        return {"ok": True}

    async def _run(self) -> None:
        try:
            async with asyncio.timeout(self._limit_s):
                await self._make_safe()
                before = self.host.status()
                self.host.state_dir.mkdir(parents=True, exist_ok=True)
                self.host.request_path.write_text("")
                self._phase = "updating"
                await self._wait_for_result(before)
        except TimeoutError:
            self._error = "the update took too long, so Milo left safe mode"
        except Exception as exc:
            log.exception("update failed")
            self._error = f"could not start the update: {type(exc).__name__}: {exc}"
        if self._error:
            log.warning("%s", self._error)
        await self._leave_safe_mode()

    async def _make_safe(self) -> None:
        await MotionService(self._deps).stop()
        server = self._deps.robot_server
        if server is not None and server.pairing.current_pin is not None:
            await server.pairing.exit_pairing_mode()  # the PIN owns the display
        if self._deps.sleep is not None:
            # Returns once Milo has finished lying down and gone limp.
            await self._deps.sleep.ensure_asleep()
        await self._deps.display.show_message("UPDATING", "do not switch off")

    async def _wait_for_result(self, before: dict) -> None:
        asked = self._clock()
        started = False
        while True:
            status = self.host.status()
            if status and status != before:
                started = True
                state = self.host.progress().get("state")
                if state == "interrupted":
                    self._error = "the updater stopped before it finished"
                if state not in _IN_PROGRESS:
                    return
            if not started and self._clock() - asked >= self._start_timeout_s:
                self._error = "the updater did not start"
                return
            await asyncio.sleep(self._poll_s)

    async def _leave_safe_mode(self) -> None:
        self.host.discard_request()
        self._phase = "idle"
        self._deps.broker.leave_safe_mode()
        self._changed()
        if self._deps.sleep is not None:
            await self._deps.sleep.refresh_face()  # take the message down

    def _changed(self) -> None:
        if self._on_change is not None:
            self._on_change()

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
