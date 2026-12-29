"""Print the version for the next release, or nothing if none is due.

Versions are vYYYY.MM.DD.N: the date in UTC, and N counting from 1 each day.
Run from a checkout that has every tag. Only the standard library is used.
"""

import re
import subprocess
import sys
from datetime import date, datetime, timezone

_RELEASE_TAG = re.compile(r"v\d{4}\.\d{2}\.\d{2}\.(\d+)")


def next_version(tags: list[str], containing: list[str], today: date) -> str | None:
    """``containing`` holds the tags that already include the commit being released."""
    if any(_RELEASE_TAG.fullmatch(tag) for tag in containing):
        return None
    day = f"v{today:%Y.%m.%d}."
    numbers = [
        int(match[1])
        for tag in tags
        if tag.startswith(day) and (match := _RELEASE_TAG.fullmatch(tag))
    ]
    return f"{day}{max(numbers, default=0) + 1}"


def _git_tags(*args: str) -> list[str]:
    command = ["git", "tag", *args]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout.split()


def main(today: date | None = None) -> int:
    version = next_version(
        tags=_git_tags("--list"),
        containing=_git_tags("--contains", "HEAD"),
        today=today or datetime.now(timezone.utc).date(),
    )
    if version:
        print(version)
    return 0


if __name__ == "__main__":
    sys.exit(main())
