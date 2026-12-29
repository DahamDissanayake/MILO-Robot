import asyncio
import json
import secrets
from pathlib import Path

import pytest

from milo_common import auth, protocol
from milo_common.auth import PairedStore
from milo_common.handshake import (
    BadPinError, HandshakeError, PairAgainError, VersionMismatchError,
    brain_handshake, robot_handshake,
)
from milo_common.testing import FakeWebSocket, socket_pair

ROBOT_ID, BRAIN_ID = "milo-abc", "brain-xyz"


def stores(tmp_path: Path, paired: bool) -> tuple[PairedStore, PairedStore]:
    robot_store = PairedStore(tmp_path / "robot.json")
    brain_store = PairedStore(tmp_path / "brain.json")
    if paired:
        token = secrets.token_bytes(auth.TOKEN_BYTES)
        robot_store.add(BRAIN_ID, token, name="desk")
        brain_store.add(ROBOT_ID, token, name="milo")
    return robot_store, brain_store


def run_both(robot_coro, brain_coro):
    async def main():
        return await asyncio.gather(robot_coro, brain_coro, return_exceptions=True)

    return asyncio.run(main())


def test_paired_mutual_auth_succeeds(tmp_path):
    robot_store, brain_store = stores(tmp_path, paired=True)
    rs, bs = socket_pair()
    robot_result, brain_result = run_both(
        robot_handshake(rs, ROBOT_ID, "milo", robot_store),
        brain_handshake(bs, BRAIN_ID, "desk", "large", brain_store),
    )
    assert not isinstance(robot_result, Exception), robot_result
    assert not isinstance(brain_result, Exception), brain_result
    assert robot_result.id == BRAIN_ID and robot_result.tier == "large"
    assert brain_result.id == ROBOT_ID


def test_brain_with_wrong_token_refused(tmp_path):
    robot_store, brain_store = stores(tmp_path, paired=True)
    brain_store.add(ROBOT_ID, secrets.token_bytes(auth.TOKEN_BYTES))
    rs, bs = socket_pair()
    robot_result, brain_result = run_both(
        robot_handshake(rs, ROBOT_ID, "milo", robot_store),
        brain_handshake(bs, BRAIN_ID, "desk", "large", brain_store),
    )
    assert isinstance(robot_result, HandshakeError)
    assert isinstance(brain_result, HandshakeError)


def test_unpaired_brain_refused_when_pairing_unavailable(tmp_path):
    robot_store, brain_store = stores(tmp_path, paired=False)
    rs, bs = socket_pair()
    robot_result, brain_result = run_both(
        robot_handshake(rs, ROBOT_ID, "milo", robot_store, pending_pin=None),
        brain_handshake(bs, BRAIN_ID, "desk", "large", brain_store),
    )
    assert isinstance(robot_result, HandshakeError)
    assert isinstance(brain_result, HandshakeError)


def test_pairing_with_correct_pin(tmp_path):
    # The PIN is already generated and "shown on the OLED" by the caller
    # before the connection even happens -- the handshake just verifies
    # whichever brain shows up against it.
    robot_store, brain_store = stores(tmp_path, paired=False)
    pin = "6543"

    async def request_pin(robot_name: str):
        return pin  # "user" reads the OLED and types it in

    rs, bs = socket_pair()
    robot_result, brain_result = run_both(
        robot_handshake(rs, ROBOT_ID, "milo", robot_store, pending_pin=pin),
        brain_handshake(bs, BRAIN_ID, "desk", "large", brain_store, request_pin=request_pin),
    )
    assert not isinstance(robot_result, Exception), robot_result
    assert not isinstance(brain_result, Exception), brain_result
    # Both sides persisted the same token; future sessions authenticate.
    assert robot_store.token_for(BRAIN_ID) == brain_store.token_for(ROBOT_ID)
    assert robot_store.token_for(BRAIN_ID) is not None


def test_pairing_with_wrong_pin_refused(tmp_path):
    robot_store, brain_store = stores(tmp_path, paired=False)

    async def request_pin(robot_name: str):
        return "0000"  # user typo (worst case: guessing attacker)

    rs, bs = socket_pair()
    robot_result, brain_result = run_both(
        robot_handshake(rs, ROBOT_ID, "milo", robot_store, pending_pin="1234"),
        brain_handshake(bs, BRAIN_ID, "desk", "large", brain_store, request_pin=request_pin),
    )
    assert isinstance(robot_result, BadPinError)
    assert isinstance(brain_result, HandshakeError)
    assert "bad_pin" in str(brain_result)
    assert not robot_store.is_paired(BRAIN_ID)


def test_pairing_cancelled_by_user(tmp_path):
    robot_store, brain_store = stores(tmp_path, paired=False)

    async def request_pin(robot_name: str):
        return None

    rs, bs = socket_pair()
    robot_result, brain_result = run_both(
        robot_handshake(rs, ROBOT_ID, "milo", robot_store, pending_pin="1234"),
        brain_handshake(bs, BRAIN_ID, "desk", "large", brain_store, request_pin=request_pin),
    )
    assert isinstance(robot_result, HandshakeError)
    assert isinstance(brain_result, HandshakeError)


def test_replayed_auth_fails_across_sessions(tmp_path):
    """Capture the brain's auth response in session 1, replay it in session 2."""
    robot_store, brain_store = stores(tmp_path, paired=True)
    token = brain_store.token_for(ROBOT_ID)

    async def main():
        # Session 1: sniff a valid response by acting as a passive relay.
        rs, bs = socket_pair()
        captured: dict = {}

        async def sniffing_brain():
            hello = await bs.recv()
            await bs.send(
                protocol.T_HELLO, role="brain", brain_id=BRAIN_ID, name="d", tier="l",
                proto=protocol.PROTOCOL_VERSION,
            )
            challenge = await bs.recv()
            from milo_common.auth import respond, make_challenge

            response = respond(token, bytes.fromhex(challenge["nonce"]))
            captured["response"] = response.hex()
            await bs.send(protocol.T_AUTH, response=response.hex(), nonce=make_challenge().hex())
            reply = await bs.recv()
            await bs.send(protocol.T_AUTH_OK)

        r1 = asyncio.create_task(robot_handshake(rs, ROBOT_ID, "milo", robot_store))
        await sniffing_brain()
        await r1

        # Session 2: a fresh handshake gets a fresh nonce -> the replay fails.
        rs2, bs2 = socket_pair()

        async def replaying_brain():
            await bs2.recv()
            await bs2.send(
                protocol.T_HELLO, role="brain", brain_id=BRAIN_ID, name="d", tier="l",
                proto=protocol.PROTOCOL_VERSION,
            )
            await bs2.recv()  # new challenge, but we replay the old response
            await bs2.send(protocol.T_AUTH, response=captured["response"], nonce="00" * 16)

        r2 = asyncio.create_task(robot_handshake(rs2, ROBOT_ID, "milo", robot_store))
        await replaying_brain()
        with pytest.raises(HandshakeError):
            await r2

    asyncio.run(main())


def test_mcp_port_travels_from_robot_to_brain(tmp_path):
    robot_store, brain_store = stores(tmp_path, paired=True)
    rs, bs = socket_pair()
    robot_result, brain_result = run_both(
        robot_handshake(rs, ROBOT_ID, "milo", robot_store, mcp_port=8766),
        brain_handshake(bs, BRAIN_ID, "desk", "large", brain_store),
    )
    assert not isinstance(brain_result, Exception), brain_result
    assert brain_result.mcp_port == 8766
    assert brain_result.mcp_url == ""  # handshake never computes this -- see Task 13


def test_mcp_port_defaults_to_zero_when_omitted(tmp_path):
    robot_store, brain_store = stores(tmp_path, paired=True)
    rs, bs = socket_pair()
    _robot_result, brain_result = run_both(
        robot_handshake(rs, ROBOT_ID, "milo", robot_store),
        brain_handshake(bs, BRAIN_ID, "desk", "large", brain_store),
    )
    assert brain_result.mcp_port == 0


# -- pairing: key exchange and confirmation ----------------------------------


class RecordingWebSocket(FakeWebSocket):
    def __init__(self, log: list, sender: str):
        super().__init__()
        self._log, self._sender = log, sender

    async def send(self, frame):
        self._log.append((self._sender, frame))
        await super().send(frame)


def recording_pair():
    log: list = []
    a, b = RecordingWebSocket(log, "robot"), RecordingWebSocket(log, "brain")
    a.peer, b.peer = b, a
    return protocol.MiloSocket(a), protocol.MiloSocket(b), log


def entering(pin):
    async def request_pin(_robot_name):
        return pin

    return request_pin


def do_pairing(tmp_path, robot_pin="6543", brain_pin="6543"):
    """One pairing attempt: (robot_result, brain_result, robot_store, brain_store, frames)."""
    robot_store, brain_store = stores(tmp_path, paired=False)
    rs, bs, frames = recording_pair()

    async def main():
        robot = asyncio.create_task(
            robot_handshake(rs, ROBOT_ID, "milo", robot_store, pending_pin=robot_pin)
        )
        brain = asyncio.create_task(
            brain_handshake(bs, BRAIN_ID, "desk", "large", brain_store, request_pin=entering(brain_pin))
        )
        return await asyncio.wait_for(asyncio.gather(robot, brain, return_exceptions=True), 10)

    robot_result, brain_result = asyncio.run(main())
    return robot_result, brain_result, robot_store, brain_store, frames


def sent(frames, message_type):
    return next(
        (sender, m) for sender, m in ((s, json.loads(f)) for s, f in frames) if m["t"] == message_type
    )


def test_pairing_gives_both_sides_the_same_new_token_each_time(tmp_path):
    tokens = []
    for name in ("first", "second"):
        (tmp_path / name).mkdir()
        _, _, robot_store, brain_store, _ = do_pairing(tmp_path / name)
        assert robot_store.token_for(BRAIN_ID) == brain_store.token_for(ROBOT_ID)
        tokens.append(robot_store.token_for(BRAIN_ID))
    assert len(tokens[0]) == 32 and tokens[0] != tokens[1]


def test_wrong_pin_stores_nothing_on_either_side(tmp_path):
    robot_result, brain_result, robot_store, brain_store, frames = do_pairing(tmp_path, brain_pin="0000")
    assert isinstance(robot_result, BadPinError)
    assert "bad_pin" in str(brain_result)
    assert not robot_store.path.exists() and not brain_store.path.exists()
    # The robot proves nothing to someone who has not proved the PIN.
    assert not any("auth_ok" in f for _, f in frames)


def test_each_side_proves_the_key_before_the_other_saves_it(tmp_path, monkeypatch):
    events: list = []
    real_add = PairedStore.add

    def spy_add(self, peer_id, token, **kw):
        events.append(("save", "robot" if self.path.name == "robot.json" else "brain"))
        real_add(self, peer_id, token, **kw)

    real_send = RecordingWebSocket.send

    async def spy_send(self, frame):
        if "confirm" in frame:
            events.append(("confirm", self._sender))
        await real_send(self, frame)

    monkeypatch.setattr(PairedStore, "add", spy_add)
    monkeypatch.setattr(RecordingWebSocket, "send", spy_send)
    do_pairing(tmp_path)

    assert events.index(("confirm", "brain")) < events.index(("save", "robot"))
    assert events.index(("confirm", "robot")) < events.index(("save", "brain"))
    assert events.index(("confirm", "brain")) < events.index(("confirm", "robot"))


@pytest.mark.parametrize("confirm", [None, "00" * 32, "not hex", 7])
def test_brain_saves_nothing_if_the_robot_cannot_prove_the_key(tmp_path, confirm):
    _, brain_store = stores(tmp_path, paired=False)
    rs, bs = socket_pair()

    async def impostor_robot():
        await rs.send(protocol.T_HELLO, role="robot", robot_id=ROBOT_ID, name="m",
                      proto=protocol.PROTOCOL_VERSION)
        await rs.recv()
        exchange = auth.PairingExchange(auth.ROBOT, "1111", ROBOT_ID, BRAIN_ID)
        await rs.send(protocol.T_PAIR_BEGIN, pake=exchange.message.hex())
        await rs.recv()
        fields = {} if confirm is None else {"confirm": confirm}
        await rs.send(protocol.T_AUTH_OK, **fields)

    _, brain_result = run_both(
        impostor_robot(),
        brain_handshake(bs, BRAIN_ID, "desk", "large", brain_store, request_pin=entering("2222")),
    )
    assert isinstance(brain_result, HandshakeError), brain_result
    assert not brain_store.is_paired(ROBOT_ID)


def test_a_recorded_pairing_and_the_right_pin_do_not_give_the_token(tmp_path):
    pin = "6543"
    _, _, robot_store, _, frames = do_pairing(tmp_path, robot_pin=pin, brain_pin=pin)
    token = robot_store.token_for(BRAIN_ID)
    assert not any(token.hex() in frame for _, frame in frames)

    begin, reply = sent(frames, "pair_begin")[1], sent(frames, "pair_pin")[1]
    ok = sent(frames, "auth_ok")[1]
    robot_msg, brain_msg = bytes.fromhex(begin["pake"]), bytes.fromhex(reply["pake"])
    # An eavesdropper has both messages and the PIN, but neither side's secret
    # number. The best they can do is redo either side with a number of their
    # own, which gives an unrelated key that matches neither recorded proof.
    for role, recorded in ((auth.ROBOT, brain_msg), (auth.BRAIN, robot_msg)):
        guess = auth.PairingExchange(role, pin, ROBOT_ID, BRAIN_ID).finish(recorded)
        assert guess.token != token
        assert guess.brain_confirm.hex() != reply["confirm"]
        assert guess.robot_confirm.hex() != ok["confirm"]


@pytest.mark.parametrize("frame", [
    protocol.encode_header("pair_pin"),
    protocol.encode_header("pair_pin", pake="zz", confirm="00"),
    protocol.encode_header("pair_pin", pake=12, confirm=None),
    protocol.encode_header("pair_pin", pake="", confirm=""),
    protocol.encode_header("pair_pin", pake="41" + "00" * 32, confirm="00" * 32),
    protocol.encode_header("pair_pin", pake="42" + "ff" * 32, confirm="00" * 32),
    protocol.encode_header("auth", response="00"),
    "not json",
    "[1]",
    b"\x00\x01",
])
def test_a_malformed_pairing_reply_is_a_failed_attempt(tmp_path, frame):
    robot_store, _ = stores(tmp_path, paired=False)
    rs, bs = socket_pair()

    async def brain():
        await bs.recv()
        await bs.send(protocol.T_HELLO, role="brain", brain_id=BRAIN_ID, name="d",
                      proto=protocol.PROTOCOL_VERSION)
        await bs.recv()
        await bs._ws.send(frame)
        assert (await bs.recv()).get("code") == "bad_pin"

    robot_result, brain_result = run_both(
        robot_handshake(rs, ROBOT_ID, "milo", robot_store, pending_pin="1234"), brain()
    )
    assert isinstance(robot_result, BadPinError), robot_result
    assert brain_result is None, brain_result
    assert not robot_store.is_paired(BRAIN_ID)


@pytest.mark.parametrize("frame", [
    protocol.encode_header("hello", proto=protocol.PROTOCOL_VERSION),
    protocol.encode_header("hello", brain_id=5, proto=protocol.PROTOCOL_VERSION),
    "not json",
])
def test_a_malformed_hello_is_refused_without_crashing(tmp_path, frame):
    robot_store, _ = stores(tmp_path, paired=False)
    rs, bs = socket_pair()

    async def brain():
        await bs.recv()
        await bs._ws.send(frame)

    robot_result, _ = run_both(robot_handshake(rs, ROBOT_ID, "milo", robot_store), brain())
    assert isinstance(robot_result, HandshakeError), robot_result


@pytest.mark.parametrize("fields", [{}, {"response": "zz", "nonce": "00"}, {"response": "00"}])
def test_a_malformed_auth_reply_is_refused_without_crashing(tmp_path, fields):
    robot_store, brain_store = stores(tmp_path, paired=True)
    rs, bs = socket_pair()

    async def brain():
        await bs.recv()
        await bs.send(protocol.T_HELLO, role="brain", brain_id=BRAIN_ID, name="d",
                      proto=protocol.PROTOCOL_VERSION)
        challenge = await bs.recv()
        if fields == {"response": "00"}:  # right response, but no nonce of its own
            proof = auth.respond(brain_store.token_for(ROBOT_ID), bytes.fromhex(challenge["nonce"]))
            await bs.send(protocol.T_AUTH, response=proof.hex())
        else:
            await bs.send(protocol.T_AUTH, **fields)

    robot_result, _ = run_both(robot_handshake(rs, ROBOT_ID, "milo", robot_store), brain())
    assert isinstance(robot_result, HandshakeError), robot_result


# -- protocol versions and tokens from the old method ------------------------


def test_protocol_version_is_3():
    assert protocol.PROTOCOL_VERSION == 3


@pytest.mark.parametrize("robot_proto, update", [(4, "brain"), (2, "robot"), (None, "robot")])
def test_brain_says_which_side_to_update(tmp_path, robot_proto, update):
    _, brain_store = stores(tmp_path, paired=True)
    rs, bs = socket_pair()

    async def robot():
        await rs.send(protocol.T_HELLO, role="robot", robot_id=ROBOT_ID, name="m", proto=robot_proto)
        return await rs.recv()  # the brain still says hello, so the robot can log it

    async def main():
        return await asyncio.wait_for(asyncio.gather(
            robot(), brain_handshake(bs, BRAIN_ID, "desk", "large", brain_store),
            return_exceptions=True,
        ), 5)

    hello, brain_result = asyncio.run(main())
    assert hello["proto"] == protocol.PROTOCOL_VERSION
    assert isinstance(brain_result, VersionMismatchError), brain_result
    assert f"update the {update}" in str(brain_result)


@pytest.mark.parametrize("brain_proto, update", [(2, "brain"), (4, "robot")])
def test_robot_tells_a_mismatched_brain_which_side_to_update(tmp_path, brain_proto, update):
    robot_store, _ = stores(tmp_path, paired=True)
    rs, bs = socket_pair()

    async def brain():
        await bs.recv()
        await bs.send(protocol.T_HELLO, role="brain", brain_id=BRAIN_ID, name="d", proto=brain_proto)
        return await bs.recv()

    robot_result, reply = run_both(robot_handshake(rs, ROBOT_ID, "milo", robot_store), brain())
    assert isinstance(robot_result, VersionMismatchError), robot_result
    assert f"update the {update}" in str(robot_result)
    assert reply.t == protocol.T_ERROR and reply["code"] == f"update_{update}"


def old_method_stores(tmp_path):
    token = secrets.token_bytes(auth.TOKEN_BYTES).hex()
    entry = {"token": token, "name": "old", "priority": 0}
    (tmp_path / "robot.json").write_text(json.dumps({BRAIN_ID: entry}))
    (tmp_path / "brain.json").write_text(json.dumps({ROBOT_ID: entry}))
    return stores(tmp_path, paired=False)


def test_old_tokens_are_refused_and_both_sides_say_to_pair_again(tmp_path):
    robot_store, brain_store = old_method_stores(tmp_path)
    rs, bs = socket_pair()
    robot_result, brain_result = run_both(
        robot_handshake(rs, ROBOT_ID, "milo", robot_store),
        brain_handshake(bs, BRAIN_ID, "desk", "large", brain_store),
    )
    assert isinstance(robot_result, PairAgainError), robot_result
    assert isinstance(brain_result, PairAgainError), brain_result
    assert "paired again" in str(robot_result) and "paired again" in str(brain_result)


def test_an_old_pairing_is_replaced_by_pairing_again(tmp_path):
    robot_store, brain_store = old_method_stores(tmp_path)
    rs, bs = socket_pair()
    run_both(
        robot_handshake(rs, ROBOT_ID, "milo", robot_store, pending_pin="1234"),
        brain_handshake(bs, BRAIN_ID, "desk", "large", brain_store, request_pin=entering("1234")),
    )
    assert robot_store.token_for(BRAIN_ID) == brain_store.token_for(ROBOT_ID) is not None
