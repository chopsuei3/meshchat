// MeshChat UI (meshchat-server; modified version of MeshChat, GPLv3 + AREDN terms).
// Drag handles between the channel list, the messages and the users panel.
// Arrow keys move a focused handle, Home and End jump to the limits, a
// double-click resets it. Widths are saved per browser. The handles only
// show where the panels sit side by side (CSS), so phones never see them.

import { store } from "./util.js";

const MAIN_MIN = 360; // the messages keep at least this much
const STEP = 16;
const PANES = {
  nav: { prop: "--nav-w", initial: 250, min: 180, max: 420, side: 1, wide: "(min-width: 760px)" },
  users: { prop: "--users-w", initial: 270, min: 200, max: 420, side: -1, wide: "(min-width: 1180px)" },
};

const saved = store.get("panes", {}); // what the person chose
const shown = {}; // what fits the window now

function current(name) {
  return shown[name] || saved[name] || PANES[name].initial;
}

function limit(name) {
  const pane = PANES[name];
  const other = name === "nav" ? "users" : "nav";
  const otherWidth = window.matchMedia(PANES[other].wide).matches ? current(other) : 0;
  return Math.max(pane.min, Math.min(pane.max, window.innerWidth - otherWidth - MAIN_MIN));
}

function apply(name, px, save) {
  const pane = PANES[name];
  const value = Math.round(Math.max(pane.min, Math.min(limit(name), px)));
  shown[name] = value;
  document.documentElement.style.setProperty(pane.prop, value + "px");
  const handle = document.querySelector(`[data-pane="${name}"]`);
  if (handle) {
    handle.setAttribute("aria-valuenow", String(value));
    handle.setAttribute("aria-valuemax", String(limit(name)));
  }
  if (save) {
    if (value === pane.initial) delete saved[name];
    else saved[name] = value;
    store.set("panes", saved);
  }
  return value;
}

export function initPanes() {
  for (const handle of document.querySelectorAll("[data-pane]")) {
    const name = handle.dataset.pane;
    const pane = PANES[name];
    handle.setAttribute("aria-valuemin", String(pane.min));
    apply(name, saved[name] || pane.initial, false);

    handle.addEventListener("pointerdown", (event) => {
      if (event.button !== 0) return;
      event.preventDefault();
      handle.setPointerCapture(event.pointerId);
      handle.classList.add("dragging");
      const startX = event.clientX;
      const start = current(name);
      const move = (e) => apply(name, start + pane.side * (e.clientX - startX), true);
      const end = () => {
        handle.classList.remove("dragging");
        handle.removeEventListener("pointermove", move);
        handle.removeEventListener("pointerup", end);
        handle.removeEventListener("pointercancel", end);
      };
      handle.addEventListener("pointermove", move);
      handle.addEventListener("pointerup", end);
      handle.addEventListener("pointercancel", end);
    });
    handle.addEventListener("keydown", (event) => {
      const now = current(name);
      let next = null;
      // Right moves the boundary right: wider channels, narrower users.
      if (event.key === "ArrowRight") next = now + pane.side * (event.shiftKey ? STEP * 3 : STEP);
      else if (event.key === "ArrowLeft") next = now - pane.side * (event.shiftKey ? STEP * 3 : STEP);
      else if (event.key === "Home") next = pane.min;
      else if (event.key === "End") next = limit(name);
      if (next == null) return;
      event.preventDefault();
      apply(name, next, true);
    });
    handle.addEventListener("dblclick", () => apply(name, pane.initial, true));
  }
  window.addEventListener("resize", () => {
    for (const name of Object.keys(PANES)) apply(name, saved[name] || PANES[name].initial, false);
  });
}
