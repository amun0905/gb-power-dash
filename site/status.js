// Shows a short notice while a history backfill is running: the regular data updates wait until it has finished.
// The backfill writes web/backfill.json when it starts and clears it when it ends (see gbdash backfill).
(() => {
  const cfg = window.GBDASH_CONFIG || {};
  const base = (cfg.DATA_URL || "").replace(/overview\.json.*$/, "");
  if (!base) return;
  const MAX_AGE_H = 7;   // a backfill job is stopped by GitHub after about 6 hours; ignore flags older than that
  async function check() {
    let el = document.getElementById("paused-note");
    try {
      const r = await fetch(`${base}backfill.json?t=${Date.now()}`, { cache: "no-store" });
      const f = r.ok ? await r.json() : null;
      const started = f && f.started ? Date.parse(f.started) : NaN;
      const on = f && f.running && Date.now() - started < MAX_AGE_H * 3600e3;
      if (!on) { if (el) el.remove(); return; }
      if (!el) {
        el = document.createElement("div");
        el.id = "paused-note"; el.className = "paused-note"; el.setAttribute("role", "status");
        const banner = document.getElementById("banner");
        (banner ? banner.parentNode : document.body).insertBefore(el, banner ? banner.nextSibling : document.body.firstChild);
      }
      const at = new Date(started).toLocaleTimeString("en-GB", { timeZone: "Europe/London", hour: "2-digit", minute: "2-digit" });
      el.textContent = `Data updates are paused while historical data is being loaded (started ${at} UK time). ` +
                       "The figures shown are the latest before that and will catch up automatically when it finishes.";
    } catch (e) { /* no notice if the flag can't be read */ }
  }
  check();
  setInterval(check, 5 * 60e3);
})();
