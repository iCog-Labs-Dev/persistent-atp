"""Preload an explicitly configured native library before the application starts."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        parser.error("an application command is required")
    raw = os.environ.get("MORK_LIBRARY", "")
    library = Path(raw).expanduser()
    if not raw or not library.is_file():
        parser.error("MORK_LIBRARY must name the installed libmork_ffi.so")
    library = library.resolve()
    if ":" in str(library) or any(part.isspace() for part in str(library)):
        parser.error("MORK_LIBRARY cannot contain preload-list separators or whitespace")
    env = dict(os.environ, MORK_LIBRARY=str(library))
    preload = [str(library), *filter(None, env.get("LD_PRELOAD", "").split(":"))]
    env["LD_PRELOAD"] = ":".join(dict.fromkeys(preload))
    try:
        os.execvpe(command[0], command, env)
    except OSError as exc:
        print(f"cannot start {command[0]}: {exc.strerror}", file=sys.stderr)
        return 127


if __name__ == "__main__":
    raise SystemExit(main())
