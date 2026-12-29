"""Settings from environment variables, then the old TOML file ./config/.env.

Rust's keys and defaults carry over; DATABASE_PATH, NHENTAI_API_KEY, LOG_PATH, HOST, PORT,
ALLOWED_HOSTS, TRUSTED_PROXIES, ACCESS_LOG, FOLLOW_FOLDER_SYMLINKS, the HISTORY_KEEP_* keys,
TIMEZONE and the log retention keys are new, and LIBRARY_PATH, required in Rust, defaults to
./hentai/. An unset NHENTAI_TAGS is an empty list. TZ sets TIMEZONE when TIMEZONE itself is
unset. This module also decides which Host names the server answers to.
"""

# Standard library
import ipaddress
import logging
import math
import os
import re
import tomllib
import zoneinfo
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any, Literal

# Internal
from app.core.text import encodes_as_utf8
from app.core.validation import is_int_in

log = logging.getLogger(__name__)

DEFAULT_CONFIG_FILE = Path("./config/.env")
TitleType = Literal["English", "Japanese", "Pretty"]
TITLE_TYPES: tuple[TitleType, ...] = ("English", "Japanese", "Pretty")
# Keys the Rust version used to get past Cloudflare; the v2 API needs none of them.
IGNORED_KEYS = ("USER_AGENT", "COOKIE", "CF_CLEARANCE", "CSRFTOKEN")
MAX_WORKERS = 16
MIN_SECURITY_LOG_DAYS, MAX_SECURITY_LOG_DAYS = 7, 3650
MAX_ZONE_NAME = 64
_ZONE_NAME = re.compile(r"[A-Za-z0-9_+\-/]+")
# Zone files that name no place: whatever the machine says, a template, or a dummy.
_NOT_ZONES = ("localtime", "posixrules", "Factory")
# Needed before the database is open, so they come from the environment or the file only.
BOOTSTRAP_KEYS = (
    "DATABASE_PATH",
    "DEBUG",
    "LOG_PATH",
    "HOST",
    "PORT",
    "ALLOWED_HOSTS",
    "TRUSTED_PROXIES",
    "ACCESS_LOG",
)
# Accepted as Host on any port whatever ALLOWED_HOSTS says. Unless any name is accepted, a page
# that rebinds its own name to 127.0.0.1 still sends that name, and is refused.
LOOPBACK_NAMES = ("127.0.0.1", "[::1]", "localhost")
# Underscores are not valid in DNS host names, but Docker service and container names carry them
# and a proxy forwards those as Host; only listed names ever match.
_HOST_LABEL = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?")


class ConfigError(Exception):
    """A setting is missing, malformed or of the wrong type."""


class SecretStr:
    """A string that never shows its value in repr, str, logs or tracebacks."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def get_secret_value(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "***"

    __str__ = __repr__

    def __eq__(self, other: object) -> bool:
        return isinstance(other, SecretStr) and other._value == self._value

    def __hash__(self) -> int:
        return hash(self._value)


@dataclass(frozen=True)
class Settings:
    """Every setting the app reads, already typed and with paths resolved."""

    circumvent_load_balancer: bool
    cleanup_temporary_files: bool
    debug: bool
    dontdownloadme_filepath: Path
    download_workers: int
    downloadme_filepath: Path
    filename_title_type: TitleType
    library_path: Path
    library_split: int
    nhentai_tags: tuple[str, ...]
    sleep_interval: int
    nhentai_api_key: SecretStr | None
    database_path: Path
    follow_folder_symlinks: bool
    history_keep_days: int
    history_keep_runs: int
    log_path: Path
    host: str
    port: int
    allowed_hosts: tuple[str, ...]
    trusted_proxies: tuple[str, ...]
    access_log: bool
    timezone: str
    server_log_mb: int
    server_log_files: int
    security_log_days: int
    log_max_mb: int


def _as_bool(key: str, value: object) -> bool:
    if isinstance(value, bool):
        return value
    raise ConfigError(f"{key} must be true or false")


def _as_count(key: str, value: object) -> int:
    if is_int_in(value, 0, math.inf):
        return value
    raise ConfigError(f"{key} must be a whole number of 0 or more")


def _as_path(key: str, value: object) -> Path:
    if not isinstance(value, str) or not value or "\0" in value:
        raise ConfigError(f"{key} must be a non-empty path")
    try:
        path = Path(value).expanduser().resolve()
    except (OSError, RuntimeError) as error:
        # RuntimeError: an unknown ~user, or a symlink loop on Python 3.12.
        raise ConfigError(f"{key} could not be resolved: {type(error).__name__}") from None
    log.info("config path key=%s path=%s", key, path)
    return path


def _as_host(key: str, value: object) -> str:
    if isinstance(value, str) and value and all(" " < char < "\x7f" for char in value):
        return value
    raise ConfigError(f"{key} must be a host name or IP address")


def _as_entries(key: str, value: object) -> list[str]:
    """A comma-separated string or a list of strings, each entry stripped; "" is no entries."""
    if isinstance(value, str):
        entries = [entry.strip() for entry in value.split(",")] if value.strip() else []
    elif isinstance(value, list) and all(isinstance(entry, str) for entry in value):
        entries = [entry.strip() for entry in value]
    else:
        raise ConfigError(f"{key} must be a comma-separated string or a list of strings")
    if "" in entries:
        raise ConfigError(f"{key} has an empty entry")
    return entries


def _host_pattern(key: str, entry: str) -> str:
    """One ALLOWED_HOSTS entry as the Host check compares it: lowercase, IPv6 as [compressed]."""
    refused = ConfigError(
        f"{key} entry {entry!r} must be a host name, *.domain or IP address, without a port"
    )
    if entry == "*":
        raise ConfigError(f"{key} cannot be *; list the names this server is reached by")
    if not entry.isascii():
        raise ConfigError(f"{key} entry {entry!r} is not ASCII; write the name in punycode (xn--)")
    name = entry.lower()
    bracketed = name.startswith("[") and name.endswith("]")
    try:
        address = ipaddress.ip_address(name[1:-1] if bracketed else name)
    except ValueError:
        address = None
    if isinstance(address, ipaddress.IPv6Address) and not address.scope_id:
        return f"[{address.compressed}]"
    if isinstance(address, ipaddress.IPv4Address) and not bracketed:
        return address.compressed
    labels = name.removeprefix("*.").split(".")
    if address is not None or len(name) > 253 or labels[-1].isdigit():
        raise refused
    if not all(_HOST_LABEL.fullmatch(label) for label in labels):
        raise refused
    return name


def _as_allowed_hosts(key: str, value: object) -> tuple[str, ...]:
    return tuple(_host_pattern(key, entry) for entry in _as_entries(key, value))


def _as_proxies(key: str, value: object) -> tuple[str, ...]:
    networks = []
    for entry in _as_entries(key, value):
        try:
            if "%" in entry:
                raise ValueError(entry)
            network = ipaddress.ip_network(entry, strict=True)
        except ValueError:
            raise ConfigError(
                f"{key} entry {entry!r} must be an IP address or a network such as "
                "10.0.0.0/24 with no host bits set"
            ) from None
        if network.prefixlen == 0:
            raise ConfigError(
                f"{key} entry {entry!r} would trust every address; use the proxy's own"
            )
        networks.append(str(network))
    return tuple(networks)


def _as_title_type(key: str, value: object) -> TitleType:
    if value in TITLE_TYPES:
        return value
    raise ConfigError(f"{key} must be one of {', '.join(TITLE_TYPES)}")


def _as_tags(key: str, value: object) -> tuple[str, ...]:
    if not (isinstance(value, list) and all(isinstance(term, str) for term in value)):
        raise ConfigError(f'{key} must be a list of strings, for example ["tag:ffm-threesome"]')
    if not all(encodes_as_utf8(term) for term in value):
        raise ConfigError(f"{key} holds bytes that are not valid UTF-8 text")
    return tuple(value)


def _as_api_key(key: str, value: object) -> SecretStr | None:
    if not isinstance(value, str):
        raise ConfigError(f"{key} must be a string")
    value = value.strip()
    if not value:
        return None
    # The key goes into an HTTP header, so anything outside printable ASCII would break it.
    if not all(" " < char < "\x7f" for char in value):
        raise ConfigError(f"{key} holds characters an API key cannot contain")
    return SecretStr(value)


def _as_range(low: int, high: int) -> Callable[[str, object], int]:
    def parse(key: str, value: object) -> int:
        if is_int_in(value, low, high):
            return value
        raise ConfigError(f"{key} must be a whole number from {low} to {high}")

    return parse


def _as_security_days(key: str, value: object) -> int:
    if is_int_in(value, 0, 0) or is_int_in(value, MIN_SECURITY_LOG_DAYS, MAX_SECURITY_LOG_DAYS):
        return value
    raise ConfigError(
        f"{key} must be 0 (keep every day) or a whole number from {MIN_SECURITY_LOG_DAYS} to "
        f"{MAX_SECURITY_LOG_DAYS}"
    )


@cache
def _zone_names() -> frozenset[str]:
    return frozenset(zoneinfo.available_timezones() - set(_NOT_ZONES))


def _as_timezone(key: str, value: object) -> str:
    """An IANA zone name exactly as the zone database spells it, or "" for the system zone."""
    if not isinstance(value, str):
        raise ConfigError(f"{key} must be a time zone name such as America/New_York")
    if value and not (
        len(value) <= MAX_ZONE_NAME and _ZONE_NAME.fullmatch(value) and value in _zone_names()
    ):
        raise ConfigError(
            f"{key} must be a time zone name such as America/New_York or Europe/London, "
            "spelled as in the zone database, or empty for the system's own zone"
        )
    return value


_PARSERS: dict[str, Callable[[str, object], Any]] = {
    "CIRCUMVENT_LOAD_BALANCER": _as_bool,
    "CLEANUP_TEMPORARY_FILES": _as_bool,
    "DEBUG": _as_bool,
    "DONTDOWNLOADME_FILEPATH": _as_path,
    "DOWNLOAD_WORKERS": _as_range(1, MAX_WORKERS),
    "DOWNLOADME_FILEPATH": _as_path,
    "FILENAME_TITLE_TYPE": _as_title_type,
    "LIBRARY_PATH": _as_path,
    "LIBRARY_SPLIT": _as_count,
    "NHENTAI_TAGS": _as_tags,
    "SLEEP_INTERVAL": _as_count,
    "NHENTAI_API_KEY": _as_api_key,
    "DATABASE_PATH": _as_path,
    "FOLLOW_FOLDER_SYMLINKS": _as_bool,
    "HISTORY_KEEP_DAYS": _as_count,
    "HISTORY_KEEP_RUNS": _as_count,
    "LOG_PATH": _as_path,
    "HOST": _as_host,
    "PORT": _as_range(1, 65535),
    "ALLOWED_HOSTS": _as_allowed_hosts,
    "TRUSTED_PROXIES": _as_proxies,
    "ACCESS_LOG": _as_bool,
    "TIMEZONE": _as_timezone,
    "SERVER_LOG_MB": _as_range(1, 100),
    "SERVER_LOG_FILES": _as_range(1, 20),
    "SECURITY_LOG_DAYS": _as_security_days,
    "LOG_MAX_MB": _as_count,
}
SETTING_KEYS = tuple(_PARSERS)

_DEFAULTS: dict[str, object] = {
    "CIRCUMVENT_LOAD_BALANCER": False,
    "CLEANUP_TEMPORARY_FILES": True,
    "DEBUG": False,
    "DONTDOWNLOADME_FILEPATH": "./config/dontdownloadme.txt",
    "DOWNLOAD_WORKERS": 5,
    "DOWNLOADME_FILEPATH": "./config/downloadme.txt",
    "FILENAME_TITLE_TYPE": "English",
    "LIBRARY_PATH": "./hentai/",
    "LIBRARY_SPLIT": 0,
    "NHENTAI_TAGS": [],
    "SLEEP_INTERVAL": 50000,
    "NHENTAI_API_KEY": "",
    "DATABASE_PATH": "./db/db.sqlite",
    "FOLLOW_FOLDER_SYMLINKS": True,
    "HISTORY_KEEP_DAYS": 90,
    "HISTORY_KEEP_RUNS": 500,
    "LOG_PATH": "./log/",
    "HOST": "127.0.0.1",
    "PORT": 8000,
    "ALLOWED_HOSTS": "",
    "TRUSTED_PROXIES": "",
    "ACCESS_LOG": False,
    "TIMEZONE": "",
    "SERVER_LOG_MB": 10,
    "SERVER_LOG_FILES": 5,
    "SECURITY_LOG_DAYS": 30,
    "LOG_MAX_MB": 1024,
}


def parse_setting(key: str, value: object) -> Any:
    """The typed value of one setting, by the same rules wherever it came from.

    None is refused for every key: no setting has a null value, so a null sent to the API,
    stored in the database or given as a run override fails here.
    """
    if key not in _PARSERS:
        raise ConfigError(f"{key} is not a setting")
    if value is None:
        raise ConfigError(f"{key} cannot be empty (null)")
    return _PARSERS[key](key, value)


def _env_value(key: str, raw: str) -> object:
    """Read an env var as TOML when it is valid, so `true`, `5` and `["a"]` keep their types."""
    if key in ("NHENTAI_API_KEY", "FILENAME_TITLE_TYPE", "TIMEZONE") or _PARSERS[key] is _as_path:
        return raw
    try:
        return tomllib.loads(f"value = {raw}")["value"]
    except tomllib.TOMLDecodeError:
        return raw


def _read_file(config_file: Path) -> dict[str, Any]:
    """The TOML file's values, {} when it does not exist; any other problem is a ConfigError."""
    # from None throughout: the underlying errors can quote bytes from the file.
    try:
        shown = config_file.absolute()
        if not config_file.exists():
            log.info("config file absent path=%s", shown)
            return {}
        with config_file.open("rb") as handle:
            data = tomllib.load(handle)
        others_can_read = config_file.stat().st_mode & 0o077
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"{config_file} is not valid TOML: {error}") from None
    except UnicodeDecodeError:
        raise ConfigError(f"{config_file} is not UTF-8 text; save it as UTF-8") from None
    except OSError as error:
        reason = error.strerror or type(error).__name__
        raise ConfigError(f"{config_file} could not be read: {reason}") from None
    log.info("config file loaded path=%s", shown)
    if os.name == "posix" and str(data.get("NHENTAI_API_KEY", "")).strip() and others_can_read:
        log.warning(
            "config file holds NHENTAI_API_KEY and other users can read it; "
            "restrict it with chmod 600 path=%s",
            shown,
        )
    return data


def tz_zone(env: Mapping[str, str]) -> str | None:
    """The zone TZ names without POSIX's optional leading ':', None when TZ is unset."""
    tz = env.get("TZ")
    return None if tz is None else tz.removeprefix(":")


def env_zone(env: Mapping[str, str]) -> tuple[str, str] | None:
    """The zone the environment sets and the variable that sets it: TIMEZONE, else TZ.

    None when neither is set. Either one locks the TIMEZONE setting.
    """
    if "TIMEZONE" in env:
        return env["TIMEZONE"], "TIMEZONE"
    tz = tz_zone(env)
    return None if tz is None else (tz, "TZ")


def load_settings(
    env: Mapping[str, str] | None = None, config_file: Path = DEFAULT_CONFIG_FILE
) -> Settings:
    """Build Settings: an env var wins over the file, the file over the Rust defaults."""
    env = os.environ if env is None else env
    file_values = _read_file(config_file)
    for key in IGNORED_KEYS:
        if key in env or key in file_values:
            log.info("config key %s is not used and is ignored", key)

    values: dict[str, Any] = {}
    for key in _PARSERS:
        if key in env:
            raw: object = _env_value(key, env[key])
        else:
            raw = file_values.get(key, _DEFAULTS[key])
        values[key.lower()] = parse_setting(key, raw)
    zone = env_zone(env)
    if zone is not None:
        values["timezone"] = _as_timezone(zone[1], zone[0])
    return Settings(**values)


def is_loopback(host: str) -> bool:
    """True when HOST listens on this computer only."""
    try:
        return host.lower() == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def allowed_hosts(settings: Settings) -> list[str]:
    """The Host names the server answers to; ["*"] accepts any.

    Any name only with ALLOWED_HOSTS and TRUSTED_PROXIES unset and HOST beyond this computer,
    which serve warns about on every start.
    """
    if settings.allowed_hosts or settings.trusted_proxies or is_loopback(settings.host):
        return [*LOOPBACK_NAMES, *settings.allowed_hosts]
    return ["*"]
