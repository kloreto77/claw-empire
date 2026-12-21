"""Causal, isolated IOC counterfactuals and aligned portfolio stress scenarios."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal as D
from hashlib import sha256

import numpy as np

from axiom_cycle import deadline
from axiom_ioc import Intent, Matcher, floor_step
from axiom_replay import RecordedMarkets, _records
from axiom_research import DAY, HORIZONS, MINUTE


@dataclass(frozen=True)
class QuoteRequest:
    ts: int
    minute_ms: int
    symbol: str
    horizon: int
    regime: str
    gross_mean: float
    debit_cents: int


@dataclass(frozen=True)
class Outcome:
    request: QuoteRequest
    mature_at: int
    net_brl: D
    debit_brl: D
    entry_sequence: int
    exit_sequence: int


@dataclass
class OpenQuote:
    request: QuoteRequest
    intent: Intent
    matcher: Matcher
    due: int
    entry: object = None


def _open_quote(request, market, index, cost):
    book, fx, rules = market
    matcher = Matcher(*cost)
    due = deadline(request.ts, request.horizon)
    if due != request.ts + request.horizon * MINUTE:
        # Do not mix a shortened calendar exit with fixed-horizon samples.
        return None
    amount = D(request.debit_cents) / 100
    ask = min(price for price, quantity in book.asks if quantity > 0)
    quantity = floor_step(min(rules.max_qty, amount / (ask * fx.ask * (1 + matcher.fee))), rules.qty_step)
    if quantity < rules.min_qty:
        return None
    intent = Intent(f"{index}:buy", request.symbol, "buy", quantity, request.ts,
                    request.ts + 5000, amount, D(0))
    return OpenQuote(request, intent, matcher, due)


def quote_replay(paths, requests, cutoff, *, cost=(500, 10, 0)):
    """Measure fixed-size standalone counterfactuals, never wallet executions.

    The book impact model errs conservatively: by design a round trip is only
    a sample if its sell can close all entry quantity on one eligible IOC.
    """
    requests = sorted(requests, key=lambda r: (r.ts, r.symbol, r.horizon, r.debit_cents))
    for previous, request in zip([None] + requests, requests):
        if (request.horizon not in HORIZONS or not request.minute_ms <= request.ts <= request.minute_ms + 15_000
                or type(request.debit_cents) is not int or not 0 < request.debit_cents <= 200_000
                or not np.isfinite(request.gross_mean) or request.ts > cutoff
                or previous and (previous.ts, previous.symbol, previous.horizon, previous.debit_cents)
                == (request.ts, request.symbol, request.horizon, request.debit_cents)):
            raise ValueError("invalid or conflicting counterfactual")
    if not requests:
        return {"quotes": 0, "outcomes": (), "rejected": {}, "collector_sha256": None}
    cursor = iter(enumerate(requests))
    pending = next(cursor, None)
    opened = defaultdict(dict)
    symbols_active = set()
    results, rejected = [], Counter()
    markets, source_digest = RecordedMarkets(), sha256()
    for ts, event in _records(paths, cutoff, source_digest, markets):
        while pending and pending[1].ts <= ts:
            index, request = pending
            market, reason = markets.for_symbol(request.symbol, request.ts)
            if reason:
                rejected[reason] += 1
            else:
                execution = _open_quote(request, market, index, cost)
                if execution is None:
                    rejected["MIN_QTY_OR_SESSION_END"] += 1
                else:
                    opened[request.symbol][index] = execution
                    symbols_active.add(request.symbol)
            pending = next(cursor, None)
        before = markets.run
        known = symbols_active.intersection(markets.books)
        try:
            symbol = markets.observe(event, ts)
        except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError):
            markets._clear()
            symbol = None
            rejected["MARKET_INTEGRITY"] += 1
        invalid = symbols_active if markets.run != before else known.difference(markets.books)
        for expired in tuple(invalid):
            rejected["SESSION_OR_DEPTH_GAP"] += len(opened.pop(expired, {}))
            symbols_active.discard(expired)
        if symbol not in symbols_active:
            continue
        market, reason = markets.for_symbol(symbol, ts)
        for index, quote in list(opened[symbol].items()):
            expiry = quote.due + 5000 if quote.entry is not None else quote.intent.expiry_ms
            if ts > expiry:
                del opened[symbol][index]
                rejected["EXIT_EXPIRED" if quote.entry is not None else "ENTRY_EXPIRED"] += 1
                continue
            earliest = (quote.due if quote.entry is not None else quote.intent.decision_ms) + quote.matcher.latency
            if ts < earliest or market is None:
                continue
            book, fx, rules = market
            if quote.entry is None:
                fill = quote.matcher.execute(quote.intent, book, fx, rules, ts)
                if fill.qty:
                    quote.entry = fill
                else:
                    del opened[symbol][index]
                    rejected[fill.reason] += 1
                continue
            entry = quote.entry
            intent = Intent(f"{index}:sell", symbol, "sell", entry.qty, quote.due, expiry, D(0), entry.qty)
            fill = quote.matcher.execute(intent, book, fx, rules, ts)
            del opened[symbol][index]
            if fill.qty != entry.qty:
                rejected["EXIT_NOT_FULL"] += 1
                continue
            results.append(Outcome(quote.request, ts, fill.net_brl - entry.net_brl, entry.net_brl,
                                   entry.sequence, fill.sequence))
        if not opened[symbol]:
            symbols_active.discard(symbol)
    waiting = int(pending is not None) + sum(1 for _ in cursor)
    rejected["AWAITING_OBSERVATION"] += waiting + sum(map(len, opened.values()))
    if markets.counts["depth_gaps"] or markets.counts["invalid_records"] or markets.counts["incomplete_records"]:
        rejected["MARKET_INTEGRITY"] += 1
    return {"quotes": len(requests), "outcomes": tuple(results),
            "rejected": {key: value for key, value in sorted(rejected.items()) if value},
            "collector_sha256": source_digest.hexdigest()}


@dataclass(frozen=True)
class Exposure:
    symbol: str
    horizon: int
    regime: str
    debit_cents: int
    gross_mean: float


def _aligned(outcomes, now, legs):
    buckets = {l: {} for l in legs}
    signatures = defaultdict(list)
    for leg in legs:
        signatures[(leg.symbol, leg.horizon, leg.regime, leg.debit_cents)].append(leg)
    for sample in outcomes:
        request = sample.request
        if not request.ts < sample.mature_at < now:
            continue
        signature = (request.symbol, request.horizon, request.regime, request.debit_cents)
        for leg in signatures.get(signature, ()):
            # Mean forecast is the price component; the residual retains observed
            # FX, spread, liquidity depth, round-trip fees and simulated latency.
            residual = float(sample.net_brl / sample.debit_brl) - request.gross_mean
            buckets[leg][request.minute_ms] = (leg.gross_mean + residual) * leg.debit_cents / 100
    common = sorted(set.intersection(*(set(buckets[leg]) for leg in legs)))
    values = np.column_stack([[buckets[leg][ts] for ts in common] for leg in legs])
    return np.asarray(common, dtype=np.int64), values


def estimate_joint(outcomes, now, proposal, portfolio=()):
    """Evaluate comparable fully matured observations and preserve cross-asset pairing."""
    portfolio = tuple(portfolio)
    timestamps, values = _aligned(outcomes, now, (*portfolio, proposal))
    if len(values) < 800:
        return None
    # Exact millisecond nonoverlap bound for the overlapping forward outcomes.
    spacing = max(p.horizon for p in (*portfolio, proposal)) * MINUTE
    last = -spacing
    independent = 0
    for ts in timestamps:
        if ts - last >= spacing:
            independent += 1
            last = ts
    effective_tail = .05 * independent
    if effective_tail < 40:
        return None
    days = timestamps // DAY
    distinct = np.unique(days)
    if len(distinct) < 30:
        return None
    # Resample whole daily blocks to avoid counting intraday observations as iid.
    means = np.asarray([values[days == day, -1].mean() for day in distinct])
    rng = np.random.default_rng(42)
    bootstrap_means = rng.choice(means, (2000, len(means))).mean(axis=1)
    return {"baseline_pnl": values[:, :-1].sum(axis=1), "incremental_pnl": values[:, -1],
            "net_mean_lcb": float(np.quantile(bootstrap_means, .025)),
            "effective_tail": effective_tail, "aligned_observations": len(values),
            "daily_blocks": len(distinct)}


def _cost_id(cost):
    return f"{cost[0]}ms_{cost[1]}bps_{cost[2]}bps"


def _table(store):
    store.db.executescript("""
        CREATE TABLE IF NOT EXISTS shadow_cost_quotes(
            model_hash TEXT NOT NULL, symbol TEXT NOT NULL, horizon INTEGER NOT NULL,
            regime TEXT NOT NULL, debit_cents INTEGER NOT NULL, minute_ms INTEGER NOT NULL,
            cost TEXT NOT NULL, requested_ms INTEGER NOT NULL, mature_at INTEGER NOT NULL,
            gross_mean REAL NOT NULL, net_brl TEXT NOT NULL, debit_brl TEXT NOT NULL,
            entry_sequence INTEGER NOT NULL, exit_sequence INTEGER NOT NULL,
            PRIMARY KEY(model_hash,symbol,horizon,regime,debit_cents,minute_ms,cost)
        );
        CREATE INDEX IF NOT EXISTS shadow_cost_maturity
        ON shadow_cost_quotes(model_hash,cost,mature_at);
    """)


def save_quotes(store, model_hash, cost, outcomes):
    _table(store)
    entries = []
    for sample in outcomes:
        r = sample.request
        entries.append((model_hash, r.symbol, r.horizon, r.regime, r.debit_cents, r.minute_ms,
                        _cost_id(cost), r.ts, sample.mature_at, r.gross_mean, str(sample.net_brl),
                        str(sample.debit_brl), sample.entry_sequence, sample.exit_sequence))
    with store.transaction():
        store.db.executemany("INSERT OR IGNORE INTO shadow_cost_quotes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", entries)


def read_mature_quotes(store, model_hash, now, cost=(500, 10, 0), *, signatures=None, after=0):
    _table(store)
    args = [model_hash, _cost_id(cost), now, after]
    selection = ""
    if signatures is not None:
        if not signatures:
            return
        ordered = sorted(set(signatures))
        selection = "AND (symbol,horizon,regime) IN (VALUES " + ",".join("(?,?,?)" for _ in ordered) + ")"
        args.extend(value for signature in ordered for value in signature)
    rows = store.db.execute("""
        SELECT symbol,horizon,regime,debit_cents,minute_ms,requested_ms,mature_at,gross_mean,
               net_brl,debit_brl,entry_sequence,exit_sequence
        FROM shadow_cost_quotes WHERE model_hash=? AND cost=? AND mature_at < ? AND mature_at >= ?
        """ + selection + " ORDER BY mature_at,minute_ms,symbol,horizon,debit_cents", args)
    for symbol,horizon,regime,debit,minute,requested,matured,gross,net,paid,entry,exit in rows:
        yield Outcome(QuoteRequest(requested, minute, symbol, horizon, regime, gross, debit),
                      matured, D(net), D(paid), entry, exit)
