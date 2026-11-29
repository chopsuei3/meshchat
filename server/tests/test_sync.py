# meshchat-server tests. MODIFIED VERSION OF MESHCHAT: derived from MeshChat
# (Lua) by Tim Wilkinson (KN6PLV) and Trevor Paskett (K7FPV).
# Part of AREDN -- Used for creating Amateur Radio Emergency Data Networks.
# Copyright (C) 2022 Tim Wilkinson; based on code (C) Trevor Paskett.
# GPLv3 with the AREDN Additional Terms; full notice in meshchat_server/__init__.py.

import unittest

from meshchat_server.config import Config
from meshchat_server.sync import Peer, Syncer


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


if __name__ == "__main__":
    unittest.main()
