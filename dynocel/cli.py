"""Titik masuk `dynocel <perintah>` (juga `python -m dynocel <perintah>`)."""
from __future__ import annotations

import importlib
import sys

from .engine import SpecError

COMMANDS = {
    "run": ("run", "ekstrak log OCEL 2.0"),
    "check": ("schema_check", "bandingkan skema sumber dengan baseline"),
    "review": ("review", "usulan perubahan mapping: list, propose, approve, reject"),
    "trace": ("trace", "jejak satu objek dari log"),
}


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] not in COMMANDS:
        print("pemakaian: dynocel <perintah> [--help]\n\n"
              + "\n".join(f"  {c:<8}{text}" for c, (_, text) in COMMANDS.items()))
        return 0 if argv[:1] in (["-h"], ["--help"]) else 2
    module = importlib.import_module(f".{COMMANDS[argv[0]][0]}", __package__)
    try:
        return module.main(argv[1:])
    except SpecError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
