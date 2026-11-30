// MeshChat UI (meshchat-server; modified version of MeshChat, GPLv3 + AREDN terms).
// A small menu that opens next to the button that asked for it: arrow keys
// move through it, Esc or a click elsewhere closes it and focus goes back.

import { h } from "./util.js";

let open = null; // { menu, anchor, cleanup }

// items: [{ label, onSelect, danger }] (null entries are skipped)
export function openMenu(anchor, items, label) {
  const wasOpen = open && open.anchor === anchor;
  closeMenu(false);
  if (wasOpen) return;
  const buttons = items.filter(Boolean).map((item) => h("button", {
    type: "button", role: "menuitem", class: item.danger ? "danger" : "", tabindex: "-1",
    onclick: () => {
      closeMenu(true);
      item.onSelect();
    },
  }, item.label));
  const menu = h("div", { class: "menu", role: "menu", "aria-label": label }, buttons);
  (anchor.closest("dialog[open]") || document.body).append(menu);
  const r = anchor.getBoundingClientRect();
  const m = menu.getBoundingClientRect();
  let top = r.bottom + 4;
  if (top + m.height > window.innerHeight - 8) top = Math.max(8, r.top - m.height - 4);
  const left = Math.min(Math.max(8, r.left), window.innerWidth - m.width - 8);
  menu.style.transform = `translate(${Math.round(left)}px, ${Math.round(top)}px)`;
  anchor.setAttribute("aria-expanded", "true");

  const onKey = (event) => {
    const index = buttons.indexOf(document.activeElement);
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const step = event.key === "ArrowDown" ? 1 : -1;
      buttons[(index + step + buttons.length) % buttons.length].focus();
    } else if (event.key === "Home" || event.key === "End") {
      event.preventDefault();
      buttons[event.key === "Home" ? 0 : buttons.length - 1].focus();
    } else if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      closeMenu(true);
    } else if (event.key === "Tab") {
      closeMenu(false);
    }
  };
  const onDown = (event) => {
    if (!menu.contains(event.target) && !anchor.contains(event.target)) closeMenu(false);
  };
  menu.addEventListener("keydown", onKey);
  document.addEventListener("pointerdown", onDown, true);
  open = { menu, anchor, cleanup: () => document.removeEventListener("pointerdown", onDown, true) };
  buttons[0].focus();
}

export function closeMenu(refocus) {
  if (!open) return false;
  const { menu, anchor, cleanup } = open;
  open = null;
  cleanup();
  menu.remove();
  anchor.setAttribute("aria-expanded", "false");
  if (refocus && anchor.isConnected) anchor.focus();
  return true;
}
