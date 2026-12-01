# meshchat-server tests. MODIFIED VERSION OF MESHCHAT: derived from MeshChat
# (Lua) by Tim Wilkinson (KN6PLV) and Trevor Paskett (K7FPV).
# Part of AREDN -- Used for creating Amateur Radio Emergency Data Networks.
# Copyright (C) 2022 Tim Wilkinson; based on code (C) Trevor Paskett.
# GPLv3 with the AREDN Additional Terms; full notice in meshchat_server/__init__.py.

"""Replies (a quote line), reactions and images (kept on this server), and
the per-peer sync marks behind the UI's delivery ticks."""

import asyncio
import json
import os
import sqlite3
import tempfile
import time
import unittest

from meshchat_server import images, protocol, render
from meshchat_server.config import parse_cidrs
from meshchat_server.store import Store
from tests.test_webapi import WebApiCase, peer_line

NOW = int(time.time())
ARROW = render.REPLY_MARK


def jpeg(width=40, height=30, exif=b"Exif\x00\x00GPS 37.97N 122.53W", scan=b"\x12\x34" * 20):
    """A JPEG's structure (not a decodable picture): what the server checks."""
    def segment(marker, payload):
        return bytes([0xFF, marker]) + (len(payload) + 2).to_bytes(2, "big") + payload
    frame = bytes([8]) + height.to_bytes(2, "big") + width.to_bytes(2, "big") + bytes([1, 1, 0x11, 0])
    return (b"\xff\xd8" + segment(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00") + segment(0xE1, exif)
            + segment(0xFE, b"made with a camera") + segment(0xDB, bytes(65)) + segment(0xC0, frame)
            + segment(0xDA, bytes([1, 1, 0, 0, 63, 0])) + scan + b"\xff\xd9")


class ReplyParsing(unittest.TestCase):
    def test_reply_line(self):
        text = ARROW + " W6EOC: Reminder: Saturday drill starts…\nCopy @N6ABC, I'll be there"
        self.assertEqual(render.parse_reply(text), ("W6EOC", "Reminder: Saturday drill starts…", "Copy @N6ABC, I'll be there"))
        parts = render.analyze(text)
        self.assertEqual(parts["reply"], {"call": "W6EOC", "snippet": "Reminder: Saturday drill starts…"})
        self.assertEqual(parts["mentions"], ["W6EOC", "N6ABC"])  # a reply mentions whom it answers
        self.assertNotIn("Reminder", parts["html"])  # the quote isn't part of the body
        # @mentions inside the quote don't count; a quote alone isn't a reply.
        self.assertEqual(render.mentions(ARROW + " W6EOC: ping @KJ6NET\nok"), ["W6EOC"])
        self.assertIsNone(render.parse_reply(ARROW + " W6EOC: only a quote\n  "))
        self.assertIsNone(render.parse_reply("W6EOC: no arrow\nhi"))
        self.assertIsNone(render.parse_reply(ARROW + " bad call: x\nhi"))

    def test_snippet_matching(self):
        self.assertTrue(render.snippet_matches("Reminder: Saturday drill…", "Reminder:  Saturday\ndrill starts 09:00"))
        self.assertFalse(render.snippet_matches("Reminder: Sunday…", "Reminder: Saturday drill"))
        self.assertTrue(render.snippet_matches("Copy that", ARROW + " W6EOC: Reminder…\nCopy that, see you"))
        self.assertFalse(render.snippet_matches("…", "anything"))

    def test_quote_is_escaped(self):
        message = render.ui_message({"seq": 1, "id": "00000001", "epoch": NOW, "call_sign": "N6ABC", "node": "n",
                                     "platform": "node", "channel": "", "reply_to": None,
                                     "text": ARROW + ' W6EOC: <img src=x onerror="alert(1)">\n<b>hi</b>'})
        self.assertEqual(message["reply"]["snippet"], '<img src=x onerror="alert(1)">')  # text; the UI sets it as text
        self.assertEqual(message["html"], "&lt;b&gt;hi&lt;/b&gt;")


def line(n, text, call=b"W6EOC", channel=b"", epoch=None):
    return protocol.format_line(b"%08x" % n, str(epoch or NOW - 100 + n).encode(), protocol.escape_message(text.encode()),
                                call, call + b"-HAP", b"node", channel)


class ReplyLinks(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "r.db")
        self.store = Store(self.path)

    def tearDown(self):
        self.store.close()
        self.dir.cleanup()

    def reply_to(self, msg_id):
        return self.store.ui_by_id(msg_id)["reply_to"]

    def test_links_to_the_quoted_message(self):
        self.store.add_lines([line(1, "Reminder: Saturday drill starts 09:00", channel=b"Net"),
                              line(2, "Reminder: Saturday drill starts 09:00", channel=b"Ops"),
                              line(3, "Reminder: something else", channel=b"Net")], "t", NOW)
        self.store.add_lines([line(10, ARROW + " W6EOC: Reminder: Saturday drill…\ncopy", call=b"N6ABC", channel=b"Net"),
                              line(11, ARROW + " w6eoc: Nothing like this…\nhuh", call=b"N6ABC", channel=b"Net"),
                              line(12, ARROW + " N6ABC: copy\nreply to a reply", channel=b"Net")], "t", NOW)
        self.assertEqual(self.reply_to("0000000a"), "00000001")  # same channel only, call sign in any case
        self.assertIsNone(self.reply_to("0000000b"))
        self.assertEqual(self.reply_to("0000000c"), "0000000a")  # matched on the reply's own words

    def test_original_in_the_same_batch(self):
        self.store.add_lines([line(21, ARROW + " W6EOC: net tonight\nthanks", call=b"N6ABC", epoch=NOW - 5),
                              line(20, "net tonight at 19:30", epoch=NOW - 10)], "t", NOW)
        self.assertEqual(self.reply_to("00000015"), "00000014")

    def test_schema_3_database_gets_reply_links(self):
        self.store.add_lines([line(1, "hello there"), line(2, ARROW + " W6EOC: hello there\nhi", call=b"N6ABC")], "t", NOW)
        self.store.close()
        db = sqlite3.connect(self.path)
        db.execute("UPDATE meta SET value = '3' WHERE name = 'schema_version'")
        db.execute("ALTER TABLE messages DROP COLUMN reply_to")
        db.execute("UPDATE messages SET mentions = NULL")
        db.commit()
        db.close()
        self.store = Store(self.path)
        self.assertEqual(self.reply_to("00000002"), "00000001")
        self.assertEqual([r["id"] for r in self.store.ui_page(mention="W6EOC")], ["00000002"])


class Reactions(WebApiCase):
    def setUp(self):
        super().setUp()
        self.peer_sends([peer_line(1, "net tonight"), peer_line(2, "second")])

    def react(self, emoji, on=True, call="kn6skp", msg_id="00000001", **kwargs):
        return self.post("/api/react", {"id": msg_id, "emoji": emoji, "on": on, "call_sign": call}, **kwargs)

    def test_add_and_take_back(self):
        status, _, data = self.react("👍")
        self.assertEqual((status, data["reactions"]), (200, [{"emoji": "👍", "calls": ["KN6SKP"]}]))
        self.react("👍", call="w6eoc")
        self.react("❤️", call="w6eoc")
        self.react("👍")  # again: no change
        messages = self.get("/api/messages")[2]["messages"]
        first = next(m for m in messages if m["id"] == "00000001")
        self.assertEqual(first["reactions"], [{"emoji": "👍", "calls": ["KN6SKP", "W6EOC"]},
                                              {"emoji": "❤️", "calls": ["W6EOC"]}])
        self.assertEqual(next(m for m in messages if m["id"] == "00000002")["reactions"], [])
        self.assertEqual(self.react("👍", on=False)[2]["reactions"],
                         [{"emoji": "👍", "calls": ["W6EOC"]}, {"emoji": "❤️", "calls": ["W6EOC"]}])
        self.assertEqual(self.get("/api/search?q=tonight")[2]["messages"][0]["reactions"][0]["emoji"], "👍")

    def test_never_reach_peers(self):
        before = self.request("GET", "/cgi-bin/meshchat?action=messages_raw")
        self.react("🎉")
        self.assertEqual(self.request("GET", "/cgi-bin/meshchat?action=messages_raw"), before)

    def test_bad_requests(self):
        self.assertEqual(self.react("not an emoji")[0], 400)
        self.assertEqual(self.react("<b>")[0], 400)
        self.assertEqual(self.react("👍", call="bad call")[0], 400)
        self.assertEqual(self.react("👍", msg_id="0000ffff")[0], 404)
        self.assertEqual(self.react("👍", on="yes")[0], 400)
        self.assertEqual(self.react("👍", headers="Origin: http://evil.local.mesh\r\n")[0], 403)

    def test_limits(self):
        emoji = ["😀", "😃", "😄", "😁", "😆", "😅", "🤣", "😂", "🙂", "🙃", "😉"]
        codes = [self.react(e)[0] for e in emoji]
        self.assertEqual(codes[:10], [200] * 10)
        self.assertEqual(codes[10], 400)  # ten from one call sign
        codes = [self.react("👍", call="K%d" % i)[0] for i in range(10)]  # (the rate limit is per address)
        self.assertIn(429, codes)

    def test_live_and_gone_with_the_message(self):
        async def go():
            reader, writer, _ = await self.open_stream("since=%d" % self.store.latest_seq())
            await self.next_event(reader)  # hello
            await self.next_event(reader)  # users
            body = json.dumps({"id": "00000001", "emoji": "🔥", "call_sign": "kn6skp"}).encode()
            r2, w2 = await asyncio.open_connection("127.0.0.1", self.port)
            w2.write(b"POST /api/react HTTP/1.1\r\nHost: x\r\nConnection: close\r\nContent-Type: application/json\r\n"
                     b"Content-Length: %d\r\n\r\n%s" % (len(body), body))
            await r2.read()
            w2.close()
            event = await self.next_event(reader, skip=("ping", "users", "status"))
            writer.close()
            return event
        event = self.loop.run_until_complete(go())
        self.assertEqual((event["event"], event["data"]), ("reactions", {"id": "00000001",
                                                                          "reactions": [{"emoji": "🔥", "calls": ["KN6SKP"]}]}))
        self.store.db.execute("DELETE FROM messages WHERE id = '00000001'")  # as the cleanup tool or a purge would
        self.store.db.commit()
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM reactions").fetchone()[0], 0)


class Images(WebApiCase):
    def upload(self, data, call="kn6skp", content_type="image/jpeg", headers=""):
        status, out_headers, payload = self.request("POST", "/api/upload?call_sign=%s" % call, data,
                                                    content_type=content_type, headers=headers)
        return status, json.loads(payload)

    def test_clean_jpeg(self):
        data, size = images.clean_jpeg(jpeg(640, 480))
        self.assertEqual(size, (640, 480))
        self.assertNotIn(b"GPS", data)  # EXIF gone
        self.assertNotIn(b"camera", data)  # comments gone
        self.assertIn(b"JFIF", data)
        self.assertTrue(data.endswith(b"\xff\xd9"))
        for bad, message in [(b"\x89PNG\r\n\x1a\n", "only JPEG"), (jpeg()[:-30], "cut off"), (jpeg(5000, 10), "pixels"),
                             (b"\xff\xd8\xff\xe0\x00\xff", "damaged")]:
            with self.assertRaises(images.ImageError) as e:
                images.clean_jpeg(bad)
            self.assertIn(message, str(e.exception))

    def test_upload_serve_and_post(self):
        status, data = self.upload(jpeg())
        self.assertEqual(status, 200, data)
        self.assertRegex(data["name"], r"\A[0-9a-f]{16}\Z")
        self.assertEqual(data["url"], "http://kn6skp-relay.local.mesh:0%s" % data["path"])
        self.assertEqual((data["width"], data["height"]), (40, 30))
        status, headers, body = self.request("GET", data["path"])
        self.assertEqual((status, headers["content-type"]), (200, "image/jpeg"))
        self.assertEqual(headers["x-content-type-options"], "nosniff")
        self.assertIn("sandbox", headers["content-security-policy"])
        self.assertNotIn(b"GPS", body)
        self.assertEqual(self.upload(jpeg())[1]["name"], data["name"])  # the same picture twice: one file
        self.assertEqual(len(os.listdir(os.path.join(self.dir.name, "images"))), 1)
        # Posted as an ordinary message: a link that stock MeshChat shows as a link.
        self.cfg.max_message_length = 200
        self.assertEqual(self.send("📷 " + data["url"])[0], 200)
        self.assertIn('href="%s"' % data["url"], self.get("/api/messages")[2]["messages"][0]["html"])
        self.assertEqual(self.request("GET", "/meshchat/i/0123456789abcdef.jpg")[0], 404)
        self.assertEqual(self.request("GET", "/meshchat/i/../w.db")[0], 404)

    def test_refused(self):
        self.assertEqual(self.upload(jpeg(), content_type="image/png")[0], 415)
        self.assertEqual(self.upload(b"\x89PNG\r\n\x1a\nnot a jpeg")[0], 400)
        self.assertEqual(self.upload(jpeg(), call="bad%20call")[0], 400)
        self.assertEqual(self.upload(jpeg(), headers="Origin: http://evil.local.mesh\r\n")[0], 403)
        # Too big: refused from the headers, before the body is read.
        status, body = self.headers_only("/api/upload?call_sign=kn6skp", 601 * 1024)
        self.assertEqual((status, json.loads(body)["error"]), (413, "the image is larger than 600 KB"))
        self.assertEqual(self.headers_only("/api/send", 70000)[0], 413)  # other paths keep the usual limit
        self.assertEqual(self.upload(jpeg(scan=b"\x00" * 100 * 1024))[0], 200)  # over the usual limit, under 600 KB

    def headers_only(self, target, length):
        async def go():
            reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
            writer.write(("POST %s HTTP/1.1\r\nHost: x\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n"
                          % (target, length)).encode())
            await writer.drain()
            raw = await reader.read()
            writer.close()
            return raw
        head, _, body = self.loop.run_until_complete(go()).partition(b"\r\n\r\n")
        return int(head.split()[1]), body

    def test_who_may_upload(self):
        self.cfg.images = "no"
        self.assertEqual(self.upload(jpeg())[0], 403)
        self.assertEqual(self.get("/api/config")[2]["images"], {"uploads": "no", "allowed": False, "max_kb": 600})
        self.cfg.images = "admins"
        self.cfg.admin_cidrs = parse_cidrs("10.0.0.0/8")
        self.assertEqual(self.upload(jpeg())[0], 403)
        self.cfg.admin_cidrs = parse_cidrs("127.0.0.0/8")
        self.assertEqual(self.upload(jpeg())[0], 200)

    def test_space_runs_out(self):
        self.cfg.image_total_mb = 1
        first = jpeg(scan=b"\x01" * 590 * 1024)
        second = jpeg(scan=b"\x02" * 590 * 1024)
        self.assertEqual(self.upload(first)[0], 200)
        self.assertEqual(self.upload(second)[0], 507)
        self.assertEqual(self.upload(first)[0], 200)  # one already here takes no more room

    def test_admin_removes_an_image(self):
        name = self.upload(jpeg())[1]["name"]
        self.cfg.admin_cidrs = parse_cidrs("10.0.0.0/8")
        self.assertEqual(self.post("/api/admin/image", {"name": name, "delete": True})[0], 403)
        self.cfg.admin_cidrs = parse_cidrs("127.0.0.0/8")
        self.assertEqual(self.post("/api/admin/image", {"name": name})[0], 400)
        self.assertEqual(self.post("/api/admin/image", {"name": name, "delete": True})[0], 200)
        self.assertEqual(self.request("GET", images.PATH + name + ".jpg")[0], 404)
        self.assertFalse(os.path.exists(os.path.join(self.dir.name, "images", name + ".jpg")))
        status, data = self.upload(jpeg())
        self.assertEqual((status, data["error"]), (403, "an admin removed this image; it can't be posted again"))
        self.assertEqual(self.post("/api/admin/image", {"name": name, "delete": True})[0], 404)


class DeliveryTicks(WebApiCase):
    def test_synced_marks_per_peer(self):
        self.state.peers["kn6skp-hap:8080"] = {"node": "kn6skp-hap", "host": "h", "port": "8080", "platform": "node",
                                               "matched_seq": 7, "version_match": True, "error": None}
        self.state.peers["w6eoc-hap:8080"] = {"node": "w6eoc-hap", "host": "h", "port": "8080", "platform": "node",
                                              "matched_seq": None, "version_match": False, "error": "timed out"}
        self.assertEqual(self.state.status_summary()["synced"], [{"node": "kn6skp-hap", "seq": 7},
                                                                 {"node": "w6eoc-hap", "seq": 0}])


if __name__ == "__main__":
    unittest.main()
