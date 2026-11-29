# meshchat-server tests. MODIFIED VERSION OF MESHCHAT: derived from MeshChat
# (Lua) by Tim Wilkinson (KN6PLV) and Trevor Paskett (K7FPV).
# Part of AREDN -- Used for creating Amateur Radio Emergency Data Networks.
# Copyright (C) 2022 Tim Wilkinson; based on code (C) Trevor Paskett.
# GPLv3 with the AREDN Additional Terms; full notice in meshchat_server/__init__.py.

"""Unit tests for the wire-format rules, checked against the Lua source."""

import hashlib
import os
import random
import tempfile
import unittest

from meshchat_server import protocol
from meshchat_server.store import Store

NOW = 1795900000
MONTH = protocol.VALID_FUTURE_MESSAGE_TIME


def line(msg_id, epoch, message=b"hi", call=b"KN6SKP", node=b"kn6skp-hap", platform=b"node", channel=b""):
    if isinstance(msg_id, str):
        msg_id = msg_id.encode()
    return protocol.format_line(msg_id, str(epoch).encode(), message, call, node, platform, channel)


class LineFormat(unittest.TestCase):
    def test_escape_matches_send_message(self):
        # gsub("\n", "\\n"), then gsub('"', '\\"'), then gsub("\t", " ")
        self.assertEqual(protocol.escape_message(b'a\nb"c\td'), b'a\\nb\\"c d')

    def test_escape_leaves_backslash_and_cr(self):
        self.assertEqual(protocol.escape_message(b"x\\y\r\nz"), b"x\\y\r\\nz")

    def test_escape_combined(self):
        # Existing backslashes are not escaped, so \" typed by a user and a
        # real quote come out the same.
        self.assertEqual(protocol.escape_message(b'"\n"'), b'\\"\\n\\"')
        self.assertEqual(protocol.escape_message(b'\\"'), b'\\\\"')

    def test_format_line(self):
        got = protocol.format_line(b"0a1b2c3d", b"1795900000", b"hello", b"KN6SKP", b"kn6skp-relay", b"pi", b"Ops")
        self.assertEqual(got, b"0a1b2c3d\t1795900000\thello\tKN6SKP\tkn6skp-relay\tpi\tOps")

    def test_format_line_empty_channel_keeps_trailing_tab(self):
        self.assertTrue(line("0a1b2c3d", NOW).endswith(b"\tnode\t"))

    def test_unescape_round_trip_for_ui(self):
        msg = b'say "hi"\nbye'
        parsed = protocol.parse_ui_message(line("0a1b2c3d", NOW, protocol.escape_message(msg)))
        self.assertEqual(parsed["message"], 'say "hi"\nbye')

    def test_ui_pattern_tab_split(self):
        parsed = protocol.parse_ui_message(b"0a1b2c3d\t1795900000\tm\tKN6SKP\tnode1\tpi\tOps")
        self.assertEqual(parsed, {"id": "0a1b2c3d", "epoch": 1795900000, "message": "m", "call_sign": "KN6SKP",
                                  "node": "node1", "platform": "pi", "channel": "Ops"})

    def test_ui_pattern_rejects_what_lua_rejects(self):
        # (.+) needs a non-empty message; channel is %S* so a space breaks it.
        self.assertIsNone(protocol.parse_ui_message(b"0a1b2c3d\t1795900000\t\tKN6SKP\tn\tpi\t"))
        self.assertIsNone(protocol.parse_ui_message(b"0a1b2c3d\t1795900000\tm\tKN6SKP\tn\tpi\tmy chan"))
        # Lua's $ is end of string; a trailing CR is whitespace, so %S* fails.
        self.assertIsNone(protocol.parse_ui_message(b"0a1b2c3d\t1795900000\tm\tKN6SKP\tn\tpi\tOps\r"))

    def test_split_and_join_lines(self):
        self.assertEqual(protocol.split_lines(b"a\nb\n"), [b"a", b"b"])
        self.assertEqual(protocol.split_lines(b"a\nb"), [b"a", b"b"])
        self.assertEqual(protocol.split_lines(b"a\n\nb\n"), [b"a", b"", b"b"])
        self.assertEqual(protocol.split_lines(b""), [])
        self.assertEqual(protocol.join_lines([b"a", b"b"]), b"a\nb\n")
        self.assertEqual(protocol.join_lines([]), b"")

    def test_lua_tonumber(self):
        self.assertEqual(protocol.lua_tonumber(b"1795900000"), 1795900000)
        self.assertEqual(protocol.lua_tonumber(b" 12 "), 12)
        self.assertEqual(protocol.lua_tonumber(b"0x10"), 16)
        self.assertEqual(protocol.lua_tonumber(b"1e3"), 1000)
        self.assertEqual(protocol.lua_tonumber(b"1.5"), 1.5)
        for bad in (b"", b"abc", b"12abc", b"1_000", b"inf", b"nan", None):
            self.assertIsNone(protocol.lua_tonumber(bad), bad)


class Version(unittest.TestCase):
    def test_sum_of_hex_ids(self):
        lines = [line("00000001", NOW), line("0000000a", NOW), line("deadbeef", NOW)]
        self.assertEqual(protocol.messages_version(lines), 1 + 10 + 0xDEADBEEF)
        self.assertEqual(protocol.version_string(protocol.messages_version(lines)), str(1 + 10 + 0xDEADBEEF))

    def test_empty_is_zero(self):
        self.assertEqual(protocol.version_string(protocol.messages_version([])), "0")

    def test_lowercase_only_like_lua(self):
        # get_messages_version_file() matches ^([0-9a-f]+): uppercase stops the run.
        self.assertEqual(protocol.messages_version([line("ABCDEF01", NOW)]), 0)
        self.assertEqual(protocol.messages_version([line("1aB2c3d4", NOW)]), 0x1A)

    def test_long_ids_saturate_like_strtoul_on_mips32(self):
        self.assertEqual(protocol.messages_version([line("123456789", NOW)]), 0xFFFFFFFF)

    def test_max_window_stays_plain_integer(self):
        lines = [line("ffffffff", NOW + i) for i in range(500)]
        self.assertEqual(protocol.version_string(protocol.messages_version(lines)), str(500 * 0xFFFFFFFF))


class Window(unittest.TestCase):
    def test_sort_by_epoch_then_numeric_id(self):
        lines = [line("000000f0", NOW), line("0000000f", NOW), line("00000001", NOW - 1)]
        self.assertEqual(protocol.sort_and_trim(lines, NOW),
                         [line("00000001", NOW - 1), line("0000000f", NOW), line("000000f0", NOW)])

    def test_keeps_newest_500(self):
        lines = [line("%08x" % i, NOW - 1000 + i) for i in range(600)]
        random.Random(1).shuffle(lines)
        out = protocol.sort_and_trim(lines, NOW)
        self.assertEqual(len(out), 500)
        self.assertEqual(out[0], line("%08x" % 100, NOW - 900))
        self.assertEqual(out[-1], line("%08x" % 599, NOW - 401))

    def test_drops_30_days_ahead(self):
        keep = line("00000001", NOW + MONTH - 1)
        drop = line("00000002", NOW + MONTH)
        self.assertEqual(protocol.sort_and_trim([keep, drop], NOW), [keep])

    def test_drops_unparseable_lines(self):
        good = line("00000001", NOW)
        bad = [b"", b"zzzz\t1\tx", b"00000002 1795900000\tx", b"00000003\tsoon\tx", b"00000004\t1795900000"]
        self.assertEqual(protocol.sort_and_trim(bad + [good], NOW), [good])

    def test_dropped_lines_still_use_window_slots(self):
        # sort_and_trim_db() counts every line read, so 499 valid lines plus
        # 2 bad ones over a 500 window keep only the newest 498.
        valid = [line("%08x" % i, NOW - 1000 + i) for i in range(499)]
        out = protocol.sort_and_trim(valid + [b"junk", b"junk2"], NOW)
        self.assertEqual(out, valid[1:])

    def test_store_window_equals_lua_trim(self):
        rng = random.Random(7)
        lines = []
        for i, msg_id in enumerate(rng.sample(range(1 << 32), 1500)):
            # Few distinct epochs, so the id tie-break decides a lot of the order.
            epoch = NOW - rng.randrange(0, 400) + (MONTH + 5 if rng.random() < 0.02 else 0)
            lines.append(line("%08x" % msg_id, epoch, ("m%d" % i).encode()))
        with tempfile.TemporaryDirectory() as d:
            store = Store(os.path.join(d, "t.db"))
            try:
                store.add_lines(lines, "test", NOW)
                kept = [l for l in lines if protocol.parse_sync_line(l)[1] < NOW + MONTH]
                self.assertEqual(store.window(NOW, 500), protocol.sort_and_trim(kept, NOW))
                self.assertEqual(store.message_count(), len(kept))
            finally:
                store.close()

    def test_trim_is_idempotent(self):
        lines = [line("%08x" % (i * 7919), NOW - (i % 50)) for i in range(800)]
        once = protocol.sort_and_trim(lines, NOW)
        self.assertEqual(protocol.sort_and_trim(once, NOW), once)


class Md5(unittest.TestCase):
    def test_md5_over_exact_body(self):
        lines = [line("00000001", NOW, b"caf\xc3\xa9"), line("00000002", NOW, b"x\ry")]
        body = protocol.join_lines(lines)
        self.assertEqual(body, lines[0] + b"\n" + lines[1] + b"\n")
        self.assertEqual(protocol.md5_hex(body), hashlib.md5(body).hexdigest())

    def test_empty_body_md5_is_md5sum_of_empty_file(self):
        self.assertEqual(protocol.EMPTY_MD5, "d41d8cd98f00b204e9800998ecf8427e")


class Users(unittest.TestCase):
    def test_parse_skips_error_and_short_lines(self):
        lines = [b"KN6SKP\tabc12\tnode1\t1795900000\tnode", b"error no action",
                 b"K1\tbad error id\tn\t1\tpi", b"ONLY\tTWO", b"K2\tid\tn\t1795900000\tpi"]
        self.assertEqual(protocol.parse_user_lines(lines), {
            b"KN6SKP\tabc12\tnode1": b"1795900000\tnode",
            b"K2\tid\tn": b"1795900000\tpi",
        })

    def test_merge_keeps_greater_local_string(self):
        remote = {b"A\t1\tn": b"1795900010\tpi", b"B\t1\tn": b"1795900000\tpi"}
        local = {b"A\t1\tn": b"1795900000\tpi", b"B\t1\tn": b"1795900020\tpi", b"C\t1\tn": b"5\tpi"}
        self.assertEqual(protocol.merge_users(remote, local), {
            b"A\t1\tn": b"1795900010\tpi", b"B\t1\tn": b"1795900020\tpi", b"C\t1\tn": b"5\tpi",
        })

    def test_merge_compares_as_strings_not_numbers(self):
        # "9" > "10" as strings; Lua compares the "epoch\tplatform" strings.
        merged = protocol.merge_users({b"A\t1\tn": b"10\tpi"}, {b"A\t1\tn": b"9\tpi"})
        self.assertEqual(merged[b"A\t1\tn"], b"9\tpi")

    def test_ui_user_parse(self):
        self.assertEqual(protocol.parse_ui_user(b"KN6SKP\tabc12\tkn6skp-relay\t1795900000\tpi"), {
            "epoch": 1795900000, "id": "abc12", "call_sign": "KN6SKP", "node": "kn6skp-relay", "platform": "pi"})


class StoreMerge(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.dir.name, "t.db"))

    def tearDown(self):
        self.store.close()
        self.dir.cleanup()

    def test_never_modifies_known_ids(self):
        first = line("00000001", NOW, b"original")
        self.assertEqual(self.store.add_lines([first], "a", NOW), [first])
        self.assertEqual(self.store.add_lines([line("00000001", NOW, b"changed")], "b", NOW), [])
        self.assertEqual(self.store.window(NOW, 500), [first])

    def test_repeated_id_in_one_body_keeps_last(self):
        a, b = line("00000001", NOW, b"a"), line("00000001", NOW, b"b")
        self.assertEqual(self.store.add_lines([a, b], "peer", NOW), [b])

    def test_rejects_lines_the_trim_would_drop(self):
        lines = [b"", b"nothex\t1\tm", line("00000001", NOW + MONTH)]
        self.assertEqual(self.store.add_lines(lines, "peer", NOW), [])
        self.assertEqual(self.store.message_count(), 0)

    def test_full_history_kept_beyond_window(self):
        lines = [line("%08x" % i, NOW - 2000 + i) for i in range(700)]
        self.store.add_lines(lines, "peer", NOW)
        self.assertEqual(self.store.message_count(), 700)
        self.assertEqual(self.store.window(NOW, 500), lines[200:])

    def test_window_lines_are_safe_for_lua_merge(self):
        # merge_messages() crashes on a line without "^(%S+)%s" (rmsg[nil]).
        self.store.add_lines([line("%08x" % i, NOW - i) for i in range(20)], "peer", NOW)
        for raw in self.store.window(NOW, 500):
            self.assertIsNotNone(protocol.merge_key(raw))
            self.assertNotIn(b"\n", raw)

    def test_remote_users_merge(self):
        self.store.merge_remote_users({b"A\t1\tn": b"1795900010\tpi"})
        self.store.merge_remote_users({b"A\t1\tn": b"1795900000\tpi", b"B\t2\tn": b"1795900000\tnode"})
        self.assertEqual(self.store.remote_users(), {b"A\t1\tn": b"1795900010\tpi", b"B\t2\tn": b"1795900000\tnode"})


if __name__ == "__main__":
    unittest.main()
