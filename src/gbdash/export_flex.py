"""Web JSON for the Flexibility & capacity tab (web/flex/summary.json).

Three parts:
  * battery   what 1 MW of a 2-hour battery could have earned per day from each revenue stream, on its own,
              at the market's own prices (price signals, an upper bound), plus the Capacity Market as an add-on
  * services  daily average clearing price and cleared MW per ancillary-service product (EAC auctions)
  * cm        Capacity Market auctions: clearing price, target vs awarded, capacity won by fuel type

Battery streams (£ per MW per day; each assumes the battery does only that one thing all day):
  (ancillary services are counted per EFA day, 23:00-23:00 UK time; the others per settlement day from midnight)
  Dynamic Containment / Moderation / Regulation   high + low product held together, every EFA block:
                                                  sum over blocks of block hours x (high price + low price)
  Quick Reserve, Balancing Reserve                positive + negative product every half hour: sum of 0.5 h x prices
  Wholesale arbitrage                             GB day-ahead (N2EX hourly), perfect foresight: the best hour-by-hour
                                                  schedule for the day (see optimise_day): 1 MW in or out per hour, at most
                                                  2 MWh stored, starts and ends the day empty, at most two full cycles,
                                                  88 % round trip (lost on the way out)
  Capacity Market (add-on)                        paid on top of the others: T-4 clearing price for that delivery year x the 2-hour storage
                                                  de-rating factor, spread evenly over the year
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timezone

import pandas as pd

from .export_bm import TZ, tech_map
from .registry import DatasetSpec
from .sources import attribution
from .storage import Store

log = logging.getLogger(__name__)

START = "2024-01-01"
ROUND_TRIP = 0.88
DURATION_H = 2
MAX_CYCLES = 2

PRODUCTS = {
    # code: (service, direction label)
    "DCH": ("Dynamic Containment", "high"), "DCL": ("Dynamic Containment", "low"),
    "DMH": ("Dynamic Moderation", "high"), "DML": ("Dynamic Moderation", "low"),
    "DRH": ("Dynamic Regulation", "high"), "DRL": ("Dynamic Regulation", "low"),
    "PQR": ("Quick Reserve", "positive"), "NQR": ("Quick Reserve", "negative"),
    "PSR": ("Slow Reserve", "positive"), "NSR": ("Slow Reserve", "negative"),
    "PBR": ("Balancing Reserve", "positive"), "NBR": ("Balancing Reserve", "negative"),
}
# Order = stacking/legend order, checked with the palette validator.
CM_STREAM = "Capacity Market (add-on)"
STREAMS = ["Dynamic Containment", "Dynamic Moderation", "Dynamic Regulation", "Quick Reserve",
           "Balancing Reserve", "Wholesale arbitrage", CM_STREAM]
# Price signals: what 1 MW earns at the market's own prices if it does that one thing all day (an upper bound).
# Add-on: paid on top of whatever else the battery does. (What batteries actually earned in the Balancing
# Mechanism is on the Balancing tab: bm_revenue() below is used by export_bm.)
KIND = {s: "signal" for s in STREAMS} | {CM_STREAM: "addon"}
TOP_SHARE = 0.25

CM_FUEL_GROUPS = {
    "Gas": ["Gas"], "Interconnector": ["Interconnector"], "Nuclear": ["Nuclear"],
    "Battery": ["Storage - Battery"], "Pumped storage": ["Storage - Pumped", "Storage - Compressed Air"],
    "DSR": ["DSR"], "Coal & oil": ["Coal", "Oil", "Diesel", "Distillate", "Coal mine methane"],
    "Renewables & waste": ["Hydro", "Onshore Wind", "Offshore Wind", "Solar", "Biomass", "Bio-fuel", "Waste"],
}
CM_GROUP_ORDER = list(CM_FUEL_GROUPS) + ["Not stated"]


def _num(v, nd=2):
    if v is None or pd.isna(v) or (isinstance(v, float) and math.isinf(v)):
        return None
    return round(float(v), nd)


def _day(ts: pd.Series) -> pd.Series:
    return ts.dt.tz_convert(TZ).dt.strftime("%Y-%m-%d")


def _efa_day(ts: pd.Series) -> pd.Series:
    """Ancillary services run on EFA days, 23:00 to 23:00 UK time, named after the calendar day they mostly cover."""
    return (ts.dt.tz_convert(TZ) + pd.Timedelta(hours=1)).dt.strftime("%Y-%m-%d")


def _series(s: pd.Series, days: list[str], nd=1) -> list:
    s = s.reindex(days)
    return [_num(v, nd) for v in s]


# ---------------------------------------------------------------- battery streams

def service_revenue(auctions: pd.DataFrame) -> pd.DataFrame:
    """£/MW/day per service, holding both directions of the service in every window of the day.
    A day only counts if every window of it has both directions (otherwise the figure would be too low)."""
    if auctions.empty:
        return pd.DataFrame()
    a = auctions[auctions["product"].isin(PRODUCTS)].copy()
    a["service"] = a["product"].map(lambda p: PRODUCTS[p][0])
    a["hours"] = (a.endTime - a.startTime).dt.total_seconds() / 3600
    a["gbp"] = a.price * a.hours
    a["day"] = _efa_day(a.startTime)
    g = a.groupby(["day", "service"]).agg(gbp=("gbp", "sum"), hours=("hours", "sum"), n=("product", "nunique"))
    # complete day: 2 directions x 24 h (23/25 on clock-change days are rare enough to allow +-1 h)
    ok = (g.n == 2) & (g.hours >= 2 * 23 - 0.01)
    return g[ok].gbp.unstack("service")


def optimise_day(prices) -> float:
    """Best day-ahead arbitrage for a 1 MW / DURATION_H MWh battery over one day's hourly prices (£/MWh), in £.

    Each hour the battery either charges 1 MWh (pays the price), discharges 1 MWh from store (sells ROUND_TRIP MWh at
    the price) or does nothing, so it can never charge and discharge at once. It holds 0..DURATION_H MWh, starts and
    ends the day empty (so it must charge before it sells) and discharges at most MAX_CYCLES x DURATION_H MWh.
    Solved exactly by dynamic programming over (hour, energy stored, energy discharged so far): at most a few hundred
    states, so it is quick and has no solver to install."""
    cap, max_out = DURATION_H, MAX_CYCLES * DURATION_H
    best = {(0, 0): 0.0}                              # (stored MWh, discharged MWh so far) -> best £ so far
    for p in prices:
        nxt: dict[tuple[int, int], float] = {}
        for (soc, out), v in best.items():
            for d_soc, gain in ((0, 0.0), (1, -p), (-1, ROUND_TRIP * p)):
                s2, o2 = soc + d_soc, out + (1 if d_soc < 0 else 0)
                if 0 <= s2 <= cap and o2 <= max_out and nxt.get((s2, o2), -math.inf) < v + gain:
                    nxt[(s2, o2)] = v + gain
        best = nxt
    return max([v for (soc, _), v in best.items() if soc == 0], default=0.0)


def arbitrage_revenue(da: pd.DataFrame) -> pd.Series:
    """£/MW/day from optimise_day on each UK day's hourly day-ahead prices, in time order. Hours with no price are
    skipped; days with fewer than 20 hourly prices are left out."""
    if da.empty:
        return pd.Series(dtype=float)
    d = da.dropna(subset=["price"]).sort_values("startTime").assign(day=lambda x: _day(x.startTime))

    def one(p):
        return float("nan") if len(p) < 20 else optimise_day(p.to_numpy())
    return d.groupby("day").price.apply(one)


def reference_price(mid: pd.DataFrame, da: pd.DataFrame) -> pd.Series:
    """Half-hourly market price to value BM energy at: the MIP, falling back to the hourly day-ahead price."""
    from .mip import mip_series
    ref = mip_series(mid)
    if not da.empty:
        hourly = da.dropna(subset=["price"]).set_index("startTime").price
        halves = pd.concat([hourly, hourly.set_axis(hourly.index + pd.Timedelta(minutes=30))]).sort_index()
        halves = halves[~halves.index.duplicated()]
        ref = ref.combine_first(halves)
    return ref


def bm_revenue(cash: pd.DataFrame, units: pd.DataFrame, vol: pd.DataFrame | None = None,
               ref: pd.Series | None = None) -> tuple[pd.Series, float, int, pd.Series]:
    """Battery BM margin per MW, per settlement day: (fleet average, fleet MW, units, top-quarter average).
    The fleet average divides by the whole fleet's capacity; the top quarter is the mean of each unit's own margin per
    MW over the best TOP_SHARE of battery units that day, idle units counting as zero.

    margin = cashflow - accepted MWh x reference price, per unit, half hour and side. For an offer (MWh > 0, paid to
    the unit) that is the premium over the market; for a bid (MWh < 0, usually paid by the unit) it is the market value
    of the energy taken in less the bid paid. Without volumes or prices it falls back to the plain cashflow."""
    empty = pd.Series(dtype=float)
    if cash.empty or units.empty:
        return empty, 0.0, 0, empty
    tmap = tech_map(units)
    cap = pd.to_numeric(units.get("generationCapacity"), errors="coerce")
    bat = units.assign(cap=cap)[[tmap.get(u) == "Battery" for u in units.elexonBmUnit]]
    bat = bat[bat.cap > 0]
    mw = float(bat.cap.sum())
    if mw <= 0:
        return empty, 0.0, 0, empty
    ids = set(bat.elexonBmUnit)
    c = cash[cash.bmUnit.isin(ids)]
    c = (c if "side" in c else c.assign(side="all"))[["startTime", "bmUnit", "side", "totalCashflow"]]
    if vol is not None and not vol.empty and ref is not None and not ref.empty:
        v = vol[vol.bmUnit.isin(ids)][["startTime", "bmUnit", "side", "totalVolumeAccepted"]]
        c = c.merge(v, on=["startTime", "bmUnit", "side"], how="outer")
        c["totalCashflow"] = c.totalCashflow.fillna(0.0)
        price = c.startTime.map(ref)
        c["value"] = c.totalCashflow - (c.totalVolumeAccepted.fillna(0.0) * price).fillna(0.0)
    else:
        c = c.assign(value=c.totalCashflow)
    c = c.assign(day=_day(c.startTime))
    per_day = c.groupby("day").value.sum() / mw
    # days with no BM data at all must stay empty rather than 0
    have = sorted(set(_day(cash.startTime)))
    caps = bat.set_index("elexonBmUnit").cap
    per_unit = (c.groupby(["day", "bmUnit"]).value.sum().unstack("bmUnit")
                .reindex(index=have, columns=caps.index).fillna(0.0) / caps)
    k = max(1, math.ceil(len(caps) * TOP_SHARE))
    top = per_unit.apply(lambda r: r.nlargest(k).mean(), axis=1)
    return per_day.reindex(have).fillna(0.0), mw, len(bat), top


def cm_revenue(cm: pd.DataFrame, days: list[str]) -> pd.Series:
    """£/MW/day for a 2-hour battery holding a T-4 agreement for the delivery year that contains the day."""
    if cm.empty:
        return pd.Series(dtype=float)
    t4 = cm[(cm.auctionType == "T-4") & cm.clearingPrice.notna() & cm.derate2h.notna()]
    rate = {int(r.startTime.year): r.clearingPrice * 1000 * r.derate2h / 365 for r in t4.itertuples()}
    out = {}
    for d in days:
        ts = pd.Timestamp(d)
        dy = ts.year if ts.month >= 10 else ts.year - 1
        if dy in rate:
            out[d] = rate[dy]
    return pd.Series(out, dtype=float)


# ---------------------------------------------------------------- capacity market

def cm_section(cm: pd.DataFrame, cap: pd.DataFrame) -> dict:
    if cm.empty:
        return {"auctions": [], "groups": CM_GROUP_ORDER}
    group_of = {f: g for g, fs in CM_FUEL_GROUPS.items() for f in fs}
    by = {}
    if not cap.empty:
        c = cap.assign(group=cap.fuel.map(lambda f: group_of.get(f, "Not stated")))
        by = c.groupby(["auction", "group"]).obligationMW.sum().unstack("group").to_dict("index")
    rows = []
    for r in cm.sort_values(["startTime", "auctionType"]).itertuples():
        mix = by.get(r.auction, {})
        rows.append({
            "name": r.auction, "type": r.auctionType, "deliveryYear": r.deliveryYear,
            "price": _num(r.clearingPrice, 2), "targetMW": _num(r.targetMW, 0), "awardedMW": _num(r.awardedMW, 0),
            "derate": {"1h": _num(r.derate1h, 4), "2h": _num(r.derate2h, 4), "4h": _num(r.derate4h, 4)},
            "mixMW": {g: _num(mix.get(g), 0) for g in CM_GROUP_ORDER if mix.get(g) and not pd.isna(mix.get(g))},
        })
    return {"auctions": rows, "groups": CM_GROUP_ORDER}


# ---------------------------------------------------------------- write

def build_flex(store: Store, registry: dict[str, DatasetSpec], now=None) -> dict:
    now = pd.Timestamp(now or datetime.now(timezone.utc)).tz_convert("UTC")
    start = pd.Timestamp(START, tz=TZ).tz_convert("UTC")
    end = now + pd.Timedelta(days=2)
    read = lambda name, s=start, e=end: store.read(registry[name], s, e) if name in registry else pd.DataFrame()
    auctions, da = read("as_auctions"), read("da_gb_n2ex")
    cm, cap = read("cm_auctions", None, None), read("cm_capacity", None, None)

    svc = service_revenue(auctions)
    arb = arbitrage_revenue(da)
    known = set(svc.index) | set(arb.index)
    if not known:
        days = []
    else:
        days = list(pd.date_range(min(known), max(known), freq="D").strftime("%Y-%m-%d"))
    cmr = cm_revenue(cm, days)

    streams = {}
    for s in STREAMS[:5]:
        streams[s] = _series(svc[s], days) if s in svc else [None] * len(days)
    streams["Wholesale arbitrage"] = _series(arb, days)
    streams[CM_STREAM] = _series(cmr, days)

    # ancillary-service prices and volumes per product: daily averages (volume-weighted by hours)
    svc_daily = {}
    if not auctions.empty:
        a = auctions[auctions["product"].isin(PRODUCTS)].copy()
        a["hours"] = (a.endTime - a.startTime).dt.total_seconds() / 3600
        a["day"] = _efa_day(a.startTime)
        a["pw"], a["vw"] = a.price * a.hours, a.volume * a.hours
        g = a.groupby(["product", "day"])[["pw", "vw", "hours"]].sum()
        for p in PRODUCTS:
            if p not in g.index.get_level_values(0):
                continue
            x = g.loc[p]
            svc_daily[p] = {"price": _series(x.pw / x.hours, days, 2), "volume": _series(x.vw / x.hours, days, 0)}

    latest_auction = None
    if not auctions.empty:
        latest_auction = _efa_day(pd.Series([auctions.startTime.max()])).iloc[0]

    return {
        "updated": now.isoformat(),
        "days": days,
        "battery": {
            "streams": streams, "order": STREAMS, "kind": KIND,
            "assumptions": {"durationHours": DURATION_H, "roundTrip": ROUND_TRIP, "maxCycles": MAX_CYCLES},
        },
        "services": {
            "products": {p: {"service": s, "direction": d} for p, (s, d) in PRODUCTS.items() if p in svc_daily},
            "daily": svc_daily, "latestDeliveryDay": latest_auction,
        },
        "cm": cm_section(cm, cap),
        "attribution": [a for a in {attribution("neso_sql"), attribution("neso")} if a],
    }


def write_flex(store: Store, registry: dict[str, DatasetSpec], now=None) -> dict:
    out = build_flex(store, registry, now=now)
    store.write_json(f"{store.root}/web/flex/summary.json", out, compact=True)
    log.info("flex: %d days, %d auctions", len(out["days"]), len(out["cm"]["auctions"]))
    return out
