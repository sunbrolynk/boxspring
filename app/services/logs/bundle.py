"""A zip of log files to attach to a bug report.

Every line is redacted again on the way in, and summary.txt never holds a path, a username or
a host value.
"""

# Standard library
import ipaddress
import os
import platform
import zipfile
from contextlib import ExitStack
from dataclasses import fields
from pathlib import Path
from typing import IO, BinaryIO

# Third party
from sqlalchemy import Engine, func, select

# Internal
from app import __version__
from app.core.config import Settings, is_loopback
from app.core.files import LinkLoopError, resolves_inside
from app.core.logging import SECURITY_LOG, SERVER_LOG, redact
from app.db.app_models import AppUser
from app.services.logs.names import LogName, open_log, parse

MAX_INPUT_BYTES = 50 * 1024 * 1024
SUMMARY = "summary.txt"
NOT_READ = "not read; the values below come from the environment and config file only"
_CREATE_FLAGS = (
    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
)


class BundleRefusedError(Exception):
    """The bundle asked for is not written; the message says why."""


def chosen(include: list[str], include_security: bool) -> list[LogName]:
    """server.log, then each name in include once, then security.log when include_security.

    LogNotFoundError for a name off the allowlist; BundleRefusedError for a security.log name
    without include_security.
    """
    names = [parse(SERVER_LOG)]
    for text in include:
        name = parse(text)
        if name.kind == "security" and not include_security:
            raise BundleRefusedError("security.log files go in only with --include-security")
        names.append(name)
    if include_security:
        names.append(parse(SECURITY_LOG))
    return list(dict.fromkeys(names))


def account_counts(engine: Engine) -> tuple[int, int]:
    """How many accounts there are and how many of them sign in with a second factor."""
    with engine.connect() as connection:
        users, two_factor = connection.execute(
            select(func.count(), func.count(AppUser.totp_secret))
        ).one()
    return users, two_factor


def host_class(host: str) -> str:
    """loopback, any (every address of this computer) or LAN, never the value itself."""
    if is_loopback(host):
        return "loopback"
    try:
        unspecified = ipaddress.ip_address(host.strip("[]")).is_unspecified
    except ValueError:
        unspecified = False
    return "any" if unspecified else "LAN"


def summary(settings: Settings, zone: dict[str, str], accounts: tuple[int, int] | None) -> str:
    """The facts a bug report needs about this setup, one `name: value` per line.

    accounts is None when the database was not read: the settings then come from the
    environment and config file only, the summary says so, and whether an API key is stored
    there is unknown.
    """
    read = accounts is not None
    users, two_factor = accounts if accounts is not None else ("unknown", "unknown")
    facts: dict[str, object] = {
        "stored settings": "read" if read else NOT_READ,
        "version": __version__,
        "python": platform.python_version(),
        "os": f"{platform.system()} {platform.release()}",
        "timezone": f"{zone['name']} (from {zone['source']})",
        "LIBRARY_SPLIT": settings.library_split,
    }
    for field in fields(settings):
        value = getattr(settings, field.name)
        if isinstance(value, bool):
            facts[field.name.upper()] = "true" if value else "false"
    facts |= {
        "api key set": "yes"
        if settings.nhentai_api_key is not None
        else "no"
        if read
        else "unknown",
        "accounts": users,
        "accounts with two-factor sign-in": two_factor,
        "ALLOWED_HOSTS entries": len(settings.allowed_hosts),
        "TRUSTED_PROXIES entries": len(settings.trusted_proxies),
        "HOST": host_class(settings.host),
    }
    return "".join(f"{name}: {value}\n" for name, value in facts.items())


def _entry(arcname: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(arcname)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = 0o600 << 16
    return info


def _copy_redacted(handle: BinaryIO, size: int, entry: IO[bytes]) -> None:
    """The whole lines in the first size bytes of handle into entry, each line redacted; bytes
    that are not UTF-8 go through unchanged."""
    remaining = size
    for raw in handle:
        raw = raw[:remaining]
        remaining -= len(raw)
        if not raw.endswith(b"\n"):
            # A cut line can end inside a secret, where no redaction pattern matches any more.
            break
        text = redact(raw.decode("utf-8", "surrogateescape"))
        entry.write(text.encode("utf-8", "surrogateescape"))


def write_bundle(log_dir: Path, out: Path, names: list[LogName], summary_text: str) -> int:
    """Write the zip of names and summary_text to out, owner-only; the bytes of log read.

    BundleRefusedError when out is inside log_dir, goes through a link loop or already exists,
    or the files hold more than MAX_INPUT_BYTES; LogNotFoundError when one of them is missing.
    A zip that fails part-way is removed.
    """
    try:
        inside = resolves_inside(out.absolute().parent, log_dir)
    except LinkLoopError as error:
        raise BundleRefusedError(f"{error}; the bundle is not written there") from None
    if inside:
        raise BundleRefusedError("the bundle cannot be written inside the log folder")
    with ExitStack() as stack:
        sources = []
        for name in names:
            handle = stack.enter_context(open_log(log_dir, name))
            sources.append((name, handle, os.fstat(handle.fileno()).st_size))
        total = sum(size for _name, _handle, size in sources)
        if total > MAX_INPUT_BYTES:
            raise BundleRefusedError(
                f"the chosen logs hold {total} bytes, over the {MAX_INPUT_BYTES} a bundle "
                "takes; include fewer files"
            )
        try:
            descriptor = os.open(out, _CREATE_FLAGS, 0o600)
        except FileExistsError:
            raise BundleRefusedError(f"{out} already exists; it is never overwritten") from None
        try:
            with (
                os.fdopen(descriptor, "wb") as file,
                zipfile.ZipFile(file, "w", zipfile.ZIP_DEFLATED) as archive,
            ):
                for name, handle, size in sources:
                    with archive.open(_entry(name.relpath), "w") as entry:
                        _copy_redacted(handle, size, entry)
                archive.writestr(_entry(SUMMARY), summary_text)
        except BaseException:
            out.unlink(missing_ok=True)
            raise
    return total
