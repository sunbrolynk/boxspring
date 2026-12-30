"""The Dockerfile read as instructions, for tests that must agree with it."""

# Standard library
import json
from pathlib import Path

DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile"


def text() -> str:
    return DOCKERFILE.read_text(encoding="utf-8")


def instructions(dockerfile: str) -> list[str]:
    joined = dockerfile.replace("\\\n", " ")
    return [line for line in joined.splitlines() if line and not line.startswith("#")]


def volumes() -> list[str]:
    [line] = [line for line in instructions(text()) if line.startswith("VOLUME ")]
    found: list[str] = json.loads(line.removeprefix("VOLUME "))
    return found
