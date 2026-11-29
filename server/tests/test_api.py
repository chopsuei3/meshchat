# meshchat-server tests. MODIFIED VERSION OF MESHCHAT: derived from MeshChat
# (Lua) by Tim Wilkinson (KN6PLV) and Trevor Paskett (K7FPV).
# Part of AREDN -- Used for creating Amateur Radio Emergency Data Networks.
# Copyright (C) 2022 Tim Wilkinson; based on code (C) Trevor Paskett.
# GPLv3 with the AREDN Additional Terms; full notice in meshchat_server/__init__.py.

"""The CGI actions and the HTTP layer, over real sockets, in one process."""

import asyncio
import gzip
import hashlib
import json
import os
import re
import tempfile
import time
import unittest
from urllib.parse import urlencode

from meshchat_server import discovery, protocol
from meshchat_server.api import Api, State
from meshchat_server.config import Config
from meshchat_server.http import HttpServer, Response, http_get
from meshchat_server.store import Store

# What meshchatsync does with curl -sD - output (Lua pattern, case-sensitive).
LUA_MD5_HEADER = re.compile(rb"Content-MD5:\s([0-9a-f]+)\r\n")


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.loop = asyncio.new_event_loop()
        self.cfg = Config(zone="Marin Meshchat", node="kn6skp-relay", bind="127.0.0.1", port=0,
                          db_path=os.path.join(self.dir.name, "t.db"))
        self.store = Store(self.cfg.db_path)
        self.state = State(self.cfg, self.store)
        self.api = Api(self.cfg, self.store, self.state)
        self.server = HttpServer(self.api.handle, "127.0.0.1", 0)
        self.loop.run_until_complete(self.server.start())
        self.port = self.server.sockets[0].getsockname()[1]

    def tearDown(self):
        self.loop.run_until_complete(self.server.close())
        self.loop.close()
        self.store.close()
        self.dir.cleanup()

    def raw(self, request):
        async def go():
            reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
            writer.write(request)
            await writer.drain()
            data = await reader.read()
            writer.close()
            return data
        return self.loop.run_until_complete(go())

    def get(self, target, method="GET", headers=""):
        data = self.raw(("%s %s HTTP/1.1\r\nHost: x\r\n%sConnection: close\r\n\r\n" % (method, target, headers)).encode())
        head, _, body = data.partition(b"\r\n\r\n")
        return head + b"\r\n", body

    def cgi(self, **params):
        return self.get("/cgi-bin/meshchat?" + urlencode(params))

    def post(self, params, target="/cgi-bin/meshchat", content_type="application/x-www-form-urlencoded"):
        body = urlencode(params).encode()
        data = self.raw(("POST %s HTTP/1.1\r\nHost: x\r\nContent-Type: %s\r\nContent-Length: %d\r\n"
                         "Connection: close\r\n\r\n" % (target, content_type, len(body))).encode() + body)
        head, _, body = data.partition(b"\r\n\r\n")
        return head + b"\r\n", body

    def send(self, message, msg_id, call="KN6SKP", channel="", epoch=None):
        return self.post({"action": "send_message", "message": message, "call_sign": call,
                          "epoch": str(epoch or int(time.time())), "id": msg_id, "channel": channel})

    def assert_md5_header(self, head, body):
        m = LUA_MD5_HEADER.search(head)
        self.assertIsNotNone(m, head)
        self.assertEqual(m.group(1).decode(), hashlib.md5(body).hexdigest())

    # -- message format -----------------------------------------------------

    def test_send_message_writes_lua_line(self):
        now = int(time.time())
        head, body = self.send('two\nlines "q"\tx', "0a1b2c3d", channel="Ops", epoch=now)
        self.assertEqual(body, b'{"status":200, "response":"OK"}\n')
        _, raw = self.cgi(action="messages_raw")
        self.assertEqual(raw, b'0a1b2c3d\t%d\ttwo\\nlines \\"q\\" x\tKN6SKP\tkn6skp-relay\tpi\tOps\n' % now)

    def test_send_message_epoch_is_max_of_server_and_client(self):
        now = int(time.time())
        self.send("old", "00000001", epoch=now - 3600)
        self.send("ahead", "00000002", epoch=now + 3600)
        lines = protocol.split_lines(self.cgi(action="messages_raw")[1])
        epochs = [int(l.split(b"\t")[1]) for l in lines]
        self.assertGreaterEqual(epochs[0], now)
        self.assertEqual(epochs[1], now + 3600)

    def test_send_message_rejects_far_future_and_bad_id(self):
        _, body = self.send("x", "00000001", epoch=int(time.time()) + protocol.VALID_FUTURE_MESSAGE_TIME + 60)
        self.assertEqual(json.loads(body)["status"], 500)
        _, body = self.send("x", "not-hex")
        self.assertEqual(json.loads(body)["status"], 500)
        self.assertEqual(self.store.message_count(), 0)

    def test_send_message_duplicate_id_is_ignored(self):
        self.send("first", "00000001")
        _, body = self.send("second", "00000001")
        self.assertEqual(json.loads(body)["status"], 200)
        self.assertIn(b"\tfirst\t", self.cgi(action="messages_raw")[1])
        self.assertNotIn(b"second", self.cgi(action="messages_raw")[1])

    def test_call_sign_and_channel_cannot_break_the_line(self):
        self.send("m", "00000001", call="K\tX\nY", channel="a\tb")
        raw = self.cgi(action="messages_raw")[1]
        self.assertEqual(raw.count(b"\n"), 1)
        self.assertEqual(raw.split(b"\t")[3], b"K X Y")

    # -- peer endpoints -------------------------------------------------------

    def test_messages_raw_md5_and_version(self):
        for i in range(5):
            self.send("m%d" % i, "%08x" % (0x1000 + i))
        head, body = self.cgi(action="messages_raw")
        self.assert_md5_header(head, body)
        _, version = self.cgi(action="messages_version")
        self.assertEqual(version, str(sum(0x1000 + i for i in range(5))).encode() + b"\n")
        self.assertEqual(version.strip().decode(), protocol.version_string(
            protocol.messages_version(protocol.split_lines(body))))
        _, md5 = self.cgi(action="messages_md5")
        self.assertEqual(md5, hashlib.md5(body).hexdigest().encode() + b"\n")

    def test_messages_version_without_newline_option(self):
        self.cfg.version_newline = False
        self.send("m", "00000010")
        self.assertEqual(self.cgi(action="messages_version")[1], b"16")

    def test_window_is_newest_500_of_history(self):
        now = int(time.time())
        lines = [protocol.format_line(b"%08x" % i, str(now - 5000 + i).encode(), b"m", b"K", b"n", b"node", b"")
                 for i in range(650)]
        self.state.add_lines(lines, "test")
        head, body = self.cgi(action="messages_raw")
        self.assert_md5_header(head, body)
        self.assertEqual(protocol.split_lines(body), lines[150:])
        self.assertEqual(self.cgi(action="messages_version")[1].strip().decode(),
                         str(sum(range(150, 650))))
        self.assertEqual(self.store.message_count(), 650)
        ui = json.loads(self.cgi(action="messages")[1])
        self.assertEqual(len(ui), 500)
        self.assertEqual(ui[0]["id"], "%08x" % 649)

    def test_empty_db(self):
        head, body = self.cgi(action="messages_raw")
        self.assertEqual(body, b"")
        self.assert_md5_header(head, body)
        self.assertEqual(self.cgi(action="messages_version")[1], b"0\n")

    def test_users_raw_and_users(self):
        now = int(time.time())
        _, body = self.cgi(action="messages_version_ui", call_sign="KN6SKP", id="abc12", epoch=str(now))
        self.assertEqual(body, b'{"messages_version":0}\n')
        head, body = self.cgi(action="users_raw", platform="node", node="KN6SKP-HAP")
        self.assert_md5_header(head, body)
        fields = body.rstrip(b"\n").split(b"\t")
        self.assertEqual(fields[:3], [b"KN6SKP", b"abc12", b"kn6skp-relay"])
        self.assertGreaterEqual(int(fields[3]), now)
        self.assertEqual(fields[4], b"pi")
        # same call sign again: one entry, new id
        self.cgi(action="messages", call_sign="KN6SKP", id="zz999", epoch=str(now))
        self.assertEqual(self.cgi(action="users_raw")[1].count(b"\n"), 1)
        self.store.merge_remote_users({b"W6X\tqq111\tkn6skp-hap": b"%d\tnode" % (now + 5)})
        users = json.loads(self.cgi(action="users")[1])
        self.assertEqual([u["call_sign"] for u in users], ["W6X", "KN6SKP"])
        self.assertEqual(users[1]["id"], "zz999")

    def test_messages_without_call_sign_does_not_touch_users(self):
        self.cgi(action="messages")
        self.assertEqual(self.cgi(action="users_raw")[1], b"")

    def test_files_disabled(self):
        head, body = self.cgi(action="local_files_raw")
        self.assertEqual(body, b"")
        self.assert_md5_header(head, body)
        self.assertEqual(json.loads(self.cgi(action="files")[1]),
                         {"stats": {"total": 0, "used": 0, "files": 0, "files_free": 0, "allowed": 0}, "files": []})
        _, body = self.post({"x": "y"}, target="/cgi-bin/meshchat?action=upload_file",
                            content_type="multipart/form-data; boundary=zzz")
        self.assertEqual(json.loads(body)["status"], 500)
        self.assertEqual(self.cgi(action="file_download", file="x")[1], b"no file\n")
        self.assertEqual(self.cgi(action="delete_file", file="x")[1], b"no file\n")

    def test_big_upload_rejected_without_reading(self):
        data = self.raw(b"POST /cgi-bin/meshchat?action=upload_file HTTP/1.1\r\nHost: x\r\n"
                        b"Content-Type: multipart/form-data; boundary=z\r\nContent-Length: 50000000\r\n\r\n")
        self.assertIn(b"Connection: close", data)
        self.assertEqual(json.loads(data.partition(b"\r\n\r\n")[2])["status"], 500)

    def test_every_lua_action_answers(self):
        actions = ["messages", "config", "send_message", "sync_status", "messages_raw", "messages_md5",
                   "messages_download", "users_raw", "users", "local_files_raw", "file_download", "files",
                   "delete_file", "messages_version", "messages_version_ui", "hosts", "hosts_raw",
                   "upload_file", "meshchat_nodes", "action_log"]
        for action in actions:
            head, body = self.cgi(action=action)
            self.assertTrue(head.startswith(b"HTTP/1.1 200 "), (action, head))
            self.assertNotEqual(body, b"error no action\n", action)
        self.assertEqual(self.cgi(action="bogus")[1], b"error no action\n")
        self.assertEqual(self.get("/cgi-bin/meshchat")[1], b"error no action\n")

    def test_config(self):
        cfg = json.loads(self.cgi(action="config")[1])
        self.assertEqual(cfg["node"], "kn6skp-relay")
        self.assertEqual(cfg["zone"], "Marin Meshchat")
        self.assertEqual(cfg["protocol_verison"], "1.02")
        self.assertEqual(cfg["platform"], "pi")

    def test_messages_gzip(self):
        self.send("hello", "00000001")
        head, body = self.get("/cgi-bin/meshchat?action=messages", headers="Accept-Encoding: gzip, deflate\r\n")
        self.assertIn(b"Content-Encoding: gzip\r\n", head)
        self.assertEqual(json.loads(gzip.decompress(body))[0]["message"], "hello")

    def test_meshchat_nodes_answers_any_zone_from_discovery(self):
        def service(name, link):
            return {"name": name, "ip": "10.54.0.1", "link": link, "protocol": "tcp"}
        self.state.services = discovery.parse_services(json.dumps({"services": [
            service("Marin Meshchat", "http://KN6SKP-HAP:8080/meshchat"),
            service("Other Zone", "http://far-node:8080/meshchat"),
            service("Marin Meshchat [chat]", "http://kn6skp-relay:8090/meshchat"),
        ]}).encode())
        # As upstream: host as written in the link, this host included.
        self.assertEqual(self.cgi(action="meshchat_nodes", zone_name="Marin Meshchat")[1],
                         b"KN6SKP-HAP\t8080\nkn6skp-relay\t8090\n")
        self.assertEqual(self.cgi(action="meshchat_nodes", zone_name="Other Zone")[1], b"far-node\t8080\n")
        self.assertEqual(self.cgi(action="meshchat_nodes", zone_name="Nobody")[1], b"")
        self.assertEqual(self.cgi(action="meshchat_nodes")[1], b"")

    # -- web UI ---------------------------------------------------------------

    def ui_file(self, name):
        with open(os.path.join(self.cfg.ui_dir, name), "rb") as f:
            return f.read()

    def test_ui_paths_200_without_redirect(self):
        for path in ("/meshchat", "/meshchat/"):
            for method in ("GET", "HEAD"):
                head, body = self.get(path, method=method)
                self.assertTrue(head.startswith(b"HTTP/1.1 200 OK\r\n"), (path, method, head))
                self.assertNotIn(b"Location:", head)
                self.assertEqual(body, b"" if method == "HEAD" else self.ui_file("index.html"))

    def test_ui_assets_resolve_from_both_bases(self):
        css = self.ui_file("skeleton.css")
        self.assertEqual(self.get("/meshchat/skeleton.css")[1], css)
        self.assertEqual(self.get("/skeleton.css")[1], css)
        self.assertTrue(self.get("/meshchat/status.html")[0].startswith(b"HTTP/1.1 200"))
        self.assertTrue(self.get("/meshchat/../cgi-bin/meshchat")[0].startswith(b"HTTP/1.1 404"))
        self.assertTrue(self.get("/nope.js")[0].startswith(b"HTTP/1.1 404"))

    def test_keep_alive_pipeline(self):
        req = b"GET /cgi-bin/meshchat?action=messages_version HTTP/1.1\r\nHost: x\r\n\r\n"
        data = self.raw(req + req + req.replace(b"\r\n\r\n", b"\r\nConnection: close\r\n\r\n"))
        self.assertEqual(data.count(b"HTTP/1.1 200 OK"), 3)

    def test_client_reads_exact_body_and_headers(self):
        self.send("m", "00000001")
        result = self.loop.run_until_complete(
            http_get("127.0.0.1", self.port, "/cgi-bin/meshchat?action=messages_raw"))
        self.assertEqual(result.status, 200)
        self.assertEqual(result.header("Content-MD5"), hashlib.md5(result.body).hexdigest())


class Shutdown(unittest.TestCase):
    """close() must not wait on keep-alive clients (Python 3.12.1+ wait_closed)."""

    def setUp(self):
        self.loop = asyncio.new_event_loop()

    def tearDown(self):
        self.loop.close()

    def run_async(self, coro):
        return self.loop.run_until_complete(asyncio.wait_for(coro, 20))

    @staticmethod
    async def start(handler):
        server = HttpServer(handler, "127.0.0.1", 0)
        await server.start()
        return server, server.sockets[0].getsockname()[1]

    @staticmethod
    async def read_response(reader):
        head = await reader.readuntil(b"\r\n\r\n")
        length = int(re.search(rb"Content-Length: (\d+)", head).group(1))
        return head, await reader.readexactly(length)

    def test_close_drops_idle_keepalive_connection(self):
        async def handler(request):
            return Response(200, [("Content-type", "text/plain")], b"ok\n")

        async def go():
            server, port = await self.start(handler)
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            for _ in range(3):  # a polling client, caught between polls
                writer.write(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
                head, _ = await self.read_response(reader)
                self.assertIn(b"Connection: keep-alive", head)
            start = time.monotonic()
            await server.close()
            elapsed = time.monotonic() - start
            eof = await asyncio.wait_for(reader.read(), 2)
            writer.close()
            with self.assertRaises(OSError):
                await asyncio.open_connection("127.0.0.1", port)
            return elapsed, eof

        elapsed, eof = self.run_async(go())
        self.assertLess(elapsed, 1)
        self.assertEqual(eof, b"")

    def test_close_lets_request_in_progress_finish(self):
        async def go():
            started, release = asyncio.Event(), asyncio.Event()

            async def handler(request):
                started.set()
                await release.wait()
                return Response(200, [("Content-type", "text/plain")], b"done\n")

            server, port = await self.start(handler)
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            await started.wait()
            closing = asyncio.ensure_future(server.close())
            await asyncio.sleep(0.2)
            waited = not closing.done()
            release.set()
            head, body = await self.read_response(reader)
            await asyncio.wait_for(closing, 3)
            eof = await asyncio.wait_for(reader.read(), 2)
            writer.close()
            return waited, head, body, eof

        waited, head, body, eof = self.run_async(go())
        self.assertTrue(waited)
        self.assertIn(b"Connection: close", head)
        self.assertEqual(body, b"done\n")
        self.assertEqual(eof, b"")


class ClientParsing(unittest.TestCase):
    """http_get against canned responses (chunked as uhttpd sends CGI output)."""

    def serve_once(self, response):
        loop = asyncio.new_event_loop()

        async def handler(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(response)
            await writer.drain()
            writer.close()

        async def go():
            server = await asyncio.start_server(handler, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            try:
                return await http_get("127.0.0.1", port, "/x")
            finally:
                server.close()
                await server.wait_closed()

        try:
            return loop.run_until_complete(go())
        finally:
            loop.close()

    def test_chunked(self):
        r = self.serve_once(b"HTTP/1.1 200 OK\r\nContent-MD5: abc\r\nTransfer-Encoding: chunked\r\n\r\n"
                            b"5\r\nhello\r\n3\r\n\n\nx\r\n0\r\n\r\n")
        self.assertEqual(r.body, b"hello\n\nx")
        self.assertEqual(r.header("content-md5"), "abc")

    def test_until_eof(self):
        r = self.serve_once(b"HTTP/1.0 404 Not Found\r\nContent-Type: text/plain\r\n\r\ngone\n")
        self.assertEqual((r.status, r.reason, r.body), (404, "Not Found", b"gone\n"))

    def test_low_speed_abort(self):
        loop = asyncio.new_event_loop()

        async def go():
            done = asyncio.Event()

            async def handler(reader, writer):
                await reader.readuntil(b"\r\n\r\n")
                writer.write(b"HTTP/1.1 200 OK\r\n")
                await done.wait()
                writer.close()

            server = await asyncio.start_server(handler, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            try:
                await http_get("127.0.0.1", port, "/x", speed_time=1, speed_limit=1000)
            finally:
                done.set()
                server.close()
                await asyncio.sleep(0.1)

        from meshchat_server.http import HttpClientError
        try:
            start = time.monotonic()
            with self.assertRaises(HttpClientError):
                loop.run_until_complete(go())
            self.assertLess(time.monotonic() - start, 2.5)
        finally:
            loop.close()


if __name__ == "__main__":
    unittest.main()
