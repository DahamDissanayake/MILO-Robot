"""The brain's entry point wiring."""

from __future__ import annotations

from milo_brain import __main__ as entry
from milo_brain.config import BrainConfig


def test_connector_and_session_factory_share_one_paired_store(tmp_path, monkeypatch):
    # A second copy would not see a token made by a pairing during this run.
    stores: dict = {}

    class FakeConnector:
        def __init__(self, cfg, *, store, **kwargs):
            stores["connector"] = store

        async def run_forever(self):
            pass

    def fake_build_handler(cfg, rate_tracker, store):
        stores["factory"] = store
        return None, None

    monkeypatch.setattr(BrainConfig, "load", classmethod(lambda cls: BrainConfig(data_dir=str(tmp_path))))
    monkeypatch.setattr(entry, "_build_handler", fake_build_handler)
    monkeypatch.setattr(entry, "RobotConnectorManager", FakeConnector)
    root = entry.logging.getLogger()
    handlers, level = list(root.handlers), root.level
    try:
        entry.main(["--headless"])
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)

    assert stores["connector"] is stores["factory"] is not None
