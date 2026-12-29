"""The Dockerfile's health check asks the app for a route it serves, and its volumes start writable."""

# Standard library
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

# Third party
from fastapi.routing import iter_route_contexts

# Internal
from tests.conftest import FakeClock
from tests.support import serve

ROOT = Path(__file__).resolve().parents[1]


def healthcheck_code(dockerfile: str) -> str:
    joined = dockerfile.replace("\\\n", " ")
    lines = [line for line in joined.splitlines() if line.startswith("HEALTHCHECK ")]
    assert len(lines) == 1, lines
    command = json.loads(lines[0].split(" CMD ", 1)[1])
    assert command[:3] == ["python", "-I", "-c"]
    return command[3]


def healthcheck_url(code: str) -> str:
    found = re.findall(r"'(http://[^']*)'", code)
    assert len(found) == 1, found
    return found[0] % "8000"


def test_the_healthcheck_asks_a_get_route_of_the_app_and_a_wrong_path_is_told_apart(
    tmp_path: Path, clock: FakeClock
) -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    path = urlsplit(healthcheck_url(healthcheck_code(dockerfile))).path
    wrong = dockerfile.replace(f"{path}'", "/api/v1/health'")
    wrong_path = urlsplit(healthcheck_url(healthcheck_code(wrong))).path
    # No account and no credential, as the container's own check asks.
    with serve(tmp_path, clock, auth=False) as running:
        paths = {
            route.path
            for route in iter_route_contexts(running.app.routes)
            if "GET" in (route.methods or ())
        }
        status = running.http.get(path).status_code
    assert path in paths
    assert status == 200
    assert wrong_path == "/api/v1/health"
    assert wrong_path not in paths


def test_the_healthcheck_asks_loopback_past_any_proxy_setting() -> None:
    code = healthcheck_code((ROOT / "Dockerfile").read_text(encoding="utf-8"))
    assert urlsplit(healthcheck_url(code)).hostname == "127.0.0.1"
    assert "build_opener(urllib.request.ProxyHandler({})).open(" in code
    assert "urlopen(" not in code


def instructions(dockerfile: str) -> list[str]:
    joined = dockerfile.replace("\\\n", " ")
    return [line for line in joined.splitlines() if line and not line.startswith("#")]


def test_every_volume_is_made_before_it_and_owned_by_the_default_puid_and_pgid() -> None:
    lines = instructions((ROOT / "Dockerfile").read_text(encoding="utf-8"))
    [volume_at] = [i for i, line in enumerate(lines) if line.startswith("VOLUME ")]
    volumes = json.loads(lines[volume_at].removeprefix("VOLUME "))
    defaults = dict(re.findall(r"\b(PUID|PGID)=(\d+)", " ".join(lines)))
    owner = f"{defaults['PUID']}:{defaults['PGID']}"
    chowned = [
        line.split(f"chown {owner} ", 1)[1].split("&&")[0].split()
        for line in lines[:volume_at]
        if f"chown {owner} " in line
    ]
    assert volumes
    assert any(set(volumes) <= set(paths) for paths in chowned), (owner, chowned)
