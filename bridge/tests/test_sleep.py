import asyncio

from milo_bridge.poses import PoseRunner
from milo_bridge.sleep import SleepController


class FakeRunner:
    def __init__(self):
        self.ran: list[str] = []
        self.aborted = 0
        self.show_face: list[bool] = []
        self.is_running = False

    def abort(self):
        self.aborted += 1

    async def run(self, name, cycles=4, show_face=True):
        self.ran.append(name)
        self.show_face.append(show_face)
        return True


class FakeDisplay:
    def __init__(self):
        self.faces: list[str] = []
        self.idle = False

    async def set_face(self, name, mode, fps=8.0):
        self.faces.append(name)

    def start_idle(self):
        self.idle = True

    def stop_idle(self):
        self.idle = False


class FakeServos:
    def __init__(self):
        self.relaxed = 0

    def relax(self):
        self.relaxed += 1


class FakeGait:
    def __init__(self):
        self.suspended_calls: list[bool] = []
        self.commands: list[tuple] = []
        self.holds = 0

    def set_suspended(self, on):
        self.suspended_calls.append(on)

    def set_velocity_command(self, vx, vy, yaw_rate):
        self.commands.append((vx, vy, yaw_rate))

    def hold_stand(self):
        self.holds += 1


def test_sleep_then_wake_sequence():
    runner, display, servos = FakeRunner(), FakeDisplay(), FakeServos()
    ctl = SleepController(runner, display, servos=servos)

    async def run():
        await ctl.ensure_asleep()
        assert ctl.asleep
        assert runner.ran == ["rest"]
        assert display.faces[-1] == "sleepy"
        assert servos.relaxed == 1
        await ctl.ensure_asleep()  # idempotent
        assert runner.ran == ["rest"]

        await ctl.ensure_awake()
        assert not ctl.asleep
        assert runner.ran == ["rest", "stand"]
        assert display.faces[-1] == "excited"
        assert display.idle
        await ctl.ensure_awake()  # idempotent
        assert runner.ran == ["rest", "stand"]

    asyncio.run(run())


def test_ensure_asleep_suspends_gait_before_relaxing_and_wake_resumes_it():
    # Regression: hold-level self-leveling was re-engaging (and re-driving)
    # servos the instant relax() went limp, defeating asleep power saving.
    # set_suspended(True) must be called before relax(), and lifted again
    # on wake.
    runner, display, servos, gait = FakeRunner(), FakeDisplay(), FakeServos(), FakeGait()
    ctl = SleepController(runner, display, servos=servos, gait=gait)

    async def run():
        await ctl.ensure_asleep()
        assert gait.suspended_calls == [True]
        await ctl.ensure_awake()
        assert gait.suspended_calls == [True, False]

    asyncio.run(run())


class BlockingRunner(FakeRunner):
    """Holds the named pose open until the test releases it."""

    def __init__(self, block_on: str):
        super().__init__()
        self._block_on = block_on
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def run(self, name, cycles=4, show_face=True):
        await super().run(name, cycles, show_face)
        if name == self._block_on and not self.release.is_set():
            self.started.set()
            await self.release.wait()
        return True


def test_wake_during_sleep_ends_awake_with_servos_engaged():
    # A controller connecting while Milo is still lying down.
    async def run():
        runner = BlockingRunner("rest")
        display, servos, gait = FakeDisplay(), FakeServos(), FakeGait()
        ctl = SleepController(runner, display, servos=servos, gait=gait)

        sleeping = asyncio.create_task(ctl.ensure_asleep())
        await runner.started.wait()
        waking = asyncio.create_task(ctl.ensure_awake())
        await asyncio.sleep(0)
        runner.release.set()
        await asyncio.gather(sleeping, waking)

        assert not ctl.asleep
        assert gait.suspended_calls[-1] is False
        assert servos.relaxed == 0
        assert runner.ran == ["rest", "stand"]
        assert "sleepy" not in display.faces
        assert display.idle

    asyncio.run(run())


def test_sleep_during_wake_ends_asleep():
    # A controller leaving while Milo is still getting up.
    async def run():
        runner = BlockingRunner("stand")
        display, servos, gait = FakeDisplay(), FakeServos(), FakeGait()
        ctl = SleepController(runner, display, servos=servos, gait=gait)
        await ctl.ensure_asleep()

        waking = asyncio.create_task(ctl.ensure_awake())
        await runner.started.wait()
        sleeping = asyncio.create_task(ctl.ensure_asleep())
        await asyncio.sleep(0)
        runner.release.set()
        await asyncio.gather(waking, sleeping)

        assert ctl.asleep
        assert gait.suspended_calls[-1] is True
        assert servos.relaxed == 2
        assert runner.ran == ["rest", "stand", "rest"]
        assert display.faces[-1] == "sleepy"
        assert not display.idle

    asyncio.run(run())


def test_sleeping_stops_a_walk_and_waits_for_the_running_pose_first():
    # PoseRunner.run() clears the abort flag, so starting "rest" before the
    # old pose has seen it would leave that pose driving the servos.
    async def run():
        runner, gait = FakeRunner(), FakeGait()
        runner.is_running = True
        ctl = SleepController(runner, FakeDisplay(), servos=FakeServos(), gait=gait)

        sleeping = asyncio.create_task(ctl.ensure_asleep())
        await asyncio.sleep(0.05)
        assert runner.aborted >= 1
        assert runner.ran == []
        assert gait.commands == [(0.0, 0.0, 0.0)]
        runner.is_running = False
        await sleeping
        assert runner.ran == ["rest"]

    asyncio.run(run())


class PoseServos(FakeServos):
    async def set_pose(self, updates, stagger=True):
        pass


def test_wake_while_a_running_pose_is_stopping_still_stops_it_before_standing():
    # A controller coming back before the aborted turn has finished its step.
    # PoseRunner.run() clears the abort flag, so standing up now would let the
    # old turn carry on.
    async def run():
        in_step, release = asyncio.Event(), asyncio.Event()

        async def step_sleep(_seconds):
            in_step.set()
            await release.wait()
            await asyncio.sleep(0)

        display, servos = FakeDisplay(), PoseServos()
        runner = PoseRunner(servos, display, sleep=step_sleep)
        ctl = SleepController(runner, display, servos=servos)

        turning = asyncio.create_task(runner.run("turn_left", cycles=50))
        await in_step.wait()
        sleeping = asyncio.create_task(ctl.ensure_asleep())
        await asyncio.sleep(0.05)
        waking = asyncio.create_task(ctl.ensure_awake())
        await asyncio.sleep(0.05)
        assert "stand" not in display.faces

        release.set()
        completed, _, _ = await asyncio.gather(turning, sleeping, waking)

        assert completed is False  # the turn was stopped, not run to the end
        assert not ctl.asleep
        assert "stand" in display.faces
        assert "rest" not in display.faces
        assert servos.relaxed == 0

    asyncio.run(run())


def test_waking_restores_self_leveling_at_stand():
    async def run():
        gait = FakeGait()
        ctl = SleepController(FakeRunner(), FakeDisplay(), gait=gait)
        await ctl.ensure_asleep()
        await ctl.ensure_awake()
        assert gait.holds == 1

    asyncio.run(run())


def test_pairing_pin_is_not_covered_while_going_to_sleep_or_waking():
    async def run():
        runner, display, servos = FakeRunner(), FakeDisplay(), FakeServos()
        ctl = SleepController(runner, display, servos=servos, pin_showing=lambda: True)

        await ctl.ensure_asleep()
        assert servos.relaxed == 1  # still sleeps
        assert display.faces == []
        assert runner.show_face == [False]

        await ctl.ensure_awake()
        assert display.faces == []
        assert runner.show_face == [False, False]
        assert not display.idle

    asyncio.run(run())


def test_loud_sound_does_not_cover_the_pairing_pin(monkeypatch):
    monkeypatch.setattr("milo_bridge.sleep.PERK_SECONDS", 0)

    async def run():
        display, perks = FakeDisplay(), []
        ctl = SleepController(
            FakeRunner(), display, loud_rms_threshold=1000,
            on_perk=lambda: perks.append(1), pin_showing=lambda: True,
        )
        await ctl.ensure_asleep()
        ctl.handle_audio_level(5000)
        await asyncio.sleep(0.01)
        assert perks == [1]
        assert display.faces == []

    asyncio.run(run())


def test_settle_holds_off_until_boot_releases_the_controller():
    async def run():
        runner = FakeRunner()
        ctl = SleepController(runner, FakeDisplay())
        async with ctl.hold_transitions():
            sleeping = asyncio.create_task(ctl.ensure_asleep())
            await asyncio.sleep(0.01)
            assert runner.ran == []
        await sleeping
        assert runner.ran == ["rest"]

    asyncio.run(run())


def test_loud_sound_perks_up_only_while_asleep():
    runner, display = FakeRunner(), FakeDisplay()
    perks: list[int] = []
    ctl = SleepController(
        runner, display, loud_rms_threshold=1000, on_perk=lambda: perks.append(1)
    )

    async def run():
        # Awake: loud sounds are ignored.
        ctl.handle_audio_level(5000)
        await asyncio.sleep(0)
        assert perks == []

        await ctl.ensure_asleep()
        ctl.handle_audio_level(500)  # quiet: ignored
        await asyncio.sleep(0)
        assert perks == []

        ctl.handle_audio_level(5000)  # loud: perk
        await asyncio.sleep(0.01)
        assert perks == [1]
        assert "surprised" in display.faces
        ctl._cancel_perk()

    asyncio.run(run())


def test_refresh_face_puts_the_sleepy_face_back_only_while_asleep():
    display = FakeDisplay()
    ctl = SleepController(FakeRunner(), display)

    async def run():
        await ctl.refresh_face()
        assert display.faces == []
        await ctl.ensure_asleep()
        display.faces.clear()
        await ctl.refresh_face()
        assert display.faces == ["sleepy"]

    asyncio.run(run())
