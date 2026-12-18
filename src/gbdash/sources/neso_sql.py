"""NESO Data Portal tables read through the CKAN SQL API (datastore_search_sql).

Used where a resource is too large to download whole each run, or where the results are spread over
several resources:

  options.kind = eac          Ancillary-service auction results (Enduring Auction Capability): cleared volume and
                              clearing price per product and delivery window. NESO keeps the current financial
                              year in one resource and earlier years in "(Archive)" resources of the same dataset,
                              so the resources are found by name each run and all queried for the time window.
  options.kind = cm_auctions  Capacity Market auctions: clearing price, target and volume awarded, plus the
                              storage de-rating factors (1 h, 2 h, 4 h) used in each auction. Small; read whole.
  options.kind = cm_capacity  Capacity Market obligations awarded per auction and primary fuel type. Summed on
                              NESO's side from the CM Register's CMU table; read whole.

NESO asks API users to keep to at most two Datastore requests a minute (and one catalogue request a second), so SQL
calls are spaced MIN_SQL_INTERVAL_S apart, and only the EAC resources whose financial year overlaps the window are
queried. The Capacity Market tables only need refreshing daily (options.refresh_hours in config/datasets.yaml).

Capacity Market rows carry startTime = 1 October of the delivery year (the start of the CM delivery year), so
they fit the store's time-partitioned layout.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from typing import Iterator

import pandas as pd

from ..http import make_session
from ..registry import DatasetSpec

log = logging.getLogger(__name__)

API = "https://api.neso.energy/api/3/action"

EAC_PACKAGE = "eac-auction-results"
MIN_SQL_INTERVAL_S = 31.0          # NESO guidance: max 2 Datastore requests per minute
CM_PACKAGE = "capacity-market-register"


def parse_auction_name(name: str) -> tuple[pd.Timestamp | None, str | None, str | None]:
    """'2029-30 (T-4) Four Year Ahead Capacity Auction' -> (2029-10-01 UTC, 'T-4', '2029/30')."""
    m = re.match(r"\s*(\d{4})-(\d{2})\s*\(([^)]+)\)", str(name or ""))
    if not m:
        return None, None, None
    y = int(m.group(1))
    return pd.Timestamp(year=y, month=10, day=1, tz="UTC"), m.group(3).strip(), f"{y}/{m.group(2)}"


def fy_range(resource_name: str) -> tuple[pd.Timestamp, pd.Timestamp] | None:
    """'... Results Summary FY2025 (Archive)' covers 1 Apr 2025 - 1 Apr 2026 (UK financial year, in UTC with a
    day of slack either side). The current, unnamed resource returns None: it is always queried."""
    m = re.search(r"FY\s?(\d{4})", resource_name)
    if not m:
        return None
    y = int(m.group(1))
    return pd.Timestamp(year=y, month=3, day=31, tz="UTC"), pd.Timestamp(year=y + 1, month=4, day=2, tz="UTC")


class NesoSqlClient:
    _last_sql = 0.0                     # shared by every client in the process

    def __init__(self, session=None, timeout: float = 120, min_interval: float = MIN_SQL_INTERVAL_S):
        self.session = session or make_session()
        self.timeout = timeout
        self.min_interval = min_interval
        self._resources: dict[str, list[dict]] = {}

    # ------------------------------------------------------------------ http
    def _get(self, action: str, **params) -> dict:
        resp = self.session.get(f"{API}/{action}", params=params, timeout=self.timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f"NESO {action} -> {resp.status_code}: {resp.text[:300]}")
        body = resp.json()
        if not body.get("success"):
            raise RuntimeError(f"NESO {action} failed: {str(body.get('error'))[:300]}")
        return body["result"]

    def sql(self, query: str) -> pd.DataFrame:
        wait = NesoSqlClient._last_sql + self.min_interval - time.monotonic()
        if wait > 0 and NesoSqlClient._last_sql:
            log.info("NESO Datastore: waiting %.0f s (max 2 requests a minute)", wait)
            time.sleep(wait)
        try:
            rows = self._get("datastore_search_sql", sql=query).get("records", [])
        finally:
            NesoSqlClient._last_sql = time.monotonic()
        return pd.DataFrame(rows).drop(columns=["_full_text"], errors="ignore")

    def resources(self, package: str) -> list[dict]:
        if package not in self._resources:
            self._resources[package] = [r for r in self._get("package_show", id=package)["resources"]
                                        if r.get("datastore_active")]
        return self._resources[package]

    def resource_id(self, package: str, pattern: str, exclude: str | None = None) -> str:
        for r in self.resources(package):
            if re.search(pattern, r["name"], re.I) and not (exclude and re.search(exclude, r["name"], re.I)):
                return r["id"]
        raise RuntimeError(f"No resource matching '{pattern}' in NESO dataset {package}: "
                           f"{[r['name'] for r in self.resources(package)]}")

    # ------------------------------------------------------------------ fetch
    def fetch(self, spec: DatasetSpec, start: datetime, end: datetime) -> Iterator[pd.DataFrame]:
        kind = spec.options.get("kind")
        if kind == "eac":
            yield from self._eac(spec, start, end)
        elif kind == "cm_auctions":
            yield self._cm_auctions()
        elif kind == "cm_capacity":
            yield self._cm_capacity()
        else:
            raise ValueError(f"{spec.name}: unknown options.kind '{kind}' for source neso_sql")

    def _eac(self, spec: DatasetSpec, start: datetime, end: datetime) -> Iterator[pd.DataFrame]:
        """All 'Results Summary' resources (current year + archives; not the one-day 'Daily' copy)."""
        res = [r for r in self.resources(EAC_PACKAGE)
               if re.search(r"results summary", r["name"], re.I) and not re.search(r"daily", r["name"], re.I)]
        if not res:
            raise RuntimeError(f"No 'Results Summary' resources in NESO dataset {EAC_PACKAGE}")
        t0, t1 = pd.Timestamp(start).tz_convert("UTC"), pd.Timestamp(end).tz_convert("UTC")
        lo, hi = t0.strftime("%Y-%m-%dT%H:%M:%S"), t1.strftime("%Y-%m-%dT%H:%M:%S")
        for r in res:
            span = fy_range(r["name"])
            if span and (t1 <= span[0] or t0 >= span[1]):
                continue                     # archive for a financial year outside the window
            df = self.sql(
                'SELECT "deliveryStart","deliveryEnd","auctionProduct","serviceType","clearedVolume","clearingPrice",'
                f'"auctionID" FROM "{r["id"]}" WHERE "deliveryStart" >= \'{lo}\' AND "deliveryStart" < \'{hi}\'')
            if df.empty:
                continue
            log.info("%s: %s %s..%s -> %d rows", spec.name, r["name"], lo, hi, len(df))
            yield pd.DataFrame({
                # NESO publishes these timestamps without an offset; they are UTC (EFA block 1 starts at
                # 22:00 in summer and 23:00 in winter, i.e. 23:00 UK time all year).
                "startTime": pd.to_datetime(df.deliveryStart, utc=True),
                "endTime": pd.to_datetime(df.deliveryEnd, utc=True),
                "product": df.auctionProduct.astype(str),
                "service": df.serviceType.astype(str),
                "volume": pd.to_numeric(df.clearedVolume, errors="coerce"),
                "price": pd.to_numeric(df.clearingPrice, errors="coerce"),
                "auctionId": pd.to_numeric(df.auctionID, errors="coerce"),
            })

    def _cm_auctions(self) -> pd.DataFrame:
        static = self.sql(
            'SELECT "Auction Name" a, "Clearing Price_GBP per kW per year" p, "Auction Target Capacity_MW" t, '
            f'"Total Volume of Agreements Awarded" v FROM "{self.resource_id(CM_PACKAGE, r"auction static data")}"')
        der = self.sql(
            'SELECT "Auction Name" a, "Generating Technology Class" c, "De Rating Factor" d FROM '
            f'"{self.resource_id(CM_PACKAGE, r"de-?rating factors")}" WHERE "Generating Technology Class" IN '
            "('Storage (Duration 1h)','Storage (Duration 2h)','Storage (Duration 4h)')")
        piv = pd.DataFrame(columns=["a"])
        if not der.empty:
            der["d"] = pd.to_numeric(der.d, errors="coerce")
            der["h"] = der.c.str.extract(r"(\d+)h")[0]
            piv = der.pivot_table(index="a", columns="h", values="d", aggfunc="first").reset_index()
        out = static.merge(piv, on="a", how="left")
        parsed = out.a.map(parse_auction_name)
        return pd.DataFrame({
            "startTime": [p[0] for p in parsed],
            "auction": out.a.astype(str),
            "auctionType": [p[1] for p in parsed],
            "deliveryYear": [p[2] for p in parsed],
            "clearingPrice": pd.to_numeric(out.p, errors="coerce"),
            "targetMW": pd.to_numeric(out.t, errors="coerce"),
            "awardedMW": pd.to_numeric(out.v, errors="coerce"),
            "derate1h": pd.to_numeric(out.get("1"), errors="coerce") if "1" in out else None,
            "derate2h": pd.to_numeric(out.get("2"), errors="coerce") if "2" in out else None,
            "derate4h": pd.to_numeric(out.get("4"), errors="coerce") if "4" in out else None,
        }).dropna(subset=["startTime"])

    def _cm_capacity(self) -> pd.DataFrame:
        # "Auction Acquired Capacity Obligation" (not De-Rated Capacity) is what was won in that auction: its total
        # matches NESO's published result for each auction.
        df = self.sql(
            'SELECT "Auction Name" a, "Primary Fuel Type" f, SUM("Auction Acquired Capacity Obligation") mw, COUNT(*) n '
            f'FROM "{self.resource_id(CM_PACKAGE, r"^capacity market unit \(cmu\)$")}" '
            "WHERE \"Capacity Agreement Awarded\" = 'Yes' GROUP BY 1, 2")
        parsed = df.a.map(parse_auction_name)
        return pd.DataFrame({
            "startTime": [p[0] for p in parsed],
            "auction": df.a.astype(str),
            "fuel": df.f.fillna("Not stated").astype(str),
            "obligationMW": pd.to_numeric(df.mw, errors="coerce"),
            "units": pd.to_numeric(df.n, errors="coerce"),
        }).dropna(subset=["startTime"])
