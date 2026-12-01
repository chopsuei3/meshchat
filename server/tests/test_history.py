# meshchat-server tests. MODIFIED VERSION OF MESHCHAT: derived from MeshChat
# (Lua) by Tim Wilkinson (KN6PLV) and Trevor Paskett (K7FPV).
# Part of AREDN -- Used for creating Amateur Radio Emergency Data Networks.
# Copyright (C) 2022 Tim Wilkinson; based on code (C) Trevor Paskett.
# GPLv3 with the AREDN Additional Terms; full notice in meshchat_server/__init__.py.

"""Full history in the store (schema 2): paging, full-text search, counts."""

import os
import sqlite3
import tempfile
import unittest

from meshchat_server import protocol
from meshchat_server.store import SCHEMA_VERSION, Store

NOW = 1795900000


def line(n, epoch, text, call=b"W6EOC", node=b"W6EOC-HAP", channel=b""):
    return protocol.format_line(b"%08x" % n, str(epoch).encode(), protocol.escape_message(text.encode()), call, node,
                                b"node", channel)


class StoreCase(unittest.TestCase):
    store_class = Store

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "h.db")
        self.store = self.store_class(self.path)

    def tearDown(self):
        self.store.close()
        self.dir.cleanup()

    def add(self, lines):
        return self.store.add_lines(lines, "test", NOW)

    def ids(self, rows):
        return [r["id"] for r in rows]


class Paging(StoreCase):
    def test_newest_first_with_keyset_cursor(self):
        self.add([line(i, NOW - 1000 + i * 10, "m%d" % i) for i in range(25)])
        first = self.store.ui_page(limit=10)
        self.assertEqual(self.ids(first), ["%08x" % i for i in range(24, 14, -1)])
        last = first[-1]
        second = self.store.ui_page(before=(last["epoch"], last["seq"]), limit=10)
        self.assertEqual(self.ids(second), ["%08x" % i for i in range(14, 4, -1)])

    def test_equal_epochs_page_by_seq(self):
        self.add([line(i, NOW - 100, "same second %d" % i) for i in range(6)])
        seen = []
        before = None
        while True:
            page = self.store.ui_page(before=before, limit=4)
            seen += self.ids(page)
            if len(page) < 4:
                break
            before = (page[-1]["epoch"], page[-1]["seq"])
        self.assertEqual(sorted(seen), ["%08x" % i for i in range(6)])
        self.assertEqual(len(seen), 6)

    def test_channel_filter_and_hidden_lines(self):
        self.add([line(1, NOW - 50, "a", channel=b"Net"), line(2, NOW - 40, "b"), line(3, NOW - 30, "c", channel=b"Net"),
                  b"00000004\t%d\tonly three fields" % (NOW - 20)])
        self.assertEqual(self.ids(self.store.ui_page(channel="Net")), ["00000003", "00000001"])
        self.assertEqual(self.ids(self.store.ui_page(channel="")), ["00000002"])
        self.assertEqual(self.ids(self.store.ui_page()), ["00000003", "00000002", "00000001"])
        self.assertEqual(self.store.message_count(), 4)  # the hidden line still syncs
        self.assertEqual(self.store.ui_count(), 3)

    def test_fields_are_unescaped_text(self):
        self.add([line(1, NOW, 'two\nlines "quoted"', call=b"<b>X</b>", channel=b"Ops")])
        row = self.store.ui_page()[0]
        self.assertEqual((row["text"], row["call_sign"], row["channel"]), ('two\nlines "quoted"', "<b>X</b>", "Ops"))

    def test_after_counts_and_export(self):
        self.add([line(i, NOW - 100 + i, "m%d" % i, channel=b"Net" if i % 2 else b"") for i in range(1, 7)])
        self.assertEqual(self.ids(self.store.ui_after(4)), ["00000005", "00000006"])
        self.assertEqual(self.store.channel_counts(), {"": (3, 6), "Net": (3, 5)})
        self.assertEqual(self.store.count_after(2), 4)
        self.assertEqual(self.store.count_after(2, "Net"), 2)
        self.assertEqual(self.ids(self.store.export_rows("Net", NOW - 98, NOW - 94)), ["00000003", "00000005"])
        self.assertEqual(self.store.latest_seq(), 6)


class Search(StoreCase):
    def setUp(self):
        super().setUp()
        self.add([
            line(1, NOW - 500, "Net check in from Novato", call=b"KJ6NET", node=b"KJ6NET-NODE", channel=b"Net"),
            line(2, NOW - 400, "Wind gusting 35 mph", call=b"W6WX", node=b"W6WX-WX", channel=b"Weather"),
            line(3, NOW - 300, "Tunnel to the county EOC is down", call=b"N6ABC", node=b"N6ABC-RPI", channel=b"Ops"),
            line(4, NOW - 200, "100% packet loss, 50_50 split", call=b"N6ABC", node=b"N6ABC-RPI"),
            line(5, NOW - 100, "héllo 📡 from the summit", call=b"KM6XYZ", node=b"KN6SKP-HAP"),
        ])

    def find(self, *terms, **kwargs):
        return self.ids(self.store.search(list(terms), **kwargs))

    def test_text_call_sign_node_and_channel(self):
        self.assertEqual(self.find("county"), ["00000003"])
        self.assertEqual(self.find("kj6net"), ["00000001"])  # call sign, any case
        self.assertEqual(self.find("WX-WX"), ["00000002"])  # node
        self.assertEqual(self.find("weather"), ["00000002"])  # channel
        self.assertEqual(self.find("N6ABC", "loss"), ["00000004"])  # every term must match

    def test_short_terms_and_like_wildcards(self):
        self.assertEqual(self.find("in"), ["00000002", "00000001"])  # "Wind", "check in"
        self.assertEqual(self.find("%"), ["00000004"])
        self.assertEqual(self.find("_"), ["00000004"])
        self.assertEqual(self.find("0_5"), ["00000004"])

    def test_unicode_and_quotes(self):
        self.assertEqual(self.find("héllo"), ["00000005"])
        self.assertEqual(self.find('"summit'), [])
        self.assertEqual(self.find("📡"), ["00000005"])

    def test_dates_channel_and_cursor(self):
        self.assertEqual(self.find("N6ABC", ranges=[(NOW - 350, NOW - 250)]), ["00000003"])
        self.assertEqual(self.find("N6ABC", ranges=[(NOW - 350, NOW - 250), (NOW - 210, NOW - 190)]),
                         ["00000004", "00000003"])
        self.assertEqual(self.find("N6ABC", channel="Ops"), ["00000003"])
        first = self.store.search(["N6ABC"], limit=1)[0]
        self.assertEqual(self.find("N6ABC", before=(first["epoch"], first["seq"])), ["00000003"])

    def test_delete_keeps_the_index_in_step(self):
        # What the field cleanup command does: plain DELETEs from another connection.
        db = sqlite3.connect(self.path)
        db.execute("DELETE FROM messages WHERE id = '00000003'")
        db.commit()
        db.close()
        self.assertEqual(self.find("county"), [])
        self.add([line(6, NOW, "county EOC back up", call=b"N6ABC", node=b"N6ABC-RPI")])
        self.assertEqual(self.find("county"), ["00000006"])


class SearchWithoutTrigram(Search):
    class store_class(Store):
        FTS_TOKENIZERS = ("unicode61",)

    def test_mode(self):
        self.assertEqual(self.store.fts, "unicode61")

    # Word tokens match whole words and word starts, not inner substrings.
    def test_text_call_sign_node_and_channel(self):
        self.assertEqual(self.find("county"), ["00000003"])
        self.assertEqual(self.find("kj6net"), ["00000001"])
        self.assertEqual(self.find("weather"), ["00000002"])
        self.assertEqual(self.find("N6ABC", "loss"), ["00000004"])
        self.assertEqual(self.find("coun"), ["00000003"])  # prefix
        self.assertEqual(self.find("ounty"), [])  # inner substring

    def test_short_terms_and_like_wildcards(self):
        self.assertEqual(self.find("in"), ["00000001"])
        self.assertEqual(self.find("%"), ["00000004"])
        self.assertEqual(self.find("_"), ["00000004"])

    def test_unicode_and_quotes(self):
        self.assertEqual(self.find("héllo"), ["00000005"])
        self.assertEqual(self.find('"summit'), ["00000005"])  # punctuation is not part of a word


class SearchWithoutFts(Search):
    class store_class(Store):
        FTS_TOKENIZERS = ()

    def test_mode(self):
        self.assertIsNone(self.store.fts)


class Migration(unittest.TestCase):
    def test_schema_1_database_is_upgraded_in_place(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "old.db")
            db = sqlite3.connect(path)
            db.executescript("""
                CREATE TABLE messages (seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, idnum INTEGER NOT NULL,
                    epoch NUMERIC NOT NULL, raw BLOB NOT NULL, received INTEGER NOT NULL, source TEXT NOT NULL);
                CREATE TABLE meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO meta VALUES ('schema_version', '1');
            """)
            raw = line(7, NOW, "from before the upgrade", channel=b"Net")
            db.execute("INSERT INTO messages (id, idnum, epoch, raw, received, source) VALUES (?, ?, ?, ?, ?, ?)",
                       ("00000007", 7, NOW, raw, NOW, "kn6skp-hap"))
            db.commit()
            db.close()
            store = Store(path)
            try:
                self.assertEqual(store.get_meta("schema_version"), str(SCHEMA_VERSION))
                self.assertEqual(store.ui_page()[0]["text"], "from before the upgrade")
                self.assertEqual(store.window(NOW, 500), [raw])  # sync bytes untouched
                self.assertEqual([r["id"] for r in store.search(["upgrade"])], ["00000007"])
            finally:
                store.close()
            store = Store(path)  # opening again changes nothing
            try:
                self.assertEqual(store.ui_count(), 1)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
