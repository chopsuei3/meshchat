# MeshChat-compatible server for Linux hosts -- live events for the UI (SSE).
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

"""Fan-out of server-sent events to every open /api/stream.

Each subscriber has a bounded queue. One that falls too far behind gets a
"reset" event and its stream ends; the browser reconnects and catches up
from its Last-Event-ID, or reloads.
"""

import asyncio
import json

QUEUE_SIZE = 500
CLOSE = object()


def encode(event, data, event_id=None):
    """One SSE frame. JSON never contains a raw newline, so data is one line."""
    head = "id: %d\n" % event_id if event_id is not None else ""
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return ("%sevent: %s\ndata: %s\n\n" % (head, event, payload)).encode("utf-8")


RESET = (None, encode("reset", {}))


class EventHub:
    def __init__(self):
        self._queues = set()
        self.closed = False

    @property
    def subscribers(self):
        return len(self._queues)

    def subscribe(self):
        queue = asyncio.Queue(QUEUE_SIZE)
        if self.closed:
            queue.put_nowait(CLOSE)
        self._queues.add(queue)
        return queue

    def unsubscribe(self, queue):
        self._queues.discard(queue)

    def publish(self, event, data, event_id=None):
        """Queue an event (seq, frame) for every subscriber."""
        if not self._queues:
            return
        item = (event_id, encode(event, data, event_id))
        for queue in list(self._queues):
            try:
                queue.put_nowait(item)
            except asyncio.QueueFull:
                _replace_all(queue, RESET)

    def close(self):
        """End every stream (server shutdown)."""
        self.closed = True
        for queue in list(self._queues):
            _replace_all(queue, CLOSE)


def _replace_all(queue, item):
    while not queue.empty():
        queue.get_nowait()
    queue.put_nowait(item)
