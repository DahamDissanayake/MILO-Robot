"""End-to-end over real websockets on localhost: robot server accepts,
pairs, tracks connection state, refuses. Mirrors the old
brain/tests/test_server_integration.py's structure, role-swapped."""

import asyncio
import json
import secrets
import logging

import pytest
import websockets

from milo_common.auth import BRAIN, TOKEN_BYTES, PairedStore, PairingExchange
from milo_common.handshake import HandshakeError, Peer, brain_handshake
from milo_common.protocol import (
    PROTOCOL_VERSION, T_HELLO, T_PAIR_BEGIN, T_PAIR_PIN, MiloSocket,
)

from milo_bridge.config import BridgeConfig
from milo_bridge.net.server import RobotServer


class NullAdvertiser:
    busy = False
    pairing = False

    def start(self):
        pass

    def update(self, **kw):
        for key, value in kw.items():
            if value is not None:
                setattr(self, key, value)

    def stop(self):
        pass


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


def make_server(tmp_path, *, robot_id="milo-1", display=None) -> RobotServer:
    cfg = BridgeConfig(
        robot_id=robot_id, robot_name="milo", data_dir=str(tmp_path / "robot"), robot_ws_port=0,
    )
    return RobotServer(cfg, display=display or FakeDisplay(), runner=None, advertiser=NullAdvertiser())


async def serve(server: RobotServer):
    """Start on an ephemeral port; returns (ws_server, port)."""
    ws_server = await websockets.serve(server._on_connection, "127.0.0.1", 0)
    port = ws_server.sockets[0].getsockname()[1]
    return ws_server, port


async def wait_until(predicate, timeout: float = 5.0) -> None:
    for _ in range(int(timeout / 0.01)):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never became true")


@pytest.fixture()
def paired_stores(tmp_path):
    token = secrets.token_bytes(TOKEN_BYTES)
    robot_store = PairedStore(tmp_path / "robot" / "paired.json")
    robot_store.add("brain-test", token)
    brain_store = PairedStore(tmp_path / "brain" / "paired.json")
    brain_store.add("milo-1", token)
    return robot_store, brain_store


def test_paired_brain_connects_and_is_tracked(tmp_path, paired_stores):
    _, brain_store = paired_stores

    async def main():
        server = make_server(tmp_path)
        ws_server, port = await serve(server)
        try:
            async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                sock = MiloSocket(ws)
                peer = await brain_handshake(sock, "brain-test", "desk", "large", brain_store)
                assert peer.id == "milo-1"
                await wait_until(lambda: server.connected_brain is not None)
                assert server.connected_brain.id == "brain-test"
                assert server.link_state == "connected"
            await wait_until(lambda: server.connected_brain is None)
            assert server.link_state == "disconnected"
        finally:
            ws_server.close()
            await ws_server.wait_closed()

    asyncio.run(main())


def test_unpaired_brain_is_refused_when_not_pairing(tmp_path):
    async def main():
        server = make_server(tmp_path)  # pairing mode off
        ws_server, port = await serve(server)
        try:
            async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                sock = MiloSocket(ws)
                fresh_store = PairedStore(tmp_path / "fresh" / "paired.json")
                with pytest.raises((HandshakeError, websockets.ConnectionClosed)):
                    await brain_handshake(sock, "stranger", "x", "small", fresh_store)
        finally:
            ws_server.close()
            await ws_server.wait_closed()

    asyncio.run(main())


def test_full_pairing_flow_shows_pin_before_connection_and_persists_token(tmp_path):
    async def main():
        display = FakeDisplay()
        server = make_server(tmp_path, display=display)
        ws_server, port = await serve(server)
        try:
            # The key new-architecture assertion: the PIN exists and is
            # "shown on the OLED" *before* any brain connects (the old flow
            # generated it reactively mid-handshake instead).
            pin = await server.pairing.enter_pairing_mode()
            assert display.shown_pins == [pin]
            assert server.pairing.current_pin == pin

            brain_store = PairedStore(tmp_path / "brain" / "paired.json")

            async def request_pin(_robot_name):
                return pin

            async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                sock = MiloSocket(ws)
                peer = await brain_handshake(
                    sock, "brain-test", "desk", "large", brain_store, request_pin=request_pin
                )
                assert peer.id == "milo-1"

            # Pairing mode auto-closes once a brain successfully connects.
            await wait_until(lambda: server.pairing.current_pin is None)

            # Both sides persisted the token -> a plain reconnect authenticates
            # with no PIN prompt at all.
            robot_store = PairedStore(server._cfg.paired_path)
            assert robot_store.token_for("brain-test") == brain_store.token_for("milo-1")

            async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                sock = MiloSocket(ws)
                peer = await brain_handshake(sock, "brain-test", "desk", "large", brain_store)
                assert peer.id == "milo-1"
        finally:
            ws_server.close()
            await ws_server.wait_closed()

    asyncio.run(main())


def test_two_different_brains_can_be_connected_at_once(tmp_path):
    async def main():
        # PairedStore reads its file once at construction time -- tokens
        # must land on disk *before* the server (and its own PairedStore)
        # is built, not after.
        robot_store = PairedStore(tmp_path / "robot" / "paired.json")
        token_a = secrets.token_bytes(TOKEN_BYTES)
        robot_store.add("brain-a", token_a)
        token_b = secrets.token_bytes(TOKEN_BYTES)
        robot_store.add("brain-b", token_b)
        brain_a_store = PairedStore(tmp_path / "a" / "paired.json")
        brain_a_store.add("milo-1", token_a)
        brain_b_store = PairedStore(tmp_path / "b" / "paired.json")
        brain_b_store.add("milo-1", token_b)

        server = make_server(tmp_path)
        ws_server, port = await serve(server)
        try:
            async with websockets.connect(f"ws://127.0.0.1:{port}") as ws_a:
                sock_a = MiloSocket(ws_a)
                await brain_handshake(sock_a, "brain-a", "a", "small", brain_a_store)
                await wait_until(lambda: "brain-a" in server.connected_brains)

                async with websockets.connect(f"ws://127.0.0.1:{port}") as ws_b:
                    sock_b = MiloSocket(ws_b)
                    await brain_handshake(sock_b, "brain-b", "b", "small", brain_b_store)
                    await wait_until(lambda: "brain-b" in server.connected_brains)

                    # First in keeps motion rights; the second just observes
                    # until the webapp explicitly switches them in.
                    assert server.active_brain_id == "brain-a"
                    assert set(server.connected_brains) == {"brain-a", "brain-b"}
        finally:
            ws_server.close()
            await ws_server.wait_closed()

    asyncio.run(main())


def test_same_brain_identity_cannot_connect_twice_concurrently(tmp_path):
    async def main():
        robot_store = PairedStore(tmp_path / "robot" / "paired.json")
        token = secrets.token_bytes(TOKEN_BYTES)
        robot_store.add("brain-a", token)
        brain_store = PairedStore(tmp_path / "a" / "paired.json")
        brain_store.add("milo-1", token)

        server = make_server(tmp_path)
        ws_server, port = await serve(server)
        try:
            async with websockets.connect(f"ws://127.0.0.1:{port}") as ws_first:
                sock_first = MiloSocket(ws_first)
                await brain_handshake(sock_first, "brain-a", "a", "small", brain_store)
                await wait_until(lambda: "brain-a" in server.connected_brains)

                async with websockets.connect(f"ws://127.0.0.1:{port}") as ws_dup:
                    sock_dup = MiloSocket(ws_dup)
                    # The handshake itself succeeds (the duplicate check
                    # only runs once the server knows the connecting peer's
                    # id) -- the server closes it right after instead.
                    await brain_handshake(sock_dup, "brain-a", "a", "small", brain_store)
                    with pytest.raises((HandshakeError, websockets.ConnectionClosed, OSError)):
                        await sock_dup.recv()
        finally:
            ws_server.close()
            await ws_server.wait_closed()

    asyncio.run(main())


def test_active_brain_hands_off_to_the_remaining_one_on_disconnect(tmp_path):
    async def main():
        robot_store = PairedStore(tmp_path / "robot" / "paired.json")
        token_a = secrets.token_bytes(TOKEN_BYTES)
        robot_store.add("brain-a", token_a)
        token_b = secrets.token_bytes(TOKEN_BYTES)
        robot_store.add("brain-b", token_b)
        brain_a_store = PairedStore(tmp_path / "a" / "paired.json")
        brain_a_store.add("milo-1", token_a)
        brain_b_store = PairedStore(tmp_path / "b" / "paired.json")
        brain_b_store.add("milo-1", token_b)

        server = make_server(tmp_path)
        ws_server, port = await serve(server)
        try:
            ws_a = await websockets.connect(f"ws://127.0.0.1:{port}")
            sock_a = MiloSocket(ws_a)
            await brain_handshake(sock_a, "brain-a", "a", "small", brain_a_store)
            await wait_until(lambda: "brain-a" in server.connected_brains)

            async with websockets.connect(f"ws://127.0.0.1:{port}") as ws_b:
                sock_b = MiloSocket(ws_b)
                await brain_handshake(sock_b, "brain-b", "b", "small", brain_b_store)
                await wait_until(lambda: "brain-b" in server.connected_brains)
                assert server.active_brain_id == "brain-a"

                # The *active* brain leaves -- brain-b (still connected)
                # should inherit motion rights rather than being left with
                # none active at all.
                await ws_a.close()
                await wait_until(lambda: "brain-a" not in server.connected_brains)
                assert server.active_brain_id == "brain-b"

            await wait_until(lambda: not server.connected_brains)
            assert server.active_brain_id is None
        finally:
            ws_server.close()
            await ws_server.wait_closed()

    asyncio.run(main())


def test_configured_mcp_port_travels_to_the_brain(tmp_path, paired_stores):
    # mcp_url itself (host + this port) is computed brain-side from the
    # connection's remote address -- see brain/milo_brain/net/connector.py --
    # since the brain is now the one dialing out and can read the robot's
    # address off its own client socket. RobotServer only needs to get the
    # raw port into the handshake correctly.
    _, brain_store = paired_stores

    async def main():
        cfg = BridgeConfig(
            robot_id="milo-1", robot_name="milo", data_dir=str(tmp_path / "robot"),
            robot_ws_port=0, mcp_port=8766,
        )
        server = RobotServer(cfg, display=FakeDisplay(), runner=None, advertiser=NullAdvertiser())
        ws_server, port = await serve(server)
        try:
            async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                sock = MiloSocket(ws)
                peer = await brain_handshake(sock, "brain-test", "desk", "large", brain_store)
                assert peer.mcp_port == 8766
        finally:
            ws_server.close()
            await ws_server.wait_closed()

    asyncio.run(main())


class _FakeSock:
    """Stand-in for a MiloSocket -- just enough to prove disconnect_brain
    called close() with the right args, without a real connection."""

    def __init__(self):
        self.closed_with = None

    async def close(self, code=1000, reason=""):
        self.closed_with = (code, reason)


def test_disconnect_brain_unknown_id_is_a_noop(tmp_path):
    server = make_server(tmp_path)
    assert asyncio.run(server.disconnect_brain("nope")) is False


def test_disconnect_brain_closes_the_connected_brains_socket(tmp_path):
    server = make_server(tmp_path)
    sock = _FakeSock()
    server.connected_brains["brain-1"] = Peer(id="brain-1", name="desk")
    server._brain_socks["brain-1"] = sock
    server.active_brain_id = "brain-1"

    assert asyncio.run(server.disconnect_brain("brain-1")) is True
    assert sock.closed_with == (4003, "disconnected by operator")


# -- pairing limits ----------------------------------------------------------


def wrong_pins(pin: str, count: int) -> list[str]:
    return [p for p in (f"{n:04d}" for n in range(count + 1)) if p != pin][:count]


async def try_pair(tmp_path, port: int, brain_id: str, pin: str) -> str:
    """One brain's whole pairing attempt: "paired", or why it was refused."""
    store = PairedStore(tmp_path / brain_id / "paired.json")

    async def request_pin(_robot_name):
        return pin

    async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
        try:
            await brain_handshake(
                MiloSocket(ws), brain_id, brain_id, "small", store, request_pin=request_pin
            )
        except HandshakeError as exc:
            return str(exc)
        except websockets.ConnectionClosed:
            return "closed"
        return "paired"


async def reach_pairing_step(ws, brain_id: str):
    """Get as far as pair_begin and stop there; returns (sock, pair_begin)."""
    sock = MiloSocket(ws)
    await sock.recv()  # robot hello
    await sock.send(T_HELLO, role="brain", brain_id=brain_id, name=brain_id, proto=PROTOCOL_VERSION)
    begin = await asyncio.wait_for(sock.recv(), 5)
    assert begin.t == T_PAIR_BEGIN
    return sock, begin


def answer(begin, pin: str, brain_id: str) -> dict:
    """The pair_pin fields a brain holding this PIN would send."""
    exchange = PairingExchange(BRAIN, pin, "milo-1", brain_id)
    keys = exchange.finish(bytes.fromhex(begin["pake"]))
    return {"pake": exchange.message.hex(), "confirm": keys.brain_confirm.hex()}


def run_with_server(tmp_path, scenario):
    async def main():
        server = make_server(tmp_path)
        ws_server, port = await serve(server)
        try:
            await asyncio.wait_for(scenario(server, port), 20)
        finally:
            ws_server.close()
            await ws_server.wait_closed()

    asyncio.run(main())


def test_simultaneous_connections_get_at_most_three_guesses(tmp_path):
    async def scenario(server, port):
        pin = await server.pairing.enter_pairing_mode()
        results = await asyncio.gather(*(
            try_pair(tmp_path, port, f"guesser-{i}", guess)
            for i, guess in enumerate(wrong_pins(pin, 12))
        ))
        assert sum("bad_pin" in r for r in results) == 3
        assert "paired" not in results
        assert server.pairing.current_pin is None
        assert server.advertiser.pairing is False

    run_with_server(tmp_path, scenario)


def test_the_pin_stops_working_after_three_wrong_guesses(tmp_path):
    async def scenario(server, port):
        pin = await server.pairing.enter_pairing_mode()
        for i, guess in enumerate(wrong_pins(pin, 3)):
            assert "bad_pin" in await try_pair(tmp_path, port, f"guesser-{i}", guess)
        assert "unpaired" in await try_pair(tmp_path, port, "owner", pin)
        assert server.store.token_for("owner") is None

    run_with_server(tmp_path, scenario)


def test_turning_pairing_on_again_gives_a_fresh_count(tmp_path):
    async def scenario(server, port):
        for round_ in range(2):
            pin = await server.pairing.enter_pairing_mode()
            for i, guess in enumerate(wrong_pins(pin, 2)):
                assert "bad_pin" in await try_pair(tmp_path, port, f"g{round_}-{i}", guess)
        assert server.advertiser.pairing is True
        assert await try_pair(tmp_path, port, "owner", pin) == "paired"

    run_with_server(tmp_path, scenario)


def test_a_wrong_guess_counts_even_if_the_client_hangs_up_at_once(tmp_path):
    async def scenario(server, port):
        pin = await server.pairing.enter_pairing_mode()
        for i, guess in enumerate(wrong_pins(pin, 3)):
            ws = await websockets.connect(f"ws://127.0.0.1:{port}")
            sock, begin = await reach_pairing_step(ws, f"rude-{i}")
            await sock.send(T_PAIR_PIN, **answer(begin, guess, f"rude-{i}"))
            ws.transport.abort()
        await wait_until(lambda: server.pairing.current_pin is None)

    run_with_server(tmp_path, scenario)


def test_a_stalled_pairing_connection_is_dropped_and_the_next_one_pairs(tmp_path):
    async def scenario(server, port):
        server.pairing.ATTEMPT_TIMEOUT_S = 0.3
        pin = await server.pairing.enter_pairing_mode()
        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            sock, _ = await reach_pairing_step(ws, "stalled")
            assert await try_pair(tmp_path, port, "owner", pin) == "paired"
            with pytest.raises(websockets.ConnectionClosed):
                await asyncio.wait_for(sock.recv(), 5)

    run_with_server(tmp_path, scenario)


def test_paired_brain_connects_while_another_brain_is_pairing(tmp_path, paired_stores):
    _, brain_store = paired_stores

    async def scenario(server, port):
        pin = await server.pairing.enter_pairing_mode()
        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws_new:
            sock_new, begin = await reach_pairing_step(ws_new, "newcomer")
            async with websockets.connect(f"ws://127.0.0.1:{port}") as ws_old:
                await asyncio.wait_for(
                    brain_handshake(MiloSocket(ws_old), "brain-test", "desk", "large", brain_store), 5
                )
                await wait_until(lambda: "brain-test" in server.connected_brains)
                # The reconnect leaves the newcomer's pairing window alone.
                assert server.pairing.current_pin == pin
                await sock_new.send(T_PAIR_PIN, **answer(begin, pin, "newcomer"))
                assert (await asyncio.wait_for(sock_new.recv(), 5)).t == "auth_ok"
                await wait_until(lambda: server.pairing.current_pin is None)

    run_with_server(tmp_path, scenario)


@pytest.mark.parametrize("end", ["exit_pairing_mode", "enter_pairing_mode"])
def test_ending_or_restarting_pairing_drops_the_attempt_in_progress(tmp_path, end):
    async def scenario(server, port):
        await server.pairing.enter_pairing_mode()
        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            sock, _ = await reach_pairing_step(ws, "slow")
            await getattr(server.pairing, end)()
            with pytest.raises(websockets.ConnectionClosed):
                await asyncio.wait_for(sock.recv(), 5)
        assert server.store.token_for("slow") is None

    run_with_server(tmp_path, scenario)


def test_the_pin_is_never_logged(tmp_path, caplog, monkeypatch):
    pin = "8642"
    monkeypatch.setattr("milo_bridge.net.pairing.auth.generate_pin", lambda: pin)

    async def scenario(server, port):
        await server.pairing.enter_pairing_mode()
        for i, guess in enumerate(wrong_pins(pin, 3)):
            await try_pair(tmp_path, port, f"guesser-{i}", guess)

    with caplog.at_level(logging.INFO, logger="milo_bridge"):
        run_with_server(tmp_path, scenario)
    messages = [r.getMessage() for r in caplog.records if r.name.startswith("milo")]
    assert messages and not any(pin in m for m in messages)


def test_paired_brains_marks_a_brain_paired_the_old_way(tmp_path):
    path = tmp_path / "robot" / "paired.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"brain-old": {"token": "00" * 32, "name": "desk", "priority": 0}}))
    server = make_server(tmp_path)
    server.store.add("brain-new", secrets.token_bytes(TOKEN_BYTES), name="laptop")

    assert server.paired_brains() == [
        {"id": "brain-new", "name": "laptop"},
        {"id": "brain-old", "name": "desk", "needs_pairing": True},
    ]
