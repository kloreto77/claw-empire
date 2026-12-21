from datetime import datetime
import gzip
import json

import pytest

from axiom_research import MINUTE
from axiom_science import canonical
from axiom_snapshots import SnapshotPipeline, advance_snapshots, iter_snapshots


END = int(datetime.fromisoformat("2026-11-25T10:00:00+00:00").timestamp() * 1000)


def observation(end=END, received=None, run="stable", symbol="BTCUSDT", **fields):
    return {"operator_id": "axiom-01", "schema_version": 1, "run_id": run,
            "kind": "FEATURE_1M", "ts_receive_utc": end+1000 if received is None else received,
            "data": {"end": end, "symbol": symbol, "mid": 10, "logReturn": .001,
                     "spread": 1.2, "bids": [1,2,3,4], "asks": [2,3,4,5], **fields}}


def liquidity(end=END, received=None, run="stable", symbol="BTCUSDT", **fields):
    return {"operator_id": "axiom-01", "schema_version": 1, "run_id": run,
            "kind": "LIQUIDITY_W1", "ts_receive_utc": end+2500 if received is None else received,
            "data": {"minute_end": end, "symbol": symbol, "w1Bid": 2, **fields}}


def append(path, *events):
    with path.open("ab") as stream:
        for event in events:
            stream.write((canonical(event) + "\n").encode())


def test_partial_line_and_watermark_preserve_liquidity_join_across_restart(tmp_path):
    source = tmp_path / "market.ndjson"
    state = tmp_path / "state"
    append(source, observation(h1_mass=999), observation(h1_mass=999))
    second = (canonical(liquidity()) + "\n").encode()
    with source.open("ab") as stream:
        stream.write(second[:20])
    assert advance_snapshots([source], END+3000, state)["snapshots"] == 0
    with source.open("ab") as stream:
        stream.write(second[20:])
    assert advance_snapshots([source], END+5000, state)["snapshots"] == 1
    assert list(iter_snapshots(state, 0, END+2499)) == []
    assert list(iter_snapshots(state, 0, END+4999)) == []
    row, = iter_snapshots(state, END-1, END+5000)
    assert row["features"] == {"mid": 10, "logReturn": .001, "spread": 1.2,
                               "depth_bid": 10, "depth_ask": 14, "w1Bid": 2}
    assert row["candidate"] == {"reason": "MISSING_FEATURE", "candidate": False}
    assert row["cutoff_ms"] == END+2500 and row["decision_ready_ms"] == END+5000
    assert advance_snapshots([source], END+6000, state)["bytes_read"] == 0
    assert [r["id"] for r in iter_snapshots(state, 0, END+10000)] == [row["id"]]


def test_causal_watermark_with_bounds_and_future_input(tmp_path):
    source = tmp_path / "market.ndjson"
    state = tmp_path / "state"
    append(source, observation(), liquidity(), observation(END+MINUTE), liquidity(END+MINUTE))
    pipeline = SnapshotPipeline(state)
    try:
        limited = pipeline.advance([source], END+MINUTE+5000, byte_limit=20)
        assert limited["backlog"] is True
        assert limited["snapshots"] == 0
        first = pipeline.advance([source], END+5000)
        assert first["backlog"] is True  # future source is still waiting
        # Without a dated sealed prefix, defer to the next observed source watermark.
        assert first["snapshots"] == 0
        more = pipeline.advance([source], END+MINUTE+5000, minute_limit=1)
        assert more["snapshots"] == 1 and more["backlog"] is True
        assert pipeline.advance([source], END+MINUTE+6000)["snapshots"] == 1
    finally:
        pipeline.close()
    assert [r["end_ms"] for r in iter_snapshots(state, END-1, END+MINUTE+5000)] == [
        END, END+MINUTE
    ]


def test_gzip_transition_and_conflicting_inputs(tmp_path):
    # Legacy daily segment is still open at the first cutoff.
    source = tmp_path / "2026-11-25.ndjson"
    state = tmp_path / "state"
    append(source, observation(), observation(mid=11), liquidity(), observation(run="other"))
    first = advance_snapshots([source], END+5000, state)
    assert first["snapshots"] == 2 and first["candidates"] == 0
    archive = source.with_suffix(".ndjson.gz")
    archive.write_bytes(gzip.compress(source.read_bytes()))
    source.unlink()
    assert advance_snapshots([archive], END+10000, state)["bytes_read"] == 0
    assert {r["candidate"]["reason"] for r in iter_snapshots(state, 0, END+9000)} == {
        "OVERLAPPING_RUN"
    }


def test_candidate_detector_restores_scored_history_and_dedups(tmp_path, monkeypatch):
    state = tmp_path / "state"
    source = tmp_path / "market.ndjson"
    monkeypatch.setattr(SnapshotPipeline, "_topology", lambda *args: {
        "BTCUSDT": {"bottleneck_h0": 12, "bottleneck_h1": 12, "h1_mass": 12,
                    "h1_cycles": 12, "local_change": 12}
    })
    pipeline = SnapshotPipeline(state)
    try:
        from axiom_snapshots import DETECTOR_FIELDS
        with pipeline.db:
            for n in range(1440):
                end = END - (1440-n) * MINUTE
                features = {k: float(n % 20) / 10 for k in DETECTOR_FIELDS}
                pipeline.db.execute("INSERT INTO snapshots VALUES(?,?,?,?,?,?,?,?)",
                                    (end,"BTCUSDT","stable",end+1000,str(n),canonical(features),
                                     canonical({"reason": "BELOW_THRESHOLD", "candidate": False}), 2))
    finally:
        pipeline.close()
    for end, reason in [(END, "STRUCTURAL_CANDIDATE"), (END+MINUTE, "DEDUP")]:
        append(source, observation(end, spread=12, entropyBid=12, entropyAsk=12, flow=12),
               liquidity(end, w1Bid=12, w1Ask=12, massBid=12, massAsk=12))
        result = advance_snapshots([source], end+6000, state)
        assert result["candidates"] == (1 if reason == "STRUCTURAL_CANDIDATE" else 0)
        row, = iter_snapshots(state, end-1, end+6000)
        assert row["candidate"]["reason"] == reason


def test_source_truncation_fails_closed(tmp_path):
    source = tmp_path / "market.ndjson"
    append(source, observation())
    state = tmp_path / "state"
    advance_snapshots([source], END+5000, state)
    source.write_bytes(b"")
    with pytest.raises(ValueError, match="truncated"):
        advance_snapshots([source], END+6000, state)


def test_topology_requires_contiguous_aligned_market_rows(tmp_path):
    source = tmp_path / "market.ndjson"
    state = tmp_path / "state"
    for i in range(61):
        end = END + i * MINUTE
        append(source, *(observation(end, symbol=f"SYMBOL{n}", logReturn=(i*(n+1)%19)/1000)
                         for n in range(12)))
    last = END + 60 * MINUTE
    pipeline = SnapshotPipeline(state)
    try:
        outcome = pipeline.advance([source], last+5000, minute_limit=61)
        assert outcome["snapshots"] == 61*12
        append(source, *(observation(last+2*MINUTE, symbol=f"SYMBOL{n}") for n in range(12)))
        pipeline.advance([source], last+2*MINUTE+5000)
    finally:
        pipeline.close()
    rows = list(iter_snapshots(state, last-MINUTE-1, last+2*MINUTE+5000))
    assert not any("centrality" in r["features"] for r in rows[:12])
    assert all("centrality" in r["features"] for r in rows[12:24])
    assert not any("centrality" in r["features"] for r in rows[24:])
