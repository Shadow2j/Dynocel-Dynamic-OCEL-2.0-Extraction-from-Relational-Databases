"""Entry point of `dynocel <command>` (also `python -m dynocel <command>`)."""
from __future__ import annotations

import importlib
import sys

from .engine import SpecError

COMMANDS = {
    "run": ("run", "extract an OCEL 2.0 log"),
    "check": ("schema_check", "compare the source schema with the baseline"),
    "review": ("review", "proposed mapping changes: list, propose, approve, reject"),
    "trace": ("trace", "trace of one object from a log"),
    "serve": ("server", "REST API for applications"),
}


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] not in COMMANDS:
        print("usage: dynocel <command> [--help]\n\n"
              + "\n".join(f"  {c:<8}{text}" for c, (_, text) in COMMANDS.items()))
        return 0 if argv[:1] in (["-h"], ["--help"]) else 2
    try:
        module = importlib.import_module(f".{COMMANDS[argv[0]][0]}", __package__)
        return module.main(argv[1:])
    except (SpecError, FileNotFoundError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
