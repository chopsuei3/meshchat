# MeshChat-compatible server for Linux hosts -- peer discovery and sync loop.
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

"""The meshchatsync loop, pulling from every MeshChat node in the zone.

Per peer and per cycle, as upstream: users_raw, then messages_version, then
messages_raw only when the versions differ. Differences from upstream:

* The node list comes from the discovery node's own sysinfo.json service
  list (AREDN firmware, not the MeshChat package; this host has no
  /var/run/arednlink/services), matched as upstream node_list() matches that
  directory (see discovery.py), every discovery_interval. If the node cannot
  be reached or gives a broken answer, the last known list stays in use,
  across restarts too, and discovery is retried; only a real answer can
  change it.
* Peers' file lists (local_files_raw) are fetched once a minute, and only
  when [files] sharing is on.
* The remote version is compared with surrounding whitespace stripped. The
  Lua loop compares the body including its trailing newline, so it never
  matches and always downloads messages_raw.
* If a peer refuses the connection or times out on users_raw, its remaining
  requests are skipped for that cycle instead of each timing out in turn.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from urllib.parse import quote

from . import discovery, files, protocol
from .config import discovery_address
from .http import ConnectFailed, HttpClientError, http_get

log = logging.getLogger("meshchat.sync")

_LOCAL_MESH = ".local.mesh"
_SAVED_SERVICES = "discovery_services"  # meta row: the last good service list


def base_name(name):
    name = name.lower()
    return name[: -len(_LOCAL_MESH)] if name.endswith(_LOCAL_MESH) else name


class Peer:
    __slots__ = ("name", "port", "platform", "host")

    def __init__(self, name, port, domain_suffix):
        self.name = name.lower()
        self.port = str(port)
        self.platform = protocol.platform_for_port(self.port)
        # A bare AREDN host name resolves on a node but not necessarily on a
        # Linux box, so it gets the mesh domain appended.
        self.host = self.name if "." in self.name or not domain_suffix else self.name + domain_suffix

    def __repr__(self):
        return "%s:%s" % (self.name, self.port)


class Syncer:
    def __init__(self, cfg, state, clock=None):
        self.cfg = cfg
        self.state = state
        self.clock = clock or state.now
        self.discovered = []
        self.non_meshchat_until = {}
        self._next_discovery = 0
        self._next_files = {}
        self._peer_ok = {}
        self._discovery_ok = None
        self._self_name = base_name(cfg.node)
        self._discovery_addr = discovery_address(cfg.discovery_host) if cfg.discovery_host else None
        self._sysinfo_path = None
        self._saved_services = None
        if state is not None:
            self._restore()

    # -- discovery --------------------------------------------------------

    def node_list(self):
        peers, seen = [], set()
        extras = [Peer(host, port, "") for host, port in self.cfg.extra_nodes]
        for peer in self.discovered + extras:
            # "kn6skp-hap" from discovery and "kn6skp-hap.local.mesh" from
            # extra_nodes are the same peer; poll it once.
            key = (base_name(peer.name), peer.port)
            if key not in seen and base_name(peer.name) != self._self_name:
                seen.add(key)
                peers.append(peer)
        return peers

    async def discover(self):
        if not self._discovery_addr or self.clock() < self._next_discovery:
            return
        self._next_discovery = self.clock() + self.cfg.discovery_interval
        host, port = self._discovery_addr
        paths = sorted(discovery.SYSINFO_PATHS, key=lambda p: p != self._sysinfo_path)
        problems = []
        for path in paths:
            url = "http://%s:%s%s" % (host, port, path)
            # Only a node that cannot be reached at all ends the round; any
            # other bad answer (404, redirect, empty or non-JSON body, stall)
            # moves on to the next path.
            try:
                result = await self._get(host, port, path)
            except ConnectFailed as e:
                return self._discovery_failed("%s: %s" % (url, e))
            except HttpClientError as e:
                problems.append("%s: %s" % (path, e))
                continue
            if result.status != 200:
                location = result.header("Location")
                problems.append("%s: HTTP %d%s" % (path, result.status, " to " + location if location else ""))
                continue
            try:
                services = discovery.parse_services(result.body)
            except discovery.SysinfoError as e:
                problems.append("%s: %s" % (path, e))
                continue
            if self._sysinfo_path not in (None, path):
                log.info("discovery: %s answers now, not %s", path, self._sysinfo_path)
            self._sysinfo_path = path
            self._discovery_state(True, "discovery via %s ok" % url)
            self._use_services(services)
            if services != self._saved_services:
                self.state.store.set_meta(_SAVED_SERVICES, json.dumps(
                    {"time": int(self.clock()), "url": url, "services": services}))
                self._saved_services = services
            self._discovery_status(ok=True, url=url, error=None, last_ok=int(self.clock()),
                                   services=len(services), zone_nodes=len(self.discovered))
            return
        self._discovery_failed("http://%s:%s gave no services list: %s" % (host, port, "; ".join(problems)))

    def _discovery_failed(self, reason):
        self._discovery_state(False, "discovery failed (%s); keeping the last known peers (%s), retrying every %ds"
                              % (reason, ", ".join(repr(p) for p in self.node_list()) or "none",
                                 self.cfg.discovery_interval))
        self._discovery_status(ok=False, error=reason)

    def _discovery_status(self, **fields):
        """What the status page shows about discovery."""
        host, port = self._discovery_addr
        self.state.discovery.update(configured=True, host=host, port=port, path=self._sysinfo_path,
                                    last_attempt=int(self.clock()), **fields)
        self.state.status_changed()

    def _use_services(self, services, origin=""):
        self.state.services = services
        before = {repr(p) for p in self.discovered}
        zone = self.cfg.zone.encode("utf-8")
        self.discovered = [Peer(host, port, self.cfg.domain_suffix) for host, port in discovery.zone_nodes(services, zone)]
        after = {repr(p) for p in self.discovered}
        if before != after or origin:
            log.info("zone %r nodes%s: %s (syncing with: %s)", self.cfg.zone, origin,
                     ", ".join(sorted(after)) or "none",
                     ", ".join(repr(p) for p in self.node_list()) or "none")

    def _restore(self):
        """Start from the last good node list, so a restart while the
        discovery node is down does not leave the server without peers."""
        raw = self.state.store.get_meta(_SAVED_SERVICES)
        if not raw:
            return
        try:
            saved = json.loads(raw)
            services = [tuple(s) for s in saved["services"]]
            if not all(len(s) == 3 and all(isinstance(v, str) for v in s) for s in services):
                raise ValueError("malformed entry")
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(saved["time"]))
        except (ValueError, KeyError, TypeError) as e:
            log.warning("ignoring the saved zone node list: %s", e)
            return
        self._saved_services = services
        self._use_services(services, " (saved from discovery at %s)" % when)

    def _discovery_state(self, ok, message):
        if ok != self._discovery_ok:
            (log.info if ok else log.warning)(message)
            self.state.log_event("info" if ok else "warning", message)
        self._discovery_ok = ok

    # -- sync -------------------------------------------------------------

    async def run(self):
        while True:
            try:
                await self.cycle()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("sync cycle failed")
            await asyncio.sleep(self.cfg.poll_interval)

    async def cycle(self):
        await self.discover()
        synced = {}
        peers = self.node_list()
        for peer in peers:
            try:
                await self.sync_peer(peer, synced)
            except HttpClientError as e:
                self._peer_state(peer, False, str(e))
                self._record(peer, error=str(e))
        # log_status(): this cycle's entries over the earlier ones
        self.state.sync_status.update(synced)
        current = {repr(p) for p in peers}
        for key in [k for k in self.state.peers if k not in current]:
            del self.state.peers[key]
        self.state.status_changed()

    def _record(self, peer, **fields):
        """This server's view of a peer, for the status page."""
        entry = self.state.peers.setdefault(repr(peer), {
            "node": peer.name, "host": peer.host, "port": peer.port, "platform": peer.platform,
            "last_sync": None, "last_match": None, "matched_seq": None, "remote_version": None, "version_match": None, "error": None})
        entry.update(last_attempt=int(self.clock()), **fields)

    async def sync_peer(self, peer, synced):
        if self.non_meshchat_until.get(peer.name, 0) > self.clock():
            return

        target = "/cgi-bin/meshchat?action=users_raw&platform=%s&node=%s" % (
            quote(self.cfg.platform, safe=""), quote(self.cfg.node, safe=""))
        try:
            result = await self._get(peer.host, peer.port, target)
        except ConnectFailed as e:
            self._peer_state(peer, False, str(e))
            self._record(peer, error=str(e))
            return
        if result.status == 404:
            self.non_meshchat_until[peer.name] = self.clock() + self.cfg.non_meshchat_poll_interval
            log.info("%r answered 404, not MeshChat; next try in %ds", peer, self.cfg.non_meshchat_poll_interval)
            self._record(peer, error="answered 404, not MeshChat; next try in %ds" % self.cfg.non_meshchat_poll_interval)
            return
        if self._md5_ok(result) and result.body:
            changed = self.state.store.merge_remote_users(protocol.parse_user_lines(protocol.split_lines(result.body)))
            if changed:
                log.debug("%r: %d user entries updated", peer, changed)
                self.state.users_changed()

        await self._sync_files(peer)

        my_seq = self.state.store.latest_seq()  # what the version below covers
        my_version = self.state.window().version
        result = await self._get(peer.host, peer.port, "/cgi-bin/meshchat?action=messages_version")
        remote_version = result.body.strip() if result.status == 200 else b""
        if remote_version and remote_version.decode("latin-1") == self.state.window().version == my_version:
            synced[peer.name] = self.clock()
            self._peer_state(peer, True, "in sync")
            self._record(peer, remote_version=my_version, version_match=True, last_sync=int(self.clock()),
                         last_match=int(self.clock()), matched_seq=my_seq, error=None)
            return
        self._record(peer, remote_version=remote_version.decode("latin-1") or None, version_match=False)

        result = await self._get(peer.host, peer.port, "/cgi-bin/meshchat?action=messages_raw")
        if not self._md5_ok(result):
            message = "messages_raw failed the Content-MD5 check (HTTP %d)" % result.status
            self._peer_state(peer, False, message)
            self._record(peer, error=message)
            return
        if not result.body:
            self._peer_state(peer, True, "peer has no messages")
            self._record(peer, error=None)
            return
        synced[peer.name] = self.clock()
        inserted = self.state.add_lines(protocol.split_lines(result.body), peer.name)
        self._peer_state(peer, True, "syncing")
        self._record(peer, last_sync=int(self.clock()), error=None)
        if inserted:
            log.info("%d new message(s) from %r", len(inserted), peer)
            self.state.log_event("info", "%d new message(s) from %r" % (len(inserted), peer), peer.name)

    async def _sync_files(self, peer):
        key = repr(peer)
        if not self.cfg.files or self.clock() < self._next_files.get(key, 0):
            return
        self._next_files[key] = self.clock() + 60
        try:
            result = await self._get(peer.host, peer.port, "/cgi-bin/meshchat?action=local_files_raw")
        except HttpClientError as e:
            log.debug("%r: no file list: %s", peer, e)
            return
        if self._md5_ok(result):
            self.state.remote_files[key] = files.parse_raw(result.body)

    @staticmethod
    def _md5_ok(result):
        md5 = result.header("Content-MD5")
        return result.status == 200 and md5 is not None and md5.strip().lower() == protocol.md5_hex(result.body)

    def _peer_state(self, peer, ok, message):
        key = repr(peer)
        if self._peer_ok.get(key) != ok:
            if ok:
                log.info("%r: %s", peer, message)
            else:
                log.warning("%r: %s", peer, message)
            self.state.log_event("info" if ok else "warning", "%r: %s" % (peer, message), peer.name)
        self._peer_ok[key] = ok

    async def _get(self, host, port, target):
        return await http_get(host, port, target, connect_timeout=self.cfg.connect_timeout,
                              speed_time=self.cfg.speed_time, speed_limit=self.cfg.speed_limit)
