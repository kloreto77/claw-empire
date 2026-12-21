"""Causal, restartable candidate snapshots built from the Mesa collection journal.

This index only reads market observations. It has no ledger, model promotion,
or order interface. The journal remains the source of evidence.
"""
from collections import deque
from datetime import timezone
import gzip
import json
import math
import os
from pathlib import Path
import sqlite3

import numpy as np
import pandas as pd

from axiom_policy import COMPONENTS, CandidateDetector
from axiom_research import DAY, MINUTE, topology
from axiom_retention import open_log, segment_period
from axiom_science import canonical, digest


RAW_READ_LIMIT = 64 * 1024**2
MINUTE_LIMIT = 30
RECEIVE_LIMIT = 3000
FLUSH_GRACE = 2000
DETECTOR_FIELDS = tuple(name for group in COMPONENTS for name in group)
KINDS = ("FEATURE_1M", "LIQUIDITY_W1")
MINUTE_FIELDS = ("mid", "logReturn", "realizedVol", "spread", "imbalance",
                 "entropyBid", "entropyAsk", "flow")
LIQUIDITY_FIELDS = ("w1Bid", "w1Ask", "massBid", "massAsk", "referenceMassBid",
                    "referenceMassAsk")


def _state_file(state):
    return Path(state) / "snapshots.sqlite"


def _number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


class SnapshotPipeline:
    def __init__(self, state):
        self.path = _state_file(state)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS source_checkpoint(
                name TEXT PRIMARY KEY, offset INTEGER NOT NULL, sealed INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS pipeline_position(
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                start_ms INTEGER NOT NULL, finalized_end INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS minute_inputs(
                end_ms INTEGER NOT NULL, run_id TEXT NOT NULL, symbol TEXT NOT NULL,
                kind TEXT NOT NULL, received INTEGER NOT NULL, body TEXT NOT NULL,
                conflicting INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(end_ms,run_id,symbol,kind)
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS snapshots(
                end_ms INTEGER NOT NULL, symbol TEXT NOT NULL, run_id TEXT NOT NULL,
                cutoff_ms INTEGER NOT NULL, id TEXT NOT NULL UNIQUE,
                features TEXT NOT NULL, candidate TEXT NOT NULL, score REAL,
                PRIMARY KEY(end_ms,symbol,run_id)
            ) WITHOUT ROWID;
            CREATE INDEX IF NOT EXISTS snapshots_causal ON snapshots(cutoff_ms,end_ms,symbol);
            CREATE INDEX IF NOT EXISTS snapshots_reference ON snapshots(symbol,end_ms);
        """)

    def close(self):
        self.db.close()

    def _record(self, event, start, finalized):
        if event.get("operator_id") != "axiom-01" or event.get("schema_version") != 1:
            return False
        kind = event.get("kind")
        if kind not in KINDS:
            return False
        payload = event.get("data")
        if not isinstance(payload, dict):
            return False
        end = payload.get("end" if kind == "FEATURE_1M" else "minute_end")
        symbol = payload.get("symbol")
        run = event.get("run_id")
        received = event.get("ts_receive_utc")
        if (type(end) is not int or end % MINUTE or end < start or
            type(received) is not int or not end <= received <= end + RECEIVE_LIMIT or
            not isinstance(symbol, str) or not symbol or
            not isinstance(run, str) or not run):
            return False
        if end <= finalized:
            return True
        self.db.execute("""
            INSERT INTO minute_inputs(end_ms,run_id,symbol,kind,received,body)
            VALUES(?,?,?,?,?,?) ON CONFLICT(end_ms,run_id,symbol,kind) DO UPDATE
            SET conflicting=1
            WHERE minute_inputs.received<>excluded.received OR minute_inputs.body<>excluded.body
        """, (end, run, symbol, kind, received, canonical(payload)))
        return False

    def _ingest(self, paths, cutoff, start, finalized, byte_limit):
        remaining = byte_limit
        late = 0
        for path in paths:
            name = path.name.removesuffix(".gz")
            period = segment_period(name)
            segment_start = segment_end = None
            if period is not None:
                stamp, hours = period
                segment_start = int(stamp.astimezone(timezone.utc).timestamp() * 1000)
                segment_end = segment_start + hours * 60 * MINUTE
                if segment_end <= start:
                    continue

            checkpoint = self.db.execute(
                "SELECT offset,sealed FROM source_checkpoint WHERE name=?", (name,)
            ).fetchone()
            if checkpoint is not None and checkpoint["sealed"]:
                continue
            offset = checkpoint["offset"] if checkpoint else 0
            sealed = False
            exhausted = False
            with open_log(path, "rb") as stream:
                if not isinstance(stream, gzip.GzipFile) and os.fstat(stream.fileno()).st_size < offset:
                    raise ValueError("collection segment truncated")
                if stream.seek(offset) != offset:
                    raise ValueError("collection segment truncated")
                while remaining > 0:
                    line = stream.readline()
                    if not line or not line.endswith(b"\n"):
                        sealed = path.suffix == ".gz" or (
                            segment_end is not None and
                            segment_end + RECEIVE_LIMIT + FLUSH_GRACE < cutoff
                        )
                        exhausted = True
                        break
                    try:
                        event = json.loads(line)
                    except (ValueError, UnicodeError):
                        event = None
                    if isinstance(event, dict):
                        received = event.get("ts_receive_utc")
                        if type(received) is int and received > cutoff:
                            break
                        try:
                            late += self._record(event, start, finalized)
                        except (ValueError, OverflowError):
                            # Malformed local observations are never evidence.
                            pass
                    offset += len(line)
                    remaining -= len(line)

            self.db.execute("INSERT OR REPLACE INTO source_checkpoint VALUES(?,?,?)",
                            (name, offset, sealed))
            if not exhausted:
                # A buffered minute can arrive in the next segment around a UTC boundary.
                # Hold its watermark until the prefix and its successor have been read.
                complete = (segment_start if segment_start is not None else finalized)
                return min(cutoff, complete), byte_limit - remaining, late, True
        return cutoff, byte_limit - remaining, late, False

    def _detector(self, symbol, end, cache):
        if symbol not in cache:
            detector = CandidateDetector()
            history = deque()
            scores = deque()
            last = signal = -1
            for row in self.db.execute("""
                SELECT end_ms,features,candidate,score FROM snapshots
                WHERE symbol=? AND end_ms BETWEEN ? AND ?
                ORDER BY end_ms,run_id
            """, (symbol, end - 7*DAY, end - 1)):
                candidate = json.loads(row["candidate"])
                if candidate["reason"] in ("CONFLICTING_INPUT", "OVERLAPPING_RUN", "INVALID_MARKET"):
                    continue
                last = row["end_ms"]
                features = json.loads(row["features"])
                if all(name in features for name in DETECTOR_FIELDS):
                    history.append((last, np.asarray([features[n] for n in DETECTOR_FIELDS])))
                if row["score"] is not None:
                    scores.append((last, row["score"]))
                if candidate["candidate"]:
                    signal = last
            detector.history[symbol] = {
                "rows": history, "scores": scores, "last": last, "signal": signal,
            }
            cache[symbol] = detector
        return cache[symbol]

    def _topology(self, run_id, end, current, cache):
        observations = []
        for row in self.db.execute("""
            SELECT end_ms,symbol,body FROM minute_inputs
            WHERE run_id=? AND end_ms BETWEEN ? AND ? AND kind='FEATURE_1M' AND NOT conflicting
            ORDER BY end_ms,symbol
        """, (run_id, end - 60*MINUTE, end - 1)):
            value = json.loads(row["body"]).get("logReturn")
            if _number(value):
                observations.append((row["end_ms"], row["symbol"], value))
        observations.extend((end, symbol, values["logReturn"])
                            for symbol, values in current.items() if "logReturn" in values)
        if not observations:
            return {}
        pivot = pd.DataFrame(observations, columns=["end", "symbol", "logReturn"]).pivot(
            index="end", columns="symbol", values="logReturn"
        ).sort_index()
        previous = cache.get(run_id)
        if previous is None and end - MINUTE in pivot.index:
            previous_state = topology(pivot.loc[:end - MINUTE].tail(60))
            previous = (end - MINUTE, previous_state[0]) if previous_state else None
        current_result = topology(pivot.tail(60), previous[1] if (
            previous is not None and previous[0] == end - MINUTE
        ) else None) if end in pivot.index else None
        cache[run_id] = (end, current_result[0]) if current_result else None
        return (current_result[1] or {}) if current_result else {}

    def _finish_minute(self, end, detectors, topology_cache):
        runs = {}
        symbols = {}
        for row in self.db.execute(
            "SELECT * FROM minute_inputs WHERE end_ms=? ORDER BY run_id,symbol,kind", (end,)
        ):
            run = runs.setdefault(row["run_id"], {})
            run.setdefault(row["symbol"], {})[row["kind"]] = row
            if row["kind"] == "FEATURE_1M":
                symbols[row["symbol"]] = symbols.get(row["symbol"], 0) + 1
        overlapping = [symbol for symbol, count in symbols.items() if count > 1]
        self.db.executemany(
            "UPDATE minute_inputs SET conflicting=1 WHERE end_ms=? AND symbol=?",
            ((end, symbol) for symbol in overlapping),
        )
        total = candidates = 0
        for run_id, run in runs.items():
            features = {}
            rejected = {}
            received = []
            for symbol, records in run.items():
                minute = records.get("FEATURE_1M")
                if minute is None:
                    continue
                if symbols[symbol] != 1:
                    rejected[symbol] = "OVERLAPPING_RUN"
                elif any(row["conflicting"] for row in records.values()):
                    rejected[symbol] = "CONFLICTING_INPUT"
                received.extend(row["received"] for row in records.values())
                body = json.loads(minute["body"])
                values = {k: body[k] for k in MINUTE_FIELDS if _number(body.get(k))}
                if values.get("mid", 0) <= 0 and symbol not in rejected:
                    rejected[symbol] = "INVALID_MARKET"
                for raw, feature in (("bids", "depth_bid"), ("asks", "depth_ask")):
                    levels = body.get(raw)
                    if (isinstance(levels, list) and len(levels) == 4 and
                        all(_number(v) and v >= 0 for v in levels)):
                        total_depth = sum(levels)
                        if _number(total_depth):
                            values[feature] = total_depth
                liquidity = records.get("LIQUIDITY_W1")
                if liquidity is not None and not liquidity["conflicting"]:
                    live = json.loads(liquidity["body"])
                    values.update({k: live[k] for k in LIQUIDITY_FIELDS if _number(live.get(k))})
                features[symbol] = values
            if not features:
                continue
            cutoff = max(received)
            structural = self._topology(run_id, end, {
                s: values for s, values in features.items() if s not in rejected
            }, topology_cache)
            for symbol, values in features.items():
                values.update(structural.get(symbol, {}))
                if symbol in rejected:
                    result = {"candidate": False, "reason": rejected[symbol]}
                else:
                    result = self._detector(symbol, end, detectors).observe(symbol, end, values)
                snapshot = {"run_id": run_id, "symbol": symbol, "end_ms": end,
                            "cutoff_ms": cutoff, "features": values, "candidate": result}
                self.db.execute("INSERT INTO snapshots VALUES(?,?,?,?,?,?,?,?)",
                                (end, symbol, run_id, cutoff, digest(snapshot), canonical(values),
                                 canonical(result), result.get("score")))
                total += 1
                candidates += result["candidate"]
        return total, candidates

    def advance(self, paths, cutoff, *, byte_limit=RAW_READ_LIMIT, minute_limit=MINUTE_LIMIT):
        """Consume a bounded journal prefix and atomically commit observed snapshots."""
        if byte_limit < 1 or minute_limit < 1:
            raise ValueError("invalid snapshot work budget")
        paths = sorted(map(Path, paths), key=lambda p: p.name.removesuffix(".gz"))
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            start = max(0, cutoff - 7*DAY - 61*MINUTE) // MINUTE * MINUTE
            self.db.execute("INSERT OR IGNORE INTO pipeline_position VALUES(1,?,?)", (start, start-1))
            start, finalized = self.db.execute(
                "SELECT start_ms,finalized_end FROM pipeline_position"
            ).fetchone()
            available, bytes_read, late, input_backlog = self._ingest(
                paths, cutoff, start, finalized, byte_limit
            )
            watermark = available - RECEIVE_LIMIT - FLUSH_GRACE
            ends = [row["end_ms"] for row in self.db.execute("""
                SELECT DISTINCT end_ms FROM minute_inputs
                WHERE end_ms>? AND end_ms<=? ORDER BY end_ms LIMIT ?
            """, (finalized, watermark, minute_limit + 1))]
            count = candidates = 0
            detectors = {}
            topology_cache = {}
            for end in ends[:minute_limit]:
                new, signals = self._finish_minute(end, detectors, topology_cache)
                count += new
                candidates += signals
            snapshot_backlog = len(ends) > minute_limit
            processed = ends[minute_limit - 1] if snapshot_backlog else watermark // MINUTE * MINUTE
            finalized = max(finalized, processed)
            self.db.execute("UPDATE pipeline_position SET finalized_end=? WHERE singleton=1", (finalized,))
            self.db.execute("DELETE FROM minute_inputs WHERE end_ms<?", (finalized - 61*MINUTE,))
        return {"snapshots": count, "candidates": candidates, "finalized_end": finalized,
                "bytes_read": bytes_read, "late_records": late,
                "backlog": input_backlog or snapshot_backlog, "paper_authorized": False}


def advance_snapshots(paths, cutoff, state):
    pipeline = SnapshotPipeline(state)
    try:
        return pipeline.advance(paths, cutoff)
    finally:
        pipeline.close()


def iter_snapshots(state, after_end, cutoff):
    """Read immutable snapshots in causal order without taking the worker's write lock."""
    path = _state_file(state)
    if not path.is_file():
        return
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        for row in db.execute("""
            SELECT id,run_id,symbol,end_ms,cutoff_ms,features,candidate
            FROM snapshots WHERE end_ms>? AND cutoff_ms<=? AND end_ms<=?
            ORDER BY cutoff_ms,end_ms,symbol,run_id
        """, (after_end, cutoff, cutoff - RECEIVE_LIMIT - FLUSH_GRACE)):
            yield {"id": row[0], "run_id": row[1], "symbol": row[2],
                   "end_ms": row[3], "cutoff_ms": row[4],
                   "decision_ready_ms": row[3] + RECEIVE_LIMIT + FLUSH_GRACE,
                   "features": json.loads(row[5]), "candidate": json.loads(row[6])}
    finally:
        db.close()
