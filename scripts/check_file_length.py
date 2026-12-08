"""Fail when a Python file in src/ or tests/ is longer than MAX_LINES.

A file already over the limit goes in ALLOWED with its current length as its cap, so it cannot
grow. Shrink the file, then lower or remove its entry.
"""

import sys
from pathlib import Path

MAX_LINES: int = 500
ROOTS: list[Path] = [Path("src"), Path("tests")]

ALLOWED: dict[str, int] = {}


def main() -> None:
    failures: list[str] = []
    for root in ROOTS:
        for file in sorted(root.rglob("*.py")):
            lines: int = len(file.read_text().splitlines())
            cap: int = ALLOWED.get(file.as_posix(), MAX_LINES)
            if lines > cap:
                failures.append(f"{file}: {lines} lines, limit {cap}")
    if failures:
        print("Files over their line limit (split them, do not raise the limit):")
        print("\n".join(failures))
        sys.exit(1)


if __name__ == "__main__":
    main()
