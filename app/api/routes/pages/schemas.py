"""The catch-all page path: any path but /api and below, so an unknown API path keeps the API's
JSON 404 instead of becoming a page.
"""

# Third party
from starlette.convertors import Convertor, register_url_convertor


class _Page(Convertor[str]):
    regex = r"(?!api(?:/|$)).*"

    def convert(self, value: str) -> str:
        return value

    def to_string(self, value: str) -> str:
        return value


register_url_convertor("page", _Page())
PAGE_PATH = "/{path:page}"
