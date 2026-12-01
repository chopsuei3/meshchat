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

Schema 2 adds, per line, the fields the stock UI's pattern extracts (body is
the unescaped message text, NULL when that pattern rejects the line, which
then syncs but is never shown), and a full-text index over them for search
(FTS5 with the trigram tokenizer for substring matches, else word tokens,
else plain LIKE when this SQLite has no FTS5).

Schema 3 adds the call signs each message mentions, this server's channel
archive, and the ids of purged messages. Purging deletes only messages
outside the sync window, so the window (and messages_version) never change;
their ids are kept so a peer that still has them cannot bring them back.

Schema 4 adds the message a reply answers (reply_to), emoji reactions and
uploaded images. Reactions and images live only on this server.
"""

from __future__ import annotations

import logging
import os
import sqlite3

from . import protocol, render

log = logging.getLogger("meshchat.store")

SCHEMA_VERSION = 4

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
CREATE TABLE IF NOT EXISTS channel_state (
    name       TEXT PRIMARY KEY,
    archived   INTEGER NOT NULL,    -- 1: hidden from this server's channel lists
    changed    INTEGER NOT NULL,    -- when it was last archived or unarchived
    auto       INTEGER NOT NULL,    -- 1: archived for inactivity, not by an admin
    last_epoch NUMERIC              -- its newest message when archived
);
CREATE TABLE IF NOT EXISTS purged (
    id   TEXT PRIMARY KEY,          -- a purged message; never stored again
    time INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS reactions (
    message_id TEXT NOT NULL,
    call_sign  TEXT NOT NULL,       -- upper case
    emoji      TEXT NOT NULL,
    epoch      INTEGER NOT NULL,
    PRIMARY KEY (message_id, call_sign, emoji)
);
CREATE TRIGGER IF NOT EXISTS reactions_cleanup AFTER DELETE ON messages BEGIN
    DELETE FROM reactions WHERE message_id = old.id;
END;
CREATE TABLE IF NOT EXISTS images (
    name      TEXT PRIMARY KEY,     -- file name without .jpg: start of its SHA-256
    call_sign TEXT NOT NULL,        -- who uploaded it
    address   TEXT NOT NULL,        -- from where
    epoch     INTEGER NOT NULL,
    size      INTEGER NOT NULL,
    deleted   INTEGER NOT NULL DEFAULT 0
);
"""

# Schema 2: display fields of each line, as the stock UI's pattern sees them.
# Schema 3: mentions, " CALL1 CALL2 " (base call signs), NULL for none.
_UI_COLUMNS = (("body", "TEXT"), ("call_sign", "TEXT"), ("node", "TEXT"), ("platform", "TEXT"),
               ("channel", "TEXT"), ("mentions", "TEXT"))
_UI_INDEXES = """
CREATE INDEX IF NOT EXISTS messages_ui ON messages (epoch, seq) WHERE body IS NOT NULL;
CREATE INDEX IF NOT EXISTS messages_ui_channel ON messages (channel, epoch, seq) WHERE body IS NOT NULL;
CREATE INDEX IF NOT EXISTS messages_mentions ON messages (epoch, seq) WHERE mentions IS NOT NULL;
"""
_FTS_COLUMNS = "body, call_sign, node, channel"
_FTS_TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS messages_fts_insert AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts (rowid, {cols}) VALUES (new.seq, new.body, new.call_sign, new.node, new.channel);
END;
CREATE TRIGGER IF NOT EXISTS messages_fts_delete AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts (messages_fts, rowid, {cols})
        VALUES ('delete', old.seq, old.body, old.call_sign, old.node, old.channel);
END;
CREATE TRIGGER IF NOT EXISTS messages_fts_update AFTER UPDATE ON messages BEGIN
    INSERT INTO messages_fts (messages_fts, rowid, {cols})
        VALUES ('delete', old.seq, old.body, old.call_sign, old.node, old.channel);
    INSERT INTO messages_fts (rowid, {cols}) VALUES (new.seq, new.body, new.call_sign, new.node, new.channel);
END;
""".format(cols=_FTS_COLUMNS)
_UI_SELECT = ("SELECT m.seq, m.id, m.epoch, m.call_sign, m.node, m.platform, m.channel, m.body, m.reply_to"
              " FROM messages m")
_UI_FIELDS = ("seq", "id", "epoch", "call_sign", "node", "platform", "channel", "text", "reply_to")
_LIKE_COLUMNS = ("body", "call_sign", "node", "channel")


class Store:
    FTS_TOKENIZERS = ("trigram", "unicode61")  # tried in order when the index is first made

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
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(messages)")}
            missing = [(name, kind) for name, kind in _UI_COLUMNS if name not in columns]
            for name, kind in missing:
                self.db.execute("ALTER TABLE messages ADD COLUMN %s %s" % (name, kind))
            if missing:
                self._backfill_ui_columns()
            if "reply_to" not in columns:
                self.db.execute("ALTER TABLE messages ADD COLUMN reply_to TEXT")
                self._backfill_replies()
            self.db.executescript(_UI_INDEXES)
            self.db.execute("INSERT OR REPLACE INTO meta (name, value) VALUES ('schema_version', ?)",
                            (str(SCHEMA_VERSION),))
        self.fts = self._setup_fts()

    def _backfill_ui_columns(self):
        rows = self.db.execute("SELECT seq, raw FROM messages").fetchall()
        self.db.executemany("UPDATE messages SET body = ?, call_sign = ?, node = ?, platform = ?, channel = ?,"
                            " mentions = ? WHERE seq = ?", [_ui_values(bytes(raw)) + (seq,) for seq, raw in rows])
        if rows:
            log.info("schema %d: display fields filled in for %d stored messages", SCHEMA_VERSION, len(rows))

    def _backfill_replies(self):
        rows = self.db.execute("SELECT seq, epoch, channel, body FROM messages WHERE body LIKE ?",
                               (render.REPLY_MARK + " %",)).fetchall()
        for seq, _, _, body in rows:
            calls = render.mentions(body)
            self.db.execute("UPDATE messages SET mentions = ? WHERE seq = ?",
                            (" %s " % " ".join(calls) if calls else None, seq))
        self._link_replies(rows)

    def _link_replies(self, rows):
        """Set reply_to for the replies among [(seq, epoch, channel, body)]:
        the newest earlier message in the same channel from the quoted call
        sign that starts with the quoted words."""
        for seq, epoch, channel, body in rows:
            reply = render.parse_reply(body or "")
            if reply is None:
                continue
            candidates = self.db.execute(
                "SELECT id, body FROM messages WHERE body IS NOT NULL AND channel = ? AND call_sign = ? COLLATE NOCASE"
                " AND seq != ? AND epoch <= ? ORDER BY epoch DESC, seq DESC LIMIT 200",
                (channel, reply[0], seq, epoch)).fetchall()
            for msg_id, text in candidates:
                if render.snippet_matches(reply[1], text):
                    self.db.execute("UPDATE messages SET reply_to = ? WHERE seq = ?", (msg_id, seq))
                    break

    def _setup_fts(self):
        """The full-text mode in use: "trigram", "unicode61" or None (LIKE)."""
        row = self.db.execute("SELECT sql FROM sqlite_master WHERE name = 'messages_fts'").fetchone()
        if row:
            try:
                self.db.execute("SELECT rowid FROM messages_fts LIMIT 0")
                return "trigram" if "trigram" in row[0] else "unicode61"
            except sqlite3.OperationalError:
                # Made by an SQLite with FTS5 and opened by one without: drop
                # the triggers so inserts keep working; search uses LIKE.
                with self.db:
                    for name in ("insert", "delete", "update"):
                        self.db.execute("DROP TRIGGER IF EXISTS messages_fts_%s" % name)
                log.warning("this SQLite has no FTS5; search falls back to LIKE")
                return None
        for tokenizer in self.FTS_TOKENIZERS:
            try:
                self.db.execute("BEGIN")
                self.db.execute("CREATE VIRTUAL TABLE messages_fts USING fts5(%s, content='messages',"
                                " content_rowid='seq', tokenize='%s')" % (_FTS_COLUMNS, tokenizer))
                for statement in _FTS_TRIGGERS.split("END;")[:-1]:
                    self.db.execute(statement + "END;")
                self.db.execute("INSERT INTO messages_fts (messages_fts) VALUES ('rebuild')")
                self.db.execute("COMMIT")
                return tokenizer
            except sqlite3.OperationalError:
                self.db.execute("ROLLBACK")
        log.warning("this SQLite has no FTS5; search falls back to LIKE")
        return None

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
        replies = []
        with self.db:
            for token, (epoch, line) in candidates.items():
                if not epoch < valid_time:
                    continue
                msg_id = token.decode("ascii")
                values = _ui_values(line)
                cur = self.db.execute(
                    "INSERT OR IGNORE INTO messages (id, idnum, epoch, raw, received, source,"
                    " body, call_sign, node, platform, channel, mentions)"
                    " SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM purged WHERE id = ?)",
                    (msg_id, protocol.lua_hex(token), epoch, line, int(now), source) + values + (msg_id,),
                )
                if cur.rowcount:
                    inserted.append(line)
                    if values[0] and values[0].startswith(render.REPLY_MARK):
                        replies.append((cur.lastrowid, epoch, values[4], values[0]))
            # After the whole batch, so a reply finds a message that came with it.
            self._link_replies(replies)
        return inserted

    def has_id(self, msg_id):
        """Whether the id is stored, or was purged here."""
        return self.db.execute("SELECT 1 FROM messages WHERE id = ? UNION ALL SELECT 1 FROM purged WHERE id = ?",
                               (msg_id, msg_id)).fetchone() is not None

    def window(self, now, size):
        """Newest ``size`` messages in sort_and_trim_db() order (epoch, then id)."""
        valid_time = now + protocol.VALID_FUTURE_MESSAGE_TIME
        rows = self.db.execute("SELECT raw FROM messages WHERE epoch < ? %s LIMIT ?" % _WINDOW_ORDER,
                               (valid_time, size)).fetchall()
        rows.reverse()
        return [bytes(row[0]) for row in rows]

    def message_count(self):
        return self.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]

    # -- history for the UI -------------------------------------------------
    # Rows come back as dicts of _UI_FIELDS; "text" is the unescaped message.
    # Pages are newest first and continue with ``before`` = (epoch, seq) of
    # the oldest row so far.

    def latest_seq(self):
        return self.db.execute("SELECT COALESCE(MAX(seq), 0) FROM messages").fetchone()[0]

    def ui_count(self):
        return self.db.execute("SELECT COUNT(*) FROM messages WHERE body IS NOT NULL").fetchone()[0]

    def ui_page(self, channel=None, before=None, limit=100, mention=None, call=None):
        """A page of history, newest first. ``mention``: only messages that
        mention this base call sign; ``call``: only posts from this call sign."""
        where, args = _ui_filters(channel, before, mention=mention, call=call)
        return self._ui_rows(where, args, "m.epoch DESC, m.seq DESC", limit)

    def ui_newer(self, channel=None, after=None, limit=100, mention=None, call=None):
        """The page after the (epoch, seq) cursor ``after``, oldest first."""
        where, args = _ui_filters(channel, None, after=after, mention=mention, call=call)
        return self._ui_rows(where, args, "m.epoch, m.seq", limit)

    def ui_after(self, seq, limit=500):
        """Displayable rows inserted after ``seq``, in arrival order."""
        return self._ui_rows(["m.body IS NOT NULL", "m.seq > ?"], [seq], "m.seq", limit)

    def ui_by_id(self, msg_id):
        rows = self._ui_rows(["m.body IS NOT NULL", "m.id = ?"], [msg_id], "m.seq", 1)
        return rows[0] if rows else None

    def search(self, terms, ranges=(), channel=None, before=None, limit=100, mention=None, calls=()):
        """Rows containing every term (in body, call sign, node or channel,
        case-insensitively) and, if any ranges are given, with an epoch in
        one of the [start, end) ranges; if ``calls``, posted by one of them."""
        where, args = _ui_filters(channel, before, mention=mention)
        if calls:
            where.append("(%s)" % " OR ".join("m.call_sign = ? COLLATE NOCASE" for _ in calls))
            args += list(calls)
        fts = []
        for term in terms:
            if self.fts == "trigram" and len(term) >= 3:
                fts.append('"%s"' % term.replace('"', '""'))
            elif self.fts == "unicode61" and any(c.isalnum() for c in term):
                fts.append('"%s" *' % term.replace('"', '""'))
            else:
                pattern = "%" + _like_escape(term) + "%"
                where.append("(%s)" % " OR ".join("m.%s LIKE ? ESCAPE '!'" % c for c in _LIKE_COLUMNS))
                args += [pattern] * len(_LIKE_COLUMNS)
        if fts:
            where.append("m.seq IN (SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?)")
            args.append(" AND ".join(fts))
        if ranges:
            where.append("(%s)" % " OR ".join("(m.epoch >= ? AND m.epoch < ?)" for _ in ranges))
            for start, end in ranges:
                args += [start, end]
        return self._ui_rows(where, args, "m.epoch DESC, m.seq DESC", limit)

    def channel_counts(self):
        """{channel: (messages, newest seq)} over everything displayable."""
        rows = self.db.execute("SELECT channel, COUNT(*), MAX(seq) FROM messages WHERE body IS NOT NULL"
                               " GROUP BY channel").fetchall()
        return {channel: (count, last) for channel, count, last in rows}

    def count_after(self, seq, channel=None):
        sql = "SELECT COUNT(*) FROM messages WHERE body IS NOT NULL AND seq > ?"
        args = [seq]
        if channel is not None:
            sql += " AND channel = ?"
            args.append(channel)
        return self.db.execute(sql, args).fetchone()[0]

    def call_signs(self, limit=2000):
        """[(call sign, newest epoch)] of everyone who posted, newest first,
        one entry per call sign whatever its case."""
        return self.db.execute("SELECT call_sign, MAX(epoch) FROM messages WHERE body IS NOT NULL AND call_sign != ''"
                               " GROUP BY upper(call_sign) ORDER BY MAX(epoch) DESC LIMIT ?", (limit,)).fetchall()

    def mentions_after(self, call, seq, limit=500):
        """[(seq, channel, call sign)] of the newest ``limit`` messages after
        ``seq`` that mention the base call sign ``call``, newest first."""
        return self.db.execute("SELECT seq, channel, call_sign FROM messages WHERE seq > ? AND mentions IS NOT NULL"
                               " AND instr(mentions, ?) > 0 ORDER BY seq DESC LIMIT ?",
                               (seq, " %s " % call, limit)).fetchall()

    def export_rows(self, channel=None, start=None, end=None, limit=100000):
        where, args = _ui_filters(channel, None)
        if start is not None:
            where.append("m.epoch >= ?")
            args.append(start)
        if end is not None:
            where.append("m.epoch < ?")
            args.append(end)
        return self._ui_rows(where, args, "m.epoch, m.seq", limit)

    def _ui_rows(self, where, args, order, limit):
        sql = "%s WHERE %s ORDER BY %s LIMIT ?" % (_UI_SELECT, " AND ".join(where), order)
        return [dict(zip(_UI_FIELDS, row)) for row in self.db.execute(sql, list(args) + [limit])]

    # -- channel archive (this server only) ---------------------------------

    def channel_states(self):
        """{name: {archived, changed, auto, last_epoch}} of every channel
        ever archived."""
        rows = self.db.execute("SELECT name, archived, changed, auto, last_epoch FROM channel_state").fetchall()
        return {name: {"archived": bool(archived), "changed": changed, "auto": bool(auto), "last_epoch": last}
                for name, archived, changed, auto, last in rows}

    def archived_channels(self):
        return sorted(row[0] for row in self.db.execute("SELECT name FROM channel_state WHERE archived = 1"))

    def set_archived(self, name, archived, now, auto=False):
        with self.db:
            self._set_archived(name, archived, now, auto)

    def _set_archived(self, name, archived, now, auto):
        newest = self.db.execute("SELECT MAX(epoch) FROM messages WHERE body IS NOT NULL AND channel = ?",
                                 (name,)).fetchone()[0]
        self.db.execute("INSERT OR REPLACE INTO channel_state (name, archived, changed, auto, last_epoch)"
                        " VALUES (?, ?, ?, ?, ?)", (name, int(archived), int(now), int(auto and archived), newest))

    def unarchive_for(self, lines, now):
        """Unarchive the channels of just-stored lines that are newer than
        anything the channel had when it was archived (an old message
        arriving late from a peer does not count). Returns those channels."""
        archived = dict(self.db.execute("SELECT name, last_epoch FROM channel_state WHERE archived = 1").fetchall())
        if not archived:
            return []
        names = []
        for line in lines:
            message = protocol.parse_ui_message(line)
            if message is None or message["channel"] not in archived or message["channel"] in names:
                continue
            newest = archived[message["channel"]]
            if newest is None or (message["epoch"] is not None and message["epoch"] > newest):
                names.append(message["channel"])
        if names:
            with self.db:
                for name in names:
                    self._set_archived(name, False, now, False)
        return names

    def auto_archive(self, now, days, exempt=()):
        """Archive channels whose newest message is more than ``days`` old,
        unless their archive state changed within that time (an admin
        unarchived them). Returns the channels archived."""
        cutoff = now - days * 86400
        states = self.channel_states()
        rows = self.db.execute("SELECT channel FROM messages WHERE body IS NOT NULL GROUP BY channel"
                               " HAVING MAX(epoch) < ?", (cutoff,)).fetchall()
        names = [name for (name,) in rows if name not in exempt
                 and not states.get(name, {}).get("archived") and states.get(name, {}).get("changed", 0) < cutoff]
        if names:
            with self.db:
                for name in names:
                    self._set_archived(name, True, now, True)
        return names

    # -- purge (this server only) -------------------------------------------

    def purge_counts(self, channel, now, window_size, min_age):
        """How a purge of ``channel`` ("" for posts to no channel, None for
        every channel) would go: {total, in_window, too_new, purgeable}.
        Only messages outside the newest-``window_size`` sync window and
        older than ``min_age`` seconds can be purged."""
        scope, args = _purge_scope(channel)
        total, in_window, too_new = self.db.execute(
            "SELECT COUNT(*), COALESCE(SUM(w.seq IS NOT NULL), 0), COALESCE(SUM(w.seq IS NULL AND m.epoch >= ?), 0)"
            " FROM messages m LEFT JOIN (%s) w ON w.seq = m.seq WHERE %s" % (_WINDOW_SEQS, scope),
            [now - min_age, now + protocol.VALID_FUTURE_MESSAGE_TIME, window_size] + args).fetchone()
        return {"total": total, "in_window": in_window, "too_new": too_new, "purgeable": total - in_window - too_new}

    def purge(self, channel, now, window_size, min_age):
        """Delete the purgeable messages of ``channel`` (see purge_counts)
        and remember their ids. Returns how many were deleted."""
        scope, args = _purge_scope(channel)
        with self.db:
            rows = self.db.execute(
                "SELECT m.seq, m.id FROM messages m WHERE %s AND m.epoch < ? AND m.seq NOT IN (%s)" % (scope, _WINDOW_SEQS),
                args + [now - min_age, now + protocol.VALID_FUTURE_MESSAGE_TIME, window_size]).fetchall()
            self.db.executemany("INSERT OR IGNORE INTO purged (id, time) VALUES (?, ?)",
                                [(msg_id, int(now)) for _, msg_id in rows])
            self.db.executemany("DELETE FROM messages WHERE seq = ?", [(seq,) for seq, _ in rows])
        return len(rows)

    # -- reactions (this server only) ----------------------------------------

    def set_reaction(self, msg_id, call_sign, emoji, on, now):
        with self.db:
            if on:
                self.db.execute("INSERT OR IGNORE INTO reactions (message_id, call_sign, emoji, epoch) VALUES (?, ?, ?, ?)",
                                (msg_id, call_sign.upper(), emoji, int(now)))
            else:
                self.db.execute("DELETE FROM reactions WHERE message_id = ? AND call_sign = ? AND emoji = ?",
                                (msg_id, call_sign.upper(), emoji))

    def reaction_counts(self, msg_id, call_sign):
        """(different emoji on the message, reactions by this call sign on it)."""
        return self.db.execute("SELECT COUNT(DISTINCT emoji), COALESCE(SUM(call_sign = ?), 0) FROM reactions"
                               " WHERE message_id = ?", (call_sign.upper(), msg_id)).fetchone()

    def reactions_for(self, ids):
        """{message id: [{"emoji", "calls"}]}, each emoji in the order it was
        first used and its call signs in the order they reacted."""
        ids = list(dict.fromkeys(ids))
        out = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            rows = self.db.execute("SELECT message_id, emoji, call_sign FROM reactions WHERE message_id IN (%s)"
                                   " ORDER BY epoch, rowid" % ",".join("?" * len(chunk)), chunk)
            for msg_id, emoji, call_sign in rows:
                entries = out.setdefault(msg_id, [])
                entry = next((e for e in entries if e["emoji"] == emoji), None)
                if entry is None:
                    entry = {"emoji": emoji, "calls": []}
                    entries.append(entry)
                entry["calls"].append(call_sign)
        return out

    # -- images (this server only) ---------------------------------------------

    def add_image(self, name, call_sign, address, size, now):
        """Record an upload; False if this exact image was already there."""
        with self.db:
            cur = self.db.execute("INSERT OR IGNORE INTO images (name, call_sign, address, epoch, size) VALUES (?, ?, ?, ?, ?)",
                                  (name, call_sign, address, int(now), size))
            if not cur.rowcount:
                self.db.execute("UPDATE images SET deleted = 0 WHERE name = ?", (name,))
        return bool(cur.rowcount)

    def image(self, name):
        row = self.db.execute("SELECT name, call_sign, address, epoch, size, deleted FROM images WHERE name = ?",
                              (name,)).fetchone()
        return dict(zip(("name", "call_sign", "address", "epoch", "size", "deleted"), row)) if row else None

    def image_bytes(self):
        return self.db.execute("SELECT COALESCE(SUM(size), 0) FROM images WHERE deleted = 0").fetchone()[0]

    def image_count(self):
        return self.db.execute("SELECT COUNT(*) FROM images WHERE deleted = 0").fetchone()[0]

    def delete_image(self, name):
        with self.db:
            return bool(self.db.execute("UPDATE images SET deleted = 1 WHERE name = ? AND deleted = 0", (name,)).rowcount)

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


_WINDOW_ORDER = "ORDER BY epoch DESC, idnum DESC, raw DESC"
# The seqs of the sync window; parameters: the valid-time limit, the window size.
_WINDOW_SEQS = "SELECT seq FROM messages WHERE epoch < ? %s LIMIT ?" % _WINDOW_ORDER


def _purge_scope(channel):
    """The displayable messages of one channel, or of every channel (None)."""
    if channel is None:
        return "m.body IS NOT NULL", []
    return "m.body IS NOT NULL AND m.channel = ?", [channel]


def _ui_values(line):
    """(body, call_sign, node, platform, channel, mentions) of a line, all
    None when the stock UI's pattern rejects it."""
    message = protocol.parse_ui_message(line)
    if message is None:
        return (None,) * 6
    calls = render.mentions(message["message"])
    return (message["message"], message["call_sign"], message["node"], message["platform"], message["channel"],
            " %s " % " ".join(calls) if calls else None)


def _ui_filters(channel, before, after=None, mention=None, call=None):
    where, args = ["m.body IS NOT NULL"], []
    if channel is not None:
        where.append("m.channel = ?")
        args.append(channel)
    if before is not None:
        where.append("(m.epoch, m.seq) < (?, ?)")
        args += list(before)
    if after is not None:
        where.append("(m.epoch, m.seq) > (?, ?)")
        args += list(after)
    if mention:
        where.append("m.mentions IS NOT NULL AND instr(m.mentions, ?) > 0")
        args.append(" %s " % mention)
    if call:
        where.append("m.call_sign = ? COLLATE NOCASE")
        args.append(call)
    return where, args


def _like_escape(term):
    return term.replace("!", "!!").replace("%", "!%").replace("_", "!_")
