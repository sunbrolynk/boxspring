"""Run history in app_run and app_run_item: one short write transaction per change.

No transaction is held across a network request or a gallery build; each gallery's state is
committed as it changes, so a crash loses at most the gallery in progress. A run's
options_json holds the overrides it was queued with and the effective options it ran with.
"""

# Standard library
import json
import logging
from collections import Counter
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

# Third party
from sqlalchemy import Connection, Engine, Row, delete, func, insert, select, update

# Internal
from app.core.config import ConfigError, Settings, parse_setting
from app.core.files import remove_regular
from app.core.logging import log_failure, operation
from app.db.app_models import AppRun, AppRunItem, as_text, utc_now
from app.db.models import Hentai
from app.db.session import write
from app.services.galleries.catalog import SUMMARY_COLUMNS, summaries
from app.services.library.paths import split_folder
from app.services.logs.names import LogNotFoundError
from app.services.logs.retention import remove_run_log
from app.services.nhentai.validation import is_gallery_id
from app.services.runs.spec import RunKind, RunSpec, snapshot

log = logging.getLogger(__name__)

# The loop's outcome words to app_run_item.status.
ITEM_STATUS = {"saved": "saved", "skipped": "skipped", "not found": "not_found"}
# The item statuses app_run keeps a count of, named as its columns.
COUNTED = ("saved", "skipped", "not_found", "failed")
FINISHED = ("succeeded", "failed", "cancelled", "interrupted")
STATUSES = ("queued", "running", *FINISHED)
ITEM_STATUSES = ("pending", "started", "saved", "skipped", "not_found", "failed", "interrupted")


def _options(spec: RunSpec, effective: Settings) -> str:
    return json.dumps({"overrides": dict(spec.overrides), "effective": snapshot(effective)})


def _json(text: str) -> Any:
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def create_run(engine: Engine, spec: RunSpec, effective: Settings, trigger: str) -> int:
    """A queued run with its source and options; returns its id."""
    with write(engine) as connection:
        run_id: int = connection.execute(
            insert(AppRun)
            .values(
                trigger=trigger,
                kind=spec.kind,
                status="queued",
                options_json=_options(spec, effective),
                source_json=json.dumps(spec.source()),
                ids_total=0,
                saved=0,
                skipped=0,
                not_found=0,
                failed=0,
                truncated=False,
                queued_at=utc_now(),
            )
            .returning(AppRun.id)
        ).scalar_one()
    log.info("run queued run_id=%d kind=%s trigger=%s", run_id, spec.kind, trigger)
    return run_id


def begin_run(engine: Engine, run_id: int, spec: RunSpec, effective: Settings) -> None:
    """Mark the run running with the options it really runs with."""
    with write(engine) as connection:
        connection.execute(
            update(AppRun)
            .where(AppRun.id == run_id)
            .values(status="running", started_at=utc_now(), options_json=_options(spec, effective))
        )


def add_items(engine: Engine, run_id: int, ids: list[int], truncated: bool) -> None:
    with write(engine) as connection:
        connection.execute(
            update(AppRun)
            .where(AppRun.id == run_id)
            .values(ids_total=len(ids), truncated=truncated)
        )
        if ids:
            connection.execute(
                insert(AppRunItem),
                [
                    {"run_id": run_id, "gallery_id": gid, "position": n, "status": "pending"}
                    for n, gid in enumerate(ids)
                ],
            )


def set_item(
    engine: Engine, run_id: int, gallery_id: int, status: str, error: str | None = None
) -> None:
    finished = None if status == "started" else utc_now()
    with write(engine) as connection:
        connection.execute(
            update(AppRunItem)
            .where(AppRunItem.run_id == run_id, AppRunItem.gallery_id == gallery_id)
            .values(status=status, error=error, finished_at=finished)
        )


def counted(counts: Counter[str]) -> dict[str, int]:
    """The loop's counts by outcome word, as app_run's count columns."""
    return {column: counts[word] for word, column in (*ITEM_STATUS.items(), ("failed", "failed"))}


def finish_run(
    engine: Engine, run_id: int, status: str, counts: Counter[str], error: str | None
) -> None:
    with write(engine) as connection:
        connection.execute(
            update(AppRun)
            .where(AppRun.id == run_id)
            .values(status=status, **counted(counts), finished_at=utc_now(), error=error)
        )


def spec_from_row(kind: str, source_json: str, options_json: str) -> RunSpec:
    """Rebuild a queued run's spec, checking every stored value; ConfigError when unusable."""
    source, options = _json(source_json), _json(options_json)
    if kind not in ("metadata", "download") or not isinstance(source, dict):
        raise ConfigError("stored run kind or source is unusable")
    overrides = options.get("overrides") if isinstance(options, dict) else None
    if not isinstance(overrides, dict):
        raise ConfigError("stored run options are unusable")
    run_kind = cast(RunKind, kind)
    ids, tags = source.get("ids"), source.get("tags")
    try:
        if isinstance(ids, list):
            return RunSpec(run_kind, ids=tuple(ids), overrides=overrides)
        if isinstance(tags, list):
            return RunSpec(run_kind, tags=tuple(tags), overrides=overrides)
    except ValueError as error:
        raise ConfigError(f"stored run source is unusable: {error}") from None
    raise ConfigError("stored run source has no ids or tags")


def claim_next(engine: Engine) -> tuple[int, str, str, str] | None:
    """Mark the oldest queued run running and return its id, kind, source and options."""
    with write(engine) as connection:
        row = connection.execute(
            select(AppRun.id, AppRun.kind, AppRun.source_json, AppRun.options_json)
            .where(AppRun.status == "queued")
            .order_by(AppRun.id)
            .limit(1)
        ).first()
        if row is None:
            return None
        connection.execute(
            update(AppRun).where(AppRun.id == row.id).values(status="running", started_at=utc_now())
        )
    return row.id, row.kind, row.source_json, row.options_json


def count_queued(engine: Engine) -> int:
    with engine.connect() as connection:
        return int(
            connection.execute(
                select(func.count()).select_from(AppRun).where(AppRun.status == "queued")
            ).scalar_one()
        )


def unfinished_ids(engine: Engine) -> set[int]:
    """The runs still queued or running."""
    with engine.connect() as connection:
        return set(
            connection.execute(select(AppRun.id).where(AppRun.status.not_in(FINISHED))).scalars()
        )


def cancel_queued(engine: Engine, run_id: int) -> bool:
    """Cancel a run that has not started; False when it is not queued."""
    with write(engine) as connection:
        changed = connection.execute(
            update(AppRun)
            .where(AppRun.id == run_id, AppRun.status == "queued")
            .values(status="cancelled", finished_at=utc_now(), error="cancelled before it started")
        ).rowcount
    return bool(changed)


def _status_counts(connection: Connection, run_id: int) -> dict[str, int]:
    """How many of the run's galleries are in each status."""
    return {
        status: count
        for status, count in connection.execute(
            select(AppRunItem.status, func.count())
            .where(AppRunItem.run_id == run_id)
            .group_by(AppRunItem.status)
        )
    }


def _public(connection: Connection, row: Row[Any]) -> dict[str, Any]:
    """The run as the API shows it; a running run's counts come from its galleries so far."""
    options = _json(row.options_json)
    counts = (
        _status_counts(connection, row.id)
        if row.status == "running"
        else {status: getattr(row, status) for status in COUNTED}
    )
    return {
        "id": row.id,
        "kind": row.kind,
        "trigger": row.trigger,
        "status": row.status,
        "source": _json(row.source_json),
        "options": options.get("effective") if isinstance(options, dict) else None,
        "ids_total": row.ids_total,
        **{status: counts.get(status, 0) for status in COUNTED},
        "truncated": bool(row.truncated),
        "queued_at": row.queued_at,
        "started_at": row.started_at,
        "finished_at": row.finished_at,
        "error": row.error,
    }


def get_run(engine: Engine, run_id: int) -> dict[str, Any] | None:
    with engine.connect() as connection:
        row = connection.execute(select(AppRun).where(AppRun.id == run_id)).first()
        return None if row is None else _public(connection, row)


def list_runs(
    engine: Engine,
    limit: int,
    before: int | None,
    statuses: Collection[str] | None = None,
    kind: RunKind | None = None,
) -> dict[str, Any]:
    """A page of runs, newest first, with any of statuses and of kind when given.

    before pages back from a run id; next_before is the before for the next page, None when
    this page is the last.
    """
    # One row past the page shows whether another page follows.
    query = select(AppRun).order_by(AppRun.id.desc()).limit(limit + 1)
    if before is not None:
        query = query.where(AppRun.id < before)
    if statuses is not None:
        query = query.where(AppRun.status.in_(statuses))
    if kind is not None:
        query = query.where(AppRun.kind == kind)
    with engine.connect() as connection:
        rows = connection.execute(query).all()
        runs = [_public(connection, row) for row in rows[:limit]]
    return {"runs": runs, "next_before": rows[limit - 1].id if len(rows) > limit else None}


def list_items(
    engine: Engine,
    run_id: int,
    statuses: Collection[str] | None,
    limit: int,
    after: int | None,
) -> dict[str, Any] | None:
    """A page of the run's galleries in run order, each with its stored summary, or None when
    there is no such run.

    gallery is None for a gallery whose metadata is not in the database. after pages on from a
    position; next_after is the after for the next page, None when this page is the last.
    """
    query = (
        select(
            AppRunItem.position,
            AppRunItem.gallery_id,
            AppRunItem.status,
            AppRunItem.error,
            AppRunItem.finished_at,
        )
        .where(AppRunItem.run_id == run_id)
        .order_by(AppRunItem.position)
        .limit(limit + 1)
    )
    if statuses is not None:
        query = query.where(AppRunItem.status.in_(statuses))
    if after is not None:
        query = query.where(AppRunItem.position > after)
    with engine.connect() as connection:
        if connection.execute(select(AppRun.id).where(AppRun.id == run_id)).first() is None:
            return None
        rows = connection.execute(query).all()
        ids = [row.gallery_id for row in rows[:limit]]
        stored = summaries(
            connection, connection.execute(select(*SUMMARY_COLUMNS).where(Hentai.id.in_(ids))).all()
        )
    return {
        "items": [
            {
                "gallery_id": row.gallery_id,
                "position": row.position,
                "status": row.status,
                "error": row.error,
                "finished_at": row.finished_at,
                "gallery": stored.get(row.gallery_id),
            }
            for row in rows[:limit]
        ],
        "next_after": rows[limit - 1].position if len(rows) > limit else None,
    }


def requeue_unstarted(engine: Engine, run_id: int) -> None:
    """Put a run back in the queue when none of its galleries began."""
    with write(engine) as connection:
        if any(
            count
            for status, count in _status_counts(connection, run_id).items()
            if status != "pending"
        ):
            return
        connection.execute(delete(AppRunItem).where(AppRunItem.run_id == run_id))
        connection.execute(
            update(AppRun)
            .where(AppRun.id == run_id)
            .values(
                status="queued",
                started_at=None,
                finished_at=None,
                error=None,
                ids_total=0,
                truncated=False,
                **dict.fromkeys(COUNTED, 0),
            )
        )
    log.info("run put back in the queue run_id=%d", run_id)


def _temp_folder(options_json: str, gallery_id: int) -> Path:
    """The split folder a run's cbz temp went into, read back through the setting parsers."""
    options = _json(options_json)
    effective = options.get("effective") if isinstance(options, dict) else None
    if not isinstance(effective, dict):
        raise ConfigError("stored run options are unusable")
    library = parse_setting("LIBRARY_PATH", effective.get("library_path"))
    split = parse_setting("LIBRARY_SPLIT", effective.get("library_split"))
    return split_folder(library, gallery_id, split)


def recover_runs(engine: Engine) -> list[int]:
    """Mark runs left running by a process that is gone as interrupted; returns their ids.

    Only call this while holding the instance lock, which proves no live process owns them.
    Each gallery that was being built loses its `{id}.temp`, the only file a build leaves
    under a name of its own; its pages stay for the next run to reuse. The run's counts are
    rebuilt from its galleries.
    """
    with operation("recovery", "recovery", logger=log) as op:
        ids = _recover(engine)
        op.set(found=len(ids))
    return ids


def _recover(engine: Engine) -> list[int]:
    with engine.connect() as connection:
        runs = connection.execute(
            select(AppRun.id, AppRun.options_json).where(AppRun.status == "running")
        ).all()
        started = connection.execute(
            select(AppRunItem.run_id, AppRunItem.gallery_id).where(
                AppRunItem.run_id.in_([run_id for run_id, _ in runs]),
                AppRunItem.status == "started",
            )
        ).all()
    options = dict(runs)
    for run_id, gallery_id in started:
        # The column takes any value SQLite is given; only a real gallery id names a file.
        if not is_gallery_id(gallery_id):
            log.warning(
                "leftover temp not removed, stored gallery id is not a gallery id "
                "run_id=%d id=%.80r",
                run_id,
                gallery_id,
            )
            continue
        try:
            temp = _temp_folder(options[run_id], gallery_id) / f"{gallery_id}.temp"
            remove_regular(temp)
        except (ConfigError, OSError) as error:
            log_failure(
                log,
                "leftover temp not removed",
                error,
                level=logging.WARNING,
                run_id=run_id,
                id=gallery_id,
            )
        else:
            log.info("leftover temp removed run_id=%d path=%s", run_id, temp)
    ids = [run_id for run_id, _ in runs]
    if not ids:
        return ids
    now = utc_now()
    with write(engine) as connection:
        connection.execute(
            update(AppRunItem)
            .where(AppRunItem.run_id.in_(ids), AppRunItem.status == "started")
            .values(status="interrupted", finished_at=now)
        )
        for run_id in ids:
            counts = _status_counts(connection, run_id)
            connection.execute(
                update(AppRun)
                .where(AppRun.id == run_id)
                .values(
                    status="interrupted",
                    finished_at=now,
                    error="the app stopped during this run",
                    **{status: counts.get(status, 0) for status in COUNTED},
                )
            )
    for run_id in ids:
        log.warning("run marked interrupted run_id=%d", run_id)
    return ids


def prune(engine: Engine, keep_days: int, keep_runs: int, log_dir: Path) -> list[int]:
    """Delete finished runs that are both older than keep_days and past the newest keep_runs.

    Whichever rule keeps more wins. Items and runs go in one transaction, then the log files
    named by the deleted ids; queued and running runs are never touched.
    """
    cutoff = as_text(datetime.now(UTC) - timedelta(days=keep_days))
    finished = AppRun.status.in_(FINISHED)
    newest = select(AppRun.id).where(finished).order_by(AppRun.id.desc()).limit(keep_runs)
    prunable = select(AppRun.id).where(
        finished, AppRun.finished_at < cutoff, AppRun.id.not_in(newest)
    )
    with write(engine) as connection:
        ids = list(connection.execute(prunable).scalars())
        if ids:
            connection.execute(delete(AppRunItem).where(AppRunItem.run_id.in_(prunable)))
            connection.execute(delete(AppRun).where(AppRun.id.in_(prunable)))
    for run_id in ids:
        try:
            remove_run_log(log_dir, run_id)
        except (OSError, LogNotFoundError) as error:
            log_failure(log, "run log not removed", error, level=logging.WARNING, run_id=run_id)
    log.info("run history pruned runs=%d", len(ids))
    return ids
