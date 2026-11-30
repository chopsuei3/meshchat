# MeshChat-compatible server for Linux hosts -- JSON API and event stream for this server's UI.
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

"""JSON endpoints under /api/ for this server's UI, and /api/stream (SSE).

Nothing here is visible to peers. A post through /api/send becomes an
ordinary line in the format the stock send_message writes; presence is
recorded in users_local exactly as the stock messages action records it;
the CGI actions are untouched.

Errors are JSON objects {"error": "..."} with a 4xx status (5xx if the
server itself failed), written for the person using the UI.
"""

import asyncio
import csv
import datetime
import gzip
import io
import json
import math
import re
import secrets
import time
from urllib.parse import parse_qsl

from . import SERVER_VERSION, events, protocol, render
from .http import Response, StreamResponse

CALL_SIGN = re.compile(r"[A-Za-z0-9/_.-]{1,32}\Z")
CLIENT_ID = re.compile(r"[A-Za-z0-9]{1,32}\Z")
# Peers' UI pattern reads the channel as \S*, so a space would hide the
# message on every stock node.
CHANNEL = re.compile(r"[^\s\x00-\x1f\x7f]{0,32}\Z")
MESSAGE_ID = re.compile(r"[0-9a-f]{8}\Z")
CURSOR = re.compile(r"(-?\d+(?:\.\d+)?):(\d+)\Z")
DATE_ISO = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})\Z")
DATE_US = re.compile(r"(\d{1,2})/(\d{1,2})(?:/(\d{4}|\d{2}))?\Z")
TOKEN = re.compile(r'"([^"]+)"|(\S+)')

PAGE_DEFAULT = 100
PAGE_MAX = 200
REPLAY_MAX = 500
HEARTBEAT = 15  # seconds between keep-alive comments on a quiet stream
PRESENCE_EVERY = 15  # seconds between presence updates while a stream is open
EXPORT_MAX = 100000

_JSON_HEADERS = (("Content-Type", "application/json; charset=utf-8"), ("Cache-Control", "no-store"),
                 ("X-Content-Type-Options", "nosniff"))
_STREAM_HEADERS = (("Content-Type", "text/event-stream; charset=utf-8"), ("Cache-Control", "no-store"),
                   ("X-Content-Type-Options", "nosniff"), ("X-Accel-Buffering", "no"))


class ApiError(Exception):
    def __init__(self, status, message, headers=()):
        super().__init__(message)
        self.status = status
        self.message = message
        self.headers = list(headers)


class RateLimiter:
    """A token bucket per client address: ``burst`` sends back to back,
    refilled at ``per_minute``."""

    def __init__(self, burst, per_minute, clock=time.monotonic):
        self.burst = float(burst)
        self.rate = per_minute / 60.0
        self.clock = clock
        self.buckets = {}

    def take(self, key):
        """(allowed, whole seconds until a send would be allowed)."""
        now = self.clock()
        tokens, last = self.buckets.get(key, (self.burst, now))
        tokens = min(self.burst, tokens + (now - last) * self.rate)
        if tokens >= 1:
            self.buckets[key] = (tokens - 1, now)
            result = (True, 0)
        else:
            self.buckets[key] = (tokens, now)
            result = (False, max(1, math.ceil((1 - tokens) / self.rate)))
        if len(self.buckets) > 1000:
            refill = self.burst / self.rate
            for other, (_, seen) in list(self.buckets.items()):
                if now - seen > refill:
                    del self.buckets[other]
        return result


class Query:
    """Query-string parameters (first value wins) with validating getters."""

    def __init__(self, raw):
        self.values = {}
        for key, value in parse_qsl(raw, keep_blank_values=True):
            self.values.setdefault(key, value)

    def get(self, name, default=None):
        return self.values.get(name, default)

    def limit(self):
        raw = self.get("limit")
        if raw is None:
            return PAGE_DEFAULT
        if not raw.isdigit() or not 1 <= int(raw) <= PAGE_MAX:
            raise ApiError(400, "limit must be a number from 1 to %d" % PAGE_MAX)
        return int(raw)

    def channel(self):
        """None for every channel, else the one channel ("" is valid)."""
        if "channel" not in self.values:
            return None
        return valid_channel(self.values["channel"])

    def cursor(self):
        raw = self.get("before")
        if not raw:
            return None
        m = CURSOR.match(raw)
        if not m:
            raise ApiError(400, "before must look like <epoch>:<seq>, as the previous page returned it")
        epoch = float(m.group(1))
        return (int(epoch) if epoch.is_integer() else epoch, int(m.group(2)))

    def tz(self):
        raw = self.get("tz", "0")
        try:
            minutes = int(raw)
        except ValueError:
            raise ApiError(400, "tz must be the UTC offset in minutes")
        if not -840 <= minutes <= 840:
            raise ApiError(400, "tz must be between -840 and 840 minutes")
        return minutes

    def day(self, name, end=False):
        """Epoch of the start of a UTC date (of the next day if ``end``)."""
        raw = self.get(name)
        if not raw:
            return None
        day = parse_date(raw, None) if DATE_ISO.match(raw) else None
        if day is None:
            raise ApiError(400, "%s must be a date like 2026-11-29" % name)
        return _day_start(day, 0) + (86400 if end else 0)

    def seq(self, name):
        raw = self.get(name)
        if raw is None or not raw.isdigit():
            raise ApiError(400, "%s must be a message sequence number" % name)
        return int(raw)


class WebApi:
    def __init__(self, cfg, store, state, api):
        self.cfg = cfg
        self.store = store
        self.state = state
        self.api = api
        self.limiter = RateLimiter(cfg.send_burst, cfg.send_per_minute)
        self.routes = {
            "/api/config": {"GET": self.config},
            "/api/messages": {"GET": self.messages},
            "/api/search": {"GET": self.search},
            "/api/channels": {"GET": self.channels, "POST": self.channels},
            "/api/users": {"GET": self.users},
            "/api/status": {"GET": self.status},
            "/api/send": {"POST": self.send},
            "/api/stream": {"GET": self.stream},
            "/api/poll": {"GET": self.poll},
            "/api/export": {"GET": self.export},
        }

    async def handle(self, req):
        methods = self.routes.get(req.path)
        try:
            if methods is None:
                raise ApiError(404, "no such endpoint: %s" % req.path)
            handler = methods.get("GET" if req.method == "HEAD" else req.method)
            if handler is None:
                allow = sorted(set(methods) | ({"HEAD"} if "GET" in methods else set()))
                raise ApiError(405, "%s takes %s" % (req.path, " or ".join(sorted(methods))),
                               [("Allow", ", ".join(allow))])
            if req.body_too_large:
                raise ApiError(413, "the request body is too large")
            return handler(req, Query(req.query))
        except ApiError as e:
            response = self.json({"error": e.message}, status=e.status)
            response.headers += e.headers
            response.close = e.status == 413
            return response

    # -- helpers ----------------------------------------------------------------

    @staticmethod
    def json(data, req=None, status=200):
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = list(_JSON_HEADERS)
        if req is not None and len(body) > 1024 and "gzip" in req.header("accept-encoding"):
            body = gzip.compress(body, 6, mtime=0)
            headers += [("Content-Encoding", "gzip"), ("Vary", "Accept-Encoding")]
        return Response(status, headers, body)

    @staticmethod
    def body(req):
        if "application/json" not in req.header("content-type").lower():
            raise ApiError(415, "send a JSON body with Content-Type: application/json")
        try:
            data = json.loads(req.body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ApiError(400, "the request body is not valid JSON")
        if not isinstance(data, dict):
            raise ApiError(400, "the request body must be a JSON object")
        return data

    def presence(self, call_sign, client_id):
        """(CALL, client id) of a signed-in client, or None if neither is given."""
        if not call_sign and not client_id:
            return None
        call_sign = valid_call_sign(call_sign)
        if not isinstance(client_id, str) or not CLIENT_ID.match(client_id):
            raise ApiError(400, "the client id must be 1 to 32 letters or digits")
        return call_sign, client_id

    def touch(self, presence):
        """Record presence the way the stock messages action does, so peers
        see the user in users_raw."""
        if presence:
            call_sign, client_id = presence
            self.api.touch_local_user({"call_sign": call_sign.encode(), "id": client_id.encode(),
                                       "epoch": str(self.state.now()).encode()})

    def page(self, rows, req, limit, **extra):
        messages = [render.ui_message(row) for row in rows[:limit]]
        more = len(rows) > limit
        data = {"server_time": self.state.now(), "latest_seq": self.store.latest_seq(), "messages": messages,
                "more": more, "before": "%s:%d" % (messages[-1]["epoch"], messages[-1]["seq"]) if more else None}
        data.update(extra)
        return self.json(data, req)

    # -- endpoints ----------------------------------------------------------------

    def config(self, req, q):
        cfg = self.cfg
        return self.json({
            "zone": cfg.zone, "node": cfg.node, "platform": cfg.platform, "version": cfg.app_version,
            "server_version": SERVER_VERSION, "default_channel": cfg.default_channel,
            "max_message_length": cfg.max_message_length, "classic_ui": cfg.classic_ui,
            "active_seconds": self.state.USERS_ACTIVE, "idle_seconds": self.state.USERS_IDLE,
            "server_time": self.state.now(), "search": self.store.fts or "like",
        })

    def messages(self, req, q):
        limit = q.limit()
        return self.page(self.store.ui_page(q.channel(), q.cursor(), limit + 1), req, limit)

    def search(self, req, q):
        text = q.get("q", "").strip()
        if not text:
            raise ApiError(400, "type something to search for")
        if len(text) > 200:
            raise ApiError(400, "search text is limited to 200 characters")
        terms, ranges, dates = parse_search(text, q.tz(), self.state.now())
        limit = q.limit()
        rows = self.store.search(terms, ranges, q.channel(), q.cursor(), limit + 1)
        return self.page(rows, req, limit, query={"terms": terms, "dates": dates},
                         mode=self.store.fts or "like")

    def channels(self, req, q):
        """Channels with message counts; POSTed read marks (the last seq read
        per channel, "" being posts to no channel, and a default for channels
        without a mark) add unread counts. Everything's unread is their sum."""
        read = None
        if req.method == "POST":
            read = self.body(req).get("read", {})
            if not isinstance(read, dict) or not isinstance(read.get("channels", {}), dict):
                raise ApiError(400, 'read must look like {"default": seq, "channels": {"name": seq}}')
        counts = self.store.channel_counts()
        channels, all_unread, none_unread = [], 0, 0
        for name, (count, last_seq) in sorted(counts.items(), key=lambda item: item[0].lower()):
            entry = {"name": name, "count": count, "last_seq": last_seq}
            if read is not None:
                mark = read.get("channels", {}).get(name, read.get("default"))
                entry["unread"] = self.store.count_after(seq_of(mark), name)
                all_unread += entry["unread"]
                if not name:
                    none_unread = entry["unread"]
            if name:  # posts to no channel show only under Everything
                channels.append(entry)
        data = {"channels": channels, "total": sum(count for count, _ in counts.values()),
                "latest_seq": self.store.latest_seq()}
        if read is not None:
            data.update(all_unread=all_unread, none_unread=none_unread)
        return self.json(data, req)

    def users(self, req, q):
        return self.json(self.state.users_payload(), req)

    def status(self, req, q):
        return self.json(self.state.status_full(), req)

    def send(self, req, q):
        data = self.body(req)
        call_sign = valid_call_sign(data.get("call_sign"))
        text = data.get("message")
        if not isinstance(text, str):
            raise ApiError(400, "the message must be text")
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if not text.strip():
            raise ApiError(400, "the message is empty")
        if len(text) > self.cfg.max_message_length:
            raise ApiError(400, "the message is %d characters long; the limit is %d"
                           % (len(text), self.cfg.max_message_length))
        channel = valid_channel(data.get("channel", ""))
        msg_id = data.get("id") or secrets.token_hex(4)
        if not isinstance(msg_id, str) or not MESSAGE_ID.match(msg_id):
            raise ApiError(400, "the message id must be 8 lowercase hexadecimal digits")
        presence = self.presence(call_sign, data.get("client_id")) if data.get("client_id") else None
        existing = self.store.ui_by_id(msg_id)
        if existing is not None:  # a retried send that already arrived
            return self.json({"message": render.ui_message(existing), "duplicate": True})
        if self.store.has_id(msg_id):
            raise ApiError(409, "that message id is already taken; send again")
        allowed, wait = self.limiter.take(client_key(req))
        if not allowed:
            raise ApiError(429, "too many messages; wait %d s and send again" % wait, [("Retry-After", str(wait))])
        line = protocol.format_line(msg_id.encode(), str(self.state.now()).encode(),
                                    protocol.escape_message(text.encode("utf-8")), call_sign.encode(),
                                    self.api.node, self.api.platform, channel.encode("utf-8"))
        if not self.state.add_lines([line], "local"):
            raise ApiError(500, "the message could not be stored")
        self.touch(presence)
        return self.json({"message": render.ui_message(self.store.ui_by_id(msg_id))})

    def stream(self, req, q):
        presence = self.presence(q.get("call_sign"), q.get("id"))
        latest = self.store.latest_seq()
        marks = [raw for raw in (req.header("last-event-id"), q.get("since")) if raw]
        for raw in marks:
            if not raw.isdigit():
                raise ApiError(400, "since must be a message sequence number")
        since = max(int(raw) for raw in marks) if marks else latest
        return StreamResponse(200, list(_STREAM_HEADERS), self._events(since, latest, presence))

    async def _events(self, since, latest, presence):
        hub = self.state.hub
        queue = hub.subscribe()  # before the replay, so nothing falls between
        try:
            yield b"retry: 5000\n\n"
            yield events.encode("hello", {"server_time": self.state.now(), "latest_seq": latest,
                                          "status": self.state.status_summary()})
            rows = self.store.ui_after(since, REPLAY_MAX + 1) if since <= latest else None
            if rows is None or len(rows) > REPLAY_MAX:
                yield events.RESET[1]  # the client reloads instead of catching up
                return
            sent = since
            for row in rows:
                yield events.encode("message", render.ui_message(row), row["seq"])
                sent = row["seq"]
            yield events.encode("users", self.state.users_payload())
            next_touch = 0.0
            while True:
                if presence and time.monotonic() >= next_touch:
                    self.touch(presence)
                    next_touch = time.monotonic() + PRESENCE_EVERY
                try:
                    item = await asyncio.wait_for(queue.get(), HEARTBEAT)
                except asyncio.TimeoutError:
                    # A named event, not an SSE comment: pages never see comments,
                    # and the UI shows how long ago it last heard from the server.
                    yield events.encode("ping", {"server_time": self.state.now()})
                    continue
                if item is events.CLOSE:
                    return
                seq, frame = item
                if seq is not None and seq <= sent:
                    continue
                yield frame
                if item is events.RESET:
                    return
                if seq is not None:
                    sent = seq
        finally:
            hub.unsubscribe(queue)

    def poll(self, req, q):
        """The fallback when the stream cannot be kept open."""
        presence = self.presence(q.get("call_sign"), q.get("id"))
        after = q.seq("after")
        self.touch(presence)
        latest = self.store.latest_seq()
        rows = self.store.ui_after(after, REPLAY_MAX + 1) if after <= latest else []
        return self.json({"server_time": self.state.now(), "latest_seq": latest,
                          "reset": after > latest or len(rows) > REPLAY_MAX,
                          "messages": [render.ui_message(row) for row in rows[:REPLAY_MAX]],
                          "users": self.state.users_payload(), "status": self.state.status_summary()}, req)

    def export(self, req, q):
        fmt = q.get("format", "csv")
        if fmt not in ("csv", "txt"):
            raise ApiError(400, "format must be csv or txt")
        start, end = q.day("from"), q.day("to", end=True)
        if start is not None and end is not None and end <= start:
            raise ApiError(400, "the end date is before the start date")
        channel = q.channel()
        rows = self.store.export_rows(channel, start, end, EXPORT_MAX + 1)
        truncated = len(rows) > EXPORT_MAX
        rows = rows[:EXPORT_MAX]
        name = "meshchat-%s-%s-%s-to-%s" % (_slug(self.cfg.zone), "all" if channel is None else _slug(channel or "none"),
                                            q.get("from") or "start", q.get("to") or "now")
        if fmt == "csv":
            body, content_type = export_csv(rows, truncated), "text/csv; charset=utf-8"
        else:
            body, content_type = export_text(rows, self.cfg, channel, q.get("from"), q.get("to"), truncated,
                                             self.state.now()), "text/plain; charset=utf-8"
        return Response(200, [("Content-Type", content_type),
                              ("Content-Disposition", 'attachment; filename="%s.%s"' % (name, fmt)),
                              ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff")], body)


# -- validation and formatting ------------------------------------------------------


def valid_call_sign(value):
    if not isinstance(value, str) or not CALL_SIGN.match(value):
        raise ApiError(400, "a call sign is 1 to 32 letters, digits or / _ . - (no spaces)")
    return value.upper()


def valid_channel(value):
    if not isinstance(value, str) or not CHANNEL.match(value):
        raise ApiError(400, "a channel name is up to 32 characters with no spaces")
    return value


def seq_of(value):
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ApiError(400, "read marks must be message sequence numbers")
    return value


def client_key(req):
    return req.peer[0] if req.peer else "unknown"


def parse_date(token, default_year):
    m = DATE_ISO.match(token)
    if m:
        year, month, day = (int(g) for g in m.groups())
    else:
        m = DATE_US.match(token)
        if not m or (m.group(3) is None and default_year is None):
            return None
        month, day = int(m.group(1)), int(m.group(2))
        year = int(m.group(3)) if m.group(3) else default_year
        if year < 100:
            year += 2000
    try:
        return datetime.date(year, month, day)
    except ValueError:
        return None


def _day_start(day, offset):
    midnight = datetime.datetime(day.year, day.month, day.day, tzinfo=datetime.timezone.utc)
    return int(midnight.timestamp()) - offset


def parse_search(text, tz_minutes, now):
    """Split a query into text terms and dates (11/29, 11/29/26, 2026-11-29),
    each date becoming that day's [start, end) in the viewer's time zone."""
    offset = tz_minutes * 60
    year = datetime.datetime.fromtimestamp(now + offset, datetime.timezone.utc).year
    terms, ranges, dates = [], [], []
    for m in TOKEN.finditer(text):
        day = parse_date(m.group(2), year) if m.group(2) else None
        if day is None:
            terms.append(m.group(1) or m.group(2))
        else:
            start = _day_start(day, offset)
            ranges.append((start, start + 86400))
            dates.append(day.isoformat())
    return terms, ranges, dates


def utc(epoch):
    try:
        return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return str(epoch)


def _cell(value):
    """A CSV cell a spreadsheet will not run as a formula (OWASP CSV injection)."""
    value = "" if value is None else str(value)
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


def export_csv(rows, truncated):
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(["time_utc", "call_sign", "node", "channel", "message", "id"])
    for row in rows:
        writer.writerow([utc(row["epoch"])] + [_cell(row[k]) for k in ("call_sign", "node", "channel", "text", "id")])
    if truncated:
        writer.writerow(["", "", "", "", "(export stopped at %d messages)" % EXPORT_MAX, ""])
    return ("﻿" + out.getvalue()).encode("utf-8")  # the BOM makes Excel read UTF-8


def export_text(rows, cfg, channel, start, end, truncated, now):
    scope = "all channels" if channel is None else ("channel %s" % channel if channel else "no channel")
    lines = ["MeshChat log, zone %s, %s, %s to %s (times UTC)" % (cfg.zone, scope, start or "start", end or "now"),
             "Exported %s from %s, %d message(s)" % (utc(now), cfg.node, len(rows)), ""]
    for row in rows:
        text = row["text"].replace("\r\n", "\n").replace("\r", "\n").split("\n")
        where = "[%s] " % row["channel"] if row["channel"] else ""
        lines.append("%s  %s%s (%s): %s" % (utc(row["epoch"]), where, row["call_sign"], row["node"], text[0]))
        lines += ["    " + more for more in text[1:]]
    if truncated:
        lines.append("(export stopped at %d messages)" % EXPORT_MAX)
    return ("\n".join(lines) + "\n").encode("utf-8")


def _slug(value):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-") or "x"
