import asyncio

import pytest

from milo_common.handshake import HandshakeError
from milo_bridge.net.pairing import PairingController


class NullAdvertiser:
    busy = False
    pairing = False

    def update(self, **kw):
        for key, value in kw.items():
            if value is not None:
                setattr(self, key, value)


class FakeDisplay:
    def __init__(self):
        self.shown_pins: list[str] = []
        self.idle = False

    async def show_pin(self, pin):
        self.shown_pins.append(pin)

    def stop_idle(self):
        self.idle = False

    def start_idle(self):
        self.idle = True


def test_enter_pairing_mode_shows_pin_and_flips_advertiser_flag():
    advertiser, display = NullAdvertiser(), FakeDisplay()
    ctl = PairingController(advertiser, display)

    pin = asyncio.run(ctl.enter_pairing_mode())

    assert display.shown_pins == [pin]
    assert len(pin) == 4 and pin.isdigit()
    assert advertiser.pairing is True
    assert ctl.current_pin == pin


def test_exit_pairing_mode_clears_pin_and_flag():
    advertiser, display = NullAdvertiser(), FakeDisplay()
    ctl = PairingController(advertiser, display)
    asyncio.run(ctl.enter_pairing_mode())

    asyncio.run(ctl.exit_pairing_mode())

    assert ctl.current_pin is None
    assert advertiser.pairing is False
    assert display.idle is True  # returned to its normal idle face


def test_pin_for_incoming_is_none_while_pairing_mode_is_off():
    advertiser, display = NullAdvertiser(), FakeDisplay()
    ctl = PairingController(advertiser, display)
    assert ctl.pin_for_incoming() is None

    pin = asyncio.run(ctl.enter_pairing_mode())
    assert ctl.pin_for_incoming() == pin

    asyncio.run(ctl.exit_pairing_mode())
    assert ctl.pin_for_incoming() is None


def test_pin_for_incoming_tracks_the_advertiser_flag_not_just_the_stored_pin():
    # If something external flips advertiser.pairing off without going
    # through exit_pairing_mode(), pin_for_incoming() must still gate on
    # the live flag -- never leak a PIN that's no longer supposed to be valid.
    advertiser, display = NullAdvertiser(), FakeDisplay()
    ctl = PairingController(advertiser, display)
    asyncio.run(ctl.enter_pairing_mode())

    advertiser.pairing = False
    assert ctl.pin_for_incoming() is None


class FakeTime:
    """Injected clock and sleep: the window ends only when advance() says so."""

    def __init__(self):
        self.now = 1000.0
        self.slept: list[float] = []
        self._sleepers: list[tuple[float, asyncio.Event]] = []

    def clock(self):
        return self.now

    async def sleep(self, seconds):
        self.slept.append(seconds)
        event = asyncio.Event()
        self._sleepers.append((self.now + seconds, event))
        await event.wait()

    async def advance(self, seconds):
        self.now += seconds
        for due, event in self._sleepers:
            if due <= self.now:
                event.set()
        for _ in range(20):
            await asyncio.sleep(0.005)


def make_controller():
    advertiser, display, time = NullAdvertiser(), FakeDisplay(), FakeTime()
    ctl = PairingController(advertiser, display, clock=time.clock, sleep=time.sleep)
    changes: list[bool] = []
    ctl.on_change = changes.append
    return ctl, advertiser, time, changes


def test_limits():
    assert PairingController.MAX_WRONG_PINS == 3
    assert PairingController.PAIRING_TIMEOUT_S == 120
    assert PairingController.ATTEMPT_TIMEOUT_S == 60


def test_pairing_mode_ends_by_itself_after_two_minutes():
    async def main():
        ctl, advertiser, time, changes = make_controller()
        await ctl.enter_pairing_mode()
        await time.advance(0)  # let the timer start
        await time.advance(119)
        assert ctl.pin_for_incoming() is not None
        await time.advance(1)
        assert time.slept == [120]
        assert ctl.current_pin is None
        assert advertiser.pairing is False
        assert changes == [True, False]

    asyncio.run(main())


def test_pin_is_invalid_at_the_deadline_even_if_the_timer_is_late():
    async def main():
        ctl, _, time, _ = make_controller()
        await ctl.enter_pairing_mode()
        time.now += 120
        assert ctl.pin_for_incoming() is None

    asyncio.run(main())


def test_entering_again_restarts_the_two_minutes():
    async def main():
        ctl, _, time, _ = make_controller()
        await ctl.enter_pairing_mode()
        await time.advance(0)
        await time.advance(100)
        await ctl.enter_pairing_mode()
        await time.advance(0)
        await time.advance(100)  # past the first window, inside the second
        assert ctl.current_pin is not None
        await time.advance(20)
        assert ctl.current_pin is None

    asyncio.run(main())


def test_cancelling_stops_the_timer_and_reports_off_once():
    async def main():
        ctl, _, time, changes = make_controller()
        await ctl.enter_pairing_mode()
        await ctl.exit_pairing_mode()
        await ctl.exit_pairing_mode()
        await time.advance(500)
        assert changes == [True, False]

    asyncio.run(main())


def test_an_attempt_never_outlasts_the_pairing_window():
    async def main():
        ctl, _, time, _ = make_controller()
        await ctl.enter_pairing_mode()
        time.now += 119.9
        with pytest.raises(HandshakeError, match="timed out"):
            async with ctl.attempt() as pin:
                assert pin is not None
                await asyncio.wait_for(asyncio.Event().wait(), 5)

    asyncio.run(main())


def test_off_is_reported_even_if_the_advertiser_update_fails():
    class FailingAdvertiser(NullAdvertiser):
        def update(self, **kw):
            super().update(**kw)
            if kw.get("pairing") is False:
                raise OSError("network is down")

    async def main():
        ctl = PairingController(FailingAdvertiser(), FakeDisplay())
        changes: list[bool] = []
        ctl.on_change = changes.append
        await ctl.enter_pairing_mode()
        with pytest.raises(OSError):
            await ctl.exit_pairing_mode()
        assert changes == [True, False]
        assert ctl.current_pin is None

    asyncio.run(main())
