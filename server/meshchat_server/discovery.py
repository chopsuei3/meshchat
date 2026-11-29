# MeshChat-compatible server for Linux hosts -- zone discovery from AREDN sysinfo.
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

"""Zone discovery from AREDN's own service list.

The node's own web server (firmware, not the MeshChat package) lists every
service advertised on the mesh, each as ``{name, ip, link, protocol}``:
AREDN 4.26 at ``/a/sysinfo?services=1`` (api_version 2.0, on the node's
port 8080), older firmware at ``/cgi-bin/sysinfo.json?services=1``. Names
carry the icon suffix ("Marin Meshchat [chat]"), link hosts are written as
advertised ("KN6SKP-RELAY"), and ``ip`` is the advertising node's address,
not the host's, so it is not used. Upstream node_list() and meshchat_nodes()
read the same services from /var/run/arednlink/services/*, one
``link|protocol|name`` line each, and match

    (line .. " "):match("http://(%S+):(%d+)/meshchat|tcp|" .. str_escape(zone) .. "%s")

so here the line is rebuilt from the three fields and matched the same way:

* protocol "tcp" and a link ending in ``http://<host>:<port>/meshchat``;
* a name that starts with the zone, case-sensitively, followed by
  whitespace or the end: "Zone" and "Zone [chat]" match, and so does
  "Zone Test" (Lua does the same); "ZoneTest" and "zone" do not;
* the host is returned as written in the link, the port as digits.
"""

import json
import re

# Tried in order until one gives a services list; that one goes first later.
SYSINFO_PATHS = ("/a/sysinfo?services=1", "/cgi-bin/sysinfo.json?services=1")

# Any service a meshchat_nodes query could return, whatever the zone.
_MESHCHAT_SERVICE = re.compile(rb"http://(\S+):(\d+)/meshchat\|tcp\|")


class SysinfoError(Exception):
    pass


def _line(service):
    link, proto, name = service
    return ("%s|%s|%s " % (link, proto, name)).encode("utf-8")


def parse_services(body):
    """MeshChat-looking services in a sysinfo answer, as (link, protocol, name).

    Raises SysinfoError unless the body is JSON with a "services" list, so a
    broken answer is never mistaken for an empty zone.
    """
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise SysinfoError("answer is not JSON (%s)" % e)
    services = data.get("services") if isinstance(data, dict) else None
    if not isinstance(services, list):
        keys = ", ".join(sorted(data)) if isinstance(data, dict) else type(data).__name__
        raise SysinfoError("answer has no services list (top level: %s)" % (keys or "empty"))
    found = []
    for entry in services:
        if not isinstance(entry, dict):
            continue
        service = tuple(entry.get(k) for k in ("link", "protocol", "name"))
        if all(isinstance(v, str) for v in service) and _MESHCHAT_SERVICE.search(_line(service)):
            found.append(service)
    return found


def zone_nodes(services, zone):
    """(host, port) of every service in ``zone`` (bytes), in list order."""
    pattern = re.compile(_MESHCHAT_SERVICE.pattern + re.escape(zone) + rb"\s")
    nodes = []
    for service in services:
        m = pattern.search(_line(service))
        if m:
            nodes.append((m.group(1).decode("utf-8", "replace"), m.group(2).decode("ascii")))
    return nodes
