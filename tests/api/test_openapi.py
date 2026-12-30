# Standard library
import json
import re
from pathlib import Path
from typing import Any

# Third party
import pytest
from fastapi import routing

# Internal
from app.api import middleware
from app.cli import main as cli
from app.cli.openapi import document
from app.main import build_api
from tests.support import Server

COMMITTED = Path(__file__).parents[2] / "api" / "openapi.json"
REGENERATE = "python -m app.cli openapi --out api/openapi.json"
OPERATION_ID = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")
TEXT_ROUTES = {"read_run_log", "download_log"}
IMAGE_ROUTES = {"read_cover"}
IMAGE = {"schema": {"type": "string", "format": "binary"}}
METHODS = ("get", "put", "post", "delete", "patch")


def operations(schema: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        path[method] for path in schema["paths"].values() for method in METHODS if method in path
    ]


def test_the_committed_document_is_the_one_the_code_builds() -> None:
    committed = COMMITTED.read_text(encoding="utf-8")
    assert committed == document(), f"api/openapi.json is out of date; run {REGENERATE}"


def test_the_document_is_built_the_same_twice_and_its_keys_are_sorted() -> None:
    first = document()
    assert first == document()
    assert first == json.dumps(json.loads(first), indent=2, sort_keys=True) + "\n"


def test_the_served_document_is_the_one_built_offline(server: Server) -> None:
    served = server.http.get("/api/openapi.json")
    assert served.status_code == 200
    assert served.json() == build_api().openapi()


def test_every_operation_id_is_its_route_function_name_and_unique() -> None:
    schema = build_api().openapi()
    ids = [operation["operationId"] for operation in operations(schema)]
    assert len(ids) == len(set(ids))
    assert all(OPERATION_ID.match(operation_id) for operation_id in ids), ids
    documented = {
        route.name
        for route in routing.iter_route_contexts(build_api().routes)
        if getattr(route, "include_in_schema", False)
    }
    assert set(ids) == documented
    assert {"read_log", "read_run_log"} <= set(ids)


def test_every_answer_is_a_named_schema_text_or_empty() -> None:
    schema = build_api().openapi()
    for operation in operations(schema):
        name = operation["operationId"]
        [(status, answer)] = [
            (s, a) for s, a in operation["responses"].items() if s.startswith("2")
        ]
        if status == "204":
            assert "content" not in answer, name
        elif name in TEXT_ROUTES:
            assert answer["content"] == {"text/plain": {"schema": {"type": "string"}}}, name
        elif name in IMAGE_ROUTES:
            assert answer["content"] == {
                f"image/{kind}": IMAGE for kind in ("jpeg", "png", "gif", "webp")
            }, name
        else:
            ref = answer["content"]["application/json"]["schema"]["$ref"]
            assert ref.removeprefix("#/components/schemas/") in schema["components"]["schemas"]


def test_every_operation_documents_its_refusals_as_the_error_body() -> None:
    schema = build_api().openapi()
    error_body = {"$ref": "#/components/schemas/ErrorBody"}
    assert schema["components"]["schemas"]["ErrorBody"]["required"] == ["detail"]
    assert set(schema["components"]["schemas"]["ErrorBody"]["properties"]) == {"detail", "code"}
    for operation in operations(schema):
        responses = operation["responses"]
        assert responses["4XX"]["content"]["application/json"]["schema"] == error_body
        if "422" in responses:
            either = responses["422"]["content"]["application/json"]["schema"]["anyOf"]
            assert either == [{"$ref": "#/components/schemas/HTTPValidationError"}, error_body]


def test_a_route_with_no_input_documents_no_422() -> None:
    schema = build_api().openapi()
    assert "422" not in schema["paths"]["/api/system"]["get"]["responses"]
    assert "422" in schema["paths"]["/api/runs"]["get"]["responses"]


def test_the_validation_problem_lists_only_what_the_handler_sends() -> None:
    schema = build_api().openapi()
    shown = schema["components"]["schemas"]["ValidationError"]
    assert set(shown["properties"]) == {"loc", "msg", "type"}


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (middleware.CROSS_SITE, "CROSS_SITE"),
        (middleware.BODY_TOO_LARGE, "TOO_LARGE"),
        (middleware.NOT_SIGNED_IN, "UNAUTHENTICATED"),
        (middleware.BUSY, "DATABASE_BUSY"),
    ],
    ids=["cross site", "too large", "unauthenticated", "database busy"],
)
def test_each_json_refusal_of_the_middleware_is_an_error_body_with_its_code(
    body: bytes, code: str
) -> None:
    parsed = json.loads(body)
    assert set(parsed) == {"detail", "code"}
    assert isinstance(parsed["detail"], str) and parsed["code"] == code


def test_the_openapi_command_prints_the_document_without_settings_or_a_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the openapi command read settings or set up logging")

    monkeypatch.setattr(cli, "load_settings", refuse)
    monkeypatch.setattr(cli, "configure_logging", refuse)
    assert cli.main(["openapi"]) == 0
    assert capsys.readouterr().out == document()


def test_the_openapi_command_writes_the_file_with_newlines_only(tmp_path: Path) -> None:
    out = tmp_path / "openapi.json"
    assert cli.main(["openapi", "--out", str(out)]) == 0
    written = out.read_bytes()
    assert written == document().encode() and b"\r" not in written


def test_the_openapi_command_exits_2_when_it_cannot_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["openapi", "--out", str(tmp_path / "absent" / "openapi.json")]) == 2
    assert capsys.readouterr().err.startswith("openapi: cannot write ")
