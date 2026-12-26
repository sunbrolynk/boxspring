"""What a route may ask FastAPI for."""

# Standard library
from typing import Annotated

# Third party
from fastapi import Depends, Request

# Internal
from app.services.runtime import Runtime


def _runtime(request: Request) -> Runtime:
    runtime: Runtime = request.app.state.runtime
    return runtime


RuntimeDep = Annotated[Runtime, Depends(_runtime)]
