// MeshChat UI (meshchat-server; modified version of MeshChat, GPLv3 + AREDN terms).
//
// Everything a peer sent is untrusted. It reaches the page only as text
// (util.h) or, for message bodies and the banner, as the `html` the server
// built by escaping the text and then marking up links and @mentions.
// Nothing else is ever assigned to innerHTML.

import { h, $, store, randomId, clock, timeOfDay, actualTime, exact, isoDate, dayKey, dayLabel, relative, ago,
         baseCall } from "./util.js";
import { api, ApiError, Live } from "./net.js";
import { initTips, hide as hideTip } from "./tips.js";
import { initPanes } from "./panes.js";
import { openMenu, closeMenu } from "./menu.js";

const CALL_SIGN = /^[A-Za-z0-9/_.-]{1,32}$/;
const CHANNEL = /^[^\s\x00-\x1f\x7f]{1,32}$/;
const NEW_CHANNEL = "\u0000new";
const MENTIONS = "\u0000mentions"; // the Mentions view; no channel name can hold a NUL
const GROUP_GAP = 300; // seconds between posts that still share a header
const PERMALINK = /^#msg-([0-9A-Fa-f]{1,32})$/;
const HEX = "0123456789abcdef";

const S = {
  cfg: null,
  me: null, // { call, id, base }
  view: null, // null: Everything; MENTIONS; else a channel name
  messages: new Map(), // seq -> message shown in the list
  order: [],
  more: false, // older messages exist
  before: null,
  loadingOlder: false,
  newerMore: false, // opened at a permalink: newer messages exist below
  after: null,
  loadingNewer: false,
  pendingLive: [],
  loadToken: 0,
  targetSeq: null,
  search: null, // { q } while showing results
  channels: new Map(), // name -> { name, count, unread, last_seq, archived }
  archivedKey: "",
  noneUnread: 0,
  mentionUnread: new Map(), // seq -> channel
  read: null, // { default: seq, channels: { name: seq }, mentions: seq }
  dividerMarks: null,
  users: [],
  callSigns: [], // everyone who has posted, newest first
  knownCalls: new Set(), // their base call signs
  status: null,
  latestSeq: 0,
  sendChannel: "",
  banner: null,
  admin: { allowed: false, password: false, active: false },
  favorites: store.get("favorites", []),
  showArchived: store.get("showArchived", false),
  navOrder: [],
  newCount: 0,
  settings: { clock: store.get("clock", "local"), sound: store.get("sound", true),
              timeDisplay: store.get("timeDisplay", "actual") },
};
let live = null;
let renderQueued = null;

// -- small helpers ---------------------------------------------------------------

const SVG = "http://www.w3.org/2000/svg";
function icon(d) {
  const svg = document.createElementNS(SVG, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS(SVG, "path");
  path.setAttribute("d", d);
  svg.append(path);
  return svg;
}
const ICON_LINK = "M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1";
const ICON_STAR = "m12 3 2.8 5.7 6.2.9-4.5 4.4 1 6.2L12 17.3 6.5 20.2l1-6.2L3 9.6l6.2-.9Z";

function isChannel(view) {
  return typeof view === "string" && view !== MENTIONS;
}

let toastTimer = null;
function toast(text) {
  const el = $("#toast");
  el.textContent = text;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 3500);
}

function announce(text) {
  $("#announce").textContent = text;
}

// -- start-up ------------------------------------------------------------------

async function init() {
  wire();
  initTips({ time: timeTip });
  initPanes();
  clock.utc = S.settings.clock === "utc";
  // No service worker: it needs HTTPS or localhost, and the mesh is plain HTTP.
  // Drop one an earlier version may have registered on localhost.
  if (navigator.serviceWorker && navigator.serviceWorker.getRegistrations) {
    navigator.serviceWorker.getRegistrations().then((list) => list.forEach((r) => r.unregister())).catch(() => {});
  }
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
  S.banner = S.cfg.banner;
  S.admin = S.cfg.admin || S.admin;
  $("#zone-name").textContent = S.cfg.zone;
  $("#node-name").textContent = S.cfg.node;
  $("#version").textContent = `MeshChat ${S.cfg.version}`;
  $("#about").textContent = `MeshChat ${S.cfg.version} · meshchat-server ${S.cfg.server_version} · ${S.cfg.zone}`;
  $("#signin-where").textContent = `Zone ${S.cfg.zone} on ${S.cfg.node}`;
  document.querySelector(".help-window").textContent = String(S.cfg.window_size);
  document.querySelector(".help-age").textContent = `${S.cfg.purge_min_age_days} days`;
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
  S.me = { ...me, base: baseCall(me.call) };
  $("#signin").hidden = true;
  $("#app").hidden = false;
  $("#me-call").textContent = me.call;
  S.read = store.get("read", null);
  if (S.read && typeof S.read.mentions !== "number") S.read.mentions = S.read.default;
  const saved = store.get("view", undefined);
  S.view = saved !== undefined ? saved : (S.cfg.default_channel || null);
  S.sendChannel = isChannel(S.view) ? S.view : store.get("sendChannel", S.cfg.default_channel || "");
  loadDraft();
  renderBanner();
  const link = PERMALINK.exec(location.hash);
  await Promise.all([link ? openPermalink(link[1]) : loadView(), loadUsers(), loadCallSigns()]);
  render("keep"); // mark up @mentions of call signs now known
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
  if (location.hash === "#status") route();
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
  for (const m of list) {
    S.latestSeq = Math.max(S.latestSeq, m.seq);
    noteCallSign(m.call_sign, m.epoch);
  }
}

function viewParams() {
  if (S.view === MENTIONS) return { mention: S.me.call };
  return S.view == null ? {} : { channel: S.view };
}

function inCurrentView(m) {
  if (S.view == null) return true;
  if (S.view === MENTIONS) return isMention(m);
  return S.view === m.channel;
}

function resetList() {
  S.search = null;
  S.newerMore = false;
  S.after = null;
  S.pendingLive = [];
  S.messages.clear();
  S.order = [];
  S.more = false;
  S.newCount = 0;
  $("#jump").hidden = true;
  $("#search-bar").hidden = true;
  $("#search").value = "";
}

async function loadView() {
  const token = ++S.loadToken;
  resetList();
  S.targetSeq = null;
  renderViewHead();
  try {
    const data = await api.get("/api/messages", { limit: 100, ...viewParams() });
    if (token !== S.loadToken) return;
    clock.sync(data.server_time);
    S.latestSeq = Math.max(S.latestSeq, data.latest_seq);
    if (!S.read) {
      // First visit: nothing is unread.
      S.read = { default: data.latest_seq, channels: {}, mentions: data.latest_seq };
      store.set("read", S.read);
    }
    addMessages(data.messages);
    S.more = data.more;
    S.before = data.before;
  } catch (e) {
    if (token !== S.loadToken) return;
    S.more = false;
    showError(e.message);
  }
  S.dividerMarks = { ...S.read, channels: { ...S.read.channels } };
  render("divider");
}

// A permalink's message with the history around it; newer messages load as
// you scroll down, until the list meets the live end again.
async function loadAround(m) {
  const token = ++S.loadToken;
  resetList();
  renderViewHead();
  try {
    const params = viewParams();
    const [older, newer] = await Promise.all([
      api.get("/api/messages", { limit: 50, before: `${m.epoch}:${m.seq + 1}`, ...params }),
      api.get("/api/messages", { limit: 50, after: `${m.epoch}:${m.seq}`, ...params }),
    ]);
    if (token !== S.loadToken) return;
    S.latestSeq = Math.max(S.latestSeq, older.latest_seq);
    if (!S.read) {
      S.read = { default: older.latest_seq, channels: {}, mentions: older.latest_seq };
      store.set("read", S.read);
    }
    addMessages(older.messages);
    addMessages(newer.messages);
    S.more = older.more;
    S.before = older.before;
    S.newerMore = newer.more;
    S.after = newer.after || `${m.epoch}:${m.seq}`;
  } catch (e) {
    showError(e.message);
  }
  S.dividerMarks = null;
  S.targetSeq = m.seq;
  render("target");
  if (S.newerMore) showJump();
}

async function loadOlder() {
  if (!S.more || S.loadingOlder) return;
  const token = S.loadToken;
  S.loadingOlder = true;
  render("keep");
  try {
    const params = { limit: 100, before: S.before, ...viewParams() };
    const data = S.search
      ? await api.get("/api/search", { ...params, q: S.search.q, tz: tzOffset() })
      : await api.get("/api/messages", params);
    if (token !== S.loadToken) return;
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

async function loadNewer() {
  if (!S.newerMore || S.loadingNewer) return;
  const token = S.loadToken;
  S.loadingNewer = true;
  try {
    const data = await api.get("/api/messages", { limit: 100, after: S.after, ...viewParams() });
    if (token !== S.loadToken) return;
    addMessages(data.messages);
    S.newerMore = data.more;
    if (data.after) S.after = data.after;
    if (!S.newerMore) {
      addMessages(S.pendingLive.filter(inCurrentView)); // arrived while we caught up
      S.pendingLive = [];
      $("#jump").hidden = true;
    }
  } catch (e) {
    showError(e.message);
  } finally {
    S.loadingNewer = false;
    render("keep");
  }
}

function readMark(channel, marks = S.read) {
  const value = marks.channels[channel];
  return value === undefined ? marks.default : value;
}

function isMine(m) {
  return m.call_sign.toUpperCase() === S.me.call;
}

// Mentions match on the call sign alone, as the server marks them up.
function isMention(m) {
  return (m.mentions || []).includes(S.me.base) && baseCall(m.call_sign) !== S.me.base;
}

function isUnread(m, marks) {
  if (isMine(m)) return false;
  return m.seq > (S.view === MENTIONS ? marks.mentions : readMark(m.channel, marks));
}

function onLiveMessage(m) {
  if (S.messages.has(m.seq) && !S.search) return;
  S.latestSeq = Math.max(S.latestSeq, m.seq);
  noteCallSign(m.call_sign, m.epoch);
  let channel = S.channels.get(m.channel);
  if (m.channel) {
    if (!channel) {
      channel = { name: m.channel, count: 0, unread: 0, last_seq: 0, archived: false };
      S.channels.set(m.channel, channel);
      renderSendChannels();
    }
    channel.count += 1;
    channel.last_seq = m.seq;
  }
  const inView = !S.search && inCurrentView(m);
  const box = $("#messages");
  const atBottom = nearBottom(box);
  const atLive = !S.newerMore;
  if (inView) {
    if (!atLive) S.pendingLive.push(m);
    else if (!(S.more && S.order.length && compare(m, S.order[0]) < 0)) addMessages([m]);
  }
  const visible = document.visibilityState === "visible";
  const seen = inView && atLive && atBottom && visible;
  const mine = isMine(m);
  if (!mine && !seen) {
    if (m.channel) channel.unread = (channel.unread || 0) + 1;
    else S.noneUnread += 1;
    if (isMention(m)) S.mentionUnread.set(m.seq, m.channel);
  }
  render(inView && atLive && (atBottom || mine) ? "bottom" : "keep");
  if (seen) markRead();
  if (!mine) {
    alertFor(m);
    if (inView && (!atBottom || !atLive)) {
      S.newCount += 1;
      showJump();
    }
    if (inView && visible) announce(`${m.call_sign}: ${m.text.slice(0, 160)}`);
  }
}

function markRead() {
  if (!S.read || S.search || S.newerMore) return;
  const latest = S.latestSeq;
  if (S.view == null) {
    for (const name of S.channels.keys()) S.read.channels[name] = latest;
    S.read.channels[""] = latest;
    S.read.default = latest;
    S.read.mentions = latest;
    for (const channel of S.channels.values()) channel.unread = 0;
    S.noneUnread = 0;
    S.mentionUnread.clear();
  } else if (S.view === MENTIONS) {
    S.read.mentions = latest;
    S.mentionUnread.clear();
  } else {
    S.read.channels[S.view] = latest;
    const channel = S.channels.get(S.view);
    if (channel) channel.unread = 0;
    for (const [seq, name] of S.mentionUnread) if (name === S.view) S.mentionUnread.delete(seq);
  }
  S.newCount = 0;
  store.set("read", S.read);
  renderChannels();
  setTitle();
}

async function refreshChannels() {
  if (!S.read) return;
  try {
    const data = await api.post("/api/channels", {
      read: S.read, mentions: { call: S.me.call, after: S.read.mentions },
    });
    S.channels = new Map(data.channels.map((c) => [c.name, c]));
    S.archivedKey = (data.archived || []).join("\n");
    S.noneUnread = data.none_unread || 0;
    S.mentionUnread = new Map((data.mentions_unread || []).map((u) => [u.seq, u.channel]));
    S.latestSeq = Math.max(S.latestSeq, data.latest_seq);
    renderChannels();
    renderSendChannels();
    renderViewHead();
  } catch { /* the next refresh will try again */ }
}

async function loadCallSigns() {
  try {
    const data = await api.get("/api/callsigns");
    S.callSigns = data.call_signs;
    S.knownCalls = new Set(S.callSigns.map((c) => baseCall(c.call_sign)));
  } catch { /* suggestions fall back to active users */ }
}

function noteCallSign(call, epoch) {
  const base = baseCall(call);
  if (!call || S.knownCalls.has(base)) return;
  S.knownCalls.add(base);
  S.callSigns.unshift({ call_sign: call, epoch });
}

// -- events from the server --------------------------------------------------------

function onEvent(name, data) {
  if (name === "message") onLiveMessage(data);
  else if (name === "users") {
    clock.sync(data.server_time);
    S.users = data.users || [];
    for (const u of S.users) S.knownCalls.add(baseCall(u.call_sign));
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
  else if (name === "banner") {
    if (!S.banner || S.banner.epoch !== data.epoch || S.banner.text !== data.text) {
      S.banner = data;
      renderBanner();
    }
  } else if (name === "channels") {
    if (data.purged != null || data.purged_all) {
      if (S.view == null || S.view === MENTIONS || data.purged_all || S.view === data.purged) loadView();
      refreshChannels();
    } else if ((data.archived || []).join("\n") !== S.archivedKey) refreshChannels();
  }
}

function showMode(mode) {
  const labels = { live: "Live", polling: "Polling", offline: "Offline", connecting: "Connecting" };
  const tips = { live: "Live: new messages appear at once.", polling: "Polling: live updates are unavailable, so the page checks every 15 s.",
                 offline: "Offline: the server can't be reached; retrying.", connecting: "Connecting to the server…" };
  $("#conn").className = "conn " + mode;
  $("#conn-text").textContent = labels[mode] || mode;
  $("#conn").dataset.tip = tips[mode] || "";
}

function tickClock() {
  if (live && live.lastHeard) $("#updated").textContent = "Updated " + ago((Date.now() - live.lastHeard) / 1000);
}

// -- alerts -------------------------------------------------------------------------

const sound = new Audio("/meshchat/alert.mp3");
let lastSound = 0;

function alertFor() {
  if (S.settings.sound && Date.now() - lastSound > 2000) {
    lastSound = Date.now();
    sound.currentTime = 0;
    sound.play().catch(() => {});
  }
}

// -- rendering ------------------------------------------------------------------------

function nearBottom(box) {
  return box.scrollHeight - box.scrollTop - box.clientHeight < 80;
}

const SCROLL_PRIORITY = ["bottom", "older", "divider", "target"];

function render(scroll) {
  if (renderQueued) {
    if (SCROLL_PRIORITY.includes(scroll)) renderQueued = scroll;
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

function emptyText() {
  if (S.search) return "No messages match.";
  if (S.view === MENTIONS) return `No one has mentioned @${S.me.call} yet.`;
  return `No messages${S.view == null ? "" : " in #" + S.view} yet.`;
}

function renderList(scroll) {
  const box = $("#messages");
  const wasBottom = nearBottom(box);
  const oldHeight = box.scrollHeight;
  const oldTop = box.scrollTop;
  const frag = document.createDocumentFragment();
  const where = isChannel(S.view) ? ` in #${S.view}` : "";
  if (S.more) {
    frag.append(h("div", { class: "history-edge" }, S.loadingOlder ? "Loading older messages…" : "Scroll up for older messages"));
  } else if (S.order.length) {
    frag.append(h("div", { class: "history-edge" }, S.search ? "No older results"
      : S.view === MENTIONS ? "No older mentions" : `Start of history${where}`));
  } else {
    frag.append(h("p", { class: "empty" }, emptyText()));
  }
  const crossChannel = S.view == null || S.view === MENTIONS;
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
        || (crossChannel && prev.channel !== m.channel)) {
      group = groupElement(m, crossChannel);
      frag.append(group);
    }
    group.append(lineElement(m, group.childElementCount > 1));
    prev = m;
  }
  if (S.newerMore) {
    frag.append(h("div", { class: "history-edge" }, S.loadingNewer ? "Loading newer messages…" : "Scroll down for newer messages"));
  }
  box.replaceChildren(frag);
  if (scroll === "older") box.scrollTop = box.scrollHeight - oldHeight + oldTop;
  else if (scroll === "divider") {
    const divider = $("#unread-divider");
    if (divider) divider.scrollIntoView({ block: "center" });
    else box.scrollTop = box.scrollHeight;
  } else if (scroll === "target") {
    const target = box.querySelector(".line.target");
    if (target) target.scrollIntoView({ block: "center" });
  } else if (scroll === "bottom" || (scroll !== "top" && wasBottom && !S.newerMore)) box.scrollTop = box.scrollHeight;
  else box.scrollTop = oldTop;
  if (nearBottom(box) && !S.newerMore) {
    $("#jump").hidden = true;
    // Everything fits or we are at the end: no scroll event will come, so
    // the newest messages count as seen now.
    if (S.me && document.visibilityState === "visible" && scroll !== "target") markRead();
  }
}

// display: "clock" for the time of day only (later lines of a group).
function timeText(epoch, display) {
  if (S.settings.timeDisplay === "relative") return relative(epoch);
  return display === "clock" ? timeOfDay(epoch) : actualTime(epoch);
}

// Hovering a time shows the other format, then the exact time.
function timeTip(el) {
  const epoch = Number(el.dataset.epoch);
  const other = S.settings.timeDisplay === "relative" ? actualTime(epoch) : relative(epoch);
  return `${other} · ${exact(epoch)}`;
}

// A time that follows the Time display setting (text omitted) or shows ``text``.
function timeElement(epoch, className, display, text) {
  return h("time", { class: className, datetime: isoDate(epoch), "data-epoch": epoch, "data-tip-fn": "time",
                     "data-auto": text == null ? display || "full" : null },
           text == null ? timeText(epoch, display) : text);
}

function nodeElement(node, url, tip) {
  return url ? h("a", { class: "node", href: url, target: "_blank", rel: "noopener noreferrer", "data-tip": tip }, node)
             : h("span", { class: "node" }, node);
}

function groupElement(m, crossChannel) {
  const head = h("div", { class: "group-head" },
    h("button", { type: "button", class: "call", "aria-haspopup": "menu", "aria-expanded": "false",
                  onclick: (event) => openCallMenu(event.currentTarget, m.call_sign) }, m.call_sign),
    nodeElement(m.node, m.node_url, "The node it was sent from; opens that node's page."),
    crossChannel && m.channel ? h("span", { class: "chan-tag" }, "#" + m.channel) : null,
    timeElement(m.epoch, "time"));
  return h("section", { class: "group" + (isMine(m) ? " mine" : "") }, head);
}

function decorateMentions(el) {
  for (const at of el.querySelectorAll(".at")) {
    const call = at.dataset.call;
    if (call === S.me.base) at.classList.add("me");
    else if (S.knownCalls.has(call)) at.classList.add("known");
  }
}

function lineElement(m, later) {
  const classes = ["line"];
  if (isMention(m)) classes.push("mention");
  if (m.seq === S.targetSeq) classes.push("target");
  const line = h("div", { class: classes.join(" "), "data-seq": m.seq, "data-id": m.id, tabindex: "-1" });
  const text = h("div", { class: "text" });
  text.innerHTML = m.html; // escaped and marked up by the server (render.py)
  decorateMentions(text);
  line.append(text);
  if (later) line.append(timeElement(m.epoch, "line-time", "clock"));
  line.append(h("div", { class: "line-actions" },
    h("button", { type: "button", class: "icon-btn tiny", "aria-label": "Copy link to this message",
                  "data-tip": "Copy a link to this message.", onclick: (event) => copyLink(m, event.currentTarget) },
      icon(ICON_LINK))));
  return line;
}

function refreshTimes() {
  for (const el of document.querySelectorAll("time[data-auto]")) {
    el.textContent = timeText(Number(el.dataset.epoch), el.dataset.auto);
  }
  renderUsers();
}

// -- channel list ------------------------------------------------------------------

function totalUnread() {
  let total = S.noneUnread;
  for (const c of S.channels.values()) if (!c.archived) total += c.unread || 0;
  return total;
}

function unreadBadge(count, label) {
  return count ? h("span", { class: "unread", "aria-label": `${count} ${label}` }, count > 99 ? "99+" : String(count)) : null;
}

function viewItem(view, label, mark, unread, unreadLabel, tip) {
  return h("li", {},
    h("button", { type: "button", class: "ch-main", "aria-current": S.view === view ? "true" : "false",
                  "data-tip": tip, onclick: () => switchView(view) },
      h("span", { class: "hash", "aria-hidden": "true" }, mark),
      h("span", { class: "ch-name" }, label),
      unreadBadge(unread, unreadLabel)));
}

function channelItem(c) {
  const fav = S.favorites.includes(c.name); // an archived pinned channel stays under Pinned, so it is labeled
  return h("li", { class: c.archived ? "archived" : "" },
    h("button", { type: "button", class: "ch-main", "aria-current": S.view === c.name ? "true" : "false",
                  "data-tip": c.archived ? "Archived on this server; a new message brings it back." : null,
                  onclick: () => switchView(c.name) },
      h("span", { class: "hash", "aria-hidden": "true" }, "#"),
      h("span", { class: "ch-name" }, c.name),
      c.archived && fav ? h("span", { class: "ch-flag" }, "archived") : null,
      unreadBadge(c.archived ? 0 : c.unread, "unread"),
      !c.unread || c.archived ? h("span", { class: "ch-count", "aria-label": `${c.count} messages` }, String(c.count)) : null),
    h("button", { type: "button", class: "star" + (fav ? " on" : ""), "aria-pressed": fav ? "true" : "false",
                  "aria-label": `Pin #${c.name} to the top`, "data-tip": fav ? "Pinned to the top (in this browser)." : "Pin to the top (in this browser).",
                  onclick: () => toggleFavorite(c.name) }, icon(ICON_STAR)));
}

function renderChannels() {
  if (!S.me) return;
  const list = $("#channel-list");
  const all = Array.from(S.channels.values()).sort((a, b) => a.name.localeCompare(b.name));
  const shown = (c) => !c.archived || S.showArchived || c.name === S.view;
  const favorites = all.filter((c) => S.favorites.includes(c.name) && shown(c));
  const rest = all.filter((c) => !S.favorites.includes(c.name) && !c.archived);
  const archived = all.filter((c) => !S.favorites.includes(c.name) && c.archived && shown(c));
  const items = [
    viewItem(null, "Everything", "∗", totalUnread(), "unread", "Every message from every channel, archived ones included."),
    viewItem(MENTIONS, "Mentions", "@", S.mentionUnread.size, "unread mentions",
             `Messages that mention @${S.me.call}, from every channel and the whole history.`),
  ];
  S.navOrder = [null, MENTIONS];
  const section = (title, channels) => {
    if (!channels.length) return;
    items.push(h("li", { class: "ch-section", role: "presentation" }, title));
    for (const c of channels) {
      items.push(channelItem(c));
      S.navOrder.push(c.name);
    }
  };
  section("Pinned", favorites);
  section("Channels", rest);
  section("Archived", archived);
  const focused = list.contains(document.activeElement) ? document.activeElement : null;
  const focusKey = focused ? [focused.className, focused.parentNode && focused.parentNode.textContent] : null;
  list.replaceChildren(...items);
  if (focusKey) {
    for (const button of list.querySelectorAll("button")) {
      if (button.className === focusKey[0] && button.parentNode.textContent === focusKey[1]) {
        button.focus();
        break;
      }
    }
  }
  const archivedCount = all.filter((c) => c.archived).length;
  $("#show-archived-row").hidden = !archivedCount;
  $("#show-archived").checked = S.showArchived;
  $("#show-archived-label").textContent = `Show archived (${archivedCount})`;
  const badge = totalUnread();
  $("#nav-badge").textContent = badge ? (badge > 99 ? "99+" : String(badge)) : "";
}

function toggleFavorite(name) {
  const fav = S.favorites.includes(name);
  S.favorites = fav ? S.favorites.filter((n) => n !== name) : [...S.favorites, name];
  store.set("favorites", S.favorites);
  renderChannels();
  toast(fav ? `#${name} unpinned` : `#${name} pinned to the top`);
}

function setTitle() {
  const unread = totalUnread();
  document.title = (unread ? `(${unread}) ` : "") + `MeshChat · ${S.cfg ? S.cfg.zone : ""}`;
}

function renderViewHead() {
  const title = S.view == null ? "Everything" : S.view === MENTIONS ? "Mentions" : "#" + S.view;
  $("#view-title").textContent = title;
  const channel = isChannel(S.view) ? S.channels.get(S.view) : null;
  $("#view-archived").hidden = !(channel && channel.archived);
  // Everything has options only for admins (purging old messages).
  $("#channel-menu").hidden = !(isChannel(S.view) || (S.view == null && S.admin.allowed));
  $("#channel-menu").setAttribute("aria-label", isChannel(S.view) ? `#${S.view} options` : "Everything options");
  $("#channel-menu").dataset.tip = !isChannel(S.view)
    ? (S.admin.active ? "Purge old messages." : "Sign in as admin to purge old messages.")
    : S.admin.active ? "Pin, archive or purge this channel." : "Pin this channel to the top.";
  $("#checkin").hidden = !(S.cfg.nets_channel && S.view === S.cfg.nets_channel);
  setTitle();
}

function renderSendChannels() {
  const select = $("#send-channel");
  const names = Array.from(S.channels.values()).filter((c) => !c.archived || c.name === S.sendChannel)
    .map((c) => c.name).sort((a, b) => a.localeCompare(b));
  if (S.sendChannel && S.sendChannel !== NEW_CHANNEL && !names.includes(S.sendChannel)) names.push(S.sendChannel);
  select.replaceChildren(
    h("option", { value: "" }, "No channel (Everything)"),
    ...names.map((n) => h("option", { value: n }, "#" + n)),
    h("option", { value: NEW_CHANNEL }, "New channel…"));
  select.value = S.sendChannel;
}

function openChannelMenu() {
  const name = S.view;
  const admin = S.admin;
  if (name == null) {
    openMenu($("#channel-menu"), [
      admin.active ? { label: "Purge old posts with no channel…", danger: true, onSelect: () => openPurge("") } : null,
      admin.active ? { label: "Purge old messages from all channels…", danger: true, onSelect: () => openPurge(null) } : null,
      admin.allowed && !admin.active ? { label: "Admin sign-in…", onSelect: () => openSettings(true) } : null,
    ], "Everything options");
    return;
  }
  const channel = S.channels.get(name) || { archived: false };
  const fav = S.favorites.includes(name);
  openMenu($("#channel-menu"), [
    { label: fav ? "Unpin from the top" : "Pin to the top", onSelect: () => toggleFavorite(name) },
    admin.active ? { label: channel.archived ? `Unarchive #${name}` : `Archive #${name}`,
                     onSelect: () => setArchived(name, !channel.archived) } : null,
    admin.active ? { label: "Purge old messages…", danger: true, onSelect: () => openPurge(name) } : null,
    admin.allowed && !admin.active ? { label: "Admin sign-in…", onSelect: () => openSettings(true) } : null,
  ], `#${name} options`);
}

// -- users ---------------------------------------------------------------------------

function activeUsers() {
  const now = clock.now();
  return S.users.filter((u) => now - u.epoch <= (S.cfg ? S.cfg.active_seconds : 240));
}

function renderUsers() {
  const now = clock.now();
  const active = activeUsers();
  $("#users-count").textContent = String(active.length);
  $("#users-badge").textContent = active.length ? String(active.length) : "";
  const list = $("#user-list");
  const focused = list.contains(document.activeElement) ? document.activeElement.dataset.call : null;
  list.replaceChildren(...active.map((u) => {
    const idle = now - u.epoch > (S.cfg ? S.cfg.idle_seconds : 120);
    return h("li", { class: idle ? "idle" : "" },
      h("div", { class: "u-top" },
        h("button", { type: "button", class: "u-call", "aria-haspopup": "menu", "aria-expanded": "false",
                      "data-call": u.call_sign,
                      "data-tip": idle ? "Idle: last seen 2 to 4 minutes ago." : "Active: seen in the last 2 minutes.",
                      onclick: (event) => openCallMenu(event.currentTarget, u.call_sign) },
          h("span", { class: "presence " + (idle ? "idle" : "active"), "aria-hidden": "true" }),
          u.call_sign,
          h("span", { class: "sr-only" }, idle ? " (idle)" : " (active)")),
        h("span", { class: "u-age" }, idle ? "idle" : relative(u.epoch))),
      nodeElement(u.node, u.node_url, "The node this station is on; opens that node's page."));
  }));
  if (focused) {
    const again = Array.from(list.querySelectorAll(".u-call")).find((b) => b.dataset.call === focused);
    if (again) again.focus();
  }
}

function openCallMenu(anchor, call) {
  openMenu(anchor, [
    { label: `Show only posts from ${call}`, onSelect: () => filterTo(call) },
    { label: `Mention @${call}`, onSelect: () => insertMention(call) },
  ], call);
}

function filterTo(call) {
  closeDrawers();
  if (!$("#status").hidden) leaveStatus();
  $("#search").value = `from:${call}`;
  runSearch(`from:${call}`);
}

// -- sync indicator and jumping ----------------------------------------------------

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
  $("#jump-text").textContent = S.newerMore ? "Jump to latest" : "New messages";
  $("#jump").hidden = false;
}

function flash(el) {
  el.classList.remove("flash");
  void el.offsetWidth; // restart the animation
  el.classList.add("flash");
}

// "New messages ↓" goes to the first one you haven't seen, not the bottom.
function jump() {
  const box = $("#messages");
  $("#jump").hidden = true;
  S.newCount = 0;
  if (S.newerMore) {
    loadView();
    return;
  }
  const first = S.order.find((m) => isUnread(m, S.read));
  const el = first && box.querySelector(`.line[data-seq="${first.seq}"]`);
  if (el) {
    el.scrollIntoView({ block: "start" });
    box.scrollTop -= 40;
    flash(el);
  } else {
    box.scrollTop = box.scrollHeight;
    markRead();
  }
}

function showError(message) {
  $("#compose-error").textContent = message;
}

// -- views ------------------------------------------------------------------------------

function switchView(name) {
  closeDrawers();
  closeMenu(false);
  if (location.hash) history.replaceState(null, "", location.pathname);
  route();
  S.view = name;
  store.set("view", name);
  if (isChannel(name)) S.sendChannel = name;
  renderSendChannels();
  loadDraft();
  loadView();
  renderChannels();
}

function stepChannel(step) {
  const index = S.navOrder.indexOf(S.view);
  const next = S.navOrder[Math.min(Math.max(index + step, 0), S.navOrder.length - 1)];
  if (index === -1 || next !== S.view) {
    switchView(next === undefined ? null : next);
    announce(next == null ? "Everything" : next === MENTIONS ? "Mentions" : "#" + next);
  }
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
  const token = ++S.loadToken;
  S.search = { q };
  S.newerMore = false;
  S.targetSeq = null;
  try {
    const data = await api.get("/api/search", { q, tz: tzOffset(), limit: 100, ...viewParams() });
    if (token !== S.loadToken) return;
    S.messages.clear();
    addMessages(data.messages);
    S.more = data.more;
    S.before = data.before;
    const count = data.messages.length + (data.more ? "+" : "");
    const scope = S.view == null ? "" : S.view === MENTIONS ? " in your mentions" : ` in #${S.view}`;
    $("#search-summary").textContent = `${count} result${data.messages.length === 1 && !data.more ? "" : "s"} for “${q}”${scope}`;
    $("#search-bar").hidden = false;
    render("bottom");
  } catch (e) {
    if (token !== S.loadToken) return;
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

function leaveStatus() {
  history.pushState(null, "", location.pathname);
  route();
}

async function openPermalink(id) {
  const shown = S.order.find((m) => m.id === id);
  if (shown && !S.search) {
    S.targetSeq = shown.seq;
    render("target");
    return;
  }
  try {
    const data = await api.get("/api/message", { id });
    const m = data.message;
    if (!(S.view == null || S.view === m.channel)) {
      S.view = m.channel || null;
      store.set("view", S.view);
      if (isChannel(S.view)) S.sendChannel = S.view;
      renderSendChannels();
      loadDraft();
    }
    await loadAround(m);
  } catch (e) {
    toast(e.status === 404 ? "That message isn't on this server." : e.message);
    if (!S.order.length) await loadView();
  }
}

function onHashChange() {
  route();
  const link = PERMALINK.exec(location.hash);
  if (link && S.me) openPermalink(link[1]);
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

function stamp(epoch) {
  return `${dayLabel(epoch)} ${timeOfDay(epoch)}`;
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
    card("This server", s.node, `${s.zone} · ${s.platform} · MeshChat ${s.app_version} · up since ${stamp(s.started)}`
         + ` · ${s.stream_clients} live · you connect from ${s.client_address}`));

  const peers = s.peer_list || [];
  $("#peer-table").replaceChildren(
    h("thead", {}, h("tr", {}, ...["Peer", "Platform", "Version", "Last sync", "State"].map((t) => h("th", { scope: "col" }, t)))),
    h("tbody", {}, peers.length ? peers.map((p) => h("tr", {},
      h("td", {}, h("a", { href: `http://${p.host}:${p.port}/meshchat`, target: "_blank", rel: "noopener noreferrer" }, `${p.node}:${p.port}`)),
      h("td", {}, p.platform),
      h("td", {}, p.version_match == null ? "—" : h("span", { class: "tag " + (p.version_match ? "ok" : "warn") }, p.version_match ? "match" : "differs")),
      h("td", {}, p.last_sync ? timeElement(p.last_sync, "", null, relative(p.last_sync)) : "never"),
      h("td", {}, p.error ? h("span", { class: "tag bad" }, "error") : h("span", { class: "tag ok" }, "ok"),
        p.error ? " " + p.error : "")))
      : h("tr", {}, h("td", { colspan: "5" }, "No peers in this zone."))));

  $("#sync-count").textContent = `(${s.sync_count})`;
  $("#sync-table").replaceChildren(
    h("thead", {}, h("tr", {}, h("th", { scope: "col" }, "Node"), h("th", { scope: "col" }, "Last good sync"))),
    h("tbody", {}, s.sync_status.length ? s.sync_status.map((r) => h("tr", {}, h("td", {}, r.node),
      h("td", {}, timeElement(r.epoch, "", null, stamp(r.epoch)))))
      : h("tr", {}, h("td", { colspan: "2" }, "Not synced with anyone yet."))));

  $("#event-log").replaceChildren(...(s.events.length ? s.events : [{ epoch: s.server_time, level: "info", text: "Nothing has happened yet." }])
    .map((e) => h("li", { class: e.level }, timeElement(e.epoch, "", null, timeOfDay(e.epoch)), h("span", {}, e.text))));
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
  count.setAttribute("aria-label", `${length} of ${max} characters`);
  $("#send").disabled = !area.value.trim() || length > max;
}

function postMessage(text, channel, id) {
  return api.post("/api/send", { message: text, channel, call_sign: S.me.call, client_id: S.me.id, id });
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
  closeSuggest();
  $("#send").disabled = true;
  pendingId = pendingId || randomId(8, HEX);
  try {
    const data = await postMessage(text, channel, pendingId);
    pendingId = null;
    area.value = "";
    saveDraft();
    if (S.sendChannel === NEW_CHANNEL) {
      $("#new-channel").value = "";
      $("#new-channel").hidden = true;
      S.sendChannel = channel;
      store.set("sendChannel", channel);
    }
    if (isChannel(S.view) && S.view !== channel) switchView(channel || null);
    else if (S.newerMore) loadView();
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

function insertMention(call) {
  closeDrawers();
  if (!$("#status").hidden) leaveStatus();
  const area = $("#message");
  const focused = document.activeElement === area;
  const start = focused ? area.selectionStart : area.value.length;
  const end = focused ? area.selectionEnd : area.value.length;
  const before = area.value.slice(0, start);
  const text = (before && !/\s$/.test(before) ? " " : "") + `@${call} `;
  area.value = before + text + area.value.slice(end);
  area.focus();
  area.selectionStart = area.selectionEnd = before.length + text.length;
  updateComposer();
  saveDraft();
}

// @ suggestions: active users first, then everyone who has posted.
const suggest = { open: false, items: [], active: 0, start: 0 };
const MENTION_BEFORE = /(^|[^A-Za-z0-9_@./:-])@([A-Za-z0-9/-]{0,32})$/;

function candidates(prefix) {
  const seen = new Set([S.me.call]);
  const out = [];
  const add = (call, presence) => {
    const upper = call.toUpperCase();
    if (seen.has(upper) || !(upper.startsWith(prefix) || baseCall(call).startsWith(prefix))) return;
    seen.add(upper);
    out.push({ call, presence });
  };
  const now = clock.now();
  for (const u of activeUsers()) add(u.call_sign, now - u.epoch > S.cfg.idle_seconds ? "idle" : "active");
  for (const c of S.callSigns) {
    if (out.length >= 8) break;
    add(c.call_sign, null);
  }
  return out.slice(0, 8);
}

function updateSuggest() {
  const area = $("#message");
  if (area.selectionStart !== area.selectionEnd || document.activeElement !== area) {
    closeSuggest();
    return;
  }
  const m = MENTION_BEFORE.exec(area.value.slice(0, area.selectionStart));
  const items = m ? candidates(m[2].toUpperCase()) : [];
  if (!items.length) {
    closeSuggest();
    return;
  }
  const wasOpen = suggest.open;
  suggest.items = items;
  suggest.start = area.selectionStart - m[2].length - 1;
  suggest.active = Math.min(suggest.active, items.length - 1);
  suggest.open = true;
  renderSuggest();
  if (!wasOpen) announce(`${items.length} call sign suggestion${items.length === 1 ? "" : "s"}; up and down to choose, Enter to insert.`);
}

function renderSuggest() {
  const list = $("#suggest");
  list.replaceChildren(...suggest.items.map((item, i) => h("li", {
    id: "suggest-" + i, role: "option", "aria-selected": i === suggest.active ? "true" : "false",
    onpointerdown: (event) => {
      event.preventDefault(); // keep the focus in the message box
      acceptSuggest(i);
    },
  }, h("span", { class: "presence " + (item.presence || "none"), "aria-hidden": "true" }), item.call,
     item.presence ? h("span", { class: "s-note" }, item.presence) : null)));
  list.hidden = false;
  $("#message").setAttribute("aria-activedescendant", "suggest-" + suggest.active);
}

function closeSuggest() {
  if (!suggest.open) return false;
  suggest.open = false;
  suggest.active = 0;
  $("#suggest").hidden = true;
  $("#message").removeAttribute("aria-activedescendant");
  return true;
}

function acceptSuggest(index) {
  const area = $("#message");
  const item = suggest.items[index];
  if (!item) return;
  const caret = area.selectionStart;
  const text = `@${item.call} `;
  area.value = area.value.slice(0, suggest.start) + text + area.value.slice(caret);
  area.selectionStart = area.selectionEnd = suggest.start + text.length;
  closeSuggest();
  updateComposer();
  saveDraft();
}

function openCheckin() {
  const dialog = $("#checkin-dialog");
  $("#checkin-text").textContent = `“${S.me.call} checking in”`;
  $("#checkin-channel").textContent = "#" + S.cfg.nets_channel;
  dialog.returnValue = "";
  dialog.showModal();
  $("#checkin-go").focus();
}

async function checkIn() {
  showError("");
  try {
    const data = await postMessage(`${S.me.call} checking in`, S.cfg.nets_channel, randomId(8, HEX));
    onLiveMessage(data.message);
    toast(`Checked in on #${S.cfg.nets_channel}`);
  } catch (e) {
    showError(e.message);
  }
}

// -- copying a permalink ------------------------------------------------------------------

async function copyText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch { /* fall through */ }
  // Plain HTTP has no Clipboard API; the older copy command still works from a click.
  const back = document.activeElement;
  const area = h("textarea", { class: "offscreen", readonly: "", "aria-hidden": "true" });
  area.value = text;
  document.body.append(area);
  area.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch { ok = false; }
  area.remove();
  if (back) back.focus();
  return ok;
}

async function copyLink(m) {
  const url = `${location.origin}/meshchat/#msg-${m.id}`;
  if (await copyText(url)) {
    toast("Link copied");
    return;
  }
  $("#copy-input").value = url;
  $("#copy-dialog").showModal();
  $("#copy-input").select();
}

// -- banner ---------------------------------------------------------------------------------

function renderBanner() {
  const b = S.banner;
  const show = Boolean(b && b.text) && store.get("bannerHidden", null) !== b.epoch;
  $("#banner").hidden = !show;
  if (show) $("#banner-text").innerHTML = b.html; // escaped and linked by the server
  $("#banner-edit").hidden = !S.admin.active;
}

function openBannerEditor() {
  const dialog = $("#banner-dialog");
  $("#banner-input").value = (S.banner && S.banner.text) || "";
  $("#banner-count").textContent = String($("#banner-input").value.length);
  $("#banner-error").textContent = "";
  if ($("#settings").open) $("#settings").close();
  dialog.showModal();
  $("#banner-input").focus();
}

async function saveBanner(text) {
  try {
    const data = await api.post("/api/admin/banner", { text });
    S.banner = data.banner;
    store.remove("bannerHidden");
    renderBanner();
    $("#banner-dialog").close();
    toast(text ? "Banner saved" : "Banner removed");
  } catch (e) {
    $("#banner-error").textContent = e.message;
    if (e.status === 401 || e.status === 403) refreshAdmin();
  }
}

// -- admin ------------------------------------------------------------------------------------

async function refreshAdmin() {
  try {
    const cfg = await api.get("/api/config");
    S.admin = cfg.admin;
  } catch { /* keep what we had */ }
  renderAdminSection();
  renderBanner();
}

function renderAdminSection() {
  const a = S.admin;
  if (S.me) renderViewHead(); // the ⋯ menu on Everything is for admins
  $("#admin-section").hidden = !a.allowed;
  if (!a.allowed) return;
  $("#admin-help").textContent = a.active
    ? "From this address you can archive and purge with the ⋯ button next to a channel's name (or Everything), and edit the banner."
    : "Sign in to archive and purge channels and to edit the banner.";
  $("#admin-signin").hidden = a.active || !a.password;
  $("#admin-actions").hidden = !a.active;
  $("#admin-logout").hidden = !(a.active && a.password);
}

async function adminLogin() {
  $("#admin-error").textContent = "";
  try {
    const data = await api.post("/api/admin/login", { password: $("#admin-password").value });
    S.admin = data.admin;
    $("#admin-password").value = "";
    renderAdminSection();
    renderBanner();
    toast("Signed in as admin");
  } catch (e) {
    $("#admin-error").textContent = e.message;
  }
}

async function adminLogout() {
  try {
    const data = await api.post("/api/admin/logout", {});
    S.admin = data.admin;
  } catch { /* the session ends on its own */ }
  renderAdminSection();
  renderBanner();
}

async function setArchived(name, archived) {
  try {
    await api.post("/api/admin/archive", { channel: name, archived });
    await refreshChannels();
    toast(archived ? `#${name} archived on this server` : `#${name} unarchived`);
  } catch (e) {
    toast(e.message);
    if (e.status === 401 || e.status === 403) refreshAdmin();
  }
}

let purging = null; // { name, counts }; name "" is posts to no channel, null every channel

// What a purge covers, as the dialog and the toast say it.
function purgeScope(name) {
  if (name == null) return { title: "Purge old messages from all channels", from: "all channels",
                             things: ["message", "messages"], where: ", across all channels," };
  if (name === "") return { title: "Purge old posts with no channel", from: "posts with no channel",
                            things: ["post with no channel", "posts with no channel"], where: "" };
  return { title: `Purge old messages from #${name}`, from: "#" + name, things: ["message", "messages"],
           where: ` in #${name}` };
}

async function openPurge(name) {
  purging = { name, counts: null };
  $("#purge-title").textContent = purgeScope(name).title;
  $("#purge-summary").textContent = "Counting…";
  $("#purge-counts").replaceChildren();
  $("#purge-confirm-row").hidden = true;
  $("#purge-confirm").checked = false;
  $("#purge-error").textContent = "";
  $("#purge-go").disabled = true;
  $("#purge-go").textContent = "Purge";
  $("#purge-dialog").showModal();
  try {
    showPurgeCounts(await api.get("/api/admin/purge", name == null ? { all: 1 } : { channel: name }));
  } catch (e) {
    $("#purge-summary").textContent = e.message;
  }
}

function plural(n, one, many) {
  return `${n.toLocaleString()} ${n === 1 ? one : many}`;
}

function showPurgeCounts(c) {
  purging.counts = c;
  const scope = purgeScope(purging.name);
  const [one, many] = scope.things;
  $("#purge-summary").textContent = c.purgeable
    ? `${c.purgeable.toLocaleString()} of ${plural(c.total, one, many)}${scope.where} can be deleted from this server.`
    : `Nothing can be purged from ${scope.from} now (${plural(c.total, one, many)}).`;
  const notes = [];
  if (c.in_window) notes.push(`${plural(c.in_window, "is", "are")} among the newest ${c.window_size} messages every node shares, so ${c.in_window === 1 ? "it stays" : "they stay"}; deleting them would only sync them back.`);
  if (c.too_new) notes.push(`${plural(c.too_new, "is", "are")} newer than ${c.min_age_days} days and ${c.too_new === 1 ? "stays" : "stay"}.`);
  if (c.purgeable) notes.push("Other nodes keep their copies. This can't be undone.");
  $("#purge-counts").replaceChildren(...notes.map((n) => h("li", {}, n)));
  $("#purge-confirm-row").hidden = !c.purgeable;
  $("#purge-confirm").checked = false;
  $("#purge-confirm-text").textContent = `Delete ${plural(c.purgeable, one, many)} for good`;
  $("#purge-go").textContent = c.purgeable ? `Purge ${c.purgeable.toLocaleString()}` : "Purge";
  $("#purge-go").disabled = true;
}

async function runPurge() {
  if (!purging || !purging.counts || !$("#purge-confirm").checked) return;
  $("#purge-go").disabled = true;
  $("#purge-error").textContent = "";
  try {
    const scope = purging.name == null ? { all: true } : { channel: purging.name };
    const data = await api.post("/api/admin/purge", { ...scope, expect: purging.counts.purgeable });
    $("#purge-dialog").close();
    toast(`Purged ${plural(data.purged, "message", "messages")} from ${purgeScope(purging.name).from}`);
  } catch (e) {
    $("#purge-error").textContent = e.message;
    if (e.data && e.data.counts) showPurgeCounts(e.data.counts);
    if (e.status === 401 || e.status === 403) refreshAdmin();
  }
}

// -- settings ------------------------------------------------------------------------------------

function openSettings(focusAdmin) {
  const dialog = $("#settings");
  for (const input of dialog.querySelectorAll("input[name=theme]")) input.checked = input.value === window.mcThemePref();
  for (const input of dialog.querySelectorAll("input[name=clock]")) input.checked = input.value === S.settings.clock;
  for (const input of dialog.querySelectorAll("input[name=time-display]")) input.checked = input.value === S.settings.timeDisplay;
  $("#sound").checked = S.settings.sound;
  const select = $("#export-channel");
  select.replaceChildren(h("option", { value: "*" }, "All channels"), h("option", { value: "" }, "No channel"),
    ...Array.from(S.channels.keys()).sort().map((n) => h("option", { value: n }, "#" + n)));
  select.value = isChannel(S.view) ? S.view : "*";
  const today = new Date().toISOString().slice(0, 10);
  if (!$("#export-from").value) $("#export-from").value = today;
  if (!$("#export-to").value) $("#export-to").value = today;
  updateExportLink();
  renderAdminSection();
  if (!dialog.open) dialog.showModal();
  if (focusAdmin === true && !$("#admin-signin").hidden) $("#admin-password").focus();
}

function updateExportLink() {
  const params = new URLSearchParams({ format: $("#export-format").value });
  const channel = $("#export-channel").value;
  if (channel !== "*") params.set("channel", channel);
  if ($("#export-from").value) params.set("from", $("#export-from").value);
  if ($("#export-to").value) params.set("to", $("#export-to").value);
  $("#export-link").href = "/api/export?" + params;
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

function onKey(event) {
  if (event.defaultPrevented) return;
  const typing = event.target.closest && event.target.closest("input, textarea, select, [contenteditable]");
  const dialogOpen = document.querySelector("dialog[open]");
  if (event.key === "/" && !typing && !dialogOpen && !event.ctrlKey && !event.metaKey && !event.altKey) {
    event.preventDefault();
    closeDrawers();
    if (!$("#status").hidden) leaveStatus();
    $("#search").focus();
    $("#search").select();
  } else if (event.key === "Escape") {
    if (closeMenu(true) || closeSuggest()) return;
    closeDrawers();
  } else if (event.altKey && !event.ctrlKey && !event.metaKey && (event.key === "ArrowUp" || event.key === "ArrowDown")) {
    if (dialogOpen || !S.me) return;
    event.preventDefault();
    stepChannel(event.key === "ArrowDown" ? 1 : -1);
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
    updateSuggest();
  });
  area.addEventListener("click", updateSuggest);
  area.addEventListener("blur", () => closeSuggest());
  area.addEventListener("keyup", (event) => {
    if (event.key === "ArrowLeft" || event.key === "ArrowRight" || event.key === "Home" || event.key === "End") updateSuggest();
  });
  area.addEventListener("keydown", (event) => {
    if (suggest.open) {
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        const n = suggest.items.length;
        suggest.active = (suggest.active + (event.key === "ArrowDown" ? 1 : n - 1)) % n;
        renderSuggest();
        return;
      }
      if ((event.key === "Enter" && !event.shiftKey) || event.key === "Tab") {
        event.preventDefault();
        acceptSuggest(suggest.active);
        return;
      }
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        closeSuggest();
        return;
      }
    }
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
  $("#checkin").addEventListener("click", openCheckin);
  $("#checkin-dialog").addEventListener("close", () => {
    if ($("#checkin-dialog").returnValue === "ok") checkIn();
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
      if (S.newerMore) loadNewer();
      else {
        $("#jump").hidden = true;
        if (document.visibilityState === "visible") markRead();
      }
    }
  }, { passive: true });
  box.addEventListener("click", (event) => {
    const line = event.target.closest(".line.target");
    if (line && !event.target.closest("a, button")) {
      line.classList.remove("target");
      S.targetSeq = null;
    }
  });
  $("#jump").addEventListener("click", jump);
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && S.me && nearBottom(box) && !S.newerMore) markRead();
  });
  $("#open-nav").addEventListener("click", () => toggleDrawer("#nav", "#open-nav"));
  $("#open-users").addEventListener("click", () => toggleDrawer("#users", "#open-users"));
  $("#scrim").addEventListener("click", closeDrawers);
  document.addEventListener("keydown", onKey);
  $("#open-settings").addEventListener("click", () => openSettings());
  $("#open-help").addEventListener("click", () => $("#help").showModal());
  $("#channel-menu").addEventListener("click", openChannelMenu);
  $("#show-archived").addEventListener("change", (event) => {
    S.showArchived = event.target.checked;
    store.set("showArchived", S.showArchived);
    renderChannels();
  });
  $("#status-close").addEventListener("click", (event) => {
    event.preventDefault();
    leaveStatus();
  });
  window.addEventListener("hashchange", onHashChange);

  $("#banner-hide").addEventListener("click", () => {
    if (S.banner) store.set("bannerHidden", S.banner.epoch);
    renderBanner();
  });
  $("#banner-edit").addEventListener("click", openBannerEditor);
  $("#admin-banner").addEventListener("click", openBannerEditor);
  $("#banner-input").addEventListener("input", () => {
    $("#banner-count").textContent = String($("#banner-input").value.length);
  });
  $("#banner-save").addEventListener("click", () => saveBanner($("#banner-input").value.trim()));
  $("#banner-clear").addEventListener("click", () => saveBanner(""));
  $("#admin-login").addEventListener("click", adminLogin);
  $("#admin-password").addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      adminLogin();
    }
  });
  $("#admin-logout").addEventListener("click", adminLogout);
  $("#purge-confirm").addEventListener("change", (event) => {
    $("#purge-go").disabled = !event.target.checked || !purging || !purging.counts || !purging.counts.purgeable;
  });
  $("#purge-go").addEventListener("click", runPurge);
  $("#purge-cancel").addEventListener("click", () => $("#purge-dialog").close());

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
    } else if (t.name === "time-display") {
      S.settings.timeDisplay = t.value;
      store.set("timeDisplay", t.value);
      render("keep");
    } else if (t.id === "sound") {
      S.settings.sound = t.checked;
      store.set("sound", t.checked);
    } else if (t.id && t.id.startsWith("export-")) updateExportLink();
  });
  $("#sign-out").addEventListener("click", signOut);
  for (const d of document.querySelectorAll("dialog")) d.addEventListener("close", () => hideTip());
}

init();
