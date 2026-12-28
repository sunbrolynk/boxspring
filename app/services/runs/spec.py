"""What a run does: its kind, where its ids come from, and the options it may change."""

# Standard library
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

# Internal
from app.core.config import ConfigError, Settings, parse_setting
from app.services.nhentai.validation import is_gallery_id

RunKind = Literal["metadata", "download"]
MAX_RUN_IDS = 100_000
# Paths, the API key, debug and symlink following are never per run.
OVERRIDABLE = (
    "library_split",
    "filename_title_type",
    "download_workers",
    "cleanup_temporary_files",
    "circumvent_load_balancer",
)
# What a run's stored options hold: enough to find its files again, never the key.
SNAPSHOT = ("library_path", "follow_folder_symlinks", *OVERRIDABLE)


class TooManyIdsError(ValueError):
    """A run asked for more than MAX_RUN_IDS galleries."""


@dataclass(frozen=True)
class RunSpec:
    """One run: exactly one of ids, id_file (command line only) or tags, plus overrides."""

    kind: RunKind
    ids: tuple[int, ...] | None = None
    id_file: Path | None = None
    tags: tuple[str, ...] | None = None
    overrides: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Refuse a source no run could use, wherever the spec came from; ValueError."""
        if sum(source is not None for source in (self.ids, self.id_file, self.tags)) != 1:
            raise ValueError("a run needs exactly one source: ids, id_file or tags")
        if self.ids is not None:
            if not (self.ids and all(is_gallery_id(gid) for gid in self.ids)):
                raise ValueError("ids must be one or more gallery ids: positive whole numbers")
            if len(self.ids) > MAX_RUN_IDS:
                raise TooManyIdsError(f"a run takes at most {MAX_RUN_IDS} ids")
        if self.tags is not None:
            if not (self.tags and all(isinstance(tag, str) and tag for tag in self.tags)):
                raise ValueError("tags must be one or more non-empty search terms")
            try:
                parse_setting("NHENTAI_TAGS", list(self.tags))
            except ConfigError:
                raise ValueError(
                    "a search term holds bytes that are not valid UTF-8 text"
                ) from None

    def settings(self, base: Settings) -> Settings:
        """base with the overrides applied, each checked by the setting's own parser."""
        refused = sorted(set(self.overrides) - set(OVERRIDABLE))
        if refused:
            raise ConfigError(f"{', '.join(refused)} cannot be set per run")
        return replace(
            base,
            **{key: parse_setting(key.upper(), value) for key, value in self.overrides.items()},
        )

    def source(self) -> dict[str, Any]:
        """The source as JSON-ready data for the run's record."""
        if self.ids is not None:
            return {"ids": list(self.ids)}
        if self.id_file is not None:
            return {"id_file": str(self.id_file)}
        return {"tags": list(self.tags or ())}


def snapshot(settings: Settings) -> dict[str, Any]:
    """The run's effective options as JSON-ready data."""
    values = {key: getattr(settings, key) for key in SNAPSHOT}
    values["library_path"] = str(settings.library_path)
    return values
