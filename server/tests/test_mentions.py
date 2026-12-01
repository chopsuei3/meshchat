# meshchat-server tests. MODIFIED VERSION OF MESHCHAT: derived from MeshChat
# (Lua) by Tim Wilkinson (KN6PLV) and Trevor Paskett (K7FPV).
# Part of AREDN -- Used for creating Amateur Radio Emergency Data Networks.
# Copyright (C) 2022 Tim Wilkinson; based on code (C) Trevor Paskett.
# GPLv3 with the AREDN Additional Terms; full notice in meshchat_server/__init__.py.

"""@mentions: parsing and matching (render.py), the Mentions view and its
unread count (store, /api/messages?mention=, /api/channels)."""

import os
import sqlite3
import tempfile
import time
import unittest

from meshchat_server import render
from meshchat_server.store import SCHEMA_VERSION, Store
from tests.test_history import NOW, line
from tests.test_webapi import WebApiCase, peer_line


class Parsing(unittest.TestCase):
    def test_base_call(self):
        for call, base in [("KN6SKP", "KN6SKP"), ("kn6skp", "KN6SKP"), ("KN6SKP-1", "KN6SKP"), ("kn6skp-15", "KN6SKP"),
                           ("KN6SKP/M", "KN6SKP"), ("VE3/W6EOC", "W6EOC"), ("W6EOC/VE3", "W6EOC"),
                           ("KN6SKP-HAP", "KN6SKP-HAP"), ("NCS", "NCS"), (" ncs ", "NCS")]:
            self.assertEqual(render.base_call(call), base, call)

    def test_mentions(self):
        cases = [
            ("@KN6SKP are you there?", ["KN6SKP"]),
            ("ping @kn6skp", ["KN6SKP"]),  # case
            ("@KN6SKP-1, @KN6SKP-12 and @kn6skp-7.", ["KN6SKP"]),  # SSIDs, one entry
            ("thanks @W6EOC/M and @VE3/AB1CD", ["W6EOC", "AB1CD"]),
            ('"@KN6SKP" (@W6EOC) <@N6ABC> @KJ6NET: go', ["KN6SKP", "W6EOC", "N6ABC", "KJ6NET"]),
            ("@NCS please", ["NCS"]),  # tactical call
            ("@KN6SKP's radio", ["KN6SKP"]),
            ("first line\n@KN6SKP second", ["KN6SKP"]),
            # Inside URLs or words, or followed by a host name or port: not mentions.
            ("mail kn6skp@kn6skp-hap.local.mesh", []),
            ("see http://kn6skp-hap.local.mesh:8080/@KN6SKP", []),
            ("https://example.org/u?who=@KN6SKP&x=1", []),
            ("kn6skp-hap.local.mesh/@KN6SKP", []),
            ("@kn6skp-hap is up", []),
            ("@kn6skp.local.mesh", []),
            ("@KN6SKP:8080", []),
            ("@KN6SKP-123", []),  # not an SSID
            ("abc@KN6SKP", []),
            ("@@KN6SKP", []),
            ("@123 and @-1 and @ KN6SKP", []),
            ("KN6SKP without an at sign", []),
        ]
        for text, calls in cases:
            self.assertEqual(render.mentions(text), calls, text)

    def test_markup_is_escaped_and_marked(self):
        markup, calls = render.render_text('<b>@KN6SKP</b> & http://x.local.mesh/@W6EOC')
        self.assertEqual(calls, ["KN6SKP"])
        self.assertEqual(markup, '&lt;b&gt;<span class="at" data-call="KN6SKP">@KN6SKP</span>&lt;/b&gt; &amp; '
                                 '<a href="http://x.local.mesh/@W6EOC" target="_blank" rel="noopener noreferrer">'
                                 'http://x.local.mesh/@W6EOC</a>')
        message = render.ui_message({"seq": 1, "id": "00000001", "epoch": NOW, "call_sign": "W6EOC", "node": "n",
                                     "platform": "node", "channel": "", "text": "hi @kn6skp-2"})
        self.assertEqual(message["mentions"], ["KN6SKP"])
        self.assertIn('data-call="KN6SKP">@kn6skp-2</span>', message["html"])


class MentionStore(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "m.db")
        self.store = Store(self.path)
        self.store.add_lines([
            line(1, NOW - 50, "@KN6SKP check in please", call=b"W6EOC", channel=b"Net"),
            line(2, NOW - 40, "nothing here", call=b"W6EOC"),
            line(3, NOW - 30, "@kn6skp-1 copy, also @W6EOC", call=b"N6ABC", channel=b"Ops"),
            line(4, NOW - 20, "mail kn6skp@kn6skp-hap.local.mesh", call=b"N6ABC"),
            line(5, NOW - 10, "noting @KN6SKP for the log", call=b"KN6SKP-2"),
        ], "test", NOW)

    def tearDown(self):
        self.store.close()
        self.dir.cleanup()

    def test_mentions_view_across_channels(self):
        self.assertEqual([r["id"] for r in self.store.ui_page(mention="KN6SKP")], ["00000005", "00000003", "00000001"])
        self.assertEqual([r["id"] for r in self.store.ui_page(mention="W6EOC")], ["00000003"])
        self.assertEqual([r["id"] for r in self.store.ui_page(mention="KN6SK")], [])  # whole call signs only
        self.assertEqual([r["id"] for r in self.store.ui_page(channel="Ops", mention="KN6SKP")], ["00000003"])
        self.assertEqual([r[0] for r in self.store.mentions_after("KN6SKP", 1)], [5, 3])

    def test_schema_2_database_gets_mentions(self):
        self.store.close()
        db = sqlite3.connect(self.path)
        db.execute("UPDATE meta SET value = '2' WHERE name = 'schema_version'")
        db.execute("DROP INDEX messages_mentions")
        db.execute("ALTER TABLE messages DROP COLUMN mentions")
        db.commit()
        db.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.get_meta("schema_version"), str(SCHEMA_VERSION))
        self.assertEqual([r["id"] for r in self.store.ui_page(mention="KN6SKP")], ["00000005", "00000003", "00000001"])


class MentionApi(WebApiCase):
    def test_mentions_page_and_unread(self):
        now = int(time.time())
        self.peer_sends([
            peer_line(1, "@KN6SKP net starts at 7", channel=b"Net", epoch=now - 30),
            peer_line(2, "general chatter", epoch=now - 20),
            peer_line(3, "@kn6skp-1 copy that", call=b"N6ABC", channel=b"Ops", epoch=now - 10),
            peer_line(4, "@KN6SKP reminder to self", call=b"KN6SKP-7", epoch=now - 5),
        ])
        status, _, data = self.get("/api/messages?mention=kn6skp-3")
        self.assertEqual(status, 200)
        self.assertEqual([m["id"] for m in data["messages"]], ["00000004", "00000003", "00000001"])
        self.assertEqual(data["messages"][0]["mentions"], ["KN6SKP"])
        status, _, data = self.get("/api/search?q=copy&mention=KN6SKP")
        self.assertEqual([m["id"] for m in data["messages"]], ["00000003"])

        # Unread: after the Mentions mark and after the channel's own read mark,
        # and never one's own posts (any SSID).
        read = {"default": 0, "channels": {"Ops": 3}}
        _, _, data = self.post("/api/channels", {"read": read, "mentions": {"call": "KN6SKP", "after": 0}})
        self.assertEqual(data["mentions_unread"], [{"seq": 1, "channel": "Net"}])
        _, _, data = self.post("/api/channels", {"read": {"default": 0, "channels": {}},
                                                 "mentions": {"call": "KN6SKP", "after": 1}})
        self.assertEqual(data["mentions_unread"], [{"seq": 3, "channel": "Ops"}])
        status, _, data = self.post("/api/channels", {"read": read, "mentions": {"call": "bad call"}})
        self.assertEqual(status, 400)

    def test_call_signs_for_suggestions(self):
        now = int(time.time())
        self.peer_sends([peer_line(1, "a", call=b"w6eoc", epoch=now - 30), peer_line(2, "b", call=b"N6ABC", epoch=now - 20),
                         peer_line(3, "c", call=b"W6EOC", epoch=now - 10)])
        _, _, data = self.get("/api/callsigns")
        self.assertEqual([(c["call_sign"], c["epoch"]) for c in data["call_signs"]], [("W6EOC", now - 10), ("N6ABC", now - 20)])

    def test_from_filter(self):
        self.peer_sends([peer_line(1, "net check", call=b"W6EOC"), peer_line(2, "net check", call=b"N6ABC"),
                         peer_line(3, "other", call=b"w6eoc")])
        _, _, data = self.get("/api/search?q=from:w6eoc")
        self.assertEqual([m["id"] for m in data["messages"]], ["00000003", "00000001"])
        _, _, data = self.get("/api/search?q=net+FROM:W6EOC")
        self.assertEqual([m["id"] for m in data["messages"]], ["00000001"])
        self.assertEqual(data["query"]["from"], ["W6EOC"])
        _, _, data = self.get("/api/messages?call=n6abc")
        self.assertEqual([m["id"] for m in data["messages"]], ["00000002"])
        self.assertEqual(self.get("/api/search?q=from:bad%20sign")[0], 200)  # "sign" is a term; from:bad matches nobody


if __name__ == "__main__":
    unittest.main()
