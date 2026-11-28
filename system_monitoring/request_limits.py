"""Streaming request-body limits enforced before endpoint parsing."""

import json

from starlette.exceptions import HTTPException
from starlette.types import Message, Receive, Scope, Send

BODY_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


class RequestBodyTooLarge(HTTPException):
    def __init__(self) -> None:
        super().__init__(413, "Request body is too large")


class RequestBodyLimitMiddleware:
    def __init__(self, app, login_limit: int, request_limit: int) -> None:
        self.app = app
        self.login_limit = login_limit
        self.request_limit = request_limit

    def limit_for(self, scope: Scope) -> int | None:
        if scope["method"] not in BODY_METHODS:
            return None
        if scope["path"] == "/api/auth/login":
            return self.login_limit
        return self.request_limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or (limit := self.limit_for(scope)) is None:
            await self.app(scope, receive, send)
            return

        content_length = next(
            (value for name, value in scope["headers"] if name == b"content-length"), None
        )
        if content_length is not None:
            try:
                if int(content_length) > limit:
                    await self.reject(scope, receive, send)
                    return
            except ValueError:
                pass

        received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise RequestBodyTooLarge
            return message

        async def tracked_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except RequestBodyTooLarge:
            if response_started:
                raise
            await self.reject(scope, receive, send)

    @staticmethod
    async def reject(scope: Scope, receive: Receive, send: Send) -> None:
        request_id = scope.get("state", {}).get("request_id", "unavailable")
        payload = json.dumps(
            {
                "error": {
                    "code": "request_too_large",
                    "message": "Request body is too large",
                    "details": [],
                },
                "request_id": request_id,
            },
            separators=(",", ":"),
        ).encode()
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode()),
        ]
        await send({"type": "http.response.start", "status": 413, "headers": headers})
        await send({"type": "http.response.body", "body": payload})
