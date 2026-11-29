# MeshChat-compatible server for Linux hosts -- SQLite storage.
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

"""Full message history and user lists in SQLite (WAL).

Message lines are stored byte-for-byte as they arrived, so the sync window
can be re-served exactly. Only lines that sort_and_trim_db() would keep are
stored; everything else would be dropped by every stock node on its next trim.
"""

from __future__ import annotations

import os
import sqlite3

from . import protocol

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    seq      INTEGER PRIMARY KEY,   -- local arrival order
    id       TEXT NOT NULL UNIQUE,  -- first field of the line, as received
    idnum    INTEGER NOT NULL,      -- tonumber(id, 16), the trim's tie-breaker
    epoch    NUMERIC NOT NULL,      -- tonumber(epoch), the trim's sort key
    raw      BLOB NOT NULL,         -- exact line bytes, no trailing newline
    received INTEGER NOT NULL,      -- local time first seen
    source   TEXT NOT NULL          -- 'local' or the peer it came from
);
CREATE INDEX IF NOT EXISTS messages_by_time ON messages (epoch, idnum);
CREATE TABLE IF NOT EXISTS local_users (
    call_sign BLOB PRIMARY KEY,     -- users_local is keyed by call sign
    line      BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS remote_users (
    key   BLOB PRIMARY KEY,         -- "call_sign\\tid\\tnode"
    value BLOB NOT NULL             -- "epoch\\tplatform"
);
CREATE TABLE IF NOT EXISTS meta (
    name  TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class Store:
    def __init__(self, path):
        directory = os.path.dirname(os.path.abspath(path))
        if directory:
            os.makedirs(directory, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        with self.db:
            self.db.executescript(_SCHEMA)
            self.db.execute(
                "INSERT OR IGNORE INTO meta (name, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )

    def close(self):
        self.db.close()

    def get_meta(self, name):
        row = self.db.execute("SELECT value FROM meta WHERE name = ?", (name,)).fetchone()
        return row[0] if row else None

    def set_meta(self, name, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO meta (name, value) VALUES (?, ?)", (name, value))

    # -- messages ---------------------------------------------------------

    def add_lines(self, lines, source, now):
        """Add every line whose id is not known yet; never touch existing rows.

        Returns the lines actually inserted. Lines the Lua trim would drop
        (unparseable, or epoch at least 30 days ahead of ``now``) are skipped,
        as are lines with an embedded newline, which would split on the wire.
        """
        valid_time = now + protocol.VALID_FUTURE_MESSAGE_TIME
        # merge_messages() builds rmsg[id] = line, so a repeated id in one
        # body resolves to its last line.
        candidates = {}
        for line in lines:
            if b"\n" in line:
                continue
            parsed = protocol.parse_sync_line(line)
            if parsed is None:
                continue
            candidates[parsed[0]] = (parsed[1], line)
        inserted = []
        with self.db:
            for token, (epoch, line) in candidates.items():
                if not epoch < valid_time:
                    continue
                cur = self.db.execute(
                    "INSERT OR IGNORE INTO messages (id, idnum, epoch, raw, received, source)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (token.decode("ascii"), protocol.lua_hex(token), epoch, line, int(now), source),
                )
                if cur.rowcount:
                    inserted.append(line)
        return inserted

    def has_id(self, msg_id):
        return self.db.execute("SELECT 1 FROM messages WHERE id = ?", (msg_id,)).fetchone() is not None

    def window(self, now, size):
        """Newest ``size`` messages in sort_and_trim_db() order (epoch, then id)."""
        valid_time = now + protocol.VALID_FUTURE_MESSAGE_TIME
        rows = self.db.execute(
            "SELECT raw FROM messages WHERE epoch < ?"
            " ORDER BY epoch DESC, idnum DESC, raw DESC LIMIT ?",
            (valid_time, size),
        ).fetchall()
        rows.reverse()
        return [bytes(row[0]) for row in rows]

    def message_count(self):
        return self.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]

    # -- users ------------------------------------------------------------

    def local_user_lines(self):
        rows = self.db.execute("SELECT line FROM local_users ORDER BY call_sign").fetchall()
        return [bytes(row[0]) for row in rows]

    def set_local_user(self, call_sign, line):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO local_users (call_sign, line) VALUES (?, ?)", (call_sign, line)
            )

    def remote_users(self):
        rows = self.db.execute("SELECT key, value FROM remote_users").fetchall()
        return {bytes(key): bytes(value) for key, value in rows}

    def remote_user_lines(self):
        rows = self.db.execute("SELECT key, value FROM remote_users ORDER BY key").fetchall()
        return [bytes(key) + b"\t" + bytes(value) for key, value in rows]

    def merge_remote_users(self, remote):
        """merge_users() against the stored remote-users list. Returns the
        number of entries added or changed."""
        current = self.remote_users()
        merged = protocol.merge_users(remote, current)
        changed = [(k, v) for k, v in merged.items() if current.get(k) != v]
        if changed:
            with self.db:
                self.db.executemany("INSERT OR REPLACE INTO remote_users (key, value) VALUES (?, ?)", changed)
        return len(changed)
