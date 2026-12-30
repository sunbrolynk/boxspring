"""The stored settings; the nhentai API key can be set or cleared but never read back."""

# Standard library
from typing import Annotated, Any

# Third party
from fastapi import APIRouter, Body

# Internal
from app.api.deps import AdminCaller, ReadCaller, RuntimeDep
from app.api.routes.settings.schemas import ApiKeyBody, ApiKeyState, SettingsState
from app.services.runtime import Runtime

router = APIRouter(prefix="/settings")


def _settings(runtime: Runtime) -> dict[str, Any]:
    return {"values": runtime.settings.public(), "sources": runtime.settings.sources}


def _api_key(runtime: Runtime) -> dict[str, Any]:
    return {
        "nhentai_api_key_set": runtime.settings.current.nhentai_api_key is not None,
        "source": runtime.settings.sources["NHENTAI_API_KEY"],
        "key_state": runtime.pacer.key_state.value,
    }


@router.get("", response_model=SettingsState)
def read_settings(runtime: RuntimeDep, _caller: ReadCaller) -> dict[str, Any]:
    return _settings(runtime)


@router.patch("", response_model=SettingsState)
def change_settings(
    runtime: RuntimeDep, _caller: AdminCaller, changes: Annotated[dict[str, Any], Body()]
) -> dict[str, Any]:
    runtime.settings.update(changes)
    return _settings(runtime)


@router.get("/nhentai-api-key", response_model=ApiKeyState)
def read_api_key(runtime: RuntimeDep, _caller: ReadCaller) -> dict[str, Any]:
    return _api_key(runtime)


@router.put("/nhentai-api-key", response_model=ApiKeyState)
def set_api_key(runtime: RuntimeDep, _caller: AdminCaller, body: ApiKeyBody) -> dict[str, Any]:
    runtime.set_api_key(body.key)
    return _api_key(runtime)


@router.delete("/nhentai-api-key", response_model=ApiKeyState)
def clear_api_key(runtime: RuntimeDep, _caller: AdminCaller) -> dict[str, Any]:
    runtime.set_api_key(None)
    return _api_key(runtime)
