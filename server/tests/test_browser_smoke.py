# meshchat-server tests. MODIFIED VERSION OF MESHCHAT: derived from MeshChat
# (Lua) by Tim Wilkinson (KN6PLV) and Trevor Paskett (K7FPV).
# Part of AREDN -- Used for creating Amateur Radio Emergency Data Networks.
# Copyright (C) 2022 Tim Wilkinson; based on code (C) Trevor Paskett.
# GPLv3 with the AREDN Additional Terms; full notice in meshchat_server/__init__.py.

"""Headless browser smoke test of the UI: sign in, post, switch theme, and
receive another station's message over the live stream.

Optional: needs Playwright (pip install playwright) and a Chromium-family
browser. It uses MESHCHAT_BROWSER if set (msedge, chrome or chromium),
else tries the installed Edge and Chrome, then Playwright's own Chromium.
Skipped when none is available.
"""

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
import urllib.request

try:
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAYLOAD = '<img src=x onerror="window.__xss=1">ping from W6EOC'


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipIf(sync_playwright is None, "playwright not installed")
class BrowserSmoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.port = free_port()
        config = os.path.join(cls.dir, "smoke.ini")
        with open(config, "w") as f:
            f.write("[meshchat]\nzone = Smoke Zone\nnode = smoke-node\n[http]\nbind = 127.0.0.1\nport = %d\n"
                    "[storage]\ndb_path = %s\n" % (cls.port, os.path.join(cls.dir, "smoke.db")))
        cls.log = open(os.path.join(cls.dir, "server.log"), "wb")
        # The server needs only the standard library. The base interpreter
        # avoids a Windows venv's launcher process standing in between.
        python = getattr(sys, "_base_executable", sys.executable)
        cls.proc = subprocess.Popen([python, "-m", "meshchat_server", "-c", config], cwd=SERVER_DIR,
                                    stdout=cls.log, stderr=subprocess.STDOUT)
        cls.base = "http://127.0.0.1:%d" % cls.port
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                urllib.request.urlopen(cls.base + "/api/config", timeout=1).read()
                break
            except OSError:
                time.sleep(0.2)
        cls.pw = sync_playwright().start()
        cls.browser = None
        channels = [os.environ["MESHCHAT_BROWSER"]] if os.environ.get("MESHCHAT_BROWSER") else ["msedge", "chrome", None]
        for channel in channels:
            try:
                cls.browser = cls.pw.chromium.launch(channel=channel if channel != "chromium" else None, headless=True)
                break
            except PlaywrightError:
                continue

    @classmethod
    def tearDownClass(cls):
        if cls.browser:
            cls.browser.close()
        cls.pw.stop()
        cls.proc.terminate()
        cls.proc.wait(10)
        cls.log.close()
        for _ in range(20):  # Windows may hold the files for a moment after exit
            shutil.rmtree(cls.dir, ignore_errors=True)
            if not os.path.exists(cls.dir):
                break
            time.sleep(0.25)

    def setUp(self):
        if self.browser is None:
            self.skipTest("no Chromium-family browser available to Playwright")

    def other_station_posts(self, text):
        body = urllib.parse.urlencode({"action": "send_message", "message": text, "call_sign": "W6EOC",
                                       "channel": "", "id": "5eed0001"}).encode()
        urllib.request.urlopen(self.base + "/cgi-bin/meshchat", body, timeout=5).read()

    def test_sign_in_post_theme_and_live_message(self):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800}, color_scheme="light")
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.goto(self.base + "/meshchat")

        # Sign in.
        page.fill("#signin-call", "kn6skp")
        page.press("#signin-call", "Enter")
        page.wait_for_selector("#app:not([hidden])")
        self.assertEqual(page.text_content("#me-call"), "KN6SKP")
        page.wait_for_selector("#conn.live", timeout=10000)

        # Post with Enter; Shift+Enter makes a new line first.
        page.fill("#message", "hello from the smoke test")
        page.press("#message", "Shift+Enter")
        page.type("#message", "second line")
        page.press("#message", "Enter")
        page.wait_for_selector(".line:has-text('second line')")
        self.assertEqual(page.input_value("#message"), "")
        self.assertIn("hello from the smoke test", page.inner_text(".line"))

        # Theme: before first paint it follows the system; the setting overrides it.
        self.assertEqual(page.get_attribute("html", "data-theme"), "light")
        page.click("#open-settings")
        page.check("input[name=theme][value=dark]", force=True)
        self.assertEqual(page.get_attribute("html", "data-theme"), "dark")
        page.keyboard.press("Escape")
        page.reload()
        self.assertEqual(page.get_attribute("html", "data-theme"), "dark")  # saved, applied before paint
        page.wait_for_selector("#conn.live", timeout=10000)

        # Another station's message arrives over the stream, as text.
        self.other_station_posts(PAYLOAD)
        page.wait_for_selector(".line:has-text('ping from W6EOC')", timeout=10000)
        line = page.locator(".line", has_text="ping from W6EOC")
        self.assertEqual(line.locator("img").count(), 0)
        self.assertIn('<img src=x onerror="window.__xss=1">', line.inner_text())
        self.assertIsNone(page.evaluate("window.__xss"))
        self.assertIn("W6EOC", page.inner_text("#messages"))
        self.assertEqual(errors, [])
        context.close()


if __name__ == "__main__":
    unittest.main()
