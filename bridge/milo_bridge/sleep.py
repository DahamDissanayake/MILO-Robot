"""Sleep/wake controller.

Milo sleeps (rest pose, sleepy face, limp servos) while no brain is connected
and no web client holds control, and wakes to the stand pose as soon as either
does. main.py's ControlBroker.on_change handler is the trigger; it only states
what it wants. Transitions run one at a time and re-check that wish after every
await, so the last request wins even when a controller comes or goes while Milo
is still lying down or getting up.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager

from .drivers.display import AnimMode

PERK_SECONDS = 3.0
POSE_POLL_SECONDS = 0.02


class SleepController:
    def __init__(
        self,
        runner,
        display,
        loud_rms_threshold: float = 2000.0,
        on_perk: Callable[[], None] | None = None,
        servos=None,
        gait=None,
        pin_showing: Callable[[], bool] = lambda: False,
    ):
        self._runner = runner
        self._display = display
        self._servos = servos
        self._gait = gait
        self._threshold = loud_rms_threshold
        self._on_perk = on_perk
        self._pin_showing = pin_showing  # the OLED belongs to the PIN while True
        self.asleep = False
        self._want_asleep = False
        self._lock = asyncio.Lock()
        self._perk_task: asyncio.Task | None = None

    async def ensure_asleep(self) -> None:
        self._want_asleep = True
        await self._settle()

    async def ensure_awake(self) -> None:
        self._want_asleep = False
        await self._settle()

    @asynccontextmanager
    async def hold_transitions(self):
        """Keep sleep/wake from starting while something else (the boot
        sequence) is posing the robot. Requests made meanwhile run after."""
        async with self._lock:
            yield

    async def refresh_face(self) -> None:
        """Put the sleepy face back after something else used the display."""
        async with self._lock:
            if self.asleep:
                await self._set_face("sleepy", AnimMode.BOOMERANG)

    async def _settle(self) -> None:
        async with self._lock:
            while self.asleep != self._want_asleep:
                if self._want_asleep:
                    await self._go_to_sleep()
                else:
                    await self._wake_up()

    async def _go_to_sleep(self) -> None:
        """Returns early as soon as Milo is wanted awake again."""
        self.asleep = True
        if self._gait is not None:
            # Suspend before relax(), or the next gait tick's self-leveling
            # re-engages the servos. Zero any walk so waking doesn't resume it.
            self._gait.set_suspended(True)
            self._gait.set_velocity_command(0.0, 0.0, 0.0)
        self._display.stop_idle()
        # PoseRunner.run() clears the abort flag, so neither "rest" nor the
        # "stand" of a wake may start until the pose being aborted has
        # actually finished.
        self._runner.abort()
        while self._runner.is_running:
            await asyncio.sleep(POSE_POLL_SECONDS)
            self._runner.abort()
        if not self._want_asleep:
            return
        await self._runner.run("rest", show_face=not self._pin_showing())
        if not self._want_asleep:
            return
        await self._set_face("sleepy", AnimMode.BOOMERANG)
        if not self._want_asleep:
            return
        if self._servos is not None:
            self._servos.relax()  # limp servos save battery while asleep

    async def _wake_up(self) -> None:
        """Returns early as soon as Milo is wanted asleep again."""
        self.asleep = False
        self._cancel_perk()
        if self._gait is not None:
            self._gait.set_suspended(False)
        await self._runner.run("stand", show_face=not self._pin_showing())
        if self._want_asleep:
            return
        if self._gait is not None:
            self._gait.hold_stand()  # the pose left self-leveling disengaged
        await self._set_face("excited", AnimMode.ONCE)
        if self._want_asleep:
            return
        if not self._pin_showing():
            self._display.start_idle()

    async def _set_face(self, name: str, mode: AnimMode) -> None:
        if not self._pin_showing():
            await self._display.set_face(name, mode)

    def handle_audio_level(self, rms: float) -> None:
        """Feed mic RMS here; loud sounds while asleep trigger a perk-up."""
        if not self.asleep or rms < self._threshold:
            return
        if self._perk_task is None or self._perk_task.done():
            self._perk_task = asyncio.create_task(self._perk())

    async def _perk(self) -> None:
        await self._set_face("surprised", AnimMode.ONCE)
        if self._on_perk is not None:
            self._on_perk()  # e.g. trigger an immediate discovery rescan
        await asyncio.sleep(PERK_SECONDS)
        if self.asleep:
            await self._set_face("sleepy", AnimMode.BOOMERANG)

    def _cancel_perk(self) -> None:
        if self._perk_task is not None:
            self._perk_task.cancel()
            self._perk_task = None
