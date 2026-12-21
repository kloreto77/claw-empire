from decimal import Decimal as D
from dataclasses import replace

import numpy as np

from axiom_research import DAY, MINUTE
from axiom_science import Science
from axiom_shadow_costs import Exposure, Outcome, QuoteRequest, estimate_joint, quote_replay, read_mature_quotes, save_quotes
from test_axiom_replay import T, log, rows


def test_size_aware_counterfactual_is_causal(tmp_path):
    path = log(tmp_path / "raw.ndjson", rows())
    request = QuoteRequest(T, T - T % MINUTE, "BTCUSDT", 5, "calm", .01, 50_000)
    incomplete = quote_replay([path], [request], T + 300499)
    assert not incomplete["outcomes"]
    standard = quote_replay([path], [request], T + 302000)
    stressed = quote_replay([path], [request], T + 302000, cost=(2000, 20, 10))
    outcome, = standard["outcomes"]
    stress, = stressed["outcomes"]
    assert stress.net_brl < outcome.net_brl < 0
    assert outcome.mature_at == T + 300500
    store = Science(tmp_path / "quotes.sqlite")
    try:
        save_quotes(store, "m", (500, 10, 0), [outcome])
        save_quotes(store, "m", (500, 10, 0), [outcome])
        assert not list(read_mature_quotes(store, "m", outcome.mature_at))
        assert list(read_mature_quotes(store, "m", outcome.mature_at + 1)) == [outcome]
    finally:
        store.close()


def test_joint_model_preserves_alignment_and_historical_maturity():
    entry = Exposure("BTCUSDT", 5, "calm", 50_000, .02)
    original = Exposure("ETHUSDT", 5, "calm", 50_000, .01)
    samples = []
    for day in range(30):
        for interval in range(28):
            ts = day * DAY + interval * entry.horizon * MINUTE
            r = QuoteRequest(ts, ts, entry.symbol, 5, "calm", .01, 50_000)
            change = D(interval % 3 - 1)
            samples.extend([
                Outcome(r, ts + 5 * MINUTE, change, D("500"), 11, 12),
                Outcome(replace(r, symbol="ETHUSDT"), ts + 5 * MINUTE, -change, D("500"), 11, 12),
            ])
    assert estimate_joint(samples, 25 * DAY, entry, [original]) is None
    result = estimate_joint(samples, 31 * DAY, entry, [original])
    assert result["aligned_observations"] == 840 and result["effective_tail"] >= 40
    assert result["net_mean_lcb"] > 0
    assert np.std(result["baseline_pnl"] + result["incremental_pnl"]) < 1e-9
    assert estimate_joint(samples, 31 * DAY, entry, [replace(original, symbol="XRPUSDT")]) is None
