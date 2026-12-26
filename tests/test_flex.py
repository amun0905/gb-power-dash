"""Flexibility & capacity tab: NESO SQL client and the battery revenue maths.
Fixture rows follow NESO's real field names and values (EAC results for the 19 Dec 2026 EFA day,
Capacity Market static data and de-rating factors)."""
import json
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import pandas as pd
import pytest
import responses

from gbdash.export_flex import (arbitrage_revenue, bm_revenue, cm_revenue, service_revenue, write_flex)
from gbdash.registry import load_registry
from gbdash.pipeline import update
from gbdash.sources.neso_sql import API, NesoSqlClient, fy_range, parse_auction_name
from gbdash.storage import Store
from gbdash.transform import normalise

REG = load_registry()
UTC = timezone.utc

DC_PRICES = {"DCH": [0.05, 4.0, 2.94, 1.0, 0.73, 0.2], "DCL": [1.5, 0.8, 0.6, 2.0, 3.1, 1.2]}
BLOCKS = ["2026-12-18T23:00:00", "2026-12-19T03:00:00", "2026-12-19T07:00:00", "2026-12-19T11:00:00",
          "2026-12-19T15:00:00", "2026-12-19T19:00:00", "2026-12-19T23:00:00"]


def eac_rows():
    rows = []
    for p, prices in DC_PRICES.items():
        for i, price in enumerate(prices):
            rows.append({"deliveryStart": BLOCKS[i], "deliveryEnd": BLOCKS[i + 1], "auctionProduct": p,
                         "serviceType": "Response", "clearedVolume": "1342", "clearingPrice": str(price), "auctionID": 3076})
    return rows


def sql_of(call) -> str:
    return parse_qs(urlparse(call.request.url).query)["sql"][0]


def add_package(package, resources):
    responses.add(responses.GET, f"{API}/package_show", match=[responses.matchers.query_param_matcher({"id": package})],
                  json={"success": True, "result": {"resources": resources}})


def test_parse_auction_name():
    assert parse_auction_name("2029-30 (T-4) Four Year Ahead Capacity Auction") == (
        pd.Timestamp("2029-10-01", tz="UTC"), "T-4", "2029/30")
    assert parse_auction_name("rubbish") == (None, None, None)


@responses.activate
def test_eac_queries_every_summary_resource_but_not_the_daily_copy():
    add_package("eac-auction-results", [
        {"id": "cur", "name": "NESO Response-Reserve Results Summary", "datastore_active": True},
        {"id": "fy25", "name": "NESO Response-Reserve Results Summary FY2025 (Archive)", "datastore_active": True},
        {"id": "daily", "name": "NESO Response-Reserve Daily Results Summary", "datastore_active": True},
        {"id": "units", "name": "NESO Response-Reserve Results By Unit", "datastore_active": True},
    ])
    responses.add(responses.GET, f"{API}/datastore_search_sql", json={"success": True, "result": {"records": eac_rows()}})
    responses.add(responses.GET, f"{API}/datastore_search_sql", json={"success": True, "result": {"records": []}})
    client = NesoSqlClient(min_interval=0)
    frames = list(client.fetch(REG["as_auctions"], datetime(2026, 3, 30, tzinfo=UTC), datetime(2026, 4, 2, tzinfo=UTC)))
    sqls = [sql_of(c) for c in responses.calls if "datastore_search_sql" in c.request.url]
    assert len(sqls) == 2 and '"cur"' in sqls[0] and '"fy25"' in sqls[1]
    # a window inside the current financial year only queries the current resource
    responses.add(responses.GET, f"{API}/datastore_search_sql", json={"success": True, "result": {"records": eac_rows()}})
    frames = list(client.fetch(REG["as_auctions"], datetime(2026, 12, 18, tzinfo=UTC), datetime(2026, 12, 21, tzinfo=UTC)))
    sqls = [sql_of(c) for c in responses.calls if "datastore_search_sql" in c.request.url]
    assert len(sqls) == 3 and '"cur"' in sqls[2]
    assert "'2026-12-18T00:00:00'" in sqls[2] and "'2026-12-21T00:00:00'" in sqls[2]
    df = normalise(frames[0], REG["as_auctions"])
    assert len(df) == 12 and df.startTime.min() == pd.Timestamp("2026-12-18T23:00Z")      # times are UTC
    assert df.loc[(df["product"] == "DCH") & (df.startTime == pd.Timestamp("2026-12-19T03:00Z")), "price"].item() == 4.0


@responses.activate
def test_cm_auctions_join_storage_derating():
    add_package("capacity-market-register", [
        {"id": "static", "name": "Capacity Market Auction Static Data", "datastore_active": True},
        {"id": "der", "name": "Capacity Market De-Rating Factors", "datastore_active": True},
    ])
    responses.add(responses.GET, f"{API}/datastore_search_sql", json={"success": True, "result": {"records": [
        {"a": "2029-30 (T-4) Four Year Ahead Capacity Auction", "p": "27.1", "t": "39400", "v": "40108.608"},
        {"a": "2030-31 (T-4) Four Year Ahead Capacity Auction", "p": None, "t": None, "v": None}]}})
    responses.add(responses.GET, f"{API}/datastore_search_sql", json={"success": True, "result": {"records": [
        {"a": "2029-30 (T-4) Four Year Ahead Capacity Auction", "c": "Storage (Duration 2h)", "d": "0.2231"},
        {"a": "2029-30 (T-4) Four Year Ahead Capacity Auction", "c": "Storage (Duration 4h)", "d": "0.4461"}]}})
    df = normalise(next(NesoSqlClient(min_interval=0).fetch(REG["cm_auctions"], None, None)), REG["cm_auctions"])
    r = df.set_index("auction").loc["2029-30 (T-4) Four Year Ahead Capacity Auction"]
    assert r.clearingPrice == 27.1 and r.derate2h == 0.2231 and pd.isna(r.derate1h) and r.auctionType == "T-4"
    assert r.startTime == pd.Timestamp("2029-10-01", tz="UTC") and len(df) == 2


@responses.activate
def test_cm_capacity_uses_awarded_obligation_by_fuel():
    add_package("capacity-market-register", [
        {"id": "cmu-hist", "name": "Capacity Market Unit (CMU) History", "datastore_active": True},
        {"id": "cmu", "name": "Capacity Market Unit (CMU)", "datastore_active": True}])
    responses.add(responses.GET, f"{API}/datastore_search_sql", json={"success": True, "result": {"records": [
        {"a": "2029-30 (T-4) Four Year Ahead Capacity Auction", "f": "Gas", "mw": "11112.028", "n": "175"},
        {"a": "2029-30 (T-4) Four Year Ahead Capacity Auction", "f": None, "mw": "50", "n": "3"}]}})
    df = normalise(next(NesoSqlClient(min_interval=0).fetch(REG["cm_capacity"], None, None)), REG["cm_capacity"])
    assert '"cmu"' in sql_of(responses.calls[-1]) and "Awarded\" = 'Yes'" in sql_of(responses.calls[-1])
    assert sorted(df.fuel) == ["Gas", "Not stated"] and df.obligationMW.sum() == pytest.approx(11162.028)


def _auctions_df(rows):
    df = pd.DataFrame(rows)
    return pd.DataFrame({"startTime": pd.to_datetime(df.deliveryStart, utc=True), "endTime": pd.to_datetime(df.deliveryEnd, utc=True),
                         "product": df.auctionProduct, "volume": df.clearedVolume.astype(float), "price": df.clearingPrice.astype(float)})


def test_service_revenue_full_efa_day_only():
    a = _auctions_df(eac_rows())
    rev = service_revenue(a)
    # the block from 23:00 on 18 Dec belongs to the EFA day 19 Dec
    assert list(rev.index) == ["2026-12-19"]
    assert rev.loc["2026-12-19", "Dynamic Containment"] == pytest.approx(4 * (sum(DC_PRICES["DCH"]) + sum(DC_PRICES["DCL"])))
    # a missing block makes the day incomplete, so it is left out rather than under-counted
    assert service_revenue(a.iloc[1:]).empty


def test_arbitrage_respects_order_capacity_and_cycles():
    from gbdash.export_flex import optimise_day
    flat = [50.0] * 24
    # cheap night, dear evening: charge 2 h, sell 2 h
    p = flat.copy(); p[3], p[4], p[17], p[18] = 10, 20, 150, 130
    assert optimise_day(p) == pytest.approx(0.88 * 280 - 30)
    # dear hours at the very start, cheap ones at the very end: it starts empty, so it cannot sell at the start, and
    # energy bought at the end has no later hour to be sold in; the flat hours in between are not worth a cycle
    p = flat.copy(); p[0], p[1], p[22], p[23] = 300, 300, 10, 10
    assert optimise_day(p) == pytest.approx(0.0)
    # two peaks: it cycles twice
    p = flat.copy(); p[2], p[3], p[7], p[8], p[12], p[13], p[17], p[18] = 10, 10, 200, 200, 10, 10, 200, 200
    assert optimise_day(p) == pytest.approx(2 * (0.88 * 400 - 20))
    assert optimise_day(flat) == 0                       # nothing worth doing
    da = pd.DataFrame({"startTime": pd.date_range("2026-12-18T00:00Z", periods=24, freq="h"), "price": flat})
    assert arbitrage_revenue(da.iloc[:10]).empty         # too few hours


def _replay(prices, plan):
    """Follow a schedule hour by hour: check the battery could do it and return the £ it makes."""
    soc = out = gbp = 0
    for p, a in zip(prices, plan, strict=True):
        if a == "C":
            soc += 1; gbp -= p
        elif a == "D":
            soc -= 1; out += 1; gbp += 0.88 * p
        assert 0 <= soc <= 2
    assert soc == 0 and out <= 4
    return gbp


def test_schedule_is_feasible_and_earns_the_stated_revenue():
    import random
    from gbdash.export_flex import optimise_schedule
    # GB day-ahead prices shaped like 3 Dec 2026: overnight charge, morning peak, midday top-up, evening peak
    p = [50.0] * 24
    p[2], p[3], p[7], p[8], p[10], p[11], p[16], p[17] = 10, 10, 200, 200, 20, 20, 300, 300
    v, plan = optimise_schedule(p)
    assert plan == "..CC...DD.CC....DD......" and v == pytest.approx(_replay(p, plan))
    assert optimise_schedule([50.0] * 24) == (0, "." * 24)
    # no cycling for its own sake when the price is zero all day
    assert optimise_schedule([0.0] * 24) == (0, "." * 24)
    rnd = random.Random(1)
    for _ in range(50):
        p = [rnd.uniform(-40, 250) for _ in range(24)]
        v, plan = optimise_schedule(p)
        assert v == pytest.approx(_replay(p, plan))


def test_schedules_cover_clock_changes_and_missing_hours():
    from gbdash.export_flex import arbitrage_schedules
    t = pd.date_range("2026-03-28T00:00Z", "2026-03-30T22:00Z", freq="h")
    da = pd.DataFrame({"startTime": t, "price": [float(i % 24) for i in range(len(t))]})
    s = arbitrage_schedules(da)
    assert [len(x) for x in s.schedule] == [24, 23, 24] and [len(x) for x in s.prices] == [24, 23, 24]
    t = pd.date_range("2026-10-24T23:00Z", "2026-10-25T23:00Z", freq="h")
    assert len(arbitrage_schedules(pd.DataFrame({"startTime": t, "price": 50.0})).schedule["2026-10-25"]) == 25
    # a missing hour keeps its place in the day, so later hours are not shifted
    da = pd.DataFrame({"startTime": pd.date_range("2026-12-18T00:00Z", periods=24, freq="h"), "price": 50.0})
    da.loc[[3, 4], "price"], da.loc[[17, 18], "price"] = 10.0, 200.0
    s = arbitrage_schedules(da.drop(index=10)).loc["2026-12-18"]
    assert s.schedule == "...CC............DD....." and s.prices[10] is None and s.prices[17] == 200.0


def test_bm_revenue_per_mw_of_battery_fleet():
    units = pd.DataFrame({"elexonBmUnit": ["T_PINFB-1", "E_ARNKB-2", "T_SEAB-1"], "fuelType": [None, None, "CCGT"],
                          "bmUnitType": ["T", "E", "T"], "bmUnitName": ["", "Hutton Battery Storage", "Saltend"],
                          "leadPartyName": ["Zenobe", "Flexitricity", "Triton"], "generationCapacity": ["60", "40", "400"]})
    cash = pd.DataFrame({"startTime": pd.to_datetime(["2026-12-17T10:00Z", "2026-12-17T11:00Z", "2026-12-17T12:00Z", "2026-12-18T12:00Z"]),
                         "bmUnit": ["T_PINFB-1", "E_ARNKB-2", "T_SEAB-1", "T_SEAB-1"], "totalCashflow": [3000.0, -500.0, 99999.0, 5.0]})
    per_mw, mw, n, top = bm_revenue(cash, units)
    assert mw == 100 and n == 2
    # top quarter of 2 units = the best unit: T_PINFB-1 made £3,000 on 60 MW
    assert top.loc["2026-12-17"] == pytest.approx(50.0) and top.loc["2026-12-18"] == 0
    assert per_mw.loc["2026-12-17"] == pytest.approx(25.0) and per_mw.loc["2026-12-18"] == 0

    # valuing energy at the market price: an offer of 10 MWh paid £3,000 at a £200 market is a £1,000 margin;
    # a bid taking in 5 MWh for which the battery pays £500 (£100/MWh) is worth 5 x £200 - £500 = £500
    cash = cash.assign(side=["offer", "bid", "offer", "offer"])
    vol = pd.DataFrame({"startTime": cash.startTime[:2], "bmUnit": ["T_PINFB-1", "E_ARNKB-2"], "side": ["offer", "bid"],
                        "totalVolumeAccepted": [10.0, -5.0]})
    ref = pd.Series(200.0, index=pd.to_datetime(["2026-12-17T10:00Z", "2026-12-17T11:00Z"]))
    per_mw, _, _, _ = bm_revenue(cash, units, vol, ref)
    assert per_mw.loc["2026-12-17"] == pytest.approx((1000 + 500) / 100)


def test_reference_price_prefers_mip_then_day_ahead():
    from gbdash.export_flex import reference_price
    mid = pd.DataFrame({"startTime": pd.to_datetime(["2026-12-17T10:00Z"]), "price": [90.0], "volume": [100.0]})
    da = pd.DataFrame({"startTime": pd.to_datetime(["2026-12-17T10:00Z", "2026-12-17T11:00Z"]), "price": [80.0, 70.0]})
    ref = reference_price(mid, da)
    assert ref.loc[pd.Timestamp("2026-12-17T10:00Z")] == 90.0           # MIP wins
    assert ref.loc[pd.Timestamp("2026-12-17T10:30Z")] == 80.0           # hourly day-ahead covers both half hours
    assert ref.loc[pd.Timestamp("2026-12-17T11:30Z")] == 70.0


def test_cm_revenue_uses_t4_for_the_delivery_year():
    cm = pd.DataFrame({"startTime": pd.to_datetime(["2026-10-01", "2025-10-01", "2026-10-01"], utc=True),
                       "auctionType": ["T-4", "T-4", "T-1"], "clearingPrice": [63.0, 30.59, 5.0], "derate2h": [0.2231, 0.2, 0.3]})
    s = cm_revenue(cm, ["2026-09-30", "2026-10-01"])
    assert s.loc["2026-09-30"] == pytest.approx(30.59 * 1000 * 0.2 / 365)
    assert s.loc["2026-10-01"] == pytest.approx(63 * 1000 * 0.2231 / 365)


def test_write_flex_end_to_end(tmp_path):
    store = Store(str(tmp_path))
    a = _auctions_df(eac_rows()).assign(service="Response", auctionId=3076.0)
    store.upsert(REG["as_auctions"], normalise(a, REG["as_auctions"]))
    store.upsert(REG["cm_auctions"], normalise(pd.DataFrame([{
        "startTime": "2026-10-01T00:00Z", "auction": "2026-27 (T-4) Four Year Ahead Capacity Auction", "auctionType": "T-4",
        "deliveryYear": "2026/27", "clearingPrice": 63.0, "targetMW": 43900, "awardedMW": 43000.955, "derate2h": 0.2231}]), REG["cm_auctions"]))
    store.upsert(REG["cm_capacity"], normalise(pd.DataFrame([
        {"startTime": "2026-10-01T00:00Z", "auction": "2026-27 (T-4) Four Year Ahead Capacity Auction", "fuel": f, "obligationMW": mw, "units": 1}
        for f, mw in [("Gas", 20000.0), ("Storage - Battery", 3000.0), ("Hydro", 500.0), ("Onshore Wind", 100.0)]]), REG["cm_capacity"]))
    prices = [50.0] * 24
    prices[3], prices[4], prices[17], prices[18] = 10.0, 20.0, 150.0, 130.0
    store.upsert(REG["da_gb_n2ex"], normalise(pd.DataFrame({
        "startTime": pd.date_range("2026-12-19T00:00Z", periods=24, freq="h"), "price": prices}), REG["da_gb_n2ex"]))
    out = write_flex(store, REG, now=datetime(2026, 12, 19, 12, tzinfo=UTC))
    with store.fs.open(f"{store.root}/web/flex/summary.json") as f:
        saved = json.loads(f.read())
    assert saved["days"] == ["2026-12-19"]
    assert saved["battery"]["streams"]["Dynamic Containment"] == [pytest.approx(4 * 18.12, abs=0.05)]
    assert saved["battery"]["kind"]["Capacity Market (add-on)"] == "addon"
    assert saved["battery"]["streams"]["Capacity Market (add-on)"] == [pytest.approx(63 * 1000 * 0.2231 / 365, abs=0.05)]
    assert saved["battery"]["streams"]["Wholesale arbitrage"] == [pytest.approx(0.88 * 280 - 30, abs=0.05)]
    au = saved["cm"]["auctions"][0]
    assert au["mixMW"] == {"Gas": 20000, "Battery": 3000, "Renewables & waste": 600} and au["derate"]["2h"] == 0.2231
    assert saved["services"]["daily"]["DCH"]["price"] == [pytest.approx(sum(DC_PRICES["DCH"]) / 6, abs=0.01)]
    assert out["services"]["latestDeliveryDay"] == "2026-12-19"
    with store.fs.open(f"{store.root}/web/flex/schedules.json") as f:
        sched = json.loads(f.read())
    assert sched["days"] == ["2026-12-19"] and sched["prices"] == [prices]
    assert sched["schedule"] == ["...CC............DD....."] and sched["assumptions"]["maxCycles"] == 2


def test_fy_range_and_sql_spacing(monkeypatch):
    assert fy_range("NESO Response-Reserve Results Summary FY2025 (Archive)")[0] == pd.Timestamp("2025-03-31", tz="UTC")
    assert fy_range("NESO Response-Reserve Results Summary") is None
    slept = []
    monkeypatch.setattr("gbdash.sources.neso_sql.time.sleep", lambda s: slept.append(s))
    NesoSqlClient._last_sql = 0.0
    client = NesoSqlClient(min_interval=31)
    client._get = lambda action, **kw: {"records": []}
    client.sql("select 1"); client.sql("select 2")
    assert len(slept) == 1 and 29 < slept[0] <= 31


def test_cm_tables_refresh_at_most_daily(tmp_path):
    store = Store(str(tmp_path))
    calls = []

    class Fake:
        def fetch(self, spec, start, end):
            calls.append(1)
            yield pd.DataFrame([{"startTime": "2029-10-01T00:00Z", "auction": "2029-30 (T-4) Four Year Ahead Capacity Auction",
                                 "auctionType": "T-4", "deliveryYear": "2029/30", "clearingPrice": 27.1}])
    update(REG["cm_auctions"], store, client=Fake(), now=datetime(2026, 12, 18, 10, tzinfo=UTC))
    assert update(REG["cm_auctions"], store, client=Fake(), now=datetime(2026, 12, 18, 10, 30, tzinfo=UTC)).get("skipped")
    assert len(calls) == 1


# ---------------------------------------------------------------- NESO daily balancing (BSUoS) costs

def bsuos_rows(date, n=48, constraints=1000.0):
    return [{"SETT_DATE": f"{date}T00:00:00", "SETT_PERIOD": sp, "Energy Imbalance": -100.0, "Frequency Control": 10.0,
             "Positive Reserve": 5.0, "Negative Reserve": 1.0, "Constraints": constraints, "Other": 2.0}
            for sp in range(1, n + 1)]


def test_sp_start_handles_clock_changes():
    from gbdash.sources.neso_sql import sp_start
    # winter: SP1 = 00:00 UTC; summer: SP1 = 23:00 UTC the day before; 25 Oct 2026 (50 periods): SP3 = 01:00 BST
    t = sp_start(pd.Series(["2026-11-26", "2026-07-01", "2026-10-25", "2026-10-25"]), pd.Series([1, 1, 3, 50]))
    assert list(t) == [pd.Timestamp("2026-11-26T00:00Z"), pd.Timestamp("2026-06-30T23:00Z"),
                       pd.Timestamp("2026-10-25T00:00Z"), pd.Timestamp("2026-10-25T23:30Z")]


@responses.activate
def test_bsuos_queries_only_overlapping_financial_years():
    from gbdash.sources.neso_sql import bsuos_fy_range
    assert bsuos_fy_range("Daily Balancing Costs 2026-2027")[0] == pd.Timestamp("2026-03-31", tz="UTC")
    assert bsuos_fy_range("Missing Settlement Periods since January 2017") is None
    add_package("daily-balancing-costs-balancing-services-use-of-system", [
        {"id": "fy25", "name": "Daily Balancing Costs 2025-2026", "datastore_active": True},
        {"id": "fy26", "name": "Daily Balancing Costs 2026-2027", "datastore_active": True},
        {"id": "miss", "name": "Missing Settlement Periods since January 2017", "datastore_active": False},
    ])
    responses.add(responses.GET, f"{API}/datastore_search_sql",
                  json={"success": True, "result": {"records": bsuos_rows("2026-11-26")}})
    client = NesoSqlClient(min_interval=0)
    frames = list(client.fetch(REG["balancing_costs"], datetime(2026, 11, 26, tzinfo=UTC), datetime(2026, 11, 27, tzinfo=UTC)))
    sqls = [sql_of(c) for c in responses.calls if "datastore_search_sql" in c.request.url]
    assert len(sqls) == 1 and '"fy26"' in sqls[0] and "'2026-11-26'" in sqls[0] and "'2026-11-27'" in sqls[0]
    df = normalise(frames[0], REG["balancing_costs"])
    assert len(df) == 48 and df.startTime.min() == pd.Timestamp("2026-11-26T00:00Z")
    assert df.constraints.sum() == 48000 and df.energyImbalance.iloc[0] == -100


def test_cost_days_groups_by_settlement_day_and_category():
    from gbdash.export_bm import cost_days
    from gbdash.sources.neso_sql import sp_start
    raw = pd.DataFrame(bsuos_rows("2026-11-26") + bsuos_rows("2026-11-27", n=20, constraints=500.0))
    df = pd.DataFrame({"startTime": sp_start(raw.SETT_DATE, raw.SETT_PERIOD), "energyImbalance": raw["Energy Imbalance"],
                       "frequencyControl": raw["Frequency Control"], "positiveReserve": raw["Positive Reserve"],
                       "negativeReserve": raw["Negative Reserve"], "constraints": raw["Constraints"], "other": raw["Other"]})
    out = cost_days(df)
    assert out["days"] == ["2026-11-26", "2026-11-27"] and out["periods"] == [48, 20]
    assert out["cats"][0] == "Constraints"
    assert out["values"]["Constraints"] == [48.0, 10.0]                 # £k
    assert out["values"]["Reserve"] == [0.3, 0.1]                       # positive + negative reserve
    assert out["values"]["Energy imbalance"] == [-4.8, -2.0]
