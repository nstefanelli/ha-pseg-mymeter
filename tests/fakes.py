"""Minimal fake aiohttp session/response for offline auth-flow tests."""

from __future__ import annotations

from typing import Any, Callable


class FakeResponse:
    """Stands in for aiohttp.ClientResponse.

    Usable both as `async with session.get(...) as resp` and as
    `resp = await session.post(...)`, matching the two aiohttp call
    styles used in pymymeter.
    """

    def __init__(
        self,
        url: str = "",
        json_data: Any = None,
        text: str = "",
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.url = url
        self._json = json_data
        self._text = text
        self.status = status
        self.headers = headers or {}

    async def json(self, content_type: str | None = "application/json") -> Any:
        return self._json

    async def text(self) -> str:
        return self._text

    async def read(self) -> bytes:
        return self._text.encode()

    async def __aenter__(self) -> "FakeResponse":
        return self

    async def __aexit__(self, *exc_info: Any) -> bool:
        return False

    def __await__(self):
        async def _self() -> "FakeResponse":
            return self

        return _self().__await__()


class FakeCookieJar:
    """Records save/load calls; `loadable` controls whether load succeeds."""

    def __init__(self, loadable: bool = True) -> None:
        self.loadable = loadable
        self.saved_paths: list[str] = []
        self.loaded_paths: list[str] = []

    def save(self, file_path) -> None:
        self.saved_paths.append(str(file_path))

    def load(self, file_path) -> None:
        if not self.loadable:
            raise FileNotFoundError(file_path)
        self.loaded_paths.append(str(file_path))


class FakeSession:
    """Routes requests by (method, url substring) to canned responses.

    A route value may be a FakeResponse or a callable(url, **kwargs) ->
    FakeResponse for assertions on the request payload. Routes are
    matched in registration order; every request is recorded in
    `calls` as (method, url, kwargs).
    """

    def __init__(self, cookie_jar: FakeCookieJar | None = None) -> None:
        self.routes: list[tuple[str, str, Any]] = []
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.cookie_jar = cookie_jar if cookie_jar is not None else FakeCookieJar()
        # Counted so a test can prove the config flow does not leak a
        # session per login attempt.
        self.detach_calls = 0

    def detach(self) -> None:
        self.detach_calls += 1

    def route(
        self,
        method: str,
        url_part: str,
        response: FakeResponse | Callable[..., FakeResponse],
    ) -> None:
        self.routes.append((method.upper(), url_part, response))

    def _dispatch(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append((method, url, kwargs))
        matches = [
            (len(url_part), response)
            for route_method, url_part, response in self.routes
            if route_method == method and url_part in url
        ]
        if matches:
            # Most specific (longest) matcher wins, e.g. a factor verify
            # URL containing /api/v1/authn must not hit the authn route.
            response = max(matches, key=lambda m: m[0])[1]
            if callable(response):
                return response(url, **kwargs)
            return response
        raise AssertionError(f"Unexpected request: {method} {url}")

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        return self._dispatch("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        return self._dispatch("POST", url, **kwargs)

    def requests_to(self, url_part: str) -> list[tuple[str, str, dict[str, Any]]]:
        return [call for call in self.calls if url_part in call[1]]
