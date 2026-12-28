"""Tables the app adds beside the Rust schema, all named app_*.

They have their own declarative base so models.Base stays exactly the Rust set. Gallery ids are
plain integers without foreign keys, times are RFC 3339 UTC text and JSON columns are validated
when read.
"""

# Standard library
from datetime import UTC, datetime

# Third party
from sqlalchemy import Boolean, Index, Integer, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utc_now() -> str:
    """Now as RFC 3339 UTC text, the form every app_* time column holds."""
    return datetime.now(UTC).isoformat(timespec="seconds")


class AppBase(DeclarativeBase):
    """Declarative base for the app_* tables."""


class AppSetting(AppBase):
    """One setting as JSON text, read back through the same parsers as the config file."""

    __tablename__ = "app_setting"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[str] = mapped_column(Text)


class AppRun(AppBase):
    """One metadata or download run with the options and source it started with.

    status: queued, running, succeeded, failed, cancelled or interrupted.
    """

    __tablename__ = "app_run"
    # AUTOINCREMENT: a pruned run's id, which names its log file, is never handed out again.
    __table_args__ = (
        Index("ix_app_run_status", "status"),
        Index("ix_app_run_finished_at", "finished_at"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[int | None] = mapped_column(Integer)
    trigger: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    options_json: Mapped[str] = mapped_column(Text)
    source_json: Mapped[str] = mapped_column(Text)
    ids_total: Mapped[int] = mapped_column(Integer, default=0)
    saved: Mapped[int] = mapped_column(Integer, default=0)
    skipped: Mapped[int] = mapped_column(Integer, default=0)
    not_found: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    truncated: Mapped[bool] = mapped_column(Boolean, default=False)
    queued_at: Mapped[str] = mapped_column(Text)
    started_at: Mapped[str | None] = mapped_column(Text)
    finished_at: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)


class AppRunItem(AppBase):
    """One gallery of a run, written at run start and committed as each gallery ends.

    status: pending, started, saved, skipped, not_found, failed or interrupted.
    """

    __tablename__ = "app_run_item"

    run_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    gallery_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    position: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    finished_at: Mapped[str | None] = mapped_column(Text)
