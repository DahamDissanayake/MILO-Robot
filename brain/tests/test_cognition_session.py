"""End-to-end cognition session against fake pipelines and an in-memory socket."""

import asyncio
import contextlib
import json
import logging
import re
import threading

import numpy as np
import pytest

from milo_common import protocol
from milo_common.handshake import Peer
from milo_common.testing import socket_pair

from milo_brain.llm.agent import CognitionAgent
from milo_brain.pipelines.asr import Transcript
from milo_brain.pipelines.vad import VadSegmenter
from milo_brain.pipelines.vision import FaceObservation
from milo_brain.session import GraphClient, RobotCognitionSession

FS = 16_000
FRAME = FS * 20 // 1000


class FakeAsr:
    def __init__(self):
        self.warmed = 0

    def ensure_loaded(self):
        self.warmed += 1

    def transcribe(self, mono):
        return Transcript(text="hello milo", confidence=0.9)


class FakeVision:
    def __init__(self, match=True):
        self.match = match

    def process_jpeg(self, jpeg):
        return [FaceObservation(bbox=(0, 0, 1, 1), embedding=np.ones(512, np.float32))]


class FakeTts:
    def __init__(self):
        self.warmed = 0

    def ensure_loaded(self):
        self.warmed += 1

    def synthesize(self, text):
        return b"\x00\x01" * FRAME * 2  # two frames of "speech"


class FakeLlm:
    async def chat(self, system, messages, tools=None):
        return {"role": "assistant", "content": '{"reply": "Hey Daham!", "facts": []}'}


class FakeMcp:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.status = {"ok": True, "current_face": "happy"}
        self.connected = True

    async def list_tools(self):
        return []

    async def call_tool(self, tool_name, **arguments):
        # Parameter named tool_name, not name -- set_face takes a kwarg
        # literally called `name`, which would collide.
        self.calls.append((tool_name, arguments))
        if tool_name == "get_status":
            return self.status
        return {"ok": True}


def loud_frame(seed=0):
    rng = np.random.default_rng(seed)
    return rng.normal(0, 8000, (FRAME, 2)).astype(np.int16).tobytes()


def quiet_frame():
    return np.zeros((FRAME, 2), dtype=np.int16).tobytes()


def energy_detector(mono):
    return float(np.sqrt(np.mean(mono.astype(np.float64) ** 2))) > 1000


def build_session(robot_side_answers, mcp=None):
    """Wires a session whose graph calls are answered by a scripted robot."""
    brain_sock, robot_sock = socket_pair()
    graph = GraphClient(brain_sock)
    mcp = mcp if mcp is not None else FakeMcp()
    session = RobotCognitionSession(
        brain_sock,
        Peer(id="milo-1", name="milo"),
        vad=VadSegmenter(is_speech=energy_detector, min_silence_ms=60, pre_roll_frames=2),
        asr=FakeAsr(),
        vision=FakeVision(),
        tts=FakeTts(),
        agent=CognitionAgent(FakeLlm(), graph, mcp),
        graph=graph,
        mcp=mcp,
    )

    async def robot(collected):
        """Answers graph calls like the bridge's GraphApi would; records cmd/tts."""
        while True:
            msg = await robot_sock.recv()
            if msg.t == protocol.T_GRAPH:
                op = msg.get("op")
                reply = robot_side_answers(op, dict(msg.header))
                await robot_sock.send(protocol.T_GRAPH_RESULT, id=msg.get("id"), **reply)
            else:
                collected.append(msg)

    return session, robot_sock, robot, mcp


def test_full_hearing_to_speaking_loop():
    def answers(op, header):
        if op == "match_face":
            return {"match": {"id": 1, "type": "person", "props": {"name": "Daham"}},
                    "similarity": 0.98}
        if op == "neighbors":
            return {"neighbors": []}
        if op == "recent_events":
            return {"nodes": []}
        return {}

    async def main():
        session, robot_sock, robot, mcp = build_session(answers)
        collected: list = []
        session_task = asyncio.create_task(session.run())
        robot_task = asyncio.create_task(robot(collected))
        try:
            await robot_sock.send(protocol.T_VIDEO, payload=b"jpegbytes", ts=0.0)
            await asyncio.sleep(0.05)
            t = 0.0
            for loud in [True] * 10 + [False] * 5:
                await robot_sock.send(
                    protocol.T_AUDIO, payload=loud_frame() if loud else quiet_frame(), ts=t
                )
                t += 0.02
            for _ in range(300):
                if any(name == "set_face" and kwargs.get("name") == "happy" for name, kwargs in mcp.calls):
                    break
                await asyncio.sleep(0.02)
        finally:
            session_task.cancel()
            robot_task.cancel()
        return mcp.calls

    calls = asyncio.run(main())
    assert protocol.T_TTS  # sanity: module import still valid
    set_face_calls = [kwargs["name"] for name, kwargs in calls if name == "set_face"]
    assert "talk_happy" in set_face_calls
    assert set_face_calls[-1] == "happy"  # settles back to the non-talk variant after speaking


def test_off_center_speech_calls_turn_via_mcp():
    def answers(op, header):
        if op == "match_face":
            return {"match": {"id": 1, "type": "person", "props": {"name": "Daham"}}, "similarity": 0.98}
        if op == "neighbors":
            return {"neighbors": []}
        if op == "recent_events":
            return {"nodes": []}
        return {}

    async def main():
        session, robot_sock, robot, mcp = build_session(answers)
        collected: list = []
        session_task = asyncio.create_task(session.run())
        robot_task = asyncio.create_task(robot(collected))
        try:
            await robot_sock.send(protocol.T_VIDEO, payload=b"jpegbytes", ts=0.0)
            await asyncio.sleep(0.05)
            # A hard-panned stereo burst -- clearly off-center -- drives the
            # direction-of-arrival reflex regardless of the exact bearing math.
            t = 0.0
            rng_frames = []
            import numpy as np
            for i in range(10):
                left = np.random.default_rng(i).normal(0, 8000, FRAME).astype(np.int16)
                right = np.zeros(FRAME, dtype=np.int16)  # all energy on the left channel
                rng_frames.append(np.stack([left, right], axis=1).astype(np.int16).tobytes())
            for i, frame in enumerate(rng_frames + [quiet_frame()] * 5):
                await robot_sock.send(protocol.T_AUDIO, payload=frame, ts=t)
                t += 0.02
            for _ in range(300):
                if any(name == "run_pose" for name, _ in mcp.calls):
                    break
                await asyncio.sleep(0.02)
        finally:
            session_task.cancel()
            robot_task.cancel()
        return mcp.calls

    calls = asyncio.run(main())
    turn_calls = [kwargs for name, kwargs in calls if name == "run_pose"]
    assert turn_calls, f"no run_pose call made: {calls}"
    assert turn_calls[0]["name"] in ("turn_left", "turn_right")
    assert "turn" not in [name for name, _ in calls], (
        "reflex must not call the open-ended turn tool -- it never calls stop()"
    )


def test_graph_client_correlates_concurrent_calls():
    async def main():
        brain_sock, robot_sock = socket_pair()
        client = GraphClient(brain_sock)

        async def responder():
            # Answer out of order on purpose.
            first = await robot_sock.recv()
            second = await robot_sock.recv()
            await robot_sock.send(protocol.T_GRAPH_RESULT, id=second.get("id"), value="B")
            await robot_sock.send(protocol.T_GRAPH_RESULT, id=first.get("id"), value="A")

        async def deliver():
            while True:
                msg = await brain_sock.recv()
                client.deliver(dict(msg.header))

        responder_task = asyncio.create_task(responder())
        deliver_task = asyncio.create_task(deliver())
        try:
            a, b = await asyncio.gather(client.call("query"), client.call("neighbors", node_id=1))
            assert a["value"] == "A" and b["value"] == "B"
        finally:
            responder_task.cancel()
            deliver_task.cancel()

    asyncio.run(main())


def test_graph_client_times_out_cleanly():
    async def main():
        brain_sock, _robot_sock = socket_pair()
        client = GraphClient(brain_sock)
        with pytest.raises(asyncio.TimeoutError):
            await client.call("query", timeout=0.05)
        assert client._pending == {}

    asyncio.run(main())


def test_session_records_a_conversation_exchange():
    from milo_brain.conversation import ConversationLog

    def answers(op, header):
        if op == "match_face":
            return {"match": {"id": 1, "type": "person", "props": {"name": "Daham"}}, "similarity": 0.98}
        return {"neighbors": []} if op == "neighbors" else {"nodes": []} if op == "recent_events" else {}

    async def main():
        brain_sock, robot_sock = socket_pair()
        graph = GraphClient(brain_sock)
        convo = ConversationLog()
        session = RobotCognitionSession(
            brain_sock, Peer(id="milo-1", name="milo"),
            vad=VadSegmenter(is_speech=energy_detector, min_silence_ms=60, pre_roll_frames=2),
            asr=FakeAsr(), vision=FakeVision(), tts=FakeTts(),
            agent=CognitionAgent(FakeLlm(), graph, FakeMcp()), graph=graph, mcp=FakeMcp(),
            conversation=convo,
        )

        async def robot():
            while True:
                msg = await robot_sock.recv()
                if msg.t == protocol.T_GRAPH:
                    await robot_sock.send(protocol.T_GRAPH_RESULT, id=msg.get("id"), **answers(msg.get("op"), dict(msg.header)))

        async def deliver_graph_results():
            # This test drives _handle_segment directly instead of running
            # session.run()'s recv loop, so nothing routes T_GRAPH_RESULT
            # frames back to the GraphClient's pending futures -- do that
            # narrow slice of run()'s job here. (Previously _build_context
            # made zero graph calls for an unidentified speaker -- since it
            # now also does keyword recall/recent-events for them too, those
            # calls need their responses delivered or they hang until
            # GraphClient's call() timeout.)
            while True:
                msg = await brain_sock.recv()
                if msg.t == protocol.T_GRAPH_RESULT:
                    graph.deliver(dict(msg.header))

        robot_task = asyncio.create_task(robot())
        deliver_task = asyncio.create_task(deliver_graph_results())
        # Drive one closed speech segment straight through _handle_segment.
        seg = session._vad  # build a segment via the same helper the loop uses
        # Feed loud frames then silence so a segment closes:
        segment = None
        t = 0.0
        for loud in [True] * 10 + [False] * 5:
            segment = session._vad.push(loud_frame() if loud else quiet_frame(), t) or segment
            t += 0.02
        assert segment is not None
        await session._handle_segment(segment)
        robot_task.cancel()
        deliver_task.cancel()
        return convo.recent(5)

    exchanges = asyncio.run(main())
    assert len(exchanges) == 1
    assert exchanges[0].heard == "hello milo"      # FakeAsr transcript
    assert exchanges[0].reply == "Hey Daham!"      # FakeLlm reply


def test_factory_handle_closes_mcp_client_when_connect_fails(tmp_path, monkeypatch):
    """A MiloMcpClient whose connect() raises partway through must still be
    close()'d -- otherwise its AsyncExitStack (partially opened transport)
    leaks. handle() must guard connect() with the same try/finally that
    guards session.run()."""
    import milo_brain.mcp_client as mcp_client_mod
    from milo_common.auth import PairedStore
    from milo_brain.config import BrainConfig
    from milo_brain.session import CognitionSessionFactory

    class FakeFailingMcpClient:
        instances: list["FakeFailingMcpClient"] = []

        def __init__(self, base_url, token, peer_id):
            self.closed = False
            FakeFailingMcpClient.instances.append(self)

        async def connect(self):
            raise RuntimeError("transport opened but initialize() failed")

        async def close(self):
            self.closed = True

    monkeypatch.setattr(mcp_client_mod, "MiloMcpClient", FakeFailingMcpClient)

    cfg = BrainConfig(data_dir=str(tmp_path))
    store = PairedStore(cfg.paired_path)
    store.add("milo-1", token=b"\x01" * 16, name="milo")

    factory = CognitionSessionFactory.__new__(CognitionSessionFactory)
    factory._cfg = cfg
    factory._store = store
    # asr/vision/tts/llm are never touched on the connect-failure path
    # (it raises before agent/session construction), so leave them unset.

    peer = Peer(id="milo-1", name="milo", mcp_url="http://127.0.0.1:9/mcp")

    async def main():
        with pytest.raises(RuntimeError, match="initialize"):
            await factory.handle(sock=None, peer=peer)

    asyncio.run(main())

    assert len(FakeFailingMcpClient.instances) == 1
    assert FakeFailingMcpClient.instances[0].closed is True


def test_factory_wires_rate_tracker_into_the_ollama_client(tmp_path, monkeypatch):
    import milo_brain.pipelines.asr as asr_mod
    import milo_brain.pipelines.tts as tts_mod
    import milo_brain.pipelines.vision as vision_mod
    from milo_brain.config import BrainConfig
    from milo_brain.llm.token_rate import TokenRateTracker
    from milo_brain.session import CognitionSessionFactory

    monkeypatch.setattr(asr_mod, "WhisperAsr", lambda *a, **kw: object())
    monkeypatch.setattr(vision_mod, "FaceVision", lambda *a, **kw: object())
    monkeypatch.setattr(tts_mod, "PiperTts", lambda *a, **kw: object())

    cfg = BrainConfig(brain_id="b", name="n", tier="small", data_dir=str(tmp_path))
    tracker = TokenRateTracker()
    factory = CognitionSessionFactory(cfg, rate_tracker=tracker)
    assert factory._llm._rate_tracker is tracker


def test_session_pipeline_status_reports_vad_and_mcp():
    session, robot_sock, robot, mcp = build_session(lambda op, header: {})
    status = session.pipeline_status()
    assert status["vad"] == ("ready", None)  # energy_detector fake -> LazyLoad default
    assert status["mcp"] == ("ready", None)


def test_session_pipeline_status_omits_mcp_when_none():
    brain_sock, _robot_sock = socket_pair()
    graph = GraphClient(brain_sock)
    session = RobotCognitionSession(
        brain_sock,
        Peer(id="milo-1", name="milo"),
        vad=VadSegmenter(is_speech=energy_detector, min_silence_ms=60),
        asr=FakeAsr(),
        vision=FakeVision(),
        tts=FakeTts(),
        agent=CognitionAgent(FakeLlm(), graph, None),
        graph=graph,
        mcp=None,
    )
    assert "mcp" not in session.pipeline_status()


def test_factory_pipeline_status_before_any_session(tmp_path, monkeypatch):
    import milo_brain.pipelines.asr as asr_mod
    import milo_brain.pipelines.tts as tts_mod
    import milo_brain.pipelines.vision as vision_mod
    from milo_brain.config import BrainConfig
    from milo_brain.llm.token_rate import TokenRateTracker
    from milo_brain.session import CognitionSessionFactory

    class FakePipeline:
        def __init__(self, *a, **kw):
            self.status = "not_loaded"
            self.error = None

    monkeypatch.setattr(asr_mod, "WhisperAsr", FakePipeline)
    monkeypatch.setattr(tts_mod, "PiperTts", FakePipeline)
    monkeypatch.setattr(vision_mod, "FaceVision", FakePipeline)

    cfg = BrainConfig(brain_id="b", name="n", tier="small", data_dir=str(tmp_path))
    factory = CognitionSessionFactory(cfg, rate_tracker=TokenRateTracker())

    assert factory.current_session is None
    status = factory.pipeline_status()
    assert set(status) == {"asr", "tts", "vision"}
    assert status["asr"] == ("not_loaded", None)


def test_factory_current_session_is_tracked_during_handle_and_cleared_after(tmp_path, monkeypatch):
    import milo_brain.pipelines.asr as asr_mod
    import milo_brain.pipelines.tts as tts_mod
    import milo_brain.pipelines.vision as vision_mod
    from milo_brain.config import BrainConfig
    from milo_brain.llm.token_rate import TokenRateTracker
    from milo_brain.session import CognitionSessionFactory

    class FakePipeline:
        def __init__(self, *a, **kw):
            self.status = "ready"
            self.error = None

    monkeypatch.setattr(asr_mod, "WhisperAsr", FakePipeline)
    monkeypatch.setattr(tts_mod, "PiperTts", FakePipeline)
    monkeypatch.setattr(vision_mod, "FaceVision", FakePipeline)

    cfg = BrainConfig(brain_id="b", name="n", tier="small", data_dir=str(tmp_path))
    factory = CognitionSessionFactory(cfg, rate_tracker=TokenRateTracker())

    brain_sock, _robot_sock = socket_pair()
    peer = Peer(id="milo-1", name="milo")  # no mcp_url -> handle() skips MCP entirely

    async def main():
        handle_task = asyncio.create_task(factory.handle(brain_sock, peer))
        await asyncio.sleep(0)  # let handle() construct the session and reach session.run()'s recv()
        assert factory.current_session is not None
        status = factory.pipeline_status()
        assert "vad" in status
        assert "mcp" not in status
        handle_task.cancel()
        try:
            await handle_task
        except asyncio.CancelledError:
            pass
        assert factory.current_session is None

    asyncio.run(main())


def test_warm_up_preloads_asr_and_tts():
    async def main():
        session, robot_sock, robot, mcp = build_session(lambda op, header: {})
        await session._warm_up()
        return session._asr.warmed, session._tts.warmed

    asr_warmed, tts_warmed = asyncio.run(main())
    assert asr_warmed == 1 and tts_warmed == 1


def test_warm_up_survives_a_pipeline_failure():
    async def main():
        session, robot_sock, robot, mcp = build_session(lambda op, header: {})

        def boom():
            raise RuntimeError("model download failed")
        session._asr.ensure_loaded = boom  # ASR can't warm

        await session._warm_up()            # must not raise
        return session._tts.warmed

    assert asyncio.run(main()) == 1         # TTS still warmed despite ASR failing


def test_run_spawns_the_warm_up_task():
    async def main():
        session, robot_sock, robot, mcp = build_session(lambda op, header: {})
        run_task = asyncio.create_task(session.run())
        await asyncio.sleep(0.05)           # let run() start and spawn warm-up
        spawned = session._warmup_task is not None
        run_task.cancel()
        try:
            await run_task
        except asyncio.CancelledError:
            pass
        return spawned

    assert asyncio.run(main()) is True


# -- speech queue -------------------------------------------------------------

class NumberedAsr(FakeAsr):
    """Names each segment after its loudness, and can hold the first one."""

    def __init__(self, hold_first=False, fail_on=()):
        super().__init__()
        self.heard: list[int] = []
        self.fail_on = set(fail_on)
        self.release = threading.Event()
        if not hold_first:
            self.release.set()

    def transcribe(self, mono):
        number = round(int(mono.max()) / 2000)
        self.heard.append(number)
        if len(self.heard) == 1:
            self.release.wait(5)
        if number in self.fail_on:
            raise RuntimeError("asr blew up")
        return Transcript(text=f"segment {number}", confidence=0.9)


class GatedLlm(FakeLlm):
    """Holds every answer to an utterance until released."""

    def __init__(self):
        self.release = asyncio.Event()

    async def chat(self, system, messages, tools=None):
        if "segment" in str(messages):
            await self.release.wait()
        return await super().chat(system, messages, tools)


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class LongTts(FakeTts):
    def synthesize(self, text):
        return bytes(FS * 2 * 2)  # two seconds of 16 kHz mono s16le


class Rig:
    """A running session, plus a robot that answers its graph calls."""

    def __init__(self, asr=None, llm=None, tts=None, clock=None, answer_graph=True, mcp=None,
                 use_tools=False):
        self.brain_sock, self.robot_sock = socket_pair()
        self.graph = GraphClient(self.brain_sock)
        self.asr = asr or NumberedAsr()
        self.answer_graph = answer_graph
        self.received: list = []
        extra = {} if clock is None else {"clock": clock}
        self.session = RobotCognitionSession(
            self.brain_sock,
            Peer(id="milo-1", name="milo"),
            vad=VadSegmenter(is_speech=energy_detector, min_silence_ms=60, pre_roll_frames=2),
            asr=self.asr,
            vision=FakeVision(),
            tts=tts or FakeTts(),
            agent=CognitionAgent(llm or FakeLlm(), self.graph, mcp, use_tools=use_tools),
            graph=self.graph,
            mcp=mcp,
            **extra,
        )

    async def _robot(self):
        while True:
            msg = await self.robot_sock.recv()
            self.received.append(msg)
            if msg.t == protocol.T_GRAPH and self.answer_graph:
                op = msg.get("op")
                reply = {"match": {"id": 1, "type": "person", "props": {"name": "Daham"}}} \
                    if op == "match_face" else {"neighbors": [], "nodes": []}
                await self.robot_sock.send(protocol.T_GRAPH_RESULT, id=msg.get("id"), **reply)

    async def __aenter__(self):
        self.robot_task = asyncio.create_task(self._robot())
        self.run_task = asyncio.create_task(self.session.run())
        return self

    async def __aexit__(self, *exc):
        self.asr.release.set()
        for task in (self.run_task, self.robot_task):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, protocol.ProtocolError):
                await task

    async def say(self, number):
        """One spoken segment, identifiable by its number."""
        loud = np.full((FRAME, 2), number * 2000, dtype=np.int16).tobytes()
        for frame in [loud] * 5 + [quiet_frame()] * 3:
            await self.robot_sock.send(protocol.T_AUDIO, payload=frame, ts=0.0)
        await asyncio.sleep(0.02)

    def tts_count(self):
        return sum(msg.t == protocol.T_TTS for msg in self.received)


async def until(condition):
    for _ in range(300):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never became true")


def test_segments_heard_while_transcribing_are_processed_in_order():
    async def main():
        async with Rig(asr=NumberedAsr(hold_first=True)) as rig:
            for number in (1, 2, 3):
                await rig.say(number)
            rig.asr.release.set()
            await until(lambda: len(rig.asr.heard) == 3)
            return rig.asr.heard

    assert asyncio.run(main()) == [1, 2, 3]


def test_segments_heard_while_the_llm_is_answering_are_processed_in_order():
    async def main():
        llm = GatedLlm()
        async with Rig(llm=llm) as rig:
            for number in (1, 2, 3):
                await rig.say(number)
            assert rig.asr.heard == [1]
            llm.release.set()
            await until(lambda: len(rig.asr.heard) == 3)
            return rig.asr.heard

    assert asyncio.run(main()) == [1, 2, 3]


def test_full_queue_drops_the_oldest_waiting_segment_and_logs_it(caplog):
    async def main():
        async with Rig(asr=NumberedAsr(hold_first=True)) as rig:
            for number in (1, 2, 3, 4, 5):
                await rig.say(number)
            rig.asr.release.set()
            await until(lambda: len(rig.asr.heard) == 4)
            await asyncio.sleep(0.05)
            return rig.asr.heard

    with caplog.at_level(logging.WARNING, logger="milo_brain.session"):
        heard = asyncio.run(main())
    assert heard == [1, 3, 4, 5]
    drops = [r for r in caplog.records if "dropping the oldest" in r.getMessage()]
    assert len(drops) == 1


def test_speech_captured_while_milo_speaks_is_not_queued():
    async def main():
        clock = Clock()
        async with Rig(tts=LongTts(), clock=clock) as rig:
            await rig.say(1)
            await until(lambda: rig.tts_count() == 100)
            clock.now += 1.0  # mid-playback, although every chunk is already sent
            await rig.say(2)
            clock.now += 1.6  # began inside the half second after playback
            await rig.say(3)
            clock.now += 1.0
            await rig.say(4)
            await until(lambda: len(rig.asr.heard) == 2)
            return rig.asr.heard

    assert asyncio.run(main()) == [1, 4]


def test_speech_captured_before_milo_speaks_is_kept():
    async def main():
        clock = Clock()
        llm = GatedLlm()
        async with Rig(llm=llm, tts=LongTts(), clock=clock) as rig:
            await rig.say(1)
            clock.now += 1.0
            await rig.say(2)  # captured before the reply to 1 starts
            clock.now += 1.0
            llm.release.set()
            await until(lambda: len(rig.asr.heard) == 2)
            return rig.asr.heard

    assert asyncio.run(main()) == [1, 2]


def test_back_to_back_replies_extend_the_speaking_period():
    async def main():
        clock = Clock()
        llm = GatedLlm()
        async with Rig(llm=llm, tts=LongTts(), clock=clock) as rig:
            await rig.say(1)
            clock.now += 1.0
            await rig.say(2)
            clock.now += 1.0
            llm.release.set()  # two 2 s replies are sent at once: 4 s of playback
            await until(lambda: rig.tts_count() == 200)
            clock.now += 3.0
            await rig.say(3)
            clock.now += 2.0
            await rig.say(4)
            await until(lambda: len(rig.asr.heard) == 3)
            return rig.asr.heard

    assert asyncio.run(main()) == [1, 2, 4]


def test_audio_video_and_graph_keep_flowing_during_a_segment():
    async def main():
        async with Rig(asr=NumberedAsr(hold_first=True)) as rig:
            await rig.say(1)
            await rig.robot_sock.send(protocol.T_VIDEO, payload=b"jpeg", ts=0.0)
            await until(lambda: rig.session._current_person is not None)  # graph round trip
            await rig.say(2)  # audio still segmented and queued
            still_held = rig.asr.heard == [1]
            rig.asr.release.set()
            await until(lambda: rig.asr.heard == [1, 2])
            return still_held

    assert asyncio.run(main()) is True


def test_an_error_in_one_segment_does_not_stop_the_next():
    async def main():
        async with Rig(asr=NumberedAsr(hold_first=True, fail_on={1})) as rig:
            await rig.say(1)
            await rig.say(2)
            rig.asr.release.set()
            await until(lambda: rig.tts_count() > 0)
            return rig.asr.heard

    assert asyncio.run(main()) == [1, 2]


class _HungLlm(FakeLlm):
    async def chat(self, system, messages, tools=None):
        await asyncio.Event().wait()  # warm-up and replies never finish


@pytest.mark.parametrize("ending", ["cancelled", "disconnected"])
def test_nothing_keeps_running_after_the_session_ends(ending):
    async def main():
        rig = Rig(llm=_HungLlm(), answer_graph=False)
        async with rig:
            await rig.say(1)  # worker stuck on a graph call or the LLM
            await rig.say(2)  # waiting
            await rig.robot_sock.send(protocol.T_VIDEO, payload=b"jpeg", ts=0.0)
            await asyncio.sleep(0.05)  # video task stuck on match_face
            if ending == "cancelled":
                rig.run_task.cancel()
            else:
                await rig.brain_sock._ws.outbox.put(b"stray")  # recv() raises
            with contextlib.suppress(asyncio.CancelledError, protocol.ProtocolError):
                await asyncio.wait_for(asyncio.shield(rig.run_task), 2)
            assert rig.run_task.done()
            left = asyncio.all_tasks() - {asyncio.current_task(), rig.robot_task}
            heard = list(rig.asr.heard)
        return left, heard

    left, heard = asyncio.run(main())
    assert left == set()
    assert heard == [1]


def test_session_ends_even_if_segment_handling_swallows_the_cancel():
    async def main():
        rig = Rig()

        async def stubborn(segment):
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.Event().wait()

        rig.session._handle_segment = stubborn
        async with rig:
            await rig.say(1)
            rig.run_task.cancel()
            done, _ = await asyncio.wait({rig.run_task}, timeout=2)
            assert done

    asyncio.run(main())


class SpeakingMcp(FakeMcp):
    """A bridge that lists `speak`, which plays audio on the robot itself."""

    async def list_tools(self):
        return [{"type": "function", "function": {"name": name, "parameters": {}}}
                for name in ("set_face", "speak")]


class SpeakCallingLlm(FakeLlm):
    """Calls `speak` on an utterance whether or not it was offered."""

    def __init__(self):
        self.prompts: list[str] = []
        self.offered: list[str] = []
        self.tool_results: list[str] = []

    async def chat(self, system, messages, tools=None):
        if "segment" not in str(messages):
            return await super().chat(system, messages, tools)  # warm-up
        self.prompts.append(system)
        self.offered += [tool["function"]["name"] for tool in tools or []]
        if messages[-1]["role"] != "tool":
            call = {"function": {"name": "speak", "arguments": {"text": "Ooh, hello!"}}}
            return {"role": "assistant", "content": "", "tool_calls": [call]}
        self.tool_results.append(messages[-1]["content"])
        return await super().chat(system, messages, tools)


def test_a_conversation_turn_cannot_speak_outside_the_reply():
    """Audio played by the `speak` tool would have no speaking period, so Milo
    would hear it and answer himself."""

    async def main():
        llm, mcp = SpeakCallingLlm(), SpeakingMcp()
        async with Rig(llm=llm, mcp=mcp, use_tools=True) as rig:
            await rig.say(1)
            await until(lambda: rig.tts_count() > 0)  # the normal reply still plays
        return llm, [name for name, _ in mcp.calls]

    llm, called = asyncio.run(main())
    assert set(llm.offered) == {"set_face"}
    assert not re.search(r"\bspeak\b", llm.prompts[0])
    assert "speak" not in called
    assert json.loads(llm.tool_results[0])["ok"] is False
