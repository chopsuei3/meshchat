# MeshChat-compatible server for Linux hosts -- configuration.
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

import configparser
import os
import re
from dataclasses import dataclass, field
from typing import List, Tuple

_PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_UI_DIR = os.path.normpath(os.path.join(_PACKAGE_DIR, "..", "..", "src", "data", "www", "meshchat"))
DEFAULT_APP_DIR = os.path.normpath(os.path.join(_PACKAGE_DIR, "..", "ui"))

_NO_SPACE = re.compile(r"\S+\Z")


class ConfigError(Exception):
    pass


@dataclass
class Config:
    zone: str
    node: str
    platform: str = "pi"
    app_version: str = "2.18-pyserver"
    default_channel: str = ""

    bind: str = "0.0.0.0"
    port: int = 8090
    ui_dir: str = DEFAULT_UI_DIR  # the stock (classic) UI, also the source of alert.mp3
    app_dir: str = DEFAULT_APP_DIR  # this server's UI, served at /meshchat/
    classic_ui: bool = False  # serve the stock UI at /meshchat/classic/ (stored-XSS prone)

    max_message_length: int = 1000  # characters, for posts through /api/send
    send_burst: int = 5  # posts a client may make back to back
    send_per_minute: int = 20  # sustained posts per minute per client address

    db_path: str = "/var/lib/meshchat-server/meshchat.db"

    discovery_host: str = ""  # AREDN node answering sysinfo.json, host[:port]
    discovery_interval: int = 60
    extra_nodes: List[Tuple[str, str]] = field(default_factory=list)
    domain_suffix: str = ".local.mesh"
    window_size: int = 500
    poll_interval: float = 10
    non_meshchat_poll_interval: int = 600
    connect_timeout: float = 5
    speed_time: float = 10
    speed_limit: int = 1000
    version_newline: bool = True

    log_level: str = "INFO"


def load_config(path):
    parser = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=None)
    with open(path, encoding="utf-8") as f:
        parser.read_file(f)

    def get(section, key, default=None):
        if parser.has_option(section, key):
            return parser.get(section, key).strip()
        return default

    def need(section, key):
        value = get(section, key)
        if not value:
            raise ConfigError("[%s] %s is required" % (section, key))
        return value

    def number(section, key, default, kind=int):
        raw = get(section, key)
        if raw in (None, ""):
            return default
        try:
            return kind(raw)
        except ValueError:
            raise ConfigError("[%s] %s must be a number, got %r" % (section, key, raw))

    cfg = Config(zone=need("meshchat", "zone"), node=need("meshchat", "node"))
    cfg.platform = get("meshchat", "platform", cfg.platform) or cfg.platform
    cfg.app_version = get("meshchat", "app_version", cfg.app_version) or cfg.app_version
    cfg.default_channel = get("meshchat", "default_channel", cfg.default_channel)
    cfg.log_level = (get("meshchat", "log_level", cfg.log_level) or cfg.log_level).upper()

    cfg.bind = get("http", "bind", cfg.bind) or cfg.bind
    cfg.port = number("http", "port", cfg.port)
    ui_dir = get("http", "ui_dir")
    if ui_dir:
        cfg.ui_dir = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(path)), ui_dir))
    app_dir = get("http", "app_dir")
    if app_dir:
        cfg.app_dir = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(path)), app_dir))
    classic = get("http", "classic_ui")
    if classic:
        cfg.classic_ui = classic.lower() in ("1", "yes", "true", "on")

    cfg.max_message_length = number("ui", "max_message_length", cfg.max_message_length)
    cfg.send_burst = number("ui", "send_burst", cfg.send_burst)
    cfg.send_per_minute = number("ui", "send_per_minute", cfg.send_per_minute)

    cfg.db_path = get("storage", "db_path", cfg.db_path) or cfg.db_path

    if get("sync", "api_host") is not None:
        raise ConfigError("[sync] api_host is no longer used: discovery reads the node's own "
                          "sysinfo.json now. Replace it with discovery_host = <node name> (port 80)")
    cfg.discovery_host = get("sync", "discovery_host", cfg.discovery_host)
    cfg.discovery_interval = number("sync", "discovery_interval", cfg.discovery_interval)
    cfg.extra_nodes = _parse_nodes(get("sync", "extra_nodes", ""))
    cfg.domain_suffix = get("sync", "domain_suffix", cfg.domain_suffix)
    cfg.window_size = number("sync", "window_size", cfg.window_size)
    cfg.poll_interval = number("sync", "poll_interval", cfg.poll_interval, float)
    cfg.non_meshchat_poll_interval = number("sync", "non_meshchat_poll_interval", cfg.non_meshchat_poll_interval)
    cfg.connect_timeout = number("sync", "connect_timeout", cfg.connect_timeout, float)
    cfg.speed_time = number("sync", "speed_time", cfg.speed_time, float)
    cfg.speed_limit = number("sync", "speed_limit", cfg.speed_limit)
    newline = get("sync", "version_newline")
    if newline:
        cfg.version_newline = newline.lower() in ("1", "yes", "true", "on")

    # Fields that end up inside tab-separated lines must not contain whitespace,
    # or the Lua patterns on peers stop matching them.
    for name in ("node", "platform"):
        if not _NO_SPACE.match(getattr(cfg, name)):
            raise ConfigError("[meshchat] %s must not contain whitespace" % name)
    if not 0 < cfg.port < 65536:
        raise ConfigError("[http] port out of range")
    if cfg.window_size < 1:
        raise ConfigError("[sync] window_size must be at least 1")
    if cfg.max_message_length < 1:
        raise ConfigError("[ui] max_message_length must be at least 1")
    if cfg.send_burst < 1 or cfg.send_per_minute < 1:
        raise ConfigError("[ui] send_burst and send_per_minute must be at least 1")
    if cfg.discovery_host:
        discovery_address(cfg.discovery_host)
    return cfg


def discovery_address(value):
    """(host, port) of discovery_host; the node's web server is on port 80."""
    if ":" in value:
        return _split_host_port(value)
    if not value or not _NO_SPACE.match(value):
        raise ConfigError("[sync] discovery_host must be host or host:port, got %r" % value)
    return value, "80"


def _parse_nodes(raw):
    nodes = []
    for item in re.split(r"[,\s]+", raw or ""):
        if item:
            nodes.append(_split_host_port(item))
    return nodes


def _split_host_port(item):
    host, sep, port = item.rpartition(":")
    if not sep or not host or not port.isdigit():
        raise ConfigError("expected host:port, got %r" % item)
    return host, port
