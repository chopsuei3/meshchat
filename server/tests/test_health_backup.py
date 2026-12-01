# meshchat-server tests. MODIFIED VERSION OF MESHCHAT: derived from MeshChat
# (Lua) by Tim Wilkinson (KN6PLV) and Trevor Paskett (K7FPV).
# Part of AREDN -- Used for creating Amateur Radio Emergency Data Networks.
# Copyright (C) 2022 Tim Wilkinson; based on code (C) Trevor Paskett.
# GPLv3 with the AREDN Additional Terms; full notice in meshchat_server/__init__.py.

"""/api/health for monitors, and the nightly SQLite backup."""

import datetime
import os
import sqlite3
import tempfile
import time
import unittest

from meshchat_server import housekeeping
from meshchat_server.api import State
from meshchat_server.config import Config
from meshchat_server.housekeeping import Housekeeper, backup, prune
from meshchat_server.store import Store
from tests.test_webapi import WebApiCase, peer_line


class Health(WebApiCase):
    def peer(self, **fields):
        now = self.state.now()
        entry = {"node": "kn6skp-hap", "host": "kn6skp-hap.local.mesh", "port": "8080", "platform": "node",
                 "last_sync": now - 5, "last_match": now - 5, "version_match": True, "error": None}
        entry.update(fields)
        self.state.peers["kn6skp-hap:8080"] = entry

    def health(self):
        status, _, data = self.get("/api/health")
        return status, data

    def test_healthy(self):
        self.peer()
        status, data = self.health()
        self.assertEqual(status, 200, data)
        self.assertEqual((data["status"], data["problems"], data["db_ok"]), ("ok", [], True))
        self.assertEqual(data["peers"], {"in_sync": 1, "total": 1})
        self.assertEqual(data["last_sync_age"], 5)
        self.assertEqual(data["discovery"], {"configured": False, "reachable": None})
        self.assertEqual(self.request("HEAD", "/api/health")[0], 200)

    def test_versions_differing_for_a_cycle_is_not_a_problem(self):
        self.peer(version_match=False, last_match=self.state.now() - 30)
        self.assertEqual(self.health()[0], 200)

    def test_degraded(self):
        now = self.state.now()
        cases = [
            ({}, "no peers to sync with"),
            ({"error": "connection refused"}, "1 of 1 peers not in sync"),
            ({"version_match": False, "last_match": now - 600}, "1 of 1 peers not in sync"),
            ({"last_match": None}, "1 of 1 peers not in sync"),
        ]
        for fields, problem in cases:
            self.state.peers.clear()
            if fields:
                self.peer(**fields)
            status, data = self.health()
            self.assertEqual((status, data["status"]), (503, "degraded"), fields)
            self.assertIn(problem, data["problems"])

    def test_discovery_and_database(self):
        self.peer()
        self.state.discovery.update(configured=True, ok=False, error="timed out")
        status, data = self.health()
        self.assertEqual(status, 503)
        self.assertEqual(data["discovery"], {"configured": True, "reachable": False})
        self.assertIn("discovery unreachable: timed out", data["problems"])
        self.state.discovery.update(ok=True)
        self.assertEqual(self.health()[0], 200)
        real = self.store.db
        broken = sqlite3.connect(":memory:")
        broken.close()
        self.store.db = broken
        try:
            status, data = self.health()
        finally:
            self.store.db = real
        self.assertEqual((status, data["db_ok"]), (503, False))


class Backup(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.cfg = Config(zone="Z", node="n", db_path=os.path.join(self.dir.name, "live.db"), backup_keep=7)
        self.store = Store(self.cfg.db_path)
        self.state = State(self.cfg, self.store)
        now = int(time.time())
        self.state.add_lines([peer_line(i, "message %d" % i, channel=b"Net" if i % 3 else b"", epoch=now - i)
                              for i in range(1, 801)], "test")
        self.state.add_lines([b"00000999\t%d\tonly three fields" % now], "test")  # syncs, never shown

    def tearDown(self):
        self.store.close()
        self.dir.cleanup()

    def test_backup_restores_to_the_same_rows(self):
        backups = os.path.join(self.dir.name, "backups")
        path = backup(self.cfg.db_path, backups, 7)
        self.assertRegex(os.path.basename(path), r"\Ameshchat-\d{8}-\d{6}\.db\Z")
        self.assertEqual(os.listdir(backups), [os.path.basename(path)])  # one file, no -wal
        # Restore: the copy is opened where the database was.
        restored = os.path.join(self.dir.name, "restored.db")
        with open(path, "rb") as src, open(restored, "wb") as dst:
            dst.write(src.read())
        copy = Store(restored)
        try:
            for table in ("messages", "local_users", "remote_users", "meta"):
                sql = "SELECT COUNT(*) FROM %s" % table
                self.assertEqual(copy.db.execute(sql).fetchone(), self.store.db.execute(sql).fetchone(), table)
            self.assertEqual(copy.message_count(), 801)
            now = int(time.time())
            self.assertEqual(copy.window(now, 500), self.store.window(now, 500))
            self.assertEqual(copy.search(["message"], limit=1000), self.store.search(["message"], limit=1000))
        finally:
            copy.close()

    def test_backup_while_writing_and_keep_the_newest(self):
        backups = os.path.join(self.dir.name, "backups")
        for day in range(10):
            stamp = time.mktime((2026, 11, 1 + day, 3, 30, 0, 0, 0, -1))
            backup(self.cfg.db_path, backups, 7, now=stamp)
            self.state.add_lines([peer_line(2000 + day, "more")], "test")
        names = sorted(os.listdir(backups))
        self.assertEqual(len(names), 7)
        self.assertEqual(names[0], time.strftime("meshchat-%Y%m%d-%H%M%S.db",
                                                 time.gmtime(time.mktime((2026, 11, 4, 3, 30, 0, 0, 0, -1)))))
        open(os.path.join(backups, "notes.txt"), "w").close()  # other files are left alone
        prune(backups, 2)
        self.assertEqual(sorted(os.listdir(backups)), names[-2:] + ["notes.txt"])

    def test_scheduler(self):
        self.cfg.backup_time = (3, 30)
        keeper = Housekeeper(self.cfg, self.state)
        day = datetime.datetime(2026, 11, 29)
        at = lambda h, m: day.replace(hour=h, minute=m).timestamp()
        self.assertTrue(keeper.backup_due(at(3, 30)))  # never backed up
        self.assertTrue(keeper.backup_due(at(14, 0)))  # missed at 03:30 (server was down): now
        self.assertFalse(keeper.backup_due(at(3, 29)))
        path = self.loop_run(keeper.run_backup(at(3, 31)))
        self.assertTrue(os.path.exists(path))
        self.assertTrue(path.startswith(os.path.join(self.dir.name, "backups")))
        self.assertFalse(keeper.backup_due(at(23, 59)))
        self.assertTrue(keeper.backup_due(at(3, 30) + 86400))
        self.cfg.backup_keep = 0
        self.assertFalse(keeper.backup_due(at(3, 30) + 86400))

    def test_images_are_copied_beside_the_backups(self):
        source = os.path.join(self.dir.name, "images")
        os.makedirs(source)
        for name in ("aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb"):
            with open(os.path.join(source, name + ".jpg"), "wb") as f:
                f.write(name.encode())
        keeper = Housekeeper(self.cfg, self.state)
        self.loop_run(keeper.run_backup(time.time()))
        copies = os.path.join(self.dir.name, "backups", "images")
        self.assertEqual(sorted(os.listdir(copies)), ["aaaaaaaaaaaaaaaa.jpg", "bbbbbbbbbbbbbbbb.jpg"])
        os.remove(os.path.join(source, "aaaaaaaaaaaaaaaa.jpg"))  # an admin removed it
        self.assertEqual(housekeeping.mirror_images(source, copies), 0)
        self.assertEqual(os.listdir(copies), ["bbbbbbbbbbbbbbbb.jpg"])

    def test_failure_is_logged_not_raised(self):
        self.cfg.backup_dir = os.path.join(self.dir.name, "file-in-the-way")
        open(self.cfg.backup_dir, "w").close()
        keeper = Housekeeper(self.cfg, self.state)
        with self.assertLogs("meshchat.housekeeping", "ERROR"):
            self.assertIsNone(self.loop_run(keeper.run_backup(time.time())))
        self.assertIn("backup to", self.state.events[0]["text"])

    @staticmethod
    def loop_run(coro):
        import asyncio
        return asyncio.run(coro)


if __name__ == "__main__":
    unittest.main()
