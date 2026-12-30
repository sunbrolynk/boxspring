"""openapi: the web API's OpenAPI document, built from the app's routes with nothing opened.

It reads no settings, database, network or credential, so a checkout alone can build the
document a client is generated from.
"""

# Standard library
import argparse
import json
import sys
from pathlib import Path

# Internal
from app.cli.shared import EXIT_SETUP
from app.main import build_api

COMMANDS = ("openapi",)


def add_parser(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    openapi = commands.add_parser("openapi", help="print or write the web API's OpenAPI document")
    openapi.add_argument("--out", type=Path, metavar="FILE", help="write it to FILE instead")


def document() -> str:
    """The document as JSON text with sorted keys, so the same routes always give the same bytes."""
    return json.dumps(build_api().openapi(), indent=2, sort_keys=True) + "\n"


def openapi_command(args: argparse.Namespace) -> int:
    text = document()
    if args.out is None:
        sys.stdout.write(text)
        return 0
    try:
        # Bytes, so the file has the same line endings on every platform.
        args.out.write_bytes(text.encode())
    except OSError as error:
        print(f"openapi: cannot write {args.out}: {error.strerror}", file=sys.stderr)
        return EXIT_SETUP
    return 0
