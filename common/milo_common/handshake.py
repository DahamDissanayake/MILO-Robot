"""Connection handshake, both sides. Message order is fixed regardless of
which side dialed the TCP connection: the robot always sends ``hello``
first (the robot is the WebSocket *server* -- see bridge/milo_bridge/net/
server.py -- and the brain is the *client* that discovers and dials it).

Paired flow (mutual auth):
    robot -> hello {role, robot_id, name, proto}
    brain -> hello {role, brain_id, name, tier, proto}
    robot -> challenge {nonce}                       # robot authenticates brain
    brain -> auth {response, nonce}                  # + brain's own challenge
    robot -> auth {response}                         # robot proves itself
    brain -> auth_ok {}

Pairing flow (first contact; trust anchor = a PIN already showing on the
robot's OLED before the brain ever connects -- see
bridge/milo_bridge/net/pairing.py):
    robot -> pair_begin {pake}                # SPAKE2 message, side A
    brain -> pair_pin {pake, confirm}         # SPAKE2 message, side B + proof of the key
    robot -> auth_ok {confirm}                # robot's proof; it saves the token
                                              # brain checks the proof, then saves it
    robot -> error {code:"bad_pin"} + disconnect  (PIN wrong or reply malformed)

Neither the PIN nor the token ever crosses the network (see auth.py).

Refusals the brain can act on: ``update_brain`` / ``update_robot`` (the protocol
versions differ) and ``pair_again`` (the stored token is from the old method).
"""

from __future__ import annotations

import asyncio
import hmac
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, nullcontext, suppress
from dataclasses import dataclass

from . import auth, protocol
from .auth import PairedStore
from .protocol import MiloSocket, PROTOCOL_VERSION, ProtocolError

# What a socket read raises for a frame that is not a message.
_BAD_FRAME = (ProtocolError, UnicodeError, RecursionError)


class HandshakeError(Exception):
    """Authentication or pairing failed; the connection must be closed."""


class BadPinError(HandshakeError):
    """A pairing proof was checked against the PIN and did not match."""


class PairAgainError(HandshakeError):
    """A stored token is from the old method; the two must be paired again."""


class VersionMismatchError(HandshakeError):
    """The two sides speak different protocol versions."""


@dataclass(frozen=True)
class Peer:
    """The authenticated party on the other end of the socket."""

    id: str
    name: str
    tier: str = ""
    mcp_port: int = 0   # the robot's MCP server port, carried in its T_HELLO
    mcp_url: str = ""   # computed brain-side from mcp_port + the connection's remote address (see server.py)


async def _recv(sock: MiloSocket) -> protocol.Message:
    try:
        return await sock.recv()
    except _BAD_FRAME as exc:
        raise HandshakeError("malformed message") from exc


async def _expect(sock: MiloSocket, expected_type: str) -> protocol.Message:
    msg = await _recv(sock)
    if msg.t == protocol.T_ERROR:
        raise HandshakeError(f"peer error: {msg.get('code')}")
    if msg.t != expected_type:
        raise HandshakeError(f"expected {expected_type!r}, got {msg.t!r}")
    return msg


def _hex_field(msg: protocol.Message, key: str) -> bytes:
    try:
        return bytes.fromhex(msg[key])
    except (KeyError, TypeError, ValueError) as exc:
        raise HandshakeError(f"malformed {msg.t!r} message: {key}") from exc


def _id_field(msg: protocol.Message, key: str) -> str:
    value = msg.get(key)
    try:
        if isinstance(value, str) and value.encode():
            return value
    except UnicodeError:
        pass
    raise HandshakeError(f"malformed {msg.t!r} message: {key}")


def _outdated_side(robot_proto: object, brain_proto: object) -> str:
    """Which side to update when the versions differ. A missing or odd value
    can only come from something older than what we speak."""
    def number(proto: object) -> int:
        return proto if isinstance(proto, int) else 0

    return "brain" if number(robot_proto) > number(brain_proto) else "robot"


async def robot_handshake(
    sock: MiloSocket,
    robot_id: str,
    robot_name: str,
    store: PairedStore,
    pending_pin: str | None = None,
    mcp_port: int = 0,
    pairing: Callable[[], AbstractAsyncContextManager[str | None]] | None = None,
) -> Peer:
    """Run the robot side. ``pending_pin`` is a PIN already generated and
    shown on the OLED *before* this connection arrived -- the caller owns
    when/how it's displayed (see bridge/milo_bridge/net/pairing.py). Its
    absence means "not currently in pairing mode", so an unpaired brain is
    refused outright, same as before. ``pairing`` replaces ``pending_pin``
    for a caller that limits attempts: it is entered only for an unpaired
    brain, yields the PIN valid at that moment (or None), and sees a
    BadPinError raised out of it for each wrong guess. ``mcp_port`` is this robot's
    movement/face/speech/IMU MCP server port, advertised to the brain so
    it can reach it without a second discovery mechanism."""
    await sock.send(
        protocol.T_HELLO, role="robot", robot_id=robot_id, name=robot_name,
        proto=PROTOCOL_VERSION, mcp_port=mcp_port,
    )
    hello = await _expect(sock, protocol.T_HELLO)
    proto = hello.get("proto")
    if proto != PROTOCOL_VERSION:
        side = _outdated_side(PROTOCOL_VERSION, proto)
        # A brain too old to check the version itself shows this code.
        with suppress(Exception):
            await sock.send(protocol.T_ERROR, code=f"update_{side}")
        raise VersionMismatchError(
            f"protocol version mismatch (robot {PROTOCOL_VERSION}, brain {proto}): update the {side}"
        )
    peer = Peer(
        id=_id_field(hello, "brain_id"), name=hello.get("name", ""), tier=hello.get("tier", ""),
    )

    token = store.token_for(peer.id)
    if token is None:
        try:
            async with pairing() if pairing else nullcontext(pending_pin) as pin:
                if pin is None:
                    if store.needs_repairing(peer.id):
                        await sock.send(protocol.T_ERROR, code="pair_again")
                        raise PairAgainError(
                            f"brain {peer.name or peer.id} must be paired again: "
                            "turn on pairing mode"
                        )
                    await sock.send(protocol.T_ERROR, code="unpaired")
                    raise HandshakeError(f"brain {peer.id} is not paired")
                return await _robot_pairing(sock, robot_id, peer, store, pin)
        except BadPinError:
            # Told only after the guess has been counted, so hanging up
            # cannot dodge the count.
            with suppress(Exception):
                await sock.send(protocol.T_ERROR, code="bad_pin")
            raise

    # Authenticate the brain.
    nonce = auth.make_challenge()
    await sock.send(protocol.T_CHALLENGE, nonce=nonce.hex())
    reply = await _expect(sock, protocol.T_AUTH)
    if not auth.verify(token, nonce, _hex_field(reply, "response")):
        await sock.send(protocol.T_ERROR, code="bad_auth")
        raise HandshakeError(f"brain {peer.id} failed authentication")
    # Prove ourselves to the brain.
    await sock.send(
        protocol.T_AUTH, response=auth.respond(token, _hex_field(reply, "nonce")).hex()
    )
    await _expect(sock, protocol.T_AUTH_OK)
    return peer


async def _robot_pairing(
    sock: MiloSocket,
    robot_id: str,
    peer: Peer,
    store: PairedStore,
    pin: str,
) -> Peer:
    exchange = await asyncio.to_thread(auth.PairingExchange, auth.ROBOT, pin, robot_id, peer.id)
    await sock.send(protocol.T_PAIR_BEGIN, pake=exchange.message.hex())
    # Once the robot has asked, anything but a valid proof or the brain giving
    # up is a failed attempt and counts.
    try:
        reply = await sock.recv()
    except _BAD_FRAME as exc:
        raise BadPinError("pairing failed: malformed reply") from exc
    if reply.t == protocol.T_ERROR:
        raise HandshakeError(f"peer error: {reply.get('code')}")
    keys = await asyncio.to_thread(_check_brain_proof, exchange, reply)
    # Only now does the robot prove anything back, or keep anything.
    store.add(peer.id, keys.token, name=peer.name)
    await sock.send(protocol.T_AUTH_OK, confirm=keys.robot_confirm.hex())
    return peer


def _check_brain_proof(
    exchange: auth.PairingExchange, reply: protocol.Message
) -> auth.PairingKeys:
    """The brain's keys if its reply proves it has them, else BadPinError. The
    caller must not send anything before this error is counted: see
    robot_handshake."""
    try:
        if reply.t != protocol.T_PAIR_PIN:
            raise HandshakeError(f"expected pair_pin, got {reply.t!r}")
        keys = exchange.finish(_hex_field(reply, "pake"))
        if not hmac.compare_digest(_hex_field(reply, "confirm"), keys.brain_confirm):
            raise HandshakeError("wrong PIN")
    except Exception as exc:  # spake2 raises many types on a bad message
        raise BadPinError(f"pairing failed: {str(exc) or type(exc).__name__}") from exc
    return keys


async def brain_handshake(
    sock: MiloSocket,
    brain_id: str,
    brain_name: str,
    tier: str,
    store: PairedStore,
    request_pin: Callable[[str], Awaitable[str | None]] | None = None,
) -> Peer:
    """Run the brain (client) side. ``request_pin(robot_name)`` asks the user to
    type the PIN shown on the robot; None/absent declines pairing."""
    hello = await _expect(sock, protocol.T_HELLO)
    peer = Peer(
        id=_id_field(hello, "robot_id"), name=hello.get("name", ""),
        mcp_port=hello.get("mcp_port", 0),
    )
    await sock.send(
        protocol.T_HELLO,
        role="brain",
        brain_id=brain_id,
        name=brain_name,
        tier=tier,
        proto=PROTOCOL_VERSION,
    )
    # Checked after our hello, so the robot learns our version too.
    proto = hello.get("proto")
    if proto != PROTOCOL_VERSION:
        side = _outdated_side(proto, PROTOCOL_VERSION)
        raise VersionMismatchError(
            f"{peer.name or peer.id} runs protocol {proto} and this brain runs "
            f"{PROTOCOL_VERSION}: update the {side}"
        )
    pair_again = (
        f"{peer.name or peer.id} must be paired again: turn on pairing mode on "
        "the robot's dashboard, then connect"
    )

    first = await _recv(sock)
    if first.t == protocol.T_ERROR:
        code = first.get("code")
        if code == "pair_again" or (code == "unpaired" and store.needs_repairing(peer.id)):
            raise PairAgainError(pair_again)
        raise HandshakeError(f"robot refused: {code}")

    if first.t == protocol.T_PAIR_BEGIN:
        if request_pin is None:
            await sock.send(protocol.T_ERROR, code="pairing_disabled")
            raise HandshakeError("robot wants to pair but pairing is disabled")
        pin = await request_pin(peer.name or peer.id)
        if not pin:
            await sock.send(protocol.T_ERROR, code="pairing_cancelled")
            raise HandshakeError("user cancelled pairing")
        robot_message = _hex_field(first, "pake")
        exchange = await asyncio.to_thread(
            auth.PairingExchange, auth.BRAIN, pin, peer.id, brain_id
        )
        try:
            keys = await asyncio.to_thread(exchange.finish, robot_message)
        except Exception as exc:  # spake2 raises many types on a bad message
            raise HandshakeError("malformed pairing message from the robot") from exc
        await sock.send(
            protocol.T_PAIR_PIN,
            pake=exchange.message.hex(),
            confirm=keys.brain_confirm.hex(),
        )
        reply = await _expect(sock, protocol.T_AUTH_OK)
        if not hmac.compare_digest(_hex_field(reply, "confirm"), keys.robot_confirm):
            raise HandshakeError(f"robot {peer.id} failed key confirmation")
        store.add(peer.id, keys.token, name=peer.name)
        return peer

    if first.t != protocol.T_CHALLENGE:
        raise HandshakeError(f"expected challenge or pair_begin, got {first.t!r}")
    token = store.token_for(peer.id)
    if token is None:
        await sock.send(protocol.T_ERROR, code="unknown_robot")
        if store.needs_repairing(peer.id):
            raise PairAgainError(pair_again)
        raise HandshakeError(f"robot {peer.id} not in paired store")
    # Answer the robot's challenge and issue our own.
    my_nonce = auth.make_challenge()
    await sock.send(
        protocol.T_AUTH,
        response=auth.respond(token, _hex_field(first, "nonce")).hex(),
        nonce=my_nonce.hex(),
    )
    reply = await _expect(sock, protocol.T_AUTH)
    if not auth.verify(token, my_nonce, _hex_field(reply, "response")):
        await sock.send(protocol.T_ERROR, code="bad_auth")
        raise HandshakeError(f"robot {peer.id} failed authentication")
    await sock.send(protocol.T_AUTH_OK)
    return peer
