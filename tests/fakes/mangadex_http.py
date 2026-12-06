"""``httpx.MockTransport`` wrapper that answers MangaDex requests from registered routes."""
from __future__ import annotations

from collections import deque
from typing import Any, Callable, Mapping, Union

import httpx

RouteResponse = Union[
    httpx.Response,
    dict,
    list,
    Callable[[httpx.Request], Any],
    BaseException,
    type,
]


def mangadex_entity(data: dict) -> dict:
    return {"result": "ok", "response": "entity", "data": data}


def mangadex_collection(data: list, total: int | None = None, offset: int = 0, limit: int = 10) -> dict:
    return {
        "result": "ok",
        "response": "collection",
        "data": data,
        "limit": limit,
        "offset": offset,
        "total": len(data) if total is None else total,
    }


def mangadex_error(status: int, detail: str = "", headers: Mapping[str, str] | None = None) -> httpx.Response:
    body = {"result": "error", "errors": [{"status": status, "title": detail, "detail": detail}]}
    return httpx.Response(status, json=body, headers=headers)


class MangaDexMock:
    """Routes are keyed by (method, URL path); query strings are left for tests to assert on."""

    def __init__(self, routes: Mapping[tuple[str, str], Any] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.unmatched: list[httpx.Request] = []
        self._routes: dict[tuple[str, str], deque] = {}
        for (method, path), responses in (routes or {}).items():
            # A tuple is a response sequence; a list is a JSON array body.
            if isinstance(responses, tuple):
                self.add(method, path, *responses)
            else:
                self.add(method, path, responses)
        self.transport = httpx.MockTransport(self._handle)

    def add(self, method: str, path: str, *responses: RouteResponse) -> None:
        """Serve ``responses`` one per request in order; the last one repeats."""
        if not responses:
            raise ValueError("a route needs at least one response")
        self._routes.setdefault((method.upper(), path), deque()).extend(responses)

    def client(self, **kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self.transport, **kwargs)

    def requests_to(self, path: str) -> list[httpx.Request]:
        return [request for request in self.requests if request.url.path == path]

    def _handle(self, request: httpx.Request) -> Any:
        self.requests.append(request)
        queue = self._routes.get((request.method, request.url.path))
        if not queue:
            self.unmatched.append(request)
            return mangadex_error(404, f"no mock route for {request.method} {request.url.path}")
        item = queue[0] if len(queue) == 1 else queue.popleft()
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, type) and issubclass(item, httpx.RequestError):
            raise item("mocked transport failure", request=request)
        if isinstance(item, httpx.Response):
            # A Response is consumed by the client, so a repeating route needs a fresh copy each time.
            return httpx.Response(item.status_code, headers=item.headers, content=item.content)
        if isinstance(item, (dict, list)):
            return httpx.Response(200, json=item)
        if callable(item):
            return item(request)
        raise TypeError(f"unsupported mock response {item!r}")

