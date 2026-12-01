// MeshChat UI (meshchat-server; modified version of MeshChat, GPLv3 + AREDN terms).
// Short tooltips: any element with data-tip (or data-tip-fn, filled in by a
// function at show time) gets one on mouse hover and on keyboard focus,
// including focus on a control inside it. Esc hides it, and the pointer can
// move onto it without it vanishing (WCAG 1.4.13).

const SELECTOR = "[data-tip], [data-tip-fn]";
let tip = null;
let shownFor = null;
let describedBy = null; // [element, previous aria-describedby]
let hideTimer = null;
let textFns = {};

export function initTips(fns) {
  textFns = fns || {};
  tip = document.getElementById("tip");
  document.addEventListener("pointerover", (event) => {
    if (event.pointerType === "touch") return;
    const target = event.target.closest(SELECTOR);
    if (target && target !== shownFor) show(target, target);
    else if (target) clearTimeout(hideTimer);
  });
  document.addEventListener("pointerout", (event) => {
    const target = event.target.closest(SELECTOR);
    if (target && target === shownFor && !target.contains(event.relatedTarget) && !tip.contains(event.relatedTarget)) {
      hideSoon();
    }
  });
  tip.addEventListener("pointerover", () => clearTimeout(hideTimer));
  tip.addEventListener("pointerleave", hideSoon);
  document.addEventListener("focusin", (event) => {
    const target = event.target.closest(SELECTOR);
    if (target && event.target.matches(":focus-visible")) show(target, event.target);
    else hide();
  });
  document.addEventListener("focusout", () => hide());
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && shownFor) {
      hide();
      event.stopPropagation();
    }
  }, true);
  // Only a scroll that moves the element away hides its tip (new messages
  // scrolling the list must not close a tip on the composer).
  document.addEventListener("scroll", (event) => {
    const area = event.target === document ? document.documentElement : event.target;
    if (shownFor && area.contains && area.contains(shownFor)) hide();
  }, true);
  document.addEventListener("pointerdown", () => hide(), true);
}

function textFor(target) {
  if (target.dataset.tipFn) {
    const fn = textFns[target.dataset.tipFn];
    return fn ? fn(target) : "";
  }
  return target.dataset.tip || "";
}

function show(target, anchor) {
  const text = textFor(target);
  if (!text) return;
  clearTimeout(hideTimer);
  // A modal dialog sits in the top layer: the tip has to be inside it to show.
  const host = target.closest("dialog[open]") || document.body;
  if (tip.parentNode !== host) host.append(tip);
  tip.textContent = text;
  tip.hidden = false;
  shownFor = target;
  place(anchor);
  if (anchor === document.activeElement) {
    restoreDescription();
    describedBy = [anchor, anchor.getAttribute("aria-describedby")];
    anchor.setAttribute("aria-describedby", ((describedBy[1] || "") + " tip").trim());
  }
}

function place(anchor) {
  const r = anchor.getBoundingClientRect();
  tip.style.transform = "translate(0, 0)";
  const t = tip.getBoundingClientRect();
  let top = r.bottom + 6;
  if (top + t.height > window.innerHeight - 4) top = Math.max(4, r.top - t.height - 6);
  const left = Math.min(Math.max(4, r.left + r.width / 2 - t.width / 2), window.innerWidth - t.width - 4);
  tip.style.transform = `translate(${Math.round(left)}px, ${Math.round(top)}px)`;
}

function restoreDescription() {
  if (!describedBy) return;
  const [el, previous] = describedBy;
  if (previous) el.setAttribute("aria-describedby", previous);
  else el.removeAttribute("aria-describedby");
  describedBy = null;
}

function hideSoon() {
  clearTimeout(hideTimer);
  hideTimer = setTimeout(hide, 150);
}

export function hide() {
  clearTimeout(hideTimer);
  if (tip) tip.hidden = true;
  shownFor = null;
  restoreDescription();
}
