# MeshChat-compatible server for Linux hosts -- CGI API and web UI.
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

"""The actions of /cgi-bin/meshchat, mirroring the Lua dispatch chain; this
server's UI at /meshchat/ with its JSON API at /api/ (webapi.py); and, only
when classic_ui is on, the stock UI at /meshchat/classic/, unchanged."""

from __future__ import annotations

import asyncio
import collections
import email.utils
import gzip
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from urllib.parse import parse_qsl

from . import SERVER_VERSION, discovery, events, files, images, protocol, render
from .config import file_dir, image_dir
from .http import Response, StreamResponse

log = logging.getLogger("meshchat.api")

_HEX_ID = re.compile(rb"[0-9A-Fa-f]+\Z")
_UI_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_FIELD_BREAKS = re.compile(rb"[\t\r\n]")
_COMPRESSIBLE = ("text/", "application/javascript", "application/json")

_OK_JSON = b'{"status":200, "response":"OK"}\n'


class Window:
    """The sync window and everything derived from it."""

    __slots__ = ("lines", "body", "md5", "version")

    def __init__(self, lines):
        self.lines = lines
        self.body = protocol.join_lines(lines)
        self.md5 = protocol.md5_hex(self.body)
        self.version = protocol.version_string(protocol.messages_version(lines))


class State:
    """Live state shared by the API, the UI's event stream and the sync loop."""

    WINDOW_MAX_AGE = 5  # seconds; the window also depends on the clock
    USERS_ACTIVE = 240  # the stock UI's presence rules, in seconds
    USERS_IDLE = 120
    HEALTH_STALE = 120  # seconds without a good sync before /api/health says degraded
    _DEBOUNCE = {"users": 5.0, "status": 1.0}

    def __init__(self, cfg, store, clock=time.time):
        self.cfg = cfg
        self.store = store
        self.clock = clock
        self.sync_status = {}  # node -> epoch of last good sync
        self.services = []  # MeshChat services last discovered, for meshchat_nodes
        self.remote_files = {}  # "name:port" -> that peer's shared files
        self.peers = {}  # "name:port" -> this server's view of that peer, for the UI
        self.discovery = {"configured": bool(cfg.discovery_host)}
        self.events = collections.deque(maxlen=100)  # recent sync and discovery changes
        self.hub = events.EventHub()
        self.started = int(clock())
        self._window = None
        self._window_time = 0.0
        self._published_seq = store.latest_seq()
        self._pending = set()
        self._last_sent = {}

    def now(self):
        return int(self.clock())

    def window(self):
        now = self.clock()
        if self._window is None or now - self._window_time > self.WINDOW_MAX_AGE or now < self._window_time:
            self._window = Window(self.store.window(int(now), self.cfg.window_size))
            self._window_time = now
        return self._window

    def add_lines(self, lines, source):
        inserted = self.store.add_lines(lines, source, self.now())
        if inserted:
            self._window = None
            self._publish_messages()
            unarchived = self.store.unarchive_for(inserted, self.now())
            for name in unarchived:
                text = "#%s unarchived: a new message arrived" % name
                log.info(text)
                self.log_event("info", text)
            if unarchived:
                self.channels_changed()
        return inserted

    # -- this server's own settings ------------------------------------------

    def channels_changed(self, purged=None, purged_all=False):
        """Archive state changed, or channel ``purged`` (every channel if
        ``purged_all``) lost messages: open UIs refetch."""
        self.hub.publish("channels", {"archived": self.store.archived_channels(), "purged": purged,
                                      "purged_all": purged_all})

    def banner(self):
        try:
            data = json.loads(self.store.get_meta("banner") or "{}")
        except ValueError:
            data = {}
        text = data.get("text") or ""
        return {"text": text, "html": render.message_html(text) if text else "", "epoch": data.get("epoch")}

    def set_banner(self, text):
        self.store.set_meta("banner", json.dumps({"text": text, "epoch": self.now()}))
        banner = self.banner()
        self.hub.publish("banner", banner)
        return banner

    # -- events for the UI --------------------------------------------------

    def _publish_messages(self):
        latest = self.store.latest_seq()
        if self.hub.subscribers:
            rows = self.store.ui_after(self._published_seq, 1001)
            if len(rows) > 1000:
                self.hub.publish("reset", {})
            else:
                for row in rows:
                    self.hub.publish("message", render.ui_message(row), row["seq"])
            self.status_changed()
        self._published_seq = latest

    def users_changed(self):
        self._schedule("users")

    def status_changed(self):
        self._schedule("status")

    def _schedule(self, kind):
        if kind in self._pending or not self.hub.subscribers:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._pending.add(kind)
        loop.call_later(self._DEBOUNCE[kind], self._flush, kind)

    def _flush(self, kind):
        self._pending.discard(kind)
        data = self.users_payload() if kind == "users" else self.status_summary()
        key = json.dumps(data, sort_keys=True)
        if self._last_sent.get(kind) != key:
            self._last_sent[kind] = key
            self.hub.publish(kind, data)

    def log_event(self, level, text, node=None):
        self.events.appendleft({"epoch": self.now(), "level": level, "text": text, "node": node})
        self.status_changed()

    # -- views shared by the JSON API and the stream --------------------------

    def users_payload(self):
        now = self.now()
        lines = self.store.local_user_lines() + self.store.remote_user_lines()
        users = []
        for user in (protocol.parse_ui_user(line) for line in lines):
            entry = render.ui_user(user, now, self.USERS_ACTIVE, self.USERS_IDLE) if user else None
            if entry:
                users.append(entry)
        users.sort(key=lambda u: u["epoch"], reverse=True)
        return {"server_time": now, "active_seconds": self.USERS_ACTIVE, "idle_seconds": self.USERS_IDLE,
                "users": users}

    def peer_list(self):
        return sorted(self.peers.values(), key=lambda p: (p["node"], p["port"]))

    def status_summary(self):
        peers = self.peer_list()
        # synced: per peer, every message up to this seq is on it (the versions
        # matched while it was this server's newest), for the UI's ticks.
        return {"in_sync": sum(1 for p in peers if p.get("version_match") and not p.get("error")),
                "peers": len(peers), "discovery_ok": self.discovery.get("ok"),
                "version": self.window().version, "latest_seq": self.store.latest_seq(),
                "synced": [{"node": p["node"], "seq": p.get("matched_seq") or 0} for p in peers]}

    def health(self):
        """For monitors such as Uptime Kuma: healthy when the database
        answers, discovery is reachable (or not configured), and every peer
        answers and has had the same messages_version as this server within
        the last HEALTH_STALE seconds. (Right after a new message the
        versions differ for a cycle; that alone is not a problem.)"""
        problems = []
        try:
            self.store.db.execute("SELECT COUNT(*) FROM meta").fetchone()
            db_ok = True
        except sqlite3.Error as e:
            db_ok = False
            problems.append("database: %s" % e)
        reachable = self.discovery.get("ok") if self.discovery.get("configured") else None
        if reachable is False:
            problems.append("discovery unreachable: %s" % (self.discovery.get("error") or "no answer"))
        now = self.now()
        stale = max(self.HEALTH_STALE, 6 * self.cfg.poll_interval)
        peers = self.peer_list()
        in_sync = sum(1 for p in peers if not p.get("error") and p.get("last_match") and now - p["last_match"] <= stale)
        if not peers:
            problems.append("no peers to sync with")
        elif in_sync < len(peers):
            problems.append("%d of %d peers not in sync" % (len(peers) - in_sync, len(peers)))
        last = max((p["last_sync"] for p in peers if p.get("last_sync")), default=None)
        return {"status": "degraded" if problems else "ok", "problems": problems, "db_ok": db_ok,
                "discovery": {"configured": bool(self.discovery.get("configured")), "reachable": reachable},
                "peers": {"in_sync": in_sync, "total": len(peers)},
                "last_sync_age": now - last if last is not None else None,
                "server_time": now, "version": SERVER_VERSION}

    def status_full(self):
        window = self.window()
        return dict(self.status_summary(), **{
            "server_time": self.now(), "started": self.started,
            "zone": self.cfg.zone, "node": self.cfg.node, "platform": self.cfg.platform,
            "app_version": self.cfg.app_version, "server_version": SERVER_VERSION,
            "peer_list": self.peer_list(), "discovery": self.discovery,
            "sync_count": len(self.sync_status),
            "sync_status": sorted(({"node": n, "epoch": e} for n, e in self.sync_status.items()),
                                  key=lambda s: s["epoch"], reverse=True),
            "window_size": len(window.lines), "messages_stored": self.store.message_count(),
            "messages_shown": self.store.ui_count(), "search": self.store.fts or "like",
            "stream_clients": self.hub.subscribers, "events": list(self.events),
            "images": {"uploads": self.cfg.images, "count": self.store.image_count(), "bytes": self.store.image_bytes(),
                       "limit": self.cfg.image_total_mb * 1024 * 1024},
        })


class Api:
    def __init__(self, cfg, store, state):
        self.cfg = cfg
        self.store = store
        self.state = state
        self.node = cfg.node.encode()
        self.platform = cfg.platform.encode()
        self._static_cache = {}
        from .webapi import WebApi  # it builds on this class's helpers
        self.web = WebApi(cfg, store, state, self)
        self._actions = {
            "messages": self.messages,
            "config": self.config,
            "send_message": self.send_message,
            "sync_status": self.sync_status,
            "messages_raw": self.messages_raw,
            "messages_md5": self.messages_md5,
            "messages_download": self.messages_download,
            "users_raw": self.users_raw,
            "users": self.users,
            "local_files_raw": self.local_files_raw,
            "file_download": self.file_download,
            "files": self.files,
            "delete_file": self.delete_file,
            "messages_version": self.messages_version,
            "messages_version_ui": self.messages_version_ui,
            "hosts": self.hosts,
            "hosts_raw": self.hosts_raw,
            "upload_file": self.upload_file,
            "meshchat_nodes": self.meshchat_nodes,
            "action_log": self.action_log,
        }

    # -- routing ----------------------------------------------------------

    async def handle(self, req):
        if req.method not in ("GET", "HEAD", "POST"):
            return Response(405, [("Allow", "GET, HEAD, POST"), ("Content-type", "text/plain")], b"method not allowed\n")
        path = req.path
        if path == "/cgi-bin/meshchat":
            return self.cgi(req)
        if path.startswith("/api/"):
            return await self.web.handle(req)
        if req.method == "POST":
            return Response(405, [("Allow", "GET, HEAD"), ("Content-type", "text/plain")], b"method not allowed\n")
        # The node health-checks http://<host>:<port>/meshchat and needs a 2xx
        # without a redirect, so both spellings serve the page directly. Its
        # asset URLs are absolute, so it works at either.
        if path in ("/meshchat", "/meshchat/"):
            return self.static(req, self.cfg.app_dir, "index.html", _APP_HEADERS)
        if path == "/meshchat/alert.mp3":
            return self.static(req, self.cfg.ui_dir, "alert.mp3")
        if path.startswith(images.PATH):
            return self.image(req, path[len(images.PATH):])
        if path == "/meshchat/classic" or path.startswith("/meshchat/classic/"):
            return self.classic(req, path[len("/meshchat/classic/"):])
        if path.startswith("/meshchat/"):
            return self.static(req, self.cfg.app_dir, path[len("/meshchat/"):], _APP_HEADERS)
        if path == "/":
            return Response(302, [("Location", "/meshchat/"), ("Content-type", "text/plain")], b"/meshchat/\n")
        return self.not_found()

    def body_limits(self):
        """Request bodies allowed beyond the HTTP server's usual limit."""
        limits = {"/api/upload": self.cfg.image_max_kb * 1024}
        if self.cfg.files:
            limits["/api/files"] = self.cfg.file_max_mb * 1024 * 1024
        return limits

    def image(self, req, filename):
        """A posted image. Its name is a hash of its bytes, so it never changes."""
        name, dot, ext = filename.partition(".")
        record = self.store.image(name) if images.NAME.match(name) and dot and ext == "jpg" else None
        if record is None or record["deleted"]:
            return self.not_found()
        try:
            with open(os.path.join(image_dir(self.cfg), name + ".jpg"), "rb") as f:
                data = f.read()
        except OSError:
            return self.not_found()
        return Response(200, [("Content-type", "image/jpeg"), ("Cache-Control", "public, max-age=31536000, immutable"),
                              ("X-Content-Type-Options", "nosniff"),
                              ("Content-Security-Policy", "default-src 'none'; sandbox")], data)

    def classic(self, req, name):
        """The stock UI, unchanged. It inserts peer data into the page as HTML
        (stored XSS), so it is off unless classic_ui is set."""
        if not self.cfg.classic_ui:
            return Response(404, [("Content-type", "text/plain")],
                            b"The classic MeshChat UI is disabled on this server (classic_ui = no).\n")
        if req.path == "/meshchat/classic":
            return Response(301, [("Location", "/meshchat/classic/"), ("Content-type", "text/plain")],
                            b"/meshchat/classic/\n")
        return self.static(req, self.cfg.ui_dir, name or "index.html")

    def params(self, req):
        """luci.http formvalue(): query string and urlencoded POST body, raw bytes.
        A repeated key keeps its first value."""
        params = {}
        sources = [req.query]
        content_type = req.header("content-type").lower()
        if req.method == "POST" and req.body and "application/x-www-form-urlencoded" in content_type:
            sources.append(req.body.decode("latin-1"))
        for source in sources:
            for key, value in parse_qsl(source, keep_blank_values=True, encoding="latin-1"):
                if key and key not in params:
                    params[key] = value.encode("latin-1")
        return params

    def cgi(self, req):
        params = self.params(req)
        action = params.get("action", b"").decode("latin-1")
        if req.body_too_large and action != "upload_file":
            return Response(413, [("Content-type", "text/plain")], b"request too large\n", close=True)
        handler = self._actions.get(action)
        if handler is None:
            return self.error("error no action")
        return handler(req, params)

    # -- response helpers -------------------------------------------------

    @staticmethod
    def text(body, extra=()):
        return Response(200, [("Content-type", "text/plain")] + list(extra), body)

    @staticmethod
    def json(value, req=None):
        body = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = [("Content-type", "application/json")]
        if req is not None and "gzip" in req.header("accept-encoding"):
            body = gzip.compress(body, 6)
            headers.append(("Content-Encoding", "gzip"))
        return Response(200, headers, body)

    @staticmethod
    def raw_with_md5(body, extra=()):
        # Peers keep the body only if this header equals md5sum of the bytes
        # they saved, so it is computed over exactly what is sent.
        return Response(200, [("Content-MD5", protocol.md5_hex(body)), ("Content-type", "text/plain")]
                        + list(extra), body)

    def error(self, message):
        return self.text(message.encode() + b"\n")

    # -- users ------------------------------------------------------------

    def touch_local_user(self, params):
        """The users_local rewrite in messages() / messages_version_ui()."""
        call_sign = _field(params.get("call_sign"))
        user_id = _field(params.get("id"))
        if not call_sign or user_id is None:
            return
        now = self.state.now()
        epoch = str(now).encode()
        client_epoch = params.get("epoch", b"").strip()
        number = protocol.lua_tonumber(client_epoch)
        if number is not None and number > now:
            epoch = client_epoch
        self.store.set_local_user(call_sign, protocol.users_line(call_sign, user_id, self.node, epoch, self.platform))
        self.state.users_changed()

    # -- actions ----------------------------------------------------------

    def config(self, req, params):
        return self.json({
            "version": self.cfg.app_version,
            "protocol_verison": "1.02",  # sic, as the Lua API spells it
            "node": self.cfg.node,
            "zone": self.cfg.zone,
            "default_channel": self.cfg.default_channel,
            "debug": 0,
            # Not in the Lua API; shared.js reads it and falls back to "node".
            "platform": self.cfg.platform,
        })

    def send_message(self, req, params):
        message = params.get("message")
        call_sign = _field(params.get("call_sign"))
        if message is None or not call_sign:
            return self.json({"status": 500, "response": "message and call_sign are required"})
        msg_id = params.get("id") or secrets.token_hex(4).encode()
        if not _HEX_ID.match(msg_id):
            return self.json({"status": 500, "response": "id must be hexadecimal"})
        now = self.state.now()
        epoch = str(now).encode()
        client_epoch = params.get("epoch", b"").strip()
        number = protocol.lua_tonumber(client_epoch)
        if number is not None and number > now:
            epoch = client_epoch
        line = protocol.format_line(msg_id, epoch, protocol.escape_message(message), call_sign,
                                    self.node, self.platform, _field(params.get("channel")) or b"")
        if self.store.has_id(msg_id.decode("ascii")):
            return Response(200, [("Content-type", "application/json")], _OK_JSON)
        if not self.state.add_lines([line], "local"):
            # The Lua trim would silently drop it (epoch 30+ days ahead).
            return self.json({"status": 500, "response": "message epoch is too far in the future"})
        log.info("message %s from %s posted locally", msg_id.decode("ascii"), call_sign.decode("utf-8", "replace"))
        return Response(200, [("Content-type", "application/json")], _OK_JSON)

    def messages(self, req, params):
        if protocol.lua_tonumber(params.get("epoch")) is not None and params.get("call_sign") is not None:
            self.touch_local_user(params)
        out = [m for m in (protocol.parse_ui_message(line) for line in self.state.window().lines) if m]
        out.sort(key=lambda m: m["epoch"] if m["epoch"] is not None else 0, reverse=True)
        return self.json(out, req)

    def sync_status(self, req, params):
        status = [{"node": node, "epoch": epoch} for node, epoch in self.state.sync_status.items()]
        status.sort(key=lambda s: s["epoch"], reverse=True)
        return self.json(status)

    def messages_raw(self, req, params):
        return self.raw_with_md5(self.state.window().body)

    def messages_md5(self, req, params):
        return self.text(self.state.window().md5.encode() + b"\n")

    def messages_download(self, req, params):
        return self.raw_with_md5(self.state.window().body,
                                 [("Content-Disposition", "attachment; filename=messages.txt;")])

    def users_raw(self, req, params):
        return self.raw_with_md5(protocol.join_lines(self.store.local_user_lines()))

    def users(self, req, params):
        lines = self.store.local_user_lines() + self.store.remote_user_lines()
        out = [u for u in (protocol.parse_ui_user(line) for line in lines) if u]
        out.sort(key=lambda u: u["epoch"] if u["epoch"] is not None else 0, reverse=True)
        return self.json(out)

    # File sharing ([files] sharing). Uploads and deletes go through /api/files.

    def file_list(self):
        """Files here and on the peers currently in the zone."""
        cfg = self.cfg
        here = "%s:%d" % (cfg.node, cfg.port)
        out = [dict(f, node=here, platform=cfg.platform, local=1) for f in files.listing(file_dir(cfg))]
        for peer, entries in self.state.remote_files.items():
            if peer in self.state.peers:
                out += [dict(f, local=0) for f in entries]
        out.sort(key=lambda f: f["epoch"], reverse=True)
        return out

    def file_stats(self):
        return files.stats(file_dir(self.cfg), self.cfg.file_total_mb * 1024 * 1024)

    def local_files_raw(self, req, params):
        if self.cfg.files:
            return self.raw_with_md5(files.raw_lines(file_dir(self.cfg), self.cfg.node, self.cfg.port, self.cfg.platform))
        return self.raw_with_md5(b"")

    def file_download(self, req, params):
        if self.cfg.files:
            name = params.get("file", b"").decode("utf-8", "replace")
            path = files.find(file_dir(self.cfg), name)
            if path:
                size = os.path.getsize(path)
                return StreamResponse(200, [
                    ("Content-type", "application/octet-stream"), ("Content-Length", str(size)),
                    ("Content-Disposition", files.disposition(name)), ("X-Content-Type-Options", "nosniff"),
                    ("Content-Security-Policy", "default-src 'none'; sandbox")], files.chunks(path))
        return self.error("no file")

    def delete_file(self, req, params):
        return self.error("no file")

    def files(self, req, params):
        if self.cfg.files:
            return self.json({"stats": self.file_stats(), "files": self.file_list()})
        stats = {"total": 0, "used": 0, "files": 0, "files_free": 0, "allowed": 0}
        return self.json({"stats": stats, "files": []})

    def upload_file(self, req, params):
        response = self.json({"status": 500, "response": "Upload files from the Files page" if self.cfg.files else
                              "File sharing is disabled on this server"})
        response.close = req.body_too_large
        return response

    def messages_version(self, req, params):
        body = self.state.window().version.encode()
        if self.cfg.version_newline:
            body += b"\n"
        return self.text(body)

    def messages_version_ui(self, req, params):
        self.touch_local_user(params)
        return Response(200, [("Content-type", "application/json")],
                        b'{"messages_version":' + self.state.window().version.encode() + b"}\n")

    def hosts(self, req, params):
        # The node lists its own DHCP leases here; this host hands out none.
        return self.json([])

    def hosts_raw(self, req, params):
        return Response(200, [("Content-type", "application/json")], b"")

    def meshchat_nodes(self, req, params):
        # As upstream: every service in the named zone, this host included.
        zone = params.get("zone_name")
        if zone is None:
            return self.text(b"")
        nodes = discovery.zone_nodes(self.state.services, zone)
        return self.text(protocol.join_lines([("%s\t%s" % node).encode("utf-8") for node in nodes]))

    def action_log(self, req, params):
        return Response(200, [("Content-type", "application/json")], b"[]\n")

    # -- static UI --------------------------------------------------------

    def static(self, req, directory, name, extra=()):
        if not _UI_FILE.match(name):
            return self.not_found()
        path = os.path.join(directory, name)
        try:
            st = os.stat(path)
        except OSError:
            return self.not_found()
        key = (path, st.st_mtime_ns, st.st_size)
        cached = self._static_cache.get(path)
        if cached is None or cached[0] != key:
            with open(path, "rb") as f:
                data = f.read()
            content_type = _content_type(name)
            packed = gzip.compress(data, 9) if content_type.startswith(_COMPRESSIBLE) else None
            cached = (key, data, packed, content_type, email.utils.formatdate(st.st_mtime, usegmt=True))
            self._static_cache[path] = cached
        _key, data, packed, content_type, modified = cached
        headers = [("Content-type", content_type), ("Last-Modified", modified),
                   ("Cache-Control", "no-cache"), ("Vary", "Accept-Encoding")] + list(extra)
        if req.header("if-modified-since") == modified:
            return Response(304, headers, b"")
        if packed is not None and "gzip" in req.header("accept-encoding"):
            return Response(200, headers + [("Content-Encoding", "gzip")], packed)
        return Response(200, headers, data)

    @staticmethod
    def not_found():
        return Response(404, [("Content-type", "text/plain")], b"Not Found\n")


def _field(value):
    """A value going into a tab-separated line: tabs and line breaks would
    corrupt the line on every peer, so they become spaces."""
    if value is None:
        return None
    return _FIELD_BREAKS.sub(b" ", value)


_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mp3": "audio/mpeg",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".svg": "image/svg+xml",
    ".webmanifest": "application/manifest+json",
    ".json": "application/json",
}

# This server's UI: nothing but its own files may run or load, so even a
# rendering bug could not pull in script from a message.
_APP_HEADERS = (
    ("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:;"
                                " media-src 'self'; connect-src 'self'; manifest-src 'self'; worker-src 'none';"
                                " object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
)


def _content_type(name):
    return _CONTENT_TYPES.get(os.path.splitext(name)[1].lower(), "application/octet-stream")
