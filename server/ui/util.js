// MeshChat UI (meshchat-server; modified version of MeshChat, GPLv3 + AREDN terms).
// DOM, storage and time helpers.

// Builds an element. Children that are strings become text nodes, never
// markup: peer data must only reach the page through here (or as the
// server-escaped `html` of a message).
export function h(tag, props, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value == null || value === false) continue;
    if (key === "class") el.className = value;
    else if (key === "text") el.textContent = value;
    else if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else el.setAttribute(key, value === true ? "" : String(value));
  }
  for (const child of children.flat()) {
    if (child == null || child === false) continue;
    el.append(child instanceof Node ? child : String(child));
  }
  return el;
}

export const $ = (selector) => document.querySelector(selector);

export const store = {
  get(key, fallback) {
    try {
      const raw = localStorage.getItem("mc." + key);
      return raw == null ? fallback : JSON.parse(raw);
    } catch {
      return fallback;
    }
  },
  set(key, value) {
    try { localStorage.setItem("mc." + key, JSON.stringify(value)); } catch { /* storage blocked */ }
  },
  remove(key) {
    try { localStorage.removeItem("mc." + key); } catch { /* storage blocked */ }
  },
};

export function randomId(length, alphabet) {
  const bytes = new Uint8Array(length);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => alphabet[b % alphabet.length]).join("");
}

// Server time and the Local/UTC choice.
export const clock = {
  offset: 0,
  utc: false,
  now() { return Date.now() / 1000 + this.offset; },
  sync(serverTime) {
    if (typeof serverTime === "number") this.offset = serverTime - Date.now() / 1000;
  },
};

const formatters = new Map();
function format(epoch, options) {
  const key = (clock.utc ? "u" : "l") + JSON.stringify(options);
  let f = formatters.get(key);
  if (!f) {
    f = new Intl.DateTimeFormat(undefined, clock.utc ? { ...options, timeZone: "UTC" } : options);
    formatters.set(key, f);
  }
  return f.format(new Date(epoch * 1000));
}

// Local time as 12-hour (2:05 PM); UTC as 24-hour with a Z (14:05Z), as Zulu time is written.
export function timeOfDay(epoch) {
  return clock.utc
    ? format(epoch, { hour: "2-digit", minute: "2-digit", hourCycle: "h23" }) + "Z"
    : format(epoch, { hour: "numeric", minute: "2-digit", hour12: true });
}

// The actual time: the time of day today, with the date before that.
export function actualTime(epoch) {
  const now = clock.now();
  if (dayKey(epoch) === dayKey(now)) return timeOfDay(epoch);
  const sameYear = format(epoch, { year: "numeric" }) === format(now, { year: "numeric" });
  return format(epoch, sameYear ? { month: "short", day: "numeric" } : { year: "numeric", month: "short", day: "numeric" })
    + " " + timeOfDay(epoch);
}

// The call sign alone, as the server matches mentions (render.base_call):
// upper case, no SSID (-1), and of "/" parts (VE3/W6EOC, KN6SKP/M) the longest.
export function baseCall(call) {
  const bare = String(call || "").trim().toUpperCase().replace(/-[0-9]{1,2}$/, "");
  const parts = bare.split("/").filter(Boolean);
  return parts.length > 1 ? parts.reduce((a, b) => (b.length > a.length ? b : a)) : bare;
}

export function exact(epoch) {
  if (clock.utc) {
    const d = new Date(epoch * 1000).toISOString();
    return d.slice(0, 10) + " " + d.slice(11, 19) + " UTC";
  }
  return format(epoch, { weekday: "short", year: "numeric", month: "short", day: "numeric",
                         hour: "numeric", minute: "2-digit", second: "2-digit", timeZoneName: "short" });
}

export function isoDate(epoch) {
  return new Date(epoch * 1000).toISOString();
}

export function dayKey(epoch) {
  return format(epoch, { year: "numeric", month: "2-digit", day: "2-digit" });
}

export function dayLabel(epoch) {
  const now = clock.now();
  if (dayKey(epoch) === dayKey(now)) return "Today";
  if (dayKey(epoch) === dayKey(now - 86400)) return "Yesterday";
  const sameYear = format(epoch, { year: "numeric" }) === format(now, { year: "numeric" });
  return format(epoch, sameYear ? { weekday: "short", month: "short", day: "numeric" }
                                : { weekday: "short", year: "numeric", month: "short", day: "numeric" });
}

const relativeFormat = new Intl.RelativeTimeFormat(undefined, { numeric: "auto", style: "short" });
export function relative(epoch) {
  const age = clock.now() - epoch;
  if (age < 45) return "just now";
  if (age < 3600) return relativeFormat.format(-Math.round(age / 60), "minute");
  if (age < 86400) return relativeFormat.format(-Math.round(age / 3600), "hour");
  if (age < 86400 * 30) return relativeFormat.format(-Math.round(age / 86400), "day");
  return dayLabel(epoch);
}

export function ago(seconds) {
  seconds = Math.max(0, Math.round(seconds));
  if (seconds < 60) return seconds + "s ago";
  if (seconds < 3600) return Math.round(seconds / 60) + "m ago";
  return Math.round(seconds / 3600) + "h ago";
}
