import json
import sys
from types import SimpleNamespace

import pytest
from milo_bridge.drivers.servos import SERVO_CHANNELS, ServoDriver

from iot_tester.app import IotTesterApp
from iot_tester.screens import servos as servos_module
from iot_tester.screens.servos import (
    ANGLES,
    ASSEMBLY_ANGLE,
    ServoScreen,
    angle_button_id,
    parse_angle_button_id,
)


class _FakeChannel:
    def __init__(self) -> None:
        self.duty_cycle = 0


class _FakePca:
    def __init__(self) -> None:
        self.channels = [_FakeChannel() for _ in range(16)]


def test_angle_button_id_round_trips_for_every_servo_and_angle() -> None:
    for name in ("R1", "R2", "L1", "L2", "R4", "R3", "L3", "L4"):
        for angle in ANGLES:
            button_id = angle_button_id(name, angle)
            assert parse_angle_button_id(button_id) == (name, angle)


def test_angle_button_id_format() -> None:
    assert angle_button_id("R1", 45) == "angle-R1-45"


def test_servo_screen_composes_without_error() -> None:
    screen = ServoScreen()
    widgets = list(screen.compose())
    assert len(widgets) > 0


async def test_connect_button_shows_friendly_error_without_hardware() -> None:
    """On this dev machine there's no PCA9685/adafruit-blinka, so clicking
    Connect must hit the try/except and show a friendly message instead of
    crashing -- the same graceful-degradation behavior every other screen's
    hardware-open call already has."""
    app = IotTesterApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        app.push_screen(ServoScreen())
        await pilot.pause()
        await pilot.click("#connect-btn")
        await pilot.pause()
        panel = app.screen.query_one("#panel-area")
        texts = [str(s.render()) for s in panel.query("Static")]
        assert any("Could not open the PCA9685" in t for t in texts)


def _fake_pca9685_hardware(monkeypatch) -> _FakePca:
    """Stand in for the I2C stack and the PCA9685 board only, so the screen
    calls the real ServoDriver.from_hardware() and a renamed argument fails."""
    pca = _FakePca()
    monkeypatch.setitem(sys.modules, "board", SimpleNamespace(SCL=None, SDA=None))
    monkeypatch.setitem(sys.modules, "busio", SimpleNamespace(I2C=lambda scl, sda: None))
    monkeypatch.setitem(
        sys.modules,
        "adafruit_pca9685",
        SimpleNamespace(PCA9685=lambda i2c, address: pca),
    )
    return pca


async def _connect(config_dir, monkeypatch) -> tuple[ServoScreen, list[str]]:
    """Click Connect with ~/.milo redirected to config_dir."""
    monkeypatch.setattr(servos_module, "DEFAULT_DIR", config_dir)
    app = IotTesterApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        screen = ServoScreen()
        app.push_screen(screen)
        await pilot.pause()
        await pilot.click("#connect-btn")
        await pilot.pause()
        texts = [str(s.render()) for s in screen.query("#panel-area Static")]
    return screen, texts


async def test_connect_forwards_calibrated_pulse_ranges_and_stagger_to_driver(
    monkeypatch, tmp_path
) -> None:
    """connect() must hand the operator's calibration from
    ~/.milo/config.json to the servo driver."""
    ranges = [[500, 2500]] * 8
    ranges[1] = [600, 2400]
    ranges[6] = [550, 2350]
    (tmp_path / "config.json").write_text(
        json.dumps({"servo_pulse_ranges": ranges, "servo_stagger_ms": 30})
    )
    _fake_pca9685_hardware(monkeypatch)

    screen, _ = await _connect(tmp_path, monkeypatch)

    assert screen._driver is not None
    assert screen._driver.pulse_ranges == [tuple(r) for r in ranges]
    assert screen._driver.stagger_ms == 30


async def test_connect_uses_defaults_without_a_config_file(monkeypatch, tmp_path) -> None:
    _fake_pca9685_hardware(monkeypatch)

    screen, _ = await _connect(tmp_path, monkeypatch)

    assert screen._driver is not None
    assert screen._driver.pulse_ranges == [(500, 2500)] * 8
    assert screen._driver.stagger_ms == 20
    assert not (tmp_path / "config.json").exists()


@pytest.mark.parametrize(
    "content",
    ["{not json", json.dumps({"servo_pulse_ranges": [[500, 2500]] * 7})],
    ids=["unreadable-file", "wrong-number-of-ranges"],
)
async def test_connect_reports_a_bad_config_as_a_config_error(
    monkeypatch, tmp_path, content
) -> None:
    (tmp_path / "config.json").write_text(content)
    _fake_pca9685_hardware(monkeypatch)

    screen, texts = await _connect(tmp_path, monkeypatch)

    assert screen._driver is None
    assert any("config.json" in t for t in texts)
    assert not any("PCA9685" in t for t in texts)


async def test_center_all_sets_every_servo_to_assembly_angle() -> None:
    """docs/BUILD-PLAN.md Phase 5: every servo must be centered to 90 degrees
    before any horn/leg is attached. One button should do this for all 8
    servos at once, instead of clicking each servo's 90 degree button."""
    app = IotTesterApp()
    async with app.run_test(size=(120, 80)) as pilot:
        await pilot.pause()
        screen = ServoScreen()
        app.push_screen(screen)
        await pilot.pause()
        panel = screen.query_one("#panel-area")
        await screen._build_panel(panel)
        screen._driver = ServoDriver(_FakePca(), stagger_ms=0)
        await pilot.pause()
        await pilot.click("#center-btn")
        await pilot.pause()
        for name in SERVO_CHANNELS:
            assert screen._driver.last_angle(name) == ASSEMBLY_ANGLE
            label = screen.query_one(f"#label-{name}")
            assert f"{ASSEMBLY_ANGLE}°" in str(label.render())
