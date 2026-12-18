"""Balancing Mechanism data from Elexon's Insights API.

Datasets (options.kind):
  stack      - the indicative imbalance price stack: every accepted offer/bid (and non-BM action) that
               fed the system price, per settlement period. One request per period and side.
  volumes    - total accepted volume per BM unit, period and side (indicative "Tagged" data type,
               which equals the sum over that unit's acceptances).
  cashflows  - indicative cashflow per BM unit, period and side.

Settlement periods count half-hours from UK local midnight (46/50 on clock-change days).
For volumes/cashflows a whole day is one request; short windows use per-period requests instead,
so the half-hourly updates stay light.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Iterator

import pandas as pd

from ..registry import DatasetSpec
from .elexon import ElexonClient

log = logging.getLogger(__name__)

TZ = "Europe/London"
SIDES = ("offer", "bid")
FLAG_FIELDS = ("soFlag", "cadlFlag", "storProviderFlag", "repricedIndicator")


def settlement_periods(start: datetime, end: datetime) -> list[tuple[str, int, pd.Timestamp]]:
    """(settlementDate, settlementPeriod, startTime UTC) for every half-hour starting in [start, end)."""
    first = pd.Timestamp(start).tz_convert("UTC").ceil("30min")
    stamps = pd.date_range(first, pd.Timestamp(end).tz_convert("UTC"), freq="30min", inclusive="left")
    out = []
    for t in stamps:
        local = t.tz_convert(TZ)
        midnight = pd.Timestamp(local.date(), tz=TZ).tz_convert("UTC")
        sp = int((t - midnight) / pd.Timedelta(minutes=30)) + 1
        out.append((local.date().isoformat(), sp, t))
    return out


def _flags_to_int(df: pd.DataFrame) -> pd.DataFrame:
    for f in FLAG_FIELDS:
        if f in df.columns:
            df[f] = df[f].map({True: 1, False: 0})
    return df


class ElexonBMClient(ElexonClient):
    def fetch(self, spec: DatasetSpec, start: datetime, end: datetime) -> Iterator[pd.DataFrame]:
        kind = spec.options["kind"]
        periods = settlement_periods(start, end)
        if not periods:
            return
        by_date: dict[str, list] = {}
        for d, sp, t in periods:
            by_date.setdefault(d, []).append((sp, t))

        for d, sps in by_date.items():
            if kind == "stack":
                frames = []
                for sp, _ in sps:
                    for side in SIDES:
                        rows = self._get(f"/balancing/settlement/stack/all/{side}/{d}/{sp}", {})
                        if rows:
                            frames.append(pd.DataFrame(rows).assign(side=side))
                df = _flags_to_int(pd.concat(frames, ignore_index=True)) if frames else pd.DataFrame()
            elif kind in ("volumes", "cashflows"):
                df = self._per_unit(kind, d, [sp for sp, _ in sps])
            else:  # pragma: no cover - config error
                raise ValueError(f"unknown elexon_bm kind {kind!r}")
            log.info("%s %s (%d periods): %d rows", spec.name, d, len(sps), len(df))
            yield df

    def _per_unit(self, kind: str, d: str, sps: list[int]) -> pd.DataFrame:
        base = "/balancing/settlement/indicative/" + ("volumes" if kind == "volumes" else "cashflows") + "/all"
        whole_day = len(sps) >= 16  # one big request beats many small ones
        frames = []
        for side in SIDES:
            paths = [f"{base}/{side}/{d}"] if whole_day else [f"{base}/{side}/{d}/{sp}" for sp in sps]
            for p in paths:
                rows = self._get(p, {})
                if not rows:
                    continue
                df = pd.DataFrame(rows)
                if whole_day:
                    df = df[df["settlementPeriod"].isin(sps)]
                if kind == "volumes":
                    # "Tagged" = total accepted volume of the unit (sum over its acceptances)
                    df = df[df["dataType"] == "Tagged"]
                    df = df[df["totalVolumeAccepted"].fillna(0) != 0]
                else:
                    df = df[df["totalCashflow"].fillna(0) != 0]
                frames.append(df.assign(side=side))
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


# ---------------- BM unit reference data (cached in the store) ----------------

REF_PATH = "ref/bmunits.json"


def load_bmunits(store, client: ElexonClient | None = None, max_age_hours: float = 24) -> pd.DataFrame:
    """BM unit reference table (fuel type, lead party, capacity), refreshed at most daily."""
    import json
    path = f"{store.root}/{REF_PATH}"
    cached = None
    if store.fs.exists(path):
        with store.fs.open(path, "rb") as f:
            cached = json.loads(f.read())
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(cached["fetched_at"])).total_seconds() / 3600
        if age < max_age_hours:
            return pd.DataFrame(cached["units"])
    try:
        rows = (client or ElexonClient())._get("/reference/bmunits/all", {})
    except Exception as exc:  # keep working from the cache if Elexon is unavailable
        if cached:
            log.warning("BM unit reference refresh failed (%s); using cache", exc)
            return pd.DataFrame(cached["units"])
        raise
    keep = ["elexonBmUnit", "nationalGridBmUnit", "bmUnitName", "fuelType", "bmUnitType", "leadPartyName",
            "generationCapacity", "demandCapacity", "gspGroupName"]
    units = [{k: r.get(k) for k in keep} for r in rows]
    store.write_json(path, {"fetched_at": datetime.now(timezone.utc).isoformat(), "units": units}, compact=True)
    return pd.DataFrame(units)
