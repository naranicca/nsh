"""Editors invoked by Git during a non-interactive rebase."""

import os
import sys
from pathlib import Path


def edit(mode, filename):
    path = Path(filename)
    if mode == "sequence":
        lines = path.read_text(encoding="utf-8").splitlines()
        for index, line in enumerate(lines):
            if line.startswith("pick "):
                lines[index] = "reword " + line[5:]
                break
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    elif mode == "message":
        path.write_text(os.environ["NSH_REBASE_MSG"], encoding="utf-8")
    else:
        raise ValueError("Unknown Git editor mode: " + mode)


if __name__ == "__main__":
    edit(*sys.argv[1:])
