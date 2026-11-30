# meshchat-server tests. MODIFIED VERSION OF MESHCHAT: derived from MeshChat
# (Lua) by Tim Wilkinson (KN6PLV) and Trevor Paskett (K7FPV).
# Part of AREDN -- Used for creating Amateur Radio Emergency Data Networks.
# Copyright (C) 2022 Tim Wilkinson; based on code (C) Trevor Paskett.
# GPLv3 with the AREDN Additional Terms; full notice in meshchat_server/__init__.py.

"""The cleanup tool: removing messages posted through nodes outside the zone."""

import contextlib
import io
import os
import sqlite3
import tempfile
import threading
import time
import unittest

from meshchat_server import cleanup, protocol
from meshchat_server.store import Store

NOW = int(time.time())


def line(n, node, text="m", channel=b""):
    return protocol.format_line(b"%08x" % n, str(NOW - 1000 + n).encode(), text.encode(), b"W6EOC", node, b"node",
                                channel)


class Cleanup(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.dir.name, "c.db")
        self.store = Store(self.db)  # stays open, as the running server's would
        self.lines = [line(1, b"kn6skp-relay", "mine"), line(2, b"KN6SKP-HAP", "from the hap"),
                      line(3, b"kn6skp-hap.local.mesh", "hap, full name"), line(4, b"AD6KV-01", "outside one"),
                      line(5, b"kj6weg-rpi", "outside two", b"Ops"), line(6, b"AD6KV-01", "outside three"),
                      b"00000007\t%d\tonly three fields" % NOW]  # not shown; left alone
        self.store.add_lines(self.lines, "kn6skp-hap", NOW)
        self.config = os.path.join(self.dir.name, "c.ini")
        self.write_config("kn6skp-hap")

    def tearDown(self):
        self.store.close()
        self.dir.cleanup()

    def write_config(self, keep):
        with open(self.config, "w") as f:
            f.write("[meshchat]\nzone = Marin Meshchat\nnode = kn6skp-relay\n[storage]\ndb_path = %s\n"
                    "[cleanup]\nkeep_nodes = %s\n" % (self.db, keep))

    def run_tool(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cleanup.main(["-c", self.config] + list(args))
        return code, out.getvalue() + err.getvalue()

    def texts(self):
        return sorted(r["text"] for r in self.store.ui_page(limit=50))

    def test_dry_run_changes_nothing(self):
        code, out = self.run_tool("--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("would remove 3 message(s) (AD6KV-01 2, kj6weg-rpi 1) and keep 3 from kn6skp-hap, kn6skp-relay", out)
        self.assertEqual(len(self.texts()), 6)

    def test_removes_outside_posts_and_keeps_them_out(self):
        code, out = self.run_tool()
        self.assertEqual(code, 0)
        self.assertIn("removed 3 message(s)", out)
        self.assertEqual(self.texts(), ["from the hap", "hap, full name", "mine"])  # any case, with or without .local.mesh
        self.assertEqual(self.store.message_count(), 4)  # the hidden line stays
        self.assertEqual(self.store.search(["outside"]), [])  # gone from search too
        self.assertEqual(self.store.add_lines(self.lines, "kn6skp-hap", NOW), [])  # a peer offering them again
        self.assertIn("nothing to remove; all 3 messages", self.run_tool()[1])

    def test_needs_keep_nodes(self):
        self.write_config("")
        code, out = self.run_tool()
        self.assertEqual(code, 2)
        self.assertIn("set [cleanup] keep_nodes", out)
        self.assertEqual(len(self.texts()), 6)

    def test_waits_for_the_server(self):
        # The server is in the middle of a write: the tool waits for it.
        other = sqlite3.connect(self.db, isolation_level=None)
        other.execute("BEGIN IMMEDIATE")
        removed = []
        worker = threading.Thread(target=lambda: removed.append(cleanup.remove_outside(self.db, ["kn6skp-hap", "kn6skp-relay"])))
        worker.start()
        time.sleep(0.3)
        self.assertEqual(removed, [])
        other.execute("COMMIT")
        other.close()
        worker.join(10)
        self.assertEqual(removed[0], ({"AD6KV-01": 2, "kj6weg-rpi": 1}, 3))


if __name__ == "__main__":
    unittest.main()
