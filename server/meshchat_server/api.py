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

"""The actions of /cgi-bin/meshchat, mirroring the Lua dispatch chain, plus
the stock web UI served from the upstream directory unchanged."""

from __future__ import annotations

import email.utils
import gzip
import json
import logging
import os
import re
import secrets
import time
from urllib.parse import parse_qsl

from . import discovery, protocol
from .http import Response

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
    """Live state shared by the API and the sync loop."""

    WINDOW_MAX_AGE = 5  # seconds; the window also depends on the clock

    def __init__(self, cfg, store, clock=time.time):
        self.cfg = cfg
        self.store = store
        self.clock = clock
        self.sync_status = {}  # node -> epoch of last good sync
        self.services = []  # MeshChat services last discovered, for meshchat_nodes
        self._window = None
        self._window_time = 0.0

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
        return inserted


class Api:
    def __init__(self, cfg, store, state):
        self.cfg = cfg
        self.store = store
        self.state = state
        self.node = cfg.node.encode()
        self.platform = cfg.platform.encode()
        self._static_cache = {}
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
        if req.method == "POST":
            return Response(405, [("Allow", "GET, HEAD"), ("Content-type", "text/plain")], b"method not allowed\n")
        # The node health-checks http://<host>:<port>/meshchat and needs a 2xx
        # without a redirect, so both spellings serve the page directly.
        if path in ("/meshchat", "/meshchat/"):
            return self.static(req, "index.html")
        if path.startswith("/meshchat/"):
            return self.static(req, path[len("/meshchat/"):])
        if path == "/":
            return Response(302, [("Location", "/meshchat/"), ("Content-type", "text/plain")], b"/meshchat/\n")
        # Served at /meshchat (no slash), index.html's relative asset URLs
        # resolve against "/", so UI files are reachable there as well.
        return self.static(req, path[1:])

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

    # File sharing is disabled: no local files, uploads rejected.

    def local_files_raw(self, req, params):
        return self.raw_with_md5(b"")

    def file_download(self, req, params):
        return self.error("no file")

    def delete_file(self, req, params):
        return self.error("no file")

    def files(self, req, params):
        stats = {"total": 0, "used": 0, "files": 0, "files_free": 0, "allowed": 0}
        return self.json({"stats": stats, "files": []})

    def upload_file(self, req, params):
        response = self.json({"status": 500, "response": "File sharing is disabled on this server"})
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

    def static(self, req, name):
        if not _UI_FILE.match(name):
            return self.not_found()
        path = os.path.join(self.cfg.ui_dir, name)
        try:
            st = os.stat(path)
        except OSError:
            return self.not_found()
        key = (path, st.st_mtime_ns, st.st_size)
        cached = self._static_cache.get(name)
        if cached is None or cached[0] != key:
            with open(path, "rb") as f:
                data = f.read()
            content_type = _content_type(name)
            packed = gzip.compress(data, 9) if content_type.startswith(_COMPRESSIBLE) else None
            cached = (key, data, packed, content_type, email.utils.formatdate(st.st_mtime, usegmt=True))
            self._static_cache[name] = cached
        _key, data, packed, content_type, modified = cached
        headers = [("Content-type", content_type), ("Last-Modified", modified),
                   ("Cache-Control", "no-cache"), ("Vary", "Accept-Encoding")]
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
}


def _content_type(name):
    return _CONTENT_TYPES.get(os.path.splitext(name)[1].lower(), "application/octet-stream")
