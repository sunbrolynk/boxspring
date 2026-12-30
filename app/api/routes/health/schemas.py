"""The two health answers, documented only: the route builds each JSON answer itself."""

# Standard library
from typing import Literal

# Internal
from app.api.schemas import Answer


class Healthy(Answer):
    status: Literal["ok"]
    version: str


class Unhealthy(Answer):
    status: Literal["unavailable"]
