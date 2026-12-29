"""metadata and download: one run over ids, an id file or a search."""

# Standard library
import argparse
import logging
from contextlib import ExitStack
from pathlib import Path

# Third party
from sqlalchemy import Engine

# Internal
from app.cli.shared import guarded, open_store
from app.core.config import Settings
from app.core.logging import log_failure, run_logging
from app.services.library.archive import archive_gallery
from app.services.logs.reader import last_problem
from app.services.nhentai.client import ImageClient, NhentaiClient
from app.services.nhentai.gallery import fetch_gallery
from app.services.nhentai.validation import parse_gallery_id
from app.services.runs.execute import (
    RunOutcome,
    RunResult,
    Tools,
    crashed,
    end_run,
    execute,
    log_run_start,
)
from app.services.runs.spec import RunSpec
from app.services.runs.store import create_run, recover_runs

log = logging.getLogger("app.cli")

COMMANDS = ("metadata", "download")


def _gallery_id(text: str) -> int:
    gallery_id = parse_gallery_id(text)
    if gallery_id is None:
        raise argparse.ArgumentTypeError("a gallery id is a positive whole number")
    return gallery_id


def add_parsers(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    for name, help_text in (
        ("metadata", "fetch gallery metadata into the database"),
        ("download", "download galleries into the cbz library"),
    ):
        source = commands.add_parser(name, help=help_text).add_mutually_exclusive_group(
            required=True
        )
        source.add_argument("--ids", nargs="+", type=_gallery_id, metavar="ID")
        source.add_argument(
            "--downloadme", type=Path, metavar="FILE", help="one gallery id per line"
        )
        source.add_argument(
            "--tags",
            nargs="+",
            metavar="TERM",
            help='for example "tag:ffm-threesome"',
        )


def spec_of(args: argparse.Namespace) -> RunSpec:
    return RunSpec(
        args.command,
        ids=tuple(args.ids) if args.ids else None,
        id_file=args.downloadme,
        tags=tuple(args.tags) if args.tags else None,
    )


def _summary(command: str, result: RunResult) -> str:
    counts = result.counts
    skipped = f", skipped {counts['skipped']}" if command == "download" else ""
    return (
        f"saved {counts['saved']}{skipped}, not found {counts['not found']}, "
        f"failed {counts['failed']}"
        + ("" if result.ids else " (nothing to fetch)")
        + (" (search cut off)" if result.truncated else "")
    )


def run_failed(spec: RunSpec, event: str, error: BaseException, outcome: RunOutcome) -> int:
    """End a run that never got going, with its one start and one end line.

    A run logs its start only here or in execute, so a run that does start logs it in its own
    run log.
    """
    log_run_start(spec.kind)
    if outcome is RunOutcome.CRASHED:
        message = crashed(spec.kind, error)
    else:
        log_failure(log, event, error)
        message = str(error)
    end_run(spec.kind, RunResult(outcome=outcome, error=message))
    return outcome.exit_code


def _run(spec: RunSpec, engine: Engine, settings: Settings) -> tuple[RunResult, str | None]:
    """Execute the run on an open database; the result and where its last warning or error
    is in its log.

    A download records itself in the run history; it holds the instance lock, so runs left
    running by a dead process are recovered first. A metadata run may share the database
    with the server, so it records nothing there and has no log of its own to point into.
    """
    run_id = None
    with NhentaiClient(settings.nhentai_api_key) as client, ExitStack() as stack:
        # Keyed rates wait for GET /user to accept the key; an unchecked key risks 429s.
        client.check_key()
        if spec.kind == "download":
            recover_runs(engine)
            run_id = create_run(engine, spec, settings, "cli")
            stack.enter_context(run_logging(run_id, settings.log_path))
        # The names are looked up here, so tests that replace them in this module apply.
        tools = Tools(fetch=fetch_gallery, archive=archive_gallery, image_client=ImageClient)
        result = execute(spec, settings, engine=engine, client=client, run_id=run_id, tools=tools)
    return result, None if run_id is None else last_problem(settings.log_path, run_id)


def run_command(spec: RunSpec, loaded: Settings) -> int:
    """_run, under the instance lock for a download; the summary is printed after it."""

    def body() -> tuple[RunResult, str | None]:
        with open_store(loaded, lock=spec.kind == "download") as (engine, service):
            return _run(spec, engine, service.current)

    def failed(error: BaseException, outcome: RunOutcome) -> int:
        return run_failed(spec, f"{spec.kind} run stopped", error, outcome)

    ended = guarded(body, failed)
    if isinstance(ended, int):
        return ended
    result, problem = ended
    told = [_summary(spec.kind, result)] if result.completed else []
    if problem is not None:
        told.append(f"see {problem}")
    if told:
        print("; ".join(told))
    return result.outcome.exit_code
