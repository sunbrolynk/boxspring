"""The one line format every handler writes: zone-aware time, context keys, redacted, escaped."""

# Standard library
import logging
import re
from collections.abc import Iterable
from datetime import datetime, tzinfo
from typing import Literal, get_args

FORMAT = "[%(asctime)s] %(levelname)-7s %(name)s%(context)s: %(message)s"
LevelName = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
LEVELS: tuple[LevelName, ...] = get_args(LevelName)
# A line starts with this; a physical line that does not continues the one before it.
LINE_PATTERN = re.compile(rf"^\[([^\]]+)\] ({'|'.join(LEVELS)}) +(\S+)((?: \w+=\S+)*): ")
REDACTED = "***"
MIN_REDACTED_LENGTH = 8

# Control characters a terminal could act on, C1 included (0x9B alone starts a sequence).
UNSAFE_CONTROLS = {
    code: f"\\x{code:02x}" for code in (*range(0x20), *range(0x7F, 0xA0)) if code != 0x09
}
# A gallery title or server message with a line break would otherwise forge a log line, and a
# backslash would make an escaped one ambiguous.
_ESCAPES = dict(UNSAFE_CONTROLS)
_ESCAPES |= {0x0A: "\\n", 0x0D: "\\r", 0x5C: "\\\\", 0x2028: "\\u2028", 0x2029: "\\u2029"}
# Lone surrogates, as os.scandir gives for a file name that is not UTF-8, cannot be written.
_ESCAPES |= {code: f"\\u{code:04x}" for code in range(0xD800, 0xE000)}

_SECRET_NAMES = "password|passwd|secret|token|api_key|apikey|authorization|cookie|session|totp|otp"
_RULES = (
    # Cookie headers carry several name=value pairs, so the whole value goes.
    (
        re.compile(
            r"(?i)((?<![A-Za-z0-9])(?:set-)?cookie[\"']?\s*[:=]\s*[\"']?)"
            r"[^\s\"';]+(?:;\s*[^\s\"';]+)*"
        ),
        r"\1***",
    ),
    # An Authorization value is a scheme word then the credential (Bearer, Basic, Key).
    (
        re.compile(
            r"(?i)((?<![A-Za-z0-9])authorization[\"']?\s*[:=]\s*[\"']?)(?:[A-Za-z]+ )?"
            r"[^\s\"',;]+"
        ),
        r"\1***",
    ),
    (re.compile(r"(?i)\b(bearer\s+)[^\s\"',;]+"), r"\1***"),
    (re.compile(r"\b(bxs|nha)_[A-Za-z0-9_-]{8,}"), r"\1_***"),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@"), r"\1***@"),
    (
        re.compile(rf"(?i)((?<![A-Za-z0-9])(?:{_SECRET_NAMES})[\"']?\s*[:=]\s*[\"']?)[^\s\"',;&]+"),
        r"\1***",
    ),
)

_zone: tzinfo | None = None
_known_values: re.Pattern[str] | None = None


def set_zone(zone: tzinfo | None) -> None:
    """Write every following line's time in zone; None is the system zone."""
    global _zone
    _zone = zone


def log_zone() -> tzinfo | None:
    """The zone lines are written in; None is the system zone."""
    return _zone


def set_redacted_values(values: Iterable[str]) -> None:
    """Replace the exact values (the API key) every line hides; ones under 8 characters are
    left out, since hiding them would mangle ordinary words."""
    global _known_values
    kept = sorted({value for value in values if len(value) >= MIN_REDACTED_LENGTH}, key=len)
    _known_values = (
        re.compile("|".join(re.escape(value) for value in reversed(kept))) if kept else None
    )


def redact(text: str) -> str:
    """text with credentials and known secret values replaced by ***."""
    if _known_values is not None:
        text = _known_values.sub(REDACTED, text)
    for pattern, replacement in _RULES:
        text = pattern.sub(replacement, text)
    return text


def local_time(timestamp: float) -> datetime:
    """timestamp in the zone lines are written in."""
    if _zone is None:
        return datetime.fromtimestamp(timestamp).astimezone()
    return datetime.fromtimestamp(timestamp, _zone)


def utc_offset(timestamp: float) -> str:
    """The zone's offset at timestamp as lines write it, for example -05:00."""
    return local_time(timestamp).isoformat(timespec="seconds")[-6:]


class LineFormatter(logging.Formatter):
    """One line per record, then any traceback or stack with each line indented by a tab."""

    def __init__(self) -> None:
        super().__init__(FORMAT)

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        return local_time(record.created).isoformat(timespec="seconds")

    def format(self, record: logging.LogRecord) -> str:
        # Only the message is redacted: the prefix is the app's own, and actor=token:5 must
        # keep its id.
        record.message = redact(record.getMessage())
        record.asctime = self.formatTime(record)
        if not hasattr(record, "context"):
            record.context = ""
        text = self.formatMessage(record).translate(_ESCAPES)
        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        blocks = [record.exc_text, record.stack_info and self.formatStack(record.stack_info)]
        for block in filter(None, blocks):
            for line in redact(block).split("\n"):
                text += "\n\t" + line.translate(_ESCAPES)
        return text
