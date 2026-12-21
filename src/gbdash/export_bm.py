"""Exports for the Balancing tab.

web/bm/summary.json          daily accepted volumes and cashflows by technology (last SUMMARY_DAYS days),
                             top units and parties for 7 and 30 days, list of available stack days
web/bm/stack/YYYY-MM-DD.json the imbalance price stack for each settlement period of one day
                             (only the last STACK_DAYS days are kept)
web/bm/units.json            BM unit list for the unit explorer: code, name, lead party, technology, capacity,
                             and accepted MWh over the summary window (the page fetches unit detail from Elexon live)
web/bm/margin.json           per settlement period: NESO's forecast de-rated margin and loss-of-load probability at the
                             shortest lead time published, alongside the imbalance price
web/bm/costs.json            NESO's daily balancing (BSUoS) costs by category, since the start of the data
web/bm/price_setters.json    for every settlement period since the start of the data: which technology's action
                             set the imbalance price (the PAR volume), on which side, and at what price
"""
from __future__ import annotations

import json
import logging
import math
import re
from datetime import datetime, timezone

import pandas as pd

from .registry import DatasetSpec
from .sources import attribution
from .sources.elexon_bm import load_bmunits
from .storage import Store

log = logging.getLogger(__name__)

TZ = "Europe/London"
SUMMARY_DAYS = 60
STACK_DAYS = 30
REWRITE_RECENT_DAYS = 2  # stack files for the most recent days are rewritten on every run

# Order = stacking/legend order; checked with the dataviz palette validator (adjacent pairs, light and dark).
TECHS = ["Gas", "Wind", "Pumped storage", "Other", "Interconnector", "Biomass", "Battery", "Hydro"]
FUEL_TO_TECH = {
    "CCGT": "Gas", "OCGT": "Gas", "WIND": "Wind", "PS": "Pumped storage", "NPSHYD": "Hydro",
    "BIOMASS": "Biomass", "NUCLEAR": "Other", "COAL": "Other", "OIL": "Other",
}
NON_BM = "Non-BM (DISBSAD)"
NO_SETTER = "None"

# Elexon has no battery fuel type: batteries are fuel OTHER or blank. Pick them out by name, lead party and
# the usual unit naming (T_/E_ + site code ending in B, e.g. T_PINFB-1 Pillswood, E_BURWB-1 Burwell).
BATTERY_NAME = re.compile(r"batter|\bBESS\b|energy stor|storage", re.I)
BATTERY_PARTY = re.compile(r"batter|\bBESS\b", re.I)
BATTERY_ID = re.compile(r"^[TE]_[A-Z0-9]{2,7}B-?\d+$|^V__[A-Z]ZENO\d+$")

# stack flag bits
F_SO, F_CADL, F_STOR, F_REPRICED, F_PAR, F_TAGGED = 1, 2, 4, 8, 16, 32


def tech_of(fuel, unit_type, unit_id: str = "", name: str = "", party: str = "") -> str:
    fuel = fuel if isinstance(fuel, str) and fuel else None
    unit_id = str(unit_id or "")
    if fuel and fuel.startswith("INT"):
        return "Interconnector"
    if fuel in FUEL_TO_TECH:
        return FUEL_TO_TECH[fuel]
    if (BATTERY_ID.match(unit_id) or BATTERY_NAME.search(str(name or ""))
            or BATTERY_PARTY.search(str(party or ""))):
        return "Battery"
    if unit_type == "I" or unit_id.startswith("I_"):
        return "Interconnector"
    # fuel OTHER, virtual lead party and supplier units, units without a fuel type
    return "Other"


def tech_map(units: pd.DataFrame) -> dict[str, str]:
    if units.empty:
        return {}
    get = lambda r, c: getattr(r, c, None)
    return {r.elexonBmUnit: tech_of(r.fuelType, r.bmUnitType, r.elexonBmUnit, get(r, "bmUnitName"), get(r, "leadPartyName"))
            for r in units.itertuples()}


def _num(v, nd=1):
    if v is None or (isinstance(v, float) and math.isnan(v)) or pd.isna(v):
        return None
    return round(float(v), nd)


def _settlement_date(ts: pd.Series) -> pd.Series:
    return ts.dt.tz_convert(TZ).dt.strftime("%Y-%m-%d")


# ---------------------------------------------------------------- summary

def build_summary(store: Store, registry: dict[str, DatasetSpec], units: pd.DataFrame, now=None) -> dict:
    now = pd.Timestamp(now or datetime.now(timezone.utc)).tz_convert("UTC")
    start = (now.tz_convert(TZ).normalize() - pd.Timedelta(days=SUMMARY_DAYS - 1)).tz_convert("UTC")
    tmap = tech_map(units)
    party_of = dict(zip(units.get("elexonBmUnit", []), units.get("leadPartyName", []))) if not units.empty else {}

    vol = store.read(registry["bm_volumes"], start, now)
    cash = store.read(registry["bm_cashflows"], start, now)
    dates = list(pd.date_range(start.tz_convert(TZ).normalize(), now.tz_convert(TZ).normalize(), freq="D").strftime("%Y-%m-%d"))

    def by_day_tech(df: pd.DataFrame, value: str) -> dict:
        out = {}
        for side in ("offer", "bid"):
            d = df[df.side == side] if not df.empty else df
            if d.empty:
                out[side] = {t: [0.0] * len(dates) for t in TECHS}
                continue
            d = d.assign(day=_settlement_date(d.startTime), tech=d.bmUnit.map(tmap).fillna(
                d.bmUnit.map(lambda u: tech_of(None, None, u))))
            p = d.pivot_table(index="day", columns="tech", values=value, aggfunc="sum").reindex(dates).fillna(0.0)
            out[side] = {t: [_num(v, 0) for v in (p[t] if t in p.columns else [0.0] * len(dates))] for t in TECHS}
        return out

    def top(days: int) -> dict:
        lo = (now.tz_convert(TZ).normalize() - pd.Timedelta(days=days - 1)).tz_convert("UTC")
        frames = []
        for df, value, label in ((vol, "totalVolumeAccepted", "MWh"), (cash, "totalCashflow", "cash")):
            if df.empty:
                continue
            d = df[df.startTime >= lo]
            frames.append(d.pivot_table(index="bmUnit", columns="side", values=value, aggfunc="sum")
                          .rename(columns=lambda s: f"{s}{label}"))
        if not frames:
            return {"units": [], "parties": []}
        t = pd.concat(frames, axis=1).fillna(0.0)
        for c in ("offerMWh", "bidMWh", "offercash", "bidcash"):
            if c not in t.columns:
                t[c] = 0.0
        latest_party = {}
        for df in (vol, cash):
            if not df.empty:
                latest_party.update(df.drop_duplicates("bmUnit", keep="last").set_index("bmUnit")["leadPartyName"].to_dict())
        t["party"] = [party_of.get(u) or latest_party.get(u) or "" for u in t.index]
        t["tech"] = [tmap.get(u) or tech_of(None, None, u) for u in t.index]
        t["activity"] = t.offerMWh.abs() + t.bidMWh.abs()

        def rows(frame, name_col):
            return [{"name": n, "party": r.party if name_col == "unit" else None, "tech": r.tech if name_col == "unit" else None,
                     "offerMWh": _num(r.offerMWh, 0), "bidMWh": _num(r.bidMWh, 0),
                     "offerCash": _num(r.offercash, 0), "bidCash": _num(r.bidcash, 0)} for n, r in frame.iterrows()]

        units_top = t.sort_values("activity", ascending=False).head(25)
        parties = (t.groupby("party")[["offerMWh", "bidMWh", "offercash", "bidcash", "activity"]].sum()
                   .sort_values("activity", ascending=False).head(15))
        parties = parties.assign(party=parties.index, tech=None)
        return {"units": rows(units_top, "unit"), "parties": rows(parties, "party")}

    activity = {}
    if not vol.empty:
        activity = vol.assign(a=vol.totalVolumeAccepted.abs()).groupby("bmUnit").a.sum().to_dict()

    return {
        "_activity": activity,
        "dates": dates,
        "techs": TECHS,
        "volume": by_day_tech(vol, "totalVolumeAccepted"),
        "cash": by_day_tech(cash, "totalCashflow"),
        "top": {"7": top(7), "30": top(30)},
    }


# ---------------------------------------------------------------- stack files

def stack_day(stack: pd.DataFrame, prices: pd.DataFrame, tmap: dict, day: str) -> dict:
    s = stack[_settlement_date(stack.startTime) == day] if not stack.empty else stack
    if not s.empty:
        s = s.copy()
        for c in ("soFlag", "cadlFlag", "storProviderFlag", "repricedIndicator"):
            s[c] = s[c].fillna(0).astype(int)
    p = prices[_settlement_date(prices.startTime) == day] if not prices.empty else prices
    pmap = {r.startTime: (r.systemSellPrice, r.netImbalanceVolume) for r in p.itertuples()} if not p.empty else {}
    periods = []
    for t, g in s.groupby("startTime", sort=True):
        entry = {"sp": int(g.settlementPeriod.iloc[0]), "t": int(t.timestamp() * 1000),
                 "price": _num(pmap.get(t, (None, None))[0], 2), "niv": _num(pmap.get(t, (None, None))[1], 1)}
        for side in ("offer", "bid"):
            gs = g[g.side == side]
            # offers cheapest first, bids dearest first: the order in which they'd be used
            gs = gs.sort_values("finalPrice", ascending=(side == "offer"))
            rows = []
            for r in gs.itertuples():
                flags = ((F_SO if r.soFlag == 1 else 0) | (F_CADL if r.cadlFlag == 1 else 0)
                         | (F_STOR if r.storProviderFlag == 1 else 0) | (F_REPRICED if r.repricedIndicator == 1 else 0)
                         | (F_PAR if (r.parAdjustedVolume or 0) != 0 and not pd.isna(r.parAdjustedVolume) else 0)
                         | (F_TAGGED if (pd.isna(r.nivAdjustedVolume) or r.nivAdjustedVolume == 0) else 0))
                uid = str(r.id)
                tech = NON_BM if pd.isna(r.acceptanceId) else (tmap.get(uid) or tech_of(None, None, uid))
                rows.append([_num(r.finalPrice, 2), _num(abs(r.volume), 2), flags, uid, tech])
            entry[side] = rows
        periods.append(entry)
    return {"date": day, "periods": periods}


# ---------------------------------------------------------------- price setters

SETTER_VERSION = 1           # bump when the technology mapping or method changes: forces a full recompute
SETTER_CATS = TECHS + [NON_BM]


def price_setters(stack: pd.DataFrame, prices: pd.DataFrame, tmap: dict) -> pd.DataFrame:
    """One row per settlement period: the technology whose accepted action(s) carry the PAR volume, i.e. the
    final, most expensive MWh left after tagging, which sets the imbalance price. If the PAR MWh is split
    across several actions the technology with most of it is credited. Periods in the price data without a
    PAR action (all actions tagged out, or no actions) get NO_SETTER: the price then comes from the default rule."""
    cols = ["startTime", "tech", "side", "share", "price"]
    out = pd.DataFrame(columns=cols)
    if not stack.empty:
        par = stack[stack.parAdjustedVolume.notna() & (stack.parAdjustedVolume != 0)]
        if not par.empty:
            ids = par.id.astype(str)
            tech = ids.map(tmap).fillna(ids.map(lambda u: tech_of(None, None, u)))
            tech = tech.where(par.acceptanceId.notna(), NON_BM)
            par = par.assign(tech=tech, w=par.parAdjustedVolume.abs())
            by = par.groupby(["startTime", "tech"]).w.sum().reset_index()
            tot = by.groupby("startTime").w.transform("sum")
            by = by.assign(share=by.w / tot).sort_values(["startTime", "w"], ascending=[True, False])
            best = by.drop_duplicates("startTime")
            side = par.groupby("startTime").side.agg(lambda x: x.mode().iloc[0])
            out = best.assign(side=best.startTime.map(side))[["startTime", "tech", "side", "share"]]
    if not prices.empty:
        p = prices[["startTime", "systemSellPrice", "netImbalanceVolume"]].drop_duplicates("startTime")
        out = p.merge(out, on="startTime", how="left")
        out["tech"] = out.tech.fillna(NO_SETTER)
        out["side"] = out.side.fillna(out.netImbalanceVolume.map(lambda v: None if pd.isna(v) else ("offer" if v >= 0 else "bid")))
        out = out.rename(columns={"systemSellPrice": "price"})
    else:
        out["price"] = None
    return out[cols].sort_values("startTime").reset_index(drop=True)


def _setter_rows(df: pd.DataFrame) -> list[list]:
    code = {c: i for i, c in enumerate(SETTER_CATS)}
    return [[int(r.startTime.timestamp() // 1800), code.get(r.tech, -1),
             1 if r.side == "offer" else (-1 if r.side == "bid" else 0), _num(r.price, 2)]
            for r in df.itertuples()]


def update_price_setters(store: Store, registry: dict[str, DatasetSpec], tmap: dict, now) -> dict:
    """Incremental, by month. The file remembers the size of each month's bm_stack and system_prices partitions it was
    built from; a month is recomputed when either has changed (new data in the current month, late revisions, or a
    backfill of older months) and kept as it was otherwise. A SETTER_VERSION change recomputes everything."""
    path = f"{store.root}/web/bm/price_setters.json"
    old = None
    if store.fs.exists(path):
        try:
            with store.fs.open(path, "rb") as f:
                old = json.loads(f.read())
        except Exception as e:                                    # corrupt or unreadable: rebuild
            log.warning("could not read %s (%s); rebuilding", path, e)
    months = store.partitions("bm_stack")
    if not months:
        return {"cats": SETTER_CATS, "none": NO_SETTER, "rows": []}
    def size(dataset, m):
        try:
            return int(store.fs.info(store._part(dataset, m)).get("size") or 0)
        except Exception:
            return -1                                             # missing or unknown
    # a month depends on both its stack and its system prices: either changing (e.g. a backfill) rebuilds it
    sizes = {m: f"{size('bm_stack', m)}/{size('system_prices', m)}" for m in months}
    reuse = old if old and old.get("version") == SETTER_VERSION and old.get("rows") else None
    prev = (reuse or {}).get("partSizes", {})
    todo = [m for m in months if not reuse or prev.get(m) != sizes[m] or "-1" in sizes[m].split("/")]

    def month_of(hh):
        return pd.Timestamp(hh * 1800, unit="s", tz="UTC").strftime("%Y-%m")
    keep = [r for r in (reuse or {}).get("rows", []) if month_of(r[0]) not in todo and month_of(r[0]) in sizes]
    rows = []
    for m in todo:
        lo = pd.Timestamp(m + "-01", tz="UTC")
        hi = min(now, lo + pd.offsets.MonthBegin(1))
        stack = store.read(registry["bm_stack"], lo, hi)
        if stack.empty:
            continue
        prices = store.read(registry["system_prices"], lo, hi)
        if not prices.empty:  # only periods the stack data covers (later ones may not be published yet)
            prices = prices[(prices.startTime >= stack.startTime.min()) & (prices.startTime <= stack.startTime.max())]
        rows += _setter_rows(price_setters(stack, prices, tmap))
    if todo:
        log.info("price setters: recomputed %s", ", ".join(todo))
    merged = {r[0]: r for r in keep}
    merged.update({r[0]: r for r in rows})
    out = {"version": SETTER_VERSION, "cats": SETTER_CATS, "none": NO_SETTER, "partSizes": sizes,
           "fields": ["halfHourSinceEpoch", "cat (-1 = none)", "side (1 offer, -1 bid)", "systemPrice"],
           "rows": [merged[k] for k in sorted(merged)]}
    store.write_json(path, out, compact=True)
    return out


def setter_summary(rows: list[list], dates: list[str]) -> dict:
    """Share of settlement periods set by each category, per settlement day (for the KPI tile and tests)."""
    if not rows:
        return {}
    df = pd.DataFrame(rows, columns=["hh", "cat", "side", "price"])
    df["day"] = _settlement_date(pd.to_datetime(df.hh * 1800, unit="s", utc=True))
    df["name"] = df.cat.map(lambda c: SETTER_CATS[c] if c >= 0 else NO_SETTER)
    t = df.pivot_table(index="day", columns="name", values="hh", aggfunc="count").reindex(dates).fillna(0)
    return {c: [int(v) for v in t[c]] for c in t.columns}


def write_units(store: Store, units: pd.DataFrame, tmap: dict, activity: dict) -> None:
    """Slim unit list for the explorer's search box (Elexon's own list is about 2 MB)."""
    rows = []
    for r in (units.itertuples() if not units.empty else []):
        uid = r.elexonBmUnit
        if not isinstance(uid, str) or not uid:
            continue
        name = getattr(r, "bmUnitName", None)
        rows.append([uid, name if isinstance(name, str) and name != uid else "", getattr(r, "leadPartyName", None) or "",
                     tmap.get(uid) or tech_of(None, None, uid), _num(getattr(r, "generationCapacity", None), 0),
                     _num(getattr(r, "demandCapacity", None), 0), _num(activity.get(uid, 0), 0) or 0])
    rows.sort(key=lambda x: (-x[6], x[0]))
    store.write_json(f"{store.root}/web/bm/units.json",
                     {"fields": ["unit", "name", "leadParty", "tech", "genCapMW", "demCapMW", "acceptedMWh"], "units": rows},
                     compact=True)


def battery_bm(store: Store, registry: dict[str, DatasetSpec], units: pd.DataFrame, dates: list[str]) -> dict:
    """What battery BM units earned per MW per day over the summary window: the best quarter of units and the fleet
    average. Accepted energy is valued at the half-hour's market price (see export_flex.bm_revenue)."""
    from .export_flex import TOP_SHARE, bm_revenue, reference_price
    if not dates:
        return {}
    lo = pd.Timestamp(dates[0], tz=TZ).tz_convert("UTC")
    hi = (pd.Timestamp(dates[-1], tz=TZ) + pd.Timedelta(days=1)).tz_convert("UTC")
    get = lambda name: store.read(registry[name], lo, hi) if name in registry else pd.DataFrame()
    cash, vol = get("bm_cashflows"), get("bm_volumes")
    ref = reference_price(get("market_index_mid"), get("da_gb_n2ex"))
    fleet, mw, n, top = bm_revenue(cash, units, vol, ref)
    as_list = lambda s: [_num(s.get(d), 1) if d in s.index else None for d in dates]
    return {"top": as_list(top), "fleet": as_list(fleet), "fleetMW": round(mw), "units": n, "topShare": TOP_SHARE}


def margin_rows(margin: pd.DataFrame, prices: pd.DataFrame) -> list[list]:
    """[half-hours since epoch, de-rated margin MW, LoLP, lead time h, imbalance price] per settlement period.
    Each period uses the forecast with the shortest lead time available (1 hour ahead once it is published), so
    periods in the next few hours show the latest longer-range forecast."""
    if margin.empty:
        return []
    m = (margin.dropna(subset=["deratedMargin"]).sort_values(["startTime", "forecastHorizon"])
         .drop_duplicates("startTime"))
    if not prices.empty:
        p = prices[["startTime", "systemSellPrice"]].drop_duplicates("startTime")
        m = m.merge(p, on="startTime", how="left")
    else:
        m = m.assign(systemSellPrice=None)
    return [[int(r.startTime.timestamp() // 1800), _num(r.deratedMargin, 0), _num(r.lossOfLoadProbability, 4),
             int(r.forecastHorizon), _num(r.systemSellPrice, 2)] for r in m.itertuples()]


def write_margin(store: Store, registry: dict[str, DatasetSpec], now) -> int:
    if "derated_margin" not in registry:
        return 0
    margin = store.read(registry["derated_margin"], None, now + pd.Timedelta(days=1))
    prices = store.read(registry["system_prices"], margin.startTime.min() if not margin.empty else now, now + pd.Timedelta(days=1))
    rows = margin_rows(margin, prices)
    store.write_json(f"{store.root}/web/bm/margin.json", {
        "fields": ["halfHourSinceEpoch", "deratedMarginMW", "lossOfLoadProbability", "leadTimeHours", "imbalancePrice"],
        "rows": rows}, compact=True)
    return len(rows)


# ---------------------------------------------------------------- balancing costs (NESO)

# chart category -> NESO columns summed into it; order = stacking/legend order
COST_CATS = {
    "Constraints": ["constraints"],
    "Energy imbalance": ["energyImbalance"],
    "Reserve": ["positiveReserve", "negativeReserve"],
    "Frequency control": ["frequencyControl"],
    "Other": ["other"],
}


def cost_days(costs: pd.DataFrame) -> dict:
    """Daily totals (£k) per category by settlement day (UK), with the number of settlement periods behind each day
    so the page can mark days NESO has only partly published."""
    out = {"cats": list(COST_CATS), "days": [], "periods": [], "values": {c: [] for c in COST_CATS}}
    if costs.empty:
        return out
    df = costs.drop_duplicates("startTime").copy()
    df["day"] = _settlement_date(df.startTime)
    for c, cols in COST_CATS.items():
        df[c] = df[[x for x in cols if x in df]].sum(axis=1, min_count=1)
    g = df.groupby("day")
    tot = g[list(COST_CATS)].sum(min_count=1)
    n = g.size()
    out["days"] = list(tot.index)
    out["periods"] = [int(v) for v in n.reindex(tot.index)]
    for c in COST_CATS:
        out["values"][c] = [_num(v / 1000, 1) for v in tot[c]]
    return out


def write_costs(store: Store, registry: dict[str, DatasetSpec], now) -> int:
    if "balancing_costs" not in registry:
        return 0
    costs = store.read(registry["balancing_costs"], None, now + pd.Timedelta(days=1))
    data = cost_days(costs)
    store.write_json(f"{store.root}/web/bm/costs.json", {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "unit": "£k per settlement day", **data,
        "attribution": attribution("neso_sql")}, compact=True)
    return len(data["days"])


def write_bm(store: Store, registry: dict[str, DatasetSpec], now=None) -> dict:
    now = pd.Timestamp(now or datetime.now(timezone.utc)).tz_convert("UTC")
    units = load_bmunits(store)
    tmap = tech_map(units)
    summary = build_summary(store, registry, units, now)
    setters = update_price_setters(store, registry, tmap, now)
    summary["price_setter_counts"] = setter_summary(setters["rows"], summary["dates"])
    write_units(store, units, tmap, summary.pop("_activity"))
    summary["battery_bm"] = battery_bm(store, registry, units, summary["dates"])
    try:
        write_margin(store, registry, now)
    except Exception as e:                       # margin is optional: never block the rest of the balancing export
        log.warning("margin export failed: %s", e)
    try:
        write_costs(store, registry, now)
    except Exception as e:                       # costs are optional too
        log.warning("balancing costs export failed: %s", e)

    # stack files: write missing days within STACK_DAYS, always rewrite the most recent days, prune old
    today = now.tz_convert(TZ).normalize()
    wanted = [d.strftime("%Y-%m-%d") for d in pd.date_range(today - pd.Timedelta(days=STACK_DAYS - 1), today, freq="D")]
    stack_dir = f"{store.root}/web/bm/stack"
    existing = set()
    if store.fs.exists(stack_dir):
        existing = {p.rsplit("/", 1)[-1][:-5] for p in store.fs.ls(stack_dir, detail=False) if p.endswith(".json")}
    recent = set(wanted[-REWRITE_RECENT_DAYS:])
    todo = [d for d in wanted if d not in existing or d in recent]
    written = []
    if todo:
        lo = pd.Timestamp(todo[0], tz=TZ).tz_convert("UTC")
        hi = (pd.Timestamp(todo[-1], tz=TZ) + pd.Timedelta(days=1)).tz_convert("UTC")
        stack = store.read(registry["bm_stack"], lo, hi)
        prices = store.read(registry["system_prices"], lo, hi)
        for d in todo:
            data = stack_day(stack, prices, tmap, d)
            if data["periods"]:
                store.write_json(f"{stack_dir}/{d}.json", data, compact=True)
                written.append(d)
    for d in existing - set(wanted):
        store.fs.rm(f"{stack_dir}/{d}.json")
    available = sorted((existing | set(written)) & set(wanted))

    out = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **summary,
        "stack_dates": available,
        "attribution": [attribution("elexon_bm")],
        "notes": [
            "Indicative data from Elexon's settlement calculations: values can change in later settlement runs.",
            "Volumes are accepted bid/offer volumes per BM unit (offers positive, bids negative), from Elexon's indicative volumes.",
            "Cashflows: positive = paid to the unit, negative = paid by the unit.",
            "Technology comes from Elexon's BM unit reference data. Batteries have no fuel type there, so they are "
            "identified from unit names, lead parties and unit codes (best effort); Other includes nuclear, coal, "
            "demand-side and aggregated units, and units without a fuel type.",
            "Price setter = the technology of the accepted action(s) carrying the final, most expensive MWh left after "
            "tagging (the PAR volume), which sets the imbalance price.",
        ],
    }
    store.write_json(f"{store.root}/web/bm/summary.json", out, compact=True)
    log.info("wrote web/bm/summary.json; stack days written: %s", written)
    return out
