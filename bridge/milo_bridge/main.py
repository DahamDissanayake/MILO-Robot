"""milo-bridge service entrypoint.

Composition root: build drivers, gait engine, knowledge graph, and sleep
controller, show a startup hardware checklist, play the boot tilt gesture
(the same look_down/standby motion Q/E trigger by hand), settle asleep or
awake, then hand control to the
RobotServer (WS accept loop + mDNS advertising -> pairing/auth -> streams
-> dispatch). The robot is the WebSocket server and advertiser; a brain
discovers and dials in (see net/server.py, net/advertiser.py).

Milo sleeps (rest pose, sleepy face, limp servos) whenever neither a brain
nor a web client holds control, right after boot or after any later
disconnect, and wakes the instant either one does. ControlBroker.on_change is
the trigger (see _make_control_change_handler).

Every peripheral degrades gracefully — a missing camera, policy file, PCA9685,
or OLED logs a warning and falls back to a null stand-in instead of killing
the service.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from .config import BridgeConfig
from .crashlog import CrashLog
from .drivers.audio import AudioIO
from .drivers.camera import CameraStreamer
from .drivers.display import FaceDisplay
from .drivers.imu import Mpu6050
from .drivers.null_hardware import NullDisplay, NullServos
from .drivers.servos import ServoDriver
from .drivers.smooth_servos import SmoothServos
from .gait.engine import GaitEngine
from .graph.api import GraphApi
from .graph.store import GraphStore
from .net.server import RobotServer
from .poses import PoseRunner
from .sleep import SleepController

log = logging.getLogger("milo-bridge")

ASSETS_DIR = Path(__file__).resolve().parents[1] / "assets" / "faces"
POLICY_PATH = Path.home() / ".milo" / "policy.onnx"


def _optional(factory, what: str) -> tuple[object | None, bool]:
    try:
        return factory(), True
    except Exception as exc:
        log.warning("%s unavailable (%s: %s) — continuing without it", what, type(exc).__name__, exc)
        return None, False


def _make_control_change_handler(sleep_controller):
    """ControlBroker.on_change callback: the single, unified trigger for
    sleeping and waking. Fires whenever owner actually changes ("none" <->
    "brain"/"web") -- covers a brain connecting/disconnecting and a web client
    taking/releasing/losing control identically, since both update the same
    broker. Safe mode ("safe") lies Milo down like "none" does, and no brain
    or browser can change the owner while it lasts, so nothing wakes him.
    SleepController serializes overlapping requests."""
    def on_control_change(owner: str) -> None:
        if owner in ("none", "safe"):
            asyncio.ensure_future(sleep_controller.ensure_asleep())
        else:
            asyncio.ensure_future(sleep_controller.ensure_awake())
    return on_control_change


async def _boot(runner, display, gait, broker, sleep_controller, hardware_status) -> asyncio.Task:
    """Hardware checklist and boot gesture, then start the gait loop and settle
    to the state the broker's owner implies. Returns the gait task."""
    # A web client can take or drop control while this runs; hold sleep/wake
    # back so it doesn't pose the robot in the middle of the gesture.
    async with sleep_controller.hold_transitions():
        await display.show_status(hardware_status)
        # Boot gesture: drop any leftover pose state from a prior run, then the
        # look_down tilt Q/E trigger by hand, immediately followed by the same
        # stand recovery a released E does. look_down has end_stand=False (it's
        # meant to hold), so the awaited "stand" does the real work of
        # returning to stand.
        runner.abort()
        await runner.run("look_down")
        await runner.run("stand")
    gait_task = asyncio.create_task(gait.run())
    if broker.owner in ("none", "safe"):
        await sleep_controller.ensure_asleep()
    else:
        await sleep_controller.ensure_awake()
        # Nothing to wake from, so set the hardware-status-aware face here --
        # look_down skips start_idle(), and stop_idle() first covers an idle
        # loop already running from an earlier boot path.
        display.stop_idle()
        display.start_idle(base_face="idle" if all(hardware_status.values()) else "confused")
    return gait_task


def _make_crash_exception_handler(crash_log: CrashLog):
    """asyncio's default handler for a background task's unhandled exception
    just logs it once and forgets -- this also persists it to CrashLog so it
    survives in the dashboard's Crash Log panel, without changing the
    existing journal-visible logging behavior (default_exception_handler
    still runs)."""
    def handler(loop, context):
        exc = context.get("exception")
        if exc is not None:
            crash_log.record("task", exc, context.get("message", ""))
        loop.default_exception_handler(context)
    return handler


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    cfg = BridgeConfig.load()
    log.info("milo-bridge starting as %s (%s)", cfg.robot_name, cfg.robot_id)

    # Hardware -- every peripheral degrades gracefully to a null stand-in
    # on failure, so one missing/unplugged I2C device never takes the
    # whole service (including the web dashboard) down with it.
    servos, servos_ok = _optional(
        lambda: ServoDriver.from_hardware(pulse_ranges=cfg.servo_pulse_ranges, stagger_ms=cfg.servo_stagger_ms),
        "servos",
    )
    servos = servos or NullServos()
    motion_servos = SmoothServos(servos, stagger_ms=cfg.servo_stagger_ms)
    motion_servos.start()
    display, display_ok = _optional(lambda: FaceDisplay.from_hardware(ASSETS_DIR), "display")
    display = display or NullDisplay()
    runner = PoseRunner(motion_servos, display)

    imu, imu_ok = _optional(Mpu6050.from_hardware, "IMU")
    if imu is not None:
        log.info("calibrating IMU gyro bias — keep the robot still")
        await asyncio.to_thread(imu.calibrate_gyro)
        log.info("IMU gyro calibration complete")
    camera, camera_ok = _optional(lambda: CameraStreamer.from_hardware(fps=cfg.video_fps), "camera")
    audio, audio_ok = _optional(AudioIO, "audio")
    hardware_status = {
        "servos": servos_ok, "display": display_ok, "imu": imu_ok,
        "camera": camera_ok, "audio": audio_ok,
    }

    gait = GaitEngine(motion_servos, imu=imu, runner=runner, policy_path=POLICY_PATH)
    log.info("gait backend: %s", gait.backend)

    graph = GraphStore(cfg.graph_db_path)
    graph_api = GraphApi(graph)

    from .webapp.control import ControlBroker
    from .webapp.deps import WebDeps
    from .webapp.logbuf import RingBufferLogHandler
    from .webapp.media_hub import MediaHub
    from .webapp.server import start_web

    log_buffer = RingBufferLogHandler()
    logging.getLogger().addHandler(log_buffer)

    crash_log = CrashLog(Path(cfg.data_dir) / "crashes.log")
    asyncio.get_running_loop().set_exception_handler(_make_crash_exception_handler(crash_log))

    sleep_controller = SleepController(
        runner, display, loud_rms_threshold=cfg.loud_rms_threshold, servos=motion_servos, gait=gait,
        # Also True in safe mode, when the OLED shows the updating message.
        # robot_server and broker are created below; this is only called once
        # they exist.
        pin_showing=lambda: broker.safe_mode or robot_server.pairing.current_pin is not None,
    )

    broker = ControlBroker(on_change=_make_control_change_handler(sleep_controller))
    hub = MediaHub(camera=camera, audio=audio, on_audio_level=sleep_controller.handle_audio_level)

    robot_server = RobotServer(
        cfg, display=display, runner=runner, audio=audio, graph_api=graph_api,
        gait=gait, media_hub=hub, broker=broker,
    )

    web_deps = WebDeps(
        config=cfg, runner=runner, display=display, servos=motion_servos,
        camera=camera, audio=audio, imu=imu, gait=gait,
        graph_api=graph_api, graph_store=graph,
        broker=broker, media_hub=hub, log_buffer=log_buffer, crash_log=crash_log,
        hardware_status=hardware_status, robot_server=robot_server,
        get_link_state=lambda: robot_server.link_state,
        sleep=sleep_controller,
    )
    web_task = asyncio.create_task(start_web(web_deps)) if cfg.web_enabled else None

    gait_task = await _boot(runner, display, gait, broker, sleep_controller, hardware_status)
    log.info("boot sequence complete; waiting for a brain to connect")

    mcp_task = asyncio.create_task(
        _start_mcp(cfg, gait, runner, imu, broker, motion_servos, display, audio, robot_server)
    )
    backup_task = asyncio.create_task(_nightly_backup(graph, Path(cfg.data_dir) / "backups"))
    try:
        await robot_server.serve_forever()
    finally:
        gait_task.cancel()
        backup_task.cancel()
        mcp_task.cancel()
        motion_servos.stop()
        if web_task is not None:
            web_task.cancel()
        graph.close()


async def _start_mcp(cfg, gait, runner, imu, broker, servos, display, audio, robot_server) -> None:
    """Start the movement/face/speech/IMU MCP server; logs and swallows any
    startup failure, matching every other optional subsystem in this file."""
    try:
        import uvicorn

        from .mcp.auth import BearerAuthMiddleware
        from .mcp.deps import McpDeps
        from .mcp.server import build_mcp_server

        store = robot_server.store
        deps = McpDeps(
            gait=gait, runner=runner, imu=imu, broker=broker,
            servos=servos, display=display, audio=audio,
            active_brain_id=lambda: robot_server.active_brain_id,
        )
        app = build_mcp_server(deps).streamable_http_app()
        wrapped = BearerAuthMiddleware(app, store)
        config = uvicorn.Config(wrapped, host="0.0.0.0", port=cfg.mcp_port, log_level="warning")
        log.info("MCP server on http://0.0.0.0:%d/mcp", cfg.mcp_port)
        await uvicorn.Server(config).serve()
    except Exception:
        log.exception("MCP server failed to start — continuing without it")


async def _nightly_backup(graph: GraphStore, dest_dir: Path) -> None:
    while True:
        await asyncio.sleep(24 * 3600)
        try:
            dest = graph.backup(dest_dir)
            log.info("graph backed up to %s", dest)
        except Exception as exc:
            log.warning("graph backup failed: %s", exc)


def run() -> None:
    cfg = BridgeConfig.load()
    crash_log = CrashLog(Path(cfg.data_dir) / "crashes.log")
    try:
        asyncio.run(main())
    except BaseException as exc:
        crash_log.record("process", exc)
        raise


if __name__ == "__main__":
    run()
