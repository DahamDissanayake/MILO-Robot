"""Local CI for Project Milo: install, syntax check and every test suite.

Run from anywhere with `python tools/ci.py` (Python 3.11 or newer). It keeps its
own venv in `.venv-ci` at the repo root, so each checkout tests its own code.
Only the standard library is used here.
"""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Dev extras only: brain[full], training[full] and bridge[pi] need a GPU or a Pi.
PACKAGES = (
    "common",
    "bridge[dev]",
    "brain[dev]",
    "iot-testing[dev]",
    "training[dev]",
    "milo-dashboard[dev]",
)
# mcp 2 removed FastMCP, which bridge imports. Drop this once the pyproject files
# of bridge and brain carry the bound themselves.
CONSTRAINTS = ("mcp<2",)
PACKAGE_DIRS = tuple(package.split("[")[0] for package in PACKAGES)


def step(name: str, commands: list[list[str]], run, env: dict[str, str]) -> bool:
    """Run one step's commands between the markers `serenedge ci` reads."""
    print(f"::serenedge-step name={name} status=start::", flush=True)
    passed = all(run(command, cwd=ROOT, env=env).returncode == 0 for command in commands)
    status = "pass" if passed else "fail"
    print(f"::serenedge-step name={name} status={status}::", flush=True)
    return passed


def main(venv_dir: Path = ROOT / ".venv-ci", run=subprocess.run) -> int:
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")}
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    bin_dir = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    python = str(venv_dir / bin_dir)

    install = []
    if not Path(python).exists():
        install.append([sys.executable, "-m", "venv", "--clear", str(venv_dir)])
    editables = [arg for package in PACKAGES for arg in ("-e", f"./{package}")]
    # -e and its path are separate arguments, so one resolve covers local deps.
    install.append([python, "-m", "pip", "install", "--quiet", *editables, *CONSTRAINTS])
    install.append([python, "-m", "pip", "check"])
    if not step("install", install, run, env):
        return 1

    steps = {
        "syntax": [python, "-m", "compileall", "-q", *PACKAGE_DIRS, "tools"],
        "test-tools": [python, "-m", "pytest", "-q", "tools/tests"],
        "test-robot": [python, "-m", "pytest", "-q", "tools/robot/tests"],
    }
    # One pytest process per suite: the packages' `tests` names clash otherwise.
    for name in PACKAGE_DIRS:
        steps[f"test-{name}"] = [python, "-m", "pytest", "-q", f"{name}/tests"]

    failed = [name for name, command in steps.items() if not step(name, [command], run, env)]
    if failed:
        print(f"Failed steps: {', '.join(failed)}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
