"""File sharing: upload, list, download, delete, and peers' lists."""

import asyncio
import json
import os
import tempfile
import unittest
from urllib.parse import quote

from meshchat_server import files
from meshchat_server.api import Api, State
from meshchat_server.config import Config, load_config
from meshchat_server.http import HttpServer
from meshchat_server.protocol import md5_hex
from meshchat_server.store import Store
from meshchat_server.sync import Syncer


class Server:
    def __init__(self, loop, workdir, name, **options):
        self.loop = loop
        self.cfg = Config(zone="Z", node=name, bind="127.0.0.1", port=0, domain_suffix="",
                          db_path=os.path.join(workdir, name, "t.db"), **options)
        os.makedirs(os.path.dirname(self.cfg.db_path))
        self.store = Store(self.cfg.db_path)
        self.state = State(self.cfg, self.store)
        self.api = Api(self.cfg, self.store, self.state)
        self.http = HttpServer(self.api.handle, "127.0.0.1", 0, body_limits=self.api.body_limits())
        loop.run_until_complete(self.http.start())
        self.cfg.port = self.http.sockets[0].getsockname()[1]

    def close(self):
        self.loop.run_until_complete(self.http.close())
        self.store.close()

    def request(self, method, target, body=b"", headers="", length=None):
        async def go():
            reader, writer = await asyncio.open_connection("127.0.0.1", self.cfg.port)
            writer.write(("%s %s HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n%sConnection: close\r\n\r\n"
                          % (method, target, len(body) if length is None else length, headers)).encode())
            writer.write(body)
            await writer.drain()
            data = await reader.read()
            writer.close()
            return data
        head, _, body = self.loop.run_until_complete(go()).partition(b"\r\n\r\n")
        return int(head.split()[1]), head.decode("latin-1"), body

    def upload(self, name, data):
        status, _, body = self.request("POST", "/api/files?name=" + quote(name, safe=""), data)
        return status, json.loads(body)

    def delete(self, name, headers=""):
        return self.request("POST", "/api/files/delete", json.dumps({"file": name}).encode(),
                            "Content-Type: application/json\r\n" + headers)[0]

    def list(self):
        return json.loads(self.request("GET", "/api/files")[2])

    def cgi(self, action, **params):
        query = "".join("&%s=%s" % (k, quote(v, safe="")) for k, v in params.items())
        return self.request("GET", "/cgi-bin/meshchat?action=" + action + query)


class FilesTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.loop = asyncio.new_event_loop()
        self.servers = []

    def tearDown(self):
        for server in self.servers:
            server.close()
        self.loop.close()
        self.dir.cleanup()

    def server(self, name="one", **options):
        options.setdefault("files", True)
        server = Server(self.loop, self.dir.name, name, **options)
        self.servers.append(server)
        return server

    def test_round_trip(self):
        s = self.server()
        data = os.urandom(300000)
        self.assertEqual(s.upload("net plan é.pdf", data), (200, {"file": "net plan é.pdf", "size": 300000}))
        entry = s.list()["files"][0]
        self.assertTrue(entry["local"])
        status, head, body = s.request("GET", entry["url"])
        self.assertEqual((status, body), (200, data))
        self.assertIn("Content-Disposition: attachment", head)
        self.assertIn("application/octet-stream", head)
        self.assertEqual(s.request("HEAD", entry["url"])[2], b"")
        self.assertEqual(s.delete("net plan é.pdf"), 200)
        self.assertEqual(s.list()["files"], [])
        self.assertEqual(s.delete("net plan é.pdf"), 404)

    def test_same_name_is_kept(self):
        s = self.server()
        self.assertEqual(s.upload("a.txt", b"one")[1]["file"], "a.txt")
        self.assertEqual(s.upload("a.txt", b"two")[1]["file"], "a (2).txt")
        self.assertEqual(s.cgi("file_download", file="a.txt")[2], b"one")

    def test_names_stay_in_the_folder(self):
        s = self.server()
        for name in ("../../evil.txt", "..\\evil.txt", "/etc/evil.txt", ".evil.txt"):
            self.assertTrue(s.upload(name, b"x")[1]["file"].startswith("evil"))
            s.api.web.upload_limiter.__init__(4, 12)
        for name in ("", "..", "a.partial"):
            self.assertEqual(s.upload(name, b"x")[0], 400)
            s.api.web.upload_limiter.__init__(4, 12)
        for name in ("../t.db", "..", "", "/etc/passwd"):
            self.assertEqual(s.cgi("file_download", file=name)[2], b"no file\n")
            self.assertEqual(s.delete(name), 404)
        self.assertTrue(os.path.exists(s.cfg.db_path))

    def test_limits(self):
        s = self.server(file_max_mb=1, file_total_mb=1)
        self.assertEqual(s.request("POST", "/api/files?name=big", length=1024 * 1024 + 1)[0], 413)
        self.assertEqual(s.upload("empty", b"")[0], 400)
        self.assertEqual(s.upload("a", b"x" * 700000)[0], 200)
        self.assertEqual(s.upload("b", b"x" * 700000)[0], 507)

    def test_other_sites_cannot_delete(self):
        s = self.server()
        s.upload("a", b"x")
        self.assertEqual(s.delete("a", "Origin: http://evil.example\r\n"), 403)
        self.assertEqual(len(s.list()["files"]), 1)

    def test_off(self):
        s = self.server(files=False)
        self.assertEqual(s.request("GET", "/api/files")[0], 403)
        self.assertEqual(s.request("POST", "/api/files?name=a", b"x")[0], 403)
        self.assertEqual(s.cgi("local_files_raw")[2], b"")

    def test_peers_list_each_others_files(self):
        one, two = self.server("127.0.0.1"), self.server("two")
        one.upload("from one.txt", b"hello")
        two.cfg.extra_nodes = [("127.0.0.1", str(one.cfg.port))]
        self.loop.run_until_complete(Syncer(two.cfg, two.state).cycle())
        entry = two.list()["files"][0]
        self.assertEqual((entry["file"], entry["local"], entry["size"]), ("from one.txt", False, 5))
        path = entry["url"].split(str(one.cfg.port), 1)[1]
        self.assertEqual(one.request("GET", path)[2], b"hello")

    def test_raw_list(self):
        s = self.server()
        s.upload("a b.txt", b"xyz")
        _, head, body = s.cgi("local_files_raw")
        self.assertIn("Content-MD5: " + md5_hex(body), head)
        self.assertRegex(body.decode(), r"^a b\.txt\tone:\d+\t3\t\d+\tpi\n$")

    def test_parse_raw(self):
        got = files.parse_raw(b"a\tn1:8080\t5\t1700000000node\nb\tn2:80\t6\t1700000001\tpi\n"
                              b"bad\nc\tjavascript:alert(1)\t1\t2\tpi\nd\tn:80\tx\t2\tpi\n")
        self.assertEqual([(f["file"], f["epoch"], f["platform"]) for f in got],
                         [("a", 1700000000, "node"), ("b", 1700000001, "pi")])

    def test_config(self):
        path = os.path.join(self.dir.name, "c.ini")
        with open(path, "w") as f:
            f.write("[meshchat]\nzone=Z\nnode=n\n[files]\nsharing = yes\nmax_mb = 25\n")
        cfg = load_config(path)
        self.assertEqual((cfg.files, cfg.file_max_mb), (True, 25))


if __name__ == "__main__":
    unittest.main()
