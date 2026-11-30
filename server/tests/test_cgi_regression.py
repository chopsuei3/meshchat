# meshchat-server tests. MODIFIED VERSION OF MESHCHAT: derived from MeshChat
# (Lua) by Tim Wilkinson (KN6PLV) and Trevor Paskett (K7FPV).
# Part of AREDN -- Used for creating Amateur Radio Emergency Data Networks.
# Copyright (C) 2022 Tim Wilkinson; based on code (C) Trevor Paskett.
# GPLv3 with the AREDN Additional Terms; full notice in meshchat_server/__init__.py.

"""The CGI actions (the peer sync protocol and the classic UI's API) return
byte-identical responses, status line and headers included, to Phase 1b.

The golden file was written by this same harness running on the Phase 1b
tree (commit d9c25d5):

    python3 -m tests.test_cgi_regression --write tests/golden/cgi_phase1b.json

The harness replays a fixed request sequence against a fixed database and a
frozen clock, over real sockets, and keeps every byte of every response.
"""

import asyncio
import json
import os
import sys
import tempfile
import unittest

from meshchat_server import protocol
from meshchat_server.api import Api, State
from meshchat_server.config import Config
from meshchat_server.http import HttpServer
from meshchat_server.store import Store

GOLDEN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "golden", "cgi_phase1b.json")
NOW = 1795900000
CGI = "/cgi-bin/meshchat"


def fixture_lines():
    def line(msg_id, epoch, message, call, node, platform, channel):
        return protocol.format_line(msg_id, str(epoch).encode(), message, call, node, platform, channel)

    lines = [line(b"%08x" % (0x10000000 + i), NOW - 90000 + i * 60, b"filler %d" % i, b"W6FILL",
                  b"filler-node", b"node", b"" if i % 3 else b"Ops") for i in range(520)]
    lines += [
        line(b"a0000001", NOW - 500, b"plain hello", b"KN6SKP", b"KN6SKP-HAP", b"node", b""),
        line(b"a0000002", NOW - 490, b"<script>alert(1)</script>", b"EVIL", b"evil-node", b"pi", b"Ops"),
        line(b"a0000003", NOW - 480, b'"><img src=x onerror=alert(1)>', b"<b>X</b>", b"n1", b"node", b"<i>"),
        line(b"a0000004", NOW - 470, b'line1\\nline2 \\"quoted\\"', b"AD6KV", b"AD6KV-01", b"node", b"Net"),
        line(b"a0000005", NOW - 460, "h\u00e9llo \U0001f4e1".encode(), b"YB4HQ", b"KG6MDW-HAP2", b"node", b""),
        line(b"A0000006", NOW - 450, b"upper id", b"K1AAA", b"node-a", b"pi", b""),
        line(b"abc", NOW - 440, b"short id", b"K1AAB", b"node-b", b"pi", b""),
        line(b"zz120000", NOW - 430, b"non-hex id", b"K1AAC", b"node-c", b"pi", b""),
        line(b"a0000009", NOW + 3600, b"from the future", b"K1AAD", b"node-d", b"pi", b""),
        line(b"a000000a", NOW + 40 * 86400, b"too far ahead", b"K1AAE", b"node-e", b"pi", b""),
        b"a000000b\t%d\tonly three fields" % (NOW - 420),
        line(b"a000000c", NOW - 410, b"first copy", b"K1AAF", b"node-f", b"pi", b""),
        line(b"a000000c", NOW - 400, b"second copy", b"K1AAF", b"node-f", b"pi", b""),
        line(b"a000000d", NOW - 390, b"http://kn6skp-relay.local.mesh:8090/meshchat link", b"KN6SKP",
             b"kn6skp-relay", b"pi", b"Links"),
    ]
    return lines


def requests():
    def get(query, extra=""):
        return ("GET %s?%s HTTP/1.1\r\nHost: x\r\n%sConnection: close\r\n\r\n" % (CGI, query, extra)).encode()

    def post(body, content_type="application/x-www-form-urlencoded"):
        return ("POST %s HTTP/1.1\r\nHost: x\r\nContent-Type: %s\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"
                % (CGI, content_type, len(body))).encode() + body

    return [
        ("messages_raw", get("action=messages_raw")),
        ("messages_raw HEAD", get("action=messages_raw").replace(b"GET ", b"HEAD ", 1)),
        ("messages_version", get("action=messages_version")),
        ("messages_md5", get("action=messages_md5")),
        ("users_raw", get("action=users_raw&platform=node&node=KN6SKP-HAP")),
        ("local_files_raw", get("action=local_files_raw")),
        ("config", get("action=config")),
        ("meshchat_nodes zone", get("action=meshchat_nodes&zone_name=Marin%20Meshchat")),
        ("meshchat_nodes default zone", get("action=meshchat_nodes&zone_name=MeshChat")),
        ("meshchat_nodes no zone", get("action=meshchat_nodes")),
        ("sync_status", get("action=sync_status")),
        ("users", get("action=users")),
        ("messages", get("action=messages")),
        ("hosts", get("action=hosts")),
        ("hosts_raw", get("action=hosts_raw")),
        ("action_log", get("action=action_log")),
        ("files", get("action=files")),
        ("file_download", get("action=file_download&file=x")),
        ("delete_file", get("action=delete_file&file=x")),
        ("unknown action", get("action=bogus")),
        ("no action", get("x=1")),
        ("messages touching presence", get("action=messages&call_sign=KN6SKP&id=abcde&epoch=%d" % (NOW - 1))),
        ("users_raw after messages", get("action=users_raw")),
        ("messages_version_ui", get("action=messages_version_ui&call_sign=AD6KV&id=fghij&epoch=%d" % (NOW + 5))),
        ("users_raw after messages_version_ui", get("action=users_raw")),
        ("users after presence", get("action=users")),
        ("send_message", post(b"action=send_message&message=hello%0Aworld%20%22q%22&call_sign=KN6SKP"
                              b"&channel=Ops&epoch=1795899000&id=0badc0de")),
        ("send_message duplicate", post(b"action=send_message&message=again&call_sign=KN6SKP&id=0badc0de")),
        ("send_message no call sign", post(b"action=send_message&message=x")),
        ("send_message bad id", post(b"action=send_message&message=x&call_sign=K&id=xyz")),
        ("messages_raw after send", get("action=messages_raw")),
        ("messages_version after send", get("action=messages_version")),
        ("messages after send", get("action=messages")),
        ("messages_download", get("action=messages_download")),
        ("upload_file", post(b"--b\r\nContent-Disposition: form-data; name=\"uploadfile\"; filename=\"a.txt\"\r\n\r\n"
                             b"hi\r\n--b--\r\n", "multipart/form-data; boundary=b")),
    ]


def capture():
    """Run the request sequence; returns [(name, raw response bytes)]."""
    with tempfile.TemporaryDirectory() as d:
        cfg = Config(zone="Marin Meshchat", node="kn6skp-relay", bind="127.0.0.1", port=0,
                     db_path=os.path.join(d, "regression.db"))
        store = Store(cfg.db_path)
        loop = asyncio.new_event_loop()
        try:
            store.add_lines(fixture_lines(), "fixture", NOW)
            store.set_local_user(b"W6LOCAL", protocol.users_line(b"W6LOCAL", b"zyxwv", b"kn6skp-relay",
                                                                 b"%d" % (NOW - 30), b"pi"))
            store.merge_remote_users({b"AD6KV\tid001\tAD6KV-01": b"%d\tnode" % (NOW - 100),
                                      b"<script>\tx1\tnode1": b"%d\tnode" % (NOW - 1000)})
            state = State(cfg, store, clock=lambda: NOW)
            state.sync_status = {"kn6skp-hap": NOW - 5, "ad6kv-01": NOW - 50}
            state.services = [("http://KN6SKP-HAP:8080/meshchat", "tcp", "Marin Meshchat [chat]"),
                              ("http://KN6SKP-RELAY:8090/meshchat", "tcp", "Marin Meshchat [chat]"),
                              ("http://AD6KV-01:8080/meshchat", "tcp", "MeshChat [chat]")]
            api = Api(cfg, store, state)
            server = HttpServer(api.handle, "127.0.0.1", 0)
            loop.run_until_complete(server.start())
            port = server.sockets[0].getsockname()[1]

            async def send(raw):
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.write(raw)
                await writer.drain()
                data = await reader.read()
                writer.close()
                return data

            out = [(name, loop.run_until_complete(send(raw))) for name, raw in requests()]
            loop.run_until_complete(server.close())
            return out
        finally:
            loop.close()
            store.close()


class CgiRegression(unittest.TestCase):
    def test_cgi_responses_unchanged_since_phase_1b(self):
        with open(GOLDEN, encoding="utf-8") as f:
            golden = [(name, data.encode("latin-1")) for name, data in json.load(f)]
        current = capture()
        self.assertEqual([n for n, _ in current], [n for n, _ in golden])
        for (name, got), (_, want) in zip(current, golden):
            self.assertEqual(got, want, "%s differs from Phase 1b:\n got: %r\nwant: %r" % (name, got[:600], want[:600]))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--write":
        os.makedirs(os.path.dirname(os.path.abspath(sys.argv[2])), exist_ok=True)
        with open(sys.argv[2], "w", encoding="utf-8", newline="\n") as f:
            json.dump([(name, data.decode("latin-1")) for name, data in capture()], f, indent=1)
            f.write("\n")
        print("wrote", sys.argv[2])
    else:
        unittest.main()
