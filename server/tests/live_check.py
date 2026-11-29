# meshchat-server tests. MODIFIED VERSION OF MESHCHAT: derived from MeshChat
# (Lua) by Tim Wilkinson (KN6PLV) and Trevor Paskett (K7FPV).
# Part of AREDN -- Used for creating Amateur Radio Emergency Data Networks.
# Copyright (C) 2022 Tim Wilkinson; based on code (C) Trevor Paskett.
# GPLv3 with the AREDN Additional Terms; full notice in meshchat_server/__init__.py.

"""Live checks of discovery and sync. Read-only HTTP GETs.

    python3 -B -m tests.live_check [--config FILE] [--server HOST:PORT]
                                   [--expect NAME:PORT] [--wait SECONDS]

1. Discovery: fetches both sysinfo paths from the discovery node and reports
   which one answers, runs the server's own discovery code (on a throwaway
   database) and prints the peers it finds. The stock MeshChat node
   (default: the discovery node on port 8080) must be one of them;
   extra_nodes do not count.
2. Cross-check: the zone list built from sysinfo must equal the stock node's
   own meshchat_nodes answer, which upstream builds from arednlink.
3. Sync: the running server's messages_version must equal the stock node's,
   retried for up to --wait seconds since both sides sync every ~10 s.

Requests: sysinfo on the discovery node; meshchat_nodes, messages_version and
messages_raw on the stock node; messages_version, messages_raw and
sync_status on this server. All are GETs that only read; nothing is written
anywhere, this server's database included.
"""

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from urllib.parse import quote

from meshchat_server import discovery
from meshchat_server.api import State
from meshchat_server.config import discovery_address, load_config
from meshchat_server.http import HttpClientError, http_get
from meshchat_server.store import Store
from meshchat_server.sync import Peer, Syncer, base_name
from tests.conformance_hap import Check

REPO_CONFIG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "meshchat-server.ini")
DEFAULT_CONFIG = "/etc/meshchat-server.ini" if os.path.exists("/etc/meshchat-server.ini") else REPO_CONFIG


async def get(host, port, target):
    return await http_get(host, port, target, connect_timeout=5, speed_time=10, speed_limit=1000)


async def check_discovery(cfg, check, expect):
    host, port = discovery_address(cfg.discovery_host)
    print("1. Discovery via http://%s:%s, zone %r" % (host, port, cfg.zone))
    working = []
    for path in discovery.SYSINFO_PATHS:
        try:
            result = await get(host, port, path)
        except HttpClientError as e:
            check.info("%s: %s" % (path, e))
            continue
        note = "; Location: %s" % result.header("Location") if result.header("Location") else ""
        if result.status == 200:
            try:
                note = "; %d MeshChat service(s) listed" % len(discovery.parse_services(result.body))
                working.append(path)
            except discovery.SysinfoError as e:
                note = "; %s" % e
        check.info("%s: HTTP %d, %d bytes%s" % (path, result.status, len(result.body), note))
    check.ok(bool(working), "a sysinfo path answers with a services list", " and ".join(working) or "neither")

    with tempfile.TemporaryDirectory() as d:
        store = Store(os.path.join(d, "live-check.db"))
        try:
            state = State(cfg, store)
            syncer = Syncer(cfg, state)
            await syncer.discover()
            services, discovered = state.services, syncer.discovered
        finally:
            store.close()
    for link, proto, name in services:
        check.info("MeshChat service on the mesh: %r %s (%s)" % (name, link, proto))
    me = base_name(cfg.node)
    peers = [p for p in discovered if base_name(p.name) != me]
    for p in discovered:
        check.info("zone node %s:%s, platform %s%s" % (p.host, p.port, p.platform,
                                                       "  <- this server, excluded" if base_name(p.name) == me else ""))
    if not discovered:
        check.info("no services in zone %r" % cfg.zone)
    if cfg.extra_nodes:
        check.info("extra_nodes, not part of this check: %s" % ", ".join("%s:%s" % n for n in cfg.extra_nodes))
    check.ok(any(base_name(p.name) == base_name(expect[0]) and p.port == expect[1] for p in peers),
             "%s:%s is a discovered peer" % expect,
             "peers: %s" % (", ".join("%s:%s" % (p.name, p.port) for p in peers) or "none"))
    return services


async def cross_check(cfg, check, services, stock):
    print("2. Zone list from sysinfo vs the stock node's meshchat_nodes (%s:%s)" % stock)
    try:
        result = await get(stock[0], stock[1], "/cgi-bin/meshchat?action=meshchat_nodes&zone_name="
                           + quote(cfg.zone, safe=""))
    except HttpClientError as e:
        check.info("skipped, stock node unreachable: %s" % e)
        return
    if result.status != 200:
        check.info("skipped, meshchat_nodes answered HTTP %d" % result.status)
        return
    theirs = sorted(tuple(line.decode("utf-8", "replace").split("\t", 1))
                    for line in result.body.splitlines() if line.strip())
    ours = sorted(discovery.zone_nodes(services, cfg.zone.encode("utf-8")))
    check.ok(ours == theirs, "same nodes", "sysinfo %s, meshchat_nodes %s" % (ours, theirs))


async def check_versions(cfg, check, server, stock, wait):
    print("3. messages_version: this server %s:%s vs the stock node %s:%s" % (server + stock))
    target = "/cgi-bin/meshchat?action=messages_version"
    deadline = time.time() + wait
    while True:
        try:
            ours = (await get(server[0], server[1], target)).body.strip()
            theirs = (await get(stock[0], stock[1], target)).body.strip()
        except HttpClientError as e:
            check.ok(False, "both answer messages_version", str(e))
            return
        if (ours == theirs and ours) or time.time() >= deadline:
            break
        check.info("not equal yet (%s vs %s), waiting for a sync cycle" % (ours.decode(), theirs.decode()))
        await asyncio.sleep(5)
    check.ok(ours == theirs and bool(ours), "messages_version equal",
             "this server %s, stock node %s" % (ours.decode(), theirs.decode()))
    try:
        md5s = [(await get(h, p, "/cgi-bin/meshchat?action=messages_raw")).header("Content-MD5")
                for h, p in (server, stock)]
        check.info("messages_raw Content-MD5: this server %s, stock node %s (%s)"
                   % (md5s[0], md5s[1], "identical windows" if md5s[0] == md5s[1] else "differ"))
        status = json.loads((await get(server[0], server[1], "/cgi-bin/meshchat?action=sync_status")).body)
        check.info("this server's sync_status: %s" % (", ".join(s["node"] for s in status) or "nobody yet"))
    except (HttpClientError, ValueError) as e:
        check.info("extra details unavailable: %s" % e)


def host_port(value):
    host, _, port = value.rpartition(":")
    if not host or not port.isdigit():
        raise argparse.ArgumentTypeError("expected HOST:PORT, got %r" % value)
    return host, port


async def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=DEFAULT_CONFIG, help="default: %(default)s")
    ap.add_argument("--server", type=host_port, help="this server (default: from the config)")
    ap.add_argument("--expect", type=host_port, help="stock node that must be a peer (default: discovery node:8080)")
    ap.add_argument("--wait", type=float, default=60, help="seconds to wait for equal versions (default: 60)")
    args = ap.parse_args()
    cfg = load_config(args.config)
    if not cfg.discovery_host:
        print("[sync] discovery_host is not set in %s" % args.config)
        return 2
    expect = args.expect or (base_name(discovery_address(cfg.discovery_host)[0]), "8080")
    stock = (Peer(expect[0], expect[1], cfg.domain_suffix).host, expect[1])
    server = args.server or ("127.0.0.1" if cfg.bind in ("0.0.0.0", "::", "") else cfg.bind, str(cfg.port))
    print("Live check with %s, read-only GETs only\n" % args.config)
    check = Check()
    services = await check_discovery(cfg, check, expect)
    await cross_check(cfg, check, services, stock)
    await check_versions(cfg, check, server, stock, args.wait)
    print("\n%s: %d failure(s)" % ("FAIL" if check.failures else "PASS", check.failures))
    return 1 if check.failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
