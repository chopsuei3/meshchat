// MeshChat UI (meshchat-server; modified version of MeshChat, GPLv3 + AREDN terms).
// Loaded as a blocking script in <head>: applies the saved theme before the
// first paint so the page never flashes the wrong one.
(function () {
  var root = document.documentElement;
  var query = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  var pref = "system";
  try { pref = localStorage.getItem("mc.theme") || "system"; } catch (e) { /* storage blocked */ }

  function apply() {
    var dark = pref === "dark" || (pref === "system" && !!query && query.matches);
    root.setAttribute("data-theme", dark ? "dark" : "light");
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", dark ? "#161a20" : "#ffffff");
  }

  window.mcSetTheme = function (value) {
    pref = value;
    try { localStorage.setItem("mc.theme", value); } catch (e) { /* storage blocked */ }
    apply();
  };
  window.mcThemePref = function () { return pref; };
  if (query) {
    if (query.addEventListener) query.addEventListener("change", apply);
    else if (query.addListener) query.addListener(apply);
  }
  apply();
})();
