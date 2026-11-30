# MeshChat-compatible server for Linux hosts -- admin access for this server's UI.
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

"""Who may archive, purge and edit the banner.

A request is from an admin when its source address is in admin_cidrs and,
if admin_password_hash is set, it carries a session cookie from a sign-in
made from that same address. The mesh is plain HTTP (no encryption on
amateur radio), so the password and the cookie cross the air readable: the
address check is the real guard, the password a second one.
"""

import base64
import hashlib
import hmac
import ipaddress
import os
import secrets
import time

from .config import PASSWORD_HASH

COOKIE = "meshchat_admin"
SESSION_SECONDS = 12 * 3600
ITERATIONS = 600000


def hash_password(password, iterations=ITERATIONS, salt=None):
    """The admin_password_hash line for a password (PBKDF2-SHA256)."""
    salt = salt if salt is not None else os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return "pbkdf2_sha256$%d$%s$%s" % (iterations, base64.b64encode(salt).decode(), base64.b64encode(digest).decode())


def verify_password(password, stored):
    m = PASSWORD_HASH.match(stored or "")
    if not m:
        return False
    iterations, salt, digest = int(m.group(1)), base64.b64decode(m.group(2)), base64.b64decode(m.group(3))
    candidate = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(candidate, digest)


def address(req):
    """The request's source address (IPv4-mapped IPv6 as IPv4), or None."""
    try:
        ip = ipaddress.ip_address(req.peer[0].split("%")[0])
    except (TypeError, ValueError, IndexError):
        return None
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip


def cookie(req, name):
    for part in req.header("cookie").split(";"):
        key, _, value = part.strip().partition("=")
        if key == name:
            return value
    return None


class Admin:
    def __init__(self, cfg, clock=time.time):
        self.cfg = cfg
        self.clock = clock
        self.sessions = {}  # token -> (expires, address)

    @property
    def password_required(self):
        return bool(self.cfg.admin_password_hash)

    def address_allowed(self, req):
        ip = address(req)
        return ip is not None and any(ip in net for net in self.cfg.admin_cidrs if net.version == ip.version)

    def signed_in(self, req):
        token = cookie(req, COOKIE)
        session = self.sessions.get(token) if token else None
        if session is None:
            return False
        expires, where = session
        if expires < self.clock() or where != address(req):
            self.sessions.pop(token, None)
            return False
        return True

    def is_admin(self, req):
        return self.address_allowed(req) and (not self.password_required or self.signed_in(req))

    def describe(self, req):
        """What the UI may show: nothing unless the address is allowed."""
        allowed = self.address_allowed(req)
        return {"allowed": allowed, "password": allowed and self.password_required,
                "active": allowed and self.is_admin(req)}

    def start_session(self, req):
        now = self.clock()
        for token, (expires, _) in list(self.sessions.items()):
            if expires < now:
                del self.sessions[token]
        token = secrets.token_urlsafe(32)
        self.sessions[token] = (now + SESSION_SECONDS, address(req))
        return ("Set-Cookie", "%s=%s; Path=/api/; Max-Age=%d; HttpOnly; SameSite=Strict"
                % (COOKIE, token, SESSION_SECONDS))

    def end_session(self, req):
        token = cookie(req, COOKIE)
        if token:
            self.sessions.pop(token, None)
        return ("Set-Cookie", "%s=; Path=/api/; Max-Age=0; HttpOnly; SameSite=Strict" % COOKIE)
