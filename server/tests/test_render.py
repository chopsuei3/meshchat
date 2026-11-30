# meshchat-server tests. MODIFIED VERSION OF MESHCHAT: derived from MeshChat
# (Lua) by Tim Wilkinson (KN6PLV) and Trevor Paskett (K7FPV).
# Part of AREDN -- Used for creating Amateur Radio Emergency Data Networks.
# Copyright (C) 2022 Tim Wilkinson; based on code (C) Trevor Paskett.
# GPLv3 with the AREDN Additional Terms; full notice in meshchat_server/__init__.py.

"""Escaping and linkifying message text (render.py), the only markup the UI
inserts. Every payload here is something any station in the zone could sync
to us."""

import html.parser
import unittest

from meshchat_server import protocol, render

XSS_PAYLOADS = [
    "<script>alert(1)</script>",
    '"><img src=x onerror=alert(1)>',
    "<svg/onload=alert(1)>",
    "<iframe src=javascript:alert(1)>",
    "javascript:alert(1)",
    "JaVaScRiPt:alert(1)",
    "data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==",
    "http://x/\"onmouseover=\"alert(1)",
    "http://x/'onmouseover='alert(1)",
    "http://x/<script>alert(1)</script>",
    "http://evil.local.mesh/\" autofocus onfocus=\"alert(1)",
    "evil.local.mesh/\"><script>alert(1)</script>",
    "&lt;script&gt;alert(1)&lt;/script&gt;",
    "&#x3C;img src=x onerror=alert(1)&#x3E;",
    "<a href=\"javascript:alert(1)\">click</a>",
    "http://a.b/c?d=1&e=<b>",
    "`onmouseover=alert(1)` http://x/`y",
    "‮<script>alert(1)</script>",
    "<style>body{display:none}</style>",
    "line1\\nline2<br><script>alert(1)</script>",
]


class Elements(html.parser.HTMLParser):
    """Every element and attribute in a fragment, as a browser would parse it."""

    def __init__(self, fragment):
        super().__init__(convert_charrefs=True)
        self.elements = []
        self.text = []
        self.feed(fragment)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))

    def handle_startendtag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))

    def handle_data(self, data):
        self.text.append(data)


def assert_safe(test, fragment, source):
    for tag, attrs in Elements(fragment).elements:
        test.assertIn(tag, ("a", "br"), (source, fragment))
        if tag == "a":
            test.assertEqual(set(attrs), {"href", "target", "rel"}, (source, fragment))
            test.assertRegex(attrs["href"], r"^https?://[^\s\"'<>`]+$", (source, fragment))
            test.assertEqual(attrs["rel"], "noopener noreferrer")
        else:
            test.assertEqual(attrs, {}, (source, fragment))


class Escaping(unittest.TestCase):
    def test_payloads_render_as_text(self):
        for payload in XSS_PAYLOADS:
            fragment = render.message_html(payload)
            assert_safe(self, fragment, payload)
            # What a reader sees is exactly what was sent (line breaks aside).
            shown = "".join(Elements(fragment.replace("<br>", "\n")).text)
            self.assertEqual(shown, payload, payload)

    def test_payloads_arriving_through_sync(self):
        # The full path: a line as a peer sends it, parsed as the stock UI
        # would, then rendered.
        for payload in XSS_PAYLOADS:
            line = protocol.format_line(b"0badf00d", b"1795900000", protocol.escape_message(payload.encode()),
                                        b"<b>EVIL</b>", b'node"><x', b"node", b"<i>")
            row = protocol.parse_ui_message(line)
            fragment = render.message_html(row["message"])
            assert_safe(self, fragment, payload)

    def test_escape(self):
        self.assertEqual(render.escape("<a href='x'>&\"</a>"), "&lt;a href=&#x27;x&#x27;&gt;&amp;&quot;&lt;/a&gt;")

    def test_line_breaks(self):
        self.assertEqual(render.message_html("a\nb\r\nc\rd"), "a<br>b<br>c<br>d")


class Links(unittest.TestCase):
    def links(self, text):
        return [(attrs["href"], "".join(Elements(render.message_html(text)).text))
                for tag, attrs in Elements(render.message_html(text)).elements if tag == "a"]

    def test_http_and_https(self):
        self.assertEqual(self.links("see http://kn6skp-relay.local.mesh:8090/meshchat now"),
                         [("http://kn6skp-relay.local.mesh:8090/meshchat", "see http://kn6skp-relay.local.mesh:8090/meshchat now")])
        self.assertEqual([h for h, _ in self.links("HTTPS://Example.org/a?b=1&c=2#d")], ["HTTPS://Example.org/a?b=1&c=2#d"])

    def test_bare_local_mesh_hosts(self):
        cases = {
            "kn6skp-hap.local.mesh": "http://kn6skp-hap.local.mesh",
            "kn6skp-relay.local.mesh:8090/meshchat": "http://kn6skp-relay.local.mesh:8090/meshchat",
            "go to n0call.local.mesh/cgi-bin/x?a=1&b=2.": "http://n0call.local.mesh/cgi-bin/x?a=1&b=2",
            "KN6SKP-HAP.LOCAL.MESH": "http://KN6SKP-HAP.LOCAL.MESH",
        }
        for text, href in cases.items():
            self.assertEqual([h for h, _ in self.links(text)], [href], text)

    def test_not_links(self):
        for text in ("mail me@host.local.mesh", "ftp://x.local.mesh/", "x.local.meshy", "local.mesh", "http://",
                     "javascript:alert(1)", "www.example.org", "node.local.mesh-thing", "a/b.local.mesh"):
            self.assertEqual(self.links(text), [], text)

    def test_trailing_punctuation_and_parentheses(self):
        self.assertEqual([h for h, _ in self.links("(see http://a.b/c).")], ["http://a.b/c"])
        self.assertEqual([h for h, _ in self.links("http://en.wikipedia.org/wiki/Foo_(bar), ok")],
                         ["http://en.wikipedia.org/wiki/Foo_(bar)"])
        self.assertEqual([h for h, _ in self.links("http://a.b/c?x=1&y=2;")], ["http://a.b/c?x=1&y=2"])
        # A URL ending in "&" escapes to "...&amp;"; trimming must not cut that entity.
        self.assertEqual([h for h, _ in self.links("http://a.b/c&")], ["http://a.b/c&"])
        # Typed literally, "&amp;" is text; its ";" is trimmed like other punctuation.
        self.assertEqual([h for h, _ in self.links("http://a.b/c&amp;")], ["http://a.b/c&amp"])

    def test_link_text_is_escaped_text(self):
        fragment = render.message_html("http://a.b/?q=<x>")
        self.assertIn('href="http://a.b/?q="', fragment)
        self.assertIn("&lt;x&gt;", fragment)


class NodeUrl(unittest.TestCase):
    def test_upstream_rules(self):
        self.assertEqual(render.node_url("KN6SKP-HAP", "node"), "http://KN6SKP-HAP.local.mesh:8080/")
        self.assertEqual(render.node_url("kn6skp-relay", "pi"), "http://kn6skp-relay.local.mesh/")
        self.assertEqual(render.node_url("host.local.mesh", "pi"), "http://host.local.mesh/")
        self.assertEqual(render.node_url("n:8090", "pi"), "http://n.local.mesh:8090/")

    def test_peer_supplied_names_are_checked(self):
        for node in ("", "a b", 'x"y', "<b>", "javascript:alert(1)", "a/b", "-bad", "a:", "a:123456", "é"):
            self.assertIsNone(render.node_url(node, "node"), node)


class Users(unittest.TestCase):
    def test_presence_rules(self):
        user = {"call_sign": "W6EOC", "id": "x", "node": "W6EOC-HAP", "platform": "node"}
        self.assertEqual(render.ui_user(dict(user, epoch=1000), 1100)["state"], "active")
        self.assertEqual(render.ui_user(dict(user, epoch=1000), 1121)["state"], "idle")
        self.assertEqual(render.ui_user(dict(user, epoch=1000), 1240)["state"], "idle")
        self.assertIsNone(render.ui_user(dict(user, epoch=1000), 1241))
        self.assertIsNone(render.ui_user(dict(user, epoch=None), 1000))


if __name__ == "__main__":
    unittest.main()
