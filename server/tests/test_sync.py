# meshchat-server tests. MODIFIED VERSION OF MESHCHAT: derived from MeshChat
# (Lua) by Tim Wilkinson (KN6PLV) and Trevor Paskett (K7FPV).
# Part of AREDN -- Used for creating Amateur Radio Emergency Data Networks.
# Copyright (C) 2022 Tim Wilkinson; based on code (C) Trevor Paskett.
# GPLv3 with the AREDN Additional Terms; full notice in meshchat_server/__init__.py.

import asyncio
import json
import os
import tempfile
import unittest

from meshchat_server import discovery
from meshchat_server.api import State
from meshchat_server.config import Config, ConfigError, discovery_address, load_config
from meshchat_server.http import ConnectFailed, HttpClientError, HttpResult
from meshchat_server.store import Store
from meshchat_server.sync import Peer, Syncer

ZONE = "Marin Meshchat"
PRIMARY = "/a/sysinfo?services=1"  # what AREDN 4.26 answers
LEGACY = "/cgi-bin/sysinfo.json?services=1"


def service(name, link, protocol="tcp", ip="10.54.0.1"):
    return {"name": name, "ip": ip, "link": link, "protocol": protocol}


def sysinfo(*services):
    return json.dumps({"node": "KN6SKP-HAP", "api_version": "1.5", "services": list(services)}).encode()


def ok(body):
    return HttpResult(200, "OK", [("Content-Type", "application/json")], body)


HAP = service(ZONE, "http://KN6SKP-HAP:8080/meshchat")
RELAY = service(ZONE + " [chat]", "http://kn6skp-relay:8090/meshchat", ip="10.54.0.2")
PI = service(ZONE, "http://pi-node.local.mesh:8090/meshchat", ip="10.54.0.3")
ELSEWHERE = service("MeshChat", "http://far-node:8080/meshchat", ip="10.99.0.1")


class NodeList(unittest.TestCase):
    def syncer(self, extra_nodes, discovered):
        cfg = Config(zone="Z", node="kn6skp-relay", extra_nodes=extra_nodes)
        syncer = Syncer(cfg, state=None, clock=lambda: 0)
        syncer.discovered = [Peer(name, port, cfg.domain_suffix) for name, port in discovered]
        return syncer

    def test_extra_node_same_as_discovered_is_polled_once(self):
        syncer = self.syncer([("kn6skp-hap.local.mesh", "8080")],
                             [("kn6skp-hap", "8080"), ("kn6skp-relay", "8090")])
        peers = syncer.node_list()
        self.assertEqual([(p.name, p.host, p.port) for p in peers],
                         [("kn6skp-hap", "kn6skp-hap.local.mesh", "8080")])

    def test_extra_node_alone(self):
        syncer = self.syncer([("kn6skp-hap.local.mesh", "8080")], [("kn6skp-relay", "8090")])
        peers = syncer.node_list()
        self.assertEqual([(p.host, p.port, p.platform) for p in peers],
                         [("kn6skp-hap.local.mesh", "8080", "node")])

    def test_self_excluded_with_or_without_domain(self):
        syncer = self.syncer([("KN6SKP-RELAY.local.mesh", "8090")], [("kn6skp-relay", "8090")])
        self.assertEqual(syncer.node_list(), [])

    def test_same_host_other_port_is_a_separate_peer(self):
        syncer = self.syncer([], [("kn6skp-hap", "8080"), ("kn6skp-hap", "8081")])
        self.assertEqual([p.port for p in syncer.node_list()], ["8080", "8081"])


class ZoneMatching(unittest.TestCase):
    """discovery.zone_nodes() matches as upstream node_list() matches arednlink lines."""

    def nodes(self, *services, zone=ZONE):
        return discovery.zone_nodes(discovery.parse_services(sysinfo(*services)), zone.encode())

    def test_names(self):
        link = "http://kn6skp-hap:8080/meshchat"
        for name in (ZONE, ZONE + " [chat]", ZONE + " Test", ZONE + "\t"):
            self.assertEqual(self.nodes(service(name, link)), [("kn6skp-hap", "8080")], name)
        for name in (ZONE + "Test", ZONE.lower(), "Marin", "MeshChat", " " + ZONE, "X" + ZONE, ""):
            self.assertEqual(self.nodes(service(name, link)), [], name)

    def test_links_and_protocol(self):
        for link, node in (("http://KN6SKP-HAP:8080/meshchat", ("KN6SKP-HAP", "8080")),
                           ("http://kn6skp-relay.local.mesh:8090/meshchat", ("kn6skp-relay.local.mesh", "8090")),
                           ("http://10.54.0.9:8080/meshchat", ("10.54.0.9", "8080"))):
            self.assertEqual(self.nodes(service(ZONE, link)), [node], link)
        for link in ("http://kn6skp-hap/meshchat", "http://kn6skp-hap:8080/meshchat/",
                     "https://kn6skp-hap:8443/meshchat", "http://kn6skp-hap:8080/MeshChat",
                     "http://kn6skp-hap:8080/cgi-bin/meshchat", "http://kn6skp-hap:8080/", ""):
            self.assertEqual(self.nodes(service(ZONE, link)), [], link)
        for protocol in ("udp", "TCP", ""):
            self.assertEqual(self.nodes(service(ZONE, HAP["link"], protocol)), [], protocol)

    def test_order_and_zone_parameter(self):
        services = (HAP, ELSEWHERE, RELAY, PI)
        self.assertEqual(self.nodes(*services), [("KN6SKP-HAP", "8080"), ("kn6skp-relay", "8090"),
                                                 ("pi-node.local.mesh", "8090")])
        self.assertEqual(self.nodes(*services, zone="MeshChat"), [("far-node", "8080")])

    def test_parse_rejects_answers_without_a_services_list(self):
        for body in (b"", b"<html>404</html>", b"[]", b'{"node": "x"}', b'{"services": {}}', b"\xff"):
            with self.assertRaises(discovery.SysinfoError, msg=body):
                discovery.parse_services(body)
        self.assertEqual(discovery.parse_services(b'{"services": []}'), [])
        # Odd entries are skipped, not fatal; non-MeshChat services are not kept.
        services = discovery.parse_services(sysinfo(HAP, {"name": ZONE}, "x", service("Web", "http://h:80/"),
                                                     dict(HAP, link=None)))
        self.assertEqual(services, [(HAP["link"], "tcp", ZONE)])


class DiscoveryConfig(unittest.TestCase):
    SAMPLE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "meshchat-server.ini")

    def test_sample_config(self):
        cfg = load_config(self.SAMPLE)
        self.assertEqual(cfg.discovery_host, "kn6skp-hap.local.mesh:8080")
        self.assertEqual(discovery_address(cfg.discovery_host), ("kn6skp-hap.local.mesh", "8080"))

    def test_old_api_host_is_refused_with_a_hint(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "old.ini")
            with open(path, "w") as f:
                f.write("[meshchat]\nzone = Z\nnode = n\n[sync]\napi_host = kn6skp-hap.local.mesh:8080\n")
            with self.assertRaises(ConfigError) as caught:
                load_config(path)
        self.assertIn("discovery_host", str(caught.exception))

    def test_default_port_is_80(self):
        self.assertEqual(discovery_address("kn6skp-hap.local.mesh"), ("kn6skp-hap.local.mesh", "80"))
        self.assertEqual(discovery_address("127.0.0.1:8081"), ("127.0.0.1", "8081"))
        for bad in ("kn6skp hap", "host:", "host:http"):
            with self.assertRaises(ConfigError, msg=bad):
                discovery_address(bad)


class Discovery(unittest.TestCase):
    """Syncer.discover() against canned sysinfo answers (no network)."""

    HAP_PEER = ("kn6skp-hap", "kn6skp-hap.local.mesh", "8080", "node")
    PI_PEER = ("pi-node.local.mesh", "pi-node.local.mesh", "8090", "pi")

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.loop = asyncio.new_event_loop()
        self.store = Store(os.path.join(self.dir.name, "d.db"))
        self.now = 1795900000.0
        self.answers = {}  # path -> HttpResult or exception; anything else is a 404
        self.requests = []

    def tearDown(self):
        self.store.close()
        self.loop.close()
        self.dir.cleanup()

    def syncer(self, **cfg_args):
        cfg = Config(zone=ZONE, node="kn6skp-relay", discovery_host="kn6skp-hap.local.mesh:8080", **cfg_args)
        state = State(cfg, self.store, clock=lambda: self.now)
        syncer = Syncer(cfg, state, clock=lambda: self.now)

        async def fake_get(host, port, target):
            self.requests.append((host, port, target))
            answer = self.answers.get(target)
            if isinstance(answer, Exception):
                raise answer
            return answer or HttpResult(404, "Not Found", [], b"Not Found\n")

        syncer._get = fake_get
        return syncer

    def discover(self, syncer, advance=60):
        self.requests.clear()
        self.loop.run_until_complete(syncer.discover())
        self.now += advance
        return [(p.name, p.host, p.port, p.platform) for p in syncer.node_list()]

    def test_peers_are_zone_services_minus_this_host(self):
        self.answers[PRIMARY] = ok(sysinfo(HAP, ELSEWHERE, RELAY, PI))
        with self.assertLogs("meshchat.sync", "INFO") as logs:
            peers = self.discover(self.syncer())
        self.assertEqual(peers, [self.HAP_PEER, self.PI_PEER])
        self.assertEqual(self.requests, [("kn6skp-hap.local.mesh", "8080", PRIMARY)])
        text = "\n".join(logs.output)
        self.assertIn("discovery via http://kn6skp-hap.local.mesh:8080%s ok" % PRIMARY, text)
        self.assertIn("syncing with: kn6skp-hap:8080, pi-node.local.mesh:8090", text)

    def test_aredn_4_26_answer(self):
        # Shaped like a real 4.26 answer (api_version 2.0): icon suffix in the
        # name, host as advertised, ip of the advertising node, other services.
        body = json.dumps({
            "api_version": "2.0", "node": "KN6SKP-HAP", "ip": "10.54.0.1",
            "node_details": {"firmware_mfg": "AREDN", "firmware_version": "4.26.10.0"},
            "interfaces": [], "services": [
                {"name": "NTP Server [time]", "ip": "10.54.0.1", "link": "ntp://KN6SKP-RELAY:123/", "protocol": "tcp"},
                {"name": "Marin Meshchat [chat]", "ip": "10.54.0.1", "link": "http://KN6SKP-RELAY:8090/meshchat",
                 "protocol": "tcp"},
                {"name": "MeshChat [chat]", "ip": "10.99.0.7", "link": "http://FAR-NODE-01:8080/meshchat",
                 "protocol": "tcp"},
                {"name": "Marin Meshchat [chat]", "ip": "10.54.0.1", "link": "http://KN6SKP-HAP:8080/meshchat",
                 "protocol": "tcp"},
            ]}).encode()
        self.answers[PRIMARY] = ok(body)
        with self.assertLogs("meshchat.sync", "INFO"):
            self.assertEqual(self.discover(self.syncer()), [self.HAP_PEER])

    def test_falls_back_to_the_legacy_path_and_remembers(self):
        self.answers[LEGACY] = ok(sysinfo(HAP))
        syncer = self.syncer()
        with self.assertLogs("meshchat.sync", "INFO"):
            self.assertEqual(self.discover(syncer), [self.HAP_PEER])
        self.assertEqual([r[2] for r in self.requests], [PRIMARY, LEGACY])
        self.assertEqual(self.discover(syncer), [self.HAP_PEER])
        self.assertEqual([r[2] for r in self.requests], [LEGACY])

    def test_any_bad_answer_moves_on_to_the_next_path(self):
        # "curl returned nothing" could be any of these; only a node that
        # cannot be reached at all stops the round.
        bad = [ok(b""), HttpResult(302, "Found", [("Location", "/a/x")], b""), HttpResult(404, "Not Found", [], b""),
               HttpResult(500, "Internal Server Error", [], b"oops"), HttpClientError("transfer slower than 1000 bytes/s"),
               ok(b"<html></html>"), ok(b'{"node": "KN6SKP-HAP"}')]
        for answer in bad:
            self.answers = {PRIMARY: answer, LEGACY: ok(sysinfo(HAP))}
            with self.assertLogs("meshchat.sync", "INFO"):
                self.assertEqual(self.discover(self.syncer()), [self.HAP_PEER], answer)
            self.assertEqual([r[2] for r in self.requests], [PRIMARY, LEGACY], answer)
        self.answers = {PRIMARY: ConnectFailed("connect to kn6skp-hap.local.mesh:8080 timed out"),
                        LEGACY: ok(sysinfo(HAP))}
        with self.assertLogs("meshchat.sync", "INFO") as logs:
            # Starts from the list saved by the rounds above and keeps it.
            self.assertEqual(self.discover(self.syncer()), [self.HAP_PEER])
        self.assertEqual([r[2] for r in self.requests], [PRIMARY])
        self.assertIn("discovery failed", logs.output[-1])

    def test_failures_keep_the_last_list(self):
        syncer = self.syncer()
        self.answers[PRIMARY] = ok(sysinfo(HAP, PI))
        with self.assertLogs("meshchat.sync", "INFO"):
            self.assertEqual(self.discover(syncer), [self.HAP_PEER, self.PI_PEER])
        failures = [ConnectFailed("connect to kn6skp-hap.local.mesh:8080 timed out"),
                    HttpClientError("connection closed early"),
                    HttpResult(500, "Internal Server Error", [], b""),
                    HttpResult(302, "Found", [("Location", "/elsewhere")], b""),
                    ok(b""), ok(b"<html>busy</html>"), ok(b'{"node": "KN6SKP-HAP"}'),
                    None]  # both paths 404
        with self.assertLogs("meshchat.sync", "WARNING") as logs:
            for failure in failures:
                self.answers[PRIMARY] = failure
                self.assertEqual(self.discover(syncer), [self.HAP_PEER, self.PI_PEER], failure)
        self.assertEqual(len(logs.output), 1, logs.output)  # logged once, on the transition
        self.assertIn("keeping the last known peers (kn6skp-hap:8080, pi-node.local.mesh:8090)", logs.output[0])
        # A real answer, even one with nobody in the zone, replaces the list.
        self.answers[PRIMARY] = ok(sysinfo(ELSEWHERE))
        with self.assertLogs("meshchat.sync", "INFO"):
            self.assertEqual(self.discover(syncer), [])

    def test_retry_waits_for_the_interval(self):
        syncer = self.syncer(discovery_interval=60)
        self.answers[PRIMARY] = ConnectFailed("refused")
        with self.assertLogs("meshchat.sync", "WARNING"):
            self.discover(syncer, advance=59)
        self.assertEqual(len(self.requests), 1)
        self.discover(syncer, advance=1)
        self.assertEqual(self.requests, [])
        self.answers[PRIMARY] = ok(sysinfo(HAP))
        with self.assertLogs("meshchat.sync", "INFO"):
            self.assertEqual(self.discover(syncer), [self.HAP_PEER])

    def test_restart_starts_from_the_saved_list(self):
        self.answers[PRIMARY] = ok(sysinfo(HAP, RELAY))
        with self.assertLogs("meshchat.sync", "INFO"):
            self.discover(self.syncer())
        self.answers[PRIMARY] = ConnectFailed("refused")
        with self.assertLogs("meshchat.sync", "INFO") as logs:
            syncer = self.syncer()
        self.assertIn("saved from discovery", "\n".join(logs.output))
        self.assertEqual([(p.name, p.port) for p in syncer.node_list()], [("kn6skp-hap", "8080")])
        with self.assertLogs("meshchat.sync", "WARNING") as logs:
            self.assertEqual(self.discover(syncer), [self.HAP_PEER])
        self.assertIn("keeping the last known peers (kn6skp-hap:8080)", logs.output[0])
        self.assertEqual(syncer.state.services, [(HAP["link"], "tcp", ZONE), (RELAY["link"], "tcp", RELAY["name"])])

    def test_unreachable_from_the_start_leaves_extra_nodes(self):
        self.answers[PRIMARY] = ConnectFailed("refused")
        syncer = self.syncer(extra_nodes=[("pi-node.local.mesh", "8090")])
        with self.assertLogs("meshchat.sync", "WARNING"):
            self.assertEqual(self.discover(syncer), [self.PI_PEER])

    def test_no_discovery_host_makes_no_requests(self):
        cfg = Config(zone=ZONE, node="kn6skp-relay")
        syncer = Syncer(cfg, State(cfg, self.store, clock=lambda: self.now), clock=lambda: self.now)
        self.loop.run_until_complete(syncer.discover())
        self.assertEqual(syncer.node_list(), [])


if __name__ == "__main__":
    unittest.main()
