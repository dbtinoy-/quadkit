"""Compression Middleware."""

from __future__ import annotations

import gzip
import re

from starlette.types import ASGIApp, Message, Receive, Scope, Send

#: Content types that must never be buffered: the whole point of these
#: responses is that the client receives each piece as it is produced.
STREAMING_CONTENT_TYPES = ("text/event-stream", "multipart/x-mixed-replace")


_QVALUE = re.compile(r"(?:0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)\Z")


def _accepts_gzip(headers: list[tuple[bytes, bytes]]) -> bool:
    """Parse coding tokens conservatively; an explicit gzip overrides wildcard."""
    codings: dict[str, list[float]] = {}
    for name, value in headers:
        if name.lower() != b"accept-encoding":
            continue
        for part in value.decode("latin-1").split(","):
            fields = [field.strip() for field in part.split(";")]
            token = fields[0].lower()
            if token not in ("gzip", "*"):
                continue
            quality = 1.0
            if len(fields) > 1:
                if len(fields) != 2:
                    quality = 0.0
                else:
                    key, sep, raw = fields[1].partition("=")
                    raw = raw.strip()
                    if (
                        not sep
                        or key.strip().lower() != "q"
                        or not _QVALUE.fullmatch(raw)
                    ):
                        quality = 0.0
                    else:
                        quality = float(raw)
            codings.setdefault(token, []).append(quality)
    values = codings.get("gzip", codings.get("*", []))
    # Conflicting duplicate directives are rejected rather than selecting one.
    return bool(values) and min(values) > 0


def _vary_accept_encoding(
    headers: list[tuple[bytes, bytes]],
) -> list[tuple[bytes, bytes]]:
    values = [value for name, value in headers if name.lower() == b"vary"]
    tokens = {part.strip().lower() for value in values for part in value.split(b",")}
    if b"*" in tokens or b"accept-encoding" in tokens:
        return headers
    return [*headers, (b"vary", b"Accept-Encoding")]


class CompressionMiddleware:
    """Compress eligible single-chunk responses without buffering streams."""

    def __init__(
        self,
        app: ASGIApp,
        minimum_size: int = 1024,
        compress_types: tuple[str, ...] | None = None,
    ) -> None:
        self.app = app
        self.minimum_size = minimum_size
        self.compress_types = compress_types or (
            "text/",
            "application/json",
            "application/javascript",
            "application/xml",
            "application/xhtml+xml",
            "image/svg+xml",
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        accepts = _accepts_gzip(scope.get("headers", []))
        start: Message | None = None
        eligible = False
        started = False

        async def send_wrapper(message: Message) -> None:
            nonlocal start, eligible, started
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                lowered = [(key.lower(), value) for key, value in headers]
                content_type = next(
                    (
                        v.decode("latin-1").lower()
                        for k, v in lowered
                        if k == b"content-type"
                    ),
                    "",
                )
                cache_controls = b",".join(
                    v.lower() for k, v in lowered if k == b"cache-control"
                )
                no_transform = any(
                    part.strip().split(b"=", 1)[0] == b"no-transform"
                    for part in cache_controls.split(b",")
                )
                status = message["status"]
                eligible = (
                    200 <= status < 300
                    and status not in (204, 205, 206)
                    and not any(
                        k
                        in (
                            b"content-encoding",
                            b"content-range",
                            b"content-md5",
                            b"digest",
                            b"content-digest",
                            b"repr-digest",
                            b"trailer",
                        )
                        for k, _ in lowered
                    )
                    and not no_transform
                    and not message.get("trailers", False)
                    and any(
                        content_type.startswith(t.lower()) for t in self.compress_types
                    )
                    and not content_type.startswith(
                        (
                            *STREAMING_CONTENT_TYPES,
                            "application/x-ndjson",
                            "application/stream+json",
                        )
                    )
                )
                if eligible:
                    headers = _vary_accept_encoding(headers)
                start = {**message, "headers": headers}
                if not eligible or not accepts or scope.get("method") == "HEAD":
                    await send(start)
                    started = True
                return
            if (
                message["type"] == "http.response.body"
                and start is not None
                and not started
            ):
                body = message.get("body", b"")
                if (
                    not message.get("more_body", False)
                    and len(body) >= self.minimum_size
                ):
                    compressed = gzip.compress(body)
                    headers = [
                        (k, v)
                        for k, v in start["headers"]
                        if k.lower() not in (b"content-length", b"etag")
                    ]
                    headers.extend(
                        [
                            (b"content-encoding", b"gzip"),
                            (b"content-length", str(len(compressed)).encode()),
                        ]
                    )
                    await send({**start, "headers": headers})
                    await send({**message, "body": compressed})
                else:
                    await send(start)
                    await send(message)
                started = True
                return
            if start is not None and not started:
                await send(start)
                started = True
            await send(message)

        await self.app(scope, receive, send_wrapper)
