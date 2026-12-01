# MeshChat-compatible server for Linux hosts -- images posted in chat.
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

"""Images posted in chat. They are stored only on this server and travel in
messages as links (http://<this server>/meshchat/i/<name>.jpg), which stock
MeshChat shows as links and this server's UI shows as pictures. Nothing
bigger than a link crosses the sync protocol.

Only JPEG is accepted (the UI converts and shrinks pictures first), and
everything but the picture itself is dropped, EXIF location included.
"""

import hashlib
import os
import re

NAME = re.compile(r"[0-9a-f]{16}\Z")
PATH = "/meshchat/i/"
MAX_SIDE = 4096


class ImageError(Exception):
    pass


def clean_jpeg(data):
    """The JPEG without its metadata segments (APP1-APP15: EXIF, XMP,
    location...; comments), or ImageError if it isn't a whole JPEG."""
    if not data.startswith(b"\xff\xd8\xff"):
        raise ImageError("only JPEG images can be posted")
    out = [b"\xff\xd8"]
    pos, size = 2, None
    while True:
        if pos + 4 > len(data) or data[pos] != 0xFF:
            raise ImageError("the image is damaged")
        marker = data[pos + 1]
        if marker == 0xFF:  # fill byte
            pos += 1
            continue
        if marker == 0xDA:  # start of scan: the picture data runs to the end
            if not data.rstrip(b"\x00").endswith(b"\xff\xd9"):
                raise ImageError("the image is cut off")
            out.append(data[pos:])
            break
        length = int.from_bytes(data[pos + 2:pos + 4], "big")
        end = pos + 2 + length
        if length < 2 or end > len(data):
            raise ImageError("the image is damaged")
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF) and length >= 7:
            size = (int.from_bytes(data[pos + 7:pos + 9], "big"), int.from_bytes(data[pos + 5:pos + 7], "big"))
        if not (0xE1 <= marker <= 0xEF or marker == 0xFE):
            out.append(data[pos:end])
        pos = end
    if size is None or not (0 < size[0] <= MAX_SIDE and 0 < size[1] <= MAX_SIDE):
        raise ImageError("images can be at most %d pixels on a side" % MAX_SIDE)
    return b"".join(out), size


def name_for(data):
    return hashlib.sha256(data).hexdigest()[:16]


def save(directory, data):
    """Write the image as <name>.jpg (atomically); returns the name."""
    os.makedirs(directory, exist_ok=True)
    name = name_for(data)
    final = os.path.join(directory, name + ".jpg")
    if not os.path.exists(final):
        partial = final + ".partial"
        with open(partial, "wb") as f:
            f.write(data)
        os.replace(partial, final)
    return name


def remove(directory, name):
    try:
        os.remove(os.path.join(directory, name + ".jpg"))
    except FileNotFoundError:
        pass
