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

Archive, purge and the banner live only on this server and need an admin
(admin.py). POSTs from another site's page are refused (Origin check), and
every POST needs a JSON body, which a plain form on another site can't send.
"""

import asyncio
import csv
import datetime
import gzip
import inspect
import io
import json
import logging
import math
import os
import re
import secrets
import time
from urllib.parse import parse_qsl, quote, urlsplit

from . import SERVER_VERSION, events, files, images, protocol, render
from .admin import Admin, verify_password
from .config import file_dir, image_dir, public_url
from .http import Response, StreamResponse

log = logging.getLogger("meshchat.webapi")

CALL_SIGN = re.compile(r"[A-Za-z0-9/_.-]{1,32}\Z")
CLIENT_ID = re.compile(r"[A-Za-z0-9]{1,32}\Z")
# Peers' UI pattern reads the channel as \S*, so a space would hide the
# message on every stock node.
CHANNEL = re.compile(r"[^\s\x00-\x1f\x7f]{0,32}\Z")
MESSAGE_ID = re.compile(r"[0-9a-f]{8}\Z")
ANY_MESSAGE_ID = re.compile(r"[0-9A-Fa-f]{1,32}\Z")  # ids as peers may send them
CURSOR = re.compile(r"(-?\d+(?:\.\d+)?):(\d+)\Z")
DATE_ISO = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})\Z")
DATE_US = re.compile(r"(\d{1,2})/(\d{1,2})(?:/(\d{4}|\d{2}))?\Z")
TOKEN = re.compile(r'"([^"]+)"|(\S+)')
FROM = re.compile(r"(?<!\S)from:(\S+)", re.IGNORECASE)

PAGE_DEFAULT = 100
PAGE_MAX = 200
REPLAY_MAX = 500
HEARTBEAT = 15  # seconds between keep-alive comments on a quiet stream
PRESENCE_EVERY = 15  # seconds between presence updates while a stream is open
EXPORT_MAX = 100000
BANNER_MAX = 500
MENTIONS_MAX = 200  # unread mentions listed at most
REACTION_KINDS_MAX = 20  # different emoji on one message
REACTIONS_PER_CALL = 10  # reactions one call sign can put on one message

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

    def cursor(self, name="before"):
        raw = self.get(name)
        if not raw:
            return None
        m = CURSOR.match(raw)
        if not m:
            raise ApiError(400, "%s must look like <epoch>:<seq>, as the previous page returned it" % name)
        epoch = float(m.group(1))
        return (int(epoch) if epoch.is_integer() else epoch, int(m.group(2)))

    def mention(self):
        """The base call sign of ?mention=, or None."""
        raw = self.get("mention")
        return render.base_call(valid_call_sign(raw)) if raw else None

    def call(self):
        raw = self.get("call")
        return valid_call_sign(raw) if raw else None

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
        self.admin = Admin(cfg)
        self.login_limiter = RateLimiter(5, 5)
        self.react_limiter = RateLimiter(20, 60)
        self.upload_limiter = RateLimiter(4, 12)
        self._call_signs = (None, None)
        self._emoji = None
        self.routes = {
            "/api/config": {"GET": self.config},
            "/api/messages": {"GET": self.messages},
            "/api/message": {"GET": self.message},
            "/api/search": {"GET": self.search},
            "/api/channels": {"GET": self.channels, "POST": self.channels},
            "/api/callsigns": {"GET": self.call_signs},
            "/api/users": {"GET": self.users},
            "/api/status": {"GET": self.status},
            "/api/health": {"GET": self.health},
            "/api/send": {"POST": self.send},
            "/api/react": {"POST": self.react},
            "/api/upload": {"POST": self.upload},
            "/api/files": {"GET": self.files, "POST": self.file_upload},
            "/api/files/delete": {"POST": self.file_delete},
            "/api/stream": {"GET": self.stream},
            "/api/poll": {"GET": self.poll},
            "/api/export": {"GET": self.export},
            "/api/admin/login": {"POST": self.admin_login},
            "/api/admin/logout": {"POST": self.admin_logout},
            "/api/admin/archive": {"POST": self.admin_archive},
            "/api/admin/purge": {"GET": self.admin_purge, "POST": self.admin_purge},
            "/api/admin/banner": {"POST": self.admin_banner},
            "/api/admin/image": {"POST": self.admin_image},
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
                raise ApiError(413, "the image is larger than %d KB" % self.cfg.image_max_kb
                               if req.path == "/api/upload" else "files can be at most %d MB" % self.cfg.file_max_mb
                               if req.path == "/api/files" and self.cfg.files else "the request body is too large")
            if req.method == "POST" and not same_origin(req):
                raise ApiError(403, "requests from pages on other sites are refused")
            result = handler(req, Query(req.query))
            if inspect.isawaitable(result):
                result = await result
            return result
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

    def ui_messages(self, rows):
        """Message objects for the UI, with their reactions (kept on this server)."""
        messages = [render.ui_message(row) for row in rows]
        reactions = self.store.reactions_for([m["id"] for m in messages]) if messages else {}
        for m in messages:
            m["reactions"] = reactions.get(m["id"], [])
        return messages

    def emoji_set(self):
        """The emoji a reaction may be: those in the UI's emoji list."""
        if self._emoji is None:
            try:
                with open(os.path.join(self.cfg.app_dir, "emoji.json"), encoding="utf-8") as f:
                    data = json.load(f)
                self._emoji = {entry[0] for group in data["groups"] for entry in group["emoji"]}
            except (OSError, ValueError, KeyError, TypeError, IndexError) as e:
                log.warning("no emoji list for reactions (%s)", e)
                self._emoji = set()
        return self._emoji

    def image_policy(self, req):
        """Whether this request may post images: {"uploads", "allowed", "max_kb"}."""
        mode = self.cfg.images
        allowed = mode == "yes" or (mode == "admins" and self.admin.is_admin(req))
        return {"uploads": mode, "allowed": allowed, "max_kb": self.cfg.image_max_kb}

    def page(self, rows, req, limit, **extra):
        messages = self.ui_messages(rows[:limit])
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
            "nets_channel": cfg.nets_channel, "window_size": cfg.window_size,
            "auto_archive_days": cfg.auto_archive_days, "purge_min_age_days": cfg.purge_min_age_days,
            "banner": self.state.banner(), "admin": self.admin.describe(req),
            "images": self.image_policy(req), "public_url": public_url(cfg), "files": cfg.files,
        })

    def messages(self, req, q):
        """History, newest first, paging back with ?before; or with ?after,
        the page after a cursor, oldest first (scrolling down from a link)."""
        limit = q.limit()
        channel, mention, call = q.channel(), q.mention(), q.call()
        after = q.cursor("after")
        if after is None:
            return self.page(self.store.ui_page(channel, q.cursor(), limit + 1, mention, call), req, limit)
        rows = self.store.ui_newer(channel, after, limit + 1, mention, call)
        messages = self.ui_messages(rows[:limit])
        return self.json({"server_time": self.state.now(), "latest_seq": self.store.latest_seq(),
                          "messages": messages, "more": len(rows) > limit,
                          "after": "%s:%d" % (messages[-1]["epoch"], messages[-1]["seq"]) if messages else None}, req)

    def message(self, req, q):
        msg_id = q.get("id", "")
        if not ANY_MESSAGE_ID.match(msg_id):
            raise ApiError(400, "id must be a message id")
        row = self.store.ui_by_id(msg_id)
        if row is None:
            raise ApiError(404, "that message is not on this server")
        return self.json({"server_time": self.state.now(), "message": self.ui_messages([row])[0]}, req)

    def search(self, req, q):
        text = q.get("q", "").strip()
        if not text:
            raise ApiError(400, "type something to search for")
        if len(text) > 200:
            raise ApiError(400, "search text is limited to 200 characters")
        text, calls = split_from(text)
        terms, ranges, dates = parse_search(text, q.tz(), self.state.now())
        if not (terms or ranges or calls):
            raise ApiError(400, "type something to search for")
        limit = q.limit()
        rows = self.store.search(terms, ranges, q.channel(), q.cursor(), limit + 1, q.mention(), calls)
        return self.page(rows, req, limit, query={"terms": terms, "dates": dates, "from": calls},
                         mode=self.store.fts or "like")

    def channels(self, req, q):
        """Channels with message counts and archive state; POSTed read marks
        (the last seq read per channel, "" being posts to no channel, and a
        default for channels without a mark) add unread counts. Everything's
        unread is their sum. With {"mentions": {"call", "after"}} it also
        lists the unread messages that mention that call sign: newer than
        "after" and than the read mark of their channel, not from that call."""
        read = mentions = None
        if req.method == "POST":
            body = self.body(req)
            read = body.get("read", {})
            if not isinstance(read, dict) or not isinstance(read.get("channels", {}), dict):
                raise ApiError(400, 'read must look like {"default": seq, "channels": {"name": seq}}')
            mentions = body.get("mentions")
            if mentions is not None and not isinstance(mentions, dict):
                raise ApiError(400, 'mentions must look like {"call": "KN6SKP", "after": seq}')
        counts = self.store.channel_counts()
        states = self.store.channel_states()
        nets = self.cfg.nets_channel
        if nets and nets not in counts:
            counts[nets] = (0, 0)  # always listed, so the check-in button can be reached
        channels, all_unread, none_unread = [], 0, 0
        for name, (count, last_seq) in sorted(counts.items(), key=lambda item: item[0].lower()):
            state = states.get(name, {})
            entry = {"name": name, "count": count, "last_seq": last_seq, "archived": bool(state.get("archived"))}
            if entry["archived"]:
                entry.update(archived_at=state["changed"], auto=state["auto"])
            if read is not None:
                entry["unread"] = self.store.count_after(read_mark(read, name), name) if count else 0
                if not entry["archived"]:
                    all_unread += entry["unread"]
                if not name:
                    none_unread = entry["unread"]
            if name:  # posts to no channel show only under Everything
                channels.append(entry)
        data = {"channels": channels, "total": sum(count for count, _ in counts.values()),
                "latest_seq": self.store.latest_seq(), "archived": self.store.archived_channels()}
        if read is not None:
            data.update(all_unread=all_unread, none_unread=none_unread)
        if mentions is not None:
            call = render.base_call(valid_call_sign(mentions.get("call")))
            after = seq_of(mentions.get("after"))
            unread = [{"seq": seq, "channel": channel}
                      for seq, channel, sender in reversed(self.store.mentions_after(call, after, MENTIONS_MAX))
                      if render.base_call(sender) != call and seq > read_mark(read, channel)]
            data["mentions_unread"] = unread
        return self.json(data, req)

    def call_signs(self, req, q):
        """Everyone who has posted, newest first, for @mention suggestions."""
        latest = self.store.latest_seq()
        if self._call_signs[0] != latest:
            self._call_signs = (latest, [{"call_sign": call, "epoch": epoch}
                                         for call, epoch in self.store.call_signs()])
        return self.json({"call_signs": self._call_signs[1]}, req)

    def health(self, req, q):
        health = self.state.health()
        return self.json(health, status=200 if health["status"] == "ok" else 503)

    def users(self, req, q):
        return self.json(self.state.users_payload(), req)

    def status(self, req, q):
        return self.json(dict(self.state.status_full(), client_address=client_key(req)), req)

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

    def react(self, req, q):
        """{"id", "emoji", "call_sign", "on"}: add or take back a reaction.
        Reactions stay on this server; peers never see them."""
        data = self.body(req)
        call_sign = valid_call_sign(data.get("call_sign"))
        msg_id = data.get("id")
        if not isinstance(msg_id, str) or not ANY_MESSAGE_ID.match(msg_id):
            raise ApiError(400, "id must be a message id")
        emoji = data.get("emoji")
        if not isinstance(emoji, str) or emoji not in self.emoji_set():
            raise ApiError(400, "pick a reaction from the emoji list")
        on = data.get("on", True)
        if not isinstance(on, bool):
            raise ApiError(400, "on must be true or false")
        if self.store.ui_by_id(msg_id) is None:
            raise ApiError(404, "that message is not on this server")
        allowed, wait = self.react_limiter.take(client_key(req))
        if not allowed:
            raise ApiError(429, "too many reactions; wait %d s" % wait, [("Retry-After", str(wait))])
        if on:
            current = self.store.reactions_for([msg_id]).get(msg_id, [])
            kinds, mine = self.store.reaction_counts(msg_id, call_sign)
            if mine >= REACTIONS_PER_CALL:
                raise ApiError(400, "that's enough reactions from you on one message")
            if kinds >= REACTION_KINDS_MAX and all(r["emoji"] != emoji for r in current):
                raise ApiError(400, "this message has all the different reactions it can take")
        self.store.set_reaction(msg_id, call_sign, emoji, on, self.state.now())
        reactions = self.store.reactions_for([msg_id]).get(msg_id, [])
        self.state.hub.publish("reactions", {"id": msg_id, "reactions": reactions})
        return self.json({"id": msg_id, "reactions": reactions})

    def upload(self, req, q):
        """An image for a message, as image/jpeg (?call_sign=). It is stored
        here; the reply gives the link to put in the message."""
        if self.cfg.images == "no":
            raise ApiError(403, "posting images is turned off on this server")
        if self.cfg.images == "admins":
            self.require_admin(req)
        call_sign = valid_call_sign(q.get("call_sign"))
        if "image/jpeg" not in req.header("content-type").lower():
            raise ApiError(415, "send the image as image/jpeg")
        if not req.body:
            raise ApiError(400, "no image was sent")
        allowed, wait = self.upload_limiter.take(client_key(req))
        if not allowed:
            raise ApiError(429, "too many images; wait %d s" % wait, [("Retry-After", str(wait))])
        try:
            data, (width, height) = images.clean_jpeg(req.body)
        except images.ImageError as e:
            raise ApiError(400, str(e))
        name = images.name_for(data)
        known = self.store.image(name)
        if known and known["deleted"]:
            raise ApiError(403, "an admin removed this image; it can't be posted again")
        if not known and self.store.image_bytes() + len(data) > self.cfg.image_total_mb * 1024 * 1024:
            raise ApiError(507, "this server has no room for more images; ask an admin")
        try:
            images.save(image_dir(self.cfg), data)
        except OSError as e:
            log.error("could not save image %s: %s", name, e)
            raise ApiError(500, "the image could not be saved")
        if self.store.add_image(name, call_sign, client_key(req), len(data), self.state.now()):
            log.info("image %s (%d KB, %dx%d) from %s at %s", name, len(data) // 1024, width, height, call_sign,
                     client_key(req))
        path = images.PATH + name + ".jpg"
        return self.json({"name": name, "path": path, "url": public_url(self.cfg) + path, "width": width,
                          "height": height, "size": len(data)})

    # -- shared files -----------------------------------------------------------------

    def _need_files(self):
        if not self.cfg.files:
            raise ApiError(403, "file sharing is turned off on this server")

    def files(self, req, q):
        self._need_files()
        cfg = self.cfg
        out = []
        for f in self.api.file_list():
            local = bool(f["local"])
            link = ("/cgi-bin/meshchat?action=file_download&file=" + quote(f["file"], safe="") if local
                    else files.url(f["node"], f["file"], cfg.domain_suffix))
            out.append(dict(f, local=local, url=link))
        return self.json({"files": out, "stats": self.api.file_stats(), "max_mb": cfg.file_max_mb,
                          "node": cfg.node, "zone": cfg.zone}, req)

    def file_upload(self, req, q):
        """A file as the raw request body (?name=)."""
        self._need_files()
        if not req.body:
            raise ApiError(400, "the file is empty")
        allowed, wait = self.upload_limiter.take(client_key(req))
        if not allowed:
            raise ApiError(429, "too many uploads; wait %d s" % wait, [("Retry-After", str(wait))])
        try:
            name = files.save(file_dir(self.cfg), q.get("name"), req.body, self.cfg.file_total_mb * 1024 * 1024)
        except files.FileError as e:
            raise ApiError(e.status, str(e))
        except OSError as e:
            log.error("could not save file: %s", e)
            raise ApiError(500, "the file could not be saved")
        log.info("file %r (%d KB) uploaded from %s", name, len(req.body) // 1024, client_key(req))
        return self.json({"file": name, "size": len(req.body)})

    def file_delete(self, req, q):
        self._need_files()
        name = self.body(req).get("file")
        path = files.find(file_dir(self.cfg), name) if isinstance(name, str) else None
        if not path:
            raise ApiError(404, "that file isn't on this server")
        os.remove(path)
        log.info("file %r deleted from %s", name, client_key(req))
        return self.json({"deleted": name})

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
            for message in self.ui_messages(rows):
                yield events.encode("message", message, message["seq"])
                sent = message["seq"]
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
                          "messages": self.ui_messages(rows[:REPLAY_MAX]),
                          "users": self.state.users_payload(), "status": self.state.status_summary(),
                          "banner": self.state.banner(), "archived": self.store.archived_channels()}, req)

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

    # -- admin: this server only ----------------------------------------------------

    def require_admin(self, req):
        if not self.admin.address_allowed(req):
            log.info("admin request from %s refused: not in admin_cidrs", client_key(req))
            raise ApiError(403, "admin actions are not allowed from this address")
        if not self.admin.is_admin(req):
            raise ApiError(401, "sign in as admin first (Settings)")

    def audit(self, req, text):
        log.info("admin %s: %s", client_key(req), text)
        self.state.log_event("info", text)

    async def admin_login(self, req, q):
        data = self.body(req)
        if not self.admin.address_allowed(req):
            raise ApiError(403, "admin actions are not allowed from this address")
        if not self.admin.password_required:
            return self.json({"admin": self.admin.describe(req)})
        password = data.get("password")
        if not isinstance(password, str) or not password:
            raise ApiError(400, "type the admin password")
        allowed, wait = self.login_limiter.take(client_key(req))
        if not allowed:
            raise ApiError(429, "too many tries; wait %d s" % wait, [("Retry-After", str(wait))])
        # PBKDF2 takes a moment on a small box; keep the event loop free.
        if not await asyncio.to_thread(verify_password, password, self.cfg.admin_password_hash):
            log.warning("admin sign-in from %s: wrong password", client_key(req))
            raise ApiError(401, "wrong password")
        log.info("admin sign-in from %s", client_key(req))
        response = self.json({"admin": {"allowed": True, "password": True, "active": True}})
        response.headers.append(self.admin.start_session(req))
        return response

    def admin_logout(self, req, q):
        self.body(req)
        header = self.admin.end_session(req)
        allowed = self.admin.address_allowed(req)
        response = self.json({"admin": {"allowed": allowed, "password": allowed and self.admin.password_required,
                                        "active": allowed and not self.admin.password_required}})
        response.headers.append(header)
        return response

    def admin_archive(self, req, q):
        data = self.body(req)
        self.require_admin(req)
        name = valid_channel(data.get("channel"))
        archived = data.get("archived")
        if not isinstance(archived, bool):
            raise ApiError(400, "archived must be true or false")
        if not name:
            raise ApiError(400, "posts to no channel can't be archived")
        if name not in self.store.channel_counts() and name != self.cfg.nets_channel:
            raise ApiError(404, "there is no channel #%s" % name)
        self.store.set_archived(name, archived, self.state.now())
        self.audit(req, "#%s %s by an admin" % (name, "archived" if archived else "unarchived"))
        self.state.channels_changed()
        return self.json({"channel": name, "archived": archived, "all_archived": self.store.archived_channels()})

    def purge_counts(self, name):
        """``name``: a channel, "" for posts to no channel, None for all."""
        counts = self.store.purge_counts(name, self.state.now(), self.cfg.window_size,
                                         self.cfg.purge_min_age_days * 86400)
        counts.update(channel=name, all=name is None, window_size=self.cfg.window_size,
                      min_age_days=self.cfg.purge_min_age_days)
        return counts

    def admin_purge(self, req, q):
        """GET ?channel= (or ?all=1): what a purge would delete. POST
        {"channel" or "all": true, "expect"}: delete it, if "expect" still
        equals the purgeable count (the confirmation)."""
        if req.method == "GET":
            self.require_admin(req)
            return self.json(self.purge_counts(None if q.get("all") == "1" else valid_channel(q.get("channel", ""))))
        data = self.body(req)
        self.require_admin(req)
        if data.get("all") is True:
            name, where = None, "all channels"
        else:
            name = valid_channel(data.get("channel"))
            where = "#" + name if name else "posts to no channel"
        expect = data.get("expect")
        if isinstance(expect, bool) or not isinstance(expect, int):
            raise ApiError(400, "expect must be the number of messages you confirmed")
        counts = self.purge_counts(name)
        if not counts["purgeable"]:
            raise ApiError(400, "nothing in %s can be purged" % where)
        if counts["purgeable"] != expect:
            response = self.json({"error": "the count changed to %d; check it and confirm again"
                                  % counts["purgeable"], "counts": counts}, status=409)
            return response
        purged = self.store.purge(name, self.state.now(), self.cfg.window_size, self.cfg.purge_min_age_days * 86400)
        self.audit(req, "%d old message(s) purged from %s by an admin" % (purged, where))
        self.state.channels_changed(purged=name, purged_all=name is None)
        return self.json({"purged": purged, "counts": self.purge_counts(name)})

    def admin_banner(self, req, q):
        data = self.body(req)
        self.require_admin(req)
        text = data.get("text")
        if not isinstance(text, str):
            raise ApiError(400, "the banner must be text")
        text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
        if len(text) > BANNER_MAX:
            raise ApiError(400, "the banner is limited to %d characters" % BANNER_MAX)
        if any(ord(c) < 32 and c != "\n" for c in text):
            raise ApiError(400, "the banner can't contain control characters")
        banner = self.state.set_banner(text)
        self.audit(req, "banner %s by an admin" % ("changed" if text else "cleared"))
        return self.json({"banner": banner})

    def admin_image(self, req, q):
        """{"name", "delete": true}: remove a posted image. The message that
        links it stays; the picture is gone and can't be posted again."""
        data = self.body(req)
        self.require_admin(req)
        name = data.get("name")
        if not isinstance(name, str) or not images.NAME.match(name) or data.get("delete") is not True:
            raise ApiError(400, 'send {"name": "<image name>", "delete": true}')
        if not self.store.delete_image(name):
            raise ApiError(404, "there is no such image")
        images.remove(image_dir(self.cfg), name)
        self.audit(req, "image %s removed by an admin" % name)
        self.state.hub.publish("image", {"name": name, "deleted": True})
        return self.json({"name": name, "deleted": True})


# -- validation and formatting ------------------------------------------------------


def same_origin(req):
    """False for a request a page on another site made (its Origin is not
    this host); requests without an Origin (curl, old browsers) pass."""
    origin = req.header("origin")
    if not origin:
        return True
    return urlsplit(origin).netloc.lower() == req.header("host").lower()


def split_from(text):
    """("rest of the query", [call signs]) for from:CALL filters."""
    calls = []
    for m in FROM.finditer(text):
        calls.append(valid_call_sign(m.group(1)))
    return FROM.sub(" ", text).strip(), calls


def read_mark(read, channel):
    return seq_of(read.get("channels", {}).get(channel, read.get("default")))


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
