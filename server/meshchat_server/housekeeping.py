# MeshChat-compatible server for Linux hosts -- nightly backups and auto-archive.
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

"""Jobs the server runs on its own: the nightly SQLite backup (with a copy of
the posted images beside it) and archiving channels that have been quiet
for auto_archive_days."""

import asyncio
import datetime
import logging
import os
import re
import sqlite3
import time

from .config import image_dir

log = logging.getLogger("meshchat.housekeeping")

BACKUP_NAME = re.compile(r"meshchat-\d{8}-\d{6}\.db\Z")
_LAST_BACKUP = "last_backup"  # meta row: epoch of the last good backup
TICK = 60
ARCHIVE_EVERY = 3600


class BackupError(Exception):
    pass


def backup(db_path, directory, keep, now=None):
    """A consistent copy of the live database, made with SQLite's online
    backup API while the server keeps writing, as directory/meshchat-
    YYYYMMDD-HHMMSS.db (UTC). Keeps the newest ``keep``. Returns its path."""
    os.makedirs(directory, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(time.time() if now is None else now))
    final = os.path.join(directory, "meshchat-%s.db" % stamp)
    partial = final + ".partial"
    if os.path.exists(partial):
        os.remove(partial)
    source = sqlite3.connect(db_path)
    try:
        target = sqlite3.connect(partial)
        try:
            source.backup(target)
            # A single self-contained file: restoring it is a plain copy.
            target.execute("PRAGMA journal_mode=DELETE")
            check = target.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            target.close()
    finally:
        source.close()
    if check != "ok":
        os.remove(partial)
        raise BackupError("the copy failed its integrity check: %s" % check)
    os.replace(partial, final)
    prune(directory, keep)
    return final


def mirror_images(source, target):
    """Keep target/ a copy of the posted images: add new ones, drop removed
    ones. Images never change (their names are hashes), so names suffice."""
    if not os.path.isdir(source):
        return 0
    os.makedirs(target, exist_ok=True)
    wanted = {n for n in os.listdir(source) if n.endswith(".jpg")}
    present = {n for n in os.listdir(target) if n.endswith(".jpg")}
    for name in sorted(wanted - present):
        partial = os.path.join(target, name + ".partial")
        with open(os.path.join(source, name), "rb") as src, open(partial, "wb") as dst:
            dst.write(src.read())
        os.replace(partial, os.path.join(target, name))
    for name in present - wanted:
        os.remove(os.path.join(target, name))
    return len(wanted - present)


def prune(directory, keep):
    names = sorted(name for name in os.listdir(directory) if BACKUP_NAME.match(name))
    for name in names[:-keep] if keep > 0 else []:
        os.remove(os.path.join(directory, name))


def backup_dir(cfg):
    return cfg.backup_dir or os.path.join(os.path.dirname(os.path.abspath(cfg.db_path)), "backups")


def scheduled(now, hour, minute):
    """Epoch of today's backup time, local time."""
    today = datetime.datetime.fromtimestamp(now)
    return today.replace(hour=hour, minute=minute, second=0, microsecond=0).timestamp()


class Housekeeper:
    def __init__(self, cfg, state, clock=time.time):
        self.cfg = cfg
        self.state = state
        self.store = state.store
        self.clock = clock
        self._next_archive = 0.0

    async def run(self):
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("housekeeping failed")
            await asyncio.sleep(TICK)

    async def tick(self):
        now = self.clock()
        if self.cfg.auto_archive_days and now >= self._next_archive:
            self._next_archive = now + ARCHIVE_EVERY
            self.auto_archive(now)
        if self.backup_due(now):
            await self.run_backup(now)

    def auto_archive(self, now):
        exempt = {"", self.cfg.nets_channel}
        names = self.store.auto_archive(int(now), self.cfg.auto_archive_days, exempt)
        for name in names:
            text = "#%s archived: no messages in %d days" % (name, self.cfg.auto_archive_days)
            log.info(text)
            self.state.log_event("info", text)
        if names:
            self.state.channels_changed()
        return names

    def backup_due(self, now):
        if not self.cfg.backup_keep:
            return False
        due = scheduled(now, *self.cfg.backup_time)
        last = float(self.store.get_meta(_LAST_BACKUP) or 0)
        return now >= due and last < due

    async def run_backup(self, now):
        directory = backup_dir(self.cfg)
        try:
            path = await asyncio.to_thread(backup, self.cfg.db_path, directory, self.cfg.backup_keep, now)
            await asyncio.to_thread(mirror_images, image_dir(self.cfg), os.path.join(directory, "images"))
        except (OSError, sqlite3.Error, BackupError) as e:
            text = "backup to %s failed: %s" % (directory, e)
            log.error(text)
            self.state.log_event("warning", text)
            self.store.set_meta(_LAST_BACKUP, str(int(now)))  # retry tomorrow, not every minute
            return None
        self.store.set_meta(_LAST_BACKUP, str(int(now)))
        log.info("backup written to %s", path)
        self.state.log_event("info", "backup written to %s" % path)
        return path
