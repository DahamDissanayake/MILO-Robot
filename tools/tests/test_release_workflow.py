"""The release workflow, read as text: the standard library has no YAML parser."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def workflow() -> str:
    path = ROOT / ".github" / "workflows" / "release.yml"
    lines = path.read_text(encoding="utf-8").splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#")) + "\n"


def test_runs_only_on_a_push_to_main() -> None:
    assert "\non:\n  push:\n    branches: [main]\n\n" in workflow()


def test_may_write_contents_and_nothing_else() -> None:
    text = workflow()
    assert "\npermissions:\n  contents: write\n\n" in text
    assert text.count("permissions:") == 1


def test_releases_run_one_at_a_time_and_none_is_dropped() -> None:
    expected = "\nconcurrency:\n  group: release\n  cancel-in-progress: false\n  queue: max\n"
    assert expected in workflow()


def test_sees_every_tag_and_releases_the_pushed_commit() -> None:
    text = workflow()
    assert "fetch-depth: 0" in text
    assert "python3 tools/next_version.py" in text
    assert 'gh release create "$version"' in text
    assert '--target "$GITHUB_SHA"' in text
    assert "--generate-notes" in text


def test_uses_no_third_party_action() -> None:
    used = [line.split("uses:")[1].strip() for line in workflow().splitlines() if "uses:" in line]
    assert all(action.startswith("actions/") for action in used)
