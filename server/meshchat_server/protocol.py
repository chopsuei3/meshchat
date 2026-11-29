# MeshChat-compatible server for Linux hosts -- peer protocol rules.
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

"""Wire-format rules of the MeshChat 2.18 peer protocol.

Every function here mirrors a specific piece of the Lua source
(src/data/www/cgi-bin/meshchat, meshchatlib.lua, usr/local/bin/meshchatsync).
All data is handled as bytes so lines go back on the wire exactly as they
arrived.

Lua's ``%s`` is C ``isspace()`` in the "C" locale (space, \\t, \\n, \\v, \\f,
\\r) and Python's *bytes* ``\\s`` is exactly that set, so every pattern below
is a bytes pattern. ``\\Z`` stands in for Lua's ``$`` (Python's ``$`` would
also match before a trailing newline).
"""

from __future__ import annotations

import hashlib
import re

# meshchatconfig.lua
MAX_MESSAGES_DB_SIZE = 500
VALID_FUTURE_MESSAGE_TIME = 30 * 24 * 60 * 60

# tonumber(s, 16) is strtoul(); unsigned long is 32 bits on the hAP (MIPS32),
# so ids longer than 8 hex digits saturate there. Stock clients only make
# 8-digit ids, so this never matters in practice.
LUA_ULONG_MAX = 0xFFFFFFFF

# sort_and_trim_db(): line:match("^(%x+)\t(%S+)\t")
_TRIM_RE = re.compile(rb"([0-9A-Fa-f]+)\t(\S+)\t")
# get_messages_version_file(): line:match("^([0-9a-f]+)") -- lowercase only
_VERSION_RE = re.compile(rb"[0-9a-f]+")
# merge_messages(): line:match("^(%S+)%s")
_MERGE_KEY_RE = re.compile(rb"(\S+)\s")
# messages(): "^(%S+)\t(%S+)\t(.+)\t([^\t]+)\t(%S*)\t(%S+)\t(%S*)$"
_UI_MESSAGE_RE = re.compile(rb"(\S+)\t(\S+)\t(.+)\t([^\t]+)\t(\S*)\t(\S+)\t(\S*)\Z", re.S)
# merge_users(): "^(%S+\t%S+\t%S+)\t(.*)$"
_USER_KEY_RE = re.compile(rb"(\S+\t\S+\t\S+)\t(.*)\Z", re.S)
# users(): "^(.*)\t(.*)\t(.*)\t(.*)\t(.*)$"
_UI_USER_RE = re.compile(rb"(.*)\t(.*)\t(.*)\t(.*)\t(.*)\Z", re.S)
# messages() / messages_version_ui(): line:match("^([^\t]+)\t")
_LOCAL_USER_KEY_RE = re.compile(rb"([^\t]+)\t")

# Lua 5.1 tonumber(s) (strtod, then a strtoul retry for "0x..."), restricted
# to finite values; inf/nan would be dropped by the trim anyway.
_DEC_NUMBER_RE = re.compile(rb"\s*([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)\s*\Z")
_HEX_NUMBER_RE = re.compile(rb"\s*([+-]?0[xX][0-9A-Fa-f]+)\s*\Z")

EMPTY_MD5 = hashlib.md5(b"").hexdigest()


def lua_tonumber(value):
    """Lua 5.1 ``tonumber(value)`` for a bytes value; None when Lua gives nil."""
    if value is None:
        return None
    m = _DEC_NUMBER_RE.match(value)
    if m:
        text = m.group(1)
        if b"." in text or b"e" in text or b"E" in text:
            number = float(text)
            if number != number or number in (float("inf"), float("-inf")):
                return None
            return int(number) if number.is_integer() else number
        return int(text)
    m = _HEX_NUMBER_RE.match(value)
    if m:
        return int(m.group(1), 16)
    return None


def lua_hex(token):
    """Lua 5.1 ``tonumber(token, 16)`` for a run of hex digits."""
    return min(int(token, 16), LUA_ULONG_MAX)


def md5_hex(data):
    return hashlib.md5(data).hexdigest()


def escape_message(message):
    """send_message(): message:gsub("\\n", "\\\\n"):gsub('"', '\\\\"'):gsub("\\t", " ")."""
    return message.replace(b"\n", b"\\n").replace(b'"', b'\\"').replace(b"\t", b" ")


def unescape_message(message):
    """messages(): message:gsub("\\\\n", "\\n"):gsub('\\\\"', '"')."""
    return message.replace(b"\\n", b"\n").replace(b'\\"', b'"')


def format_line(msg_id, epoch, escaped_message, call_sign, node, platform, channel):
    """One messages-DB line: id, epoch, message, call_sign, node, platform, channel."""
    return b"\t".join((msg_id, epoch, escaped_message, call_sign, node, platform, channel))


def split_lines(body):
    """Lines as Lua's io.lines() yields them from a file holding ``body``."""
    lines = body.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    return lines


def join_lines(lines):
    """The body the Lua CGI prints for these lines: print(line) for each."""
    return b"".join(line + b"\n" for line in lines)


def parse_sync_line(line):
    """(id_token, epoch_number) for a line sort_and_trim_db() can keep, else None.

    The future-epoch cut is applied separately because it depends on the clock.
    """
    m = _TRIM_RE.match(line)
    if not m:
        return None
    epoch = lua_tonumber(m.group(2))
    if epoch is None:
        return None
    return m.group(1), epoch


def merge_key(line):
    """merge_messages() dedup key: the first whitespace-delimited token."""
    m = _MERGE_KEY_RE.match(line)
    return m.group(1) if m else None


def messages_version(lines):
    """get_messages_version_file(): sum of the leading lowercase-hex run of each line."""
    total = 0
    for line in lines:
        m = _VERSION_RE.match(line)
        if m:
            total += lua_hex(m.group(0))
    return total


def version_string(total):
    """How Lua writes the version number. Sums stay below 1e14 (500 ids of
    at most 0xFFFFFFFF each), where %.14g and integer formatting agree."""
    return str(total)


def sort_and_trim(lines, now, max_size=MAX_MESSAGES_DB_SIZE):
    """Exact mirror of sort_and_trim_db(), including its quirk that lines it
    drops (unparseable or too far in the future) still use up window slots
    on the pass that drops them."""
    valid_time = now + VALID_FUTURE_MESSAGE_TIME
    unused_count = max_size
    kept = []
    for line in lines:
        parsed = parse_sync_line(line)
        if parsed is not None and parsed[1] < valid_time:
            kept.append((parsed[1], lua_hex(parsed[0]), line))
        unused_count -= 1
    kept.sort(key=lambda item: (item[0], item[1]))
    out = []
    for _epoch, _idnum, line in kept:
        unused_count += 1
        if unused_count > 0:
            out.append(line)
    return out


def parse_ui_message(line):
    """messages(): the JSON object the UI gets for one line, or None if the
    Lua pattern rejects the line (such lines still sync, they just don't show)."""
    m = _UI_MESSAGE_RE.match(line)
    if not m:
        return None
    msg_id, epoch, message, call_sign, node, platform, channel = m.groups()
    return {
        "id": _text(msg_id),
        "epoch": lua_tonumber(epoch),
        "message": _text(unescape_message(message)),
        "call_sign": _text(call_sign),
        "node": _text(node),
        "platform": _text(platform),
        "channel": _text(channel),
    }


def parse_ui_user(line):
    """users(): the JSON object for one users-file line, or None."""
    m = _UI_USER_RE.match(line)
    if not m:
        return None
    call_sign, user_id, node, epoch, platform = m.groups()
    if not epoch:
        return None
    return {
        "epoch": lua_tonumber(epoch),
        "id": _text(user_id),
        "call_sign": _text(call_sign),
        "node": _text(node),
        "platform": _text(platform),
    }


def local_user_key(line):
    m = _LOCAL_USER_KEY_RE.match(line)
    return m.group(1) if m else None


def parse_user_lines(lines):
    """merge_users(): {"call\\tid\\tnode": "epoch\\tplatform"} from users lines,
    skipping any line containing "error" or not matching the key pattern."""
    users = {}
    for line in lines:
        m = _USER_KEY_RE.match(line)
        if m and b"error" not in line:
            users[m.group(1)] = m.group(2)
    return users


def merge_users(remote, local):
    """merge_users(): union, keeping the local value only when it compares
    greater as a byte string (Lua string <, C locale)."""
    merged = {}
    for key, remote_value in remote.items():
        local_value = local.get(key)
        if local_value is not None and local_value > remote_value:
            merged[key] = local_value
        else:
            merged[key] = remote_value
    for key, local_value in local.items():
        if key not in remote:
            merged[key] = local_value
    return merged


def users_line(call_sign, user_id, node, epoch, platform):
    """The local users-file line messages()/messages_version_ui() write."""
    return b"\t".join((call_sign, user_id, node, epoch, platform))


def platform_for_port(port):
    """node_list(): port 8080 means a MeshChat node, anything else a "pi"."""
    return "node" if str(port) == "8080" else "pi"


def _text(value):
    return value.decode("utf-8", "replace")
