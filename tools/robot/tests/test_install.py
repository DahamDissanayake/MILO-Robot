import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROBOT = Path(__file__).resolve().parents[1]

# The installer is a Linux script; Windows has no real bash or symlinks for it.
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="install.sh runs on Linux")

FAKES = {
    "id": "echo 0",
    "chown": 'echo "chown $*" >>"$LOG"',
    "runuser": 'echo "runuser $*" >>"$LOG"',
    "systemctl": 'echo "systemctl $*" >>"$LOG"',
    "visudo": 'echo "visudo $*" >>"$LOG"; [ -z "${VISUDO_FAILS:-}" ]',
}


class Pi:
    def __init__(self, tmp_path: Path) -> None:
        self.home = tmp_path / "home"
        self.etc = tmp_path / "etc"
        self.bin = tmp_path / "bin"
        self.log = tmp_path / "log"
        fakes = tmp_path / "fakes"
        for folder in (self.home / ".venvs" / "milo" / "bin", self.etc / "sudoers.d", self.bin, fakes):
            folder.mkdir(parents=True)
        python = self.home / ".venvs" / "milo" / "bin" / "python"
        python.write_text("#!/bin/sh\n")
        python.chmod(0o755)
        for name, body in FAKES.items():
            (fakes / name).write_text(f"#!/bin/sh\n{body}\n")
            (fakes / name).chmod(0o755)
        self.env = {
            "PATH": f"{fakes}{os.pathsep}{os.environ['PATH']}",
            "LOG": str(self.log),
            "MILO_HOME": str(self.home),
            "ETC_DIR": str(self.etc),
            "BIN_DIR": str(self.bin),
        }

    def install(self, **env) -> subprocess.CompletedProcess:
        return subprocess.run(
            [shutil.which("bash"), str(ROBOT / "install.sh")],
            env={**self.env, **env}, capture_output=True, text=True,
        )


def test_install_twice_gives_the_same_layout(tmp_path) -> None:
    pi = Pi(tmp_path)
    for _ in range(2):
        result = pi.install()
        assert result.returncode == 0, result.stderr
    root = pi.home / "milo"
    assert os.readlink(root / "current") == "releases/legacy"
    assert os.readlink(root / "releases" / "legacy" / ".venv") == str(pi.home / ".venvs" / "milo")
    assert (root / "releases" / "legacy" / ".milo-release.json").is_file()
    assert (pi.bin / "milo-update").read_bytes() == (ROBOT / "milo_update.py").read_bytes()
    assert os.access(pi.bin / "milo-update", os.X_OK)
    drop_in = (pi.etc / "systemd/system/milo-bridge.service.d/milo-update.conf").read_text()
    assert f"ExecStart=\nExecStart={root}/current/.venv/bin/python -m milo_bridge.main\n" in drop_in
    assert "--recover" in drop_in
    assert "Capab" not in drop_in
    sudoers = pi.etc / "sudoers.d" / "milo-update"
    assert sudoers.read_text() == "dama ALL=(root) NOPASSWD: /usr/bin/systemctl restart milo-bridge\n"
    assert "daemon-reload" in pi.log.read_text()
    assert "systemctl restart" not in pi.log.read_text()


def test_install_keeps_an_updated_current_version(tmp_path) -> None:
    pi = Pi(tmp_path)
    assert pi.install().returncode == 0
    current = pi.home / "milo" / "current"
    (pi.home / "milo" / "releases" / "v2026.12.29.1").mkdir()
    current.unlink()
    current.symlink_to("releases/v2026.12.29.1")
    assert pi.install().returncode == 0
    assert os.readlink(current) == "releases/v2026.12.29.1"


def test_a_rejected_sudoers_file_is_not_installed(tmp_path) -> None:
    pi = Pi(tmp_path)
    assert pi.install(VISUDO_FAILS="1").returncode != 0
    assert list((pi.etc / "sudoers.d").iterdir()) == []


def test_install_adds_the_units_that_run_an_update_asked_for_by_the_dashboard(tmp_path) -> None:
    pi = Pi(tmp_path)
    assert pi.install().returncode == 0
    units = pi.etc / "systemd" / "system"
    request = f"{pi.home}/.milo/update-request"
    path_unit = (units / "milo-update.path").read_text()
    assert f"PathExists={request}\n" in path_unit
    assert "WantedBy=multi-user.target" in path_unit
    service = (units / "milo-update.service").read_text()
    assert "Type=oneshot\n" in service and "User=dama\n" in service
    assert f"ExecStartPre=/bin/rm -f {request}\n" in service
    # No arguments: the updater picks the release, not whoever wrote the request.
    assert f"ExecStart={pi.bin}/milo-update\n" in service
    assert "TimeoutStartSec=5400\n" in service
    log = pi.log.read_text()
    assert log.index("daemon-reload") < log.index("systemctl enable --now milo-update.path")
