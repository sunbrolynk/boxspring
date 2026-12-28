# Standard library
from pathlib import Path

# Third party
import pytest

# Internal
from app.core.config import ConfigError
from app.services.runs.spec import OVERRIDABLE, RunSpec, snapshot
from tests.support import settings_for

SENTINEL = "sentinel-key-6f1d2c9a"


@pytest.mark.parametrize(
    "sources",
    [{}, {"ids": (1,), "tags": ("a",)}, {"ids": (1,), "id_file": Path("/x")}],
    ids=["none", "ids-and-tags", "ids-and-file"],
)
def test_a_run_needs_exactly_one_source(sources: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="exactly one source"):
        RunSpec("download", **sources)  # type: ignore[arg-type]
    assert RunSpec("download", ids=(1,)).source() == {"ids": [1]}
    assert RunSpec("download", tags=("a b",)).source() == {"tags": ["a b"]}
    assert RunSpec("download", id_file=Path("/x/ids.txt")).source() == {"id_file": "/x/ids.txt"}


@pytest.mark.parametrize(
    "key",
    ["library_path", "nhentai_api_key", "follow_folder_symlinks", "debug", "log_path", "host"],
)
def test_paths_keys_and_trust_settings_cannot_be_set_per_run(tmp_path: Path, key: str) -> None:
    spec = RunSpec("download", ids=(1,), overrides={key: "x", "download_workers": 2})
    with pytest.raises(ConfigError, match=f"^{key} cannot be set per run$"):
        spec.settings(settings_for(tmp_path))


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("download_workers", 0),
        ("download_workers", 17),
        ("download_workers", "5"),
        ("download_workers", True),
        ("library_split", -1),
        ("filename_title_type", "english"),
        ("circumvent_load_balancer", "yes"),
        ("cleanup_temporary_files", 1),
    ],
)
def test_a_bad_override_value_is_refused_by_the_settings_own_rule(
    tmp_path: Path, key: str, value: object
) -> None:
    with pytest.raises(ConfigError, match=f"^{key.upper()} must"):
        RunSpec("download", ids=(1,), overrides={key: value}).settings(settings_for(tmp_path))


def test_good_overrides_apply_on_top_of_the_stored_settings(tmp_path: Path) -> None:
    base = settings_for(tmp_path)
    overrides = {
        "library_split": 100,
        "filename_title_type": "Pretty",
        "download_workers": 16,
        "cleanup_temporary_files": False,
        "circumvent_load_balancer": True,
    }
    assert set(overrides) == set(OVERRIDABLE)
    settings = RunSpec("download", ids=(1,), overrides=overrides).settings(base)
    assert {key: getattr(settings, key) for key in overrides} == overrides
    assert settings.library_path == base.library_path


def test_the_snapshot_finds_the_runs_files_and_never_holds_the_key(tmp_path: Path) -> None:
    settings = settings_for(tmp_path, NHENTAI_API_KEY=SENTINEL)
    values = snapshot(settings)
    assert values["library_path"] == str(tmp_path / "library")
    assert set(values) == {"library_path", "follow_folder_symlinks", *OVERRIDABLE}
    assert SENTINEL not in repr(values)
