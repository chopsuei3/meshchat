# meshchat-server tests. MODIFIED VERSION OF MESHCHAT: derived from MeshChat
# (Lua) by Tim Wilkinson (KN6PLV) and Trevor Paskett (K7FPV).
# Part of AREDN -- Used for creating Amateur Radio Emergency Data Networks.
# Copyright (C) 2022 Tim Wilkinson; based on code (C) Trevor Paskett.
# GPLv3 with the AREDN Additional Terms; full notice in meshchat_server/__init__.py.

"""Headless browser smoke test of the UI: sign in, post, switch theme, and
receive another station's message over the live stream; then the Phase 3
features: mentions, suggestions, permalinks, check-in, archive, the new
messages pill, keyboard shortcuts, tooltips and pane resizing.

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
NOW = int(time.time())
DAY = 86400


def seed(path):
    """History the server starts with: an old quiet channel with 300
    messages, a mention of KN6SKP, and a few recent posts."""
    sys.path.insert(0, SERVER_DIR)
    from meshchat_server import protocol
    from meshchat_server.store import Store

    def line(n, epoch, text, call=b"W6EOC", channel=b""):
        return protocol.format_line(b"%08x" % n, str(epoch).encode(), protocol.escape_message(text.encode()), call,
                                    call + b"-HAP", b"node", channel)
    lines = [line(0x100 + i, NOW - 40 * DAY + i * 60, "drill %d" % i, channel=b"Drill") for i in range(300)]
    lines += [line(1, NOW - 600, "@KN6SKP-1 please check the tunnel", call=b"N6ABC", channel=b"Ops"),
              line(2, NOW - 500, "ops normal", call=b"KJ6NET", channel=b"Ops"),
              line(3, NOW - 400, "net tonight at 19:30", channel=b"Net")]
    store = Store(path)
    store.add_lines(lines, "seed", NOW)
    store.close()


def png(width=64, height=48):
    """A small real PNG, made with the standard library."""
    import struct
    import zlib

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = b"".join(b"\x00" + b"".join(bytes([(x * 4) % 256, (y * 5) % 256, 160]) for x in range(width))
                    for y in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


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
        seed(os.path.join(cls.dir, "smoke.db"))
        with open(config, "w") as f:
            f.write("[meshchat]\nzone = Smoke Zone\nnode = smoke-node\n[http]\nbind = 127.0.0.1\nport = %d\n"
                    "[storage]\ndb_path = %s\n[backup]\nkeep = 0\n" % (cls.port, os.path.join(cls.dir, "smoke.db")))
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

    def other_station_posts(self, text, msg_id="5eed0001", channel="", call="W6EOC"):
        body = urllib.parse.urlencode({"action": "send_message", "message": text, "call_sign": call,
                                       "channel": channel, "id": msg_id}).encode()
        urllib.request.urlopen(self.base + "/cgi-bin/meshchat", body, timeout=5).read()

    def open_page(self, width=1280, height=800):
        context = self.browser.new_context(viewport={"width": width, "height": height}, color_scheme="light")
        context.add_init_script("""
            if (!sessionStorage.getItem('seeded')) {
              sessionStorage.setItem('seeded', '1');
              localStorage.setItem('mc.call', '"KN6SKP"');
              localStorage.setItem('mc.id', '"Smk01"');
              localStorage.setItem('mc.view', 'null');
            }""")
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.goto(self.base + "/meshchat/")
        page.wait_for_selector("#conn.live", timeout=10000)
        return context, page, errors

    def nav(self, page, name):
        page.click(".channel-list .ch-main:has(.ch-name:text-is('%s'))" % name)
        page.wait_for_function("document.querySelector('#view-title').textContent.includes(%r)" % name)
        page.wait_for_timeout(200)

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
        self.assertIn("hello from the smoke test", page.inner_text(".line:has-text('second line')"))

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

    def test_mentions_suggestions_and_call_sign_menu(self):
        context, page, errors = self.open_page()
        # A mention arriving while another channel is open counts as unread.
        self.nav(page, "Net")
        self.other_station_posts("@kn6skp are you on frequency?", "5eed0101", "Ops", "KJ6NET")
        page.wait_for_selector(".channel-list .ch-main:has-text('Mentions') .unread")
        self.assertEqual(page.inner_text(".channel-list .ch-main:has-text('Mentions') .unread"), "1")
        self.nav(page, "Mentions")
        page.wait_for_selector(".line.mention:has-text('frequency')")
        self.assertEqual(page.locator(".line.mention").count(), 2)  # the seeded @KN6SKP-1 too
        self.assertEqual(page.inner_text(".line.mention:has-text('tunnel') .at.me"), "@KN6SKP-1")
        page.wait_for_selector(".channel-list .ch-main:has-text('Mentions'):not(:has(.unread))")

        # @ suggestions: Enter inserts the call sign, not a send.
        page.click("#message")
        page.keyboard.type("thanks @N6")
        page.wait_for_selector("#suggest li:has-text('N6ABC')")
        page.keyboard.press("Enter")
        self.assertEqual(page.input_value("#message"), "thanks @N6ABC ")
        self.assertTrue(page.is_hidden("#suggest"))
        page.fill("#message", "")

        # A call sign offers a filter and a mention.
        self.nav(page, "Everything")
        page.click(".group-head .call:text-is('KJ6NET')")
        page.click(".menu button:has-text('Mention @KJ6NET')")
        self.assertEqual(page.input_value("#message"), "@KJ6NET ")
        page.fill("#message", "")
        page.click(".group-head .call:text-is('KJ6NET')")
        page.click(".menu button:has-text('Show only posts from KJ6NET')")
        page.wait_for_selector("#search-bar:not([hidden])")
        self.assertEqual(page.input_value("#search"), "from:KJ6NET")
        page.wait_for_function("() => [...document.querySelectorAll('.group-head .call')].every(e => e.textContent === 'KJ6NET')")
        self.assertIn("for “from:KJ6NET”", page.text_content("#search-summary"))
        self.assertEqual(errors, [])
        context.close()

    def test_permalink_checkin_archive_and_new_messages_pill(self):
        context, page, errors = self.open_page()
        # A permalink to an old message loads the history around it, in the
        # message's channel unless Everything is open.
        self.nav(page, "Ops")
        page.goto(self.base + "/meshchat/#msg-0000010a")
        page.wait_for_selector(".line.target:has-text('drill 10')")
        self.assertEqual(page.text_content("#view-title"), "#Drill")
        page.eval_on_selector("#messages", "box => { box.scrollTop = box.scrollHeight; }")
        page.wait_for_selector(".line:has-text('drill 150')")  # newer pages load on the way down
        self.assertTrue(page.is_visible("#jump"))
        self.assertEqual(page.text_content("#jump-text"), "Jump to latest")
        page.click("#jump")
        page.wait_for_selector(".line.target", state="detached")  # back at the latest messages
        page.wait_for_selector(".line:has-text('drill 299')")
        self.assertTrue(page.is_hidden("#jump"))

        # #Drill has been quiet for 40 days, so the server archived it on
        # start: hidden from the list unless it is open or "Show archived" is on.
        self.assertTrue(page.is_visible("#view-archived"))
        page.click("#channel-menu")
        page.click(".menu button:has-text('Unarchive #Drill')")
        page.wait_for_selector("#view-archived[hidden]", state="attached")
        page.click("#channel-menu")
        page.click(".menu button:has-text('Archive #Drill')")
        page.wait_for_selector("#view-archived:not([hidden])")
        self.nav(page, "Everything")
        page.wait_for_selector("#show-archived-row:not([hidden])")
        self.assertEqual(page.locator(".channel-list .ch-name:text-is('Drill')").count(), 0)
        page.check("#show-archived")
        page.wait_for_selector(".channel-list li.archived .ch-name:text-is('Drill')")
        page.uncheck("#show-archived")
        # A new message brings it back for everyone.
        self.other_station_posts("drill debrief tonight", "5eed0201", "Drill")
        page.wait_for_selector(".channel-list li:not(.archived) .ch-name:text-is('Drill')")
        self.assertTrue(page.is_hidden("#show-archived-row"))

        # Check-in, after a confirmation, in the nets channel.
        self.nav(page, "Net")
        page.click("#checkin")
        page.wait_for_selector("#checkin-dialog[open]")
        self.assertIn("KN6SKP checking in", page.text_content("#checkin-text"))
        page.click("#checkin-go")
        page.wait_for_selector(".line:has-text('KN6SKP checking in')")
        self.nav(page, "Everything")

        # Everything has a ⋯ menu for admins, to purge posts with no channel or every channel.
        page.click("#channel-menu")
        labels = page.eval_on_selector_all(".menu button", "bs => bs.map(b => b.textContent)")
        self.assertEqual(labels, ["Purge old posts with no channel…", "Purge old messages from all channels…"])
        page.click(".menu button:has-text('all channels')")
        page.wait_for_selector("#purge-dialog[open]")
        self.assertEqual(page.text_content("#purge-title"), "Purge old messages from all channels")
        page.wait_for_function("() => document.querySelector('#purge-summary').textContent.startsWith('Nothing can be purged from all channels')")
        self.assertTrue(page.is_disabled("#purge-go"))  # every message is still in the sync window
        page.click("#purge-cancel")

        # Scrolled up when something arrives: the pill goes to the first new one.
        page.eval_on_selector("#messages", "box => { box.scrollTop = box.scrollHeight / 2; }")
        page.wait_for_timeout(300)
        self.other_station_posts("first while you were away", "5eed0202", "Net")
        self.other_station_posts("second while you were away", "5eed0203", "Net")
        page.wait_for_selector("#jump:not([hidden])")
        self.assertEqual(page.text_content("#jump-text"), "New messages")
        page.click("#jump")
        page.wait_for_timeout(300)
        first = page.locator(".line:has-text('first while you were away')")
        box = page.eval_on_selector("#messages", "b => b.getBoundingClientRect().toJSON()")
        line = first.bounding_box()
        self.assertTrue(box["y"] <= line["y"] and line["y"] + line["height"] <= box["y"] + box["height"], (box, line))
        self.assertTrue(page.is_hidden("#jump"))
        self.assertEqual(errors, [])
        context.close()

    def test_replies_reactions_emoji_images_mute_and_align(self):
        context, page, errors = self.open_page()
        self.nav(page, "Ops")

        # :shortcodes: suggest as you type, and turn into emoji when sent.
        page.click("#message")
        page.keyboard.type("nice :thumbs")
        page.wait_for_selector("#suggest li:has-text(':thumbs_up:')")
        page.keyboard.press("Enter")
        self.assertEqual(page.input_value("#message"), "nice 👍")
        page.keyboard.type(" :tada: done")
        page.keyboard.press("Enter")
        page.wait_for_selector(".line:has-text('nice 👍 🎉 done')")

        # The picker inserts at the caret.
        page.click("#emoji-btn")
        page.wait_for_selector(".picker .emoji-btn")
        page.fill(".picker-search", "fire")
        page.wait_for_selector(".picker-grid .emoji-btn[aria-label='fire']")
        page.click(".picker-grid .emoji-btn[aria-label='fire']")
        self.assertEqual(page.input_value("#message"), "🔥")
        self.assertTrue(page.is_hidden(".picker"))
        page.fill("#message", "")

        # Reply: a quote line that links back to the message.
        original = page.locator(".line[data-id='00000002']")  # "ops normal"
        original.hover()
        original.locator("button[aria-label='Reply']").click()
        self.assertIn("KJ6NET", page.text_content("#replying"))
        page.keyboard.type("copy, all normal here")
        page.keyboard.press("Enter")
        reply = page.locator(".line:has-text('copy, all normal here')")
        reply.wait_for()
        self.assertTrue(page.is_hidden("#replying"))
        self.assertIn("ops normal", reply.locator(".reply-quote").inner_text())
        reply.locator(".reply-quote").click()
        page.wait_for_selector(".line.target[data-id='00000002']")

        # Reactions: on and off, kept on this server.
        original.hover()
        original.locator(".line-actions button[aria-label='React']").click()
        page.click(".picker-quick .emoji-btn:has-text('👍')")
        page.wait_for_selector(".line[data-id='00000002'] .reaction.mine:has-text('1')")
        page.click(".line[data-id='00000002'] .reaction.mine")
        page.wait_for_selector(".line[data-id='00000002'] .reaction.mine", state="detached")

        # An image: shrunk to JPEG in the browser, stored here, shown inline.
        page.set_input_files("#image-file", files=[{"name": "map.png", "mimeType": "image/png", "buffer": png()}])
        page.wait_for_selector("#attach-img[src^='blob:']")
        page.fill("#message", "map of the county")
        page.keyboard.press("Enter")
        image = page.locator(".line:has-text('map of the county') img.posted")
        image.wait_for()
        page.wait_for_function("() => [...document.querySelectorAll('img.posted')].some(i => i.naturalWidth === 64)")
        self.assertTrue(page.is_hidden("#attach"))
        self.assertEqual(page.locator(".line:has-text('map of the county') .tick:not([hidden])").count(), 0)  # no peers

        # Mute: no unread count in the title, a quiet badge.
        page.click("#channel-menu")
        page.click(".menu button:has-text('Mute #Ops')")
        page.wait_for_selector(".channel-list li.muted .ch-name:text-is('Ops')")
        self.nav(page, "Net")
        self.other_station_posts("ops update while muted", "5eed0301", "Ops", "KJ6NET")
        page.wait_for_selector(".channel-list li.muted .unread.muted")
        self.assertFalse(page.title().startswith("("))

        # Your messages on the right, if you like.
        page.click("#open-settings")
        page.click("label:has(input[name=align][value=right])")
        page.keyboard.press("Escape")
        self.assertIn("mine-right", page.get_attribute("#messages", "class"))
        self.nav(page, "Ops")
        align = page.eval_on_selector(".group.mine", "g => getComputedStyle(g).textAlign")
        self.assertEqual(align, "right")
        self.assertEqual(errors, [])
        context.close()

    def test_keyboard_tooltips_time_display_and_resizing(self):
        context, page, errors = self.open_page()
        page.click("#messages")
        page.keyboard.press("/")
        self.assertEqual(page.evaluate("document.activeElement.id"), "search")
        page.keyboard.press("Escape")
        page.keyboard.press("Alt+ArrowDown")
        page.wait_for_function("document.querySelector('#view-title').textContent === 'Mentions'")
        page.keyboard.press("Alt+ArrowUp")
        page.wait_for_function("document.querySelector('#view-title').textContent === 'Everything'")

        # Tooltips come up on keyboard focus, not only on hover.
        page.focus("#emoji-btn")
        page.keyboard.press("Shift+Tab")  # the character counter
        self.assertEqual(page.evaluate("document.activeElement.id"), "count")
        page.wait_for_selector("#tip:not([hidden])")
        self.assertIn("Characters", page.text_content("#tip"))
        self.assertIn("tip", page.get_attribute("#count", "aria-describedby"))
        page.keyboard.press("Escape")
        self.assertTrue(page.is_hidden("#tip"))

        # Actual times by default; relative after the setting changes.
        first_time = page.text_content(".group-head time")
        self.assertRegex(first_time, r"\b\d{1,2}:\d\d [AP]M\b")  # 12-hour local time
        page.click("#open-settings")
        page.click("label:has(input[value=relative])")
        page.wait_for_function("() => ![...document.querySelectorAll('.group-head time')].some(t => /\\d:\\d\\d/.test(t.textContent))")
        self.assertEqual(page.evaluate("localStorage.getItem('mc.timeDisplay')"), '"relative"')
        page.keyboard.press("Escape")

        # The channel list's edge moves with the arrow keys, and stays moved.
        page.focus("#resize-nav")
        page.keyboard.press("ArrowRight")
        page.keyboard.press("ArrowRight")
        width = "getComputedStyle(document.querySelector('#nav')).width"
        self.assertEqual(page.evaluate(width), "282px")
        page.reload()
        page.wait_for_selector("#conn.live", timeout=10000)
        self.assertEqual(page.evaluate(width), "282px")
        page.dblclick("#resize-nav")
        self.assertEqual(page.evaluate(width), "250px")
        self.assertEqual(errors, [])
        context.close()


if __name__ == "__main__":
    unittest.main()
