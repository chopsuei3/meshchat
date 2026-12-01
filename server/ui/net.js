// MeshChat UI (meshchat-server; modified version of MeshChat, GPLv3 + AREDN terms).
// JSON API client and the live connection: server-sent events, falling back
// to polling when a stream cannot be kept open.

export class ApiError extends Error {
  constructor(message, status, retryAfter, data) {
    super(message);
    this.status = status;
    this.retryAfter = retryAfter || 0;
    this.data = data || null;
  }
}

async function call(method, path, params, body, contentType) {
  const url = new URL(path, location.origin);
  for (const [key, value] of Object.entries(params || {})) {
    if (value != null) url.searchParams.set(key, String(value));
  }
  const raw = contentType !== undefined; // body is a Blob sent as it is
  let response;
  try {
    response = await fetch(url, {
      method,
      headers: body === undefined ? { Accept: "application/json" }
                                  : { Accept: "application/json", "Content-Type": raw ? contentType : "application/json" },
      body: body === undefined ? undefined : raw ? body : JSON.stringify(body),
      cache: "no-store",
      credentials: "same-origin",
    });
  } catch {
    throw new ApiError("Can't reach the server. Check your mesh connection.", 0);
  }
  let data = null;
  try { data = await response.json(); } catch { /* not JSON */ }
  if (!response.ok) {
    throw new ApiError((data && data.error) || `The server answered ${response.status}.`, response.status,
                       Number(response.headers.get("Retry-After")) || 0, data);
  }
  return data;
}

export const api = {
  get: (path, params) => call("GET", path, params),
  post: (path, body, params) => call("POST", path, params, body),
  upload: (path, blob, params) => call("POST", path, params, blob, blob.type || "application/octet-stream"),
};

const EVENTS = ["hello", "message", "users", "status", "ping", "reset", "banner", "channels", "reactions", "image"];
const POLL_EVERY = 15000;
const PROBE_EVERY = 60000;

// handlers: { params() -> {call_sign, id}, onEvent(name, data), onReset(), onMode(mode) }
export class Live {
  constructor(handlers) {
    this.h = handlers;
    this.mode = "connecting";
    this.seq = 0;
    this.source = null;
    this.failures = 0;
    this.pollTimer = null;
    this.probeTimer = null;
    this.lastHeard = 0;
  }

  start(seq) {
    this.seq = seq;
    if (typeof EventSource === "undefined") this.startPolling();
    else this.openStream();
  }

  stop() {
    this.closeStream();
    this.stopPolling();
  }

  restart(seq) {
    this.stop();
    this.failures = 0;
    this.start(seq);
  }

  setMode(mode) {
    if (mode !== this.mode) {
      this.mode = mode;
      this.h.onMode(mode);
    }
  }

  heard() {
    this.lastHeard = Date.now();
  }

  openStream() {
    this.closeStream();
    const query = new URLSearchParams({ since: String(this.seq), ...this.h.params() });
    const source = new EventSource("/api/stream?" + query);
    this.source = source;
    let opened = false;
    const giveUp = setTimeout(() => { if (!opened && this.source === source) this.streamFailed(); }, 20000);
    source.addEventListener("open", () => {
      opened = true;
      clearTimeout(giveUp);
      this.failures = 0;
      this.stopPolling();
      this.heard();
      this.setMode("live");
    });
    for (const name of EVENTS) {
      source.addEventListener(name, (event) => this.dispatch(name, event.data));
    }
    source.addEventListener("error", () => {
      if (this.source !== source) return;
      this.failures += 1;
      if (source.readyState === EventSource.CLOSED || this.failures >= 3) {
        clearTimeout(giveUp);
        this.streamFailed();
      } else if (!this.pollTimer) {
        this.setMode("connecting");
      }
    });
  }

  closeStream() {
    if (this.source) {
      this.source.close();
      this.source = null;
    }
  }

  dispatch(name, raw) {
    let data = {};
    try { data = JSON.parse(raw); } catch { /* keep {} */ }
    this.heard();
    if (name === "reset") {
      this.h.onReset();
      return;
    }
    if (name === "message" && data.seq > this.seq) this.seq = data.seq;
    this.h.onEvent(name, data);
  }

  streamFailed() {
    this.closeStream();
    this.startPolling();
  }

  startPolling() {
    if (this.pollTimer) return;
    this.setMode("polling");
    const tick = async () => {
      try {
        const data = await api.get("/api/poll", { after: this.seq, ...this.h.params() });
        this.heard();
        if (this.pollTimer && this.mode !== "live") this.setMode("polling");
        if (data.reset) {
          this.h.onReset();
          return;
        }
        this.h.onEvent("ping", { server_time: data.server_time });
        for (const message of data.messages) {
          if (message.seq > this.seq) this.seq = message.seq;
          this.h.onEvent("message", message);
        }
        this.h.onEvent("users", data.users);
        this.h.onEvent("status", data.status);
        if (data.banner) this.h.onEvent("banner", data.banner);
        if (data.archived) this.h.onEvent("channels", { archived: data.archived, purged: null });
      } catch {
        if (this.mode !== "live") this.setMode("offline");
      }
    };
    tick();
    this.pollTimer = setInterval(tick, POLL_EVERY);
    if (typeof EventSource !== "undefined") {
      this.probeTimer = setInterval(() => this.openStream(), PROBE_EVERY);
    }
  }

  stopPolling() {
    clearInterval(this.pollTimer);
    clearInterval(this.probeTimer);
    this.pollTimer = null;
    this.probeTimer = null;
  }
}
