"""Movement, face, speech & IMU MCP server -- the bridge's tool surface for
the brain's tool-calling LLM (and, for manual testing, a human's MCP
client). Every gated tool honors the same ControlBroker a web client
already does (see webapp/motion.py); run_pose/turn share one MovementGuard
so overlapping callers serialize instead of racing the same PoseRunner.
"""
from __future__ import annotations

import logging

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from ..drivers.display import AnimMode
from ..poses import POSES
from ..webapp.api.speak import synth_pcm, tts_available
from ..webapp.control import SAFE_MODE_ERROR
from .deps import McpDeps

log = logging.getLogger(__name__)

TURN_HOLD_CYCLES = 10_000  # matches webapp/motion.py's "continuous until aborted" idiom
VX_LIM, VY_LIM, YAW_LIM = 1.0, 1.0, 2.0


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(value)))


def _caller_peer_id(ctx) -> str | None:
    """The X-Milo-Peer header BearerAuthMiddleware already validated for
    this request -- streamable_http hands FastMCP the raw Starlette
    Request via ctx.request_context.request, so tools can read the same
    header the auth layer did instead of re-deriving identity. Outside of
    a real request (in-process tool calls, tests) request_context itself
    raises rather than returning None -- treat that the same as "unknown
    caller" instead of letting it escape as a tool error."""
    try:
        request = ctx.request_context.request
    except ValueError:
        return None
    return request.headers.get("X-Milo-Peer") if request is not None else None


def _motion_denied(ctx, deps: McpDeps) -> dict | None:
    """None if this call may move the robot, else the {"ok": False, ...}
    to return as-is. Safe mode refuses everyone. Otherwise two independent gates: the existing web-vs-brain
    ControlBroker, and (when multiple brains are connected) whether this
    particular brain is the one currently holding motion rights -- see
    RobotServer.active_brain_id / set_active_brain."""
    if deps.broker.safe_mode:
        return {"ok": False, "error": SAFE_MODE_ERROR}
    if not deps.broker.allow_brain_motion():
        return {"ok": False, "error": "web-control-active"}
    active = deps.active_brain_id()
    if active is not None and _caller_peer_id(ctx) != active:
        return {"ok": False, "error": "not-active-brain"}
    return None


def build_mcp_server(deps: McpDeps):
    # FastMCP's constructor auto-enables Host-header DNS-rebinding
    # protection restricted to 127.0.0.1/localhost whenever `host` isn't
    # given (it defaults to "127.0.0.1"). That protection guards against a
    # browser being tricked into hitting an unauthenticated localhost dev
    # server -- it doesn't apply here: main.py binds this app's real
    # uvicorn server to 0.0.0.0 on purpose (the brain is a separate machine
    # on the LAN) and every request is already gated by BearerAuthMiddleware
    # (mcp/auth.py). Left at the default, every brain's first MCP request
    # -- session.initialize() -- gets rejected with 421 Misdirected Request
    # because its Host header is the robot's LAN IP, not "localhost"; that
    # exception tears down the whole cognition session immediately after
    # connecting, which is why a brain looked like it connected then
    # vanished a few seconds later.
    server = FastMCP(
        "milo-movement",
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @server.tool()
    async def walk(ctx: Context, vx: float, vy: float, yaw_rate: float) -> dict:
        """Continuous velocity walk: vx/vy in m/s, yaw_rate in deg/s. (0,0,0) stops walking."""
        if denied := _motion_denied(ctx, deps):
            return denied
        deps.gait.set_velocity_command(
            _clamp(vx, -VX_LIM, VX_LIM), _clamp(vy, -VY_LIM, VY_LIM), _clamp(yaw_rate, -YAW_LIM, YAW_LIM)
        )
        return {"ok": True}

    @server.tool()
    async def run_pose(ctx: Context, name: str, cycles: int | None = None) -> dict:
        """Run a scripted pose/gait by name (wave, dance, bow, point, pushup,
        swim, cute, freaky, worm, shake, shrug, dead, wake_up, crab, look_up,
        look_down, rest, stand, walk, walk_backward, turn_left, turn_right)."""
        if name not in POSES:
            return {"ok": False, "error": f"unknown pose {name!r}"}
        if denied := _motion_denied(ctx, deps):
            return denied
        if deps.movement_guard.busy():
            return {"ok": False, "error": "movement-in-progress"}
        kwargs = {} if cycles is None else {"cycles": cycles}
        deps.movement_guard.start(deps.runner.run(name, **kwargs))
        return {"ok": True}

    @server.tool()
    async def turn(ctx: Context, direction: str) -> dict:
        """Turn continuously left or right until stop() is called."""
        if direction not in ("left", "right"):
            return {"ok": False, "error": f"unknown direction {direction!r}"}
        if denied := _motion_denied(ctx, deps):
            return denied
        if deps.movement_guard.busy():
            return {"ok": False, "error": "movement-in-progress"}
        deps.movement_guard.start(deps.runner.run(f"turn_{direction}", cycles=TURN_HOLD_CYCLES))
        return {"ok": True}

    @server.tool()
    async def set_mode(ctx: Context, name: str) -> dict:
        """Set the gait mode: raw, balanced, or angled."""
        if denied := _motion_denied(ctx, deps):
            return denied
        try:
            deps.gait.set_mode(name)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "mode": name}

    @server.tool()
    async def reset(ctx: Context) -> dict:
        """Smoothly return every servo to the 90-degree rest angles."""
        if denied := _motion_denied(ctx, deps):
            return denied
        deps.gait.reset()
        return {"ok": True}

    @server.tool()
    async def standby(ctx: Context) -> dict:
        """Smoothly return every servo to the stand pose."""
        if denied := _motion_denied(ctx, deps):
            return denied
        deps.gait.standby()
        return {"ok": True}

    @server.tool()
    async def relax(ctx: Context) -> dict:
        """Stop driving all servos (they go limp)."""
        if denied := _motion_denied(ctx, deps):
            return denied
        deps.servos.relax()
        return {"ok": True}

    @server.tool()
    async def hold(ctx: Context) -> dict:
        """Re-engage every servo at the angle it was commanded to right before the last relax()."""
        if denied := _motion_denied(ctx, deps):
            return denied
        deps.servos.hold()
        return {"ok": True}

    @server.tool()
    async def stop() -> dict:
        """Emergency stop: always allowed, regardless of who holds control."""
        deps.gait.set_velocity_command(0.0, 0.0, 0.0)
        deps.runner.abort()
        return {"ok": True}

    @server.tool()
    async def get_imu_state() -> dict:
        """Live IMU snapshot: roll/pitch/yaw in degrees, gyro in deg/s, accel in g. Never gated."""
        if deps.imu is None:
            return {"ok": False, "error": "imu unavailable"}
        state = deps.imu.update()
        return {
            "ok": True, "roll": state.roll, "pitch": state.pitch, "yaw": state.yaw,
            "gyro": list(state.gyro), "accel": list(state.accel),
        }

    @server.tool()
    async def get_status() -> dict:
        """Gait mode/backend, who holds control, whether a movement is in
        flight, and the current face. Never gated."""
        return {
            "ok": True,
            "mode": deps.gait.mode,
            "backend": deps.gait.backend,
            "owner": deps.broker.owner,
            "moving": deps.movement_guard.busy(),
            "current_face": deps.display.current_face if deps.display is not None else None,
        }

    @server.tool()
    async def set_face(ctx: Context, name: str) -> dict:
        """Show a preset face expression: happy, sad, angry, surprised,
        sleepy, love, excited, confused, thinking, or idle."""
        if denied := _motion_denied(ctx, deps):
            return denied
        mode = AnimMode.LOOP if name.startswith("talk_") else AnimMode.ONCE
        await deps.display.set_face(name, mode)
        return {"ok": True, "face": deps.display.current_face}

    @server.tool()
    async def speak(ctx: Context, text: str) -> dict:
        """Say something out loud right now, independent of the normal
        spoken conversational reply -- for something unprompted."""
        if denied := _motion_denied(ctx, deps):
            return denied
        if deps.audio is None:
            return {"ok": False, "error": "audio unavailable"}
        if not tts_available():
            return {"ok": False, "error": "tts-unavailable"}
        clean = text[:500].strip()
        if not clean:
            return {"ok": False, "error": "empty text"}
        try:
            pcm = await synth_pcm(clean)
        except Exception:
            log.exception("tts failed")
            pcm = None
        if pcm is None:
            return {"ok": False, "error": "tts-failed"}
        deps.audio.play_pcm(pcm)
        return {"ok": True}

    return server
