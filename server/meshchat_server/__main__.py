# MeshChat-compatible server for Linux hosts -- entry point.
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

from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import os
import signal
import sys

from . import SERVER_VERSION
from .admin import hash_password
from .api import Api, State
from .config import ConfigError, load_config
from .housekeeping import Housekeeper
from .http import HttpServer
from .store import Store
from .sync import Syncer

log = logging.getLogger("meshchat")


class _JournalFormatter(logging.Formatter):
    """Prefix each line with its syslog priority so journald records it."""

    PRIORITIES = {logging.DEBUG: 7, logging.INFO: 6, logging.WARNING: 4, logging.ERROR: 3, logging.CRITICAL: 2}

    def format(self, record):
        return "<%d>%s" % (self.PRIORITIES.get(record.levelno, 6), super().format(record))


def setup_logging(level):
    handler = logging.StreamHandler(sys.stderr)
    if os.environ.get("JOURNAL_STREAM"):
        handler.setFormatter(_JournalFormatter("%(name)s: %(message)s"))
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(getattr(logging, level, logging.INFO))


async def serve(cfg):
    store = Store(cfg.db_path)
    state = State(cfg, store)
    api = Api(cfg, store, state)
    server = HttpServer(api.handle, cfg.bind, cfg.port, body_limits=api.body_limits())
    await server.start()
    window = state.window()
    log.info("meshchat-server %s, a modified version of MeshChat 2.18 (reports %s); zone %r node %s platform %s",
             SERVER_VERSION, cfg.app_version, cfg.zone, cfg.node, cfg.platform)
    log.info("listening on %s:%d; %d messages stored, window %d, version %s",
             cfg.bind, cfg.port, store.message_count(), len(window.lines), window.version)

    stop = asyncio.Event()
    loop = asyncio.get_event_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass  # Windows: Ctrl-C raises KeyboardInterrupt instead

    tasks = [asyncio.ensure_future(Syncer(cfg, state).run()), asyncio.ensure_future(Housekeeper(cfg, state).run())]
    try:
        await stop.wait()
    finally:
        log.info("shutting down")
        state.hub.close()  # ends every /api/stream so the HTTP server can close
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        await server.close()
        store.close()


def prompt_hash():
    """--hash-password: print an admin_password_hash line."""
    password = getpass.getpass("Admin password: ")
    if not password:
        print("meshchat_server: empty password", file=sys.stderr)
        return 2
    if getpass.getpass("Again: ") != password:
        print("meshchat_server: the passwords differ", file=sys.stderr)
        return 2
    print("admin_password_hash = %s" % hash_password(password))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="meshchat_server", description="MeshChat-compatible server (modified version of MeshChat)")
    parser.add_argument("-c", "--config", default="/etc/meshchat-server.ini", help="config file")
    parser.add_argument("--hash-password", action="store_true",
                        help="ask for an admin password and print its admin_password_hash line, then exit")
    args = parser.parse_args(argv)
    if args.hash_password:
        return prompt_hash()
    try:
        cfg = load_config(args.config)
    except (OSError, ConfigError) as e:
        print("meshchat_server: %s" % e, file=sys.stderr)
        return 2
    setup_logging(cfg.log_level)
    try:
        asyncio.run(serve(cfg))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
