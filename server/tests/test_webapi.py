# meshchat-server tests. MODIFIED VERSION OF MESHCHAT: derived from MeshChat
# (Lua) by Tim Wilkinson (KN6PLV) and Trevor Paskett (K7FPV).
# Part of AREDN -- Used for creating Amateur Radio Emergency Data Networks.
# Copyright (C) 2022 Tim Wilkinson; based on code (C) Trevor Paskett.
# GPLv3 with the AREDN Additional Terms; full notice in meshchat_server/__init__.py.

"""The JSON API under /api/ and the /api/stream event stream, over sockets."""

import asyncio
import csv
import gzip
import io
import json
import os
import tempfile
import time
import unittest

from meshchat_server import protocol, webapi
from meshchat_server.api import Api, State
from meshchat_server.config import Config
from meshchat_server.http import HttpServer
from meshchat_server.store import Store
from meshchat_server.webapi import RateLimiter, parse_search

XSS = '<img src=x onerror="alert(1)"><script>alert(2)</script>'


def peer_line(n, text, call=b"W6EOC", node=b"W6EOC-HAP", channel=b"", epoch=None):
    return protocol.format_line(b"%08x" % n, str(epoch or int(time.time())).encode(),
                                protocol.escape_message(text.encode()), call, node, b"node", channel)


class WebApiCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.loop = asyncio.new_event_loop()
        self.cfg = Config(zone="Marin Meshchat", node="kn6skp-relay", bind="127.0.0.1", port=0,
                          db_path=os.path.join(self.dir.name, "w.db"), max_message_length=50, send_burst=3,
                          send_per_minute=6)
        self.store = Store(self.cfg.db_path)
        self.state = State(self.cfg, self.store)
        self.state._DEBOUNCE = {"users": 0.05, "status": 0.05}
        self.api = Api(self.cfg, self.store, self.state)
        self.server = HttpServer(self.api.handle, "127.0.0.1", 0, body_limits=self.api.body_limits())
        self.loop.run_until_complete(self.server.start())
        self.port = self.server.sockets[0].getsockname()[1]
        self.saved = (webapi.HEARTBEAT, webapi.PRESENCE_EVERY)
        webapi.HEARTBEAT, webapi.PRESENCE_EVERY = 0.3, 0.2

    def tearDown(self):
        webapi.HEARTBEAT, webapi.PRESENCE_EVERY = self.saved
        self.state.hub.close()
        self.loop.run_until_complete(self.server.close())
        self.loop.close()
        self.store.close()
        self.dir.cleanup()

    # -- plumbing ---------------------------------------------------------------

    def request(self, method, target, body=None, content_type="application/json", headers=""):
        async def go():
            reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
            data = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
            head = "%s %s HTTP/1.1\r\nHost: x\r\n%sConnection: close\r\n" % (method, target, headers)
            if body is not None:
                head += "Content-Type: %s\r\nContent-Length: %d\r\n" % (content_type, len(data))
            writer.write(head.encode() + b"\r\n" + data)
            await writer.drain()
            raw = await reader.read()
            writer.close()
            return raw
        raw = self.loop.run_until_complete(go())
        head, _, payload = raw.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        status = int(lines[0].split()[1])
        headers_out = {}
        for item in lines[1:]:
            key, _, value = item.partition(": ")
            headers_out[key.lower()] = value
        if headers_out.get("content-encoding") == "gzip":
            payload = gzip.decompress(payload)
        return status, headers_out, payload

    def get(self, target, **kwargs):
        status, headers, payload = self.request("GET", target, **kwargs)
        return status, headers, json.loads(payload) if headers.get("content-type", "").startswith("application/json") else payload

    def post(self, target, body, **kwargs):
        status, headers, payload = self.request("POST", target, body, **kwargs)
        return status, headers, json.loads(payload)

    def peer_sends(self, lines):
        return self.state.add_lines(lines, "kn6skp-hap")

    def send(self, message, **extra):
        body = {"message": message, "call_sign": "kn6skp", "channel": "", "client_id": "Ab3dE"}
        body.update(extra)
        return self.post("/api/send", body)

    # -- SSE ----------------------------------------------------------------------

    async def open_stream(self, query="", headers=""):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.write(("GET /api/stream?%s HTTP/1.1\r\nHost: x\r\n%s\r\n" % (query, headers)).encode())
        head = await reader.readuntil(b"\r\n\r\n")
        return reader, writer, head

    @staticmethod
    async def next_event(reader, timeout=3.0, skip=("ping",)):
        while True:
            block = await asyncio.wait_for(reader.readuntil(b"\n\n"), timeout)
            event = {}
            for line in block.decode("utf-8").strip("\n").split("\n"):
                key, _, value = line.partition(": ")
                event[key] = value
            if "event" in event and event["event"] not in skip:
                event["data"] = json.loads(event["data"])
                return event


class Endpoints(WebApiCase):
    def test_config(self):
        status, headers, data = self.get("/api/config")
        self.assertEqual(status, 200)
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertEqual(headers["x-content-type-options"], "nosniff")
        for key, value in (("zone", "Marin Meshchat"), ("node", "kn6skp-relay"), ("max_message_length", 50),
                           ("classic_ui", False), ("active_seconds", 240), ("idle_seconds", 120)):
            self.assertEqual(data[key], value)
        self.assertEqual(data["search"], self.store.fts or "like")

    def test_messages_pages_through_full_history(self):
        now = int(time.time())
        self.peer_sends([peer_line(i, "m%d" % i, epoch=now - 9000 + i, channel=b"Net" if i % 2 else b"")
                         for i in range(650)])
        self.assertEqual(len(self.state.window().lines), 500)  # the sync window stops at 500
        seen, before = [], None
        while True:
            _, _, data = self.get("/api/messages?limit=200" + ("&before=" + before if before else ""))
            seen += [m["id"] for m in data["messages"]]
            if not data["more"]:
                break
            before = data["before"]
        self.assertEqual(len(seen), 650)
        self.assertEqual(seen[0], "%08x" % 649)
        _, _, data = self.get("/api/messages?channel=Net&limit=5")
        self.assertTrue(all(m["channel"] == "Net" for m in data["messages"]))
        self.assertEqual(data["latest_seq"], self.store.latest_seq())

    def test_message_objects_are_safe(self):
        self.peer_sends([peer_line(1, XSS + " http://kn6skp-hap.local.mesh:8080/", call=b"<b>X</b>",
                                   node=b'n"><script>', channel=b"<i>")])
        _, _, data = self.get("/api/messages")
        m = data["messages"][0]
        self.assertEqual(m["text"], XSS + " http://kn6skp-hap.local.mesh:8080/")
        self.assertNotIn("<img", m["html"])
        self.assertNotIn("<script", m["html"])
        self.assertIn('<a href="http://kn6skp-hap.local.mesh:8080/"', m["html"])
        self.assertEqual(m["call_sign"], "<b>X</b>")  # plain text, for the UI's textContent
        self.assertIsNone(m["node_url"])

    def test_bad_query_parameters(self):
        for target in ("/api/messages?limit=0", "/api/messages?limit=500", "/api/messages?before=x",
                       "/api/messages?channel=a%20b", "/api/search", "/api/search?q=" + "x" * 201,
                       "/api/search?q=a&tz=9999", "/api/poll", "/api/poll?after=-1", "/api/export?format=xls",
                       "/api/export?from=29/11/2026", "/api/export?from=2026-11-30&to=2026-11-29",
                       "/api/stream?since=abc", "/api/stream?call_sign=bad%20call&id=x"):
            status, headers, data = self.get(target)
            self.assertEqual(status, 400, target)
            self.assertIsInstance(data["error"], str)

    def test_unknown_and_wrong_method(self):
        status, _, data = self.get("/api/nope")
        self.assertEqual(status, 404)
        status, headers, data = self.post("/api/messages", {})
        self.assertEqual(status, 405)
        self.assertEqual(headers["allow"], "GET, HEAD")
        status, headers, _ = self.get("/api/send")
        self.assertEqual((status, headers["allow"]), (405, "POST"))
        status, headers, body = self.request("HEAD", "/api/config")
        self.assertEqual((status, body), (200, b""))

    def test_gzip_when_accepted(self):
        self.peer_sends([peer_line(i, "message %d" % i) for i in range(50)])
        status, headers, _ = self.request("GET", "/api/messages", headers="Accept-Encoding: gzip\r\n")
        self.assertEqual(headers.get("content-encoding"), "gzip")

    def test_search(self):
        now = int(time.time())
        self.peer_sends([peer_line(1, "county EOC tunnel down", call=b"N6ABC", epoch=now - 100),
                         peer_line(2, "net check in", call=b"KJ6NET", channel=b"Net", epoch=now - 50)])
        _, _, data = self.get("/api/search?q=tunnel")
        self.assertEqual([m["id"] for m in data["messages"]], ["00000001"])
        self.assertEqual(data["query"], {"terms": ["tunnel"], "dates": [], "from": []})
        _, _, data = self.get("/api/search?q=kj6net&channel=Net")
        self.assertEqual([m["id"] for m in data["messages"]], ["00000002"])
        day = time.strftime("%Y-%m-%d", time.gmtime(now - 50))
        _, _, data = self.get("/api/search?q=" + day + "&tz=0")
        self.assertEqual(data["query"]["dates"], [day])
        self.assertEqual(len(data["messages"]), 2)

    def test_channels_with_read_marks(self):
        self.peer_sends([peer_line(1, "a", channel=b"Net"), peer_line(2, "b", channel=b"Net"),
                         peer_line(3, "c", channel=b"Ops"), peer_line(4, "d")])
        _, _, data = self.get("/api/channels")
        self.assertEqual([(c["name"], c["count"]) for c in data["channels"]], [("Net", 2), ("Ops", 1)])
        self.assertEqual(data["total"], 4)
        _, _, data = self.post("/api/channels", {"read": {"default": 0, "channels": {"Net": 1, "": 4}}})
        self.assertEqual([(c["name"], c["unread"]) for c in data["channels"]], [("Net", 1), ("Ops", 1)])
        self.assertEqual((data["all_unread"], data["none_unread"]), (2, 0))
        status, _, _ = self.post("/api/channels", {"read": {"channels": {"Net": "x"}}})
        self.assertEqual(status, 400)
        status, _, _ = self.request("POST", "/api/channels", b"read=1", content_type="application/x-www-form-urlencoded")
        self.assertEqual(status, 415)

    def test_status(self):
        _, _, data = self.get("/api/status")
        for key in ("in_sync", "peers", "discovery", "peer_list", "sync_count", "sync_status", "events", "version",
                    "messages_stored", "search", "stream_clients"):
            self.assertIn(key, data)
        self.assertEqual(data["discovery"], {"configured": False})


class Send(WebApiCase):
    def test_send_writes_a_stock_line_peers_can_read(self):
        status, _, data = self.send('two\nlines "q"\tx', channel="Ops", id="0badc0de")
        self.assertEqual(status, 200)
        m = data["message"]
        self.assertEqual((m["id"], m["call_sign"], m["node"], m["platform"], m["channel"]),
                         ("0badc0de", "KN6SKP", "kn6skp-relay", "pi", "Ops"))
        status, headers, raw = self.request("GET", "/cgi-bin/meshchat?action=messages_raw")
        line = raw.split(b"\n")[0]
        self.assertEqual(line, b'0badc0de\t%d\ttwo\\nlines \\"q\\" x\tKN6SKP\tkn6skp-relay\tpi\tOps' % m["epoch"])
        self.assertEqual(protocol.parse_ui_message(line)["message"], 'two\nlines "q" x')
        # Sending counts as presence, recorded as the stock messages action does.
        _, _, raw = self.request("GET", "/cgi-bin/meshchat?action=users_raw")
        self.assertRegex(raw, rb"^KN6SKP\tAb3dE\tkn6skp-relay\t\d+\tpi\n$")

    def test_retry_with_the_same_id_is_not_a_second_message(self):
        self.send("hello", id="12345678")
        status, _, data = self.send("hello", id="12345678")
        self.assertEqual((status, data["duplicate"]), (200, True))
        self.assertEqual(self.store.message_count(), 1)

    def test_guardrails(self):
        cases = [({"message": ""}, "empty"), ({"message": " \n\t "}, "empty"), ({"message": "x" * 51}, "limit is 50"),
                 ({"message": 5}, "text"), ({"call_sign": "two words"}, "call sign"), ({"call_sign": ""}, "call sign"),
                 ({"channel": "has space"}, "channel"), ({"channel": "x" * 33}, "channel"), ({"id": "XYZ"}, "id"),
                 ({"client_id": "no spaces!"}, "client id")]
        for extra, words in cases:
            body = {"message": "ok", "call_sign": "KN6SKP", "channel": ""}
            body.update(extra)
            status, _, data = self.post("/api/send", body)
            self.assertEqual(status, 400, extra)
            self.assertIn(words, data["error"], extra)
        self.assertEqual(self.store.message_count(), 0)
        self.assertEqual(self.send("x" * 50)[0], 200)  # exactly the limit
        status, _, _ = self.request("POST", "/api/send", b"message=x&call_sign=K", content_type="application/x-www-form-urlencoded")
        self.assertEqual(status, 415)
        status, _, _ = self.request("POST", "/api/send", b"{not json")
        self.assertEqual(status, 400)

    def test_rate_limit(self):
        statuses = [self.send("m%d" % i)[0] for i in range(4)]  # the burst is 3
        self.assertEqual(statuses, [200, 200, 200, 429])
        status, headers, data = self.send("again")
        self.assertEqual(status, 429)
        self.assertGreaterEqual(int(headers["retry-after"]), 1)
        self.assertIn("wait", data["error"])
        # Rejected sends never reach the store or peers.
        self.assertEqual(self.store.message_count(), 3)


class RateLimiterUnit(unittest.TestCase):
    def test_bucket(self):
        now = [0.0]
        limiter = RateLimiter(2, 6, clock=lambda: now[0])  # one more every 10 s
        self.assertEqual([limiter.take("a")[0] for _ in range(3)], [True, True, False])
        self.assertEqual(limiter.take("a"), (False, 10))
        self.assertTrue(limiter.take("b")[0])  # per client
        now[0] = 10
        self.assertEqual(limiter.take("a"), (True, 0))
        self.assertFalse(limiter.take("a")[0])
        now[0] = 1000
        self.assertEqual([limiter.take("a")[0] for _ in range(3)], [True, True, False])  # capped at the burst


class SearchParsing(unittest.TestCase):
    def test_dates_become_local_days(self):
        now = 1795900000  # 2026-11-28 in UTC
        terms, ranges, dates = parse_search('net 11/27 "county eoc" 2026-11-01', 0, now)
        self.assertEqual(terms, ["net", "county eoc"])
        self.assertEqual(dates, ["2026-11-27", "2026-11-01"])
        self.assertEqual(ranges[0][1] - ranges[0][0], 86400)
        self.assertEqual(time.strftime("%Y-%m-%d %H:%M", time.gmtime(ranges[0][0])), "2026-11-27 00:00")
        _, pacific, _ = parse_search("11/27", -480, now)
        self.assertEqual(pacific[0][0] - ranges[0][0], 8 * 3600)
        self.assertEqual(parse_search("13/40 1/2/26 99/99/99", 0, now)[2], ["2026-01-02"])


class Stream(WebApiCase):
    def test_live_messages_from_sync_arrive_escaped(self):
        async def go():
            reader, writer, head = await self.open_stream("since=%d" % self.store.latest_seq())
            self.assertIn(b"Content-Type: text/event-stream", head)
            self.assertNotIn(b"Content-Length", head)
            hello = await self.next_event(reader)
            self.assertEqual(hello["event"], "hello")
            self.assertEqual((await self.next_event(reader))["event"], "users")
            self.peer_sends([peer_line(7, XSS, channel=b"Ops")])
            event = await self.next_event(reader)
            writer.close()
            return event
        event = self.loop.run_until_complete(go())
        self.assertEqual(event["event"], "message")
        self.assertEqual(event["id"], str(event["data"]["seq"]))
        self.assertEqual(event["data"]["text"], XSS)
        self.assertNotIn("<img", event["data"]["html"])
        self.assertNotIn("<script", event["data"]["html"])
        self.assertIn("&lt;script&gt;", event["data"]["html"])

    def test_replay_after_last_event_id(self):
        self.peer_sends([peer_line(i, "m%d" % i) for i in range(1, 6)])

        async def go(headers):
            reader, writer, _ = await self.open_stream("since=0", headers)
            await self.next_event(reader)  # hello
            got = []
            while True:
                event = await self.next_event(reader)
                if event["event"] != "message":
                    break
                got.append(event["data"]["id"])
            writer.close()
            return got
        self.assertEqual(self.loop.run_until_complete(go("")), ["%08x" % i for i in range(1, 6)])
        self.assertEqual(self.loop.run_until_complete(go("Last-Event-ID: 3\r\n")), ["00000004", "00000005"])

    def test_reset_when_too_far_behind_or_ahead(self):
        async def go(query):
            reader, writer, _ = await self.open_stream(query)
            await self.next_event(reader)
            event = await self.next_event(reader)
            rest = await reader.read()  # the server ends the stream
            writer.close()
            return event["event"], rest
        self.assertEqual(self.loop.run_until_complete(go("since=99")), ("reset", b""))
        self.peer_sends([peer_line(i, "m%d" % i) for i in range(webapi.REPLAY_MAX + 2)])
        self.assertEqual(self.loop.run_until_complete(go("since=0"))[0], "reset")

    def test_presence_while_connected_reaches_users_raw(self):
        async def go():
            reader, writer, _ = await self.open_stream("call_sign=w6eoc&id=Zz9")
            await self.next_event(reader)
            users = None
            for _ in range(10):
                event = await self.next_event(reader)
                if event["event"] == "users" and any(u["call_sign"] == "W6EOC" for u in event["data"]["users"]):
                    users = event["data"]
                    break
            ping = await self.next_event(reader, skip=("users", "status"))
            writer.close()
            return users, ping
        users, ping = self.loop.run_until_complete(go())
        entry = [u for u in users["users"] if u["call_sign"] == "W6EOC"][0]
        self.assertEqual((entry["id"], entry["node"], entry["state"]), ("Zz9", "kn6skp-relay", "active"))
        self.assertEqual(ping["event"], "ping")
        _, _, raw = self.request("GET", "/cgi-bin/meshchat?action=users_raw")
        self.assertRegex(raw, rb"^W6EOC\tZz9\tkn6skp-relay\t\d+\tpi\n$")

    def test_shutdown_ends_streams(self):
        async def go():
            reader, writer, _ = await self.open_stream()
            await self.next_event(reader)
            self.state.hub.close()
            rest = await asyncio.wait_for(reader.read(), 3)
            writer.close()
            return rest
        self.assertNotIn(b"event: message", self.loop.run_until_complete(go()))

    def test_poll_fallback(self):
        self.peer_sends([peer_line(1, "first"), peer_line(2, "second")])
        _, _, data = self.get("/api/poll?after=1&call_sign=n6abc&id=Q1")
        self.assertEqual([m["id"] for m in data["messages"]], ["00000002"])
        self.assertFalse(data["reset"])
        self.assertIn("in_sync", data["status"])
        self.assertTrue(any(u["call_sign"] == "N6ABC" for u in data["users"]["users"]))
        self.assertTrue(self.get("/api/poll?after=99")[2]["reset"])


class Export(WebApiCase):
    def setUp(self):
        super().setUp()
        self.peer_sends([
            peer_line(1, "=HYPERLINK(\"http://x\")", call=b"N6ABC", channel=b"Net", epoch=1795900000),
            peer_line(2, "two\nlines", call=b"KJ6NET", channel=b"Net", epoch=1795903600),
            peer_line(3, "other channel", channel=b"Ops", epoch=1795903700),
            peer_line(4, "next day", channel=b"Net", epoch=1795990000),
        ])

    def test_csv(self):
        status, headers, body = self.request("GET", "/api/export?channel=Net&from=2026-11-28&to=2026-11-28")
        self.assertEqual(status, 200)
        self.assertTrue(headers["content-type"].startswith("text/csv"))
        self.assertIn('filename="meshchat-Marin-Meshchat-Net-2026-11-28-to-2026-11-28.csv"',
                      headers["content-disposition"])
        text = body.decode("utf-8")
        self.assertTrue(text.startswith("﻿"))
        rows = list(csv.reader(io.StringIO(text[1:])))
        self.assertEqual(rows[0], ["time_utc", "call_sign", "node", "channel", "message", "id"])
        self.assertEqual(rows[1][0], "2026-11-28 21:06:40Z")
        self.assertEqual(rows[1][4], "'=HYPERLINK(\"http://x\")")  # not a live formula
        self.assertEqual(rows[2][4], "two\nlines")
        self.assertEqual(len(rows), 3)

    def test_text(self):
        status, headers, body = self.request("GET", "/api/export?format=txt")
        lines = body.decode("utf-8").split("\n")
        self.assertIn("zone Marin Meshchat, all channels", lines[0])
        self.assertIn("2026-11-28 22:06:40Z  [Net] KJ6NET (W6EOC-HAP): two", lines)
        self.assertIn("    lines", lines)
        self.assertEqual(sum(1 for l in lines if l.startswith("2026-")), 4)


if __name__ == "__main__":
    unittest.main()
