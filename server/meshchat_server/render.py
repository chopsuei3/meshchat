# MeshChat-compatible server for Linux hosts -- safe rendering of message fields.
#
# MODIFIED VERSION OF MESHCHAT. This is a Python reimplementation of the
# MeshChat CGI API and sync daemon, derived from MeshChat (Lua) by Tim
# Wilkinson (KN6PLV) and Trevor Paskett (K7FPV). It is not the original
# MeshChat software and is not maintained by its authors.
#
#   Part of AREDN -- Used for creating Amateur Radio Emergency Data Networks
#   Copyright (C) 2022 Tim Wilkinson
#   Based on code (C) Trevor Paskett (see https://github.com/tpaskett)
#   See Contributors file for additional contributors
#
#   This program is free software: you can redistribute it and/or modify
#   it under the terms of the GNU General Public License as published by
#   the Free Software Foundation version 3 of the License.
#
#   This program is distributed in the hope that it will be useful,
#   but WITHOUT ANY WARRANTY; without even the implied warranty of
#   MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#   GNU General Public License for more details.
#
#   You should have received a copy of the GNU General Public License
#   along with this program.  If not, see <http://www.gnu.org/licenses/>.
#
#   Additional Terms:
#
#   Additional use restrictions exist on the AREDN(TM) trademark and logo.
#       See AREDNLicense.txt for more info.
#
#   Attributions to the AREDN Project must be retained in the source code.
#   If importing this code into a new or existing project attribution
#   to the AREDN project must be added to the source code.
#
#   You must not misrepresent the origin of the material contained within.
#
#   Modified versions must be modified to attribute to the original source
#   and be marked in reasonable ways as differentiate it from the original
#   version

"""Turning stored message fields into something a browser can show safely.

Every field that came from a peer is untrusted: the stock UI pastes message
text, call signs, channels and node names into its page as HTML, so any
station in the zone can run script in every viewer's browser. Here every
field is HTML-escaped first; links are then found in the escaped text, and
only http/https URLs and bare *.local.mesh host names become links. The UI
inserts ``html`` (and nothing else) as markup; all other fields go in as text.

Mentions are a text convention: "@CALL" as a word of its own, outside links.
They are matched on the call sign only (base_call), so @kn6skp, @KN6SKP-1
and @KN6SKP/M all mention KN6SKP. Stock MeshChat shows them as plain text.

Replies are a text convention too: a first line "↪ CALL: start of the
message answered…", which stock MeshChat shows as a readable quote. This
server links it to the message it quotes, and counts it as a mention of CALL.
"""

import html
import re

# On escaped text, "&" only starts an entity, so a URL may contain "&amp;"
# but stops at &lt; &gt; &quot; &#x27;, whitespace and a stray "&".
_URL_CHARS = r"(?:[^\s&<>\"'`]|&amp;)"
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
_LINK = re.compile(
    r"(?P<url>\bhttps?://%s+)"
    r"|(?P<host>(?<![\w.@/:-])%s(?:\.%s)*\.local\.mesh(?![\w-])(?::\d{1,5})?(?:/%s*)?)"
    % (_URL_CHARS, _LABEL, _LABEL, _URL_CHARS),
    re.IGNORECASE,
)
_TRAILING = ".,:;!?)]}"
_NODE = re.compile(r"%s(?:\.%s)*(?::\d{1,5})?\Z" % (_LABEL, _LABEL))
# "@" not joined to a word (user@host), then letters and digits with at least
# one letter, "/" parts (KN6SKP/M) and an SSID (-1), not followed by more of
# a word or a host name (@kn6skp-hap, @kn6skp.local.mesh, @kn6skp:8080).
_MENTION = re.compile(
    r"(?<![\w@./:-])@(?P<call>(?=[A-Za-z0-9/]*[A-Za-z])[A-Za-z0-9]+(?:/[A-Za-z0-9]+)*(?:-[0-9]{1,2})?)"
    r"(?![\w@-]|[./:]\w)")
_SSID = re.compile(r"-[0-9]{1,2}\Z")
REPLY_MARK = "↪"  # ↪
_REPLY = re.compile(r"↪ ([A-Za-z0-9/_.-]{1,32}): ([^\n]{1,200})\n")


def escape(text):
    return html.escape(text, quote=True)


def base_call(call):
    """The call sign alone, upper case: no SSID (-1), and of "/" parts
    (VE3/W6EOC, KN6SKP/M) the longest. Mentions match on this."""
    call = _SSID.sub("", (call or "").strip().upper())
    parts = [part for part in call.split("/") if part]
    return max(parts, key=len) if len(parts) > 1 else call


def _trim(link):
    """Drop trailing punctuation that is almost always the sentence's, never
    cutting an entity such as &amp; in half."""
    while link and link[-1] in _TRAILING:
        if link.endswith(";") and re.search(r"&(?:amp|lt|gt|quot|#x27);\Z", link):
            break
        if link.endswith(")") and link.count("(") >= link.count(")"):
            break
        link = link[:-1]
    return link


def _links(escaped):
    """(start, end, markup) of each link in already-escaped text."""
    found = []
    for m in _LINK.finditer(escaped):
        link = _trim(m.group(0))
        if not link or (m.group("url") and re.fullmatch(r"https?://", link, re.IGNORECASE)):
            continue
        href = link if m.group("url") else "http://" + link
        found.append((m.start(), m.start() + len(link),
                      '<a href="%s" target="_blank" rel="noopener noreferrer">%s</a>' % (href, link)))
    return found


def _mentions(escaped, links):
    """(start, end, markup) of each mention outside the links, and the base
    call signs mentioned, in order of first appearance."""
    found, calls = [], []
    for m in _MENTION.finditer(escaped):
        if any(start <= m.start() < end for start, end, _ in links):
            continue
        call = base_call(m.group("call"))
        if call not in calls:
            calls.append(call)
        found.append((m.start(), m.end(), '<span class="at" data-call="%s">%s</span>' % (escape(call), m.group(0))))
    return found, calls


def _splice(escaped, pieces):
    out, pos = [], 0
    for start, end, markup in sorted(pieces):
        out.append(escaped[pos:start])
        out.append(markup)
        pos = end
    out.append(escaped[pos:])
    return "".join(out)


def linkify(escaped):
    """Wrap links in already-escaped text in <a> elements."""
    return _splice(escaped, _links(escaped))


def render_text(text):
    """(safe HTML, base call signs mentioned) for message text: escaped,
    links and mentions marked up, line breaks kept."""
    escaped = escape(text.replace("\r\n", "\n").replace("\r", "\n"))
    links = _links(escaped)
    mentions, calls = _mentions(escaped, links)
    return _splice(escaped, links + mentions).replace("\n", "<br>"), calls


def message_html(text):
    """Message text as safe HTML: escaped, linked, line breaks kept."""
    return render_text(text)[0]


def parse_reply(text):
    """(call sign, quoted start, the reply itself) when the text starts with
    a reply line, else None."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    m = _REPLY.match(text)
    if not m or not text[m.end():].strip():
        return None
    return m.group(1), m.group(2).strip(), text[m.end():]


def snippet_matches(snippet, text):
    """Whether a reply's quoted start is the start of ``text`` (spacing and
    a trailing "…" aside; a quoted reply is matched on its own words)."""
    reply = parse_reply(text)
    if reply:
        text = reply[2]
    quoted = " ".join(snippet.rstrip("…").split())
    return bool(quoted) and " ".join(text.split()).startswith(quoted)


def analyze(text):
    """{"html", "mentions", "reply"} for message text. A reply's first line
    is left out of the HTML (the UI shows it as a quote) and its call sign
    counts as mentioned; @mentions inside the quote don't count."""
    reply = parse_reply(text)
    markup, calls = render_text(reply[2] if reply else text)
    if reply:
        base = base_call(reply[0])
        calls = [base] + [c for c in calls if c != base]
    return {"html": markup, "mentions": calls,
            "reply": {"call": reply[0], "snippet": reply[1]} if reply else None}


def mentions(text):
    """Base call signs a message mentions (a reply mentions whom it answers)."""
    return analyze(text)["mentions"]


def node_url(node, platform):
    """Link to a node's web page, as the stock UI builds it, or None when
    the name is not a plain host name (it is peer data, so it is checked)."""
    if not node or not _NODE.match(node):
        return None
    if "." in node:
        host = node
    else:
        name, _, port = node.partition(":")
        host = name + ".local.mesh" + (":" + port if port else "")
    return "http://%s%s/" % (host, ":8080" if platform == "node" else "")


def ui_message(row):
    """The JSON object the UI gets for one stored message."""
    text = row["text"]
    parts = analyze(text)
    reply = parts["reply"]
    if reply is not None:
        reply = dict(reply, id=row.get("reply_to"))
    return {
        "seq": row["seq"],
        "id": row["id"],
        "epoch": row["epoch"],
        "call_sign": row["call_sign"],
        "node": row["node"],
        "node_url": node_url(row["node"], row["platform"]),
        "platform": row["platform"],
        "channel": row["channel"],
        "text": text,
        "html": parts["html"],
        "mentions": parts["mentions"],
        "reply": reply,
    }


def ui_user(user, now, active=240, idle=120):
    """A users-list entry with its presence state, or None once it is older
    than ``active`` seconds (the stock UI's 4 and 2 minute rules)."""
    epoch = user.get("epoch")
    if epoch is None:
        return None
    age = now - epoch
    if age > active:
        return None
    return dict(user, node_url=node_url(user["node"], user["platform"]),
                state="idle" if age > idle else "active", age=max(0, int(age)))
