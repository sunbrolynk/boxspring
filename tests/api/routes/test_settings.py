# Standard library
import logging
from pathlib import Path

# Third party
import pytest

# Internal
from app.services.nhentai.client import KeyState
from app.services.settings import STORED_KEYS
from tests.conftest import FakeClock, json_response
from tests.support import Server, restored_logging, serve

SENTINEL = "sentinel-key-6f1d2c9a"


def test_get_shows_every_stored_setting_and_only_whether_a_key_is_set(server: Server) -> None:
    body = server.http.get("/api/settings").json()
    values = body["values"]
    assert values["DOWNLOAD_WORKERS"] == 5
    assert values["LIBRARY_PATH"] == str(server.root / "library")
    assert values["nhentai_api_key_set"] is False
    assert "NHENTAI_API_KEY" not in values and "DATABASE_PATH" not in values
    assert body["sources"]["DOWNLOAD_WORKERS"] == "stored"


def test_patch_stores_every_change_or_none(server: Server) -> None:
    refused = server.http.patch("/api/settings", json={"DOWNLOAD_WORKERS": 2, "LIBRARY_SPLIT": -1})
    assert refused.status_code == 422
    assert refused.json() == {"detail": "LIBRARY_SPLIT must be a whole number of 0 or more"}
    assert server.http.get("/api/settings").json()["values"]["DOWNLOAD_WORKERS"] == 5
    stored = "SELECT value FROM app_setting WHERE key = 'DOWNLOAD_WORKERS'"
    assert server.sql(stored) == [("5",)]
    accepted = server.http.patch("/api/settings", json={"DOWNLOAD_WORKERS": 2, "LIBRARY_SPLIT": 1})
    assert accepted.status_code == 200
    assert accepted.json()["values"]["DOWNLOAD_WORKERS"] == 2
    assert server.sql(stored) == [("2",)]


@pytest.mark.parametrize(
    "key", ["DATABASE_PATH", "NHENTAI_API_KEY", "LOG_PATH", "HOST", "PORT", "DEBUG", "UNKNOWN"]
)
def test_patch_refuses_bootstrap_keys_the_api_key_and_unknown_names(
    server: Server, key: str
) -> None:
    response = server.http.patch("/api/settings", json={key: "x"})
    assert response.status_code == 422
    assert response.json() == {"detail": f"{key} cannot be changed here"}


# Values the parsers accept, so only the bootstrap rule can refuse them.
@pytest.mark.parametrize(
    ("key", "value"),
    [("ALLOWED_HOSTS", "archive.example"), ("TRUSTED_PROXIES", "10.0.0.2")],
)
def test_patch_refuses_the_lan_keys_and_never_stores_them(
    server: Server, key: str, value: str
) -> None:
    response = server.http.patch("/api/settings", json={key: value, "LIBRARY_SPLIT": 7})
    assert response.status_code == 422
    assert response.json() == {"detail": f"{key} cannot be changed here"}
    assert server.sql("SELECT value FROM app_setting WHERE key = ?", key) == []
    current = server.runtime.settings.current
    assert (current.allowed_hosts, current.trusted_proxies, current.library_split) == ((), (), 0)
    assert key not in server.http.get("/api/settings").json()["values"]


def test_patch_of_a_key_set_in_the_environment_is_a_409_naming_it(
    tmp_path: Path, clock: FakeClock
) -> None:
    with restored_logging(), serve(tmp_path, clock, env={"DOWNLOAD_WORKERS": "9"}) as running:
        body = running.http.get("/api/settings").json()
        assert body["values"]["DOWNLOAD_WORKERS"] == 9
        assert body["sources"]["DOWNLOAD_WORKERS"] == "env"
        response = running.http.patch("/api/settings", json={"DOWNLOAD_WORKERS": 2})
        assert response.status_code == 409
        assert "DOWNLOAD_WORKERS is set in the environment" in response.json()["detail"]
        ok = running.http.patch("/api/settings", json={"LIBRARY_SPLIT": 10})
        assert ok.status_code == 200


@pytest.mark.parametrize(
    ("where", "message"),
    [
        ("/", "cannot be the root"),
        ("relative/library", "must be an absolute path"),
        ("{root}/db/library", "inside or around the database folder"),
        ("{root}", "inside or around the database folder"),
        ("{root}/log/library", "inside or around the log folder"),
        ("{root}/log/..", "inside or around the database folder"),
    ],
)
def test_a_library_path_at_a_root_relative_or_near_the_db_or_logs_is_refused(
    server: Server, where: str, message: str
) -> None:
    value = where.format(root=server.root)
    for key in ("LIBRARY_PATH", "DONTDOWNLOADME_FILEPATH"):
        response = server.http.patch("/api/settings", json={key: value})
        assert response.status_code == 422
        assert message in response.json()["detail"] and key in response.json()["detail"]
    assert server.runtime.settings.current.library_path == server.root / "library"


def test_a_library_path_beside_the_db_and_logs_is_accepted(server: Server) -> None:
    target = server.root / "other-library"
    response = server.http.patch("/api/settings", json={"LIBRARY_PATH": str(target)})
    assert response.status_code == 200
    assert response.json()["values"]["LIBRARY_PATH"] == str(target)


def key_state(server: Server) -> dict[str, object]:
    found: dict[str, object] = server.http.get("/api/settings/nhentai-api-key").json()
    return found


def test_put_key_rebuilds_the_client_and_checks_it_with_get_user(server: Server) -> None:
    assert key_state(server) == {
        "nhentai_api_key_set": False,
        "source": "stored",
        "key_state": "none",
    }
    response = server.http.put("/api/settings/nhentai-api-key", json={"key": SENTINEL})
    assert response.status_code == 200
    assert response.json() == {
        "nhentai_api_key_set": True,
        "source": "stored",
        "key_state": "valid",
    }
    assert len(server.built) == 2
    assert server.runtime.client is server.built[1]
    assert server.api.paths == ["user"]
    assert server.api.requests[0].headers["Authorization"] == f"Key {SENTINEL}"
    assert SENTINEL not in response.text


def test_a_key_nhentai_refuses_is_stored_but_shown_rejected(server: Server) -> None:
    server.api.user = lambda: json_response({"detail": "Invalid API key"}, 401)
    response = server.http.put("/api/settings/nhentai-api-key", json={"key": SENTINEL})
    assert response.json()["key_state"] == "rejected"
    assert server.runtime.pacer.key_state is KeyState.REJECTED


def test_a_key_check_that_cannot_get_a_slot_in_time_answers_unverified_at_once(
    server: Server,
) -> None:
    server.runtime.pacer.cool_down(120)
    response = server.http.put("/api/settings/nhentai-api-key", json={"key": SENTINEL})
    assert response.json()["key_state"] == "unverified"
    assert server.api.requests == [] and server.clock.sleeps == []


def test_delete_key_clears_it_and_the_state(server: Server) -> None:
    server.http.put("/api/settings/nhentai-api-key", json={"key": SENTINEL})
    response = server.http.delete("/api/settings/nhentai-api-key")
    assert response.json() == {
        "nhentai_api_key_set": False,
        "source": "stored",
        "key_state": "none",
    }
    assert server.runtime.client.check_key() is KeyState.NONE
    assert server.api.paths == ["user"]  # only the check of the key that was set


@pytest.mark.parametrize(
    "body",
    [{"key": f"{SENTINEL} with space"}, {"key": [SENTINEL]}, {"key": SENTINEL, "extra": 1}, {}],
)
def test_a_bad_key_body_is_a_422_and_changes_nothing(server: Server, body: object) -> None:
    response = server.http.put("/api/settings/nhentai-api-key", json=body)
    assert response.status_code == 422
    assert SENTINEL not in response.text
    assert key_state(server)["nhentai_api_key_set"] is False
    assert len(server.built) == 1


def test_an_env_key_shows_its_source_and_cannot_be_changed(
    tmp_path: Path, clock: FakeClock
) -> None:
    env = {"NHENTAI_API_KEY": SENTINEL}
    with restored_logging(), serve(tmp_path, clock, env=env) as running:
        assert key_state(running)["source"] == "env"
        assert key_state(running)["nhentai_api_key_set"] is True
        response = running.http.put("/api/settings/nhentai-api-key", json={"key": "other"})
        assert response.status_code == 409
        assert running.sql("SELECT count(*) FROM app_setting WHERE key = 'NHENTAI_API_KEY'") == [
            (0,)
        ]
    assert SENTINEL.encode() not in running.settings.database_path.read_bytes()


def test_the_key_never_reaches_a_settings_answer_or_the_log(
    server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    server.http.put("/api/settings/nhentai-api-key", json={"key": SENTINEL})
    answers = [
        server.http.get(path).text
        for path in ("/api/settings", "/api/settings/nhentai-api-key", "/api/system")
    ]
    assert all(SENTINEL not in text for text in answers)
    assert SENTINEL not in repr(server.runtime.settings.public())
    assert SENTINEL not in caplog.text


@pytest.mark.parametrize("key", STORED_KEYS)
def test_patch_null_is_refused_naming_the_key(server: Server, key: str) -> None:
    response = server.http.patch("/api/settings", json={key: None})
    assert response.status_code == 422
    assert key in response.json()["detail"]
    assert server.sql(f"SELECT value FROM app_setting WHERE key = '{key}'") != [("null",)]
