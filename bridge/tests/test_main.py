"""_optional() and _make_control_change_handler() are small,
hardware-independent pieces of main() -- test them directly with fakes
rather than exercising main() itself (the composition root, exercised only
by the real service, as today)."""
import asyncio
import contextlib

from milo_bridge.main import _boot, _make_control_change_handler, _optional
from milo_bridge.sleep import SleepController
from milo_bridge.webapp.control import ControlBroker


def test_optional_returns_value_and_true_on_success():
    value, ok = _optional(lambda: "real-driver", "widget")
    assert value == "real-driver"
    assert ok is True


def test_optional_returns_none_and_false_on_failure():
    def boom():
        raise RuntimeError("no such device")

    value, ok = _optional(boom, "widget")
    assert value is None
    assert ok is False


class FakeSleepController:
    def __init__(self):
        self.asleep_calls = 0
        self.awake_calls = 0

    async def ensure_asleep(self):
        self.asleep_calls += 1

    async def ensure_awake(self):
        self.awake_calls += 1


async def test_control_change_handler_sleeps_when_owner_becomes_none():
    sleep_controller = FakeSleepController()
    on_change = _make_control_change_handler(sleep_controller)
    on_change("none")
    await asyncio.sleep(0)  # let the fire-and-forget task run
    assert sleep_controller.asleep_calls == 1
    assert sleep_controller.awake_calls == 0


async def test_control_change_handler_wakes_for_web_or_brain_owner():
    sleep_controller = FakeSleepController()
    on_change = _make_control_change_handler(sleep_controller)
    on_change("web")
    await asyncio.sleep(0)
    assert sleep_controller.awake_calls == 1

    on_change("brain")
    await asyncio.sleep(0)
    assert sleep_controller.awake_calls == 2
    assert sleep_controller.asleep_calls == 0


class FakeRunner:
    def __init__(self, on_pose=None):
        self.ran: list[str] = []
        self.is_running = False
        self._on_pose = on_pose

    def abort(self):
        pass

    async def run(self, name, cycles=4, show_face=True):
        self.ran.append(name)
        if self._on_pose is not None:
            self._on_pose(name)
        await asyncio.sleep(0)
        return True


class FakeDisplay:
    def __init__(self):
        self.faces: list[str] = []
        self.idle_faces: list[str] = []
        self.idle = False

    async def set_face(self, name, mode, fps=8.0):
        self.faces.append(name)

    async def show_status(self, status):
        pass

    def start_idle(self, base_face="idle"):
        self.idle = True
        self.idle_faces.append(base_face)

    def stop_idle(self):
        self.idle = False


class FakeGait:
    def __init__(self):
        self.suspended = False
        self.running = False

    async def run(self):
        self.running = True
        await asyncio.Event().wait()

    def set_suspended(self, on):
        self.suspended = on

    def set_velocity_command(self, vx, vy, yaw_rate):
        pass

    def hold_stand(self):
        pass


async def boot(runner, display, gait, broker, controller, status=None):
    gait_task = await _boot(runner, display, gait, broker, controller, status or {"servos": True})
    await asyncio.sleep(0)
    assert gait.running
    gait_task.cancel()


async def test_boot_sleeps_when_nothing_is_connected():
    runner, display, gait = FakeRunner(), FakeDisplay(), FakeGait()
    controller = SleepController(runner, display, gait=gait)
    await boot(runner, display, gait, ControlBroker(), controller)
    assert runner.ran == ["look_down", "stand", "rest"]
    assert controller.asleep
    assert gait.suspended
    assert display.faces[-1] == "sleepy"
    assert not display.idle


async def test_boot_stays_awake_when_something_connected_during_boot():
    broker = ControlBroker()
    runner = FakeRunner(on_pose=lambda name: broker.acquire_web("c1"))
    display, gait = FakeDisplay(), FakeGait()
    controller = SleepController(runner, display, gait=gait)
    await boot(runner, display, gait, broker, controller, {"servos": False})
    assert runner.ran == ["look_down", "stand"]
    assert not controller.asleep
    assert display.idle
    assert display.idle_faces == ["confused"]


async def test_boot_is_not_interrupted_by_a_controller_that_leaves_during_it():
    display, gait = FakeDisplay(), FakeGait()
    runner = FakeRunner()
    controller = SleepController(runner, display, gait=gait)
    broker = ControlBroker(on_change=_make_control_change_handler(controller))

    def come_and_go(name):
        if name == "look_down":
            broker.acquire_web("c1")
            broker.release_web("c1")

    runner._on_pose = come_and_go
    await boot(runner, display, gait, broker, controller)
    assert runner.ran == ["look_down", "stand", "rest"]
    assert controller.asleep


async def test_watching_browser_does_not_wake_but_taking_control_does():
    runner, display = FakeRunner(), FakeDisplay()
    controller = SleepController(runner, display)
    broker = ControlBroker(on_change=_make_control_change_handler(controller))
    await controller.ensure_asleep()

    broker.heartbeat("watcher")
    broker.release_web("watcher")
    broker.expire()
    await asyncio.sleep(0.01)
    assert controller.asleep
    assert runner.ran == ["rest"]

    broker.acquire_web("watcher")
    await asyncio.sleep(0.01)
    assert not controller.asleep
    assert runner.ran == ["rest", "stand"]


async def test_brain_connecting_wakes_and_leaving_sleeps():
    runner = FakeRunner()
    controller = SleepController(runner, FakeDisplay())
    broker = ControlBroker(on_change=_make_control_change_handler(controller))
    await controller.ensure_asleep()

    broker.set_brain_connected(True)
    await asyncio.sleep(0.01)
    assert not controller.asleep

    broker.set_brain_connected(False)
    await asyncio.sleep(0.01)
    assert controller.asleep
    assert runner.ran == ["rest", "stand", "rest"]


async def test_control_change_handler_lies_down_in_safe_mode():
    sleep_controller = FakeSleepController()
    _make_control_change_handler(sleep_controller)("safe")
    await asyncio.sleep(0)
    assert sleep_controller.asleep_calls == 1
    assert sleep_controller.awake_calls == 0


class _BootParts:
    """Runner, display and gait in one: only what _boot touches."""

    async def show_status(self, status):
        pass

    def abort(self):
        pass

    async def run(self, *args):
        pass


async def test_boot_does_not_wake_milo_in_safe_mode():
    sleep_controller = FakeSleepController()
    sleep_controller.hold_transitions = lambda: contextlib.nullcontext()
    broker = ControlBroker()
    broker.enter_safe_mode()
    parts = _BootParts()
    gait_task = await _boot(parts, parts, parts, broker, sleep_controller, {})
    await gait_task
    assert sleep_controller.asleep_calls == 1
    assert sleep_controller.awake_calls == 0
