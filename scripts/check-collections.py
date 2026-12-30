#!/usr/bin/env python3
"""Fail when installed collections do not match the Git-pinned requirements."""

from __future__ import annotations

import pathlib
import re
import subprocess
import sys

REQUIREMENTS = pathlib.Path("collections/requirements.yml")
ENTRY = re.compile(
    r"# collection: (?P<name>\S+)\n"
    r"  - name: .*\n"
    r"    type: git\n"
    r'    version: "[a-f0-9]{40}" # tag=(?P<version>\S+)'
)


def main() -> int:
    text = REQUIREMENTS.read_text()
    pairs = [(match.group("name"), match.group("version")) for match in ENTRY.finditer(text)]
    if not pairs:
        print("No pinned collections found", file=sys.stderr)
        return 1

    galaxy = str(pathlib.Path(sys.executable).parent / "ansible-galaxy")
    failed = False
    for name, version in pairs:
        result = subprocess.run(
            [galaxy, "collection", "list", name],
            text=True,
            capture_output=True,
        )
        pattern = r"^" + re.escape(name) + r"\s+" + re.escape(version) + r"(?:\s|$)"
        if result.returncode or not re.search(pattern, result.stdout, re.M):
            print(f"Expected {name} {version}", file=sys.stderr)
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
