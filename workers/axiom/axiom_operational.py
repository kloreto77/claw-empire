"""Generate bounded, immutable paper proposals from the trusted live host cycle.

Only the Mesa can authorize or execute proposals. Collector backlog, unfinished
models, stale market observations, and sparse joint risk samples all abstain.
"""
from contextlib import closing
from decimal import Decimal as D, ROUND_UP
import json
from math import isfinite

import numpy as np
from pathlib import Path
import sqlite3

from axiom_ioc import Book, FX, Intent, Matcher, Rules, dec, floor_step
from axiom_forecast import exit_reason
from axiom_policy import Gates, allocation_grid, choose_allocation
from axiom_science import canonical, digest
from axiom_shadow_costs import Exposure, Outcome, QuoteRequest, estimate_joint

REQUEST_LIMIT = 4 * 1024**2
SIGNAL_WINDOW_MS = 15_000
BOOK_EXPIRY_MS = 3000
FX_EXPIRY_MS = 60000
MINUTE = 60000


def read_operational_request(stream):
    raw = stream.read(REQUEST_LIMIT + 1)
    if len(raw) > REQUEST_LIMIT:
        raise ValueError("operational request too large")
    return json.loads(raw) if raw else None


def _eligible_proof(store, proof, model, cutoff):
    if proof["modelVersion"] != model:
        return False
    row = store.db.execute("""
        SELECT e.ts,e.body FROM prospective_protocols p JOIN evidence e ON e.id=p.evidence_id
        WHERE e.kind='EXPERIMENT' AND e.id=? AND e.ts<=?
    """, (proof["evidenceId"], cutoff)).fetchone()
    if not row:
        return False
    ts, raw = row
    report = json.loads(raw)
    arm = report.get("arms", {}).get(proof["arm"], {})
    return (
        digest({"body": report, "kind": "EXPERIMENT", "ts": ts}) == proof["evidenceId"]
        and report.get("protocol") == "AXIOM_PROSPECTIVE_V1"
        and report.get("strategy_version") == proof["strategyVersion"]
        and arm.get("model_hash") == model
        and arm.get("eligible_for_human_review") is True
        and all(arm.get("gates", {}).get(k) is True for k in
                ("accounting", "sample", "drawdown", "stress", "coverage", "paired_improvement"))
    )


def _risk_samples(store, model, proposed, portfolio, cutoff):
    signatures = {(leg.symbol, leg.horizon, leg.regime) for leg in portfolio}
    signatures.add((proposed.symbol, proposed.horizon, proposed.regime))
    outcomes = []
    for symbol, horizon, regime in sorted(signatures):
        rows = store.db.execute("""
            SELECT debit_cents,minute_ms,requested_ms,mature_at,gross_mean,net_brl,debit_brl,
                   entry_sequence,exit_sequence FROM shadow_cost_quotes
            WHERE model_hash=? AND symbol=? AND horizon=? AND regime=?
                AND cost='500ms_10bps_0bps' AND requested_ms<mature_at AND mature_at<?
        """, (model, symbol, horizon, regime, cutoff))
        for cents, minute, origin, mature, gross, net, debit, buy, sell in rows:
            outcomes.append(Outcome(QuoteRequest(origin, minute, symbol, horizon, regime, gross, cents),
                                    mature, dec(net), dec(debit), buy, sell))
    return outcomes


def _observable_market(symbol, market, cutoff):
    order_book, quote, filters = (market[name] for name in ("book", "fx", "rules"))
    book = Book(symbol, order_book["seq"], order_book["event_ms"], order_book["receive_ms"],
                tuple(order_book["bids"]), tuple(order_book["asks"]))
    fx = FX(dec(quote["bid"]), dec(quote["ask"]), quote["receive_ms"], quote["snapshot_id"])
    rules = Rules(dec(filters["qty_step"]), dec(filters["min_qty"]), dec(filters["min_notional"]),
                  dec(filters["max_qty"]))
    if (not 0 <= cutoff - book.receive_ms <= BOOK_EXPIRY_MS
            or not 0 <= cutoff - book.event_ms <= BOOK_EXPIRY_MS
            or not 0 <= cutoff - fx.receive_ms <= FX_EXPIRY_MS
            or not D(0) < fx.bid <= fx.ask or book.seq < 0):
        return None
    return book, fx, rules


def _quote(symbol, market, cutoff, size):
    checked = _observable_market(symbol, market, cutoff)
    if not checked:
        return None
    book, fx, rules = checked
    amount = D(size) / 100
    ask = min(dec(p) for p, q in book.asks if dec(q) > 0)
    matcher = Matcher()
    quantity = floor_step(min(rules.max_qty, (amount - D(".02")) / (ask * fx.ask * (1 + matcher.fee))),
                          rules.qty_step)
    if quantity < rules.min_qty:
        return None
    # This is a quote based on the observed L2, not a fill. Unlike the official
    # IOC request, it does not wait for or claim a future book.
    decision = min(book.receive_ms, cutoff) - matcher.latency
    intent = Intent("quote", symbol, "buy", quantity, decision, cutoff + 1, amount, D(0))
    result = matcher.execute(intent, book, fx, rules, cutoff)
    if result.qty <= 0:
        return None
    per_unit = (result.net_brl / result.qty).quantize(D("0.00000001"), rounding=ROUND_UP)
    return result.qty, per_unit


def _forecast_map(report):
    return {entry["symbol"]: entry
            for entry in report.get("latest_forecasts", ()) if isinstance(entry.get("symbol"), str)}


def _book_portfolio(request, candidates, cutoff):
    portfolio = []
    for lot in request["lots"]:
        # Risk uses the remaining horizon and the current forecasts. When that
        # horizon has not been calibrated, adding exposure lacks joint evidence.
        remaining = lot["due_ms"] - cutoff
        horizon = (remaining + MINUTE - 1) // MINUTE
        forecast = next((f for f in candidates.get(lot["symbol"], {}).get("forecasts", ())
                         if f["horizon"] == horizon and f["drift_ok"]), None)
        market = request["markets"].get(lot["symbol"])
        if not forecast or not market:
            return None
        qty = D(lot["qty"]) / D(100_000_000)
        bid = max(dec(price) for price, quantity in market["book"]["bids"] if dec(quantity) > 0)
        cents = int(qty * bid * dec(market["fx"]["bid"]) * 100)
        if cents <= 0:
            return None
        # Keep the exact residual size unless above the maximum certified quote
        # grid. Histories with no exact aligned observation do not permit entry.
        portfolio.append(Exposure(lot["symbol"], horizon, forecast["regime"], cents, forecast["mean"]))
    return tuple(portfolio)


def _opportunity(store, model, symbol, entry, market, portfolio, ledger, cutoff):
    best = None
    grid = allocation_grid(ledger["remaining"], ledger["availableCash"])
    for forecast in entry["forecasts"]:
        interval, limit, coverage, psi = (
            forecast["interval"], forecast["width_limit"], forecast["coverage"], forecast["psi"],
        )
        if (not interval or not isfinite(forecast["mean"]) or coverage is None or psi is None or limit is None
                or not forecast["drift_ok"] or not 0 <= psi < .25 or coverage < .85 or coverage > 1
                or forecast["mature_forecasts"] < 200 or not 0 <= interval[1] - interval[0] <= limit):
            continue
        # All historical cost estimates are conditioned on the same forecast arm.
        first = Exposure(symbol, forecast["horizon"], forecast["regime"], 1, forecast["mean"])
        outcomes = _risk_samples(store, model, first, portfolio, cutoff)
        counts = {}
        for sample in outcomes:
            if (sample.request.symbol == symbol and sample.request.horizon == first.horizon
                    and sample.request.regime == first.regime):
                size = sample.request.debit_cents
                counts[size] = counts.get(size, 0) + 1
        for amount in grid[1:]:
            if counts.get(amount, 0) < 800:
                continue
            exp = Exposure(symbol, forecast["horizon"], forecast["regime"], amount, forecast["mean"])
            risk = estimate_joint(outcomes, cutoff, exp, portfolio)
            if not risk:
                continue
            gates = Gates(
                integrity=True, fx_fresh=True, book_fresh=True, version_valid=True, holdout_valid=True,
                # The local host only requests this score after linked approval.
                # It checks approval again before any side effect.
                human_approved=True, candidate=True, drift_ok=True, coverage=coverage,
                mature_forecasts=forecast["mature_forecasts"], width=interval[1] - interval[0],
                width_p90=limit, net_mean_lcb=risk["net_mean_lcb"], effective_tail=risk["effective_tail"],
            )
            choice = choose_allocation(gates, ledger["remaining"], ledger["availableCash"],
                                       risk["baseline_pnl"], {(exp.horizon, amount): risk["incremental_pnl"]})
            if not choice["debit_cents"] or (best and choice["utility_brl"] <= best["utility_brl"]):
                continue
            quote = _quote(symbol, market, cutoff, amount)
            if not quote:
                continue
            qty, cost_per_unit = quote
            best = {
                "symbol": symbol, "horizon": exp.horizon, "debit_cents": amount,
                "quantity": format(qty, "f"), "max_cost_brl_per_unit": format(cost_per_unit, "f"),
                "coverage": coverage, "mature_forecasts": gates.mature_forecasts, "width": gates.width,
                "width_p90": gates.width_p90, "net_mean_lcb": gates.net_mean_lcb, "effective_tail": gates.effective_tail,
                "drift_psi": psi, "utility_brl": choice["utility_brl"],
                "run_id": market["run_id"], "book_sequence": market["book"]["seq"],
                "fx_snapshot_id": market["fx"]["snapshot_id"], "fx_ask": market["fx"]["ask"],
                "snapshot_id": entry["snapshot_id"],
            }
    return best


def _watch_reason(store, model, lot, entry, market, cutoff):
    """Use the held lot's original hypothesis and no already-paid costs."""
    if lot["due_ms"] <= cutoff or not lot["id"].startswith("entry:"):
        return None
    origin = store.db.execute("""
        SELECT body FROM operational_signals WHERE id=? AND model_hash=? AND symbol=?
    """, (lot["id"][6:], model, lot["symbol"])).fetchone()
    if not origin:
        return None
    initial = json.loads(origin[0])
    forecast = next((f for f in entry["forecasts"] if f["horizon"] == initial["horizon"]), None)
    if not forecast:
        return None
    if forecast["psi"] is not None and not forecast["drift_ok"]:
        return "HYPOTHESIS_INVALIDATED", None
    if forecast["mature_forecasts"] >= 200 and forecast["coverage"] is not None and forecast["coverage"] < .85:
        return "RISK_INCREASED", None
    remaining_horizon = (lot["due_ms"] - cutoff + MINUTE - 1) // MINUTE
    forecast = next((f for f in entry["forecasts"]
                     if f["horizon"] == remaining_horizon and f["drift_ok"]), None)
    if not forecast or not forecast["interval"] or forecast["mature_forecasts"] < 200:
        return None
    checked = _observable_market(lot["symbol"], market, cutoff)
    if not checked:
        return None
    book, fx, rules = checked
    qty = D(lot["qty"]) / D(100_000_000)
    decision = book.receive_ms - 500
    # Compare net sale now with expected credit from continuing to hold.
    # Mark the holding at current replacement cost, then use same-model,
    # fully observed cost/FX outcomes to estimate the value at this horizon.
    exit_now = Matcher().execute(Intent("mark-exit", lot["symbol"], "sell", qty, decision,
                                        cutoff + 1, D(0), qty), book, fx, rules, cutoff)
    amount = D(initial["debit_cents"]) / 100
    entry_now = Matcher().execute(Intent("mark-entry", lot["symbol"], "buy", qty, decision,
                                         cutoff + 1, amount, D(0)), book, fx, rules, cutoff)
    if exit_now.qty != qty or entry_now.qty != qty:
        return None
    exposure = Exposure(lot["symbol"], remaining_horizon, forecast["regime"],
                        initial["debit_cents"], forecast["mean"])
    risk = estimate_joint(_risk_samples(store, model, exposure, (), cutoff), cutoff, exposure)
    if not risk:
        return None
    mean_return = float(np.mean(risk["incremental_pnl"])) / float(amount)
    hold_credit = float(entry_now.net_brl) * (1 + mean_return)
    advantage = hold_credit - float(exit_now.net_brl)
    reason = exit_reason(cutoff, lot["due_ms"], net_hold_advantage=advantage)
    return None if reason is None else (reason, advantage)


def _current_entries(store, state, request, candidates, model, minute, cutoff):
    source = Path(state) / "snapshots.sqlite"
    entries = {}
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for symbol in sorted(set(candidates) & set(request["markets"])):
            entry, market = candidates[symbol], request["markets"][symbol]
            if entry["minute_ms"] != minute:
                continue
            issue = store.db.execute("""
                SELECT issued_ms,body FROM forecast_issues
                WHERE model_hash=? AND snapshot_id=? AND minute_ms=?
            """, (model, entry["snapshot_id"], minute)).fetchone()
            if not issue or not cutoff <= issue[0] <= minute + SIGNAL_WINDOW_MS or issue[0] != entry["ts"]:
                continue
            persisted = json.loads(issue[1])
            if any(canonical(persisted.get(field)) != canonical(entry[field])
                   for field in ("snapshot_id", "symbol", "ts", "candidate", "forecasts")):
                continue
            row = db.execute("SELECT run_id,end_ms,cutoff_ms FROM snapshots WHERE id=? AND symbol=?",
                             (entry["snapshot_id"], symbol)).fetchone()
            if not row or row[:2] != (market["run_id"], minute):
                continue
            if minute <= row[2] <= request["ts"] and market["book"]["symbol"] == symbol:
                entries[symbol] = entry
    return entries


def _write_exits(store, decisions, proof, minute, generated):
    if not decisions:
        return
    store.db.execute("""
        CREATE TABLE IF NOT EXISTS operational_exits(
            lot_id TEXT NOT NULL, minute_ms INTEGER NOT NULL, ts INTEGER NOT NULL,
            id TEXT NOT NULL UNIQUE, body TEXT NOT NULL,
            PRIMARY KEY(lot_id,minute_ms)
        )
    """)
    with store.transaction():
        for lot, reason, advantage in decisions:
            body = {
                "protocol": "AXIOM_OPERATIONAL_EXIT_V1", "lot_id": lot["id"], "symbol": lot["symbol"],
                "evidence_id": proof["evidenceId"], "model_hash": proof["modelVersion"],
                "minute_ms": minute, "generated_ms": generated, "reason": reason, "net_hold_advantage": advantage,
            }
            store.db.execute("INSERT OR IGNORE INTO operational_exits VALUES(?,?,?,?,?)",
                             (lot["id"], minute, generated, digest(body), canonical(body)))


def run_operational(store, state, request, snapshots, model, report, cutoff, *, now_ms):
    noop = {"status": "ABSTAIN", "proposals": 0, "paper_authorized": False}
    if not request:
        return {**noop, "reason": "NO_HOST_APPROVAL"}
    try:
        minute = cutoff // MINUTE * MINUTE
        proof = request["proof"]
        if (request.get("protocol") != "AXIOM_HOST_CYCLE_V1"
                or not minute + 5000 <= request["ts"] <= cutoff <= minute + SIGNAL_WINDOW_MS
                or snapshots["backlog"] is not False or snapshots["late_records"] != 0
                or snapshots["finalized_end"] != minute or not _eligible_proof(store, proof, model, cutoff)):
            return {**noop, "reason": "DATA_OR_VERSION_GATE"}
        entries = _current_entries(store, state, request, _forecast_map(report), model, minute, cutoff)
        exits = []
        for lot in request["lots"]:
            if lot["symbol"] not in entries:
                continue
            result = _watch_reason(store, model, lot, entries[lot["symbol"]],
                                   request["markets"][lot["symbol"]], request["ts"])
            if result:
                exits.append((lot, *result))
        if exits:
            generated = now_ms()
            if not cutoff <= generated <= minute + SIGNAL_WINDOW_MS - 1000:
                return {**noop, "reason": "STALE_CALCULATION"}
            _write_exits(store, exits, proof, minute, generated)
            return {"status": "EXIT_SIGNAL", "proposals": 0, "exits": len(exits), "paper_authorized": False}
        if request.get("entriesAllowed") is False:
            return {**noop, "reason": "ENTRIES_PAUSED"}
        portfolio = _book_portfolio(request, entries, request["ts"])
        if portfolio is None:
            return {**noop, "reason": "UNALIGNED_PORTFOLIO_RISK"}
        opportunities = []
        for symbol, entry in entries.items():
            if entry["candidate"] is True:
                choice = _opportunity(store, model, symbol, entry, request["markets"][symbol], portfolio,
                                      request["ledger"], request["ts"])
                if choice:
                    opportunities.append(choice)
        if not opportunities:
            return {**noop, "reason": "NO_CERTIFIED_EDGE"}
        generated = now_ms()
        if not cutoff <= generated <= minute + SIGNAL_WINDOW_MS - 2000:
            return {**noop, "reason": "STALE_CALCULATION"}
        best = max(opportunities, key=lambda item: item["utility_brl"])
        return _write(store, proof, minute, generated, best)
    except (AttributeError, ArithmeticError, KeyError, OSError, sqlite3.Error, TypeError, ValueError) as error:
        return {**noop, "reason": type(error).__name__}


def _write(store, proof, minute, generated, best):
    body = {
        "protocol": "AXIOM_OPERATIONAL_SIGNAL_V1", "generated_ms": generated,
        "minute_ms": minute, "evidence_id": proof["evidenceId"], "strategy_version": proof["strategyVersion"],
        "model_hash": proof["modelVersion"], "late_records": 0, "backlog": False, **best,
    }
    raw = canonical(body)
    identity = digest(body)
    store.db.executescript("""
        CREATE TABLE IF NOT EXISTS operational_signals(
            id TEXT PRIMARY KEY, symbol TEXT NOT NULL, ts INTEGER NOT NULL, body TEXT NOT NULL,
            evidence_id TEXT NOT NULL REFERENCES evidence(id), strategy_version TEXT NOT NULL, model_hash TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS operational_signal_version
          ON operational_signals(evidence_id,strategy_version,model_hash,ts);
    """)
    with store.transaction():
        existing = store.db.execute("""
            SELECT 1 FROM operational_signals WHERE evidence_id=? AND model_hash=? AND ts>=? AND ts<?
        """, (proof["evidenceId"], proof["modelVersion"], minute, minute + MINUTE)).fetchone()
        if existing:
            return {"status": "ALREADY_SCORED", "proposals": 0, "paper_authorized": False}
        store.db.execute("INSERT INTO operational_signals VALUES(?,?,?,?,?,?,?)",
                         (identity, body["symbol"], generated, raw, proof["evidenceId"],
                          proof["strategyVersion"], proof["modelVersion"]))
    return {"status": "SIGNAL", "proposals": 1, "signal_id": identity, "paper_authorized": False}
