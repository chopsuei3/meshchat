# meshchat-server tests. MODIFIED VERSION OF MESHCHAT: derived from MeshChat
# (Lua) by Tim Wilkinson (KN6PLV) and Trevor Paskett (K7FPV).
# Part of AREDN -- Used for creating Amateur Radio Emergency Data Networks.
# Copyright (C) 2022 Tim Wilkinson; based on code (C) Trevor Paskett.
# GPLv3 with the AREDN Additional Terms; full notice in meshchat_server/__init__.py.

"""Channel cleanup on this server: archive (and unarchive on a new
message), auto-archive, purge outside the sync window, the banner, and the
admin checks in front of them."""

import os
import random
import tempfile
import time
import unittest

from meshchat_server import protocol
from meshchat_server.admin import Admin, hash_password, verify_password
from meshchat_server.api import Api, State
from meshchat_server.config import Config, parse_cidrs
from meshchat_server.housekeeping import Housekeeper
from meshchat_server.store import Store
from tests.test_webapi import XSS, WebApiCase, peer_line

DAY = 86400


class FakeRequest:
    def __init__(self, ip, cookie=""):
        self.peer = (ip, 50000)
        self.headers = {"cookie": cookie} if cookie else {}

    def header(self, name, default=""):
        return self.headers.get(name, default)


class AdminAccess(unittest.TestCase):
    def test_cidr_check(self):
        cfg = Config(zone="z", node="n", admin_cidrs=parse_cidrs("10.54.0.0/16, 127.0.0.1, fd00::/8"))
        admin = Admin(cfg)
        for ip, allowed in [("10.54.3.9", True), ("10.55.0.1", False), ("127.0.0.1", True), ("127.0.0.2", False),
                            ("::ffff:10.54.1.1", True), ("::ffff:192.168.1.1", False), ("fd12::1", True),
                            ("::1", False), ("garbage", False)]:
            self.assertEqual(admin.address_allowed(FakeRequest(ip)), allowed, ip)
            self.assertEqual(admin.is_admin(FakeRequest(ip)), allowed, ip)

    def test_password_session_is_tied_to_the_address(self):
        cfg = Config(zone="z", node="n", admin_cidrs=parse_cidrs("10.0.0.0/8"),
                     admin_password_hash=hash_password("s3cret", iterations=1000))
        clock = [1000.0]
        admin = Admin(cfg, clock=lambda: clock[0])
        self.assertFalse(admin.is_admin(FakeRequest("10.1.1.1")))
        _, header = admin.start_session(FakeRequest("10.1.1.1"))
        cookie = header.split(";")[0]
        self.assertTrue(admin.is_admin(FakeRequest("10.1.1.1", cookie)))
        self.assertFalse(admin.is_admin(FakeRequest("10.1.1.2", cookie)))  # someone else replaying it
        self.assertFalse(admin.is_admin(FakeRequest("192.168.1.1", cookie)))
        clock[0] += 13 * 3600
        self.assertFalse(admin.is_admin(FakeRequest("10.1.1.1", cookie)))  # expired

    def test_password_hash(self):
        stored = hash_password("correct horse", iterations=1000)
        self.assertTrue(stored.startswith("pbkdf2_sha256$1000$"))
        self.assertTrue(verify_password("correct horse", stored))
        self.assertFalse(verify_password("Correct horse", stored))
        self.assertFalse(verify_password("x", "not a hash"))


class AdminApi(WebApiCase):
    def setUp(self):
        super().setUp()
        self.peer_sends([peer_line(1, "net tonight", channel=b"Net"), peer_line(2, "ops", channel=b"Ops")])

    def archive(self, channel, archived=True, **kwargs):
        return self.post("/api/admin/archive", {"channel": channel, "archived": archived}, **kwargs)

    def test_denied_from_other_addresses(self):
        self.cfg.admin_cidrs = parse_cidrs("10.0.0.0/8")
        self.assertEqual(self.get("/api/config")[2]["admin"], {"allowed": False, "password": False, "active": False})
        for status, _, data in (self.archive("Net"), self.post("/api/admin/banner", {"text": "x"}),
                                self.get("/api/admin/purge?channel=Net"),
                                self.post("/api/admin/purge", {"channel": "Net", "expect": 0}),
                                self.post("/api/admin/login", {"password": "x"})):
            self.assertEqual(status, 403, data)
        self.assertEqual(self.store.archived_channels(), [])
        self.assertEqual(self.state.banner()["text"], "")

    def test_allowed_by_address(self):
        self.assertEqual(self.get("/api/config")[2]["admin"], {"allowed": True, "password": False, "active": True})
        status, _, data = self.archive("Net")
        self.assertEqual((status, data["all_archived"]), (200, ["Net"]))
        self.assertEqual(self.archive("Nope")[0], 404)
        self.assertEqual(self.archive("")[0], 400)
        self.assertEqual(self.archive("Net", "yes")[0], 400)

    def test_password_sign_in(self):
        self.cfg.admin_password_hash = hash_password("s3cret", iterations=1000)
        self.assertEqual(self.get("/api/config")[2]["admin"], {"allowed": True, "password": True, "active": False})
        self.assertEqual(self.archive("Net")[0], 401)
        with self.assertLogs("meshchat.webapi", "WARNING"):
            self.assertEqual(self.post("/api/admin/login", {"password": "wrong"})[0], 401)
        status, headers, data = self.post("/api/admin/login", {"password": "s3cret"})
        self.assertEqual((status, data["admin"]["active"]), (200, True))
        cookie = headers["set-cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        jar = "Cookie: %s\r\n" % cookie.split(";")[0]
        self.assertTrue(self.get("/api/config", headers=jar)[2]["admin"]["active"])
        self.assertEqual(self.archive("Net", headers=jar)[0], 200)
        status, headers, _ = self.post("/api/admin/logout", {}, headers=jar)
        self.assertIn("Max-Age=0", headers["set-cookie"])
        self.assertEqual(self.archive("Ops", headers=jar)[0], 401)

    def test_login_attempts_are_limited(self):
        self.cfg.admin_password_hash = hash_password("s3cret", iterations=1000)
        with self.assertLogs("meshchat.webapi", "WARNING"):
            codes = [self.post("/api/admin/login", {"password": "guess%d" % i})[0] for i in range(7)]
        self.assertEqual(codes[:5], [401] * 5)
        self.assertEqual(codes[5:], [429, 429])

    def test_posts_from_other_sites_are_refused(self):
        evil = "Origin: http://evil.local.mesh\r\n"
        self.assertEqual(self.archive("Net", headers=evil)[0], 403)
        self.assertEqual(self.post("/api/send", {"message": "hi", "call_sign": "kn6skp"}, headers=evil)[0], 403)
        self.assertEqual(self.archive("Net", headers="Origin: http://x\r\n")[0], 200)  # this host (Host: x)
        self.assertEqual(self.post("/api/admin/archive", b"channel=Net&archived=true",
                                   content_type="application/x-www-form-urlencoded")[0], 415)

    def test_banner(self):
        status, _, data = self.post("/api/admin/banner", {"text": "Net tonight 19:00 on #Net " + XSS})
        self.assertEqual(status, 200)
        banner = self.get("/api/config")[2]["banner"]
        self.assertTrue(banner["text"].endswith(XSS))
        self.assertNotIn("<script", banner["html"])
        self.assertNotIn("<img", banner["html"])
        self.assertEqual(self.post("/api/admin/banner", {"text": "x" * 501})[0], 400)
        self.assertEqual(self.post("/api/admin/banner", {"text": "a\x07b"})[0], 400)
        self.post("/api/admin/banner", {"text": ""})
        self.assertEqual(self.get("/api/config")[2]["banner"], {"text": "", "html": "", "epoch": banner["epoch"]})


class Archive(WebApiCase):
    def channels(self):
        return {c["name"]: c for c in self.get("/api/channels")[2]["channels"]}

    def test_archive_hides_but_keeps_and_syncs(self):
        now = int(time.time())
        self.peer_sends([peer_line(1, "old net", channel=b"Net", epoch=now - 100)])
        before = self.cgi_raw()
        self.store.set_archived("Net", True, now)
        self.assertTrue(self.channels()["Net"]["archived"])
        self.assertEqual(self.store.archived_channels(), ["Net"])
        self.assertEqual(self.cgi_raw(), before)  # still served to peers, unchanged
        self.assertEqual([m["id"] for m in self.get("/api/messages?channel=Net")[2]["messages"]], ["00000001"])

    def test_new_message_unarchives(self):
        now = int(time.time())
        self.peer_sends([peer_line(1, "old net", channel=b"Net", epoch=now - 100)])
        self.store.set_archived("Net", True, now)
        # An old message arriving late does not count...
        self.peer_sends([peer_line(2, "late", channel=b"Net", epoch=now - 200)])
        self.assertEqual(self.store.archived_channels(), ["Net"])
        # ...a new one does, from a peer or from this server's UI.
        self.peer_sends([peer_line(3, "new net", channel=b"Net", epoch=now - 10)])
        self.assertEqual(self.store.archived_channels(), [])
        self.store.set_archived("Net", True, now)
        self.assertEqual(self.send("back again", channel="Net")[0], 200)
        self.assertEqual(self.store.archived_channels(), [])
        self.assertIn("#Net unarchived: a new message arrived", [e["text"] for e in self.state.events])

    def test_auto_archive(self):
        now = int(time.time())
        self.peer_sends([peer_line(1, "quiet", channel=b"Old", epoch=now - 40 * DAY),
                         peer_line(2, "quiet net", channel=b"Net", epoch=now - 40 * DAY),
                         peer_line(3, "nobody", channel=b"", epoch=now - 40 * DAY),
                         peer_line(4, "busy", channel=b"Busy", epoch=now - 2 * DAY)])
        keeper = Housekeeper(self.cfg, self.state, clock=lambda: now)
        self.assertEqual(keeper.auto_archive(now), ["Old"])  # the nets channel and "" are exempt
        self.assertEqual(self.store.archived_channels(), ["Old"])
        self.assertTrue(self.store.channel_states()["Old"]["auto"])
        # An admin unarchives it: it stays for auto_archive_days, then goes again.
        self.store.set_archived("Old", False, now)
        self.assertEqual(keeper.auto_archive(now + DAY), [])
        self.assertEqual(sorted(keeper.auto_archive(now + 31 * DAY)), ["Busy", "Old"])
        self.cfg.auto_archive_days = 0
        self.store.set_archived("Old", False, now + 31 * DAY)
        self.loop.run_until_complete(keeper.tick())  # 0 days: never
        self.assertEqual(self.store.archived_channels(), ["Busy"])

    def cgi_raw(self):
        return self.request("GET", "/cgi-bin/meshchat?action=messages_raw")[2]


def stock_line(n, epoch, channel, text="m"):
    return protocol.format_line(b"%08x" % n, str(epoch).encode(), text.encode(), b"W6EOC", b"W6EOC-HAP", b"node",
                                channel.encode())


class Purge(unittest.TestCase):
    """Purging never changes what peers see: messages_raw, its MD5, and
    messages_version stay byte-identical."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.now = 1795900000
        self.cfg = Config(zone="Z", node="kn6skp-relay", db_path=os.path.join(self.dir.name, "p.db"), window_size=20)
        self.store = Store(self.cfg.db_path)
        self.state = State(self.cfg, self.store, clock=lambda: self.now)
        self.api = Api(self.cfg, self.store, self.state)

    def tearDown(self):
        self.store.close()
        self.dir.cleanup()

    def peer_view(self):
        self.state._window = None
        window = self.state.window()
        return window.body, window.md5, window.version

    def test_window_guard_and_counts(self):
        old, new = self.now - 30 * DAY, self.now - DAY
        lines = [stock_line(i, old + i, "Old") for i in range(30)]  # 30 old messages
        lines += [stock_line(100 + i, new + i, "Net") for i in range(15)]  # the newest 15 are in the window...
        lines += [stock_line(200 + i, old + 100 + i, "Net") for i in range(5)]  # ...and these 5 fill it up
        self.state.add_lines(lines, "kn6skp-hap")
        # Window: 15 new Net + the 5 newest of the rest (Net 200-204), so all of
        # Old is outside it and old enough.
        counts = self.store.purge_counts("Old", self.now, 20, 7 * DAY)
        self.assertEqual(counts, {"total": 30, "in_window": 0, "too_new": 0, "purgeable": 30})
        counts = self.store.purge_counts("Net", self.now, 20, 7 * DAY)
        self.assertEqual(counts, {"total": 20, "in_window": 20, "too_new": 0, "purgeable": 0})
        # With a bigger window some of Old would come back on the next sync: refused.
        self.assertEqual(self.store.purge_counts("Old", self.now, 40, 7 * DAY)["in_window"], 20)
        # The minimum age keeps recent messages outside the window.
        self.assertEqual(self.store.purge_counts("Old", self.now, 20, 31 * DAY)["too_new"], 30)

        before = self.peer_view()
        self.assertEqual(self.store.purge("Net", self.now, 20, 7 * DAY), 0)
        self.assertEqual(self.store.purge("Old", self.now, 20, 7 * DAY), 30)
        self.assertEqual(self.peer_view(), before)
        self.assertEqual(self.store.ui_page(channel="Old"), [])
        # A peer that still has them can't bring them back, and the window stays.
        self.assertEqual(self.state.add_lines(lines, "kn6skp-hap"), [])
        self.assertEqual(self.peer_view(), before)
        self.assertTrue(self.store.has_id("00000003"))  # an id taken by a purged message stays taken

    def test_purge_never_changes_the_sync_window(self):
        rng = random.Random(1795)
        channels = ["", "Net", "Ops", "Old"]
        for scenario in range(25):
            self.store.db.execute("DELETE FROM messages")
            self.store.db.execute("DELETE FROM purged")
            self.store.db.commit()
            size = rng.choice([5, 20, 50])
            self.cfg.window_size = size
            lines, n = [], 0
            for _ in range(rng.randint(1, 120)):
                n += rng.randint(1, 3)
                # Ties on epoch (and ids sharing a number) exercise the window's tie-breaks.
                epoch = self.now - rng.choice([0, 1, 2, 3 * DAY, 10 * DAY, 40 * DAY]) - rng.randint(0, 2)
                msg_id = b"%08x" % n if rng.random() < 0.9 else b"%x" % n
                lines.append(protocol.format_line(msg_id, str(epoch).encode(), b"m%d" % n, b"W6EOC", b"W6EOC-HAP",
                                                  b"node", rng.choice(channels).encode()))
            self.state.add_lines(lines, "test")
            before = self.peer_view()
            for channel in rng.sample(channels + [None], len(channels) + 1):  # None: every channel at once
                min_age = rng.choice([0, DAY, 7 * DAY])
                expected = self.store.purge_counts(channel, self.now, size, min_age)["purgeable"]
                self.assertEqual(self.store.purge(channel, self.now, size, min_age), expected)
                self.assertEqual(self.peer_view(), before, (scenario, channel))
                self.assertEqual(self.store.purge_counts(channel, self.now, size, min_age)["purgeable"], 0)
            self.state.add_lines(lines, "test")  # a peer offering everything again
            self.assertEqual(self.peer_view(), before, scenario)


class PurgeApi(WebApiCase):
    def setUp(self):
        super().setUp()
        self.cfg.window_size = 10
        now = int(time.time())
        self.peer_sends([peer_line(i, "old %d" % i, channel=b"Old", epoch=now - 30 * DAY + i) for i in range(1, 9)]
                        + [peer_line(100 + i, "recent", channel=b"Old", epoch=now - 3 * DAY + i) for i in range(3)]
                        + [peer_line(200 + i, "net", channel=b"Net", epoch=now - 60 + i) for i in range(10)])

    def test_preview_confirm_and_purge(self):
        raw = self.request("GET", "/cgi-bin/meshchat?action=messages_raw")
        version = self.request("GET", "/cgi-bin/meshchat?action=messages_version")[2]
        status, _, counts = self.get("/api/admin/purge?channel=Old")
        self.assertEqual(status, 200)
        self.assertEqual({k: counts[k] for k in ("total", "in_window", "too_new", "purgeable")},
                         {"total": 11, "in_window": 0, "too_new": 3, "purgeable": 8})
        self.assertEqual(self.post("/api/admin/purge", {"channel": "Old"})[0], 400)  # no confirmation
        status, _, data = self.post("/api/admin/purge", {"channel": "Old", "expect": 5})
        self.assertEqual((status, data["counts"]["purgeable"]), (409, 8))
        self.assertEqual(self.store.ui_count(), 21)
        status, _, data = self.post("/api/admin/purge", {"channel": "Old", "expect": 8})
        self.assertEqual((status, data["purged"]), (200, 8))
        self.assertEqual([m["text"] for m in self.get("/api/messages?channel=Old")[2]["messages"]], ["recent"] * 3)
        self.assertEqual(self.request("GET", "/cgi-bin/meshchat?action=messages_raw"), raw)
        self.assertEqual(self.request("GET", "/cgi-bin/meshchat?action=messages_version")[2], version)
        # Inside the window, or nothing left: refused.
        self.assertEqual(self.get("/api/admin/purge?channel=Net")[2]["in_window"], 10)
        self.assertEqual(self.post("/api/admin/purge", {"channel": "Net", "expect": 0})[0], 400)
        self.assertEqual(self.post("/api/admin/purge", {"channel": "Old", "expect": 0})[0], 400)

    def test_no_channel_and_all_channels(self):
        now = int(time.time())
        self.peer_sends([peer_line(300 + i, "old general %d" % i, epoch=now - 20 * DAY + i) for i in range(4)])
        raw = self.request("GET", "/cgi-bin/meshchat?action=messages_raw")
        version = self.request("GET", "/cgi-bin/meshchat?action=messages_version")[2]
        counts = self.get("/api/admin/purge?channel=")[2]
        self.assertEqual((counts["total"], counts["purgeable"], counts["all"]), (4, 4, False))
        counts = self.get("/api/admin/purge?all=1")[2]
        self.assertEqual({k: counts[k] for k in ("total", "in_window", "too_new", "purgeable", "all", "channel")},
                         {"total": 25, "in_window": 10, "too_new": 3, "purgeable": 12, "all": True, "channel": None})
        self.assertEqual(self.post("/api/admin/purge", {"channel": "", "expect": 4})[2]["purged"], 4)
        status, _, data = self.post("/api/admin/purge", {"all": True, "expect": 12})
        self.assertEqual((status, data["counts"]["purgeable"]), (409, 8))  # the 4 are gone already
        status, _, data = self.post("/api/admin/purge", {"all": True, "expect": 8})
        self.assertEqual((status, data["purged"], data["counts"]["purgeable"]), (200, 8, 0))
        self.assertEqual(self.store.ui_count(), 13)  # the window's 10 and 3 too new
        self.assertEqual(self.request("GET", "/cgi-bin/meshchat?action=messages_raw"), raw)
        self.assertEqual(self.request("GET", "/cgi-bin/meshchat?action=messages_version")[2], version)
        self.assertEqual(self.post("/api/admin/purge", {"all": True, "expect": 0})[0], 400)
        self.assertIn("8 old message(s) purged from all channels by an admin", [e["text"] for e in self.state.events])
        self.assertIn("4 old message(s) purged from posts to no channel by an admin", [e["text"] for e in self.state.events])

    def test_denied_without_admin(self):
        self.cfg.admin_cidrs = parse_cidrs("10.0.0.0/8")
        self.assertEqual(self.post("/api/admin/purge", {"channel": "Old", "expect": 8})[0], 403)
        self.assertEqual(self.post("/api/admin/purge", {"all": True, "expect": 8})[0], 403)
        self.assertEqual(self.get("/api/admin/purge?all=1")[0], 403)
        self.assertEqual(self.store.ui_count(), 21)


if __name__ == "__main__":
    unittest.main()
