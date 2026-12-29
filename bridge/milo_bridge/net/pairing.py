"""PIN generation/display and the limits on guessing it.

The PIN is shown on the OLED the instant pairing mode is entered (from the
webapp's "Enter Pairing Mode" button) -- *before* any brain has connected --
rather than reactively mid-handshake the way the old brain-discovers-robot
flow generated it. ``RobotServer._on_connection`` passes ``attempt`` into
``robot_handshake(..., pairing=...)``.

A 4-digit PIN is only safe against guessing over the network if guesses are
limited, so pairing mode ends after MAX_WRONG_PINS wrong ones or after
PAIRING_TIMEOUT_S, and only one unpaired brain is in the pairing step at a
time.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Callable

from milo_common import auth
from milo_common.handshake import BadPinError, HandshakeError

log = logging.getLogger(__name__)


class PairingController:
    MAX_WRONG_PINS = 3
    PAIRING_TIMEOUT_S = 120
    # One unpaired brain's time in the pairing step: the user has to type the
    # PIN, but a stalled connection must not hold up the others.
    ATTEMPT_TIMEOUT_S = 60

    def __init__(self, advertiser, display, *, clock=time.monotonic, sleep=asyncio.sleep):
        self._advertiser = advertiser
        self._display = display
        self._clock = clock
        self._sleep = sleep
        self.current_pin: str | None = None
        # Called with True/False whenever pairing mode starts or ends.
        self.on_change: Callable[[bool], None] | None = None
        self._deadline = 0.0
        self._wrong_pins = 0
        self._timer: asyncio.Task | None = None
        # Keeps entering and ending pairing mode from interleaving.
        self._mode_lock = asyncio.Lock()
        self._attempt_lock = asyncio.Lock()
        self._attempt_timeout: asyncio.Timeout | None = None

    async def enter_pairing_mode(self) -> str:
        """Generates+shows the PIN immediately and flips the mDNS pairing
        flag. Calling it again makes a new PIN with a fresh count and a
        fresh timeout. Returns the PIN -- callers must never forward it
        anywhere the webapp/network can observe it."""
        async with self._mode_lock:
            self._abort_attempt()
            self._cancel_timer()
            pin = auth.generate_pin()
            self.current_pin = pin
            self._wrong_pins = 0
            self._deadline = self._clock() + self.PAIRING_TIMEOUT_S
            self._timer = asyncio.create_task(self._expire())
            await self._display.show_pin(pin)
            # Advertiser.update() is zeroconf's synchronous API -- calling it
            # directly here (this coroutine's own event loop thread, same as
            # RobotServer.serve_forever()) would deadlock exactly like the bug
            # documented on brain/milo_brain/server.py's Advertiser.start/stop
            # and MiloBrainApp.action_toggle_pairing. Same fix: hop to a worker
            # thread.
            await asyncio.to_thread(self._advertiser.update, pairing=True)
            self._notify(True)
        return pin

    async def exit_pairing_mode(self) -> None:
        async with self._mode_lock:
            was_on = self.current_pin is not None
            self.current_pin = None
            self._abort_attempt()
            self._cancel_timer()
            try:
                await asyncio.to_thread(self._advertiser.update, pairing=False)
                self._display.stop_idle()
                self._display.start_idle()
            finally:
                if was_on:
                    self._notify(False)

    def pin_for_incoming(self) -> str | None:
        """The PIN a new pairing attempt may be checked against -- None
        whenever pairing mode is off or its time is up, so an unpaired brain
        is then refused."""
        if not self._advertiser.pairing or self._clock() >= self._deadline:
            return None
        return self.current_pin

    @contextlib.asynccontextmanager
    async def attempt(self) -> AsyncIterator[str | None]:
        """One unpaired brain's pairing step. Attempts run one at a time and
        the PIN is read inside, so connections that are already open cannot
        each get a guess. Yields None when pairing is not available."""
        async with self._attempt_lock:
            pin = self.pin_for_incoming()
            if pin is None:
                yield None
                return
            limit = min(self.ATTEMPT_TIMEOUT_S, self._deadline - self._clock())
            try:
                async with asyncio.timeout(limit) as timeout:
                    self._attempt_timeout = timeout
                    try:
                        yield pin
                    finally:
                        self._attempt_timeout = None
            except TimeoutError:
                raise HandshakeError("pairing attempt timed out or was cancelled") from None
            except BadPinError:
                self._wrong_pins += 1
                if self._wrong_pins >= self.MAX_WRONG_PINS:
                    log.warning("pairing mode ended: %d wrong PINs", self._wrong_pins)
                    await self.exit_pairing_mode()
                raise
            else:
                log.info("pairing mode ended: a brain paired")
                await self.exit_pairing_mode()

    def _abort_attempt(self) -> None:
        """Drop the brain in the pairing step: its PIN is no longer valid."""
        timeout = self._attempt_timeout
        if timeout is not None and not timeout.expired():
            timeout.reschedule(asyncio.get_running_loop().time())

    async def _expire(self) -> None:
        await self._sleep(self.PAIRING_TIMEOUT_S)
        log.info("pairing mode ended: timed out")
        try:
            await self.exit_pairing_mode()
        except Exception:
            log.exception("could not end pairing mode cleanly")

    def _cancel_timer(self) -> None:
        timer, self._timer = self._timer, None
        # The timer ends pairing mode itself, and must not cancel that.
        if timer is not None and timer is not asyncio.current_task():
            timer.cancel()

    def _notify(self, on: bool) -> None:
        if self.on_change is not None:
            self.on_change(on)
