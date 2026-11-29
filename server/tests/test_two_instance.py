# meshchat-server tests. MODIFIED VERSION OF MESHCHAT: derived from MeshChat
# (Lua) by Tim Wilkinson (KN6PLV) and Trevor Paskett (K7FPV).
# Part of AREDN -- Used for creating Amateur Radio Emergency Data Networks.
# Copyright (C) 2022 Tim Wilkinson; based on code (C) Trevor Paskett.
# GPLv3 with the AREDN Additional Terms; full notice in meshchat_server/__init__.py.

"""Two server processes on different ports, discovering each other through a
stub AREDN sysinfo.json service list, must converge to the same window and
version. A single process whose discovery finds no peers, or cannot reach the
discovery node at all, must run normally on its own.

Each instance gets its own loopback address so it can drop itself from the
list by name, as it would by mesh name in the field: A is "127.0.0.1", B is
"127.0.0.2", and "127.0.0.3" is a non-MeshChat host that answers 404.
"""

import hashlib
import http.client
import http.server
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import urlencode

from meshchat_server import protocol
from meshchat_server.store import Store

SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ZONE = "Test Zone"
POLL = 1
SYSINFO = "/cgi-bin/sysinfo.json?services=1"  # the legacy path: every round also tests the fallback


def service(name, link, ip="127.0.0.1"):
    return {"name": name, "ip": ip, "link": link, "protocol": "tcp"}


def sysinfo_body(*services):
    return json.dumps({"node": "stub-node", "services": list(services)}).encode()


def free_port(ip):
    with socket.socket() as s:
        s.bind((ip, 0))
        return s.getsockname()[1]


class Stub(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, ip, answer):
        self.answer = answer
        self.hits = []
        super().__init__((ip, 0), StubHandler)
        threading.Thread(target=self.serve_forever, daemon=True).start()


class StubHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.hits.append(self.path)
        status, body = self.server.answer(self.path)
        self.send_response(status)
        self.send_header("Content-type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Instance:
    def __init__(self, name, ip, workdir, discovery_host):
        self.name = name
        self.ip = ip
        self.port = free_port(ip)
        self.db = os.path.join(workdir, name + ".db")
        self.config = os.path.join(workdir, name + ".ini")
        self.log = os.path.join(workdir, name + ".log")
        with open(self.config, "w") as f:
            f.write("[meshchat]\nzone = %s\nnode = %s\nlog_level = DEBUG\n"
                    "[http]\nbind = %s\nport = %d\n"
                    "[storage]\ndb_path = %s\n"
                    "[sync]\ndiscovery_host = %s\ndiscovery_interval = %d\npoll_interval = %d\ndomain_suffix =\n"
                    % (ZONE, ip, ip, self.port, self.db, discovery_host, POLL, POLL))
        self.proc = None

    def seed(self, lines):
        store = Store(self.db)
        try:
            store.add_lines(lines, "seed", int(time.time()))
        finally:
            store.close()

    def start(self):
        self._log = open(self.log, "wb")
        self.proc = subprocess.Popen([sys.executable, "-m", "meshchat_server", "-c", self.config],
                                     cwd=SERVER_DIR, stdout=self._log, stderr=subprocess.STDOUT)
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                if self.get(action="config")[0] == 200:
                    return
            except OSError:
                time.sleep(0.2)
        raise AssertionError("%s did not start:\n%s" % (self.name, self.read_log()))

    def stop(self):
        if self.proc:
            self.proc.terminate()
            self.proc.wait(10)
            self._log.close()

    def read_log(self):
        with open(self.log, "rb") as f:
            return f.read().decode("utf-8", "replace")

    def request(self, method, target, body=None, headers=None):
        conn = http.client.HTTPConnection(self.ip, self.port, timeout=10)
        try:
            conn.request(method, target, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, resp.getheader("Content-MD5"), resp.read()
        finally:
            conn.close()

    def get(self, **params):
        status, md5, body = self.request("GET", "/cgi-bin/meshchat?" + urlencode(params))
        return status, md5, body

    def send(self, message, msg_id, call):
        body = urlencode({"action": "send_message", "message": message, "call_sign": call,
                          "epoch": str(int(time.time())), "id": msg_id, "channel": ""})
        status, _, data = self.request("POST", "/cgi-bin/meshchat", body,
                                       {"Content-Type": "application/x-www-form-urlencoded"})
        assert status == 200 and json.loads(data)["status"] == 200, data

    def raw(self):
        _, md5, body = self.get(action="messages_raw")
        return md5, body

    def version(self):
        return self.get(action="messages_version")[2].strip().decode()

    def count(self):
        store = Store(self.db)
        try:
            return store.message_count()
        finally:
            store.close()


def seed_lines(prefix, count, oldest, call):
    return [protocol.format_line(b"%08x" % (prefix + i), str(oldest + i).encode(), b"seed %d" % i,
                                 call, b"seednode", b"node", b"") for i in range(count)]


class TwoInstances(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.not_meshchat = Stub("127.0.0.3", lambda path: (404, b"Not Found\n"))
        self.discovery = Stub("127.0.0.1", self.discovery_answer)
        discovery_host = "127.0.0.1:%d" % self.discovery.server_address[1]
        self.a = Instance("a", "127.0.0.1", self.dir.name, discovery_host)
        self.b = Instance("b", "127.0.0.2", self.dir.name, discovery_host)

    def discovery_answer(self, path):
        if path != SYSINFO:
            return 404, b"Not Found\n"
        return 200, sysinfo_body(
            service(ZONE, "http://127.0.0.1:%d/meshchat" % self.a.port),
            service(ZONE + " [chat]", "http://127.0.0.2:%d/meshchat" % self.b.port, "127.0.0.2"),
            service(ZONE, "http://127.0.0.3:%d/meshchat" % self.not_meshchat.server_address[1], "127.0.0.3"),
            # Never contacted: another zone, and a non-MeshChat link.
            service("Other Zone", "http://127.0.0.4:9/meshchat", "127.0.0.4"),
            service(ZONE, "http://127.0.0.5:9/", "127.0.0.5"))

    def tearDown(self):
        for inst in (self.a, self.b):
            inst.stop()
        for stub in (self.discovery, self.not_meshchat):
            stub.shutdown()
            stub.server_close()
        self.dir.cleanup()

    def wait_for(self, what, check, timeout=40):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if check():
                return
            time.sleep(0.5)
        self.fail("timed out waiting for %s\n--- a.log ---\n%s\n--- b.log ---\n%s"
                  % (what, self.a.read_log(), self.b.read_log()))

    def test_converge(self):
        now = int(time.time())
        # A has more history than the window; B has a few newer messages A lacks.
        self.a.seed(seed_lines(0x10000000, 600, now - 100000, b"SEEDA"))
        self.b.seed(seed_lines(0x20000000, 3, now - 50000, b"SEEDB"))
        self.a.start()
        self.b.start()

        self.a.send("hello from A", "aaaa0001", "TESTA")
        self.b.send('hello "from" B\nsecond line', "bbbb0001", "TESTB")
        self.a.get(action="messages_version_ui", call_sign="TESTA", id="ida01", epoch=str(int(time.time())))
        self.b.get(action="messages_version_ui", call_sign="TESTB", id="idb01", epoch=str(int(time.time())))

        def converged():
            body_a, body_b = self.a.raw()[1], self.b.raw()[1]
            return body_a == body_b and b"aaaa0001\t" in body_a and b"bbbb0001\t" in body_a

        self.wait_for("message windows to converge", converged)
        self.wait_for("versions to match", lambda: self.a.version() == self.b.version())

        for inst in (self.a, self.b):
            md5, body = inst.raw()
            self.assertEqual(md5, hashlib.md5(body).hexdigest(), inst.name)
            lines = protocol.split_lines(body)
            self.assertEqual(len(lines), 500)
            self.assertEqual(inst.version(), str(protocol.messages_version(lines)))
            self.assertEqual(protocol.sort_and_trim(lines, int(time.time())), lines)

        lines = protocol.split_lines(self.a.raw()[1])
        by_id = {l.split(b"\t")[0]: l.split(b"\t") for l in lines}
        self.assertEqual(by_id[b"aaaa0001"][2:7], [b"hello from A", b"TESTA", b"127.0.0.1", b"pi", b""])
        self.assertEqual(by_id[b"bbbb0001"][2:7],
                         [b'hello \\"from\\" B\\nsecond line', b"TESTB", b"127.0.0.2", b"pi", b""])
        self.assertEqual(sum(l.startswith(b"200000") for l in lines), 3)
        # The window is the newest 500: A's 5 oldest-in-window seeds were pushed out.
        self.assertEqual(sum(l.startswith(b"100") for l in lines), 495)

        def users_synced():
            a_users = {u["call_sign"]: u for u in json.loads(self.a.get(action="users")[2])}
            b_users = {u["call_sign"]: u for u in json.loads(self.b.get(action="users")[2])}
            return ("TESTB" in a_users and a_users["TESTB"]["node"] == "127.0.0.2"
                    and "TESTA" in b_users and b_users["TESTA"]["node"] == "127.0.0.1")

        self.wait_for("users to propagate", users_synced)

        # Stays converged over further cycles, and the 404 host is backed off.
        time.sleep(3 * POLL + 1)
        self.assertEqual(self.a.raw(), self.b.raw())
        # Full history is kept beyond the window. B's total depends on which
        # of A's windows it happened to fetch, so only A's is exact.
        self.assertEqual(self.a.count(), 600 + 3 + 2)
        self.assertGreaterEqual(self.b.count(), 500)
        users_raw_hits = [p for p in self.not_meshchat.hits if "action=users_raw" in p]
        self.assertEqual(len(users_raw_hits), 2, self.not_meshchat.hits)
        self.assertEqual(len(self.not_meshchat.hits), 2, self.not_meshchat.hits)

        status = {s["node"] for s in json.loads(self.a.get(action="sync_status")[2])}
        self.assertEqual(status, {"127.0.0.2"})
        nodes = self.a.get(action="meshchat_nodes", zone_name=ZONE)[2]
        self.assertEqual(protocol.split_lines(nodes), [b"127.0.0.1\t%d" % self.a.port, b"127.0.0.2\t%d" % self.b.port,
                                                       b"127.0.0.3\t%d" % self.not_meshchat.server_address[1]])
        for inst in (self.a, self.b):
            self.assertIn("discovery via http://127.0.0.1:%d%s ok" % (self.discovery.server_address[1], SYSINFO),
                          inst.read_log())
            self.assertNotIn("127.0.0.4", inst.read_log())
            self.assertNotIn("127.0.0.5", inst.read_log())


class StandAlone(unittest.TestCase):
    """With discovery finding no peers, or its node unreachable, one server
    runs normally on its own: UI, posting, the raw window and its version."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.discovery = Stub("127.0.0.1", self.discovery_answer)
        self.inst = None

    def discovery_answer(self, path):
        if path != SYSINFO:
            return 404, b"Not Found\n"
        # Only this server itself and another zone: nobody to sync with.
        return 200, sysinfo_body(service(ZONE, "http://127.0.0.1:%d/meshchat" % self.inst.port),
                                 service("Other Zone", "http://127.0.0.4:9/meshchat", "127.0.0.4"))

    def tearDown(self):
        if self.inst:
            self.inst.stop()
        self.discovery.shutdown()
        self.discovery.server_close()
        self.dir.cleanup()

    def run_alone(self, discovery_host):
        self.inst = inst = Instance("solo", "127.0.0.1", self.dir.name, discovery_host)
        inst.start()
        status, _, page = inst.request("GET", "/meshchat")
        self.assertEqual(status, 200)
        self.assertIn(b"<html", page.lower())
        inst.send("on my own", "50100001", "SOLO")
        time.sleep(3 * POLL + 1)  # several discovery and sync cycles
        self.assertIsNone(inst.proc.poll(), inst.read_log())
        md5, body = inst.raw()
        self.assertEqual(md5, hashlib.md5(body).hexdigest())
        lines = protocol.split_lines(body)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].endswith(b"\ton my own\tSOLO\t127.0.0.1\tpi\t"), lines[0])
        self.assertEqual(inst.version(), str(protocol.messages_version(lines)))
        self.assertEqual(json.loads(inst.get(action="sync_status")[2]), [])
        log = inst.read_log()
        self.assertNotIn("Traceback", log)
        return log

    def test_no_peers(self):
        log = self.run_alone("127.0.0.1:%d" % self.discovery.server_address[1])
        self.assertIn("(syncing with: none)", log)
        self.assertGreaterEqual(len(self.discovery.hits), 3)
        self.assertNotIn("discovery failed", log)

    def test_discovery_node_unreachable(self):
        log = self.run_alone("127.0.0.1:%d" % free_port("127.0.0.1"))  # nothing listens there
        self.assertIn("discovery failed", log)
        self.assertIn("keeping the last known peers (none)", log)
        self.assertEqual(self.discovery.hits, [])


if __name__ == "__main__":
    unittest.main()
