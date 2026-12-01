// MeshChat UI (meshchat-server; modified version of MeshChat, GPLv3 + AREDN terms).
// Emoji: the list (emoji.json, loaded the first time it is needed),
// :shortcode: lookup, and the picker. Emoji go into messages as the real
// characters, so stock MeshChat shows them too.

import { h } from "./util.js";

export const QUICK = ["👍", "❤️", "😂", "😮", "😢", "🙏", "✅", "🎉"];

let data = null;
let loading = null;

export function loadEmoji() {
  if (data) return Promise.resolve(data);
  if (!loading) {
    loading = fetch("/meshchat/emoji.json", { credentials: "same-origin" })
      .then((r) => (r.ok ? r.json() : Promise.reject(new Error("no emoji list"))))
      .then((raw) => {
        const all = [];
        const byCode = new Map();
        for (const group of raw.groups) {
          for (const [ch, name, aliases] of group.emoji) {
            const entry = { ch, name, codes: [name, ...aliases.split(" ").filter(Boolean)], group: group.name };
            all.push(entry);
            for (const code of entry.codes) byCode.set(code, entry);
          }
        }
        data = { groups: raw.groups, all, byCode };
        return data;
      })
      .catch((e) => {
        loading = null;
        throw e;
      });
  }
  return loading;
}

export function emojiReady() {
  return data;
}

// ":thumbs_up:" and the like become the emoji; unknown codes stay as typed.
export function replaceShortcodes(text) {
  if (!data) return text;
  return text.replace(/:([a-z0-9_+-]{1,60}):/g, (all, code) => {
    const entry = data.byCode.get(code);
    return entry ? entry.ch : all;
  });
}

// Entries whose codes start with the query, then those containing it.
export function searchEmoji(query, limit = 8) {
  if (!data || !query) return [];
  const q = query.toLowerCase();
  const starts = [];
  const contains = [];
  for (const entry of data.all) {
    if (entry.codes.some((c) => c.startsWith(q))) starts.push(entry);
    else if (entry.codes.some((c) => c.includes(q))) contains.push(entry);
    if (starts.length >= limit) break;
  }
  return starts.concat(contains).slice(0, limit);
}

export function codeFor(entry, query) {
  return entry.codes.find((c) => query && c.startsWith(query)) || entry.name;
}

// Only emoji (at most three) and spaces: shown large.
const PICTURE = /^(?:\p{Extended_Pictographic}|\p{Regional_Indicator}|[\u200d\ufe0f\u20e3]|\p{Emoji_Modifier}|\s)+$/u;
export function isJumbo(text) {
  if (!text || !PICTURE.test(text)) return false;
  const count = (text.match(/\p{Extended_Pictographic}|\p{Regional_Indicator}{2}/gu) || []).length;
  return count > 0 && count <= 3;
}

// -- the picker ------------------------------------------------------------------

let open = null; // { panel, anchor, cleanup }

export function closePicker(refocus) {
  if (!open) return false;
  const { panel, anchor, cleanup } = open;
  open = null;
  cleanup();
  panel.remove();
  anchor.setAttribute("aria-expanded", "false");
  if (refocus && anchor.isConnected) anchor.focus();
  return true;
}

// onPick(emoji). quick: show the QUICK row first (for reactions).
export async function openPicker(anchor, onPick, { quick = false, label = "Emoji" } = {}) {
  const again = open && open.anchor === anchor;
  closePicker(false);
  if (again) return;
  const panel = h("div", { class: "picker", role: "dialog", "aria-label": label });
  (anchor.closest("dialog[open]") || document.body).append(panel);
  anchor.setAttribute("aria-expanded", "true");
  const onDown = (event) => {
    if (!panel.contains(event.target) && !anchor.contains(event.target)) closePicker(false);
  };
  document.addEventListener("pointerdown", onDown, true);
  open = { panel, anchor, cleanup: () => document.removeEventListener("pointerdown", onDown, true) };
  place(panel, anchor);

  const pick = (ch) => {
    closePicker(true);
    onPick(ch);
  };
  const button = (entry) => h("button", { type: "button", class: "emoji-btn", tabindex: "-1", "aria-label": entry.name.replace(/_/g, " "),
                                          onclick: () => pick(entry.ch) }, entry.ch);
  const quickRow = quick ? h("div", { class: "picker-quick", role: "group", "aria-label": "Frequent" },
    QUICK.map((ch) => h("button", { type: "button", class: "emoji-btn", tabindex: "-1", onclick: () => pick(ch) }, ch))) : null;
  const search = h("input", { type: "search", class: "picker-search", placeholder: "Search emoji", "aria-label": "Search emoji",
                              autocomplete: "off" });
  const tabs = h("div", { class: "picker-tabs", role: "group", "aria-label": "Groups" });
  const grid = h("div", { class: "picker-grid", role: "group", "aria-label": "Emoji" }, h("p", { class: "help" }, "Loading…"));
  panel.append(...[quickRow, search, tabs, grid].filter(Boolean));
  search.focus();

  let list;
  try {
    list = await loadEmoji();
  } catch {
    grid.replaceChildren(h("p", { class: "error" }, "The emoji list could not be loaded."));
    return;
  }
  if (!open || open.panel !== panel) return;
  const show = (entries, title) => {
    grid.replaceChildren(title ? h("p", { class: "picker-title" }, title) : null, ...entries.map(button));
    focusable();
  };
  const showGroup = (group) => {
    for (const t of tabs.children) t.setAttribute("aria-pressed", String(t.dataset.group === group.name));
    show(group.emoji.map(([ch, name]) => ({ ch, name })), group.name);
  };
  tabs.replaceChildren(...list.groups.map((group) => h("button", {
    type: "button", class: "picker-tab", "aria-label": group.name, "data-group": group.name, "aria-pressed": "false",
    onclick: () => { search.value = ""; showGroup(group); },
  }, group.icon)));
  showGroup(list.groups[0]);
  search.addEventListener("input", () => {
    const q = search.value.trim().toLowerCase().replace(/^:|:$/g, "").replace(/\s+/g, "_");
    if (!q) showGroup(list.groups[0]);
    else {
      const found = searchEmoji(q, 80);
      show(found, found.length ? null : "No emoji match");
    }
  });

  // Arrow keys move through the emoji; Tab moves between search, groups and grid.
  function buttons() {
    return Array.from(panel.querySelectorAll(".picker-quick .emoji-btn, .picker-grid .emoji-btn"));
  }
  function focusable() {
    const all = buttons();
    all.forEach((b, i) => b.setAttribute("tabindex", i === 0 ? "0" : "-1"));
  }
  panel.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      closePicker(true);
      return;
    }
    if (event.key === "Enter" && event.target === search) {
      event.preventDefault();
      const first = grid.querySelector(".emoji-btn");
      if (first) first.click();
      return;
    }
    const all = buttons();
    const index = all.indexOf(document.activeElement);
    if (index === -1 && event.key === "ArrowDown" && event.target === search && all.length) {
      event.preventDefault();
      all[0].focus();
      return;
    }
    if (index === -1) return;
    const columns = Math.max(1, Math.round(grid.clientWidth / (all[all.length - 1].offsetWidth || 36)));
    const moves = { ArrowRight: 1, ArrowLeft: -1, ArrowDown: columns, ArrowUp: -columns, Home: -index, End: all.length - 1 - index };
    if (!(event.key in moves)) return;
    event.preventDefault();
    const next = all[Math.min(Math.max(index + moves[event.key], 0), all.length - 1)];
    all.forEach((b) => b.setAttribute("tabindex", "-1"));
    next.setAttribute("tabindex", "0");
    next.focus();
  });
}

function place(panel, anchor) {
  const r = anchor.getBoundingClientRect();
  const p = panel.getBoundingClientRect();
  let top = r.top - p.height - 6;
  if (top < 8) top = Math.min(r.bottom + 6, window.innerHeight - p.height - 8);
  const left = Math.min(Math.max(8, r.left), window.innerWidth - p.width - 8);
  panel.style.transform = `translate(${Math.round(left)}px, ${Math.round(Math.max(8, top))}px)`;
}
