# MeshChat-compatible server for Linux hosts -- removing messages from outside the zone.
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

"""Remove messages that came from outside the zone.

A stock MeshChat node takes its zone from its own Local Services list. While
that list is being changed it can briefly have none, fall back to the
AREDN-wide "MeshChat" zone, and pull that zone's messages into its own
list; this server then copies them from it. A message line carries no zone,
only the node it was posted through, so this keeps the posts from the nodes
in [cleanup] keep_nodes (and from this server) and removes all others. Their
ids are recorded as purged, so a peer that still has them can't bring them
back.

    python3 -B -m meshchat_server.cleanup -c /etc/meshchat-server.ini [--dry-run]

It is safe to run while the server is running; open pages show the change
when reloaded.
"""

import argparse
import os
import sqlite3
import sys
import time

from .config import ConfigError, load_config

_SUFFIX = ".local.mesh"


def base_node(node):
    node = (node or "").strip().lower()
    return node[:-len(_SUFFIX)] if node.endswith(_SUFFIX) else node


def remove_outside(db_path, keep, dry_run=False, now=None):
    """Remove (or with ``dry_run`` only count) the shown messages posted
    through nodes not in ``keep``. Returns ({node: count}, messages left)."""
    keep = {base_node(node) for node in keep}
    db = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'purged'").fetchone():
            raise sqlite3.OperationalError("this database is older than the server; start the server once to upgrade it")
        db.execute("BEGIN IMMEDIATE")  # the server waits; nothing arrives in between
        try:
            outside = {}
            for seq, msg_id, node in db.execute("SELECT seq, id, node FROM messages WHERE body IS NOT NULL"):
                if base_node(node) not in keep:
                    outside.setdefault(node, []).append((seq, msg_id))
            rows = [row for found in outside.values() for row in found]
            if rows and not dry_run:
                stamp = int(time.time() if now is None else now)
                db.executemany("INSERT OR IGNORE INTO purged (id, time) VALUES (?, ?)", [(i, stamp) for _, i in rows])
                db.executemany("DELETE FROM messages WHERE seq = ?", [(seq,) for seq, _ in rows])
            left = db.execute("SELECT COUNT(*) FROM messages WHERE body IS NOT NULL").fetchone()[0]
            db.execute("ROLLBACK" if dry_run else "COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
    finally:
        db.close()
    removed = {node: len(found) for node, found in outside.items()}
    return removed, left - (sum(removed.values()) if dry_run else 0)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m meshchat_server.cleanup",
                                     description="Remove messages posted through nodes outside the zone "
                                                 "([cleanup] keep_nodes).")
    parser.add_argument("-c", "--config", default="/etc/meshchat-server.ini", help="config file")
    parser.add_argument("--dry-run", action="store_true", help="only show what would be removed")
    args = parser.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except (OSError, ConfigError) as e:
        print("meshchat cleanup: %s" % e, file=sys.stderr)
        return 2
    if not cfg.keep_nodes:
        print("meshchat cleanup: set [cleanup] keep_nodes in %s to the nodes whose posts to keep" % args.config,
              file=sys.stderr)
        return 2
    if not os.path.exists(cfg.db_path):
        print("meshchat cleanup: no database at %s" % cfg.db_path, file=sys.stderr)
        return 2
    keep = cfg.keep_nodes + [cfg.node]
    try:
        removed, left = remove_outside(cfg.db_path, keep, args.dry_run)
    except sqlite3.Error as e:
        print("meshchat cleanup: %s" % e, file=sys.stderr)
        return 1
    total = sum(removed.values())
    kept = ", ".join(sorted({base_node(node) for node in keep}))
    if not total:
        print("meshchat cleanup: nothing to remove; all %d messages are from %s" % (left, kept))
        return 0
    detail = ", ".join("%s %d" % (node, count) for node, count in sorted(removed.items(), key=lambda kv: (-kv[1], kv[0])))
    if args.dry_run:
        print("meshchat cleanup: would remove %d message(s) (%s) and keep %d from %s" % (total, detail, left, kept))
    else:
        print("meshchat cleanup: removed %d message(s) (%s); %d kept from %s. A peer that still has them stays "
              "out of sync until it drops them (a stock node does when rebooted)." % (total, detail, left, kept))
    return 0


if __name__ == "__main__":
    sys.exit(main())
