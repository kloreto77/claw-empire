from datetime import timedelta

from axiom_prospective import ObservedDay
from axiom_science import Science, canonical
from axiom_shadow import _tables, build_day
from axiom_validation import SCENARIOS, _day, _midnight
from test_axiom_replay import T, log, rows


def test_observed_day_requires_real_book_and_matured_online_forecasts(tmp_path):
    today = _day(T)
    start, end = _midnight(today), _midnight(today + timedelta(days=1))
    models = {"candidate": "1" * 64, "baseline": "2" * 64}
    observed = ObservedDay(str(today), start, end, start, end + 29 * 86400000,
                           end + 7200000, {}, models)
    path = log(tmp_path / "collector.ndjson", rows())
    assert build_day([path], tmp_path, observed) is None
    store = Science(tmp_path / "science.sqlite")
    _tables(store)
    for artifact in models.values():
        store.db.execute("INSERT INTO forecast_maturities VALUES(?,?,?,?,?,?)", (
            artifact, "one", 5, T, T + 300_000, canonical({
                "ts": T, "symbol": "BTCUSDT", "horizon": 5, "regime": "calm",
                "interval": [-.02, .02], "fixed_interval": [-.01, .01], "actual": .005,
            }),
        ))
    store.close()
    assert build_day([], tmp_path, observed) is None
    day = build_day([path], tmp_path, observed)
    assert day["day"] == str(today)
    assert set(day["arms"]["candidate"]["scenarios"]) == set(SCENARIOS)
    assert day["arms"]["baseline"]["regimes"]["calm"]["eligible"]["covered"] == 1
    assert not day["arms"]["baseline"]["scenarios"]["500ms_10bps_0bps"]["closed_trades"]
    assert day == build_day([path], tmp_path, observed)


def test_daily_shadow_applies_only_persisted_intent_and_shares_no_wallet(tmp_path):
    from dataclasses import asdict
    from axiom_policy import Gates
    from axiom_shadow import _simulate_day

    path = log(tmp_path / "collector.ndjson", rows())
    opening = dict.fromkeys(SCENARIOS, 100_000)
    eligible = Gates(True, False, False, True, False, False, True, True,
                     .91, 200, .04, .05, 1., 40.)
    intent = (T, {"gates": asdict(eligible), "issue_ms": T,
                  "symbol": "BTCUSDT", "horizon": 5, "debit_cents": 50_000,
                  "increments": [2.] * 800})
    portfolios, fingerprint = _simulate_day([path], T - 1000, T + 303000, [intent], opening)
    assert len(fingerprint) == 64
    base = portfolios["500ms_10bps_0bps"].metrics()
    stress = portfolios["2000ms_20bps_10bps"].metrics()
    assert base["closed_trades"] == stress["closed_trades"] == 1
    assert stress["close_brl"] < base["close_brl"] < 100_000
    assert all(not wallet.cycle.status()["paper_authorized"] for wallet in portfolios.values())
