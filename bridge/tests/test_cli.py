import json

import pytest

from milo_bridge import cli
from milo_bridge.config import BridgeConfig
from milo_common.auth import PairedStore


def test_mcp_pair_mints_and_persists_a_token(tmp_path, monkeypatch, capsys):
    cfg = BridgeConfig(data_dir=str(tmp_path))
    monkeypatch.setattr(BridgeConfig, "load", classmethod(lambda cls: cfg))

    cli.main(["mcp-pair", "--name", "my-laptop"])

    out = capsys.readouterr().out
    assert "my-laptop" in out
    store = PairedStore(cfg.paired_path)
    assert store.is_paired("my-laptop")
    # The printed token is the same one that was persisted.
    printed_token = out.strip().splitlines()[-1].split()[-1]
    assert bytes.fromhex(printed_token) == store.token_for("my-laptop")


def test_mcp_pair_refuses_to_clobber_an_existing_peer(tmp_path, monkeypatch, capsys):
    cfg = BridgeConfig(data_dir=str(tmp_path))
    monkeypatch.setattr(BridgeConfig, "load", classmethod(lambda cls: cfg))

    cli.main(["mcp-pair", "--name", "my-laptop"])
    first_token = PairedStore(cfg.paired_path).token_for("my-laptop")

    with pytest.raises(SystemExit):
        cli.main(["mcp-pair", "--name", "my-laptop"])

    assert PairedStore(cfg.paired_path).token_for("my-laptop") == first_token


def test_paired_lists_which_peers_must_be_paired_again(tmp_path, monkeypatch, capsys):
    cfg = BridgeConfig(data_dir=str(tmp_path))
    monkeypatch.setattr(BridgeConfig, "load", classmethod(lambda cls: cfg))
    cfg.paired_path.write_text(json.dumps({"old": {"token": "00" * 32, "name": "o", "priority": 0}}))
    PairedStore(cfg.paired_path).add("new", b"\x01" * 32)

    cli.main(["paired"])

    assert capsys.readouterr().out.splitlines() == ["new", "old (must be paired again)"]
