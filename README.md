# MeshChat server (modified version of MeshChat)

A MeshChat-compatible server in Python for any Linux host on an AREDN mesh (a Raspberry Pi, an Armbian box, a Debian desktop). It syncs with stock MeshChat 2.18 nodes over the unchanged MeshChat protocol, keeps the zone's full message history in SQLite, and serves a new web UI at `/meshchat/`. The code is in [`server/`](server/). The upstream Lua package (`src/`) is unchanged.

## Features added over upstream MeshChat

- Runs on any Linux host; finds peers from the AREDN node's own service list (`sysinfo`), not the MeshChat package
- Full history in SQLite, not just the newest 500 messages, with full-text search (text, call sign, node, dates, `from:CALL`)
- New UI: light and dark themes, live updates (with polling fallback), unread counts, mobile layout, WCAG AA contrast, keyboard shortcuts
- @mentions with call sign suggestions and a Mentions view
- Replies (a quote line stock MeshChat shows as text), emoji picker and `:shortcodes:`, emoji reactions (on this server only)
- Images: shrunk in the browser, stripped of location data, stored on this server and shared as a link
- Pinned and muted channels, message permalinks, ✓✓ once every peer has your message, a net check-in button, an admin banner
- Channel archive and purge on this server only, for admins (by address, optional password)
- Sync status page, `/api/health` for monitors, net log export (CSV or text, UTC)
- Every peer field is escaped (the stock UI allows stored XSS); the stock UI is off by default
- Nightly SQLite backups
- File sharing as in stock MeshChat, on its own Files page (off until `[files] sharing = yes`)

## Requirements

- Linux with Python 3.9 or later (standard library only; tested with 3.12 and 3.13)
- SQLite 3.34 or later for substring search (older versions fall back to word or plain search)
- An AREDN node on the same mesh to advertise the service

## Install

```sh
sudo apt install python3 python3-venv git
sudo git clone https://github.com/chopsuei3/meshchat.git /opt/meshchat
sudo cp /opt/meshchat/server/meshchat-server.ini /etc/meshchat-server.ini
sudo vim /etc/meshchat-server.ini
cd /opt/meshchat/server && python3 -B -m unittest discover -s tests -t .
sudo cp /opt/meshchat/server/systemd/meshchat-server.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now meshchat-server
journalctl -u meshchat-server -f
```

At minimum, set `zone`, `node` and `discovery_host`. The unit runs as a dynamic user and keeps its data in `/var/lib/meshchat-server`.

To run the service from a venv instead of the system Python:

```sh
sudo python3 -m venv /opt/meshchat-venv
sudo mkdir -p /etc/systemd/system/meshchat-server.service.d
printf '[Service]\nExecStart=\nExecStart=/opt/meshchat-venv/bin/python3 -m meshchat_server --config /etc/meshchat-server.ini\n' | sudo tee /etc/systemd/system/meshchat-server.service.d/venv.conf
sudo systemctl daemon-reload && sudo systemctl restart meshchat-server
```

To update: `cd /opt/meshchat && sudo git pull && sudo systemctl restart meshchat-server`

To set an admin password, run `cd /opt/meshchat/server && python3 -m meshchat_server --hash-password` and paste the printed line into `[admin]`.

## Configuration

`/etc/meshchat-server.ini`; the [sample](server/meshchat-server.ini) has comments for every key.

| Key | Default | Meaning |
|---|---|---|
| `[meshchat] zone` | required | MeshChat zone, exactly as the node's service name |
| `[meshchat] node` | required | This host's mesh name, stamped on its posts |
| `[meshchat] platform` | `pi` | Platform stamped on lines written here |
| `[meshchat] app_version` | `2.18-pyserver` | Version reported to peers and shown in the UI |
| `[meshchat] default_channel` | empty | Channel the UI opens first |
| `[meshchat] log_level` | `INFO` | Logging level |
| `[http] bind` | `0.0.0.0` | Listen address |
| `[http] port` | `8090` | Listen port (not 8080: peers treat 8080 as a node) |
| `[http] app_dir` | `server/ui` | This server's UI files |
| `[http] ui_dir` | `src/data/www/meshchat` | Stock UI files (and the alert sound) |
| `[http] classic_ui` | `no` | Also serve the stock UI at `/meshchat/classic/` |
| `[http] public_url` | `http://<node>.local.mesh:<port>` | How other stations reach this server (image links) |
| `[images] uploads` | `yes` | Who may post images: `yes`, `admins` or `no` |
| `[images] max_kb` | `600` | Largest image accepted |
| `[images] max_total_mb` | `500` | Space all images may take |
| `[images] dir` | `images/` next to the database | Where posted images are kept |
| `[files] sharing` | `no` | Let anyone upload, download and delete shared files |
| `[files] max_mb` | `10` | Largest file, 1 to 50 |
| `[files] max_total_mb` | `2000` | Space all shared files may take |
| `[ui] max_message_length` | `1000` | Longest post from this UI |
| `[ui] send_burst` | `5` | Posts per client address back to back |
| `[ui] send_per_minute` | `20` | Sustained posts per minute per client address |
| `[ui] nets_channel` | `Net` | Channel with the Check in button; empty turns it off |
| `[channels] auto_archive_days` | `30` | Archive channels quiet this long; `0` never |
| `[channels] purge_min_age_days` | `7` | Purge only messages older than this |
| `[cleanup] keep_nodes` | empty | Nodes whose posts the cleanup tool keeps (this server's are always kept) |
| `[admin] admin_cidrs` | `127.0.0.0/8, ::1/128` | Client addresses allowed to archive, purge and edit the banner |
| `[admin] admin_password_hash` | empty | Also require this password (`--hash-password`) |
| `[storage] db_path` | `/var/lib/meshchat-server/meshchat.db` | SQLite database |
| `[backup] dir` | `backups/` next to the database | Where nightly backups go |
| `[backup] keep` | `7` | Backups kept; `0` turns them off |
| `[backup] time` | `03:30` | Local time of the nightly backup |
| `[sync] discovery_host` | empty | AREDN node whose service list names the peers, `host:port` |
| `[sync] discovery_interval` | `60` | Seconds between service list refreshes |
| `[sync] extra_nodes` | empty | Peers to sync with as well, `host:port, ...` |
| `[sync] domain_suffix` | `.local.mesh` | Added to bare peer host names |
| `[sync] window_size` | `500` | Messages in the sync window (stock nodes use 500) |
| `[sync] poll_interval` | `10` | Seconds between sync rounds |
| `[sync] non_meshchat_poll_interval` | `600` | Retry delay for a peer that isn't MeshChat |
| `[sync] connect_timeout` | `5` | Seconds to connect to a peer |
| `[sync] speed_time` | `10` | Seconds a transfer may stay below `speed_limit` |
| `[sync] speed_limit` | `1000` | Bytes per second below which a transfer is dropped |
| `[sync] version_newline` | `yes` | End `messages_version` with a newline, as Lua does |

## Advertising on an AREDN node

On the node that serves this host's LAN, add a Local Services entry:

| Field | Value |
|---|---|
| Name | the zone name, exactly (for example `Marin Meshchat`) |
| Protocol | `http` |
| Host | this server's host name |
| Port | `8090` |
| Path | `meshchat` |

Every MeshChat node in the zone finds the server from that entry, and so does this server's own discovery (`discovery_host` pointing at a node, for example `kn6skp-hap.local.mesh:8080`).

## Compatibility

- Syncs with stock MeshChat 2.18 peers. The wire protocol and the CGI actions are unchanged, and a regression test checks their output byte for byte.
- Peers keep their newest 500 messages; this server keeps everything it has received.
- Mentions are plain `@CALLSIGN` text and replies a first line `↪ CALL: quoted start…`, so stock MeshChat users see them as text.
- A posted image travels as a link to this server; stock MeshChat shows the link.
- Reactions, archive, purge, the banner and pinned channels exist only on this server; nothing about them is sent to peers.

## Backup and restore

The server copies its database every night at `[backup] time` with SQLite's online backup API, to `/var/lib/meshchat-server/backups/meshchat-YYYYMMDD-HHMMSS.db` (UTC), and keeps the newest 7.

To restore one:

```sh
sudo ls /var/lib/meshchat-server/backups
sudo systemctl stop meshchat-server
sudo cp -p /var/lib/meshchat-server/backups/meshchat-20261129-113000.db /var/lib/meshchat-server/meshchat.db
sudo rm -f /var/lib/meshchat-server/meshchat.db-wal /var/lib/meshchat-server/meshchat.db-shm
sudo systemctl start meshchat-server
```

Messages newer than the backup come back from peers on the next sync, as far as their 500-message windows reach.

Posted images are copied to `backups/images/` at the same time. To restore them:

```sh
sudo cp -rp /var/lib/meshchat-server/backups/images/. /var/lib/meshchat-server/images/
```

The backups sit on the same disk as the database, so copy them to another machine now and then, for example from that machine (needs sudo for rsync on the server):

```sh
rsync -a --rsync-path="sudo rsync" atvrelay:/var/lib/meshchat-server/backups/ ~/meshchat-backups/
```

## Removing messages from outside the zone

While its Local Services are being changed, a stock MeshChat node can briefly fall back to the AREDN-wide "MeshChat" zone and pull that zone's messages, which this server then copies. The cleanup tool removes every post not made through a node in `[cleanup] keep_nodes` (or this server), and those messages can't sync back in afterwards.

Check what it would remove, then remove it:

```sh
cd /opt/meshchat/server && sudo python3 -B -m meshchat_server.cleanup -c /etc/meshchat-server.ini --dry-run
cd /opt/meshchat/server && sudo python3 -B -m meshchat_server.cleanup -c /etc/meshchat-server.ini
```

Run it daily at 04:30 (after the backup), and see what it did:

```sh
echo '30 4 * * * root cd /opt/meshchat/server && python3 -B -m meshchat_server.cleanup -c /etc/meshchat-server.ini 2>&1 | logger -t meshchat-cleanup' | sudo tee /etc/cron.d/meshchat-cleanup
journalctl -t meshchat-cleanup
```

A stock peer that still holds removed messages stays out of sync until it drops them; rebooting it clears its copy.

## License and attribution

GPLv3 with the AREDN Additional Terms; the full notice is in [`server/meshchat_server/__init__.py`](server/meshchat_server/__init__.py).

This is a modified version of [MeshChat](https://github.com/kn6plv/meshchat) by Tim Wilkinson (KN6PLV), based on the Perl [MeshChat](https://github.com/tpaskett/meshchat) by Trevor Paskett (K7FPV). It is not the original MeshChat and is not maintained by its authors. Part of AREDN -- Used for creating Amateur Radio Emergency Data Networks.
