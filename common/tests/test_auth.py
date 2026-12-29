import json
import logging
import secrets
import sys
from pathlib import Path

import pytest

from milo_common import auth


def new_token() -> bytes:
    return secrets.token_bytes(auth.TOKEN_BYTES)


def test_pin_is_four_digits():
    for _ in range(50):
        pin = auth.generate_pin()
        assert len(pin) == 4 and pin.isdigit()


def pair(robot_pin="1234", brain_pin="1234", robot_ids=("robot-a", "brain-a"), brain_ids=None):
    """Run both sides of the key exchange; returns (robot_keys, brain_keys)."""
    robot = auth.PairingExchange(auth.ROBOT, robot_pin, *robot_ids)
    brain = auth.PairingExchange(auth.BRAIN, brain_pin, *(brain_ids or robot_ids))
    return robot.finish(brain.message), brain.finish(robot.message)


def test_pairing_twice_with_the_same_pin_and_ids_gives_different_tokens():
    first, _ = pair()
    second, _ = pair()
    assert first.token != second.token


def test_the_right_pin_gives_both_sides_the_same_keys():
    robot, brain = pair()
    assert robot == brain
    assert len(robot.token) == auth.TOKEN_BYTES == 32
    # Separate labels per side, and neither proof is the token itself.
    assert len({robot.token, robot.robot_confirm, robot.brain_confirm}) == 3


@pytest.mark.parametrize("brain", [
    {"brain_pin": "4321"},
    {"brain_ids": ("robot-a", "brain-b")},
    {"brain_ids": ("robot-b", "brain-a")},
])
def test_a_different_pin_or_id_gives_different_keys(brain):
    robot_keys, brain_keys = pair(**brain)
    assert robot_keys.token != brain_keys.token
    assert robot_keys.brain_confirm != brain_keys.brain_confirm
    assert robot_keys.robot_confirm != brain_keys.robot_confirm


def test_pairing_keys_do_not_show_secrets_when_printed():
    keys, _ = pair()
    assert keys.token.hex() not in repr(keys) and repr(keys.token) not in repr(keys)


def test_challenge_response_roundtrip():
    token = new_token()
    challenge = auth.make_challenge()
    response = auth.respond(token, challenge)
    assert auth.verify(token, challenge, response)


def test_wrong_token_refused():
    good = new_token()
    bad = new_token()
    challenge = auth.make_challenge()
    assert not auth.verify(good, challenge, auth.respond(bad, challenge))


def test_replayed_response_refused_on_new_session():
    token = new_token()
    old_challenge = auth.make_challenge()
    replayed = auth.respond(token, old_challenge)
    new_challenge = auth.make_challenge()
    assert not auth.verify(token, new_challenge, replayed)


def test_paired_store_roundtrip(tmp_path: Path):
    store = auth.PairedStore(tmp_path / "paired.json")
    token = new_token()
    store.add("brain-1", token, name="laptop", priority=2)

    reloaded = auth.PairedStore(tmp_path / "paired.json")
    assert reloaded.is_paired("brain-1")
    assert reloaded.token_for("brain-1") == token
    assert reloaded.priority_for("brain-1") == 2
    assert reloaded.name_for("brain-1") == "laptop"
    assert not reloaded.is_paired("brain-2")

    reloaded.remove("brain-1")
    assert not auth.PairedStore(tmp_path / "paired.json").is_paired("brain-1")


def test_name_for_unknown_peer_falls_back_to_the_id():
    store = auth.PairedStore(Path("unused-does-not-exist.json"))
    assert store.name_for("stranger") == "stranger"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file permissions only")
def test_paired_store_file_is_not_world_or_group_readable(tmp_path: Path):
    store = auth.PairedStore(tmp_path / "paired.json")
    store.add("brain-1", new_token(), name="laptop")
    mode = (tmp_path / "paired.json").stat().st_mode & 0o777
    assert mode == 0o600


def old_method_file(tmp_path: Path) -> tuple[Path, bytes]:
    """paired.json as written before tokens carried a scheme marker."""
    token = new_token()
    path = tmp_path / "paired.json"
    path.write_text(json.dumps({"old-peer": {"token": token.hex(), "name": "desk", "priority": 3}}))
    return path, token


def test_tokens_from_the_old_method_are_not_accepted(tmp_path: Path, caplog):
    path, token = old_method_file(tmp_path)
    with caplog.at_level(logging.WARNING, logger="milo_common"):
        store = auth.PairedStore(path)
    assert store.token_for("old-peer") is None
    assert not store.is_paired("old-peer")
    assert store.peer_ids() == []
    assert store.stale_ids() == ["old-peer"]
    assert store.needs_repairing("old-peer")
    assert store.name_for("old-peer") == "desk"
    assert "paired again" in caplog.text and "desk" in caplog.text
    assert token.hex() not in caplog.text


def test_pairing_again_replaces_the_old_entry(tmp_path: Path):
    path, _ = old_method_file(tmp_path)
    token = new_token()
    auth.PairedStore(path).add("old-peer", token, name="desk")
    reloaded = auth.PairedStore(path)
    assert reloaded.token_for("old-peer") == token
    assert not reloaded.needs_repairing("old-peer")
    assert reloaded.stale_ids() == []
    assert json.loads(path.read_text())["old-peer"]["scheme"] == auth.TOKEN_SCHEME
