"""The update button: version check, safe mode around milo-update, its API."""
import asyncio
import contextlib
import importlib.util
import json
import sys
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestServer

from milo_bridge import update
from milo_bridge.sleep import SleepController
from milo_bridge.webapp.control import ControlBroker

from .client_helpers import authed_client
from .fakes import FakeRobotServer, make_deps, make_updater_host

OLD = "v2026.12.01.1"
NEW = "v2026.12.29.2"


def _load_updater():
    """The real tools/robot/milo_update.py, so both sides use the same lock."""
    path = Path(__file__).resolve().parents[3] / "tools" / "robot" / "milo_update.py"
    spec = importlib.util.spec_from_file_location("milo_update_under_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses looks the module up
    spec.loader.exec_module(module)
    return module


milo_update = _load_updater()


@contextlib.contextmanager
def _updater_running(robot):
    """What a live milo-update holds from start to finish."""
    with milo_update.UpdateLock(robot.host.root) as held:
        assert held
        yield


class Robot:
    """Fake hardware that records, in order, what happens to it."""

    def __init__(self, tmp_path, installed=OLD, tags=(OLD, NEW), events=None):
        self.events = []
        events = self.events
        self.host = make_updater_host(tmp_path, installed=installed, tags=tags)
        self.deps = make_deps(broker=ControlBroker(), updater_host=self.host)

        class Runner:
            is_running = False

            def abort(self):
                events.append("abort")

            async def run(self, name, cycles=2, show_face=True):
                events.append(name)
                return True

        class Display:
            async def set_face(self, name, mode=None):
                events.append(f"face:{name}")

            async def show_message(self, *lines):
                request = self.request_file
                events.append("message:requested" if request.exists() else "message")

            def start_idle(self):
                pass

            def stop_idle(self):
                pass

        self.deps.runner = Runner()
        self.deps.display = Display()
        self.deps.display.request_file = self.host.request_path
        self.deps.servos.relax = lambda: events.append("relax")
        self.deps.sleep = SleepController(
            self.deps.runner, self.deps.display, servos=self.deps.servos,
            pin_showing=lambda: self.deps.broker.safe_mode,
        )
        self.now = 1000.0

    def status(self, state, message="", version=NEW, updated_at="2026-12-29T10:00:00+00:00"):
        self.host.state_dir.mkdir(parents=True, exist_ok=True)
        (self.host.state_dir / "update-status.json").write_text(json.dumps({
            "state": state, "message": message, "version": version,
            "updated_at": updated_at, "started_at": updated_at,
        }))

    def service(self, **kwargs) -> update.UpdateService:
        kwargs.setdefault("poll_s", 0.005)
        return update.UpdateService(self.deps, clock=lambda: self.now, **kwargs)


async def _until(condition, timeout=2.0):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.005)


async def _started(robot, **kwargs):
    """A service with control held, an update pressed and the request written."""
    robot.deps.broker.acquire_web("c1")
    service = robot.service(**kwargs)
    assert await service.start("c1", confirm=True) == {"ok": True}
    await _until(robot.host.request_path.exists)
    return service


# -- what the dashboard shows ------------------------------------------------

async def test_shows_the_installed_and_latest_versions(tmp_path):
    data = await Robot(tmp_path).service().info()
    assert data["installed"] == OLD
    assert data["latest"] == NEW
    assert data["available"] is True
    assert data["updater_installed"] is True
    assert data["check_error"] is None
    assert data["safe_mode"] is False
    assert data["last"] is None


async def test_no_update_when_the_latest_is_installed(tmp_path):
    data = await Robot(tmp_path, installed=NEW).service().info()
    assert data["available"] is False


async def test_releases_are_compared_as_numbers(tmp_path):
    tags = ("v2026.12.29.9", "v2026.12.29.10", "v2026.9.30.1", "nightly")
    data = await Robot(tmp_path, installed="v2026.12.29.9", tags=tags).service().info()
    assert data["latest"] == "v2026.12.29.10"
    assert data["available"] is True


async def test_a_version_that_is_not_a_release_can_be_updated(tmp_path):
    data = await Robot(tmp_path, installed="legacy").service().info()
    assert data["available"] is True


async def test_without_internet_the_rest_still_works(tmp_path):
    robot = Robot(tmp_path)

    async def offline():
        raise OSError("no route to host")

    robot.host.fetch_tags = offline
    data = await robot.service().info()
    assert data["installed"] == OLD
    assert data["latest"] is None
    assert data["available"] is False
    assert "internet" in data["check_error"]


async def test_without_the_updater_it_says_so_and_refuses(tmp_path):
    robot = Robot(tmp_path)
    robot.host.path_unit.unlink()  # an install from before the button existed
    robot.deps.broker.acquire_web("c1")
    service = robot.service()
    assert (await service.info())["updater_installed"] is False
    assert await service.start("c1", confirm=True) == {"error": "updater-not-installed"}
    assert robot.deps.broker.safe_mode is False


async def test_github_is_asked_at_most_once_an_hour(tmp_path):
    robot = Robot(tmp_path)
    calls = []

    async def fetch():
        calls.append(1)
        return [NEW]

    robot.host.fetch_tags = fetch
    service = robot.service()
    await asyncio.gather(service.info(), service.info())
    robot.now += 3599
    await service.info()
    assert len(calls) == 1
    robot.now += 2
    await service.info()
    assert len(calls) == 2


async def test_the_release_check_sends_nothing_about_the_robot():
    seen = {}

    async def tags(request):
        seen["headers"] = dict(request.headers)
        seen["query"] = request.query_string
        return web.json_response([{"ref": f"refs/tags/{OLD}"}, {"ref": f"refs/tags/{NEW}"}])

    app = web.Application()
    app.router.add_get("/tags", tags)
    async with TestServer(app) as server:
        assert await update.fetch_tags(str(server.make_url("/tags"))) == [OLD, NEW]
    assert seen["headers"]["User-Agent"] == "milo-dashboard"
    assert not {"Cookie", "Authorization"} & set(seen["headers"])
    assert seen["query"] == ""
    assert update.TAGS_URL.startswith("https://api.github.com/repos/DahamDissanayake/MILO-Robot/")


# -- starting ----------------------------------------------------------------

async def test_only_the_controlling_browser_can_start(tmp_path):
    robot = Robot(tmp_path)
    service = robot.service()
    assert await service.start("c1", confirm=True) == {"error": "not-controlling"}
    robot.deps.broker.acquire_web("c2")
    assert await service.start("c1", confirm=True) == {"error": "not-controlling"}
    assert robot.deps.broker.safe_mode is False
    assert not robot.host.request_path.exists()


async def test_start_must_be_confirmed(tmp_path):
    robot = Robot(tmp_path)
    robot.deps.broker.acquire_web("c1")
    assert await robot.service().start("c1", confirm=False) == {"error": "not-confirmed"}
    assert robot.deps.broker.safe_mode is False


async def test_start_needs_an_available_update(tmp_path):
    robot = Robot(tmp_path, installed=NEW)
    robot.deps.broker.acquire_web("c1")
    assert await robot.service().start("c1", confirm=True) == {"error": "no-update"}
    assert robot.deps.broker.safe_mode is False


async def test_start_stops_lies_down_and_shows_the_message_before_requesting(tmp_path):
    robot = Robot(tmp_path)
    robot.deps.gait.vel = (1.0, 0.0, 0.0)
    service = await _started(robot)
    try:
        assert robot.deps.broker.safe_mode is True
        assert robot.deps.gait.vel == (0.0, 0.0, 0.0)
        events = robot.events
        assert events.index("abort") < events.index("rest") < events.index("relax")
        # The message is up, and was drawn before the request existed.
        assert events.index("relax") < events.index("message")
        assert "message:requested" not in events
    finally:
        await service.close()


async def test_the_request_carries_no_version_or_command(tmp_path):
    robot = Robot(tmp_path)
    service = await _started(robot)
    try:
        assert robot.host.request_path.read_text() == ""
    finally:
        await service.close()


async def test_a_second_press_is_refused(tmp_path):
    robot = Robot(tmp_path)
    service = await _started(robot)
    try:
        assert await service.start("c1", confirm=True) == {"error": "safe-mode-updating"}
    finally:
        await service.close()


async def test_start_is_refused_while_an_update_is_already_running(tmp_path):
    robot = Robot(tmp_path)
    robot.status("preparing", updated_at=update.now_iso())
    robot.deps.broker.acquire_web("c1")
    with _updater_running(robot):
        service = robot.service()
        assert (await service.info())["last"]["state"] == "preparing"
        assert await service.start("c1", confirm=True) == {"error": "update-running"}


async def test_an_update_whose_updater_is_gone_is_shown_as_interrupted(tmp_path):
    # A power cut, the reboot slider or a killed updater leaves "preparing" behind.
    robot = Robot(tmp_path)
    robot.status("preparing", updated_at=update.now_iso())
    with _updater_running(robot):
        pass  # it ran once, so the lock file is there
    robot.deps.broker.acquire_web("c1")
    service = robot.service()
    assert (await service.info())["last"]["state"] == "interrupted"
    assert await service.start("c1", confirm=True) == {"ok": True}
    await service.close()


async def test_a_result_written_as_the_updater_exits_is_not_called_interrupted(tmp_path):
    robot = Robot(tmp_path)
    robot.status("preparing")
    read = robot.host.status
    reads = []

    def status():
        data = read()
        if not reads:  # the updater finishes just after this first read
            robot.status("failed", "no space")
        reads.append(1)
        return data

    robot.host.status = status
    assert robot.service().last_result()["state"] == "failed"


# -- leaving safe mode -------------------------------------------------------

async def test_a_failure_before_switching_leaves_safe_mode_and_shows_why(tmp_path):
    robot = Robot(tmp_path)
    changes = []
    service = await _started(robot, on_change=lambda: changes.append(robot.deps.broker.owner))
    with _updater_running(robot):
        robot.status("preparing")
        await asyncio.sleep(0.02)
        assert robot.deps.broker.safe_mode is True
        robot.status("failed", "not enough free disk space")
    await _until(lambda: not robot.deps.broker.safe_mode)
    await _until(lambda: "face:sleepy" in robot.events[robot.events.index("message"):])
    data = await service.info()
    assert data["last"] == {
        "state": "failed", "message": "not enough free disk space", "version": NEW,
        "updated_at": "2026-12-29T10:00:00+00:00",
    }
    assert data["phase"] == "idle"
    assert changes == ["safe", "none"]
    await service.close()


async def test_the_status_of_an_earlier_run_is_ignored(tmp_path):
    robot = Robot(tmp_path)
    robot.status("failed", "last week's problem", updated_at="2026-12-20T00:00:00+00:00")
    service = await _started(robot)
    await asyncio.sleep(0.03)
    assert robot.deps.broker.safe_mode is True
    await service.close()


async def test_nothing_to_install_leaves_safe_mode(tmp_path):
    robot = Robot(tmp_path)
    service = await _started(robot)
    robot.status("succeeded", f"{NEW} is already installed")
    await _until(lambda: not robot.deps.broker.safe_mode)
    await service.close()


async def test_an_updater_that_never_starts_does_not_leave_milo_stuck(tmp_path):
    robot = Robot(tmp_path)
    service = await _started(robot, start_timeout_s=60)
    robot.now += 61
    await _until(lambda: not robot.deps.broker.safe_mode)
    assert not robot.host.request_path.exists()  # it must not run later by itself
    assert "did not start" in (await service.info())["error"]
    await service.close()


async def test_a_stalled_update_does_not_leave_milo_stuck(tmp_path):
    robot = Robot(tmp_path)
    service = await _started(robot, limit_s=0.2)
    with _updater_running(robot):
        robot.status("preparing")
        await _until(lambda: not robot.deps.broker.safe_mode)
    assert "too long" in (await service.info())["error"]
    await service.close()


async def test_an_updater_killed_part_way_does_not_leave_milo_stuck(tmp_path):
    robot = Robot(tmp_path)
    service = await _started(robot)
    with _updater_running(robot):
        robot.status("preparing")
        await asyncio.sleep(0.02)
        assert robot.deps.broker.safe_mode is True
    await _until(lambda: not robot.deps.broker.safe_mode)
    data = await service.info()
    assert data["last"]["state"] == "interrupted"
    assert "stopped before it finished" in data["error"]
    await service.close()


async def test_an_error_while_requesting_leaves_safe_mode(tmp_path):
    robot = Robot(tmp_path)
    robot.host.request_path.mkdir(parents=True)  # writing the file will fail
    robot.deps.broker.acquire_web("c1")
    service = robot.service()
    assert await service.start("c1", confirm=True) == {"ok": True}
    await _until(lambda: not robot.deps.broker.safe_mode)
    assert (await service.info())["error"]
    await service.close()


async def test_pairing_mode_ends_so_the_message_can_be_shown(tmp_path):
    robot = Robot(tmp_path)
    server = FakeRobotServer()
    await server.pairing.enter_pairing_mode()
    robot.deps.robot_server = server
    service = await _started(robot)
    assert server.pairing.current_pin is None
    await service.close()


# -- the API -----------------------------------------------------------------

async def test_the_api_reports_and_starts_an_update(tmp_path):
    robot = Robot(tmp_path)
    client = await authed_client(robot.deps)
    try:
        ws = await client.ws_connect("/ws")
        client_id = (await ws.receive_json())["id"]
        data = await (await client.get("/api/update")).json()
        assert data["latest"] == NEW and data["available"] is True

        body = {"client": client_id, "confirm": True, "version": "evil; rm -rf /"}
        assert await (await client.post("/api/update/start", json=body)).json() == {
            "error": "not-controlling"}
        await ws.send_json({"t": "control", "take": True})
        await ws.receive_json()
        assert await (await client.post("/api/update/start", json=body)).json() == {"ok": True}
        owner = await asyncio.wait_for(ws.receive_json(), 2)
        assert owner == {"t": "control", "owner": "safe", "you": False}
        await _until(robot.host.request_path.exists)
        assert robot.host.request_path.read_text() == ""
    finally:
        await client.close()


async def test_the_api_needs_a_login(tmp_path):
    client = await authed_client(Robot(tmp_path).deps)
    try:
        client.session.cookie_jar.clear()
        assert (await client.get("/api/update")).status == 401
        assert (await client.post("/api/update/start", json={})).status == 401
    finally:
        await client.close()


async def test_a_restarted_bridge_is_out_of_safe_mode_and_drops_a_stale_request(tmp_path):
    robot = Robot(tmp_path)
    robot.host.request_path.parent.mkdir(parents=True, exist_ok=True)
    robot.host.request_path.write_text("")
    robot.status("switching", updated_at=update.now_iso())
    with _updater_running(robot):  # still checking the new version
        client = await authed_client(robot.deps)
        try:
            assert not robot.host.request_path.exists()
            data = await (await client.get("/api/update")).json()
            assert data["safe_mode"] is False
            assert data["last"]["state"] == "switching"
        finally:
            await client.close()


async def test_a_page_opened_in_safe_mode_is_told_so(tmp_path):
    robot = Robot(tmp_path)
    robot.deps.broker.enter_safe_mode()
    client = await authed_client(robot.deps)
    try:
        ws = await client.ws_connect("/ws")
        assert (await ws.receive_json())["t"] == "hello"
        owner = await asyncio.wait_for(ws.receive_json(), 1)
        assert owner == {"t": "control", "owner": "safe", "you": False}
    finally:
        await client.close()
