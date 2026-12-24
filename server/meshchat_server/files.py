# MeshChat-compatible server for Linux hosts -- shared files.
#
# Local addition to chopsuei3/meshchat (a MODIFIED VERSION OF MESHCHAT by
# KN6PLV and K7FPV), 2026-12-23. GPLv3 with the AREDN Additional Terms; the
# full notice is in __init__.py.

"""File sharing as in stock MeshChat: a file is stored on the server it was
uploaded to, every server lists its peers' files, and downloads go straight to
the server holding the file. As in stock MeshChat, anyone who can open the page
can upload and delete."""

import os
import re
import shutil
from urllib.parse import quote

CHUNK = 65536
MIN_FREE = 1024 * 1024 * 1024  # always leave this much of the disk free
_BAD = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]')
_NODE = re.compile(r"([A-Za-z0-9._-]{1,120}):(\d{1,5})\Z")
_TIME = re.compile(r"(\d{1,12})\D*\Z")


class FileError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def clean_name(name):
    name = _BAD.sub("_", (name or "").replace("\\", "/").rsplit("/", 1)[-1]).strip().lstrip(".")
    root, ext = os.path.splitext(name)
    ext = ext.encode()[:20].decode("utf-8", "ignore")
    name = root.encode()[:120].decode("utf-8", "ignore").strip() + ext
    if not name or name.endswith(".partial"):
        raise FileError(400, "that file name can't be used")
    return name


def listing(directory):
    out = []
    try:
        entries = list(os.scandir(directory))
    except FileNotFoundError:
        return out
    for entry in entries:
        if entry.name.endswith(".partial") or not entry.is_file(follow_symlinks=False):
            continue
        st = entry.stat(follow_symlinks=False)
        out.append({"file": entry.name, "size": st.st_size, "epoch": int(st.st_mtime)})
    out.sort(key=lambda f: f["epoch"], reverse=True)
    return out


def stats(directory, limit):
    used = sum(f["size"] for f in listing(directory))
    parent = directory if os.path.isdir(directory) else os.path.dirname(directory)
    disk = shutil.disk_usage(parent)
    room = max(0, min(limit - used, disk.free - MIN_FREE))
    return {"total": disk.total, "used": disk.used, "files": used, "files_free": room, "allowed": limit}


def save(directory, name, data, limit):
    """Store the file; an existing name gets " (2)" and so on, never overwritten."""
    name = clean_name(name)
    os.makedirs(directory, exist_ok=True)
    if len(data) > stats(directory, limit)["files_free"]:
        raise FileError(507, "this server has no room for that file")
    root, ext = os.path.splitext(name)
    final, n = name, 1
    while os.path.lexists(os.path.join(directory, final)):
        n += 1
        final = "%s (%d)%s" % (root, n, ext)
    path = os.path.join(directory, final)
    with open(path + ".partial", "wb") as f:
        f.write(data)
    os.replace(path + ".partial", path)
    return final


def find(directory, name):
    """Path of a listed file, or None. Only exact names from listing() match."""
    if name and any(f["file"] == name for f in listing(directory)):
        return os.path.join(directory, name)
    return None


async def chunks(path):
    with open(path, "rb") as f:  # opened on first read, so never for a HEAD
        while True:
            data = f.read(CHUNK)
            if not data:
                return
            yield data


def disposition(name):
    ascii_name = re.sub(r'[^ -~]|["\\]', "_", name)
    return "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (ascii_name, quote(name, safe=""))


def raw_lines(directory, node, port, platform):
    """local_files_raw: name, node:port, size, time, platform, tab separated.
    (Stock MeshChat 2.18 forgets the last tab when sending but needs it when
    reading, so it is sent here.)"""
    return "".join("%s\t%s:%d\t%d\t%d\t%s\n" % (f["file"], node, port, f["size"], f["epoch"], platform)
                   for f in listing(directory)).encode("utf-8")


def parse_raw(body, max_files=500):
    """A peer's list, with or without that last tab; anything malformed is skipped."""
    out = []
    for line in body.decode("utf-8", "replace").split("\n")[:max_files]:
        parts = line.rstrip("\r").split("\t")
        if len(parts) not in (4, 5):
            continue
        node, when = _NODE.match(parts[1]), _TIME.match(parts[3])
        if not parts[0] or len(parts[0]) > 255 or not node or not when or not parts[2].isdigit():
            continue
        out.append({"file": parts[0], "node": parts[1], "size": int(parts[2]), "epoch": int(when.group(1)),
                    "platform": "node" if node.group(2) == "8080" else "pi"})
    return out


def url(node, name, suffix):
    host, _, port = node.partition(":")
    if "." not in host:
        host += suffix or ""
    return "http://%s:%s/cgi-bin/meshchat?action=file_download&file=%s" % (host, port, quote(name, safe=""))
