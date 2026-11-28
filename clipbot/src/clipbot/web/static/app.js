// Progressive enhancement only: every page works without this file.

// Confirm before destructive or disruptive actions, then show that the action is
// running and prevent double submits. Delegated, so forms added later (the
// "Clipping Now" panel refreshes itself) behave the same.
document.addEventListener("submit", (e) => {
  const f = e.target;
  if (!(f instanceof HTMLFormElement)) return;
  if (f.dataset.confirm && !confirm(f.dataset.confirm)) { e.preventDefault(); return; }
  const b = f.querySelector("button[data-busy]");
  if (!b) return;
  b.setAttribute("aria-busy", "true");
  b.textContent = b.dataset.busy;
  setTimeout(() => { b.disabled = true; }, 0);
});
document.querySelectorAll("a[data-busy-link]").forEach((a) => {
  a.addEventListener("click", () => { a.setAttribute("aria-busy", "true"); a.textContent = a.dataset.busyLink; });
});

// Warn before leaving the settings page with unsaved changes.
document.querySelectorAll("form[data-dirty-guard]").forEach((f) => {
  let dirty = false;
  f.addEventListener("input", () => { dirty = true; });
  f.addEventListener("submit", () => { dirty = false; });
  window.addEventListener("beforeunload", (e) => { if (dirty) { e.preventDefault(); e.returnValue = ""; } });
});

// Dates and times in the viewer's own locale.
const rel = new Intl.RelativeTimeFormat(undefined, { numeric: "auto", style: "short" });
const wkTime = new Intl.DateTimeFormat(undefined, { weekday: "short", hour: "2-digit", minute: "2-digit" });
const relative = (d) => {
  const s = (d - Date.now()) / 1000;
  const a = Math.abs(s);
  if (a < 90) return rel.format(Math.round(s), "second");
  if (a < 5400) return rel.format(Math.round(s / 60), "minute");
  if (a < 172800) return rel.format(Math.round(s / 3600), "hour");
  return rel.format(Math.round(s / 86400), "day");
};
const formatTimes = () => {
  document.querySelectorAll("time[data-fmt]").forEach((t) => {
    const d = new Date(t.getAttribute("datetime"));
    if (isNaN(d)) return;
    t.textContent = t.dataset.fmt === "relative" ? relative(d) : wkTime.format(d);
    t.title = d.toLocaleString();
  });
};
formatTimes();
setInterval(formatTimes, 30000);

// Keep the overview fresh: reload when the bot's state changes.
const status = document.querySelector("[data-poll]");
if (status) {
  let last = null;
  const check = async () => {
    try {
      const r = await fetch(status.dataset.poll, { credentials: "same-origin" });
      if (!r.ok) return;
      const s = await r.json();
      // Video stages are shown live in "Clipping Now"; reload only for what the
      // rest of the page shows: bot state and finished clips.
      const c = s.clips || {};
      const key = JSON.stringify([s.running, s.paused, c.qa_passed, c.scheduled, c.awaiting_approval, c.published]);
      const busy = document.activeElement && ["INPUT", "SELECT"].includes(document.activeElement.tagName);
      if (last !== null && key !== last && !busy) location.reload();
      last = key;
    } catch (_) { /* briefly offline */ }
  };
  check();
  setInterval(check, 10000);
}

// "Clipping Now": refresh the stage of each video every few seconds.
const jobs = document.querySelector("[data-progress]");
if (jobs) {
  const panel = jobs.closest("section");
  let last = jobs.innerHTML.trim();
  const refresh = async () => {
    if (document.hidden) return;
    try {
      const r = await fetch(jobs.dataset.progress, { credentials: "same-origin" });
      if (!r.ok) return;
      const html = (await r.text()).trim();
      if (html !== last) {
        last = html;
        jobs.innerHTML = html;
        markShowcases();
        formatTimes();
      }
      panel.hidden = html === "";
    } catch (_) { /* briefly offline */ }
  };
  setInterval(refresh, 3000);
}

// A showcase animates in once per finished round; after that it just shows.
function markShowcases() {
  document.querySelectorAll(".showcase[data-key]").forEach((el) => {
    const key = "showcase:" + el.dataset.key;
    let seen = false;
    try { seen = sessionStorage.getItem(key) === "1"; sessionStorage.setItem(key, "1"); } catch (_) {}
    if (seen) el.classList.add("seen");
  });
}
markShowcases();

// Hover (or keyboard focus) on a clip thumbnail plays it, muted.
const startPreview = (reel) => {
  const frame = reel.querySelector(".reel-frame");
  if (!frame || !reel.dataset.preview) return;
  let v = frame.querySelector("video");
  if (!v) {
    v = document.createElement("video");
    Object.assign(v, { muted: true, loop: true, playsInline: true, preload: "metadata" });
    v.src = reel.dataset.preview;
    frame.appendChild(v);
  }
  v.play().then(() => v.classList.add("playing")).catch(() => {});
};
const stopPreview = (reel) => {
  const v = reel.querySelector(".reel-frame video");
  if (v) { v.pause(); v.classList.remove("playing"); }
};
if (window.matchMedia("(hover: hover)").matches) {
  document.addEventListener("mouseover", (e) => {
    const r = e.target.closest && e.target.closest(".reel");
    if (r && !r.contains(e.relatedTarget)) startPreview(r);
  });
  document.addEventListener("mouseout", (e) => {
    const r = e.target.closest && e.target.closest(".reel");
    if (r && !r.contains(e.relatedTarget)) stopPreview(r);
  });
}
document.addEventListener("focusin", (e) => { const r = e.target.closest && e.target.closest(".reel"); if (r) startPreview(r); });
document.addEventListener("focusout", (e) => { const r = e.target.closest && e.target.closest(".reel"); if (r) stopPreview(r); });

// Clip cards: the thumbnail is a link to the video; with JS it plays in place.
document.addEventListener("click", (e) => {
  const a = e.target.closest && e.target.closest(".clip-play");
  if (!a || e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
  e.preventDefault();
  const v = document.createElement("video");
  Object.assign(v, { controls: true, autoplay: true, playsInline: true, src: a.dataset.video });
  v.setAttribute("aria-label", a.getAttribute("aria-label").replace(/^Play clip: /, "Clip: "));
  a.replaceWith(v);
  v.focus();
});

// Views update themselves every 30 seconds (Home and the clip cards), only while
// the tab is visible.
(() => {
  const net = document.querySelector('[data-live="net"]');
  if (!net && !document.querySelector("[data-views-for]")) return;
  const update = async () => {
    if (document.hidden) return;
    let data;
    try {
      const r = await fetch("/views.json", { cache: "no-store", headers: { Accept: "application/json" } });
      if (!r.ok) return;
      data = await r.json();
    } catch { return; }
    if (net && net.textContent !== data.net_text) {
      net.textContent = data.net_text;
      net.title = `${data.net} views`;
    }
    const read = document.querySelector('[data-live="read"]');
    if (read && data.read_at) {
      read.hidden = false;
      const t = read.querySelector("time");
      t.setAttribute("datetime", data.read_at);
    }
    document.querySelectorAll("[data-views-for]").forEach((el) => {
      const v = data.clips[el.dataset.viewsFor];
      if (v !== undefined && el.textContent !== v) el.textContent = v;
    });
    formatTimes();
  };
  setInterval(update, 30000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) update(); });
})();

// Panels that refresh themselves (the autoclipper's status), while visible.
document.querySelectorAll("[data-fragment]").forEach((box) => {
  let last = box.innerHTML.trim();
  const refresh = async () => {
    if (document.hidden) return;
    try {
      const r = await fetch(box.dataset.fragment, { credentials: "same-origin", cache: "no-store" });
      if (!r.ok) return;
      const html = (await r.text()).trim();
      if (html !== last) { last = html; box.innerHTML = html; formatTimes(); }
    } catch (_) { /* briefly offline */ }
  };
  setInterval(refresh, Number(box.dataset.every) || 10000);
});

// Chart tooltips: one per mark, on hover and keyboard focus. Values come from the
// mark's data-tip ("label|total|name~colour~value|..."); text set with textContent.
(() => {
  const tip = document.getElementById("tip");
  if (!tip) return;
  const fmt = new Intl.NumberFormat();
  const show = (el, x, y) => {
    const [label, total, ...rows] = el.dataset.tip.split("|");
    tip.replaceChildren();
    const v = document.createElement("b");
    v.textContent = fmt.format(Number(total));
    const l = document.createElement("span");
    l.className = "muted";
    l.textContent = label;
    tip.append(v, l);
    rows.forEach((r) => {
      const [name, colour, val] = r.split("~");
      const row = document.createElement("div");
      row.className = "row";
      const k = document.createElement("span");
      const key = document.createElement("i");
      key.style.background = colour;
      k.append(key, document.createTextNode(name));
      const n = document.createElement("span");
      n.textContent = fmt.format(Number(val));
      row.append(k, n);
      tip.append(row);
    });
    tip.hidden = false;
    const w = tip.offsetWidth, h = tip.offsetHeight;
    tip.style.left = Math.min(window.innerWidth - w - 8, Math.max(8, x + 12)) + "px";
    tip.style.top = Math.max(8, y - h - 12) + "px";
  };
  const hide = () => { tip.hidden = true; };
  document.querySelectorAll("[data-tip]").forEach((el) => {
    el.addEventListener("pointermove", (e) => show(el, e.clientX, e.clientY));
    el.addEventListener("pointerleave", hide);
    el.addEventListener("focus", () => { const r = el.getBoundingClientRect(); show(el, r.left + r.width / 2, r.top); });
    el.addEventListener("blur", hide);
  });
})();
