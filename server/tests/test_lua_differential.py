# meshchat-server tests. MODIFIED VERSION OF MESHCHAT: derived from MeshChat
# (Lua) by Tim Wilkinson (KN6PLV) and Trevor Paskett (K7FPV).
# Part of AREDN -- Used for creating Amateur Radio Emergency Data Networks.
# Copyright (C) 2022 Tim Wilkinson; based on code (C) Trevor Paskett.
# GPLv3 with the AREDN Additional Terms; full notice in meshchat_server/__init__.py.

"""Differential tests: the upstream Lua functions, run in Lua 5.1, against the
Python mirror on randomized inputs.

Optional: needs the ``lupa`` package (pip install lupa). Skipped without it.
The Lua code is loaded from src/ unmodified; only nixio/uci, file locking,
os.time and text-mode file I/O are stubbed.
"""

import json
import os
import random
import re
import tempfile
import unittest

try:
    from lupa import lua51
except ImportError:  # pragma: no cover
    lua51 = None

from meshchat_server import discovery, protocol
from meshchat_server.api import Api, State
from meshchat_server.config import Config
from meshchat_server.store import Store

SRC = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "src", "data"))
LIB = os.path.join(SRC, "www", "cgi-bin", "meshchatlib.lua")
CONF = os.path.join(SRC, "www", "cgi-bin", "meshchatconfig.lua")
CGI = os.path.join(SRC, "www", "cgi-bin", "meshchat")
SYNC = os.path.join(SRC, "usr", "local", "bin", "meshchatsync")

NOW = 1795900000
MONTH = protocol.VALID_FUTURE_MESSAGE_TIME

PRELUDE = r"""
package.preload["nixio"] = function()
    nixio = {
        fs = {
            stat = function(p) local f = io.open(p, "r"); if f then f:close(); return { size = 0 } end end,
            chmod = function() end, mkdir = function() end, remove = os.remove, rename = os.rename,
            dir = function() return function() return nil end end,
            basename = function(p) return p end,
        },
        open = function() return { lock = function() end } end,
        nanosleep = function() end, getpid = function() return 1 end,
    }
    return nixio
end
package.preload["uci"] = function()
    uci = { cursor = function() return { get = function() return nil end } end }
    return uci
end
package.preload["meshchat_local"] = function() return true end
-- Binary-mode files so Windows text mode does not rewrite line endings.
local real_open = io.open
io.open = function(path, mode)
    mode = mode or "r"
    if not mode:find("b") then mode = mode .. "b" end
    return real_open(path, mode)
end
io.lines = function(path)
    local f = assert(real_open(path, "rb"))
    return function()
        local line = f:read("*l")
        if line == nil then f:close() end
        return line
    end
end
os.time = function() return NOW end
"""


def source(path):
    with open(path, "rb") as f:
        return f.read().decode("latin-1").replace("\r\n", "\n")


def lua_function(path, name):
    m = re.search(r"^function %s\(\).*?^end$" % name, source(path), re.S | re.M)
    assert m, (path, name)
    return m.group(0)


@unittest.skipIf(lua51 is None, "lupa not installed")
class LuaDifferential(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        tmp = self.dir.name.replace("\\", "/")
        self.tmp = tmp
        # encoding=None keeps Lua strings as bytes; globals are set from Lua
        # source because str keys are not converted in that mode.
        self.L = lua51.LuaRuntime(unpack_returned_tuples=True, encoding=None)
        g = self.L.globals()
        self.L.execute("NOW = %d" % NOW)
        self.L.execute(PRELUDE)
        self.L.execute("dofile(%s)" % self.lua_str(CONF.replace("\\", "/")))
        for name, leaf in (("meshchat_path", ""), ("lock_file", "/lock"), ("messages_db_file_orig", "/messages"),
                           ("messages_version_file", "/messages_version"),
                           ("local_users_status_file", "/users_local"), ("remote_users_status_file", "/users_remote")):
            self.L.execute("%s = %s" % (name, self.lua_str(tmp + leaf)))
        self.L.execute("dofile(%s)" % self.lua_str(LIB.replace("\\", "/")))
        self.db_file = g.messages_db_file.decode()
        self.rng = random.Random(20261128)

    def tearDown(self):
        self.dir.cleanup()

    @staticmethod
    def lua_str(s):
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'

    def write(self, path, data):
        with open(path, "wb") as f:
            f.write(data)

    def read(self, path):
        with open(path, "rb") as f:
            return f.read()

    # -- random inputs ------------------------------------------------------

    def rand_id(self, numbers):
        r = self.rng.random()
        while True:
            n = self.rng.randrange(1 << 32)
            if n not in numbers:
                break
        if r < 0.75:
            text = "%08x" % n
        elif r < 0.85:
            text = "%08X" % n
        elif r < 0.92:
            text = "%x" % (n >> self.rng.randrange(1, 28))
            n = int(text, 16)
            if n in numbers:
                return None
        elif r < 0.95 and protocol.LUA_ULONG_MAX not in numbers:
            text, n = "%010x" % (n | (1 << 36)), protocol.LUA_ULONG_MAX
        else:
            return None
        numbers.add(n)
        return text.encode()

    def rand_epoch(self):
        r = self.rng.random()
        if r < 0.7:
            return b"%d" % (NOW - self.rng.randrange(0, 2000000))
        if r < 0.8:
            return b"%d" % (NOW + MONTH + self.rng.randrange(-3, 3))
        if r < 0.85:
            return b"%.6e" % (NOW - self.rng.randrange(0, 2000000))
        if r < 0.9:
            return b"0x%x" % (NOW - self.rng.randrange(0, 2000000))
        return self.rng.choice([b"", b"abc", b"12abc", b"-", b"1.5.5"])

    def rand_text(self, allow_tab=True):
        pool = [b"a", b"Z", b"7", b" ", b"\\", b'"', b"\\n", b"\r", b"\xc3\xa9", b"error", b"\\\""]
        if allow_tab:
            pool.append(b"\t")
        return b"".join(self.rng.choice(pool) for _ in range(self.rng.randrange(0, 12)))

    def rand_line(self, numbers):
        r = self.rng.random()
        if r < 0.05:
            return self.rng.choice([b"", b" lead", b"nospace", b"zz\t1\tx", b"\t\t\t"])
        msg_id = self.rand_id(numbers) or self.rng.choice([b"zz12", b"", b"ab cd"])
        fields = [msg_id, self.rand_epoch(), self.rand_text(), self.rand_text(False) or b"K",
                  self.rng.choice([b"node1", b"", b"n 2"]), self.rng.choice([b"node", b"pi", b""]),
                  self.rng.choice([b"", b"Ops", b"two words"])]
        return b"\t".join(fields)

    def valid_line(self, numbers, epochs, message=None):
        while True:
            msg_id = self.rand_id(numbers)
            if msg_id is not None:
                break
        while True:
            epoch = NOW - self.rng.randrange(0, 3000)
            key = (epoch, protocol.lua_hex(msg_id))
            if key not in epochs:
                epochs.add(key)
                break
        return protocol.format_line(msg_id, b"%d" % epoch, message or self.rand_text(False) or b"m",
                                    b"K1", b"node1", b"node", b"")

    # -- tests --------------------------------------------------------------

    def test_sort_and_trim_db(self):
        for trial in range(40):
            numbers = set()
            lines = [self.rand_line(numbers) for _ in range(self.rng.choice([0, 5, 300, 499, 500, 501, 650]))]
            self.write(self.db_file, protocol.join_lines(lines))
            self.L.globals().sort_and_trim_db()
            self.assertEqual(self.read(self.db_file), protocol.join_lines(protocol.sort_and_trim(lines, NOW)),
                             "trial %d" % trial)

    def test_messages_version(self):
        for trial in range(40):
            numbers = set()
            lines = [self.rand_line(numbers) for _ in range(self.rng.randrange(0, 600))]
            self.write(self.db_file, protocol.join_lines(lines))
            lua_version = self.L.eval("tostring(get_messages_version_file())")
            self.assertEqual(lua_version.decode(), protocol.version_string(protocol.messages_version(lines)),
                             "trial %d" % trial)

    def test_merge_messages(self):
        self.L.execute(lua_function(SYNC, "merge_messages"))
        remote_file = self.tmp + "/remote_messages"
        for trial in range(25):
            numbers, epochs = set(), set()
            local = protocol.sort_and_trim([self.valid_line(numbers, epochs) for _ in range(self.rng.randrange(0, 520))], NOW)
            remote = [self.valid_line(numbers, epochs) for _ in range(self.rng.randrange(0, 520))]
            # ids both sides know, with different text: the local copy must win
            for line in self.rng.sample(local, min(len(local), 20)):
                remote.append(line.replace(b"\tK1\t", b"\tCHANGED\t"))
            # the same id twice in one remote body: the last one wins
            if remote:
                remote.append(remote[0].replace(b"\tK1\t", b"\tLAST\t"))
            self.rng.shuffle(remote)
            self.write(self.db_file, protocol.join_lines(local))
            self.write(remote_file, protocol.join_lines(remote))
            self.L.globals().merge_messages()

            store = Store(os.path.join(self.dir.name, "t%d.db" % trial))
            try:
                store.add_lines(local, "local", NOW)
                store.add_lines(remote, "peer", NOW)
                window = store.window(NOW, 500)
            finally:
                store.close()
            self.assertEqual(self.read(self.db_file), protocol.join_lines(window), "trial %d" % trial)
            self.assertEqual(self.read(self.L.globals().messages_version_file.decode()).strip().decode(),
                             protocol.version_string(protocol.messages_version(window)))

    def test_merge_users(self):
        self.L.execute(lua_function(SYNC, "merge_users"))
        g = self.L.globals()
        remote_file = self.tmp + "/remote_users"

        def user_line():
            if self.rng.random() < 0.1:
                return self.rng.choice([b"error no action", b"K\tE\tn", b"", b"K1\terror1\tn\t1\tpi", b"A B\tx\tn\t1\tpi"])
            key = b"\t".join([self.rng.choice([b"K1", b"K2", b"W6X", b"N0CALL"]),
                              self.rng.choice([b"id1", b"id2", b"q9"]), self.rng.choice([b"node1", b"relay"])])
            value = b"\t".join([b"%d" % (NOW - self.rng.randrange(0, 1000)) if self.rng.random() < 0.9 else b"9",
                                self.rng.choice([b"node", b"pi"])])
            return key + b"\t" + value

        for trial in range(40):
            local = [user_line() for _ in range(self.rng.randrange(0, 15))]
            remote = [user_line() for _ in range(self.rng.randrange(0, 15))]
            self.write(g.remote_users_status_file.decode(), protocol.join_lines(local))
            self.write(remote_file, protocol.join_lines(remote))
            g.merge_users()
            lua_lines = sorted(protocol.split_lines(self.read(g.remote_users_status_file.decode())))
            merged = protocol.merge_users(protocol.parse_user_lines(remote), protocol.parse_user_lines(local))
            self.assertEqual(lua_lines, sorted(k + b"\t" + v for k, v in merged.items()), "trial %d" % trial)

    def test_send_message_line(self):
        self.L.execute(lua_function(CGI, "send_message"))
        g = self.L.globals()
        self.L.execute('node_name = function() return "kn6skp-relay" end; platform = "pi"; print = function() end')
        cfg = Config(zone="Z", node="kn6skp-relay", db_path=os.path.join(self.dir.name, "s.db"))
        store = Store(cfg.db_path)
        api = Api(cfg, store, State(cfg, store, clock=lambda: NOW))
        try:
            for trial in range(60):
                msg_id = b"%08x" % self.rng.randrange(1 << 32)
                params = {b"message": self.rand_text() or b"m", b"call_sign": b"KN6SKP", b"channel": b"Ops",
                          b"id": msg_id, b"epoch": b"%d" % (NOW - 5)}
                self.write(self.db_file, b"")
                g.query = self.L.table_from({k: v for k, v in params.items()})
                g.send_message()
                lua_line = self.read(self.db_file)
                api.send_message(None, {k.decode(): v for k, v in params.items()})
                ours = [l for l in store.window(NOW, 10000) if l.startswith(msg_id + b"\t")]
                self.assertEqual(protocol.join_lines(ours), lua_line, "trial %d" % trial)
        finally:
            store.close()

    def test_patterns(self):
        cgi, sync, lib = source(CGI), source(SYNC), source(LIB)
        cases = [
            (cgi, r'^(%S+)\t(%S+)\t(.+)\t([^\t]+)\t(%S*)\t(%S+)\t(%S*)$', protocol._UI_MESSAGE_RE),
            (cgi, r'^(.*)\t(.*)\t(.*)\t(.*)\t(.*)$', protocol._UI_USER_RE),
            (cgi, r'^([^\t]+)\t', protocol._LOCAL_USER_KEY_RE),
            (sync, r'^(%S+\t%S+\t%S+)\t(.*)$', protocol._USER_KEY_RE),
            (sync, r'^(%S+)%s', protocol._MERGE_KEY_RE),
            (lib, r'^(%x+)\t(%S+)\t', protocol._TRIM_RE),
            (lib, r'^([0-9a-f]+)', protocol._VERSION_RE),
        ]
        numbers = set()
        lines = [self.rand_line(numbers) for _ in range(400)]
        lines += [b"a\tb\tc\td\te\tf\tg\th", b"x\r", b"\x0b\t1\t", b"id\t1\tm\tc\tn\tp\tc\x0c"]
        self.L.execute("function lua_match(s, p) return {s:match(p)} end")
        for src, pattern, regex in cases:
            self.assertIn('"%s"' % pattern, src, pattern)
            lua_pattern = pattern.replace(r"\t", "\t").encode()
            for line in lines:
                got = self.L.globals().lua_match(line, lua_pattern)
                lua_caps = [got[i] for i in range(1, len(got) + 1)]
                m = regex.match(line)
                ours = (list(m.groups()) or [m.group(0)]) if m else []
                self.assertEqual(ours, lua_caps, (pattern, line))

    def test_zone_discovery(self):
        """Upstream node_list() over an arednlink services file ("link|protocol|name"
        lines) against discovery.zone_nodes() over the same services as sysinfo."""
        self.L.execute(r'''
            local SERVICES_DIR = "/var/run/arednlink/services"
            local service_lines = {}
            local stat, lines = nixio.fs.stat, io.lines
            nixio.fs.stat = function(p) if p == SERVICES_DIR then return {} end return stat(p) end
            nixio.fs.dir = function(p)
                local done = false
                return function() if done then return nil end done = true return "originator" end
            end
            io.lines = function(p)
                if p ~= SERVICES_DIR .. "/originator" then return lines(p) end
                local i = 0
                return function() i = i + 1 return service_lines[i] end
            end
            node_name = function() return "not-in-any-list" end
            function set_service_lines(t) service_lines = t end
            function run_node_list(zone)
                zone_name = function() return zone end
                local out = {}
                for _, n in ipairs(node_list()) do out[#out + 1] = n.node .. "\t" .. n.port .. "\t" .. n.platform end
                return out
            end
        ''')
        g = self.L.globals()
        # Lua's str_escape() mangles "(" and ")" (it escapes "%" after them),
        # so zones with parentheses are left out; everything else is fair game.
        zones = ["Marin Meshchat", "MeshChat", "Test-Zone.1", "a+b*c?", "Zone [x]", "z$^", "100%", "Zöne"]
        hosts = ["kn6skp-hap", "KN6SKP-HAP", "pi-node.local.mesh", "10.54.0.9", "a:1", "x"]
        ports = ["8080", "8090"] * 3 + ["80", "", "8o"]
        paths = ["/meshchat"] * 8 + ["/meshchat/", "/MeshChat", "/cgi-bin/meshchat", "/", "", "/meshchat?x"]
        schemes = ["http://"] * 6 + ["https://", "HTTP://", ""]
        protocols = ["tcp"] * 6 + ["udp", "TCP", ""]

        def name(zone):
            other = self.rng.choice(zones)
            return self.rng.choice([zone, zone, zone + " [chat]", zone + " Test", zone + "Test", zone.lower(),
                                    zone + "\t", " " + zone, other, other + " [chat]", "", "a|b"])

        for _ in range(60):
            services = []
            for _ in range(self.rng.randrange(1, 25)):
                port = self.rng.choice(ports)
                link = (self.rng.choice(schemes) + self.rng.choice(hosts) + (":" + port if port else "")
                        + self.rng.choice(paths))
                services.append({"name": name(self.rng.choice(zones)), "ip": "10.0.0.1", "link": link,
                                 "protocol": self.rng.choice(protocols)})
            g.set_service_lines(self.L.table_from(
                [("%s|%s|%s" % (s["link"], s["protocol"], s["name"])).encode("utf-8") for s in services]))
            parsed = discovery.parse_services(json.dumps({"services": services}).encode())
            for zone in zones:
                zone_bytes = zone.encode("utf-8")
                lua = [line.decode("utf-8") for line in g.run_node_list(zone_bytes).values()]
                ours = ["%s\t%s\t%s" % (host.lower(), port, protocol.platform_for_port(port))
                        for host, port in discovery.zone_nodes(parsed, zone_bytes)]
                self.assertEqual(ours, lua, (zone, services))

    def test_tonumber(self):
        values = [b"1795900000", b"0x10", b"1e3", b"1.5", b"12.", b".5", b"+5", b"-5", b" 7 ", b"12abc", b"abc",
                  b"", b"0x", b"1.5.5", b"-", b"1e", b"0X1f", b"007"]
        for value in values:
            lua = self.L.globals().tonumber(value)
            self.assertEqual(protocol.lua_tonumber(value), lua, value)
        for value in [b"ff", b"ABCDEF01", b"123456789", b"0"]:
            self.assertEqual(protocol.lua_hex(value), self.L.globals().tonumber(value, 16), value)


if __name__ == "__main__":
    unittest.main()
