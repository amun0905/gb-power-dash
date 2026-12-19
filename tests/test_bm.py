"""Balancing Mechanism datasets and exports. Fixture rows are real Elexon rows from
2026-12-17 settlement period 36 (17:30-18:00 UTC), trimmed to a handful."""
import json
from datetime import datetime, timezone

import pandas as pd
import pytest
import responses

from gbdash.export_bm import (F_PAR, F_SO, F_TAGGED, NON_BM, build_summary, stack_day, tech_of, write_bm)
from gbdash.registry import load_registry
from gbdash.sources.elexon import BASE_URL
from gbdash.sources.elexon_bm import ElexonBMClient, settlement_periods
from gbdash.storage import Store
from gbdash.transform import normalise

REG = load_registry()
UTC = timezone.utc
T36 = "2026-12-17T17:30:00Z"


def stack_row(seq, uid, acc, so, price, vol, niv, par, side_sign=1):
    return {"settlementDate": "2026-12-17", "settlementPeriod": 36, "startTime": T36, "sequenceNumber": seq,
            "id": uid, "acceptanceId": acc, "bidOfferPairId": None if acc is None else 1, "soFlag": bool(so),
            "cadlFlag": None, "storProviderFlag": False, "repricedIndicator": False, "originalPrice": price,
            "finalPrice": price, "volume": side_sign * vol, "dmatAdjustedVolume": vol, "arbitrageAdjustedVolume": vol,
            "nivAdjustedVolume": niv, "parAdjustedVolume": par, "transmissionLossMultiplier": 1.0,
            "reserveScarcityPrice": 0, "createdDateTime": "2026-12-17T18:18:23Z"}


OFFERS = [stack_row(1, "30", None, 1, 175.52, 37.5, 37.5, 0),
          stack_row(5, "31", None, 1, 178.13, 20, 14.04, 1),           # sets the price (PAR)
          stack_row(98, "T_SVRP-20", 106270, 0, 200, 32.775, 0, None),
          stack_row(155, "T_SEAB-1", 183132, 0, 250, 238, 0, None)]
BIDS = [stack_row(46, "T_FOYE-1", 207580, 1, 74.87, 75, 0, None, -1),
        stack_row(103, "T_SGRWO-1", 39728, 1, -12.93, 74.6, 0, None, -1)]


def test_settlement_periods_clock_changes():
    spring = settlement_periods(datetime(2026, 3, 29, 0, tzinfo=UTC), datetime(2026, 3, 29, 23, tzinfo=UTC))
    assert spring[0][:2] == ("2026-03-29", 1) and spring[-1][:2] == ("2026-03-29", 46)   # 23-hour day
    autumn = settlement_periods(datetime(2026, 10, 24, 23, tzinfo=UTC), datetime(2026, 10, 26, 0, tzinfo=UTC))
    assert autumn[0][:2] == ("2026-10-25", 1) and autumn[-1][:2] == ("2026-10-25", 50)   # 25-hour day
    winter = settlement_periods(datetime(2026, 12, 17, 17, 30, tzinfo=UTC), datetime(2026, 12, 17, 18, tzinfo=UTC))
    assert winter == [("2026-12-17", 36, pd.Timestamp(T36))]


@responses.activate
def test_stack_client_fetches_both_sides_and_casts_flags():
    responses.add(responses.GET, f"{BASE_URL}/balancing/settlement/stack/all/offer/2026-12-17/36", json={"data": OFFERS})
    responses.add(responses.GET, f"{BASE_URL}/balancing/settlement/stack/all/bid/2026-12-17/36", json={"data": BIDS})
    frames = list(ElexonBMClient().fetch(REG["bm_stack"], datetime(2026, 12, 17, 17, 30, tzinfo=UTC),
                                         datetime(2026, 12, 17, 18, tzinfo=UTC)))
    df = normalise(frames[0], REG["bm_stack"])
    assert set(df.side) == {"offer", "bid"} and len(df) == 6
    assert df.loc[df.id == "31", "soFlag"].item() == 1 and df.loc[df.id == "T_SEAB-1", "soFlag"].item() == 0


@responses.activate
def test_volumes_whole_day_keeps_tagged_nonzero_only():
    def rows(side):
        sign = 1 if side == "offer" else -1
        return {"data": [
            {"startTime": "2026-12-17T17:30:00Z", "settlementDate": "2026-12-17", "settlementPeriod": 36, "bmUnit": "T_SEAB-1",
             "nationalGridBmUnit": "SEAB-1", "leadPartyName": "X", "bmUnitType": "T", "dataType": "Tagged", "totalVolumeAccepted": sign * 238},
            {"startTime": "2026-12-17T17:30:00Z", "settlementDate": "2026-12-17", "settlementPeriod": 36, "bmUnit": "T_SEAB-1",
             "nationalGridBmUnit": "SEAB-1", "leadPartyName": "X", "bmUnitType": "T", "dataType": "Original", "totalVolumeAccepted": sign * 238},
            {"startTime": "2026-12-17T17:30:00Z", "settlementDate": "2026-12-17", "settlementPeriod": 36, "bmUnit": "T_IDLE-1",
             "nationalGridBmUnit": "IDLE-1", "leadPartyName": "Y", "bmUnitType": "T", "dataType": "Tagged", "totalVolumeAccepted": 0}]}
    for side in ("offer", "bid"):
        responses.add(responses.GET, f"{BASE_URL}/balancing/settlement/indicative/volumes/all/{side}/2026-12-17", json=rows(side))
    frames = list(ElexonBMClient().fetch(REG["bm_volumes"], datetime(2026, 12, 17, 0, tzinfo=UTC), datetime(2026, 12, 18, tzinfo=UTC)))
    df = normalise(frames[0], REG["bm_volumes"])
    assert len(responses.calls) == 2                                     # one request per side for the whole day
    assert sorted(df.totalVolumeAccepted) == [-238, 238] and set(df.bmUnit) == {"T_SEAB-1"}


@responses.activate
def test_short_window_uses_per_period_requests():
    for side in ("offer", "bid"):
        responses.add(responses.GET, f"{BASE_URL}/balancing/settlement/indicative/cashflows/all/{side}/2026-12-17/36", json={"data": []})
        responses.add(responses.GET, f"{BASE_URL}/balancing/settlement/indicative/cashflows/all/{side}/2026-12-17/37", json={"data": []})
    list(ElexonBMClient().fetch(REG["bm_cashflows"], datetime(2026, 12, 17, 17, 30, tzinfo=UTC), datetime(2026, 12, 17, 18, 30, tzinfo=UTC)))
    assert len(responses.calls) == 4


def test_replace_groups_drops_rows_that_disappeared(tmp_path):
    store = Store(str(tmp_path))
    spec = REG["bm_stack"]
    first = normalise(pd.DataFrame(OFFERS).assign(side="offer").pipe(lambda d: d.assign(**{c: d[c].map({True: 1, False: 0})
                      for c in ("soFlag", "storProviderFlag", "repricedIndicator")})), spec)
    store.upsert(spec, first)
    second = first[first.sequenceNumber <= 5]                            # restated stack with fewer rows
    store.upsert(spec, second)
    assert sorted(store.read(spec).sequenceNumber) == [1, 5]


def test_tech_mapping():
    assert tech_of("CCGT", "T") == "Gas" and tech_of("WIND", "E") == "Wind" and tech_of("INTFR", "I") == "Interconnector"
    assert tech_of(None, "V", "V__JHABI009") == "Other"
    assert tech_of(None, "T", "T_UNKNOWN-1") == "Other"
    # batteries: by unit code, by name, by lead party; a real fuel type always wins
    assert tech_of("OTHER", "T", "T_PINFB-1") == "Battery" and tech_of(None, "T", "T_KEMB-1") == "Battery"
    assert tech_of(None, "E", "E_ARNKB-2", "Hutton Battery Storage") == "Battery"
    assert tech_of(None, "V", "V__HBRIN003", "V__HBRIN003", "BESS Holdco 2 Limited") == "Battery"
    assert tech_of("CCGT", "E", "E_BRGG-1", "Glanford Brigg", "CBS ENERGY STORAGE ASSETS LTD") == "Gas"
    assert tech_of("OTHER", "T", "T_CLVHS-1", "Cleve Hill Solar 1") == "Other"


def _store_with_day(tmp_path):
    store = Store(str(tmp_path))
    flags = ("soFlag", "storProviderFlag", "repricedIndicator")
    rows = pd.concat([pd.DataFrame(OFFERS).assign(side="offer"), pd.DataFrame(BIDS).assign(side="bid")])
    rows = rows.assign(**{c: rows[c].map({True: 1, False: 0}) for c in flags})
    store.upsert(REG["bm_stack"], normalise(rows, REG["bm_stack"]))
    store.upsert(REG["system_prices"], normalise(pd.DataFrame([{"startTime": T36, "settlementDate": "2026-12-17", "settlementPeriod": 36,
        "systemSellPrice": 178.13, "systemBuyPrice": 178.13, "netImbalanceVolume": 126.04}]), REG["system_prices"]))
    vol = pd.DataFrame([
        {"startTime": T36, "settlementDate": "2026-12-17", "settlementPeriod": 36, "side": "offer", "bmUnit": "T_SEAB-1",
         "nationalGridBmUnit": "SEAB-1", "leadPartyName": "RWE", "bmUnitType": "T", "totalVolumeAccepted": 238},
        {"startTime": T36, "settlementDate": "2026-12-17", "settlementPeriod": 36, "side": "bid", "bmUnit": "T_SGRWO-1",
         "nationalGridBmUnit": "SGRWO-1", "leadPartyName": "SSE", "bmUnitType": "T", "totalVolumeAccepted": -74.6}])
    store.upsert(REG["bm_volumes"], normalise(vol, REG["bm_volumes"]))
    cash = vol.rename(columns={"totalVolumeAccepted": "totalCashflow"}).assign(totalCashflow=[59500.0, 964.6])
    store.upsert(REG["bm_cashflows"], normalise(cash, REG["bm_cashflows"]))
    units = pd.DataFrame([{"elexonBmUnit": "T_SEAB-1", "fuelType": "CCGT", "bmUnitType": "T", "leadPartyName": "RWE"},
                          {"elexonBmUnit": "T_SGRWO-1", "fuelType": "WIND", "bmUnitType": "T", "leadPartyName": "SSE"},
                          {"elexonBmUnit": "T_FOYE-1", "fuelType": "NPSHYD", "bmUnitType": "T", "leadPartyName": "SSE"}])
    store.write_json(f"{store.root}/ref/bmunits.json", {"fetched_at": datetime.now(UTC).isoformat(),
                                                        "units": units.to_dict("records")}, compact=True)
    return store, units


def test_stack_day_orders_flags_and_techs(tmp_path):
    store, units = _store_with_day(tmp_path)
    from gbdash.export_bm import tech_map
    d = stack_day(store.read(REG["bm_stack"]), store.read(REG["system_prices"]), tech_map(units), "2026-12-17")
    p = d["periods"][0]
    assert p["sp"] == 36 and p["price"] == 178.13 and p["niv"] == 126.0
    assert [r[0] for r in p["offer"]] == sorted(r[0] for r in p["offer"])        # offers cheapest first
    assert [r[0] for r in p["bid"]] == sorted((r[0] for r in p["bid"]), reverse=True)
    par = [r for r in p["offer"] if r[2] & F_PAR]
    assert len(par) == 1 and par[0][3] == "31" and par[0][4] == NON_BM and par[0][2] & F_SO
    seab = next(r for r in p["offer"] if r[3] == "T_SEAB-1")
    assert seab[4] == "Gas" and seab[2] & F_TAGGED and not seab[2] & F_SO
    assert all(r[1] > 0 for r in p["bid"])                                       # volumes as magnitudes


def test_write_bm_summary_and_files(tmp_path):
    store, _ = _store_with_day(tmp_path)
    out = write_bm(store, REG, now=datetime(2026, 12, 18, 12, tzinfo=UTC))
    i = out["dates"].index("2026-12-17")
    assert out["volume"]["offer"]["Gas"][i] == 238 and out["volume"]["bid"]["Wind"][i] == -75
    assert out["stack_dates"] == ["2026-12-17"]
    top = out["top"]["7"]["units"]
    assert top[0]["name"] == "T_SEAB-1" and top[0]["party"] == "RWE" and top[0]["offerCash"] == 59500
    with store.fs.open(f"{store.root}/web/bm/units.json") as f:
        units = json.loads(f.read())["units"]
    assert units[0][0] == "T_SEAB-1" and units[0][3] == "Gas" and units[0][6] == 238    # most active first
    assert "_activity" not in out
    bb = out["battery_bm"]                       # no battery units in this fixture: empty but well-formed
    assert len(bb["top"]) == len(out["dates"]) and bb["fleetMW"] == 0
    with store.fs.open(f"{store.root}/web/bm/stack/2026-12-17.json") as f:
        assert json.loads(f.read())["periods"][0]["sp"] == 36
    json.dumps(out, allow_nan=False)


def test_price_setters_par_owner_and_none(tmp_path):
    from gbdash.export_bm import SETTER_CATS, price_setters, tech_map
    store, units = _store_with_day(tmp_path)
    t37 = (pd.Timestamp(T36) + pd.Timedelta(minutes=30)).isoformat()
    store.upsert(REG["system_prices"], normalise(pd.DataFrame([{"startTime": t37, "settlementDate": "2026-12-17",
        "settlementPeriod": 37, "systemSellPrice": 90.0, "systemBuyPrice": 90.0, "netImbalanceVolume": -40.0}]), REG["system_prices"]))
    ps = price_setters(store.read(REG["bm_stack"]), store.read(REG["system_prices"]), tech_map(units))
    assert list(ps.tech) == [NON_BM, "None"]                    # SP36 set by a DISBSAD action; SP37 has no stack rows
    assert list(ps.side) == ["offer", "bid"] and list(ps.price) == [178.13, 90.0]

    # PAR MWh split between two actions: credit the technology with the larger share
    stack = store.read(REG["bm_stack"]).copy()
    stack["parAdjustedVolume"] = None
    i_seab = stack.index[stack.id == "T_SEAB-1"][0]
    i_31 = stack.index[stack.id == "31"][0]
    stack.loc[i_seab, "parAdjustedVolume"], stack.loc[i_31, "parAdjustedVolume"] = 0.7, 0.3
    ps = price_setters(stack, store.read(REG["system_prices"]).iloc[:1], tech_map(units))
    assert ps.tech.iloc[0] == "Gas" and round(ps.share.iloc[0], 2) == 0.7
    assert SETTER_CATS[-1] == NON_BM


def test_price_setters_file_is_incremental(tmp_path):
    store, _ = _store_with_day(tmp_path)
    out = write_bm(store, REG, now=datetime(2026, 12, 18, 12, tzinfo=UTC))
    with store.fs.open(f"{store.root}/web/bm/price_setters.json") as f:
        ps = json.loads(f.read())
    hh = int(pd.Timestamp(T36).timestamp() // 1800)
    assert ps["rows"] == [[hh, ps["cats"].index(NON_BM), 1, 178.13]]
    assert out["price_setter_counts"][NON_BM][out["dates"].index("2026-12-17")] == 1
    # a sentinel row from before the rewrite window survives the next run; the recent window is recomputed
    ps["rows"] = [[hh - 48 * 10, 0, 1, 50.0]] + ps["rows"]
    store.write_json(f"{store.root}/web/bm/price_setters.json", ps, compact=True)
    write_bm(store, REG, now=datetime(2026, 12, 18, 12, tzinfo=UTC))
    with store.fs.open(f"{store.root}/web/bm/price_setters.json") as f:
        rows = json.loads(f.read())["rows"]
    assert rows[0] == [hh - 480, 0, 1, 50.0] and rows[1][0] == hh and len(rows) == 2   # December unchanged: kept

    # backfilling an older month adds it; December's partition is unchanged so its rows (incl. the sentinel) stay
    nov = store.read(REG["bm_stack"]).assign(startTime=lambda d: d.startTime - pd.Timedelta(days=30))
    store.upsert(REG["bm_stack"], nov)
    p = store.read(REG["system_prices"])
    store.upsert(REG["system_prices"], p.assign(startTime=p.startTime - pd.Timedelta(days=30),
                                                settlementDate=pd.to_datetime(p.settlementDate) - pd.Timedelta(days=30)))
    write_bm(store, REG, now=datetime(2026, 12, 18, 12, tzinfo=UTC))
    with store.fs.open(f"{store.root}/web/bm/price_setters.json") as f:
        ps2 = json.loads(f.read())
    assert [r[0] for r in ps2["rows"]] == [hh - 48 * 30, hh - 480, hh] and set(ps2["partSizes"]) == {"2026-11", "2026-12"}

    # new data in December changes its partition: December is recomputed, so the made-up sentinel row disappears
    dec = store.read(REG["bm_stack"], pd.Timestamp("2026-12-01", tz="UTC"), None)
    store.upsert(REG["bm_stack"], dec.assign(startTime=dec.startTime + pd.Timedelta(minutes=30)))
    write_bm(store, REG, now=datetime(2026, 12, 18, 12, tzinfo=UTC))
    with store.fs.open(f"{store.root}/web/bm/price_setters.json") as f:
        rows = json.loads(f.read())["rows"]
    assert hh - 480 not in [r[0] for r in rows] and hh - 48 * 30 in [r[0] for r in rows]


def test_margin_rows_use_shortest_lead_time():
    from gbdash.export_bm import margin_rows
    t = pd.Timestamp("2026-12-17T17:00Z")
    margin = pd.DataFrame({"startTime": [t, t, t + pd.Timedelta(minutes=30)], "forecastHorizon": [12, 1, 4],
                           "deratedMargin": [9000.0, 7500.4, 8000.0], "lossOfLoadProbability": [0.0, 0.001, 0.0]})
    prices = pd.DataFrame({"startTime": [t], "systemSellPrice": [178.13]})
    rows = margin_rows(margin, prices)
    hh = int(t.timestamp() // 1800)
    assert rows[0] == [hh, 7500, 0.001, 1, 178.13]          # 1-hour-ahead forecast wins over 12-hour
    assert rows[1] == [hh + 1, 8000, 0.0, 4, None]          # upcoming period: latest available forecast, no price yet
    assert margin_rows(pd.DataFrame(), prices) == []


def test_backfill_flag_set_and_cleared(tmp_path, monkeypatch):
    from gbdash import cli
    store = Store(str(tmp_path))
    path = f"{store.root}/web/backfill.json"
    cli._set_backfill_flag(store, False)                       # nothing to clear: writes nothing
    assert not store.fs.exists(path)
    cli._set_backfill_flag(store, True, ["bm_stack"])
    with store.fs.open(path) as f:
        flag = json.loads(f.read())
    assert flag["running"] is True and flag["datasets"] == ["bm_stack"] and "started" in flag
    # a backfill run clears it at the end, even when a dataset fails
    monkeypatch.setattr(cli.pipeline, "backfill", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert cli.main(["--store", str(tmp_path), "backfill", "fx_eurgbp", "--start", "2026-01-01"]) == 1
    with store.fs.open(path) as f:
        assert json.loads(f.read())["running"] is False
    # an update clears a flag left behind by a backfill that was stopped before it could clear it
    cli._set_backfill_flag(store, True, ["bm_stack"])
    monkeypatch.setattr(cli.pipeline, "update", lambda *a, **k: {})
    cli.main(["--store", str(tmp_path), "update", "fx_eurgbp"])
    with store.fs.open(path) as f:
        assert json.loads(f.read())["running"] is False


def test_backfill_refetches_a_month_with_a_hole(tmp_path):
    from gbdash.pipeline import _month_looks_complete
    store = Store(str(tmp_path))
    spec = REG["system_prices"]
    def day_rows(days):
        return normalise(pd.DataFrame([{"startTime": f"2026-09-{d:02d}T{h:02d}:00Z", "settlementDate": f"2026-09-{d:02d}",
            "settlementPeriod": 1 + h, "systemSellPrice": 50.0, "systemBuyPrice": 50.0, "netImbalanceVolume": 0.0}
            for d in days for h in (0, 23)]), spec)
    store.upsert(spec, day_rows([1, 30]))                       # both ends present, nothing in between
    ms, me = datetime(2026, 9, 1, tzinfo=UTC), datetime(2026, 10, 1, tzinfo=UTC)
    assert not _month_looks_complete(spec, store, "2026-09", ms, me)
    store.upsert(spec, day_rows(range(1, 31)))
    assert _month_looks_complete(spec, store, "2026-09", ms, me)


def test_price_setters_rebuild_when_only_prices_change(tmp_path, caplog):
    store, _ = _store_with_day(tmp_path)
    now = datetime(2026, 12, 18, 12, tzinfo=UTC)
    write_bm(store, REG, now=now)
    with store.fs.open(f"{store.root}/web/bm/price_setters.json") as f:
        before = json.loads(f.read())
    # a price backfill adds the previous half hour; the stack partition is unchanged, but the month must be rebuilt
    p = store.read(REG["system_prices"])
    store.upsert(REG["system_prices"], p.assign(startTime=p.startTime - pd.Timedelta(minutes=30),
                                                settlementPeriod=p.settlementPeriod - 1, systemSellPrice=99.0))
    caplog.clear()
    with caplog.at_level("INFO", logger="gbdash.export_bm"):
        write_bm(store, REG, now=now)
    with store.fs.open(f"{store.root}/web/bm/price_setters.json") as f:
        after = json.loads(f.read())
    assert before["partSizes"]["2026-12"] != after["partSizes"]["2026-12"]
    assert "price setters: recomputed 2026-12" in caplog.text
    # and with nothing changed, nothing is recomputed
    caplog.clear()
    with caplog.at_level("INFO", logger="gbdash.export_bm"):
        write_bm(store, REG, now=now)
    assert "recomputed" not in caplog.text
