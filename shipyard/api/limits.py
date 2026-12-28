"""Cap request bodies before anything reads them.

A chunked request has no Content-Length, so checking the header isn't enough: the webhook (before its
signature check) and the sign-in route (before any credential) would buffer a body of any size. This
ASGI middleware counts the bytes as they arrive and answers 413 at the limit.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable

Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]


class BodyLimit:
    def __init__(self, app: Any, *, max_bytes: int, prefixes: dict[str, int] | None = None):
        self.app = app
        self.max_bytes = max_bytes
        self.prefixes = prefixes or {}  # path prefix -> a smaller limit

    async def __call__(self, scope: dict[str, Any], receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = next((n for p, n in self.prefixes.items() if scope["path"].startswith(p)), self.max_bytes)
        length = dict(scope["headers"]).get(b"content-length")
        if length is not None and (not length.isdigit() or int(length) > limit):
            await _too_large(send)
            return
        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return  # the client went away
            chunks.append(message.get("body", b""))
            size += len(chunks[-1])
            if size > limit:
                await _too_large(send)
                return
            if not message.get("more_body"):
                break
        replay: list[dict[str, Any]] = [{"type": "http.request", "body": b"".join(chunks), "more_body": False}]

        async def replayed() -> dict[str, Any]:
            return replay.pop() if replay else await receive()

        await self.app(scope, replayed, send)


async def _too_large(send: Send) -> None:
    body = b'{"detail":"payload too large"}'
    await send({"type": "http.response.start", "status": 413,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})
