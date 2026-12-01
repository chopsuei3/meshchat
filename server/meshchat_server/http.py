# MeshChat-compatible server for Linux hosts -- minimal asyncio HTTP/1.1.
#
# MODIFIED VERSION OF MESHCHAT. This is a Python reimplementation of the
# MeshChat CGI API and sync daemon, derived from MeshChat (Lua) by Tim
# Wilkinson (KN6PLV) and Trevor Paskett (K7FPV). It is not the original
# MeshChat software and is not maintained by its authors.
#
#   Part of AREDN -- Used for creating Amateur Radio Emergency Data Networks
#   Copyright (C) 2022 Tim Wilkinson
#   Based on code (C) Trevor Paskett (see https://github.com/tpaskett)
#   See Contributors file for additional contributors
#
#   This program is free software: you can redistribute it and/or modify
#   it under the terms of the GNU General Public License as published by
#   the Free Software Foundation version 3 of the License.
#
#   This program is distributed in the hope that it will be useful,
#   but WITHOUT ANY WARRANTY; without even the implied warranty of
#   MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#   GNU General Public License for more details.
#
#   You should have received a copy of the GNU General Public License
#   along with this program.  If not, see <http://www.gnu.org/licenses/>.
#
#   Additional Terms:
#
#   Additional use restrictions exist on the AREDN(TM) trademark and logo.
#       See AREDNLicense.txt for more info.
#
#   Attributions to the AREDN Project must be retained in the source code.
#   If importing this code into a new or existing project attribution
#   to the AREDN project must be added to the source code.
#
#   You must not misrepresent the origin of the material contained within.
#
#   Modified versions must be modified to attribute to the original source
#   and be marked in reasonable ways as differentiate it from the original
#   version

"""Small HTTP/1.1 server and client on asyncio streams.

Written instead of using a framework because peers find the checksum with
the case-sensitive Lua pattern ``Content%-MD5:%s([0-9a-f]+)\\r\\n``. Header
names therefore go out exactly as given here, which ASGI stacks built on
h11 do not do (they lowercase them).
"""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import unquote

log = logging.getLogger("meshchat.http")

REASONS = {
    200: "OK",
    301: "Moved Permanently",
    302: "Found",
    304: "Not Modified",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    408: "Request Timeout",
    409: "Conflict",
    413: "Payload Too Large",
    415: "Unsupported Media Type",
    429: "Too Many Requests",
    431: "Request Header Fields Too Large",
    500: "Internal Server Error",
    501: "Not Implemented",
    503: "Service Unavailable",
    507: "Insufficient Storage",
}

MAX_LINE = 8192
MAX_HEADERS = 100
FIRST_REQUEST_TIMEOUT = 30
KEEPALIVE_TIMEOUT = 15
MAX_REQUESTS_PER_CONNECTION = 200
SHUTDOWN_GRACE = 5


class Request:
    __slots__ = ("method", "target", "path", "query", "version", "headers", "body", "body_too_large", "peer")

    def __init__(self, method, target, version, headers, peer):
        self.method = method
        self.target = target
        path, _, query = target.partition("?")
        self.path = unquote(path)
        self.query = query
        self.version = version
        self.headers = headers
        self.body = b""
        self.body_too_large = False
        self.peer = peer

    def header(self, name, default=""):
        return self.headers.get(name.lower(), default)

    @property
    def keep_alive(self):
        connection = self.header("connection").lower()
        if self.version == "HTTP/1.0":
            return "keep-alive" in connection
        return "close" not in connection


class Response:
    __slots__ = ("status", "headers", "body", "close")

    def __init__(self, status=200, headers=None, body=b"", close=False):
        self.status = status
        self.headers = list(headers or [])
        self.body = body
        self.close = close


class StreamResponse(Response):
    """A response whose body is an async iterator of byte chunks, sent as
    they come (server-sent events). The connection closes when it ends."""

    __slots__ = ("stream",)

    def __init__(self, status, headers, stream):
        super().__init__(status, headers, b"", close=True)
        self.stream = stream


STREAM_WRITE_TIMEOUT = 30
LARGE_BODIES = 2  # requests with bodies over max_body read at the same time
LARGE_BODY_TIMEOUT = 300


class _BadRequest(Exception):
    def __init__(self, status):
        super().__init__(status)
        self.status = status


class HttpServer:
    def __init__(self, handler, host, port, max_body=65536, max_connections=256, body_limits=None):
        self.handler = handler
        self.host = host
        self.port = port
        self.max_body = max_body
        # Paths that may send more (image uploads), and how much; at most
        # LARGE_BODIES of those are read at once, to bound memory.
        self.body_limits = dict(body_limits or {})
        self.max_connections = max_connections
        self._large = None
        self._slots = None
        self._server = None
        self._closing = False
        self._connections = set()  # tasks serving a client connection
        self._idle = set()  # of those, the ones waiting for the next request

    async def start(self):
        # Created here so it belongs to the running loop (Python 3.8/3.9 bind at creation).
        self._slots = asyncio.Semaphore(self.max_connections)
        self._large = asyncio.Semaphore(LARGE_BODIES)
        self._server = await asyncio.start_server(self._connection, self.host, self.port, limit=MAX_LINE * 2)
        return self._server

    @property
    def sockets(self):
        return self._server.sockets if self._server else []

    async def close(self):
        """Stop listening, drop idle keep-alive connections and let a request
        in progress finish with "Connection: close".

        From Python 3.12.1, Server.wait_closed() waits for every client
        connection, and a browser polling the UI keeps its connection busy,
        so without this a SIGTERM would wait for systemd's kill timeout.
        """
        if not self._server:
            return
        self._closing = True
        self._server.close()
        for task in list(self._idle):
            task.cancel()
        if self._connections:
            _, pending = await asyncio.wait(list(self._connections), timeout=SHUTDOWN_GRACE)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.wait(pending, timeout=1)
        try:
            await asyncio.wait_for(self._server.wait_closed(), SHUTDOWN_GRACE)
        except asyncio.TimeoutError:
            log.warning("client connections still open after %d s; stopping anyway", SHUTDOWN_GRACE)

    async def _connection(self, reader, writer):
        peer = writer.get_extra_info("peername")
        if self._closing or self._slots.locked():
            writer.close()
            return
        task = asyncio.current_task()
        self._connections.add(task)
        async with self._slots:
            try:
                await self._serve(reader, writer, peer)
            except (ConnectionError, asyncio.IncompleteReadError):
                pass
            except asyncio.CancelledError:
                pass  # dropped by close()
            except Exception:
                log.exception("connection from %s failed", peer)
            finally:
                self._connections.discard(task)
                self._idle.discard(task)
                writer.close()

    async def _serve(self, reader, writer, peer):
        task = asyncio.current_task()
        for count in range(MAX_REQUESTS_PER_CONNECTION):
            if self._closing:
                return
            timeout = FIRST_REQUEST_TIMEOUT if count == 0 else KEEPALIVE_TIMEOUT
            self._idle.add(task)
            try:
                head = await asyncio.wait_for(self._read_request(reader, writer, peer), timeout)
                if head is None:
                    return
                request, length = head
                if length:
                    # A large upload over a slow radio link gets longer than the request timeout.
                    await asyncio.wait_for(self._read_body(reader, writer, request, length),
                                           LARGE_BODY_TIMEOUT if length > self.max_body else timeout)
            except asyncio.TimeoutError:
                return
            except _BadRequest as e:
                await self._write(writer, None, Response(e.status, [("Content-type", "text/plain")],
                                                         REASONS.get(e.status, "").encode() + b"\n"), False)
                return
            finally:
                self._idle.discard(task)
            try:
                response = await self.handler(request)
            except Exception:
                log.exception("handler failed for %s %s", request.method, request.target)
                response = Response(500, [("Content-type", "text/plain")], b"internal error\n", close=True)
            if isinstance(response, StreamResponse):
                await self._write_stream(writer, request, response)
                return
            keep = (request.keep_alive and not response.close and not request.body_too_large
                    and not self._closing)
            await self._write(writer, request, response, keep)
            if not keep:
                return

    async def _read_request(self, reader, writer, peer):
        line = await self._readline(reader)
        while line in (b"\r\n", b"\n"):
            line = await self._readline(reader)
        if not line:
            return None
        parts = line.decode("latin-1").strip().split(" ")
        if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
            raise _BadRequest(400)
        method, target, version = parts
        headers = {}
        for _ in range(MAX_HEADERS + 1):
            line = await self._readline(reader)
            if line in (b"\r\n", b"\n", b""):
                break
            name, sep, value = line.decode("latin-1").partition(":")
            if not sep or not name.strip():
                raise _BadRequest(400)
            name = name.strip().lower()
            value = value.strip()
            headers[name] = headers[name] + ", " + value if name in headers else value
        else:
            raise _BadRequest(431)
        request = Request(method, target, version, headers, peer)
        if "transfer-encoding" in headers:
            raise _BadRequest(501)
        length = headers.get("content-length", "")
        if not length:
            return request, 0
        if not length.isdigit():
            raise _BadRequest(400)
        length = int(length)
        if length > self.body_limits.get(request.path, self.max_body):
            request.body_too_large = True
            return request, 0
        return request, length

    async def _read_body(self, reader, writer, request, length):
        expect = "100-continue" in request.header("expect").lower()
        if length > self.max_body:
            async with self._large:
                if expect:
                    writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                request.body = await reader.readexactly(length)
        else:
            if expect:
                writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
            request.body = await reader.readexactly(length)

    async def _readline(self, reader):
        try:
            line = await reader.readline()
        except (asyncio.LimitOverrunError, ValueError):
            raise _BadRequest(431)
        if line and not line.endswith(b"\n"):
            return b""
        return line

    async def _write(self, writer, request, response, keep):
        status = response.status
        head = ["HTTP/1.1 %d %s" % (status, REASONS.get(status, "Unknown"))]
        for name, value in response.headers:
            head.append("%s: %s" % (name, value))
        head.append("Content-Length: %d" % len(response.body))
        head.append("Connection: %s" % ("keep-alive" if keep else "close"))
        data = ("\r\n".join(head) + "\r\n\r\n").encode("latin-1")
        if request is None or request.method != "HEAD":
            data += response.body
        writer.write(data)
        await writer.drain()

    async def _write_stream(self, writer, request, response):
        head = ["HTTP/1.1 %d %s" % (response.status, REASONS.get(response.status, "Unknown"))]
        head += ["%s: %s" % header for header in response.headers]
        head.append("Connection: close")
        stream = response.stream
        try:
            writer.write(("\r\n".join(head) + "\r\n\r\n").encode("latin-1"))
            await writer.drain()
            if request.method == "HEAD":
                return
            async for chunk in stream:
                writer.write(chunk)
                # A client that stopped reading must not hold the task forever.
                await asyncio.wait_for(writer.drain(), STREAM_WRITE_TIMEOUT)
        except asyncio.TimeoutError:
            pass
        finally:
            await stream.aclose()


# -- client ---------------------------------------------------------------


class HttpClientError(Exception):
    pass


class ConnectFailed(HttpClientError):
    pass


class HttpResult:
    __slots__ = ("status", "reason", "headers", "body")

    def __init__(self, status, reason, headers, body):
        self.status = status
        self.reason = reason
        self.headers = headers
        self.body = body

    def header(self, name):
        name = name.lower()
        for key, value in self.headers:
            if key.lower() == name:
                return value
        return None


class _SpeedLimitedReader:
    """Read with curl's --speed-time/--speed-limit rule: give up when fewer
    than speed_limit bytes per second arrive over a speed_time window."""

    def __init__(self, reader, speed_time, speed_limit, max_bytes):
        self.reader = reader
        self.speed_time = speed_time
        self.min_bytes = speed_limit * speed_time
        self.max_bytes = max_bytes
        self.buf = bytearray()
        self.total = 0
        self._clock = asyncio.get_running_loop().time
        self._window_start = self._clock()
        self._window_bytes = 0
        self.eof = False

    async def _fill(self):
        while True:
            remaining = self.speed_time - (self._clock() - self._window_start)
            try:
                chunk = await asyncio.wait_for(self.reader.read(65536), max(remaining, 0.01))
            except asyncio.TimeoutError:
                chunk = None
            now = self._clock()
            if chunk:
                self._window_bytes += len(chunk)
                self.total += len(chunk)
                if self.total > self.max_bytes:
                    raise HttpClientError("response larger than %d bytes" % self.max_bytes)
            if now - self._window_start >= self.speed_time:
                if self._window_bytes < self.min_bytes:
                    raise HttpClientError("transfer slower than %d bytes/s for %gs"
                                          % (self.min_bytes / self.speed_time, self.speed_time))
                self._window_start = now
                self._window_bytes = 0
            if chunk is None:
                continue
            if not chunk:
                self.eof = True
                return False
            self.buf += chunk
            return True

    async def read_until(self, *seps):
        while True:
            for sep in seps:
                i = self.buf.find(sep)
                if i >= 0:
                    data = bytes(self.buf[: i + len(sep)])
                    del self.buf[: i + len(sep)]
                    return data
            if not await self._fill():
                raise HttpClientError("connection closed early")

    async def read_exact(self, n):
        while len(self.buf) < n:
            if not await self._fill():
                raise HttpClientError("connection closed early")
        data = bytes(self.buf[:n])
        del self.buf[:n]
        return data

    async def read_to_eof(self):
        while await self._fill():
            pass
        data = bytes(self.buf)
        self.buf.clear()
        return data


async def http_get(host, port, target, connect_timeout=5, speed_time=10, speed_limit=1000,
                   max_bytes=8 * 1024 * 1024, user_agent="meshchat-server"):
    """GET http://host:port<target>; returns HttpResult with the exact body bytes."""
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, int(port)), connect_timeout)
    except asyncio.TimeoutError:
        raise ConnectFailed("connect to %s:%s timed out" % (host, port))
    except OSError as e:
        raise ConnectFailed("connect to %s:%s failed: %s" % (host, port, e))
    try:
        writer.write(("GET %s HTTP/1.1\r\nHost: %s:%s\r\nUser-Agent: %s\r\nAccept: */*\r\n"
                      "Connection: close\r\n\r\n" % (target, host, port, user_agent)).encode("latin-1"))
        await writer.drain()
        stream = _SpeedLimitedReader(reader, speed_time, speed_limit, max_bytes)
        head = await stream.read_until(b"\r\n\r\n", b"\n\n")
        lines = head.decode("latin-1").replace("\r\n", "\n").split("\n")
        status_parts = lines[0].split(" ", 2)
        if len(status_parts) < 2 or not status_parts[0].startswith("HTTP/") or not status_parts[1].isdigit():
            raise HttpClientError("bad status line %r" % lines[0])
        status = int(status_parts[1])
        reason = status_parts[2] if len(status_parts) > 2 else ""
        headers = []
        for line in lines[1:]:
            if line:
                name, _, value = line.partition(":")
                headers.append((name.strip(), value.strip()))
        result = HttpResult(status, reason, headers, b"")
        if status in (204, 304) or 100 <= status < 200:
            return result
        encoding = (result.header("Transfer-Encoding") or "").lower()
        length = result.header("Content-Length")
        if "chunked" in encoding:
            body = bytearray()
            while True:
                size_line = await stream.read_until(b"\n")
                try:
                    size = int(size_line.split(b";")[0].strip(), 16)
                except ValueError:
                    raise HttpClientError("bad chunk size %r" % size_line)
                if size == 0:
                    while (await stream.read_until(b"\n")).strip():
                        pass
                    break
                body += await stream.read_exact(size)
                await stream.read_until(b"\n")
            result.body = bytes(body)
        elif length is not None and length.isdigit():
            result.body = await stream.read_exact(int(length))
        else:
            result.body = await stream.read_to_eof()
        return result
    finally:
        writer.close()
