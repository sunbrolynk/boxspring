# Standard library
import logging
import os
import zoneinfo
from collections.abc import Iterator
from pathlib import Path

# Third party
import pytest

# Internal
from app.core import config
from app.core.config import (
    IGNORED_KEYS,
    LOOPBACK_NAMES,
    SETTING_KEYS,
    ConfigError,
    SecretStr,
    allowed_hosts,
    is_loopback,
    load_settings,
    parse_setting,
)
from tests.conftest import API_KEY


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    return tmp_path / "config.toml"


def write(path: Path, text: str, mode: int = 0o600) -> Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def test_defaults_match_the_rust_config_when_nothing_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    settings = load_settings({}, tmp_path / "absent.toml")
    assert settings.circumvent_load_balancer is False
    assert settings.cleanup_temporary_files is True
    assert settings.debug is False
    assert settings.download_workers == 5
    assert settings.filename_title_type == "English"
    assert settings.library_split == 0
    assert settings.nhentai_tags == ()
    assert settings.sleep_interval == 50000
    assert settings.nhentai_api_key is None
    assert settings.library_path == tmp_path / "hentai"
    assert settings.database_path == tmp_path / "db" / "db.sqlite"
    assert settings.downloadme_filepath == tmp_path / "config" / "downloadme.txt"
    assert settings.dontdownloadme_filepath == tmp_path / "config" / "dontdownloadme.txt"


def test_env_wins_over_the_file_and_the_file_wins_over_defaults(config_file: Path) -> None:
    write(
        config_file, 'DOWNLOAD_WORKERS = 3\nLIBRARY_SPLIT = 100\nFILENAME_TITLE_TYPE = "Pretty"\n'
    )
    settings = load_settings({"DOWNLOAD_WORKERS": "7", "DEBUG": "true"}, config_file)
    assert settings.download_workers == 7  # env over file
    assert settings.library_split == 100  # file over default
    assert settings.filename_title_type == "Pretty"
    assert settings.debug is True  # env over default
    assert settings.sleep_interval == 50000  # untouched default


def test_env_values_keep_their_toml_types(config_file: Path) -> None:
    settings = load_settings(
        {"NHENTAI_TAGS": '["tag:ffm-threesome", "pages:<4"]', "LIBRARY_PATH": "/srv/lib 1"},
        config_file,
    )
    assert settings.nhentai_tags == ("tag:ffm-threesome", "pages:<4")
    assert settings.library_path == Path("/srv/lib 1")
    with pytest.raises(ConfigError, match="NHENTAI_TAGS"):
        load_settings({"NHENTAI_TAGS": "tag:ffm-threesome"}, config_file)


@pytest.mark.parametrize("key", IGNORED_KEYS)
@pytest.mark.parametrize("source", ["env", "file"])
def test_ignored_rust_keys_give_a_notice_naming_only_the_key(
    key: str, source: str, config_file: Path, caplog: pytest.LogCaptureFixture
) -> None:
    secret = "cookie-value-that-must-not-leak"
    env = {key: secret} if source == "env" else {}
    write(config_file, f'{key} = "{secret}"\n' if source == "file" else "")
    caplog.set_level(logging.INFO, logger="app.core.config")
    load_settings(env, config_file)
    notices = [r.getMessage() for r in caplog.records if "is ignored" in r.getMessage()]
    assert notices == [f"config key {key} is not used and is ignored"]
    assert secret not in caplog.text


def test_unknown_keys_are_ignored_without_a_notice(
    config_file: Path, caplog: pytest.LogCaptureFixture
) -> None:
    write(config_file, 'SOMETHING_ELSE = "x"\nDOWNLOAD_WORKERS = 2\n')
    caplog.set_level(logging.INFO, logger="app.core.config")
    assert load_settings({}, config_file).download_workers == 2
    assert "is ignored" not in caplog.text
    assert "SOMETHING_ELSE" not in caplog.text


@pytest.mark.parametrize(
    ("key", "toml_value"),
    [
        ("DEBUG", '"wrong-value-xyz"'),
        ("CLEANUP_TEMPORARY_FILES", "1"),
        ("DOWNLOAD_WORKERS", '"wrong-value-xyz"'),
        ("DOWNLOAD_WORKERS", "-1"),
        ("LIBRARY_SPLIT", "true"),
        ("SLEEP_INTERVAL", "1.5"),
        ("FILENAME_TITLE_TYPE", '"wrong-value-xyz"'),
        ("NHENTAI_TAGS", '"wrong-value-xyz"'),
        ("NHENTAI_TAGS", "[1, 2]"),
        ("LIBRARY_PATH", "12345"),
        ("DATABASE_PATH", '""'),
        ("NHENTAI_API_KEY", "12345"),
    ],
)
def test_wrong_type_names_the_key_and_not_the_value(
    key: str, toml_value: str, config_file: Path
) -> None:
    write(config_file, f"{key} = {toml_value}\n")
    with pytest.raises(ConfigError) as caught:
        load_settings({}, config_file)
    assert key in str(caught.value)
    assert "wrong-value-xyz" not in str(caught.value)
    assert "12345" not in str(caught.value)


def test_search_terms_that_are_not_utf8_name_the_key_not_the_term(config_file: Path) -> None:
    bad = "tag:caf\udce9"
    with pytest.raises(ConfigError) as caught:
        load_settings({"NHENTAI_TAGS": f'["tag:ok", "{bad}"]'}, config_file)
    assert "NHENTAI_TAGS" in str(caught.value)
    assert bad not in str(caught.value) and "caf" not in str(caught.value)
    settings = load_settings({"NHENTAI_TAGS": '["tag:ok", "tag:café"]'}, config_file)
    assert settings.nhentai_tags == ("tag:ok", "tag:café")


def test_nul_in_a_path_is_rejected_from_env_and_file(config_file: Path) -> None:
    with pytest.raises(ConfigError, match="LIBRARY_PATH"):
        load_settings({"LIBRARY_PATH": "/srv/lib\0/x"}, config_file)
    write(config_file, 'DATABASE_PATH = "/srv/db\\u0000.sqlite"\n')
    with pytest.raises(ConfigError, match="DATABASE_PATH"):
        load_settings({}, config_file)
    write(config_file, 'DATABASE_PATH = "~/db.sqlite"\n')
    assert load_settings({}, config_file).database_path == Path.home() / "db.sqlite"


def test_api_key_is_stripped_and_blank_means_anonymous(config_file: Path) -> None:
    settings = load_settings({"NHENTAI_API_KEY": f"  {API_KEY}\n"}, config_file)
    assert settings.nhentai_api_key == SecretStr(API_KEY)
    assert load_settings({"NHENTAI_API_KEY": "   "}, config_file).nhentai_api_key is None
    write(config_file, f'NHENTAI_API_KEY = "{API_KEY}"\n')
    assert load_settings({"NHENTAI_API_KEY": ""}, config_file).nhentai_api_key is None


@pytest.mark.parametrize("bad", ["key with space", "key\r\nX-Injected: 1", "kéy", "key\x7f"])
def test_api_key_that_cannot_go_in_a_header_is_rejected_without_echoing_it(
    bad: str, config_file: Path
) -> None:
    with pytest.raises(ConfigError) as caught:
        load_settings({"NHENTAI_API_KEY": bad}, config_file)
    assert "NHENTAI_API_KEY" in str(caught.value)
    assert bad.strip() not in str(caught.value)


def test_api_key_never_shows_in_repr_str_or_logs(
    config_file: Path, caplog: pytest.LogCaptureFixture
) -> None:
    write(config_file, f'NHENTAI_API_KEY = "{API_KEY}"\n', mode=0o644)
    caplog.set_level(logging.DEBUG)
    settings = load_settings({}, config_file)
    assert settings.nhentai_api_key is not None
    assert settings.nhentai_api_key.get_secret_value() == API_KEY
    for shown in (repr(settings), str(settings), caplog.text, repr(settings.nhentai_api_key)):
        assert API_KEY not in shown
    assert "nhentai_api_key=***" in repr(settings)


def test_secret_str_equality_compares_values_not_identity() -> None:
    assert SecretStr("a") == SecretStr("a")
    assert SecretStr("a") != SecretStr("b")
    assert SecretStr("a") != "a"


@pytest.mark.skipif(os.name != "posix", reason="file modes are POSIX only")
@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o660])
def test_readable_config_holding_a_key_warns_only_when_others_can_read_it(
    config_file: Path, caplog: pytest.LogCaptureFixture, mode: int
) -> None:
    caplog.set_level(logging.WARNING, logger="app.core.config")
    write(config_file, f'NHENTAI_API_KEY = "{API_KEY}"\n', mode=mode)
    load_settings({}, config_file)
    assert "chmod 600" in caplog.text
    assert API_KEY not in caplog.text
    caplog.clear()
    write(config_file, f'NHENTAI_API_KEY = "{API_KEY}"\n', mode=0o600)
    load_settings({}, config_file)
    write(config_file, "DEBUG = true\n", mode=0o644)
    load_settings({}, config_file)
    assert "chmod 600" not in caplog.text


def test_invalid_toml_fails_naming_the_file_without_its_contents(config_file: Path) -> None:
    write(config_file, f'NHENTAI_API_KEY = "{API_KEY}"\nDEBUG = \n')
    with pytest.raises(ConfigError) as caught:
        load_settings({}, config_file)
    assert str(config_file) in str(caught.value)
    assert "not valid TOML" in str(caught.value)
    assert API_KEY not in str(caught.value)


NOT_ROOT = pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0, reason="root reads files whatever their mode"
)


def assert_hides_its_source(error: BaseException) -> None:
    assert error.__cause__ is None
    assert error.__suppress_context__ is True


def test_a_non_utf8_config_file_fails_without_quoting_its_bytes(config_file: Path) -> None:
    config_file.write_bytes(b'LIBRARY_PATH = "./h\xe9ntai/"\n')
    with pytest.raises(ConfigError) as caught:
        load_settings({}, config_file)
    message = str(caught.value)
    assert message == f"{config_file} is not UTF-8 text; save it as UTF-8"
    assert "\xe9" not in message and "ntai" not in message
    assert_hides_its_source(caught.value)
    config_file.write_bytes('LIBRARY_PATH = "./h\xe9ntai/"\n'.encode())
    assert load_settings({}, config_file).library_path.name == "h\xe9ntai"


def test_a_directory_at_the_config_path_is_an_error_not_defaults(config_file: Path) -> None:
    config_file.mkdir()
    with pytest.raises(ConfigError, match="could not be read") as caught:
        load_settings({}, config_file)
    assert str(caught.value).startswith(str(config_file))
    assert_hides_its_source(caught.value)


def test_a_missing_config_file_gives_the_defaults(config_file: Path) -> None:
    settings = load_settings({}, config_file)
    assert settings.download_workers == 5 and settings.sleep_interval == 50000
    write(config_file, "DOWNLOAD_WORKERS = 2\n")
    assert load_settings({}, config_file).download_workers == 2


@NOT_ROOT
def test_an_unreadable_config_file_fails_with_permission_denied(config_file: Path) -> None:
    write(config_file, "DEBUG = true\n", mode=0)
    try:
        with pytest.raises(ConfigError) as caught:
            load_settings({}, config_file)
    finally:
        config_file.chmod(0o600)
    assert str(caught.value) == f"{config_file} could not be read: Permission denied"
    assert_hides_its_source(caught.value)
    assert load_settings({}, config_file).debug is True


@NOT_ROOT
def test_a_config_file_in_an_unreadable_folder_fails_with_permission_denied(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "locked"
    folder.mkdir()
    config_file = write(folder / "config.toml", "DEBUG = true\n")
    folder.chmod(0)
    try:
        with pytest.raises(ConfigError) as caught:
            load_settings({}, config_file)
    finally:
        folder.chmod(0o700)
    assert str(caught.value) == f"{config_file} could not be read: Permission denied"
    assert load_settings({}, config_file).debug is True


def test_a_path_in_a_symlink_loop_names_the_key_not_the_path(
    tmp_path: Path, config_file: Path
) -> None:
    (tmp_path / "loop-a").symlink_to(tmp_path / "loop-b")
    (tmp_path / "loop-b").symlink_to(tmp_path / "loop-a")
    looped = str(tmp_path / "loop-a" / "library")
    with pytest.raises(ConfigError) as caught:
        load_settings({"LIBRARY_PATH": looped}, config_file)
    assert str(caught.value) == "LIBRARY_PATH could not be resolved: RuntimeError"
    assert "loop-a" not in str(caught.value)
    assert_hides_its_source(caught.value)
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    resolved = load_settings({"LIBRARY_PATH": str(tmp_path / "link")}, config_file)
    assert resolved.library_path == tmp_path / "real"


def test_an_unknown_home_user_names_the_key_not_the_user(config_file: Path) -> None:
    with pytest.raises(ConfigError) as caught:
        load_settings({"DATABASE_PATH": "~nosuchuser-zq81/db.sqlite"}, config_file)
    assert str(caught.value) == "DATABASE_PATH could not be resolved: RuntimeError"
    assert "nosuchuser" not in str(caught.value)
    assert_hides_its_source(caught.value)


@pytest.mark.parametrize("toml_value", ["0", "17", "-1", "true", "false", "4.0", '"5"'])
def test_download_workers_outside_1_to_16_is_rejected_with_the_range(
    toml_value: str, config_file: Path
) -> None:
    write(config_file, f"DOWNLOAD_WORKERS = {toml_value}\n")
    with pytest.raises(ConfigError, match="^DOWNLOAD_WORKERS must be a whole number from 1 to 16$"):
        load_settings({}, config_file)


@pytest.mark.parametrize("value", ["1", "16"])
def test_download_workers_from_1_to_16_is_accepted_from_env_and_file(
    value: str, config_file: Path
) -> None:
    assert load_settings({"DOWNLOAD_WORKERS": value}, config_file).download_workers == int(value)
    write(config_file, f"DOWNLOAD_WORKERS = {value}\n")
    assert load_settings({}, config_file).download_workers == int(value)
    with pytest.raises(ConfigError, match="from 1 to 16"):
        load_settings({"DOWNLOAD_WORKERS": "0"}, config_file)


@pytest.mark.parametrize("toml_value", ["-1", "true", "1.5", '"3"'])
def test_counts_below_0_or_not_whole_numbers_are_rejected_with_the_exact_message(
    toml_value: str, config_file: Path
) -> None:
    write(config_file, f"LIBRARY_SPLIT = {toml_value}\n")
    with pytest.raises(ConfigError, match="^LIBRARY_SPLIT must be a whole number of 0 or more$"):
        load_settings({}, config_file)


@pytest.mark.parametrize("value", [0, 9223372036854775807])
def test_counts_from_0_up_to_the_largest_toml_integer_are_accepted(
    value: int, config_file: Path
) -> None:
    write(config_file, f"LIBRARY_SPLIT = {value}\n")
    assert load_settings({}, config_file).library_split == value


@pytest.mark.parametrize("key", SETTING_KEYS)
def test_null_is_refused_for_every_setting(key: str) -> None:
    with pytest.raises(ConfigError, match=f"^{key} cannot be empty \\(null\\)$"):
        parse_setting(key, None)


def test_an_unknown_setting_is_refused_before_its_value_is_looked_at() -> None:
    with pytest.raises(ConfigError, match="^NOPE is not a setting$"):
        parse_setting("NOPE", None)
    assert parse_setting("DOWNLOAD_WORKERS", 3) == 3


LONGEST_NAME = ".".join(["a" * 63] * 3 + ["a" * 61])  # 253 characters, every label valid


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("archive.example, Other.Example", ("archive.example", "other.example")),
        (["ARCHIVE.example", " *.Example.com "], ("archive.example", "*.example.com")),
        ("xn--bcher-kva.example", ("xn--bcher-kva.example",)),
        ("192.168.1.5", ("192.168.1.5",)),
        ("fd00::5", ("[fd00::5]",)),
        ("[FD00:0::5]", ("[fd00::5]",)),
        ("[0:0::1]", ("[::1]",)),
        ("::1", ("[::1]",)),
        ("a" * 63 + ".example", ("a" * 63 + ".example",)),
        (LONGEST_NAME, (LONGEST_NAME,)),
        ("localhost", ("localhost",)),
        ("Boxspring_App", ("boxspring_app",)),
        ("_x.example, x_.example", ("_x.example", "x_.example")),
        ("", ()),
        ("   ", ()),
        ([], ()),
    ],
)
def test_allowed_hosts_are_lowercased_and_ipv6_is_bracketed_and_compressed(
    value: object, expected: tuple[str, ...]
) -> None:
    assert parse_setting("ALLOWED_HOSTS", value) == expected


def test_allowed_hosts_come_as_a_toml_list_from_the_file_or_the_environment(
    config_file: Path,
) -> None:
    write(config_file, 'ALLOWED_HOSTS = ["Archive.Example", "*.lan.example", "10.0.0.5"]\n')
    from_file = load_settings({}, config_file).allowed_hosts
    assert from_file == ("archive.example", "*.lan.example", "10.0.0.5")
    env = {"ALLOWED_HOSTS": '["Archive.Example", "fd00::5"]'}
    assert load_settings(env, config_file).allowed_hosts == ("archive.example", "[fd00::5]")
    comma = load_settings({"ALLOWED_HOSTS": "a.example,b.example"}, config_file)
    assert comma.allowed_hosts == ("a.example", "b.example")
    assert load_settings({}, config_file.with_name("absent.toml")).allowed_hosts == ()


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("*", r"ALLOWED_HOSTS cannot be \*"),
        ("archive.example, *", r"ALLOWED_HOSTS cannot be \*"),
        ("*.*.example", r"ALLOWED_HOSTS entry '\*\.\*\.example' must be a host name"),
        ("*example.com", r"ALLOWED_HOSTS entry '\*example\.com' must be a host name"),
        ("a:80", "ALLOWED_HOSTS entry 'a:80' must be a host name"),
        ("archive.example:8000", r"must be a host name, \*\.domain or IP address, without a port"),
        ("[::1]:80", r"ALLOWED_HOSTS entry '\[::1\]:80' must be a host name"),
        ("bücher.example", "ALLOWED_HOSTS entry 'bücher.example' is not ASCII"),
        ("[10.0.0.1]", r"ALLOWED_HOSTS entry '\[10\.0\.0\.1\]' must be a host name"),
        ("fe80::1%eth0", "ALLOWED_HOSTS entry 'fe80::1%eth0' must be a host name"),
        ("[fe80::1%eth0]", r"ALLOWED_HOSTS entry '\[fe80::1%eth0\]' must be a host name"),
        ("1.2.3", "ALLOWED_HOSTS entry '1.2.3' must be a host name"),
        ("10.0.0.256", "ALLOWED_HOSTS entry '10.0.0.256' must be a host name"),
        ("-a.example", "ALLOWED_HOSTS entry '-a.example' must be a host name"),
        ("a-.example", "ALLOWED_HOSTS entry 'a-.example' must be a host name"),
        ("archive..example", "ALLOWED_HOSTS entry 'archive..example' must be a host name"),
        ("archive+x.example", r"ALLOWED_HOSTS entry 'archive\+x\.example' must be a host name"),
        ("a" * 64 + ".example", "ALLOWED_HOSTS entry 'a{64}.example' must be a host name"),
        (LONGEST_NAME + "a", "ALLOWED_HOSTS entry 'a{63}.* must be a host name"),
        ("a.example,,b.example", "ALLOWED_HOSTS has an empty entry"),
        ("a.example,", "ALLOWED_HOSTS has an empty entry"),
        (["a.example", " "], "ALLOWED_HOSTS has an empty entry"),
        (5, "ALLOWED_HOSTS must be a comma-separated string or a list of strings"),
        (["a.example", 5], "ALLOWED_HOSTS must be a comma-separated string or a list of strings"),
    ],
)
def test_allowed_hosts_refuse_wildcards_ports_scopes_and_bad_names_naming_the_key(
    value: object, message: str
) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_setting("ALLOWED_HOSTS", value)


def test_allowed_hosts_refusals_stop_the_load_from_the_environment_and_the_file(
    config_file: Path,
) -> None:
    with pytest.raises(ConfigError, match="ALLOWED_HOSTS cannot be"):
        load_settings({"ALLOWED_HOSTS": "*"}, config_file)
    write(config_file, 'ALLOWED_HOSTS = ["archive.example:8000"]\n')
    with pytest.raises(ConfigError, match="ALLOWED_HOSTS entry 'archive.example:8000'"):
        load_settings({}, config_file)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("10.0.0.2", ("10.0.0.2/32",)),
        ("fd00::2", ("fd00::2/128",)),
        ("10.0.0.0/24, fd00::/64", ("10.0.0.0/24", "fd00::/64")),
        (["10.0.0.2/32", "0.0.0.0/1"], ("10.0.0.2/32", "0.0.0.0/1")),
        ("", ()),
    ],
)
def test_trusted_proxies_are_networks_with_an_address_as_a_single_host(
    value: object, expected: tuple[str, ...]
) -> None:
    assert parse_setting("TRUSTED_PROXIES", value) == expected


def test_trusted_proxies_come_from_the_environment_or_the_file(config_file: Path) -> None:
    write(config_file, 'TRUSTED_PROXIES = ["10.0.0.2", "fd00::/64"]\n')
    assert load_settings({}, config_file).trusted_proxies == ("10.0.0.2/32", "fd00::/64")
    env = {"TRUSTED_PROXIES": "10.0.1.0/24"}
    assert load_settings(env, config_file).trusted_proxies == ("10.0.1.0/24",)
    assert load_settings({}, config_file.with_name("absent.toml")).trusted_proxies == ()


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("*", r"TRUSTED_PROXIES entry '\*' must be an IP address or a network"),
        ("proxy.example", "TRUSTED_PROXIES entry 'proxy.example' must be an IP address"),
        ("10.0.0.1/24", "TRUSTED_PROXIES entry '10.0.0.1/24' .* with no host bits set"),
        ("fe80::1%eth0", "TRUSTED_PROXIES entry 'fe80::1%eth0' must be an IP address"),
        ("0.0.0.0/0", "TRUSTED_PROXIES entry '0.0.0.0/0' would trust every address"),
        ("10.0.0.2, ::/0", "TRUSTED_PROXIES entry '::/0' would trust every address"),
        ("10.0.0.2,", "TRUSTED_PROXIES has an empty entry"),
        ([10], "TRUSTED_PROXIES must be a comma-separated string or a list of strings"),
    ],
)
def test_trusted_proxies_refuse_names_everything_host_bits_and_scopes_naming_the_key(
    value: object, message: str
) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_setting("TRUSTED_PROXIES", value)


@pytest.mark.parametrize(
    ("host", "loopback"),
    [
        ("127.0.0.1", True),
        ("127.0.0.2", True),
        ("::1", True),
        ("localhost", True),
        ("LocalHost", True),
        ("0.0.0.0", False),
        ("::", False),
        ("192.168.1.5", False),
        ("archive.example", False),
        ("localhost.example", False),
    ],
)
def test_only_loopback_addresses_and_localhost_count_as_this_computer(
    host: str, loopback: bool
) -> None:
    assert is_loopback(host) is loopback


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"ALLOWED_HOSTS": "archive.example"}, [*LOOPBACK_NAMES, "archive.example"]),
        (
            {"ALLOWED_HOSTS": "archive.example", "HOST": "0.0.0.0", "TRUSTED_PROXIES": "10.0.0.2"},
            [*LOOPBACK_NAMES, "archive.example"],
        ),
        ({}, list(LOOPBACK_NAMES)),
        ({"HOST": "::1"}, list(LOOPBACK_NAMES)),
        ({"TRUSTED_PROXIES": "127.0.0.1"}, list(LOOPBACK_NAMES)),
        ({"HOST": "0.0.0.0", "TRUSTED_PROXIES": "10.0.0.2"}, list(LOOPBACK_NAMES)),
        ({"HOST": "0.0.0.0"}, ["*"]),
        ({"HOST": "192.168.1.5"}, ["*"]),
    ],
)
def test_the_server_answers_to_loopback_plus_allowed_hosts_or_any_name_only_beyond_it_unproxied(
    env: dict[str, str], expected: list[str], tmp_path: Path
) -> None:
    assert allowed_hosts(load_settings(env, tmp_path / "absent.toml")) == expected


ODD_ZONE_FILES = (
    "localtime",
    "posixrules",
    "Factory",
    "../x",
    "A" * 65,
    "B" * 64,
    "EST5EDT,M3.2.0,M11.1.0",
)


@pytest.fixture
def zone_files(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A zone database that also holds files only one rule each refuses, so each refusal
    below proves the rule it was written for."""
    real = zoneinfo.available_timezones()
    monkeypatch.setattr(zoneinfo, "available_timezones", lambda: real | set(ODD_ZONE_FILES))
    config._zone_names.cache_clear()
    yield
    config._zone_names.cache_clear()


@pytest.mark.parametrize(
    ("env", "zone"),
    [
        ({}, ""),
        ({"TIMEZONE": "Europe/London"}, "Europe/London"),
        ({"TZ": "America/New_York"}, "America/New_York"),
        ({"TZ": "Europe/London", "TIMEZONE": "Europe/London"}, "Europe/London"),
        ({"TZ": "America/New_York", "TIMEZONE": "Europe/London"}, "Europe/London"),
        ({"TZ": ":America/New_York"}, "America/New_York"),
    ],
)
def test_timezone_comes_from_timezone_then_tz_then_nothing(
    tmp_path: Path, env: dict[str, str], zone: str
) -> None:
    assert load_settings(env, tmp_path / "absent.toml").timezone == zone


@pytest.mark.parametrize("variable", ["TZ", "TIMEZONE"])
@pytest.mark.parametrize(
    "name",
    [
        "america/new_york",
        "America",
        "localtime",
        "posixrules",
        "Factory",
        "../x",
        "A" * 65,
        "EST5EDT,M3.2.0,M11.1.0",
    ],
)
def test_a_name_that_is_no_zone_is_refused_naming_the_variable(
    tmp_path: Path, zone_files: None, variable: str, name: str
) -> None:
    with pytest.raises(ConfigError, match=f"^{variable} must be a time zone name"):
        load_settings({variable: name}, tmp_path / "absent.toml")


@pytest.mark.parametrize("variable", ["TZ", "TIMEZONE"])
@pytest.mark.parametrize("name", ["America/New_York", "UTC", "B" * 64])
def test_a_zone_the_database_spells_that_way_is_taken(
    tmp_path: Path, zone_files: None, variable: str, name: str
) -> None:
    assert load_settings({variable: name}, tmp_path / "absent.toml").timezone == name


def test_only_tz_has_its_leading_colon_stripped(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="^TIMEZONE "):
        load_settings({"TIMEZONE": ":America/New_York"}, tmp_path / "absent.toml")


@pytest.mark.parametrize(
    ("key", "taken", "refused"),
    [
        ("SERVER_LOG_MB", ("1", "100"), ("0", "101")),
        ("SERVER_LOG_FILES", ("1", "20"), ("0", "21")),
        ("SECURITY_LOG_DAYS", ("0", "7", "3650"), ("6", "3651", "-1")),
        ("LOG_MAX_MB", ("0", "1024"), ("-1",)),
    ],
)
def test_log_limits_are_taken_inside_their_range_and_refused_outside(
    tmp_path: Path, key: str, taken: tuple[str, ...], refused: tuple[str, ...]
) -> None:
    for value in taken:
        settings = load_settings({key: value}, tmp_path / "absent.toml")
        assert getattr(settings, key.lower()) == int(value)
    for value in refused:
        with pytest.raises(ConfigError, match=f"^{key} must be"):
            load_settings({key: value}, tmp_path / "absent.toml")
