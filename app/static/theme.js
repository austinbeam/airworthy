// Light, dark, or whatever this device uses. Loaded in <head> without defer, so a page never flashes the wrong color.
// Put <div class="theme" data-theme-pick></div> where the three buttons go, or name a place to add them: data-into=".top".
// The choice is a cookie. <script src="theme.js" data-domain="example.com"> shares it with every site under that domain,
// and with the person's other devices when the site answers GET and PUT at /_theme with their saved word.
(() => {
  "use strict";
  const root = document.documentElement, { domain = "", into } = document.currentScript.dataset;
  const shared = domain && ("." + location.hostname).endsWith("." + domain);
  const LOOKS = {
    system: ["Match this device", "M4 5h16v11H4zM9 20h6M12 16v4"],
    light: ["Light", "M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8zM12 2v2M12 20v2M2 12h2M20 12h2M4.900 4.900l1.400 1.400M17.700 17.700l1.400 1.400M4.900 19.100l1.400-1.400M17.700 6.300l1.400-1.400"],
    dark: ["Dark", "M20 14.500A8.500 8.500 0 0 1 9.500 4a8.500 8.500 0 1 0 10.500 10.500z"],
  };
  const cookie = name => document.cookie.split("; ").find(c => c.startsWith(name + "="))?.slice(name.length + 1);
  const keep = (name, value, age = 34560000) => document.cookie = `${name}=${value}; path=/; max-age=${age}; samesite=lax${shared ? "; domain=" + domain : ""}${location.protocol === "https:" ? "; secure" : ""}`;
  const chosen = () => Object.hasOwn(LOOKS, cookie("theme") || "") ? cookie("theme") : "system";

  function show() {
    const look = chosen();
    if (look === "system") delete root.dataset.theme; else root.dataset.theme = look;
    // The browser's own bar: <meta name="theme-color" media="(prefers-color-scheme: dark)">, one for each.
    document.querySelectorAll('meta[name="theme-color"][media]').forEach(m => {
      m.dataset.scheme ||= m.media.includes("dark") ? "dark" : "light";
      m.media = look === "system" ? `(prefers-color-scheme: ${m.dataset.scheme})` : m.dataset.scheme === look ? "all" : "not all";
    });
    document.querySelectorAll("[data-theme-pick] button").forEach(b => b.setAttribute("aria-pressed", b.value === look));
  }

  // "theme_new" marks a choice the account hasn't got yet, so a failed save is sent again instead of undone.
  let clicks = 0;
  async function save() {
    const at = clicks, r = await fetch("/_theme", { method: "PUT", body: chosen(), keepalive: true });
    if (r.ok && at === clicks) keep("theme_new", "", 0);
  }
  async function sync() {
    if (!shared) return;
    try {
      if (cookie("theme_new")) return await save();
      const at = clicks, r = await fetch("/_theme", { cache: "no-store" }), look = r.ok ? (await r.text()).trim() : "";
      if (at === clicks && Object.hasOwn(LOOKS, look) && look !== cookie("theme")) { keep("theme", look); show(); }
    } catch { /* offline or signed out: the cookie still works */ }
  }
  function pick(look) {
    clicks++; keep("theme", look); show();
    if (shared) { keep("theme_new", 1); save().catch(() => {}); }
  }

  show();
  document.addEventListener("DOMContentLoaded", () => {
    const place = into && !document.querySelector("[data-theme-pick]") && document.querySelector(into);
    if (place) { const box = document.createElement("div"); box.className = "theme"; box.dataset.themePick = ""; place.append(box); }
    document.querySelectorAll("[data-theme-pick]").forEach(box => {
      box.setAttribute("role", "group"); box.setAttribute("aria-label", "Color theme");
      for (const [look, [label, path]] of Object.entries(LOOKS)) {
        const b = document.createElement("button"), s = document.createElementNS("http://www.w3.org/2000/svg", "svg"), p = document.createElementNS(s.namespaceURI, "path");
        b.type = "button"; b.value = look; b.title = label; b.setAttribute("aria-label", label); b.onclick = () => pick(look);
        s.setAttribute("viewBox", "0 0 24 24"); s.setAttribute("aria-hidden", "true"); p.setAttribute("d", path); s.append(p); b.append(s); box.append(b);
      }
    });
    show(); sync();
  });
  // A choice made in another tab, app or device shows when this page is looked at again.
  document.addEventListener("visibilitychange", () => { if (!document.hidden) { show(); sync(); } });
  addEventListener("pageshow", e => { if (e.persisted) { show(); sync(); } });
})();
