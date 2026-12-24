// Shared by balancing.html (market cards) and units.html (units, parties, unit explorer).
// Each part only runs when its cards are on the page.
(() => {
  const cfg = window.GBDASH_CONFIG || {};
  const params = new URLSearchParams(location.search);
  const BASE = params.get("bm") || cfg.BM_URL || (cfg.DATA_URL || "").replace(/overview\.json.*$/, "") + "bm/";
  const TZ = "Europe/London";
  const TECH_VAR = { "Gas": "--fuel-gas", "Wind": "--fuel-wind", "Pumped storage": "--fuel-ps", "Other": "--fuel-other",
                     "Interconnector": "--fuel-imports", "Biomass": "--fuel-biomass", "Battery": "--fuel-nuclear", "Hydro": "--fuel-hydro",
                     "Non-BM (DISBSAD)": "--non-bm", "None": "--no-setter" };
  const F = { SO: 1, CADL: 2, STOR: 4, REPRICED: 8, PAR: 16, TAGGED: 32 };

  let S = null, DAY = null, STACK = null, SPI = -1, SIDE = null, MEASURE = "volume", NDAYS = 30, TOPD = "7";
  const cache = {};
  const charts = {};
  const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
  const num = (v, d = 0) => v == null || Number.isNaN(v) ? "–" : Number(v).toLocaleString("en-GB", { minimumFractionDigits: d, maximumFractionDigits: d });
  const gbp = (v, d = 0) => v == null ? "–" : (v < 0 ? "−£" : "£") + num(Math.abs(v), d);
  const fmtHM = new Intl.DateTimeFormat("en-GB", { timeZone: TZ, hour: "2-digit", minute: "2-digit" });
  const fmtDay = (d) => new Intl.DateTimeFormat("en-GB", { weekday: "short", day: "2-digit", month: "short", timeZone: "UTC" }).format(new Date(d + "T12:00Z"));
  const colorOf = (t) => css(TECH_VAR[t] || "--non-bm");
  // this script serves two pages: balancing.html (market cards) and units.html (units, parties, explorer)
  const el = (id) => document.getElementById(id);
  const IS_MARKET = !!el("c-stack"), IS_UNITS = !!el("unit-explorer");
  const NOOP = { setOption() {}, resize() {} };
  const mkChart = (id) => el(id) ? echarts.init(el(id)) : NOOP;
  const link = (cs) => { const real = cs.filter((c) => c !== NOOP); if (real.length > 1) echarts.connect(real); };

  async function getJson(url) {
    const res = await fetch(`${url}${url.includes("?") ? "&" : "?"}t=${Date.now()}`, { cache: "no-store" });
    if (!res.ok) throw new Error(`HTTP ${res.status} for ${url}`);
    return res.json();
  }

  // ---------- KPIs (last complete settlement day) ----------
  function setterTile(i) {
    const c = S.price_setter_counts || {};
    const tot = Object.values(c).reduce((s, a) => s + (a[i] || 0), 0);
    const top = Object.entries(c).filter(([k]) => k !== "None").sort((a, b) => (b[1][i] || 0) - (a[1][i] || 0))[0];
    if (!tot || !top) return ["Main price setter", "–", "", fmtDay(S.dates[i])];
    return ["Main price setter", top[0].replace(" (DISBSAD)", ""), "", `${num(100 * top[1][i] / tot, 0)}% of periods`];
  }
  function drawKpis() {
    const i = S.dates.length - 2; if (i < 0) return;
    const sum = (o) => Object.values(o).reduce((s, a) => s + (a[i] || 0), 0);
    const vO = sum(S.volume.offer), vB = sum(S.volume.bid), cO = sum(S.cash.offer), cB = sum(S.cash.bid);
    const windBid = S.volume.bid["Wind"] ? S.volume.bid["Wind"][i] : 0, gasOffer = S.volume.offer["Gas"] ? S.volume.offer["Gas"][i] : 0;
    const tiles = [
      ["Offers accepted", num(vO / 1000, 1), "GWh", fmtDay(S.dates[i])],
      ["Bids accepted", num(Math.abs(vB) / 1000, 1), "GWh", fmtDay(S.dates[i])],
      ["Offer cashflow", gbp(cO / 1e6, 1) + "m", "", "Paid to units"],
      setterTile(i),
      ["Wind turned down", num(Math.abs(windBid) / 1000, 1), "GWh", "Accepted wind bids"],
      ["Gas turned up", num(gasOffer / 1000, 1), "GWh", "Accepted gas offers"],
    ];
    document.getElementById("kpis").innerHTML = tiles.map(([l, v, u, s]) =>
      `<div class="kpi"><div class="label">${l}</div><div class="value">${v}<small>${u}</small></div><div class="sub">${s}</div></div>`).join("");
  }

  // ---------- price stack ----------
  function fillDays() {
    const sel = document.getElementById("day");
    sel.innerHTML = S.stack_dates.slice().reverse().map((d) => `<option value="${d}">${fmtDay(d)}</option>`).join("");
    if (!DAY || !S.stack_dates.includes(DAY)) DAY = S.stack_dates[S.stack_dates.length - 1];
    sel.value = DAY;
  }
  async function loadDay(day, keepSp) {
    const wasLast = STACK && STACK.date === day && SPI === STACK.periods.length - 1;  // follow the newest period
    DAY = day;
    STACK = cache[day] || (cache[day] = await getJson(`${BASE}stack/${day}.json`));
    const sel = document.getElementById("sp");
    sel.innerHTML = STACK.periods.map((p, i) => `<option value="${i}">SP ${p.sp} · ${fmtHM.format(p.t)}–${fmtHM.format(p.t + 30 * 60e3)}</option>`).join("");
    if (!keepSp || wasLast || SPI < 0 || SPI >= STACK.periods.length) SPI = STACK.periods.length - 1;
    sel.value = String(SPI);
    SIDE = null;
    drawStack();
  }
  function drawStack() {
    if (!STACK || SPI < 0) return;
    const p = STACK.periods[SPI];
    const auto = p.niv == null ? "offer" : (p.niv >= 0 ? "offer" : "bid");
    const side = SIDE || auto;
    document.querySelectorAll("#side button").forEach((b) => b.setAttribute("aria-pressed", b.dataset.side === side));
    const rows = p[side] || [];
    let x = 0;
    const data = rows.map(([price, vol, flags, id, tech]) => { const item = [x, x + vol, price, tech, flags, id, vol]; x += vol; return item; });
    const used = rows.filter((r) => !(r[2] & F.TAGGED)).reduce((s, r) => s + r[1], 0);
    const par = rows.find((r) => r[2] & F.PAR);
    const short = p.niv != null && p.niv >= 0;
    document.getElementById("stack-info").innerHTML =
      `System price <b>${p.price == null ? "–" : gbp(p.price, 2)}/MWh</b> · NIV <b>${num(p.niv, 0)} MWh</b> (system ${p.niv == null ? "–" : short ? "short: offers set the price" : "long: bids set the price"}) · ` +
      `${rows.length} accepted ${side}s, ${num(x, 0)} MWh, of which ${num(used, 0)} MWh counted towards the price` +
      (par ? ` · price set by <b>${par[3]}</b> (${par[4]}) at ${gbp(par[0], 2)}` : "");
    const techs = [...new Set(rows.map((r) => r[4]))];
    const order = [...S.techs, "Non-BM (DISBSAD)"].filter((t) => techs.includes(t));
    document.getElementById("stack-legend").innerHTML = order.map((t) => `<span><span class="sw" style="background:${colorOf(t)}"></span>${t}</span>`).join("") +
      `<span><span class="sw faded" style="background:${css("--text-secondary")}"></span>tagged out</span>` +
      `<span><span class="sw outlined"></span>set the price</span>`;

    const surf = css("--surface-1"), ink = css("--text-primary");
    const o = {
      animation: false,
      textStyle: { fontFamily: "system-ui, -apple-system, Segoe UI, Roboto, sans-serif", color: css("--text-secondary") },
      grid: { left: 60, right: 20, top: 16, bottom: 40 },
      xAxis: { type: "value", min: 0, max: Math.max(Math.ceil(x), 1), name: "cumulative MWh", nameLocation: "middle", nameGap: 26,
               nameTextStyle: { color: css("--text-muted"), fontSize: 11 },
               axisLabel: { color: css("--text-muted"), fontSize: 11, formatter: (v) => num(v, 0), showMaxLabel: false },
               splitLine: { show: false }, axisLine: { lineStyle: { color: css("--grid") } } },
      yAxis: { type: "value", scale: true, axisLabel: { color: css("--text-muted"), fontSize: 11, formatter: (v) => "£" + v },
               splitLine: { lineStyle: { color: css("--grid") } } },
      tooltip: { trigger: "item", transitionDuration: 0, confine: true, backgroundColor: surf, borderColor: css("--border"),
                 textStyle: { color: ink, fontSize: 12 },
                 formatter: (it) => {
                   if (it.seriesType !== "custom") return "";
                   const [, , price, tech, flags, id, vol] = it.value;
                   const tags = [flags & F.SO ? "system-flagged" : "energy", flags & F.CADL ? "short-duration (CADL)" : null,
                                 flags & F.STOR ? "STOR" : null, flags & F.REPRICED ? "repriced" : null,
                                 flags & F.TAGGED ? "tagged out" : "counted in price", flags & F.PAR ? "<b>set the price</b>" : null].filter(Boolean);
                   return `<b>${id}</b> · ${tech}<br>${gbp(price, 2)}/MWh · ${num(vol, 1)} MWh<br><span style="color:${css("--text-secondary")}">${tags.join(" · ")}</span>`;
                 } },
      series: [{
        type: "custom", data, encode: { x: [0, 1], y: 2 },
        renderItem: (params, api) => {
          const x0 = api.value(0), x1 = api.value(1), price = api.value(2), flags = api.value(4);
          const a = api.coord([x0, 0]), b = api.coord([x1, price]);
          const rect = { x: a[0], y: Math.min(a[1], b[1]), width: Math.max(b[0] - a[0], 0.6), height: Math.abs(b[1] - a[1]) };
          const isPar = flags & F.PAR;
          return { type: "rect", shape: rect,
                   style: { fill: colorOf(api.value(3)), opacity: flags & F.TAGGED ? 0.3 : 1,
                            stroke: isPar ? ink : surf, lineWidth: isPar ? 2 : (rect.width > 3 ? 0.5 : 0) } };
        },
        markLine: p.price == null ? undefined : { silent: true, symbol: "none", data: [{ yAxis: p.price }],
          lineStyle: { color: ink, width: 1.5, type: "dashed" },
          label: { formatter: `System price ${gbp(p.price, 2)}`, position: "insideEndTop", color: ink, fontSize: 11 } },
      }],
    };
    charts.stack.setOption(o, true);
    setTable("stack", ["#", "Unit / action", "Technology", "£/MWh", "MWh", "Flags"],
      rows.map((r, i) => [i + 1, r[3], r[4], num(r[0], 2), num(r[1], 2),
        [r[2] & F.SO ? "SO" : "", r[2] & F.CADL ? "CADL" : "", r[2] & F.STOR ? "STOR" : "", r[2] & F.REPRICED ? "repriced" : "",
         r[2] & F.TAGGED ? "tagged out" : "", r[2] & F.PAR ? "PRICE-SETTING" : ""].filter(Boolean).join(" ")]));
  }

  // ---------- price setters ----------
  let PS = null, SS = "all", SRANGE = "30";
  const fmtUkDay = new Intl.DateTimeFormat("en-CA", { timeZone: TZ, year: "numeric", month: "2-digit", day: "2-digit" });
  const fmtUkHour = new Intl.DateTimeFormat("en-GB", { timeZone: TZ, hour: "2-digit", hourCycle: "h23" });
  async function loadSetters() {
    const d = await getJson(`${BASE}price_setters.json`);
    const names = [...d.cats];
    PS = { order: [...names, d.none], rows: d.rows.map(([hh, c, side, price]) => {
      const t = hh * 1800e3;
      return { day: fmtUkDay.format(t), hour: +fmtUkHour.format(t), cat: c >= 0 ? names[c] : d.none, side, price };
    }) };
  }
  function weekOf(day) {                      // Monday of that week, as YYYY-MM-DD
    const d = new Date(day + "T12:00Z"); d.setUTCDate(d.getUTCDate() - ((d.getUTCDay() + 6) % 7));
    return d.toISOString().slice(0, 10);
  }
  function drawSetters() {
    if (!PS || !PS.rows.length) return;
    // every calendar day, so a stretch with no data shows as a gap rather than a straight line across it
    const have = [...new Set(PS.rows.map((r) => r.day))].sort(), days = [];
    for (let d = have[0]; d <= have[have.length - 1]; d = addDay(d, 1)) days.push(d);
    const keepDays = SRANGE === "all" ? days : days.slice(-(+SRANGE));
    const keep = new Set(keepDays);
    const rows = PS.rows.filter((r) => keep.has(r.day) && (SS === "all" || (SS === "offer" ? r.side === 1 : r.side === -1)));
    const weekly = keepDays.length > 92;
    const keyOf = weekly ? (r) => weekOf(r.day) : (r) => r.day;
    const buckets = [...new Set(keepDays.map((d) => weekly ? weekOf(d) : d))];
    const cats = PS.order.filter((c) => rows.some((r) => r.cat === c));
    const agg = (keys, kf) => {
      const m = new Map(keys.map((k) => [k, { n: 0, by: {} }]));
      rows.forEach((r) => { const b = m.get(kf(r)); if (!b) return; b.n++;
        const e = b.by[r.cat] || (b.by[r.cat] = { n: 0, sum: 0, np: 0 }); e.n++; if (r.price != null) { e.sum += r.price; e.np++; } });
      return m;
    };
    const byTime = agg(buckets, keyOf), hours = [...Array(24).keys()], byHour = agg(hours, (r) => r.hour);
    document.getElementById("setter-time-title").textContent = weekly ? "By week (week starting)" : "By day";
    document.getElementById("setter-unit").textContent = `share of settlement periods${SS === "offer" ? " · system short" : SS === "bid" ? " · system long" : ""}`;
    document.getElementById("setter-legend").innerHTML = cats.map((c) => `<span><span class="sw" style="background:${colorOf(c)}"></span>${c}</span>`).join("");

    const tip = (title, b) => {
      const lines = cats.filter((c) => b.by[c]).sort((x, y) => b.by[y].n - b.by[x].n).map((c) => { const e = b.by[c];
        return `<tr><td><span class="sw" style="background:${colorOf(c)}"></span>${c}</td><td style="text-align:right;padding-left:12px">${num(100 * e.n / b.n, 0)}%</td>` +
               `<td style="text-align:right;padding-left:12px">${e.n}</td><td style="text-align:right;padding-left:12px">${e.np ? gbp(e.sum / e.np, 0) : "–"}</td></tr>`; }).join("");
      return `<b>${title}</b> · ${b.n} periods<table style="font-size:12px;margin-top:4px"><tr><td></td><td style="text-align:right;padding-left:12px">Share</td>` +
             `<td style="text-align:right;padding-left:12px">SPs</td><td style="text-align:right;padding-left:12px">Avg price</td></tr>${lines}</table>`;
    };
    const opt = (labels, map, keys, titleOf) => ({
      animation: false,
      textStyle: { fontFamily: "system-ui, -apple-system, Segoe UI, Roboto, sans-serif", color: css("--text-secondary") },
      grid: { left: 44, right: 8, top: 10, bottom: 28 },
      xAxis: { type: "category", data: labels, axisTick: { show: false }, axisLine: { lineStyle: { color: css("--grid") } },
               axisLabel: { color: css("--text-muted"), fontSize: 11, hideOverlap: true } },
      yAxis: { type: "value", min: 0, max: 100, interval: 25, axisLabel: { color: css("--text-muted"), fontSize: 11, formatter: (v) => v + "%" },
               splitLine: { lineStyle: { color: css("--grid") } } },
      tooltip: { trigger: "axis", transitionDuration: 0, confine: true, axisPointer: { type: "shadow" },
                 backgroundColor: css("--surface-1"), borderColor: css("--border"), textStyle: { color: css("--text-primary"), fontSize: 12 },
                 formatter: (ps) => { const k = keys[ps[0].dataIndex], b = map.get(k); return b && b.n ? tip(titleOf(k), b) : ""; } },
      series: cats.map((c) => ({ name: c, type: "bar", stack: "s", barCategoryGap: "18%",
        itemStyle: { color: colorOf(c), borderColor: css("--surface-1"), borderWidth: 1 },
        data: keys.map((k) => { const b = map.get(k); return b.n ? 100 * ((b.by[c] || {}).n || 0) / b.n : null; }) })),
    });
    charts.setter.setOption(opt(buckets.map(fmtDay), byTime, buckets, (k) => (weekly ? "Week of " : "") + fmtDay(k)), true);
    charts.setterHour.setOption(opt(hours.map((h) => String(h).padStart(2, "0")), byHour, hours,
      (h) => `${String(h).padStart(2, "0")}:00–${String(h + 1).padStart(2, "0")}:00`), true);
    setTable("setter", [weekly ? "Week starting" : "Day", "Periods", ...cats.map((c) => `${c} %`)],
      buckets.map((k) => { const b = byTime.get(k); return [fmtDay(k), b.n, ...cats.map((c) => b.n ? num(100 * ((b.by[c] || {}).n || 0) / b.n, 0) : "–")]; }));
  }

  // ---------- daily by technology ----------
  function drawDaily() {
    const n = S.dates.length, i0 = Math.max(0, n - NDAYS);
    const dates = S.dates.slice(i0);
    const src = S[MEASURE], scale = MEASURE === "volume" ? 1 / 1000 : 1 / 1e6;
    const unit = MEASURE === "volume" ? " GWh" : "m";
    document.getElementById("daily-title").textContent = MEASURE === "volume" ? "Accepted volumes by technology" : "Indicative cashflows by technology";
    document.getElementById("daily-unit").textContent = MEASURE === "volume" ? "GWh per day · offers up, bids down" : "£m per day · offers and bids";
    const series = [];
    S.techs.forEach((t) => {
      const c = colorOf(t);
      ["offer", "bid"].forEach((side) => series.push({
        name: t, type: "bar", stack: "day", barMaxWidth: 26, itemStyle: { color: c, borderWidth: 0 },
        data: src[side][t].slice(i0).map((v) => v == null ? null : v * scale) }));
    });
    const o = {
      animation: false,
      textStyle: { fontFamily: "system-ui, -apple-system, Segoe UI, Roboto, sans-serif", color: css("--text-secondary") },
      grid: { left: 56, right: 16, top: 36, bottom: 28 },
      legend: { top: 0, left: 0, icon: "roundRect", itemWidth: 10, itemHeight: 10, itemGap: 12, data: S.techs,
                textStyle: { color: css("--text-secondary"), fontSize: 12 } },
      xAxis: { type: "category", data: dates.map(fmtDay), axisTick: { show: false }, axisLine: { lineStyle: { color: css("--grid") } },
               axisLabel: { color: css("--text-muted"), fontSize: 11, hideOverlap: true } },
      yAxis: { type: "value", axisLabel: { color: css("--text-muted"), fontSize: 11, formatter: (v) => MEASURE === "volume" ? v : "£" + v + "m" },
               splitLine: { lineStyle: { color: css("--grid") } } },
      tooltip: { trigger: "axis", transitionDuration: 0, confine: true, axisPointer: { type: "shadow" },
                 backgroundColor: css("--surface-1"), borderColor: css("--border"), textStyle: { color: css("--text-primary"), fontSize: 12 },
                 formatter: (ps) => {
                   const by = {}; ps.forEach((p) => { by[p.seriesName] = by[p.seriesName] || { c: p.color, o: 0, b: 0 };
                     if (p.seriesIndex % 2 === 0) by[p.seriesName].o = p.value || 0; else by[p.seriesName].b = p.value || 0; });
                   const fmt = (v) => MEASURE === "volume" ? num(v, 1) + unit : gbp(v, 2) + unit;
                   const rows = Object.entries(by).filter(([, v]) => v.o || v.b).map(([k, v]) =>
                     `<tr><td><span class="sw" style="background:${v.c}"></span>${k}</td><td style="text-align:right;padding-left:12px">${fmt(v.o)}</td><td style="text-align:right;padding-left:12px">${fmt(v.b)}</td></tr>`).join("");
                   return `<b>${ps[0].axisValue}</b><table style="font-size:12px;margin-top:4px"><tr><td></td><td style="text-align:right;padding-left:12px">Offers</td><td style="text-align:right;padding-left:12px">Bids</td></tr>${rows}</table>`;
                 } },
      series,
    };
    charts.daily.setOption(o, true);
    setTable("daily", ["Day", ...S.techs.flatMap((t) => [`${t} offers`, `${t} bids`])],
      dates.map((d, k) => [fmtDay(d), ...S.techs.flatMap((t) => [src.offer[t][i0 + k], src.bid[t][i0 + k]].map((v) => num(v * scale, 2)))]));
  }

  // ---------- rankings ----------
  function drawTop() {
    const T = S.top[TOPD];
    const k = (v) => v == null ? "–" : gbp(v / 1000, 0) + "k";
    const head = (first, extra) => `<thead><tr><th class="l">${first}</th>${extra}<th>Offers MWh</th><th>Bids MWh</th><th>Offers £k</th><th>Bids £k</th></tr></thead>`;
    document.getElementById("t-units").innerHTML = `<table class="rank">${head("Unit", '<th class="l">Lead party</th><th class="l">Technology</th>')}<tbody>${
      T.units.map((u) => `<tr class="pick" data-unit="${u.name}" title="Open in the unit explorer"><td class="l">${u.name}</td><td class="l">${u.party || ""}</td><td class="l"><span class="sw" style="background:${colorOf(u.tech)}"></span>${u.tech}</td>
        <td>${num(u.offerMWh)}</td><td>${num(u.bidMWh)}</td><td>${k(u.offerCash)}</td><td>${k(u.bidCash)}</td></tr>`).join("")}</tbody></table>`;
    document.getElementById("t-parties").innerHTML = `<table class="rank">${head("Lead party", "")}<tbody>${
      T.parties.map((u) => `<tr class="pick" data-party="${(u.name || "").replace(/"/g, "&quot;")}" title="List this party's units in the unit explorer"><td class="l">${u.name || "(unknown)"}</td>
        <td>${num(u.offerMWh)}</td><td>${num(u.bidMWh)}</td><td>${k(u.offerCash)}</td><td>${k(u.bidCash)}</td></tr>`).join("")}</tbody></table>`;
    document.getElementById("units-unit").textContent = document.getElementById("parties-unit").textContent = `last ${TOPD} days`;
  }

  // ---------- unit explorer (fetched live from Elexon) ----------
  const API = "https://data.elexon.co.uk/bmrs/api/v1";
  let UNITS = null, UID = null, UDAY = null, UDATA = null, ureq = 0;
  const uMap = new Map();
  const iso = (ms) => new Date(ms).toISOString().slice(0, 16) + "Z";
  function ukMidnight(day) {                                       // UTC ms of 00:00 UK time on that day
    const g = Date.parse(day + "T00:00Z"), h = +new Intl.DateTimeFormat("en-GB", { timeZone: TZ, hour: "2-digit", hourCycle: "h23" }).format(g);
    return h === 0 ? g : g - h * 3600e3;
  }
  const addDay = (day, n) => { const d = new Date(day + "T12:00Z"); d.setUTCDate(d.getUTCDate() + n); return d.toISOString().slice(0, 10); };
  const todayUk = () => fmtUkDay.format(Date.now());
  async function api(path) {
    const r = await fetch(API + path);
    if (!r.ok) throw new Error(`Elexon HTTP ${r.status}`);
    const j = await r.json(); return Array.isArray(j) ? j : (j.data || []);
  }
  async function loadUnits() {
    try { UNITS = (await getJson(`${BASE}units.json`)).units; } catch (e) { UNITS = []; }
    const dl = document.getElementById("u-list");
    dl.innerHTML = UNITS.slice(0, 1500).map((u) => `<option value="${u[0]}">${[u[1], u[2], u[3]].filter(Boolean).join(" · ")}</option>`).join("");
    UNITS.forEach((u) => uMap.set(u[0], u));
    fillBrowse();
  }
  function unitLabel(id) { const u = uMap.get(id); return u ? [u[1], u[2]].filter(Boolean).join(" · ") : ""; }

  // piecewise-linear segments -> value per minute from t0 (null where nothing is defined)
  function paint(arr, t0, segs, valFrom = "levelFrom", valTo = "levelTo") {
    segs.forEach((s) => {
      const a = Math.round((Date.parse(s.timeFrom) - t0) / 60e3), b = Math.round((Date.parse(s.timeTo) - t0) / 60e3);
      for (let m = Math.max(a, 0); m < Math.min(b, arr.length); m++) arr[m] = s[valFrom] + (s[valTo] - s[valFrom]) * (b > a ? (m - a) / (b - a) : 0);
      if (b === a && a >= 0 && a < arr.length) arr[a] = s[valTo];
    });
    return arr;
  }
  function boal(n, t0, acc) {                                       // latest acceptance wins from its start time onwards
    const lvl = new Array(n).fill(null), by = new Map();
    acc.forEach((a) => (by.get(a.acceptanceNumber) || by.set(a.acceptanceNumber, []).get(a.acceptanceNumber)).push(a));
    [...by.keys()].sort((x, y) => x - y).forEach((k) => {
      const segs = by.get(k), start = Math.round((Math.min(...segs.map((s) => Date.parse(s.timeFrom))) - t0) / 60e3);
      for (let m = Math.max(start, 0); m < n; m++) lvl[m] = null;
      paint(lvl, t0, segs);
    });
    return lvl;
  }

  async function loadUnit() {
    if (!UID || !UDAY) return;
    const my = ++ureq, st = document.getElementById("u-status");
    st.textContent = `Loading ${UID} for ${fmtDay(UDAY)} from Elexon…`;
    history.replaceState(null, "", `?${new URLSearchParams({ ...Object.fromEntries(params), unit: UID, day: UDAY })}${location.hash}`);
    const t0 = ukMidnight(UDAY), t1 = ukMidnight(addDay(UDAY, 1)), n = Math.round((t1 - t0) / 60e3);
    const q = `bmUnit=${encodeURIComponent(UID)}&from=${iso(t0)}&to=${iso(t1)}`;
    const qa = `bmUnit=${encodeURIComponent(UID)}&from=${iso(t0 - 6 * 3600e3)}&to=${iso(t1)}`;
    const side = (kind, s) => api(`/balancing/settlement/indicative/${kind}/all/${s}/${UDAY}?bmUnit=${encodeURIComponent(UID)}`).catch(() => []);
    try {
      const [phys, acc, bod, vo, vb, co, cb, stack] = await Promise.all([
        api(`/balancing/physical?${q}`), api(`/balancing/acceptances?${qa}`), api(`/balancing/bid-offer?${q}`),
        side("volumes", "offer"), side("volumes", "bid"), side("cashflows", "offer"), side("cashflows", "bid"),
        S && S.stack_dates.includes(UDAY) ? (cache[UDAY] ? Promise.resolve(cache[UDAY]) : getJson(`${BASE}stack/${UDAY}.json`).then((d) => (cache[UDAY] = d))).catch(() => null) : Promise.resolve(null),
      ]);
      if (my !== ureq) return;
      const ds = (k) => phys.filter((x) => x.dataset === k);
      const pn = paint(new Array(n).fill(null), t0, ds("PN"));
      const mel = paint(new Array(n).fill(null), t0, ds("MELS")), mil = paint(new Array(n).fill(null), t0, ds("MILS"));
      const accDay = acc.filter((a) => Date.parse(a.timeTo) > t0 && Date.parse(a.timeFrom) < t1);
      const lv = boal(n, t0, accDay);
      const instructed = lv.map((v, i) => v == null ? pn[i] : v);
      const tagged = (rows) => rows.filter((r) => r.dataType === "Tagged").reduce((s, r) => s + (r.totalVolumeAccepted || 0), 0);
      const cash = (rows) => rows.reduce((s, r) => s + (r.totalCashflow || 0), 0);
      let par = null;
      if (stack) par = stack.periods.filter((p) => [...(p.offer || []), ...(p.bid || [])].some((r) => r[3] === UID && (r[2] & F.PAR))).length;
      UDATA = { t0, n, pn, mel, mil, instructed, lv, acc: accDay, bod, vol: { o: tagged(vo), b: tagged(vb) }, cash: { o: cash(co), b: cash(cb) }, par };
      st.textContent = phys.length || acc.length || bod.length ? "" : `No physical, bid-offer or acceptance data for ${UID} on ${fmtDay(UDAY)}.`;
      drawUnit();
    } catch (e) {
      if (my === ureq) st.textContent = `Could not load from Elexon (${e.message}). Try again in a moment.`;
    }
  }

  function drawUnit() {
    if (!UDATA) return;
    const D = UDATA, u = uMap.get(UID);
    const cap = u ? [u[4] ? `${num(u[4])} MW generation` : "", u[5] ? `${num(Math.abs(u[5]))} MW demand` : ""].filter(Boolean).join(", ") : "";
    document.getElementById("u-head").innerHTML = `<b>${UID}</b> ${u && u[1] ? "· " + u[1] : ""} ${u && u[2] ? "· " + u[2] : ""}` +
      (u ? ` · <span class="sw" style="background:${colorOf(u[3])}"></span>${u[3]}` : "") + (cap ? ` · ${cap}` : "") + ` · ${fmtDay(UDAY)}`;
    const so = new Set(D.acc.filter((a) => a.soFlag).map((a) => a.acceptanceNumber)).size;
    const nacc = new Set(D.acc.map((a) => a.acceptanceNumber)).size;
    const stats = [
      ["Offers accepted", num(D.vol.o, 1) + " MWh"], ["Bids accepted", num(Math.abs(D.vol.b), 1) + " MWh"],
      ["Offer cashflow", gbp(D.cash.o / 1000, 1) + "k"], ["Bid cashflow", gbp(D.cash.b / 1000, 1) + "k"],
      ["Acceptances", `${nacc}${so ? ` <small style="font-weight:500;color:var(--text-secondary)">(${so} system-flagged)</small>` : ""}`],
      ["Set the imbalance price", D.par == null ? "–" : `${D.par} period${D.par === 1 ? "" : "s"}`],
    ];
    document.getElementById("u-stats").innerHTML = stats.map(([l, v]) => `<div><div class="l">${l}</div><div class="v">${v}</div></div>`).join("");

    const xs = [...Array(D.n).keys()].map((m) => D.t0 + m * 60e3);
    const pair = (a) => xs.map((t, i) => a[i] == null ? [t, null] : [t, Math.round(a[i] * 10) / 10]);
    const ink = css("--text-primary"), muted = css("--text-muted"), sec = css("--text-secondary"), acc = css("--accent");
    const lines = [
      { name: "PN (planned)", data: pair(D.pn), color: sec, width: 1.5, type: "solid" },
      { name: "After instructions", data: pair(D.instructed), color: acc, width: 2, type: "solid" },
      { name: "MEL (max)", data: pair(D.mel), color: muted, width: 1, type: "dashed" },
      { name: "MIL (min)", data: pair(D.mil), color: muted, width: 1, type: "dotted" },
    ];
    document.getElementById("u-legend").innerHTML = lines.map((l) =>
      `<span><span class="sw" style="height:2px;width:14px;vertical-align:3px;background:${l.type === "solid" ? l.color : "none"};border-top:${l.type === "solid" ? "0" : `2px ${l.type} ${l.color}`}"></span>${l.name}</span>`).join("");
    const axisX = { type: "time", min: D.t0, max: D.t0 + D.n * 60e3, axisLine: { lineStyle: { color: css("--grid") } }, splitLine: { show: false },
                    axisLabel: { color: muted, fontSize: 11, formatter: (v) => fmtHM.format(v), hideOverlap: true } };
    const base = { animation: false, textStyle: { fontFamily: "system-ui, -apple-system, Segoe UI, Roboto, sans-serif", color: sec } };
    const tipBox = { transitionDuration: 0, confine: true, backgroundColor: css("--surface-1"), borderColor: css("--border"), textStyle: { color: ink, fontSize: 12 } };
    charts.unitMw.setOption({ ...base, grid: { left: 56, right: 16, top: 10, bottom: 28 }, xAxis: axisX,
      yAxis: { type: "value", scale: true, axisLabel: { color: muted, fontSize: 11 }, splitLine: { lineStyle: { color: css("--grid") } } },
      tooltip: { ...tipBox, trigger: "axis", axisPointer: { type: "line" }, formatter: (ps) => `<b>${fmtHM.format(ps[0].value[0])}</b><br>` +
        ps.filter((p) => p.value[1] != null).map((p) => `${p.seriesName}: <b>${num(p.value[1], 1)} MW</b>`).join("<br>") },
      series: lines.map((l) => ({ name: l.name, type: "line", data: l.data, showSymbol: false, connectNulls: false,
        lineStyle: { color: l.color, width: l.width, type: l.type }, itemStyle: { color: l.color }, z: l.name === "After instructions" ? 3 : 2 })) }, true);

    // bid-offer prices per settlement period
    const PH = 9999, bySp = new Map();
    D.bod.forEach((b) => { const t = Date.parse(b.timeFrom); (bySp.get(t) || bySp.set(t, []).get(t)).push(b); });
    const times = [...bySp.keys()].filter((t) => t >= D.t0 && t < D.t0 + D.n * 60e3).sort((a, b) => a - b);
    const clean = (v) => v == null || Math.abs(v) >= PH ? null : v;
    const pick = (t, id, f) => { const r = (bySp.get(t) || []).find((b) => b.pairId === id); return r ? clean(r[f]) : null; };
    const stepData = (id, f) => times.flatMap((t) => { const v = pick(t, id, f); return [[t, v], [t + 30 * 60e3 - 1, v]]; });
    const cO = css("--price-sys"), cB = css("--price-mid");
    charts.unitBo.setOption({ ...base, grid: { left: 56, right: 16, top: 26, bottom: 28 }, xAxis: axisX,
      legend: { top: 0, left: 0, icon: "roundRect", itemWidth: 12, itemHeight: 3, textStyle: { color: sec, fontSize: 12 } },
      yAxis: { type: "value", scale: true, axisLabel: { color: muted, fontSize: 11, formatter: (v) => "£" + v }, splitLine: { lineStyle: { color: css("--grid") } } },
      tooltip: { ...tipBox, trigger: "axis", formatter: (ps) => {
        const t = times.filter((x) => x <= ps[0].value[0]).pop(); if (t == null) return "";
        const rows = (bySp.get(t) || []).slice().sort((a, b) => b.pairId - a.pairId).map((b) =>
          `<tr><td>${b.pairId > 0 ? "+" : ""}${b.pairId}</td><td style="text-align:right;padding-left:10px">${num(b.levelFrom)} MW</td>` +
          `<td style="text-align:right;padding-left:10px">${clean(b.offer) == null ? "n/a" : gbp(b.offer, 2)}</td><td style="text-align:right;padding-left:10px">${clean(b.bid) == null ? "n/a" : gbp(b.bid, 2)}</td></tr>`).join("");
        return `<b>${fmtHM.format(t)}–${fmtHM.format(t + 30 * 60e3)}</b><table style="font-size:12px;margin-top:4px"><tr><td>Pair</td><td style="text-align:right;padding-left:10px">Level</td>` +
               `<td style="text-align:right;padding-left:10px">Offer</td><td style="text-align:right;padding-left:10px">Bid</td></tr>${rows}</table>`; } },
      series: [
        { name: "Offer, pair +1", type: "line", data: stepData(1, "offer"), showSymbol: false, lineStyle: { color: cO, width: 2 }, itemStyle: { color: cO } },
        { name: "Bid, pair −1", type: "line", data: stepData(-1, "bid"), showSymbol: false, lineStyle: { color: cB, width: 2 }, itemStyle: { color: cB } },
      ] }, true);

    const accRows = [...new Map(D.acc.map((a) => [a.acceptanceNumber, a])).keys()].sort((a, b) => a - b).map((k) => {
      const segs = D.acc.filter((a) => a.acceptanceNumber === k).sort((a, b) => Date.parse(a.timeFrom) - Date.parse(b.timeFrom));
      const f = segs[0], l = segs[segs.length - 1];
      return [k, fmtHM.format(Date.parse(f.acceptanceTime)), `${fmtHM.format(Date.parse(f.timeFrom))}–${fmtHM.format(Date.parse(l.timeTo))}`,
              segs.map((s) => num(s.levelTo, 0)).join(" → "), [f.soFlag ? "SO" : "", f.storFlag ? "STOR" : "", f.rrFlag ? "RR" : "", f.deemedBoFlag ? "deemed" : ""].filter(Boolean).join(" ")];
    });
    setTable("unit", ["Acceptance", "Issued", "Applies", "Instructed MW", "Flags"], accRows.length ? accRows : [["–", "", "No acceptances this day", "", ""]]);
  }

  function setUnit(id, scroll) {
    if (!id) return;
    UID = id; document.getElementById("u-search").value = id;
    if (scroll) document.getElementById("unit-explorer").scrollIntoView({ behavior: "smooth", block: "start" });
    loadUnit();
  }
  function setUDay(day) {
    const max = todayUk(); UDAY = day > max ? max : day;
    const inp = document.getElementById("u-day"); inp.value = UDAY; inp.max = max;
    document.getElementById("u-next").disabled = UDAY >= max;
    loadUnit();
  }
  async function initUnits() {
    await loadUnits();
    const first = params.get("unit") || (S && S.top["7"].units[0] && S.top["7"].units[0].name) || (UNITS[0] && UNITS[0][0]);
    UDAY = params.get("day") || addDay(todayUk(), -1);
    const inp = document.getElementById("u-day"); inp.value = UDAY; inp.max = todayUk();
    setUnit(first, params.has("unit") && location.hash === "#unit-explorer");
  }
  const search = document.getElementById("u-search");
  search?.addEventListener("change", () => {
    const v = search.value.trim(); if (!v) return;
    const up = v.toUpperCase();
    const hit = uMap.has(v) ? v : (UNITS || []).find((u) => u[0].toUpperCase() === up || u[0].toUpperCase().endsWith("_" + up) ||
      (u[1] && u[1].toLowerCase().includes(v.toLowerCase())))?.[0];
    if (hit) { setUnit(hit); return; }
    const low = v.toLowerCase();
    const party = (UNITS || []).find((u) => u[2] && u[2].toLowerCase() === low)?.[2] || (UNITS || []).find((u) => u[2] && u[2].toLowerCase().includes(low))?.[2];
    const tech = (S ? S.techs : []).find((t) => t.toLowerCase().startsWith(low));
    if (party || tech) { openBrowse(party ? party : "", party ? "" : tech); document.getElementById("u-status").textContent = `Showing ${party || tech} units below the search box: pick one.`; }
    else document.getElementById("u-status").textContent = `No BM unit, lead party or technology matches “${v}”.`;
  });
  el("u-day")?.addEventListener("change", (e) => e.target.value && setUDay(e.target.value));
  el("u-prev")?.addEventListener("click", () => setUDay(addDay(UDAY, -1)));
  el("u-next")?.addEventListener("click", () => setUDay(addDay(UDAY, 1)));
  el("t-parties")?.addEventListener("click", (e) => {
    const tr = e.target.closest("tr[data-party]"); if (!tr || !tr.dataset.party) return;
    openBrowse(tr.dataset.party, ""); document.getElementById("unit-explorer").scrollIntoView({ behavior: "smooth", block: "start" });
  });
  el("t-units")?.addEventListener("click", (e) => { const tr = e.target.closest("tr[data-unit]"); if (tr) setUnit(tr.dataset.unit, true); });

  // ---------- browse units ----------
  let BLIMIT = 40;
  function fillBrowse() {
    if (!UNITS || !UNITS.length) return;
    const techs = [...S.techs].filter((t) => UNITS.some((u) => u[3] === t));
    document.getElementById("b-tech").innerHTML = `<option value="">All</option>` + techs.map((t) => `<option>${t}</option>`).join("");
    const act = new Map();
    UNITS.forEach((u) => { if (u[2]) act.set(u[2], (act.get(u[2]) || 0) + (u[6] || 0)); });
    const parties = [...act.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
    document.getElementById("b-party").innerHTML = `<option value="">All</option>` +
      parties.map(([p, v]) => `<option value="${p.replace(/"/g, "&quot;")}">${p}${v ? "" : " (no accepted volume)"}</option>`).join("");
    drawBrowse();
  }
  function drawBrowse() {
    if (!UNITS) return;
    const t = document.getElementById("b-tech").value, p = document.getElementById("b-party").value;
    const hits = UNITS.filter((u) => (!t || u[3] === t) && (!p || u[2] === p));      // already sorted by accepted MWh
    const days = S ? S.dates.length : 60;
    document.getElementById("b-count").textContent = `${num(hits.length)} unit${hits.length === 1 ? "" : "s"}, most active first`;
    const cap = (u) => [u[4] ? `${num(u[4])}` : "", u[5] ? `−${num(Math.abs(u[5]))}` : ""].filter(Boolean).join(" / ");
    document.getElementById("b-list").innerHTML = hits.length ? `<table class="rank"><thead><tr><th class="l">Unit</th><th class="l">Name</th>` +
      `<th class="l">Lead party</th><th class="l">Technology</th><th>Capacity MW</th><th>Accepted MWh, ${days}d</th></tr></thead><tbody>` +
      hits.slice(0, BLIMIT).map((u) => `<tr class="pick" data-unit="${u[0]}" title="Open in the unit explorer"><td class="l">${u[0]}</td><td class="l">${u[1] || ""}</td>` +
        `<td class="l">${u[2] || ""}</td><td class="l"><span class="sw" style="background:${colorOf(u[3])}"></span>${u[3]}</td><td>${cap(u)}</td><td>${num(u[6] || 0)}</td></tr>`).join("") +
      `</tbody></table>` : `<p class="status">No units match.</p>`;
    const more = document.getElementById("b-more");
    more.hidden = hits.length <= BLIMIT; more.textContent = `Show more (${num(hits.length - BLIMIT)} left)`;
  }
  el("b-tech")?.addEventListener("change", () => { BLIMIT = 40; drawBrowse(); });
  el("b-party")?.addEventListener("change", () => { BLIMIT = 40; drawBrowse(); });
  el("b-more")?.addEventListener("click", () => { BLIMIT += 100; drawBrowse(); });
  el("b-list")?.addEventListener("click", (e) => { const tr = e.target.closest("tr[data-unit]"); if (tr) setUnit(tr.dataset.unit); });
  function openBrowse(party, tech) {
    const d = document.getElementById("u-browse"); d.open = true;
    if (party != null) document.getElementById("b-party").value = party;
    if (tech != null) document.getElementById("b-tech").value = tech;
    BLIMIT = 40; drawBrowse();
  }

  // ---------- battery BM earnings ----------
  function drawBatBm() {
    const b = S.battery_bm || {};
    if (!b.top) return;
    const n = S.dates.length - 1;                       // leave out today (incomplete)
    const x = S.dates.slice(0, n), top = b.top.slice(0, n), fleet = b.fleet.slice(0, n);
    const cT = css("--fuel-nuclear"), cF = css("--text-secondary");
    document.getElementById("batbm-unit").textContent = `£ per MW per day · ${num(b.units)} battery units, ${num(b.fleetMW / 1000, 1)} GW`;
    document.getElementById("batbm-legend").innerHTML = [[`Best quarter of batteries`, cT], ["Fleet average", cF]].map(([l, c]) =>
      `<span><span class="sw" style="background:${c}"></span>${l}</span>`).join("");
    charts.batbm.setOption({ animation: false, textStyle: { fontFamily: "system-ui, -apple-system, Segoe UI, Roboto, sans-serif", color: css("--text-secondary") },
      grid: { left: 52, right: 12, top: 10, bottom: 28 },
      xAxis: { type: "category", data: x, boundaryGap: false, axisTick: { show: false }, axisLine: { lineStyle: { color: css("--grid") } },
               axisLabel: { color: css("--text-muted"), fontSize: 11, hideOverlap: true, formatter: fmtDay } },
      yAxis: { type: "value", axisLabel: { color: css("--text-muted"), fontSize: 11, formatter: (v) => "£" + v }, splitLine: { lineStyle: { color: css("--grid") } } },
      tooltip: { trigger: "axis", transitionDuration: 0, confine: true, backgroundColor: css("--surface-1"), borderColor: css("--border"), textStyle: { color: css("--text-primary"), fontSize: 12 },
                 formatter: (ps) => `<b>${fmtDay(x[ps[0].dataIndex])}</b><br>` + ps.filter((p) => p.value != null).map((p) => `${p.marker}${p.seriesName}: <b>${gbp(p.value)}</b>`).join("<br>") },
      series: [["Best quarter of batteries", top, cT, 2.5], ["Fleet average", fleet, cF, 1.5]].map(([name, data, c, w]) => ({ name, type: "line", data, showSymbol: false,
        lineStyle: { color: c, width: w }, itemStyle: { color: c } })) }, true);
    setTable("batbm", ["Day", "Best quarter £/MW", "Fleet average £/MW"], x.map((d, i) => [fmtDay(d), gbp(top[i], 1), gbp(fleet[i], 1)]).reverse());
  }

  // ---------- de-rated margin ----------
  let MG = null, MRANGE = "7";
  async function loadMargin() { MG = await getJson(`${BASE}margin.json`); }
  function drawMargin() {
    if (!MG || !MG.rows.length) return;
    const rows = MG.rows, last = rows[rows.length - 1][0];
    const from = MRANGE === "all" ? -Infinity : last - (+MRANGE) * 48;
    const r = rows.filter((x) => x[0] > from);
    const t = (x) => x[0] * 1800e3;
    const fc = r.findIndex((x) => x[3] > 1);                     // first period still on a longer-range forecast
    const firm = r.map((x, i) => [t(x), fc >= 0 && i > fc ? null : x[1] / 1000]);
    const ahead = r.map((x, i) => [t(x), fc >= 0 && i >= fc ? x[1] / 1000 : null]);
    const price = r.map((x) => [t(x), x[4]]);
    const lowest = r.filter((x) => x[3] === 1).reduce((m, x) => (!m || x[1] < m[1] ? x : m), null);
    document.getElementById("margin-unit").textContent = lowest
      ? `per half hour · tightest in range ${num(lowest[1] / 1000, 1)} GW on ${fmtDay(fmtUkDay.format(t(lowest)))} ${fmtHM.format(t(lowest))}` : "per half hour";
    const axisX = { type: "time", axisLine: { lineStyle: { color: css("--grid") } }, splitLine: { show: false }, min: t(r[0]), max: t(r[r.length - 1]),
                    axisLabel: { color: css("--text-muted"), fontSize: 11, hideOverlap: true } };
    const base = { animation: false, textStyle: { fontFamily: "system-ui, -apple-system, Segoe UI, Roboto, sans-serif", color: css("--text-secondary") },
                   grid: { left: 52, right: 12, top: 10, bottom: 26 } };
    const tip = { trigger: "axis", transitionDuration: 0, confine: true, backgroundColor: css("--surface-1"), borderColor: css("--border"),
      textStyle: { color: css("--text-primary"), fontSize: 12 }, formatter: (ps) => {
        const ms = ps[0].value[0], x = r.find((y) => t(y) === ms); if (!x) return "";
        return `<b>${fmtDay(fmtUkDay.format(ms))} ${fmtHM.format(ms)}</b><br>De-rated margin: <b>${num(x[1] / 1000, 2)} GW</b>` +
          (x[3] > 1 ? ` <span style="color:${css("--text-muted")}">(${x[3]} h-ahead forecast)</span>` : "") +
          `<br>Loss-of-load probability: <b>${x[2] == null ? "–" : x[2] === 0 ? "0" : x[2].toPrecision(2)}</b>` +
          `<br>Imbalance price: <b>${x[4] == null ? "not yet published" : gbp(x[4], 2)}</b>`; } };
    const cM = css("--accent"), cP = css("--price-sys");
    charts.margin.setOption({ ...base, xAxis: axisX, tooltip: tip,
      yAxis: { type: "value", min: 0, axisLabel: { color: css("--text-muted"), fontSize: 11, formatter: (v) => v + " GW" }, splitLine: { lineStyle: { color: css("--grid") } } },
      series: [
        { name: "Margin", type: "line", data: firm, showSymbol: false, sampling: "lttb", lineStyle: { color: cM, width: 1.5 }, itemStyle: { color: cM },
          areaStyle: { color: cM, opacity: 0.08 } },
        { name: "Forecast", type: "line", data: ahead, showSymbol: false, lineStyle: { color: cM, width: 1.5, type: "dashed" }, itemStyle: { color: cM } },
      ] }, true);
    charts.marginPrice.setOption({ ...base, xAxis: axisX, tooltip: tip,
      yAxis: { type: "value", scale: true, axisLabel: { color: css("--text-muted"), fontSize: 11, formatter: (v) => "£" + v }, splitLine: { lineStyle: { color: css("--grid") } } },
      series: [{ name: "Imbalance price", type: "line", data: price, showSymbol: false, sampling: "lttb", lineStyle: { color: cP, width: 1.5 }, itemStyle: { color: cP } }] }, true);
    setTable("margin", ["Period", "De-rated margin GW", "Lead time h", "Loss-of-load probability", "Imbalance price £/MWh"],
      r.slice().reverse().map((x) => [`${fmtDay(fmtUkDay.format(t(x)))} ${fmtHM.format(t(x))}`, num(x[1] / 1000, 2), x[3], x[2] ?? "–", x[4] == null ? "–" : gbp(x[4], 2)]));
  }

  // ---------- price setters over time (rolling share) ----------
  let TWIN = 30, TSIDE = "all";
  const thidden = new Set(["None"]);
  function drawTrend() {
    if (!PS || !PS.rows.length || !el("c-trend")) return;
    const rows = TSIDE === "all" ? PS.rows : PS.rows.filter((r) => (TSIDE === "offer" ? r.side === 1 : r.side === -1));
    // every calendar day, so a stretch with no data shows as a gap rather than a straight line across it
    const have = [...new Set(PS.rows.map((r) => r.day))].sort(), days = [];
    for (let d = have[0]; d <= have[have.length - 1]; d = addDay(d, 1)) days.push(d);
    const idx = new Map(days.map((d, i) => [d, i]));
    const cats = PS.order.filter((c) => rows.some((r) => r.cat === c));
    const n = new Array(days.length).fill(0), psum = new Array(days.length).fill(0), pn = new Array(days.length).fill(0);
    const cnt = Object.fromEntries(cats.map((c) => [c, new Array(days.length).fill(0)]));
    const cpr = Object.fromEntries(cats.map((c) => [c, new Array(days.length).fill(0)]));
    rows.forEach((r) => { const i = idx.get(r.day); n[i]++; cnt[r.cat][i]++;
      if (r.price != null) { psum[i] += r.price; pn[i]++; cpr[r.cat][i] += r.price; } });
    const roll = (a, i) => { let s = 0; for (let k = Math.max(0, i - TWIN + 1); k <= i; k++) s += a[k]; return s; };
    // start once a full window of data exists, so the first points are not based on a few days
    const first = Math.min(days.length - 1, TWIN - 1);
    const xs = days.slice(first), t = (d) => Date.parse(d + "T12:00Z");
    const share = {}, avgSet = {};
    cats.forEach((c) => {
      // a window counts only if at least half its days have data
      share[c] = xs.map((d, j) => { const i = first + j, tot = roll(n, i); return tot >= TWIN * 24 ? 100 * roll(cnt[c], i) / tot : null; });
      avgSet[c] = xs.map((d, j) => { const i = first + j, k = roll(cnt[c], i); return k ? roll(cpr[c], i) / k : null; });
    });
    const price = xs.map((d, j) => { const i = first + j, k = roll(pn, i); return k >= TWIN * 24 ? roll(psum, i) / k : null; });
    el("trend-unit").textContent = `rolling ${TWIN}-day share of settlement periods${TSIDE === "offer" ? " · system short" : TSIDE === "bid" ? " · system long" : ""} · ${fmtDay(xs[0])} ${xs[0].slice(0, 4)} to ${fmtDay(xs[xs.length - 1])} ${xs[xs.length - 1].slice(0, 4)}`;
    el("trend-legend").innerHTML = cats.map((c) => `<button aria-pressed="${!thidden.has(c)}" data-c="${c}"><span class="sw" style="background:${colorOf(c)}"></span>${c}</button>`).join("");
    const base = { animation: false, textStyle: { fontFamily: "system-ui, -apple-system, Segoe UI, Roboto, sans-serif", color: css("--text-secondary") },
                   grid: { left: 52, right: 12, top: 10, bottom: 26 } };
    const axisX = { type: "time", axisLine: { lineStyle: { color: css("--grid") } }, splitLine: { show: false },
                    axisLabel: { color: css("--text-muted"), fontSize: 11, hideOverlap: true } };
    const tipBox = { transitionDuration: 0, confine: true, backgroundColor: css("--surface-1"), borderColor: css("--border"), textStyle: { color: css("--text-primary"), fontSize: 12 } };
    const header = (j) => `<b>${TWIN} days to ${fmtDay(xs[j])} ${xs[j].slice(0, 4)}</b>`;
    charts.trend.setOption({ ...base, xAxis: axisX,
      yAxis: { type: "value", min: 0, axisLabel: { color: css("--text-muted"), fontSize: 11, formatter: (v) => v + "%" }, splitLine: { lineStyle: { color: css("--grid") } } },
      tooltip: { ...tipBox, trigger: "axis", formatter: (ps) => { const j = ps[0].dataIndex;
        return header(j) + `<table style="font-size:12px;margin-top:4px"><tr><td></td><td style="text-align:right;padding-left:10px">Share</td><td style="text-align:right;padding-left:10px">Avg price set</td></tr>` +
          ps.filter((p) => p.value[1] != null).sort((a, b) => b.value[1] - a.value[1]).map((p) =>
            `<tr><td>${p.marker}${p.seriesName}</td><td style="text-align:right;padding-left:10px"><b>${num(p.value[1], 0)}%</b></td><td style="text-align:right;padding-left:10px">${gbp(avgSet[p.seriesName][j])}</td></tr>`).join("") + "</table>"; } },
      series: cats.filter((c) => !thidden.has(c)).map((c) => ({ name: c, type: "line", showSymbol: false, data: xs.map((d, j) => [t(d), share[c][j] == null ? null : Math.round(share[c][j] * 10) / 10]),
        lineStyle: { width: c === "Battery" || c === "Gas" ? 2.5 : 1.5, color: colorOf(c) }, itemStyle: { color: colorOf(c) } })) }, true);
    const cP = css("--text-secondary");            // neutral, so it is not mistaken for the gas line above
    charts.trendPrice.setOption({ ...base, xAxis: axisX,
      yAxis: { type: "value", scale: true, axisLabel: { color: css("--text-muted"), fontSize: 11, formatter: (v) => "£" + v }, splitLine: { lineStyle: { color: css("--grid") } } },
      tooltip: { ...tipBox, trigger: "axis", formatter: (ps) => `${header(ps[0].dataIndex)}<br>Average imbalance price: <b>${gbp(ps[0].value[1], 0)}</b>` },
      series: [{ name: "Average imbalance price", type: "line", showSymbol: false, data: xs.map((d, j) => [t(d), price[j] == null ? null : Math.round(price[j])]),
        lineStyle: { width: 2, color: cP }, itemStyle: { color: cP } }] }, true);
    // each technology gets two columns: how often it set the price, and the average price it set
    setTable("trend", ["Window ending", ...cats.flatMap((c) => [`${c} %`, `${c} avg £/MWh`]), "Avg imbalance price"],
      xs.map((d, j) => [`${fmtDay(d)} ${d.slice(0, 4)}`,
        ...cats.flatMap((c) => share[c][j] == null ? ["–", "–"] : [num(share[c][j], 0), avgSet[c][j] == null ? "–" : gbp(avgSet[c][j])]),
        gbp(price[j])]).reverse());
  }
  el("trend-legend")?.addEventListener("click", (e) => { const b = e.target.closest("button[data-c]"); if (!b) return;
    const c = b.dataset.c; if (thidden.has(c)) thidden.delete(c); else thidden.add(c); drawTrend(); });

  // ---------- cost of balancing (NESO daily BSUoS costs) ----------
  let COSTS = null, CRANGE = "90";
  const COST_VAR = { "Constraints": "--ic-2", "Energy imbalance": "--ic-1", "Reserve": "--ic-4", "Frequency control": "--ic-3", "Other": "--non-bm" };
  async function loadCosts() { COSTS = await getJson(`${BASE}costs.json`); }
  const fmtMonth = (d) => new Intl.DateTimeFormat("en-GB", { month: "short", year: "numeric", timeZone: "UTC" }).format(new Date(d + "T12:00Z"));
  function drawCosts() {
    if (!COSTS || !COSTS.days.length || !el("c-costs")) return;
    const C = COSTS, cats = C.cats, nAll = C.days.length;
    // buckets: last 90 days daily, last year weekly (Monday start), or everything monthly
    let i0 = 0, keyOf = (d) => d, label = fmtDay, unitTxt = "£m per day";
    if (CRANGE === "90") i0 = Math.max(0, nAll - 90);
    else if (CRANGE === "365") { i0 = Math.max(0, nAll - 365); while (i0 < nAll - 1 && weekOf(C.days[i0]) !== C.days[i0]) i0++;   // start on a Monday
      keyOf = weekOf; label = (k) => "w/c " + fmtDay(k); unitTxt = "£m per week"; }
    else { keyOf = (d) => d.slice(0, 7) + "-01"; label = fmtMonth; unitTxt = "£m per month"; }
    const keys = [], idx = new Map(), sums = Object.fromEntries(cats.map((c) => [c, []])), per = [], nd = [];
    for (let i = i0; i < nAll; i++) {
      const k = keyOf(C.days[i]);
      if (!idx.has(k)) { idx.set(k, keys.length); keys.push(k); cats.forEach((c) => sums[c].push(0)); per.push(0); nd.push(0); }
      const j = idx.get(k);
      cats.forEach((c) => { sums[c][j] += C.values[c][i] || 0; });
      per[j] += C.periods[i]; nd[j]++;
    }
    const m = (v) => Math.round(v / 10) / 100;                  // £k -> £m, 2 dp
    const total = keys.map((k, j) => cats.reduce((a, c) => a + sums[c][j], 0));
    // a bucket is partial if NESO has not published all of it yet (a day short of periods, a week or month short of days)
    const daysIn = (k) => CRANGE === "365" ? 7 : new Date(Date.UTC(+k.slice(0, 4), +k.slice(5, 7), 0)).getUTCDate();
    const partial = keys.map((k, j) => CRANGE === "90" ? per[j] < 46 : nd[j] < daysIn(k));
    const last = C.days[nAll - 1];
    el("costs-unit").textContent = `${unitTxt} · to ${fmtDay(last)} ${last.slice(0, 4)}`;
    const series = cats.map((c) => ({ name: c, type: "bar", stack: "cost", barMaxWidth: 26, itemStyle: { color: css(COST_VAR[c] || "--non-bm"), borderWidth: 0 },
      data: sums[c].map((v, j) => partial[j] ? { value: m(v), itemStyle: { opacity: 0.4 } } : m(v)) }));
    charts.costs.setOption({
      animation: false,
      textStyle: { fontFamily: "system-ui, -apple-system, Segoe UI, Roboto, sans-serif", color: css("--text-secondary") },
      grid: { left: 56, right: 16, top: 36, bottom: 28 },
      legend: { top: 0, left: 0, icon: "roundRect", itemWidth: 10, itemHeight: 10, itemGap: 12, data: cats,
                textStyle: { color: css("--text-secondary"), fontSize: 12 } },
      xAxis: { type: "category", data: keys.map(label), axisTick: { show: false }, axisLine: { lineStyle: { color: css("--grid") } },
               axisLabel: { color: css("--text-muted"), fontSize: 11, hideOverlap: true } },
      yAxis: { type: "value", axisLabel: { color: css("--text-muted"), fontSize: 11, formatter: (v) => (v < 0 ? "−£" : "£") + Math.abs(v) + "m" },
               splitLine: { lineStyle: { color: css("--grid") } } },
      tooltip: { trigger: "axis", transitionDuration: 0, confine: true, axisPointer: { type: "shadow" },
                 backgroundColor: css("--surface-1"), borderColor: css("--border"), textStyle: { color: css("--text-primary"), fontSize: 12 },
                 formatter: (ps) => { const j = ps[0].dataIndex;
                   const rows = cats.map((c) => [c, sums[c][j]]).filter(([, v]) => v).sort((a, b) => b[1] - a[1])
                     .map(([c, v]) => `<tr><td><span class="sw" style="background:${css(COST_VAR[c])}"></span>${c}</td><td style="text-align:right;padding-left:12px">${gbp(v / 1000, 2)}m</td></tr>`).join("");
                   const note = !partial[j] ? "" : `<div style="color:${css("--text-muted")};margin-top:4px">Partly published: ${
                     CRANGE === "90" ? `${per[j]} settlement periods` : `${nd[j]} of ${daysIn(keys[j])} days`}</div>`;
                   return `<b>${ps[0].axisValue}</b><table style="font-size:12px;margin-top:4px">${rows}<tr><td><b>Total</b></td><td style="text-align:right;padding-left:12px"><b>${gbp(total[j] / 1000, 2)}m</b></td></tr></table>${note}`;
                 } },
      series,
    }, true);
    setTable("costs", [CRANGE === "90" ? "Day" : CRANGE === "365" ? "Week starting" : "Month", ...cats.map((c) => `${c} £m`), "Total £m"],
      keys.map((k, j) => [label(k), ...cats.map((c) => num(sums[c][j] / 1000, 2)), num(total[j] / 1000, 2)]).reverse());
  }

  // ---------- table view ----------
  const tables = {};
  function setTable(key, head, rows) {
    tables[key] = { head, rows };
    if (document.querySelector(`[data-card="${key}"]`).classList.contains("show-table")) renderTable(key);
  }
  function renderTable(key) {
    const { head, rows } = tables[key];
    document.querySelector(`[data-card="${key}"] .table-wrap`).innerHTML = `<table><thead><tr>${head.map((h) => `<th>${h}</th>`).join("")}</tr></thead><tbody>${
      rows.map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join("")}</tr>`).join("")}</tbody></table>`;
  }
  document.querySelectorAll("[data-toggle-table]").forEach((b) => b.addEventListener("click", () => {
    const card = b.closest(".card"), key = card.dataset.card;
    card.classList.toggle("show-table");
    b.textContent = card.classList.contains("show-table") ? "Chart" : "Table";
    if (card.classList.contains("show-table")) renderTable(key); else Object.values(charts).forEach((c) => c.resize());
  }));

  // ---------- wiring ----------
  const seg = (id, attr, set, redraw) => el(id)?.addEventListener("click", (e) => {
    const b = e.target.closest("button"); if (!b) return;
    set(b.dataset[attr]);
    document.querySelectorAll(`#${id} button`).forEach((x) => x.setAttribute("aria-pressed", x === b));
    redraw();
  });
  seg("side", "side", (v) => { SIDE = v; }, drawStack);
  seg("measure", "m", (v) => { MEASURE = v; }, drawDaily);
  seg("days", "d", (v) => { NDAYS = +v; }, drawDaily);
  seg("topdays", "t", (v) => { TOPD = v; }, drawTop);
  seg("ss", "s", (v) => { SS = v; }, drawSetters);
  seg("srange", "r", (v) => { SRANGE = v; }, drawSetters);
  seg("mrange", "r", (v) => { MRANGE = v; }, drawMargin);
  seg("twin", "w", (v) => { TWIN = +v; }, drawTrend);
  seg("crange", "r", (v) => { CRANGE = v; }, drawCosts);
  seg("tside", "s", (v) => { TSIDE = v; }, drawTrend);
  el("day")?.addEventListener("change", (e) => loadDay(e.target.value, true).catch(showError));
  el("sp")?.addEventListener("change", (e) => { SPI = +e.target.value; SIDE = null; drawStack(); });

  function showError(e) {
    const banner = document.getElementById("banner");
    banner.textContent = `Could not load balancing data (${e.message}). It appears after the first update run that includes the balancing export.`;
    banner.style.display = "block";
  }
  async function load(first) {
    try {
      S = await getJson(`${BASE}summary.json`);
      document.getElementById("banner").style.display = "none";
      if (IS_MARKET) {
        drawKpis(); drawDaily(); drawBatBm();
        loadSetters().then(() => { drawSetters(); drawTrend(); }).catch((e) => console.warn("price setters:", e));
        loadMargin().then(drawMargin).catch((e) => console.warn("margin:", e));
        loadCosts().then(drawCosts).catch((e) => console.warn("costs:", e));
        const atLatest = !DAY || DAY === S.stack_dates[S.stack_dates.length - 1];
        fillDays();
        if (first || atLatest) { delete cache[DAY]; await loadDay(DAY, !first); }
      }
      if (IS_UNITS) { drawTop(); if (first) initUnits(); }
      document.getElementById("meta").textContent = `Updated ${new Date(S.generated_at).toLocaleString("en-GB", { timeZone: TZ, dateStyle: "medium", timeStyle: "short" })} (UK time)`;
      document.getElementById("footer").innerHTML = `${S.attribution.join(" · ")}. ${S.notes.join(" ")}`;
    } catch (e) { showError(e); }
  }

  charts.stack = mkChart("c-stack");
  charts.daily = mkChart("c-daily");
  charts.batbm = mkChart("c-batbm");
  charts.setter = mkChart("c-setter");
  charts.setterHour = mkChart("c-setter-hour");
  charts.margin = mkChart("c-margin");
  charts.marginPrice = mkChart("c-margin-price");
  link([charts.margin, charts.marginPrice]);
  charts.costs = mkChart("c-costs");
  charts.trend = mkChart("c-trend");
  charts.trendPrice = mkChart("c-trend-price");
  link([charts.trend, charts.trendPrice]);
  charts.unitMw = mkChart("c-unit-mw");
  charts.unitBo = mkChart("c-unit-bo");
  link([charts.unitMw, charts.unitBo]);
  window.addEventListener("resize", () => Object.values(charts).forEach((c) => c.resize()));
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
    if (IS_MARKET) { drawStack(); drawDaily(); drawSetters(); drawTrend(); drawBatBm(); drawMargin(); drawCosts(); }
    if (IS_UNITS) { drawTop(); drawUnit(); }
  });
  load(true);
  setInterval(() => load(false), (cfg.REFRESH_MINUTES || 5) * 60e3);
})();
