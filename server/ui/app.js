// MeshChat UI (meshchat-server; modified version of MeshChat, GPLv3 + AREDN terms).
//
// Everything a peer sent is untrusted. It reaches the page only as text
// (util.h) or, for message bodies, as the `html` the server built by escaping
// the text and then adding links. Nothing else is ever assigned to innerHTML.

import { h, $, store, randomId, clock, timeOfDay, exact, isoDate, dayKey, dayLabel, relative, ago } from "./util.js";
import { api, ApiError, Live } from "./net.js";

const CALL_SIGN = /^[A-Za-z0-9/_.-]{1,32}$/;
const CHANNEL = /^[^\s\x00-\x1f\x7f]{1,32}$/;
const NEW_CHANNEL = "\u0000new";
const GROUP_GAP = 300; // seconds between posts that still share a header

const S = {
  cfg: null,
  me: null, // { call, id }
  view: null, // null: Everything, else a channel name ("" is never a view)
  messages: new Map(), // seq -> message shown in the list
  order: [],
  more: false,
  before: null,
  loadingOlder: false,
  search: null, // { q } while showing results
  channels: new Map(), // name -> { name, count, unread, last_seq }
  noneUnread: 0,
  read: null, // { default: seq, channels: { name: seq } }
  dividerMarks: null,
  users: [],
  status: null,
  latestSeq: 0,
  sendChannel: "",
  settings: { clock: store.get("clock", "local"), sound: store.get("sound", true), notify: store.get("notify", "mentions") },
};
let live = null;
let renderQueued = null;
let mentionPattern = null;

// -- start-up ------------------------------------------------------------------

async function init() {
  wire();
  clock.utc = S.settings.clock === "utc";
  for (;;) {
    try {
      S.cfg = await api.get("/api/config");
      break;
    } catch (e) {
      $("#signin").hidden = false;
      $("#signin-where").textContent = e.message + " Retrying…";
      await new Promise((resolve) => setTimeout(resolve, 5000));
    }
  }
  clock.sync(S.cfg.server_time);
  $("#zone-name").textContent = S.cfg.zone;
  $("#node-name").textContent = S.cfg.node;
  $("#version").textContent = `MeshChat ${S.cfg.version}`;
  $("#about").textContent = `MeshChat ${S.cfg.version} · meshchat-server ${S.cfg.server_version} · ${S.cfg.zone}`;
  $("#signin-where").textContent = `Zone ${S.cfg.zone} on ${S.cfg.node}`;
  if ("serviceWorker" in navigator && window.isSecureContext) {
    navigator.serviceWorker.register("/meshchat/sw.js", { scope: "/meshchat/" }).catch(() => {});
  }
  const call = store.get("call", null);
  let id = store.get("id", null);
  if (!id) {
    id = randomId(5, "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789");
    store.set("id", id);
  }
  if (call && CALL_SIGN.test(call)) start({ call, id });
  else showSignIn();
}

function showSignIn() {
  $("#app").hidden = true;
  $("#signin").hidden = false;
  $("#signin-call").focus();
}

async function start(me) {
  S.me = me;
  // The call sign as a word of its own. AREDN node names usually start with
  // the owner's call sign (kn6skp-hap, kn6skp-relay.local.mesh), so a call
  // sign joined to - . / : or followed by ".name" is a host name, not a mention.
  const escaped = me.call.replace(/[.*+?^${}()|[\]\\/]/g, "\\$&");
  mentionPattern = new RegExp("(^|[^A-Za-z0-9./:-])" + escaped + "(?![A-Za-z0-9-]|\\.[A-Za-z0-9])", "i");
  $("#signin").hidden = true;
  $("#app").hidden = false;
  $("#me-call").textContent = me.call;
  S.read = store.get("read", null);
  const saved = store.get("view", undefined);
  S.view = saved !== undefined ? saved : (S.cfg.default_channel || null);
  S.sendChannel = S.view != null ? S.view : store.get("sendChannel", S.cfg.default_channel || "");
  loadDraft();
  await Promise.all([loadView(), loadUsers()]);
  await refreshChannels();
  live = new Live({
    params: () => ({ call_sign: S.me.call, id: S.me.id }),
    onEvent,
    onReset: resync,
    onMode: showMode,
  });
  live.start(S.latestSeq);
  setInterval(tickClock, 1000);
  setInterval(refreshTimes, 30000);
  setInterval(refreshChannels, 60000);
  route();
}

async function resync() {
  await loadView();
  await refreshChannels();
  live.restart(S.latestSeq);
}

// -- messages ------------------------------------------------------------------

function compare(a, b) {
  return a.epoch - b.epoch || a.seq - b.seq;
}

function addMessages(list) {
  for (const m of list) S.messages.set(m.seq, m);
  S.order = Array.from(S.messages.values()).sort(compare);
  for (const m of list) S.latestSeq = Math.max(S.latestSeq, m.seq);
}

function viewParams() {
  return S.view == null ? {} : { channel: S.view };
}

async function loadView() {
  S.search = null;
  $("#search-bar").hidden = true;
  $("#search").value = "";
  S.messages.clear();
  S.order = [];
  setTitle();
  try {
    const data = await api.get("/api/messages", { limit: 100, ...viewParams() });
    clock.sync(data.server_time);
    S.latestSeq = Math.max(S.latestSeq, data.latest_seq);
    if (!S.read) {
      S.read = { default: data.latest_seq, channels: {} }; // first visit: nothing is unread
      store.set("read", S.read);
    }
    addMessages(data.messages);
    S.more = data.more;
    S.before = data.before;
  } catch (e) {
    S.more = false;
    showError(e.message);
  }
  S.dividerMarks = { ...S.read, channels: { ...S.read.channels } };
  render("divider");
}

async function loadOlder() {
  if (!S.more || S.loadingOlder) return;
  S.loadingOlder = true;
  render("keep");
  try {
    const params = { limit: 100, before: S.before, ...viewParams() };
    const data = S.search
      ? await api.get("/api/search", { ...params, q: S.search.q, tz: tzOffset() })
      : await api.get("/api/messages", params);
    addMessages(data.messages);
    S.more = data.more;
    S.before = data.before;
  } catch (e) {
    showError(e.message);
  } finally {
    S.loadingOlder = false;
    render("older");
  }
}

function readMark(channel, marks = S.read) {
  const value = marks.channels[channel];
  return value === undefined ? marks.default : value;
}

function isMine(m) {
  return m.call_sign.toUpperCase() === S.me.call;
}

function isUnread(m, marks) {
  return !isMine(m) && m.seq > readMark(m.channel, marks);
}

function isMention(m) {
  return !isMine(m) && mentionPattern.test(m.text);
}

function onLiveMessage(m) {
  if (S.messages.has(m.seq) && !S.search) return;
  S.latestSeq = Math.max(S.latestSeq, m.seq);
  const channel = S.channels.get(m.channel) || { name: m.channel, count: 0, unread: 0, last_seq: 0 };
  channel.count += 1;
  channel.last_seq = m.seq;
  if (m.channel) S.channels.set(m.channel, channel);
  const inView = !S.search && (S.view == null || S.view === m.channel);
  const box = $("#messages");
  const atBottom = nearBottom(box);
  if (inView && !(S.more && S.order.length && compare(m, S.order[0]) < 0)) addMessages([m]);
  const seen = inView && atBottom && document.visibilityState === "visible";
  const mine = isMine(m);
  if (!mine && !seen) {
    if (m.channel) channel.unread = (channel.unread || 0) + 1;
    else S.noneUnread += 1;
  }
  render(inView && (atBottom || mine) ? "bottom" : "keep");
  if (seen) markRead();
  if (!mine) {
    alertFor(m);
    if (inView && !atBottom) showJump();
    if (inView && document.visibilityState === "visible") {
      $("#announce").textContent = `${m.call_sign}: ${m.text.slice(0, 160)}`;
    }
  }
}

function markRead() {
  if (!S.read || S.search) return;
  if (S.view == null) {
    for (const name of S.channels.keys()) S.read.channels[name] = S.latestSeq;
    S.read.channels[""] = S.latestSeq;
    S.read.default = S.latestSeq;
    for (const channel of S.channels.values()) channel.unread = 0;
    S.noneUnread = 0;
  } else {
    S.read.channels[S.view] = S.latestSeq;
    const channel = S.channels.get(S.view);
    if (channel) channel.unread = 0;
  }
  store.set("read", S.read);
  renderChannels();
  setTitle();
}

async function refreshChannels() {
  if (!S.read) return;
  try {
    const data = await api.post("/api/channels", { read: S.read });
    S.channels = new Map(data.channels.map((c) => [c.name, c]));
    S.noneUnread = data.none_unread || 0;
    S.latestSeq = Math.max(S.latestSeq, data.latest_seq);
    renderChannels();
    renderSendChannels();
    setTitle();
  } catch { /* the next refresh will try again */ }
}

// -- events from the server --------------------------------------------------------

function onEvent(name, data) {
  if (name === "message") onLiveMessage(data);
  else if (name === "users") {
    clock.sync(data.server_time);
    S.users = data.users || [];
    renderUsers();
  } else if (name === "status") {
    S.status = data;
    renderSyncPill();
    if (!$("#status").hidden) loadStatus();
  } else if (name === "hello") {
    clock.sync(data.server_time);
    if (data.status) {
      S.status = data.status;
      renderSyncPill();
    }
  } else if (name === "ping") clock.sync(data.server_time);
}

function showMode(mode) {
  const labels = { live: "Live", polling: "Polling", offline: "Offline", connecting: "Connecting" };
  $("#conn").className = "conn " + mode;
  $("#conn-text").textContent = labels[mode] || mode;
  $("#conn").title = mode === "polling" ? "Live updates unavailable; checking every 15 s" : labels[mode];
}

function tickClock() {
  if (live && live.lastHeard) $("#updated").textContent = "Updated " + ago((Date.now() - live.lastHeard) / 1000);
}

// -- alerts -------------------------------------------------------------------------

const sound = new Audio("/meshchat/alert.mp3");
let lastSound = 0;

function notificationsAvailable() {
  return "Notification" in window && window.isSecureContext;
}

function alertFor(m) {
  const mention = isMention(m);
  if (S.settings.sound && Date.now() - lastSound > 2000) {
    lastSound = Date.now();
    sound.currentTime = 0;
    sound.play().catch(() => {});
  }
  const wanted = S.settings.notify === "all" || (S.settings.notify === "mentions" && mention);
  if (wanted && notificationsAvailable() && Notification.permission === "granted"
      && (document.visibilityState !== "visible" || !document.hasFocus())) {
    const where = m.channel ? ` in #${m.channel}` : "";
    const note = new Notification(`${m.call_sign}${where}${mention ? " mentioned you" : ""}`,
                                  { body: m.text.slice(0, 200), tag: "meshchat-" + m.seq, icon: "/meshchat/icon-192.png" });
    note.onclick = () => {
      window.focus();
      switchView(m.channel || null);
    };
  }
}

// -- rendering ------------------------------------------------------------------------

function nearBottom(box) {
  return box.scrollHeight - box.scrollTop - box.clientHeight < 80;
}

function render(scroll) {
  if (renderQueued) {
    if (scroll === "bottom" || scroll === "older" || scroll === "divider") renderQueued = scroll;
    return;
  }
  renderQueued = scroll;
  requestAnimationFrame(() => {
    const how = renderQueued;
    renderQueued = null;
    renderList(how);
    renderChannels();
    setTitle();
  });
}

function renderList(scroll) {
  const box = $("#messages");
  const wasBottom = nearBottom(box);
  const oldHeight = box.scrollHeight;
  const oldTop = box.scrollTop;
  const frag = document.createDocumentFragment();
  const where = S.view == null ? "" : ` in #${S.view}`;
  if (S.more) {
    frag.append(h("div", { class: "history-edge" }, S.loadingOlder ? "Loading older messages…" : "Scroll up for older messages"));
  } else if (S.order.length) {
    frag.append(h("div", { class: "history-edge" }, S.search ? "No older results" : `Start of history${where}`));
  } else {
    frag.append(h("p", { class: "empty" }, S.search ? "No messages match." : `No messages${where} yet.`));
  }
  let prev = null;
  let group = null;
  let dividerPlaced = Boolean(S.search) || !S.dividerMarks;
  for (const m of S.order) {
    let fresh = !prev;
    if (!prev || dayKey(prev.epoch) !== dayKey(m.epoch)) {
      frag.append(h("div", { class: "day", role: "separator" }, dayLabel(m.epoch)));
      fresh = true;
    }
    if (!dividerPlaced && isUnread(m, S.dividerMarks)) {
      frag.append(h("div", { class: "unread-divider", id: "unread-divider", role: "separator" }, "New messages"));
      dividerPlaced = true;
      fresh = true;
    }
    if (fresh || prev.call_sign !== m.call_sign || prev.node !== m.node || m.epoch - prev.epoch > GROUP_GAP
        || (S.view == null && prev.channel !== m.channel)) {
      group = groupElement(m);
      frag.append(group);
    }
    group.append(lineElement(m, group.childElementCount > 1));
    prev = m;
  }
  box.replaceChildren(frag);
  if (scroll === "older") box.scrollTop = box.scrollHeight - oldHeight + oldTop;
  else if (scroll === "divider") {
    const divider = $("#unread-divider");
    if (divider) divider.scrollIntoView({ block: "center" });
    else box.scrollTop = box.scrollHeight;
  } else if (scroll === "bottom" || (scroll !== "top" && wasBottom)) box.scrollTop = box.scrollHeight;
  else box.scrollTop = oldTop;
  if (nearBottom(box)) {
    $("#jump").hidden = true;
    // Everything fits or we are at the end: no scroll event will come, so
    // the newest messages count as seen now.
    if (S.me && document.visibilityState === "visible") markRead();
  }
}

function timeElement(epoch, className, text) {
  return h("time", { class: className, datetime: isoDate(epoch), title: exact(epoch), "data-epoch": epoch }, text);
}

function groupElement(m) {
  const head = h("div", { class: "group-head" },
    h("span", { class: "call" }, m.call_sign),
    m.node_url ? h("a", { class: "node", href: m.node_url, target: "_blank", rel: "noopener noreferrer" }, m.node)
               : h("span", { class: "node" }, m.node),
    S.view == null && m.channel ? h("span", { class: "chan-tag" }, "#" + m.channel) : null,
    timeElement(m.epoch, "time rel", relative(m.epoch)));
  return h("section", { class: "group" + (isMine(m) ? " mine" : "") }, head);
}

function lineElement(m, later) {
  const line = h("div", { class: "line" + (isMention(m) ? " mention" : ""), "data-seq": m.seq });
  line.innerHTML = m.html; // escaped and linked by the server (render.py)
  if (later) line.append(timeElement(m.epoch, "line-time", timeOfDay(m.epoch)));
  return line;
}

function refreshTimes() {
  for (const el of document.querySelectorAll("time.rel")) el.textContent = relative(Number(el.dataset.epoch));
  for (const el of document.querySelectorAll("time[data-epoch]")) el.title = exact(Number(el.dataset.epoch));
  renderUsers();
}

function channelButton(name, label, unread, count, current) {
  return h("li", {},
    h("button", { type: "button", "aria-current": current ? "true" : "false", onclick: () => switchView(name) },
      h("span", { class: "hash", "aria-hidden": "true" }, name == null ? "∗" : "#"),
      h("span", { class: "ch-name" }, label),
      unread ? h("span", { class: "unread", "aria-label": `${unread} unread` }, unread > 99 ? "99+" : String(unread)) : null,
      !unread && count != null ? h("span", { class: "ch-count", "aria-label": `${count} messages` }, String(count)) : null));
}

function totalUnread() {
  let total = S.noneUnread;
  for (const c of S.channels.values()) total += c.unread || 0;
  return total;
}

function renderChannels() {
  const list = $("#channel-list");
  const items = [channelButton(null, "Everything", totalUnread(), null, S.view == null)];
  for (const c of Array.from(S.channels.values()).sort((a, b) => a.name.localeCompare(b.name))) {
    items.push(channelButton(c.name, c.name, c.unread, c.count, S.view === c.name));
  }
  list.replaceChildren(...items);
}

function setTitle() {
  const unread = totalUnread();
  const name = S.view == null ? "Everything" : "#" + S.view;
  $("#view-title").textContent = name;
  document.title = (unread ? `(${unread}) ` : "") + `MeshChat · ${S.cfg ? S.cfg.zone : ""}`;
}

function renderSendChannels() {
  const select = $("#send-channel");
  const names = Array.from(S.channels.keys()).sort((a, b) => a.localeCompare(b));
  if (S.sendChannel && !names.includes(S.sendChannel)) names.push(S.sendChannel);
  select.replaceChildren(
    h("option", { value: "" }, "No channel (Everything)"),
    ...names.map((n) => h("option", { value: n }, "#" + n)),
    h("option", { value: NEW_CHANNEL }, "New channel…"));
  select.value = S.sendChannel;
}

function renderUsers() {
  const now = clock.now();
  const active = S.users.filter((u) => now - u.epoch <= (S.cfg ? S.cfg.active_seconds : 240));
  $("#users-count").textContent = String(active.length);
  $("#users-badge").textContent = active.length ? String(active.length) : "";
  $("#user-list").replaceChildren(...active.map((u) => {
    const idle = now - u.epoch > (S.cfg ? S.cfg.idle_seconds : 120);
    return h("li", { class: idle ? "idle" : "" },
      h("div", { class: "u-top" },
        h("span", { class: "u-call" }, u.call_sign),
        timeElement(u.epoch, "u-age", idle ? "idle" : relative(u.epoch))),
      u.node_url ? h("a", { class: "node", href: u.node_url, target: "_blank", rel: "noopener noreferrer" }, u.node)
                 : h("span", { class: "node" }, u.node));
  }));
}

function renderSyncPill() {
  const pill = $("#sync-pill");
  const s = S.status;
  if (!s) return;
  let text, kind;
  if (!s.peers) {
    text = "No peers";
    kind = "";
  } else {
    text = `In sync ${s.in_sync}/${s.peers}`;
    kind = s.in_sync === s.peers ? "ok" : (s.in_sync ? "warn" : "bad");
  }
  if (s.discovery_ok === false) {
    text += " · discovery down";
    kind = kind === "ok" ? "warn" : kind || "warn";
  }
  pill.textContent = text;
  pill.className = "pill " + kind;
  pill.setAttribute("aria-label", `${text}. Open sync status`);
}

function showJump() {
  $("#jump").hidden = false;
}

function showError(message) {
  $("#compose-error").textContent = message;
}

// -- views ------------------------------------------------------------------------------

function switchView(name) {
  closeDrawers();
  if (location.hash === "#status") history.replaceState(null, "", location.pathname);
  route();
  S.view = name;
  store.set("view", name);
  S.sendChannel = name == null ? S.sendChannel : name;
  renderSendChannels();
  loadDraft();
  loadView();
}

function tzOffset() {
  return clock.utc ? 0 : -new Date().getTimezoneOffset();
}

async function runSearch(q) {
  q = q.trim();
  if (!q) {
    if (S.search) loadView();
    return;
  }
  S.search = { q };
  try {
    const data = await api.get("/api/search", { q, tz: tzOffset(), limit: 100, ...viewParams() });
    if (!S.search || S.search.q !== q) return;
    S.messages.clear();
    addMessages(data.messages);
    S.more = data.more;
    S.before = data.before;
    const count = data.messages.length + (data.more ? "+" : "");
    $("#search-summary").textContent = `${count} result${data.messages.length === 1 && !data.more ? "" : "s"} for “${q}”`
      + (S.view == null ? "" : ` in #${S.view}`);
    $("#search-bar").hidden = false;
    render("bottom");
  } catch (e) {
    $("#search-summary").textContent = e.message;
    $("#search-bar").hidden = false;
  }
}

async function loadUsers() {
  try {
    const data = await api.get("/api/users");
    clock.sync(data.server_time);
    S.users = data.users;
    renderUsers();
  } catch { /* the stream sends users too */ }
}

function route() {
  const status = location.hash === "#status";
  $("#status").hidden = !status;
  $("#main").hidden = status;
  if (status) {
    closeDrawers();
    loadStatus();
  }
}

// -- status page --------------------------------------------------------------------------

let statusTimer = null;

async function loadStatus() {
  clearTimeout(statusTimer);
  if ($("#status").hidden) return;
  try {
    const s = await api.get("/api/status");
    clock.sync(s.server_time);
    renderStatus(s);
  } catch (e) {
    $("#status-cards").replaceChildren(h("p", { class: "error" }, e.message));
  }
  statusTimer = setTimeout(loadStatus, 10000);
}

function card(label, big, sub, kind) {
  return h("div", { class: "card " + (kind || "") }, h("div", { class: "label" }, label), h("div", { class: "big" }, big),
    sub ? h("div", { class: "sub" }, sub) : null);
}

function renderStatus(s) {
  const d = s.discovery || {};
  const syncKind = !s.peers ? "" : s.in_sync === s.peers ? "ok" : s.in_sync ? "warn" : "bad";
  const discovery = !d.configured ? card("Discovery (sysinfo.json)", "Off", "No discovery_host configured")
    : card("Discovery (sysinfo.json)", d.ok ? "Reachable" : d.ok === false ? "Unreachable" : "Waiting",
           (d.ok === false && d.error ? d.error + " · " : "") + `${d.host}:${d.port}${d.path || ""}`
           + (d.last_ok ? ` · last answer ${relative(d.last_ok)}` : ""), d.ok ? "ok" : d.ok === false ? "bad" : "");
  $("#status-cards").replaceChildren(
    card("Peers", s.peers ? `In sync with ${s.in_sync} of ${s.peers}` : "No peers", "Same messages_version as this server", syncKind),
    discovery,
    card("Messages", s.messages_stored.toLocaleString(), `${s.window_size} in the sync window · version ${s.version} · search: ${s.search}`),
    card("This server", s.node, `${s.zone} · ${s.platform} · MeshChat ${s.app_version} · up since ${dayLabel(s.started)} ${timeOfDay(s.started)} · ${s.stream_clients} live`));

  const peers = s.peer_list || [];
  $("#peer-table").replaceChildren(
    h("thead", {}, h("tr", {}, ...["Peer", "Platform", "Version", "Last sync", "State"].map((t) => h("th", { scope: "col" }, t)))),
    h("tbody", {}, peers.length ? peers.map((p) => h("tr", {},
      h("td", {}, h("a", { href: `http://${p.host}:${p.port}/meshchat`, target: "_blank", rel: "noopener noreferrer" }, `${p.node}:${p.port}`)),
      h("td", {}, p.platform),
      h("td", {}, p.version_match == null ? "—" : h("span", { class: "tag " + (p.version_match ? "ok" : "warn") }, p.version_match ? "match" : "differs")),
      h("td", {}, p.last_sync ? timeElement(p.last_sync, "", relative(p.last_sync)) : "never"),
      h("td", {}, p.error ? h("span", { class: "tag bad", title: p.error }, "error") : h("span", { class: "tag ok" }, "ok"),
        p.error ? " " + p.error : "")))
      : h("tr", {}, h("td", { colspan: "5" }, "No peers in this zone."))));

  $("#sync-count").textContent = `(${s.sync_count})`;
  $("#sync-table").replaceChildren(
    h("thead", {}, h("tr", {}, h("th", { scope: "col" }, "Node"), h("th", { scope: "col" }, "Last good sync"))),
    h("tbody", {}, s.sync_status.length ? s.sync_status.map((r) => h("tr", {}, h("td", {}, r.node),
      h("td", {}, timeElement(r.epoch, "", `${dayLabel(r.epoch)} ${timeOfDay(r.epoch)}`))))
      : h("tr", {}, h("td", { colspan: "2" }, "Not synced with anyone yet."))));

  $("#event-log").replaceChildren(...(s.events.length ? s.events : [{ epoch: s.server_time, level: "info", text: "Nothing has happened yet." }])
    .map((e) => h("li", { class: e.level }, timeElement(e.epoch, "", timeOfDay(e.epoch)), h("span", {}, e.text))));
}

// -- composer ---------------------------------------------------------------------------------

function draftKey() {
  return S.sendChannel === NEW_CHANNEL ? "" : S.sendChannel;
}

function loadDraft() {
  const drafts = store.get("drafts", {});
  $("#message").value = drafts[draftKey()] || "";
  updateComposer();
}

function saveDraft() {
  const drafts = store.get("drafts", {});
  const text = $("#message").value;
  if (text) drafts[draftKey()] = text;
  else delete drafts[draftKey()];
  store.set("drafts", drafts);
}

function updateComposer() {
  const area = $("#message");
  area.style.height = "auto";
  area.style.height = Math.min(area.scrollHeight + 2, window.innerHeight * 0.4) + "px";
  const length = Array.from(area.value).length;
  const max = S.cfg ? S.cfg.max_message_length : 1000;
  const count = $("#count");
  count.textContent = `${length}/${max}`;
  count.classList.toggle("over", length > max);
  $("#send").disabled = !area.value.trim() || length > max;
}

let pendingId = null;

async function send(event) {
  event.preventDefault();
  const area = $("#message");
  const text = area.value;
  if (!text.trim()) return;
  let channel = S.sendChannel;
  if (channel === NEW_CHANNEL) {
    channel = $("#new-channel").value.trim();
    if (!CHANNEL.test(channel)) {
      showError("A channel name is 1 to 32 characters with no spaces.");
      $("#new-channel").focus();
      return;
    }
  }
  showError("");
  $("#send").disabled = true;
  pendingId = pendingId || randomId(8, "0123456789abcdef");
  try {
    const data = await api.post("/api/send", { message: text, channel, call_sign: S.me.call, client_id: S.me.id, id: pendingId });
    pendingId = null;
    area.value = "";
    saveDraft();
    if (S.sendChannel === NEW_CHANNEL) {
      $("#new-channel").value = "";
      $("#new-channel").hidden = true;
      S.sendChannel = channel;
      store.set("sendChannel", channel);
    }
    if (S.view != null && S.view !== channel) switchView(channel || null);
    else onLiveMessage(data.message);
    renderSendChannels();
  } catch (e) {
    if (e instanceof ApiError && e.status && e.status !== 409) pendingId = null;
    showError(e.message);
  } finally {
    updateComposer();
    area.focus();
  }
}

// -- settings ------------------------------------------------------------------------------------

function openSettings() {
  const dialog = $("#settings");
  for (const input of dialog.querySelectorAll("input[name=theme]")) input.checked = input.value === window.mcThemePref();
  for (const input of dialog.querySelectorAll("input[name=clock]")) input.checked = input.value === S.settings.clock;
  for (const input of dialog.querySelectorAll("input[name=notify]")) input.checked = input.value === S.settings.notify;
  $("#sound").checked = S.settings.sound;
  const available = notificationsAvailable();
  for (const input of dialog.querySelectorAll("input[name=notify]")) input.disabled = !available && input.value !== "off";
  $("#notify-help").textContent = available
    ? (Notification.permission === "denied" ? "Notifications are blocked for this site in your browser settings."
                                            : "Browser notifications when this tab is in the background.")
    : "Browser notifications need HTTPS or localhost. This page is plain HTTP, as the mesh requires, so they are not available here. The sound and the unread count in the tab title still work.";
  const select = $("#export-channel");
  select.replaceChildren(h("option", { value: "*" }, "All channels"), h("option", { value: "" }, "No channel"),
    ...Array.from(S.channels.keys()).sort().map((n) => h("option", { value: n }, "#" + n)));
  select.value = S.view == null ? "*" : S.view;
  const today = new Date().toISOString().slice(0, 10);
  if (!$("#export-from").value) $("#export-from").value = today;
  if (!$("#export-to").value) $("#export-to").value = today;
  updateExportLink();
  dialog.showModal();
}

function updateExportLink() {
  const params = new URLSearchParams({ format: $("#export-format").value });
  const channel = $("#export-channel").value;
  if (channel !== "*") params.set("channel", channel);
  if ($("#export-from").value) params.set("from", $("#export-from").value);
  if ($("#export-to").value) params.set("to", $("#export-to").value);
  $("#export-link").href = "/api/export?" + params;
}

async function setNotify(value) {
  if (value !== "off" && notificationsAvailable() && Notification.permission === "default") {
    const answer = await Notification.requestPermission();
    if (answer !== "granted") value = "off";
  }
  S.settings.notify = value;
  store.set("notify", value);
  for (const input of document.querySelectorAll("input[name=notify]")) input.checked = input.value === value;
}

function signOut() {
  store.remove("call");
  if (live) live.stop();
  $("#settings").close();
  location.hash = "";
  location.reload();
}

// -- drawers and wiring --------------------------------------------------------------------------

function closeDrawers() {
  $("#nav").classList.remove("open");
  $("#users").classList.remove("open");
  $("#scrim").hidden = true;
  $("#open-nav").setAttribute("aria-expanded", "false");
  $("#open-users").setAttribute("aria-expanded", "false");
}

function toggleDrawer(id, button) {
  const panel = $(id);
  const open = !panel.classList.contains("open");
  closeDrawers();
  if (open) {
    panel.classList.add("open");
    $("#scrim").hidden = false;
    $(button).setAttribute("aria-expanded", "true");
    const target = panel.querySelector("button, a");
    if (target) target.focus();
  }
}

function wire() {
  $("#signin-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const call = $("#signin-call").value.trim().toUpperCase();
    if (!CALL_SIGN.test(call)) {
      $("#signin-error").textContent = "Use 1 to 32 letters, digits or / _ . - (no spaces).";
      return;
    }
    store.set("call", call);
    start({ call, id: store.get("id") });
  });
  $("#composer").addEventListener("submit", send);
  const area = $("#message");
  area.addEventListener("input", () => {
    updateComposer();
    saveDraft();
  });
  area.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      $("#composer").requestSubmit();
    }
  });
  $("#send-channel").addEventListener("change", (event) => {
    S.sendChannel = event.target.value;
    const isNew = S.sendChannel === NEW_CHANNEL;
    $("#new-channel").hidden = !isNew;
    if (isNew) $("#new-channel").focus();
    else store.set("sendChannel", S.sendChannel);
    loadDraft();
  });
  let searchTimer = null;
  $("#search-form").addEventListener("submit", (event) => {
    event.preventDefault();
    clearTimeout(searchTimer);
    runSearch($("#search").value);
  });
  $("#search").addEventListener("input", () => {
    clearTimeout(searchTimer);
    const value = $("#search").value.trim();
    if (!value || value.length >= 3) searchTimer = setTimeout(() => runSearch(value), 700);
  });
  $("#search-clear").addEventListener("click", () => loadView());
  const box = $("#messages");
  box.addEventListener("scroll", () => {
    if (box.scrollTop < 200) loadOlder();
    if (nearBottom(box)) {
      $("#jump").hidden = true;
      if (document.visibilityState === "visible") markRead();
    }
  }, { passive: true });
  $("#jump").addEventListener("click", () => {
    box.scrollTop = box.scrollHeight;
    $("#jump").hidden = true;
    markRead();
  });
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && S.me && nearBottom(box)) markRead();
  });
  $("#open-nav").addEventListener("click", () => toggleDrawer("#nav", "#open-nav"));
  $("#open-users").addEventListener("click", () => toggleDrawer("#users", "#open-users"));
  $("#scrim").addEventListener("click", closeDrawers);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") closeDrawers();
  });
  $("#open-settings").addEventListener("click", openSettings);
  $("#status-close").addEventListener("click", (event) => {
    event.preventDefault();
    history.pushState(null, "", location.pathname);
    route();
  });
  window.addEventListener("hashchange", route);
  const dialog = $("#settings");
  dialog.addEventListener("change", (event) => {
    const t = event.target;
    if (t.name === "theme") window.mcSetTheme(t.value);
    else if (t.name === "clock") {
      S.settings.clock = t.value;
      store.set("clock", t.value);
      clock.utc = t.value === "utc";
      render("keep");
      renderUsers();
    } else if (t.name === "notify") setNotify(t.value);
    else if (t.id === "sound") {
      S.settings.sound = t.checked;
      store.set("sound", t.checked);
    } else if (t.id && t.id.startsWith("export-")) updateExportLink();
  });
  $("#sign-out").addEventListener("click", signOut);
}

init();
