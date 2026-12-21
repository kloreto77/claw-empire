"""Host-only shadow intents, mature quote collection and observed-day accounting."""

from collections import defaultdict
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from hashlib import sha256
from itertools import groupby
from pathlib import Path
from time import time_ns
import json
import re
import zlib

from axiom_cycle import ShadowCycle
from axiom_forecast import _forecast_tables, exit_reason
from axiom_ioc import Intent, Matcher
from axiom_policy import Gates, choose_allocation
from axiom_replay import RecordedMarkets, _expire, _needs_book, _records
from axiom_research import DAY, MINUTE
from axiom_science import Science, canonical, digest
from axiom_shadow_costs import Exposure, QuoteRequest, estimate_joint, quote_replay, read_mature_quotes, save_quotes
from axiom_validation import SCENARIOS, _day, _midnight

NOMINAL = (500, 10, 0)
QUOTE_AMOUNTS = (5_000, 50_000, 100_000, 200_000)
MAX_QUOTE_LOOKBACK_DAYS = 90
_DAY_LOG = re.compile(r"^([0-9]{4}-[0-9]{2}-[0-9]{2})\.ndjson(?:\.gz)?$")


def _clock():
    return time_ns() // 1_000_000


def _paths(paths, start, end):
    # The collector opens a new connection within 24 hours. Include the day
    # before the first requests to seed its recorded universe and snapshots.
    lo = (datetime.fromtimestamp(start / 1000, timezone.utc).date() - timedelta(days=1)).isoformat()
    hi = datetime.fromtimestamp(end / 1000, timezone.utc).date().isoformat()
    return [p for p in paths if not (m := _DAY_LOG.fullmatch(Path(p).name)) or lo <= m[1] <= hi]


def _tables(store):
    _forecast_tables(store)
    store.db.executescript("""
        CREATE TABLE IF NOT EXISTS shadow_quote_days(
            model_hash TEXT NOT NULL, day TEXT NOT NULL, body TEXT NOT NULL,
            PRIMARY KEY(model_hash,day)
        );
        CREATE TABLE IF NOT EXISTS shadow_intents(
            model_hash TEXT NOT NULL, snapshot_id TEXT NOT NULL, ts INTEGER NOT NULL, body BLOB NOT NULL,
            PRIMARY KEY(model_hash,snapshot_id)
        );
        CREATE INDEX IF NOT EXISTS shadow_intents_time ON shadow_intents(model_hash,ts);
        CREATE TABLE IF NOT EXISTS shadow_observed_days(
            experiment TEXT NOT NULL, day TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(experiment,day)
        );
    """)


def _quotes_for(store, model_hash, forecasts, now):
    needed = {(issue["symbol"], f["horizon"], f["regime"]) for issue in forecasts for f in issue["forecasts"]}
    return list(read_mature_quotes(store, model_hash, now, signatures=needed,
                                  after=now - MAX_QUOTE_LOOKBACK_DAYS * DAY))


def _gates(forecast, estimate):
    low, high = forecast["interval"]
    return Gates(
        integrity=True, fx_fresh=False, book_fresh=False, version_valid=True,
        holdout_valid=False, human_approved=False, candidate=True, drift_ok=forecast["drift_ok"],
        coverage=forecast["coverage"], mature_forecasts=forecast["mature_forecasts"],
        width=high - low, width_p90=forecast["width_limit"], net_mean_lcb=estimate["net_mean_lcb"],
        effective_tail=estimate["effective_tail"],
    )


def _eligible(forecast):
    return (
        forecast["interval"] is not None and forecast["width_limit"] is not None
        and forecast["coverage"] is not None and forecast["coverage"] >= .85
        and forecast["mature_forecasts"] >= 200 and forecast["drift_ok"]
        and forecast["interval"][1] - forecast["interval"][0] <= forecast["width_limit"]
    )


def record_online_decisions(store, forecast_report, *, clock=_clock):
    """Persist real-time candidate decisions. Replay cannot retroactively create them."""
    _tables(store)
    model_hash = forecast_report["model_hash"]
    now = clock()
    issues = [issue for issue in forecast_report.get("latest_forecasts", ())
              if issue["candidate"] and 0 <= now - issue["ts"]
              and issue["minute_ms"] + 5000 <= now <= issue["minute_ms"] + 15_000
              and any(_eligible(f) for f in issue["forecasts"])]
    if not issues:
        return {"status": "AWAITING_ELIGIBLE_FORECASTS", "intents": 0}
    quotes = _quotes_for(store, model_hash, issues, now)
    if not quotes:
        return {"status": "WAITING_COST_EVIDENCE", "intents": 0}
    grouped = defaultdict(list)
    for sample in quotes:
        request = sample.request
        grouped[(request.symbol, request.horizon, request.regime, request.debit_cents)].append(sample)
    signed = []
    for issue in issues:
        best = None
        for forecast in issue["forecasts"]:
            if not _eligible(forecast):
                continue
            for amount in QUOTE_AMOUNTS:
                proposal = Exposure(issue["symbol"], forecast["horizon"], forecast["regime"],
                                    amount, forecast["mean"])
                support = grouped[(proposal.symbol, proposal.horizon, proposal.regime, proposal.debit_cents)]
                estimate = estimate_joint(support, now, proposal) if len(support) >= 800 else None
                if estimate is None:
                    continue
                gates = _gates(forecast, estimate)
                key = (proposal.horizon, amount)
                potential = replace(gates, fx_fresh=True, book_fresh=True)
                result = choose_allocation(potential, 200_000, 200_000, estimate["baseline_pnl"],
                                           {key: estimate["incremental_pnl"]}, research_shadow=True)
                if result["debit_cents"] and (best is None or result["utility_brl"] > best["utility_brl"]):
                    best = {**result, "gates": asdict(gates),
                            "increments": estimate["incremental_pnl"].tolist()}
        if best is None:
            continue
        decided = clock()
        if not issue["ts"] <= decided <= issue["minute_ms"] + 15_000:
            continue
        signed.append((model_hash, issue["snapshot_id"], decided, zlib.compress(canonical({
            **best, "symbol": issue["symbol"], "issue_ms": issue["ts"],
            "scene": "FLAT_PORTFOLIO", "as_of_ms": now,
        }).encode(), 1)))
    if signed:
        with store.transaction():
            store.db.executemany("INSERT OR IGNORE INTO shadow_intents VALUES(?,?,?,?)", signed)
    return {"status": "INTENTS_RECORDED" if signed else "ABSTAIN", "intents": len(signed)}


def _harvest(store, paths, model_hash, day, cutoff):
    if store.db.execute("SELECT 1 FROM shadow_quote_days WHERE model_hash=? AND day=?",
                        (model_hash, day.isoformat())).fetchone():
        return
    start, end = _midnight(day), _midnight(day + timedelta(days=1))
    queries = []
    for (raw,) in store.db.execute("""
        SELECT body FROM forecast_issues WHERE model_hash=? AND issued_ms>=? AND issued_ms<?
        ORDER BY issued_ms,snapshot_id
    """, (model_hash, start, end)):
        issue = json.loads(raw)
        if not issue["candidate"]:
            continue
        for forecast in issue["forecasts"]:
            for amount in QUOTE_AMOUNTS:
                queries.append(QuoteRequest(issue["ts"], issue["minute_ms"], issue["symbol"],
                                            forecast["horizon"], forecast["regime"], forecast["mean"], amount))
    result = quote_replay(_paths(paths, start, end), queries, min(end, cutoff))
    save_quotes(store, model_hash, NOMINAL, result["outcomes"])
    body = {k: v for k, v in result.items() if k != "outcomes"}
    body["matured"] = len(result["outcomes"])
    store.db.execute("INSERT OR IGNORE INTO shadow_quote_days VALUES(?,?,?)",
                     (model_hash, day.isoformat(), canonical(body)))


def prepare_holdout(paths, state, model_hashes, cutoff):
    """Harvest one closed observed day per arm and test real economic support."""
    store = Science(Path(state) / "science.sqlite")
    try:
        _tables(store)
        yesterday = _day(cutoff) - timedelta(days=1)
        ready = True
        for model_hash in model_hashes.values():
            # With an interrupted scientific worker, resume the oldest days
            # where real predictions were emitted. No signals are synthesized.
            earliest = store.db.execute("SELECT min(issued_ms) FROM forecast_issues WHERE model_hash=?",
                                        (model_hash,)).fetchone()[0]
            if earliest is None:
                ready = False
                continue
            day = max(_day(earliest), _day(cutoff) - timedelta(days=MAX_QUOTE_LOOKBACK_DAYS))
            harvested = {d for (d,) in store.db.execute(
                "SELECT day FROM shadow_quote_days WHERE model_hash=?", (model_hash,)
            )}
            while day.isoformat() in harvested:
                day += timedelta(days=1)
            if day <= yesterday:
                _harvest(store, paths, model_hash, day, cutoff)
            quotes = list(read_mature_quotes(store, model_hash, cutoff,
                                             after=cutoff - MAX_QUOTE_LOOKBACK_DAYS * DAY))
            samples = defaultdict(int)
            for outcome in quotes:
                r = outcome.request
                samples[Exposure(r.symbol, r.horizon, r.regime, r.debit_cents, 0.)] += 1
            if not any(count >= 800 and estimate_joint(quotes, cutoff, group) is not None
                       for group, count in samples.items()):
                ready = False
        return {"status": "READY" if ready else "WAITING_COST_EVIDENCE", "paper_authorized": False}
    finally:
        store.close()


class Portfolio:
    def __init__(self, cost, opening):
        self.cycle = ShadowCycle(Matcher(*cost))
        self.cycle.cash = D(str(opening))
        self.opening = self.peak = self.trough = self.mark = D(str(opening))
        self.drawdown = D(0)
        self.selected = set()
        self.last_mark = -1000

    def mark_at(self, now, markets):
        cycle = self.cycle
        equity = cycle.cash
        positions = defaultdict(lambda: D(0))
        for lot in cycle.lots.values():
            positions[lot.symbol] += lot.qty
        for symbol, qty in positions.items():
            market, otherwise = markets.for_symbol(symbol, now)
            if otherwise:
                return False
            book, fx, rules = market
            # A contemporaneous mark consumes recorded depth and fees conservatively.
            # It is not an execution and never changes the shadow portfolio.
            matcher = Matcher()
            intent = Intent("mark", symbol, "sell", qty, book.receive_ms - matcher.latency, now + 1, D(0), qty)
            if qty > rules.max_qty:
                return False
            mark = matcher.execute(intent, book, fx, rules, now)
            if mark.qty != qty:
                return False
            equity += mark.net_brl
        if equity <= 0:
            raise ValueError("nonpositive shadow equity")
        self.mark = equity
        self.last_mark = now
        self.peak = max(self.peak, equity)
        self.trough = min(self.trough, equity)
        self.drawdown = max(self.drawdown, 1 - equity / self.peak)
        return True

    def metrics(self):
        return {
            "open_brl": float(self.opening), "close_brl": float(self.mark),
            "high_brl": float(self.peak), "low_brl": float(self.trough), "max_drawdown": float(self.drawdown),
            "closed_trades": sum(event["kind"] == "EXIT" and event["closed"] for event in self.cycle.history),
            "violations": sum(event["kind"] == "EXIT" and event["late"] for event in self.cycle.history),
            "unresolved_exposure": len(self.cycle.lots),
        }


def _scenarios():
    pattern = re.compile(r"^(\d+)ms_(\d+)bps_(\d+)bps$")
    return {key: tuple(map(int, pattern.fullmatch(key).groups())) for key in SCENARIOS}


def _simulate_day(paths, start, end, intents, opening):
    portfolios = {name: Portfolio(cost, opening[name]) for name, cost in _scenarios().items()}
    markets, source = RecordedMarkets(), sha256()
    healthy = set()
    pending = iter(intents)
    current = next(pending, None)
    for ts, event in _records(_paths(paths, start, end), end - 1, source, markets):
        while current is not None and current[0] <= ts:
            decided, body = current
            market, otherwise = markets.for_symbol(body["symbol"], decided)
            if not otherwise:
                for portfolio in portfolios.values():
                    cycle = portfolio.cycle
                    _expire(cycle, decided)
                    if cycle.lots or cycle.pending:
                        # The persisted scientific intent was sized for no open
                        # positions. A joint estimate for concurrent lots is absent.
                        continue
                    key = (body["horizon"], body["debit_cents"])
                    gates = replace(Gates(**body["gates"]), fx_fresh=True, book_fresh=True)
                    proposal = cycle.decide(decided, body["symbol"], gates, [0.] * len(body["increments"]),
                                            {key: body["increments"]}, *market, research_shadow=True)
                    if proposal.get("intent_id"):
                        portfolio.selected.add((body["issue_ms"], body["symbol"], body["horizon"]))
            current = next(pending, None)
        known = set(markets.books) if ts >= start and any(p.cycle.lots for p in portfolios.values()) else set()
        try:
            symbol = markets.observe(event, ts)
        except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
            markets._clear()
            symbol = None
        gaps = known - markets.books.keys()
        if gaps:
            for portfolio in portfolios.values():
                for lot_id, lot in portfolio.cycle.lots.items():
                    reason = exit_reason(ts, lot.due, risk_increased=lot.symbol in gaps)
                    if reason == "RISK_INCREASED":
                        portfolio.cycle.request_exit(ts, lot_id, reason)
        if not symbol or ts < start:
            continue
        if ts // MINUTE not in healthy and markets.for_symbol(symbol, ts)[0] is not None:
            healthy.add(ts // MINUTE)
        for portfolio in portfolios.values():
            cycle = portfolio.cycle
            if _needs_book(cycle, symbol, ts):
                market, _ = markets.for_symbol(symbol, ts)
                if market is not None:
                    cycle.on_book(ts, *market)
                    portfolio.mark_at(ts, markets)
            elif ts - portfolio.last_mark >= 1000 and any(lot.symbol == symbol for lot in cycle.lots.values()):
                portfolio.mark_at(ts, markets)
    if not healthy:
        return None
    for portfolio in portfolios.values():
        _expire(portfolio.cycle, end - 1)
        if not portfolio.mark_at(end - 1, markets):
            return None
    return portfolios, source.hexdigest()


def _interval_score(actual, interval):
    low, high = interval
    return high - low + 20 * max(low - actual, actual - high, 0.)


def _regimes(outcomes, selected):
    result = {}
    for row in outcomes:
        if row["interval"] is None or row["fixed_interval"] is None:
            continue
        group = result.setdefault(row["regime"], {
            key: {"count": 0, "covered": 0, "interval_score_sum": 0., "fixed_interval_score_sum": 0.}
            for key in ("eligible", "selected")
        })
        actual = row["actual"]
        included = (row["ts"], row["symbol"], row["horizon"]) in selected
        for key in ("eligible", "selected") if included else ("eligible",):
            group[key]["count"] += 1
            group[key]["covered"] += row["interval"][0] <= actual <= row["interval"][1]
            group[key]["interval_score_sum"] += _interval_score(actual, row["interval"])
            group[key]["fixed_interval_score_sum"] += _interval_score(actual, row["fixed_interval"])
    return result


def build_day(paths, state, observed):
    """Build a sealed daily observation using only pre-maturity issues/intents."""
    store = Science(Path(state) / "science.sqlite")
    experiment = digest([observed.holdout_start_ms, observed.holdout_end_ms, observed.model_hashes])
    try:
        _tables(store)
        old = store.db.execute("SELECT body FROM shadow_observed_days WHERE experiment=? AND day=?",
                               (experiment, observed.day)).fetchone()
        if old:
            return json.loads(old[0])
        prior = (_day(observed.start_ms) - timedelta(days=1)).isoformat()
        previous = store.db.execute("SELECT body FROM shadow_observed_days WHERE experiment=? AND day=?",
                                    (experiment, prior)).fetchone()
        if previous:
            prior_arms = json.loads(previous[0])["arms"]
            if any(scene["unresolved_exposure"] for arm in prior_arms.values() for scene in arm["scenarios"].values()):
                return None
        elif observed.start_ms != observed.holdout_start_ms:
            return None
        arms, market_hashes, forecast_hashes, execution_hashes = {}, [], [], []
        for name, model_hash in sorted(observed.model_hashes.items()):
            rows = store.db.execute("""
                SELECT body FROM forecast_maturities WHERE model_hash=? AND issue_ms>=? AND issue_ms<?
                AND observed_ms<=? AND observed_ms>issue_ms ORDER BY issue_ms,snapshot_id,horizon
            """, (model_hash, observed.start_ms, observed.end_ms, observed.cutoff_ms)).fetchall()
            if not rows:
                return None
            outcomes = [json.loads(raw) for (raw,) in rows]
            intents = [
                (ts, json.loads(zlib.decompress(blob))) for ts, blob in store.db.execute("""
                    SELECT ts,body FROM shadow_intents WHERE model_hash=? AND ts>=? AND ts<?
                    ORDER BY ts,snapshot_id
                """, (model_hash, observed.start_ms, observed.end_ms))
            ]
            opening = {key: 100_000 if not previous else prior_arms[name]["scenarios"][key]["close_brl"]
                       for key in SCENARIOS}
            replayed = _simulate_day(paths, observed.start_ms, observed.end_ms, intents, opening)
            if replayed is None:
                return None
            portfolios, source = replayed
            regimes = _regimes(outcomes, portfolios["500ms_10bps_0bps"].selected)
            if not regimes:
                return None
            arms[name] = {"model_hash": model_hash,
                          "scenarios": {key: p.metrics() for key, p in portfolios.items()}, "regimes": regimes}
            market_hashes.append(source)
            forecast_hashes.append(digest(outcomes))
            execution_hashes.append(digest({key: p.cycle.history for key, p in portfolios.items()}))
        body = {"day": observed.day, "sources": {"market": digest(market_hashes),
                "forecasts": digest(forecast_hashes), "execution": digest(execution_hashes)}, "arms": arms}
        store.db.execute("INSERT OR IGNORE INTO shadow_observed_days VALUES(?,?,?)",
                         (experiment, observed.day, canonical(body)))
        return body
    finally:
        store.close()
