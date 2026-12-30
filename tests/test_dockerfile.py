"""The Dockerfile's health check asks for a served route, its volumes start writable, and the
built web interface lands where the app serves it from."""

# Standard library
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

# Third party
from fastapi.routing import iter_route_contexts

# Internal
from app.main import WEB_ROOT
from tests.conftest import FakeClock
from tests.dockerfile import DOCKERFILE, instructions, text, volumes
from tests.support import serve


def healthcheck_code(dockerfile: str) -> str:
    lines = [line for line in instructions(dockerfile) if line.startswith("HEALTHCHECK ")]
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
    dockerfile = text()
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
    code = healthcheck_code(text())
    assert urlsplit(healthcheck_url(code)).hostname == "127.0.0.1"
    assert "build_opener(urllib.request.ProxyHandler({})).open(" in code
    assert "urlopen(" not in code


def test_every_volume_is_made_before_it_and_owned_by_puid_and_pgid() -> None:
    lines = instructions(text())
    [volume_at] = [i for i, line in enumerate(lines) if line.startswith("VOLUME ")]
    made = 'install -d -o "$PUID" -g "$PGID" '
    owned = [
        line.split(made, 1)[1].split("&&")[0].split() for line in lines[:volume_at] if made in line
    ]
    assert volumes()
    assert any(set(volumes()) <= set(paths) for paths in owned), owned
    # The default owner the changelog promises.
    assert any(
        line.startswith("ENV ") and {"PUID=1000", "PGID=1000"} <= set(line.split())
        for line in lines
    )


def test_the_final_image_holds_only_the_built_web_interface_where_the_app_looks_for_it() -> None:
    lines = instructions(text())
    stages = [i for i, line in enumerate(lines) if line.startswith("FROM ")]
    [web] = [lines[i] for i in stages if lines[i].endswith(" AS web")]
    assert web.startswith("FROM node:")
    final = lines[stages[-1] :]
    assert not final[0].startswith("FROM node:")
    # The app folder and the web folder share a parent in the image as in the checkout.
    assert "COPY app/ app/" in final
    copied = [line.split()[1:] for line in final if "--from=web" in line]
    assert copied == [["--from=web", "/web/dist", "frontend/dist"]]
    assert Path(copied[0][2]) == WEB_ROOT.relative_to(DOCKERFILE.parent)
