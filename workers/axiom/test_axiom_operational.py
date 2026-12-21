import sqlite3

from axiom_operational import MINUTE, _watch_reason, run_operational
from axiom_science import Science, canonical


def test_operational_signal_requires_current_certified_inputs_and_cost_history(tmp_path):
    day = 24 * 60 * MINUTE
    minute = 100 * day
    cutoff = minute + 6500
    model = "f" * 64
    book = {
        "symbol": "BTCUSDT", "seq": 100, "event_ms": cutoff - 100, "receive_ms": cutoff - 50,
        "bids": [["9499", "1"]], "asks": [["9500", "1"]],
    }
    market = {
        "run_id": "current", "book": book,
        "fx": {"bid": "5.10", "ask": "5.11", "receive_ms": cutoff - 10, "snapshot_id": "fx:123"},
        "rules": {"qty_step": "0.001", "min_qty": "0.001", "max_qty": "10", "min_notional": "5"},
    }
    snapshots = {"backlog": False, "late_records": 0, "finalized_end": minute}
    report = {"latest_forecasts": [{
        "snapshot_id": "immutable-minute", "symbol": "BTCUSDT", "candidate": True, "ts": cutoff + 300, "minute_ms": minute,
        "forecasts": [{"interval": [-.01, .01], "width_limit": .03, "coverage": .90, "psi": .09,
                       "drift_ok": True, "mature_forecasts": 200, "horizon": 5,
                       "regime": "calm", "mean": .05}],
    }]}
    store = Science(tmp_path / "science.sqlite")
    snapshot_db = sqlite3.connect(tmp_path / "snapshots.sqlite")
    try:
        snapshot_db.execute("CREATE TABLE snapshots(id,symbol,run_id,end_ms,cutoff_ms)")
        snapshot_db.execute("INSERT INTO snapshots VALUES(?,?,?,?,?)",
                            ("immutable-minute", "BTCUSDT", "current", minute, minute + 100))
        snapshot_db.commit()
        evidence_id = store.evidence("EXPERIMENT", minute, {
            "protocol": "AXIOM_PROSPECTIVE_V1", "strategy_version": "v1",
            "arms": {"topology": {"model_hash": model, "eligible_for_human_review": True,
                                  "gates": dict.fromkeys(("accounting", "sample", "drawdown", "stress",
                                                          "coverage", "paired_improvement"), True)}},
        })
        store.db.executescript("""
            CREATE TABLE prospective_protocols(evidence_id);
            CREATE TABLE forecast_issues(model_hash,snapshot_id,issued_ms,minute_ms,body);
            CREATE TABLE shadow_cost_quotes(model_hash,symbol,horizon,regime,debit_cents,minute_ms,
                cost,requested_ms,mature_at,gross_mean,net_brl,debit_brl,entry_sequence,exit_sequence);
        """)
        request = {
            "protocol": "AXIOM_HOST_CYCLE_V1", "ts": cutoff,
            "proof": {"evidenceId": evidence_id, "modelVersion": model, "strategyVersion": "v1", "arm": "topology"},
            "markets": {"BTCUSDT": market}, "lots": [],
            "ledger": {"remaining": 10000, "availableCash": 10_000_000},
        }
        store.db.execute("INSERT INTO forecast_issues VALUES(?,?,?,?,?)", (model, "immutable-minute",
                         cutoff + 300, minute, canonical(report["latest_forecasts"][0])))
        def run(snapshots_ = snapshots, at = cutoff + 500):
            return run_operational(store, tmp_path, request, snapshots_, model, report,
                                   cutoff, now_ms=lambda: at)
        assert run()["reason"] == "DATA_OR_VERSION_GATE"
        store.db.execute("INSERT INTO prospective_protocols VALUES(?)", (evidence_id,))
        assert run()["reason"] == "NO_CERTIFIED_EDGE"
        store.db.executemany("INSERT INTO shadow_cost_quotes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            (model, "BTCUSDT", 5, "calm", 10000, origin, "500ms_10bps_0bps", origin + 1,
             origin + 400_000, .02, "1.20", "97.10", i, i + 1)
            for i, origin in enumerate(range(60 * day, minute, 60 * MINUTE))
        ))
        assert run({**snapshots, "backlog": True})["reason"] == "DATA_OR_VERSION_GATE"
        assert run({**snapshots, "late_records": 1})["reason"] == "DATA_OR_VERSION_GATE"
        assert run(at=minute + 20_000)["reason"] == "STALE_CALCULATION"
        result = run()
        assert result["status"] == "SIGNAL" and not result["paper_authorized"]
        assert run()["status"] == "ALREADY_SCORED"
        raw = store.db.execute("SELECT body FROM operational_signals WHERE id=?", (result["signal_id"],)).fetchone()[0]
        assert '"book_sequence":100' in raw and '"quantity":"0.002"' in raw
        lot = {"id": "entry:" + result["signal_id"], "symbol": "BTCUSDT", "qty": 200000,
               "due_ms": minute + 5 * MINUTE}
        entry = report["latest_forecasts"][0]
        entry["forecasts"][0].update(mean=-.05, drift_ok=True)
        objective = _watch_reason(store, model, lot, entry, market, cutoff)
        assert objective[0] == "NO_NET_HOLD_ADVANTAGE"
        assert objective[1] < 0
        entry["forecasts"][0].update(psi=.26, drift_ok=False)
        store.db.execute("UPDATE forecast_issues SET body=?", (canonical(entry),))
        request.update(lots=[lot], entriesAllowed=False)
        assert run()["status"] == "EXIT_SIGNAL"
        trigger = store.db.execute("SELECT body FROM operational_exits WHERE lot_id=?", (lot["id"],)).fetchone()[0]
        assert '"reason":"HYPOTHESIS_INVALIDATED"' in trigger
    finally:
        snapshot_db.close()
        store.close()
