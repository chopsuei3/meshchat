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


def escape(text):
    return html.escape(text, quote=True)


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


def linkify(escaped):
    """Wrap links in already-escaped text in <a> elements."""
    out, pos = [], 0
    for m in _LINK.finditer(escaped):
        link = _trim(m.group(0))
        if not link or (m.group("url") and re.fullmatch(r"https?://", link, re.IGNORECASE)):
            continue
        href = link if m.group("url") else "http://" + link
        out.append(escaped[pos:m.start()])
        out.append('<a href="%s" target="_blank" rel="noopener noreferrer">%s</a>' % (href, link))
        pos = m.start() + len(link)
    out.append(escaped[pos:])
    return "".join(out)


def message_html(text):
    """Message text as safe HTML: escaped, linked, line breaks kept."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return linkify(escape(text)).replace("\n", "<br>")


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
        "html": message_html(text),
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
