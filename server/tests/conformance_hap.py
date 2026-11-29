# meshchat-server tests. MODIFIED VERSION OF MESHCHAT: derived from MeshChat
# (Lua) by Tim Wilkinson (KN6PLV) and Trevor Paskett (K7FPV).
# Part of AREDN -- Used for creating Amateur Radio Emergency Data Networks.
# Copyright (C) 2022 Tim Wilkinson; based on code (C) Trevor Paskett.
# GPLv3 with the AREDN Additional Terms; full notice in meshchat_server/__init__.py.

"""Conformance check against a live stock MeshChat node. Read-only HTTP GETs.

    python3 -m tests.conformance_hap [--config FILE] [--node HOST:PORT] [--zone NAME]

Defaults: the config's [sync] discovery_host on port 8080, and its zone. Only
actions that read state are requested (see READ_ONLY). messages,
messages_version_ui and send_message are never called: the first two
rewrite the node's users file and the last adds a message.
"""

import argparse
import asyncio
import difflib
import json
import os
import sys
import tempfile
import time
from urllib.parse import quote

from meshchat_server import protocol
from meshchat_server.config import discovery_address, load_config
from meshchat_server.http import http_get
from meshchat_server.store import Store
from meshchat_server.sync import Peer, base_name

READ_ONLY = {"config", "messages_version", "messages_raw", "users_raw", "local_files_raw", "meshchat_nodes"}
DEFAULT_CONFIG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "meshchat-server.ini")


class Check:
    def __init__(self):
        self.failures = 0

    def ok(self, cond, what, detail=""):
        print("  [%s] %s%s" % ("PASS" if cond else "FAIL", what, (": " + detail) if detail else ""))
        if not cond:
            self.failures += 1
        return cond

    @staticmethod
    def info(what):
        print("  [info] %s" % what)


async def fetch(host, port, action, **params):
    assert action in READ_ONLY, action
    query = "action=" + action + "".join("&%s=%s" % (k, quote(v, safe="")) for k, v in params.items())
    return await http_get(host, port, "/cgi-bin/meshchat?" + query, connect_timeout=5, speed_time=10, speed_limit=1000)


def show(data, limit=200):
    text = repr(data)
    return text if len(text) <= limit else text[:limit] + "..."


def md5_check(check, name, result):
    names = [k for k, _ in result.headers if k.lower() == "content-md5"]
    header = result.header("Content-MD5")
    check.ok(result.status == 200, "%s HTTP 200" % name, "got %d" % result.status)
    check.ok(names == ["Content-MD5"], "%s has one header spelled exactly Content-MD5" % name, str(names))
    if header is None:
        return False
    actual = protocol.md5_hex(result.body)
    return check.ok(header == actual, "%s Content-MD5 equals md5 of the %d-byte body" % (name, len(result.body)),
                    "header %s, body %s" % (header, actual))


def version_diff(lines, node_version):
    print("    node says %r; computed %s" % (node_version, protocol.messages_version(lines)))
    odd = []
    for line in lines:
        first = line.split(b"\t", 1)[0]
        m = protocol._VERSION_RE.match(line)
        part = protocol.lua_hex(m.group(0)) if m else 0
        if len(first) != 8 or not m or m.group(0) != first:
            odd.append((first, part))
    print("    %d lines with an id that is not 8 lowercase hex digits:" % len(odd))
    for first, part in odd[:50]:
        print("      %-20s contributes %d" % (show(first, 20), part))


async def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    ap.add_argument("--node", help="HOST:PORT of the stock node (default: discovery_host:8080)")
    ap.add_argument("--zone", help="zone name (default: config zone)")
    args = ap.parse_args()
    cfg = load_config(args.config)
    host, port = (args.node or "%s:8080" % discovery_address(cfg.discovery_host)[0]).rsplit(":", 1)
    zone = args.zone or cfg.zone
    check = Check()
    print("Conformance against http://%s:%s (zone %r), read-only GETs only" % (host, port, zone))

    print("config")
    result = await fetch(host, port, "config")
    check.ok(result.status == 200, "config HTTP 200", "got %d" % result.status)
    check.info("config body: %s" % show(result.body, 300))
    try:
        node_zone = json.loads(result.body.decode("utf-8", "replace")).get("zone")
    except ValueError:
        node_zone = None
    check.ok(node_zone == zone, "node zone is exactly %r" % zone, "node says %r" % node_zone)

    print("messages_raw / messages_version")
    for attempt in range(3):
        before = await fetch(host, port, "messages_version")
        raw = await fetch(host, port, "messages_raw")
        after = await fetch(host, port, "messages_version")
        if before.body == after.body:
            break
        check.info("the node's DB changed during the fetch, retrying")
    check.ok(before.body == after.body, "stable snapshot")
    check.info("messages_version body: %s" % show(before.body))
    if before.body.endswith(b"\n"):
        check.info("the body ends in a newline, so stock Lua peers (which compare it with their own "
                   "newline-less version) never match it and always download messages_raw")
    node_version = before.body.strip().decode("latin-1")
    md5_check(check, "messages_raw", raw)
    lines = protocol.split_lines(raw.body)
    check.info("%d lines, %d bytes" % (len(lines), len(raw.body)))
    check.ok(raw.body == b"" or raw.body.endswith(b"\n"), "body ends with a newline")

    computed = protocol.version_string(protocol.messages_version(lines))
    if not check.ok(computed == node_version, "version computed from the body equals messages_version",
                    "computed %s, node %s" % (computed, node_version)):
        version_diff(lines, node_version)

    now = int(time.time())
    trimmed = protocol.sort_and_trim(lines, now)
    if not check.ok(trimmed == lines, "body is already in sort_and_trim order (Lua mirror)"):
        print("\n".join(difflib.unified_diff([show(l) for l in lines], [show(l) for l in trimmed],
                                             "node body", "sort_and_trim(body)", lineterm="")))
    with tempfile.TemporaryDirectory() as d:
        store = Store(os.path.join(d, "c.db"))
        try:
            inserted = store.add_lines(lines, "conformance", now)
            check.ok(len(inserted) == len(lines), "every line is accepted into the store",
                     "%d of %d" % (len(inserted), len(lines)))
            window = store.window(now, cfg.window_size)
            body = protocol.join_lines(window)
        finally:
            store.close()
    if not check.ok(body == raw.body, "store window re-serves the node's body byte for byte"):
        print("\n".join(difflib.unified_diff([show(l) for l in lines], [show(l) for l in window],
                                             "node body", "store window", lineterm="")))
    check.ok(protocol.version_string(protocol.messages_version(window)) == node_version,
             "store window version equals messages_version")
    hidden = sum(1 for l in lines if protocol.parse_ui_message(l) is None)
    check.info("%d line(s) the stock UI pattern would not display" % hidden)

    print("users_raw")
    result = await fetch(host, port, "users_raw", platform=cfg.platform, node=cfg.node)
    if md5_check(check, "users_raw", result):
        users = protocol.parse_user_lines(protocol.split_lines(result.body))
        check.info("%d user line(s), %d usable by merge_users" % (len(protocol.split_lines(result.body)), len(users)))

    print("local_files_raw")
    md5_check(check, "local_files_raw", await fetch(host, port, "local_files_raw"))

    print("meshchat_nodes")
    result = await fetch(host, port, "meshchat_nodes", zone_name=zone)
    check.ok(result.status == 200, "meshchat_nodes HTTP 200", "got %d" % result.status)
    names = []
    for line in protocol.split_lines(result.body):
        check.info("node list line: %s" % show(line))
        name, _, node_port = line.decode("utf-8", "replace").partition("\t")
        names.append((name, node_port))
    peers = [Peer(n, p, cfg.domain_suffix) for n, p in names if base_name(n) != base_name(cfg.node)]
    check.info("this server (%s) is %sin the list" % (cfg.node, "" if len(peers) < len(names) else "not yet "))
    check.info("would sync with: %s" % (", ".join("%s:%s" % (p.host, p.port) for p in peers) or "nobody"))

    print("\n%s: %d failure(s)" % ("FAIL" if check.failures else "PASS", check.failures))
    return 1 if check.failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
