from milo_bridge.webapp.control import ControlBroker
from milo_bridge.webapp.motion import MotionService

from .fakes import make_deps


def test_owner_none_then_brain():
    b = ControlBroker()
    assert b.owner == "none"
    b.set_brain_connected(True)
    assert b.owner == "brain"
    assert b.allow_brain_motion() is True


def test_web_acquire_and_exclusivity():
    b = ControlBroker()
    b.set_brain_connected(True)
    assert b.acquire_web("c1") is True
    assert b.owner == "web"
    assert b.allow_brain_motion() is False
    assert b.acquire_web("c2") is False          # second client denied
    assert b.is_web_controller("c1") is True
    assert b.is_web_controller("c2") is False
    b.release_web("c1")
    assert b.owner == "brain"
    assert b.allow_brain_motion() is True


def test_release_by_non_owner_is_noop():
    b = ControlBroker()
    b.acquire_web("c1")
    b.release_web("c2")
    assert b.owner == "web"


def test_heartbeat_timeout_releases():
    b = ControlBroker(timeout_s=10.0)
    b.acquire_web("c1")
    b.heartbeat("c1")
    t0 = b._last_hb
    assert b.expire(now=t0 + 9.0) is False
    assert b.owner == "web"
    assert b.expire(now=t0 + 10.1) is True
    assert b.owner == "none"


def test_on_change_fires_on_transitions():
    seen = []
    b = ControlBroker(on_change=seen.append)
    b.set_brain_connected(True)   # none -> brain
    b.acquire_web("c1")           # brain -> web
    b.acquire_web("c1")           # re-acquire by same owner: no event
    b.release_web("c1")           # web -> brain
    assert seen == ["brain", "web", "brain"]


def test_safe_mode_refuses_web_and_brain():
    b = ControlBroker()
    b.acquire_web("c1")
    b.enter_safe_mode()
    assert b.safe_mode is True
    assert b.owner == "safe"
    assert b.is_web_controller("c1") is False     # the pilot is dropped
    assert b.acquire_web("c1") is False
    assert b.acquire_web("c2") is False
    assert b.allow_brain_motion() is False


def test_brain_connecting_in_safe_mode_does_not_wake():
    seen = []
    b = ControlBroker(on_change=seen.append)
    b.enter_safe_mode()
    b.set_brain_connected(True)
    b.set_brain_connected(False)
    b.set_brain_connected(True)
    assert seen == ["safe"]                        # nothing tells Milo to wake
    b.leave_safe_mode()
    assert seen == ["safe", "brain"]
    assert b.safe_mode is False
    assert b.allow_brain_motion() is True


async def test_stop_still_works_in_safe_mode():
    deps = make_deps(broker=ControlBroker())
    deps.gait.vel = (1.0, 0.0, 0.0)
    deps.broker.enter_safe_mode()
    assert await MotionService(deps).stop() == {"ok": True}
    assert deps.gait.vel == (0.0, 0.0, 0.0)
    assert deps.runner.aborted is True


async def test_motion_commands_are_refused_with_the_reason():
    deps = make_deps(broker=ControlBroker())
    motion = MotionService(deps)
    deps.broker.enter_safe_mode()
    for result in (
        await motion.gait("c1", 1, 0, 0),
        await motion.pose("c1", "wave"),
        await motion.servo("c1", "R1", 10),
        await motion.relax("c1"),
        await motion.restart("c1"),
    ):
        assert result == {"error": "safe-mode-updating"}
    assert deps.gait.vel == (0.0, 0.0, 0.0)
    assert deps.runner.ran == []
    assert deps.servos.angles == {}
