"""Pairing and session authentication.

Pairing (once per robot/brain pair):
    1. Robot shows a 4-digit PIN on its OLED.
    2. User types the PIN into the brain UI.
    3. Both sides run SPAKE2 with the PIN as the password (robot is side A,
       brain is side B, bound to both ids). SPAKE2 turns the short PIN into a
       strong shared key: a recording of the exchange does not let anyone test
       PIN guesses, and someone taking part gets one guess per attempt.
    4. Each side proves it holds the same key (HMAC over the transcript, with a
       different label per side), and only then saves
       ``token = HKDF-SHA256(key, salt=robot_id|brain_id)``
       (``~/.milo/paired.json`` on the Pi,
       ``~/.milo-brain/paired.json`` on the brain).

Session handshake (every connection):
    robot -> brain: fresh random challenge nonce
    brain -> robot: HMAC-SHA256(token, nonce)
    Robot verifies with a constant-time compare; a wrong token or a replayed
    response for a stale nonce fails because every session gets a new nonce.
    The same primitive runs in reverse so the brain also authenticates the robot.

Stored tokens carry a scheme marker. Tokens written before SPAKE2 came from the
PIN alone, so they have no marker and are not accepted: that peer must be
paired again.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from spake2 import SPAKE2_A, SPAKE2_B

log = logging.getLogger(__name__)

PIN_LENGTH = 4
TOKEN_BYTES = 32
NONCE_BYTES = 16
TOKEN_SCHEME = "spake2-v1"

# The two sides of a pairing.
ROBOT = "robot"
BRAIN = "brain"


def generate_pin() -> str:
    """4-digit pairing PIN, zero-padded, from a CSPRNG."""
    return f"{secrets.randbelow(10 ** PIN_LENGTH):0{PIN_LENGTH}d}"


def _hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int = TOKEN_BYTES) -> bytes:
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    okm = b""
    block = b""
    counter = 1
    while len(okm) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        okm += block
        counter += 1
    return okm[:length]


@dataclass(frozen=True)
class PairingKeys:
    """What one side gets from the key exchange. The two sides hold equal
    values only if they used the same PIN and ids."""

    token: bytes = field(repr=False)
    brain_confirm: bytes = field(repr=False)  # the brain's proof that it has the key
    robot_confirm: bytes = field(repr=False)  # the robot's proof


class PairingExchange:
    """One side of one SPAKE2 pairing: send ``message``, then pass the other
    side's message to ``finish``. Single use.

    Both calls are pure-Python curve arithmetic, slow on a Pi Zero, so async
    callers run them with ``asyncio.to_thread``.
    """

    def __init__(self, role: str, pin: str, robot_id: str, brain_id: str):
        self._role = role
        self._robot_id = robot_id.encode()
        self._brain_id = brain_id.encode()
        side = {ROBOT: SPAKE2_A, BRAIN: SPAKE2_B}[role]
        self._spake = side(pin.encode(), idA=self._robot_id, idB=self._brain_id)
        self.message: bytes = self._spake.start()

    def finish(self, peer_message: bytes) -> PairingKeys:
        """Raises (spake2.SPAKEError, ValueError and others) on a message that
        is not a valid one from the other side."""
        key = self._spake.finish(peer_message)
        robot_msg, brain_msg = self.message, peer_message
        if self._role == BRAIN:
            robot_msg, brain_msg = brain_msg, robot_msg
        # Length-prefixed, so no two different transcripts read the same.
        transcript = b"".join(
            len(part).to_bytes(4, "big") + part
            for part in (self._robot_id, self._brain_id, robot_msg, brain_msg)
        )
        salt = self._robot_id + b"|" + self._brain_id
        confirm_key = _hkdf_sha256(key, salt=salt, info=b"milo-pairing-v2 confirm")

        def proof(label: bytes) -> bytes:
            return hmac.new(confirm_key, label + transcript, hashlib.sha256).digest()

        return PairingKeys(
            token=_hkdf_sha256(key, salt=salt, info=b"milo-pairing-v2"),
            brain_confirm=proof(b"brain"),
            robot_confirm=proof(b"robot"),
        )


def make_challenge() -> bytes:
    """Fresh random nonce; never reuse across sessions."""
    return secrets.token_bytes(NONCE_BYTES)


def respond(token: bytes, challenge: bytes) -> bytes:
    return hmac.new(token, challenge, hashlib.sha256).digest()


def verify(token: bytes, challenge: bytes, response: bytes) -> bool:
    return hmac.compare_digest(respond(token, challenge), response)


class PairedStore:
    """Persistent map of paired peer ids -> token + metadata, stored as JSON.

    Only entries with the current scheme marker count as paired. Older ones are
    kept (``stale_ids``) so both sides can tell the user to pair again.
    """

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self._peers: dict[str, dict] = {}
        if self.path.exists():
            self._peers = json.loads(self.path.read_text(encoding="utf-8"))
        for peer_id in self.stale_ids():
            log.warning(
                "%s (%s) was paired the old way and must be paired again",
                self.name_for(peer_id), peer_id,
            )

    def add(self, peer_id: str, token: bytes, *, name: str = "", priority: int = 0) -> None:
        self._peers[peer_id] = {
            "token": token.hex(),
            "name": name,
            "priority": priority,
            "scheme": TOKEN_SCHEME,
        }
        self._save()

    def remove(self, peer_id: str) -> None:
        self._peers.pop(peer_id, None)
        self._save()

    def token_for(self, peer_id: str) -> bytes | None:
        if not self.is_paired(peer_id):
            return None
        return bytes.fromhex(self._peers[peer_id]["token"])

    def priority_for(self, peer_id: str) -> int:
        entry = self._peers.get(peer_id)
        return entry["priority"] if entry else 0

    def name_for(self, peer_id: str) -> str:
        entry = self._peers.get(peer_id)
        return entry["name"] if entry else peer_id

    def is_paired(self, peer_id: str) -> bool:
        entry = self._peers.get(peer_id)
        return entry is not None and entry.get("scheme") == TOKEN_SCHEME

    def needs_repairing(self, peer_id: str) -> bool:
        """True for a peer whose stored token is from the old method."""
        return peer_id in self._peers and not self.is_paired(peer_id)

    def peer_ids(self) -> list[str]:
        return [peer_id for peer_id in self._peers if self.is_paired(peer_id)]

    def stale_ids(self) -> list[str]:
        return [peer_id for peer_id in self._peers if not self.is_paired(peer_id)]

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._peers, indent=2), encoding="utf-8")
        os.chmod(self.path, 0o600)
