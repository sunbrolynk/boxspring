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


def as_text(moment: datetime) -> str:
    """moment as RFC 3339 UTC text to the second, the form every app_* time column holds, so
    stored times compare as text.
    """
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def utc_now() -> str:
    """Now in the form every app_* time column holds."""
    return as_text(datetime.now(UTC))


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


class AppLibraryItem(AppBase):
    """A gallery's cbz as last seen in the library; the file itself is the truth.

    relpath is relative to LIBRARY_PATH with / between parts. saved_run_id has no foreign key:
    runs are pruned, the row stays. saved_at is when a run saved it, or the file's own time for
    a file found already there.
    """

    __tablename__ = "app_library_item"

    gallery_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    relpath: Mapped[str] = mapped_column(Text)
    bytes: Mapped[int] = mapped_column(Integer)
    mtime_ns: Mapped[int] = mapped_column(Integer)
    saved_run_id: Mapped[int | None] = mapped_column(Integer)
    saved_at: Mapped[str] = mapped_column(Text)


class AppUser(AppBase):
    """An account. username_key, the casefolded NFC name, is what logins match on.

    role: admin, the only role this build knows; any other word denies. Two-factor is on exactly
    when totp_secret is set; totp_pending_secret waits for its first code to become totp_secret.
    """

    __tablename__ = "app_user"
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(Text)
    username_key: Mapped[str] = mapped_column(Text, unique=True)
    password_hash: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text, server_default="admin")
    password_changed_at: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[str] = mapped_column(Text)
    totp_secret: Mapped[str | None] = mapped_column(Text)
    totp_pending_secret: Mapped[str | None] = mapped_column(Text)
    totp_last_step: Mapped[int | None] = mapped_column(Integer)
    totp_failures: Mapped[int] = mapped_column(Integer, server_default="0")


class AppRecoveryCode(AppBase):
    """One unused recovery code, as the SHA-256 of its normalised text; using it deletes it."""

    __tablename__ = "app_recovery_code"
    __table_args__ = (
        Index("ix_app_recovery_code_user_id", "user_id"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer)
    code_hash: Mapped[str] = mapped_column(Text, unique=True)
    created_at: Mapped[str] = mapped_column(Text)


class AppToken(AppBase):
    """A browser session or an API token; only the SHA-256 of its secret is kept.

    kind: session or token. scope: read, run or admin. Sessions are deleted when they end;
    tokens keep their row with revoked_at set, so `token list` still shows them.
    """

    __tablename__ = "app_token"
    __table_args__ = (Index("ix_app_token_user_id", "user_id"), {"sqlite_autoincrement": True})

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(Text)
    name: Mapped[str | None] = mapped_column(Text)
    scope: Mapped[str] = mapped_column(Text)
    token_hash: Mapped[str] = mapped_column(Text, unique=True)
    display_prefix: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text)
    last_used_at: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[str | None] = mapped_column(Text)
    revoked_at: Mapped[str | None] = mapped_column(Text)
    remember: Mapped[bool] = mapped_column(Boolean, default=False)
    ip: Mapped[str | None] = mapped_column(Text)
    user_agent: Mapped[str | None] = mapped_column(Text)
