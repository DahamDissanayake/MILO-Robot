import importlib.util
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("milo_ci", ROOT / "tools" / "ci.py")
ci = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ci)

SUITES = ["common", "bridge", "brain", "iot-testing", "training", "milo-dashboard"]
STEPS = ["install", "syntax", "test-tools", "test-robot", *(f"test-{name}" for name in SUITES)]


class FakeRunner:
    """Records every command and fails the ones containing `failing`."""

    def __init__(self, failing: str | None = None) -> None:
        self.failing = failing
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, command, **kwargs):
        command = [str(part) for part in command]
        self.calls.append((command, kwargs))
        code = 1 if self.failing and self.failing in command else 0
        return subprocess.CompletedProcess(command, code)


def markers(output: str, status: str) -> list[str]:
    return [
        line.split("name=")[1].split(" ")[0]
        for line in output.splitlines()
        if line.startswith("::serenedge-step ") and line.endswith(f"status={status}::")
    ]


def test_every_step_passes_and_is_marked(tmp_path, capsys) -> None:
    assert ci.main(venv_dir=tmp_path, run=FakeRunner()) == 0
    out = capsys.readouterr().out
    assert markers(out, "start") == STEPS
    assert markers(out, "pass") == STEPS


def test_a_failing_suite_fails_the_run_and_the_rest_still_run(tmp_path, capsys) -> None:
    assert ci.main(venv_dir=tmp_path, run=FakeRunner(failing="bridge/tests")) == 1
    out = capsys.readouterr().out
    assert markers(out, "fail") == ["test-bridge"]
    assert markers(out, "start") == STEPS


def test_a_failing_install_stops_the_run(tmp_path, capsys) -> None:
    assert ci.main(venv_dir=tmp_path, run=FakeRunner(failing="install")) == 1
    out = capsys.readouterr().out
    assert markers(out, "fail") == ["install"]
    assert markers(out, "start") == ["install"]


def test_installs_every_package_without_hardware_or_gpu_extras(tmp_path) -> None:
    runner = FakeRunner()
    ci.main(venv_dir=tmp_path, run=runner)
    install = next(command for command, _ in runner.calls if "install" in command)
    assert [part for part in install if part.startswith("./")] == [
        "./common",
        "./bridge[dev]",
        "./brain[dev]",
        "./iot-testing[dev]",
        "./training[dev]",
        "./milo-dashboard[dev]",
    ]


def test_keeps_mcp_below_2_while_the_bridge_needs_fastmcp(tmp_path) -> None:
    runner = FakeRunner()
    ci.main(venv_dir=tmp_path, run=runner)
    assert any("mcp<2" in command for command, _ in runner.calls if "install" in command)


def test_each_suite_runs_in_its_own_pytest_process(tmp_path) -> None:
    runner = FakeRunner()
    ci.main(venv_dir=tmp_path, run=runner)
    tested = [command[-1] for command, _ in runner.calls if "pytest" in command]
    assert tested == ["tools/tests", "tools/robot/tests", *(f"{name}/tests" for name in SUITES)]


def test_commands_ignore_an_inherited_pythonpath(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PYTHONPATH", "elsewhere")
    runner = FakeRunner()
    ci.main(venv_dir=tmp_path, run=runner)
    assert all("PYTHONPATH" not in kwargs["env"] for _, kwargs in runner.calls)
