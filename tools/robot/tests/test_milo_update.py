import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROBOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("milo_update", ROBOT / "milo_update.py")
mu = importlib.util.module_from_spec(_spec)
sys.modules["milo_update"] = mu
_spec.loader.exec_module(mu)

SHA = "a" * 40
TAG = "v2026.12.29.2"


def _can_symlink() -> bool:
    import tempfile

    with tempfile.TemporaryDirectory() as folder:
        try:
            os.symlink("target", os.path.join(folder, "link"), target_is_directory=True)
        except OSError:
            return False
    return True


CAN_SYMLINK = _can_symlink()


@pytest.fixture(autouse=True)
def links_without_privilege(monkeypatch):
    """Windows without developer mode cannot create symlinks: use a text file."""
    if CAN_SYMLINK:
        return
    monkeypatch.setattr(mu, "_symlink", lambda target, link: Path(link).write_text(target))

    def readlink(path):
        return Path(path).read_text()

    monkeypatch.setattr(mu, "_readlink", readlink)


class Robot:
    """A fake Pi: temporary folders, a fake runner, fake probes and a fake clock."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "milo"
        self.state = tmp_path / ".milo"
        self.state.mkdir(parents=True)
        (self.root / "releases").mkdir(parents=True)
        self.calls: list[list[str]] = []
        self.restarts: list[str] = []
        self.bad: set[str] = set()
        self.fail: dict[str, str] = {}
        self.tags = ["v2026.12.29.1", TAG, "v2026.1.1.9", "not-a-release"]
        self.on_main = True
        self.free = 10 * 1024**3
        self.now = 0.0
        self.running = "old"
        self.nrestarts = 0
        self.exec_start = f"{self.root}/current/.venv/bin/python -m milo_bridge.main"
        self.ports: list[int] = []
        self.urls: list[str] = []
        self.add_release("old")
        mu.set_link(self.root / "current", "old")

    def add_release(self, name: str, complete: bool = True) -> Path:
        folder = self.root / "releases" / name
        folder.mkdir(parents=True, exist_ok=True)
        if complete:
            (folder / mu.MARKER).write_text(json.dumps({"version": name, "commit": "0" * 40}))
        return folder

    def releases(self) -> set[str]:
        return {path.name for path in (self.root / "releases").iterdir()}

    def current(self) -> str | None:
        return mu.link_name(self.root / "current")

    def previous(self) -> str | None:
        return mu.link_name(self.root / "previous")

    def status(self) -> dict:
        return json.loads((self.state / "update-status.json").read_text())

    def run(self, argv, **kwargs):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        line = " ".join(argv)
        for needle, error in self.fail.items():
            if needle in line:
                return subprocess.CompletedProcess(argv, 1, "", error)
        out, code = "", 0
        if "restart" in argv:
            self.running = self.current()
            self.restarts.append(self.running)
            self.nrestarts = 0
        elif "--property=ExecStart" in argv:
            out = self.exec_start
        elif "show" in argv:
            if self.running in self.bad:
                self.nrestarts += 1
                out = f"ActiveState=activating\nNRestarts={self.nrestarts}\nMainPID=0\n"
            else:
                out = "ActiveState=active\nNRestarts=0\nMainPID=42\n"
        elif "rev-parse" in argv:
            out = SHA + "\n"
        elif "tag" in argv:
            out = "\n".join(self.tags) + "\n"
        elif "merge-base" in argv:
            code = 0 if self.on_main else 1
        elif argv[0] == "tar":
            destination = Path(argv[argv.index("-C") + 1])
            for package in ("common", "bridge"):
                (destination / package).mkdir()
        elif "venv" in argv:
            python = Path(argv[-1]) / "bin" / "python"
            python.parent.mkdir(parents=True)
            python.write_text("")
        return subprocess.CompletedProcess(argv, code, out, "")

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def http_ok(self, url: str) -> bool:
        self.urls.append(url)
        return self.running not in self.bad

    def port_open(self, port: int) -> bool:
        self.ports.append(port)
        return self.running not in self.bad

    def updater(self):
        probes = mu.Probes(
            http_ok=self.http_ok,
            port_open=self.port_open,
            clock=lambda: self.now,
            sleep=self.sleep,
            free_bytes=lambda path: self.free,
        )
        return mu.Updater(root=self.root, state_dir=self.state, run=self.run, probes=probes)


@pytest.fixture
def robot(tmp_path):
    return Robot(tmp_path)


def test_a_failed_health_check_restores_the_previous_version_and_restarts(robot) -> None:
    robot.bad.add(TAG)
    assert robot.updater().update() == 1
    assert robot.current() == "old"
    assert robot.restarts == [TAG, "old"]
    status = robot.status()
    assert status["state"] == "rolled_back"
    assert status["version"] == TAG
    assert "restart" in status["message"]
    assert robot.releases() == {"old"}


def test_installs_the_newest_release_with_its_own_venv(robot) -> None:
    assert robot.updater().update() == 0
    assert robot.current() == TAG
    assert robot.previous() == "old"
    assert robot.restarts == [TAG]
    release = robot.root / "releases" / TAG
    assert json.loads((release / mu.MARKER).read_text())["commit"] == SHA
    venv = next(call for call in robot.calls if "venv" in call)
    assert "--system-site-packages" in venv and venv[-1] == str(release / ".venv")
    pip = next(call for call in robot.calls if "pip" in call)
    assert pip[0] == str(release / ".venv" / "bin" / "python")
    assert str(release / "common") in pip and f"{release / 'bridge'}[pi]" in pip
    assert any("import milo_bridge.main" in " ".join(call) for call in robot.calls)
    assert robot.status()["state"] == "succeeded"
    assert not (robot.root / "pending.json").exists()


def test_uses_the_release_constraints_when_it_ships_them(robot, monkeypatch) -> None:
    original = robot.run

    def run(argv, **kwargs):
        result = original(argv, **kwargs)
        if str(argv[0]) == "tar":
            folder = Path(argv[argv.index("-C") + 1]) / "tools" / "robot"
            folder.mkdir(parents=True)
            (folder / "constraints.txt").write_text("mcp<2\n")
        return result

    monkeypatch.setattr(robot, "run", run)
    assert robot.updater().update() == 0
    pip = next(call for call in robot.calls if "pip" in call)
    assert pip[pip.index("-c") + 1].endswith("constraints.txt")


def test_ref_installs_a_branch_without_requiring_main(robot) -> None:
    robot.on_main = False
    assert robot.updater().update("dev") == 0
    assert robot.current() == f"dev-{SHA[:12]}"
    assert not any("merge-base" in call for call in robot.calls)


@pytest.mark.parametrize("ref", ["-x", "--upload-pack=evil", "a..b", "a b", ""])
def test_an_unsafe_ref_is_refused(robot, ref) -> None:
    assert robot.updater().update(ref) == 1
    assert robot.calls == []


def test_a_release_that_is_not_on_main_is_refused(robot) -> None:
    robot.on_main = False
    assert robot.updater().update() == 1
    assert robot.current() == "old"
    assert robot.restarts == []
    assert "main" in robot.status()["message"]


def test_no_release_tag_is_an_error(robot) -> None:
    robot.tags = []
    assert robot.updater().update() == 1
    assert "no release" in robot.status()["message"]


@pytest.mark.parametrize("needle", ["clone", "archive", "-m venv", "pip install", "import milo_bridge"])
def test_a_failure_while_preparing_leaves_the_running_version_alone(robot, needle) -> None:
    robot.fail[needle] = "no space or no network"
    assert robot.updater().update() == 1
    assert robot.current() == "old"
    assert robot.previous() is None
    assert robot.restarts == []
    assert robot.releases() == {"old"}
    assert not (robot.root / "work").exists()
    status = robot.status()
    assert status["state"] == "failed"
    assert "no space or no network" in status["message"]


def test_a_full_disk_stops_before_anything_is_fetched(robot) -> None:
    robot.free = 1024
    assert robot.updater().update() == 1
    assert not any("clone" in call for call in robot.calls)
    assert "disk" in robot.status()["message"]


def test_refuses_when_the_service_does_not_run_from_current(robot) -> None:
    robot.exec_start = "/home/dama/.venvs/milo/bin/python -m milo_bridge.main"
    assert robot.updater().update() == 1
    assert robot.restarts == []
    assert "install.sh" in robot.status()["message"]


def test_refuses_without_an_installed_layout(robot) -> None:
    (robot.root / "current").unlink()
    assert robot.updater().update() == 1
    assert "install.sh" in robot.status()["message"]


def test_installing_the_running_version_does_nothing(robot) -> None:
    assert robot.updater().update() == 0
    robot.restarts.clear()
    assert robot.updater().update() == 0
    assert robot.restarts == []
    assert robot.previous() == "old"


def test_keeps_only_the_current_and_previous_versions(robot) -> None:
    robot.add_release("older")
    robot.add_release("unfinished", complete=False)
    assert robot.updater().update() == 0
    assert robot.releases() == {"old", TAG}


def test_a_leftover_unfinished_folder_is_rebuilt(robot) -> None:
    (robot.add_release(TAG, complete=False) / "junk").write_text("")
    assert robot.updater().update() == 0
    assert not (robot.root / "releases" / TAG / "junk").exists()


def test_only_one_update_runs_at_a_time(robot) -> None:
    with mu.UpdateLock(robot.root) as held:
        assert held
        assert robot.updater().update() == 1
    assert robot.calls == []


def test_the_memory_is_backed_up_before_switching(robot) -> None:
    graph = robot.state / "graph.db"
    database = sqlite3.connect(graph)
    database.execute("create table memory (text)")
    database.execute("insert into memory values ('hello')")
    database.commit()
    database.close()
    for name in ("config.json", "paired.json"):
        (robot.state / name).write_text("{}")
    before = {path: path.read_bytes() for path in (graph, robot.state / "paired.json")}
    seen: list[int] = []
    original = robot.run

    def run(argv, **kwargs):
        if "restart" in argv:
            seen.append(len(list((robot.state / "backups").glob("pre-update-*.db"))))
        return original(argv, **kwargs)

    robot.run = run
    assert robot.updater().update() == 0
    assert seen == [1]
    backup = next((robot.state / "backups").glob("pre-update-*.db"))
    copy = sqlite3.connect(backup)
    assert copy.execute("select text from memory").fetchall() == [("hello",)]
    copy.close()
    assert all(path.read_bytes() == content for path, content in before.items())


def test_a_failed_backup_stops_the_update(robot) -> None:
    (robot.state / "graph.db").write_text("this is not a database, " * 100)
    assert robot.updater().update() == 1
    assert robot.current() == "old"
    assert robot.restarts == []


def test_only_the_newest_update_backups_are_kept(robot) -> None:
    backups = robot.state / "backups"
    backups.mkdir()
    for index in range(5):
        (backups / f"pre-update-2000010{index}-000000-x.db").write_text("")
    (backups / "graph-20000101-000000.db").write_text("")
    sqlite3.connect(robot.state / "graph.db").execute("create table memory (text)")
    assert robot.updater().update() == 0
    assert len(list(backups.glob("pre-update-*.db"))) == mu.BACKUPS_KEPT
    assert (backups / "graph-20000101-000000.db").exists()


def test_health_uses_the_configured_ports(robot) -> None:
    (robot.state / "config.json").write_text(json.dumps({"robot_ws_port": 9999, "web_port": 8123}))
    assert robot.updater().update() == 0
    assert set(robot.ports) == {9999}
    assert "http://127.0.0.1:8123/login" in robot.urls


def test_the_dashboard_may_be_on_the_fallback_port(robot) -> None:
    robot.http_ok = lambda url: url.endswith(":8080/login")
    assert robot.updater().update() == 0


@pytest.mark.parametrize("probe", ["http_ok", "port_open"])
def test_a_silent_dashboard_or_brain_port_undoes_the_update(robot, probe) -> None:
    setattr(robot, probe, lambda target: robot.running == "old")
    assert robot.updater().update() == 1
    assert robot.current() == "old"
    assert robot.status()["state"] == "rolled_back"


def test_the_service_must_stay_up_for_thirty_seconds(robot) -> None:
    original = robot.run

    def run(argv, **kwargs):
        if "show" in argv and "--property=ExecStart" not in argv and robot.running == TAG:
            # A new process id every 20 seconds.
            out = f"ActiveState=active\nNRestarts=0\nMainPID={int(robot.now // 20)}\n"
            return subprocess.CompletedProcess(argv, 0, out, "")
        return original(argv, **kwargs)

    robot.run = run
    assert robot.updater().update() == 1
    assert robot.current() == "old"


def test_a_slow_start_within_three_minutes_passes(robot) -> None:
    robot.http_ok = lambda url: robot.now >= 170
    assert robot.updater().update() == 0


def test_an_interrupt_after_switching_is_undone(robot) -> None:
    def interrupted(port):
        if robot.running == TAG:
            raise KeyboardInterrupt
        return True

    robot.port_open = interrupted
    assert robot.updater().update() == 1
    assert robot.current() == "old"
    assert robot.restarts == [TAG, "old"]


def test_a_failing_restart_is_undone(robot) -> None:
    robot.fail["systemctl restart"] = "sudo: a password is required"
    assert robot.updater().update() == 1
    assert robot.current() == "old"
    assert robot.status()["state"] == "rollback_failed"


def interrupted_switch(robot) -> None:
    """What a power cut between switching and the health check leaves behind."""
    robot.add_release("new")
    mu.write_json(robot.root / "pending.json", {"target": "new", "fallback": "old"})
    mu.set_link(robot.root / "current", "new")


def test_recover_undoes_an_unchecked_switch_without_restarting(robot) -> None:
    interrupted_switch(robot)
    assert mu.main(["--recover"], updater=robot.updater()) == 0
    assert robot.current() == "old"
    assert robot.restarts == []
    assert robot.status()["state"] == "rolled_back"
    assert not (robot.root / "pending.json").exists()


def test_recover_leaves_a_running_update_alone(robot) -> None:
    interrupted_switch(robot)
    with mu.UpdateLock(robot.root):
        assert mu.main(["--recover"], updater=robot.updater()) == 0
    assert robot.current() == "new"


def test_the_next_update_recovers_first(robot) -> None:
    interrupted_switch(robot)
    assert robot.updater().update() == 0
    assert robot.restarts[0] == "old"
    assert robot.previous() == "old"


def test_the_switch_is_recorded_before_the_link_moves(robot) -> None:
    seen = []
    original = robot.run

    def run(argv, **kwargs):
        if "restart" in argv:
            seen.append(json.loads((robot.root / "pending.json").read_text()))
        return original(argv, **kwargs)

    robot.run = run
    assert robot.updater().update() == 0
    assert seen == [{"target": TAG, "fallback": "old"}]


def test_test_rollback_proves_the_undo(robot) -> None:
    robot.bad.add(mu.ROLLBACK_TEST)
    assert robot.updater().test_rollback() == 0
    assert robot.restarts == [mu.ROLLBACK_TEST, "old"]
    assert robot.current() == "old"
    assert robot.releases() == {"old"}
    assert robot.status()["state"] == "rollback_test_passed"


def test_test_rollback_needs_a_healthy_robot(robot) -> None:
    robot.bad.add("old")
    assert robot.updater().test_rollback() == 1
    assert robot.restarts == []
    assert robot.releases() == {"old"}


def test_test_rollback_fails_when_the_broken_version_looks_healthy(robot) -> None:
    assert robot.updater().test_rollback() == 1
    assert robot.current() == "old"
    assert robot.status()["state"] == "failed"


def test_status_shows_the_installed_and_previous_versions(robot, capsys) -> None:
    assert robot.updater().update() == 0
    capsys.readouterr()
    assert mu.main(["--status"], updater=robot.updater()) == 0
    out = capsys.readouterr().out
    assert f"Installed: {TAG}" in out
    assert "Previous:  old" in out
    assert "succeeded" in out


def test_status_reports_an_interrupted_update(robot, capsys) -> None:
    mu.write_json(robot.state / "update-status.json", {"state": "preparing", "version": TAG})
    assert mu.main(["--status"], updater=robot.updater()) == 0
    assert "interrupted" in capsys.readouterr().out


def test_the_command_line_passes_the_ref(robot) -> None:
    assert mu.main(["--ref", "dev"], updater=robot.updater()) == 0
    assert robot.current().startswith("dev-")


def test_refuses_to_run_as_root(monkeypatch, capsys) -> None:
    monkeypatch.setattr(mu.os, "geteuid", lambda: 0, raising=False)
    assert mu.main([]) == 1
    assert "root" in capsys.readouterr().out


def test_the_updater_does_not_import_the_bridge() -> None:
    source = (ROBOT / "milo_update.py").read_text(encoding="utf-8")
    assert "from milo_" not in source
    assert not any(line.strip().startswith("import milo_") for line in source.splitlines())


@pytest.mark.skipif(not CAN_SYMLINK, reason="symlinks need a privilege on this system")
def test_the_link_is_a_real_symlink_replaced_in_place(tmp_path) -> None:
    mu.set_link(tmp_path / "current", "one")
    mu.set_link(tmp_path / "current", "two")
    assert os.readlink(tmp_path / "current") == os.path.join("releases", "two")
    assert [path.name for path in tmp_path.iterdir()] == ["current"]


def test_the_new_version_is_kept_while_current_still_points_at_it(robot, monkeypatch) -> None:
    """If the link cannot be moved back, deleting the version would leave nothing to run."""
    robot.bad.add(TAG)
    set_link = mu.set_link

    def only_forwards(link, name):
        if link.name == "current" and name == "old":
            raise OSError("read-only file system")
        set_link(link, name)

    monkeypatch.setattr(mu, "set_link", only_forwards)
    assert robot.updater().update() == 1
    assert robot.current() == TAG
    assert TAG in robot.releases()
    assert robot.status()["state"] == "rollback_failed"
