"""Exports for the Balancing tab.

web/bm/summary.json          daily accepted volumes and cashflows by technology (last SUMMARY_DAYS days),
                             top units and parties for 7 and 30 days, list of available stack days
web/bm/stack/YYYY-MM-DD.json the imbalance price stack for each settlement period of one day
                             (only the last STACK_DAYS days are kept)
"""
from __future__ import annotations

import logging
import math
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
TECHS = ["Gas", "Wind", "Pumped storage", "Other (incl. batteries)", "Interconnector", "Biomass", "Unmapped", "Hydro"]
FUEL_TO_TECH = {
    "CCGT": "Gas", "OCGT": "Gas", "WIND": "Wind", "PS": "Pumped storage", "NPSHYD": "Hydro",
    "BIOMASS": "Biomass", "NUCLEAR": "Other (incl. batteries)", "COAL": "Other (incl. batteries)",
    "OIL": "Other (incl. batteries)", "OTHER": "Other (incl. batteries)",
}
NON_BM = "Non-BM (DISBSAD)"

# stack flag bits
F_SO, F_CADL, F_STOR, F_REPRICED, F_PAR, F_TAGGED = 1, 2, 4, 8, 16, 32


def tech_of(fuel, unit_type, unit_id: str = "") -> str:
    if isinstance(fuel, str) and fuel:
        if fuel.startswith("INT"):
            return "Interconnector"
        return FUEL_TO_TECH.get(fuel, "Other (incl. batteries)")
    if unit_type == "I" or str(unit_id).startswith("I_"):
        return "Interconnector"
    if unit_type in ("V", "S") or str(unit_id).startswith(("V__", "2__")):
        # virtual lead party (often batteries / demand response) and supplier units
        return "Other (incl. batteries)"
    return "Unmapped"


def tech_map(units: pd.DataFrame) -> dict[str, str]:
    if units.empty:
        return {}
    return {r.elexonBmUnit: tech_of(r.fuelType, r.bmUnitType, r.elexonBmUnit) for r in units.itertuples()}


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

    return {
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


def write_bm(store: Store, registry: dict[str, DatasetSpec], now=None) -> dict:
    now = pd.Timestamp(now or datetime.now(timezone.utc)).tz_convert("UTC")
    units = load_bmunits(store)
    tmap = tech_map(units)
    summary = build_summary(store, registry, units, now)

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
            "Technology comes from Elexon's BM unit reference data; units without a fuel type are shown as Unmapped "
            "(or Other for virtual and supplier units, which include many batteries).",
        ],
    }
    store.write_json(f"{store.root}/web/bm/summary.json", out, compact=True)
    log.info("wrote web/bm/summary.json; stack days written: %s", written)
    return out
