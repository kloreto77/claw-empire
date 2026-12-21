import { createHash } from "node:crypto";
import { DatabaseSync } from "node:sqlite";
import type { createAxiomAuthority, AxiomProof } from "./axiom-authority.ts";
import { localDay, QTY_SCALE, type AxiomLedger, type AxiomLot } from "./axiom-ledger.ts";
import { createAxiomPaperExecution, fromUnits, toUnits, type PaperIntent, type PaperSnapshot } from "./axiom-paper.ts";

const horizons = [5, 15, 30, 60, 120];
const hash = /^[a-f0-9]{64}$/;
const signalWindow = 15_000;
const latency = 500;
const number = (value: unknown): value is number => typeof value === "number" && Number.isFinite(value);

type Signal = {
  id: string;
  minuteMs: number;
  horizon: number;
  reserveCents: number;
  quantity: number;
  snapshotId: string;
  bookSequence: number;
  fxAsk: number;
  maxCostPerUnit: number;
};

export function signalsFromWorker(path: string, proof: AxiomProof, now: number) {
  let db: DatabaseSync | undefined;
  try {
    db = new DatabaseSync(path, {readOnly: true});
    // This table is reserved for the deterministic internal scorer. No HTTP or
    // supervisor-tool route writes into it. Research outputs use other tables.
    const rows = db.prepare(`SELECT id, symbol, ts, body FROM operational_signals
      WHERE evidence_id=? AND strategy_version=? AND model_hash=? AND ts BETWEEN ? AND ?
      ORDER BY ts,id LIMIT 40`).all(proof.evidenceId, proof.strategyVersion, proof.modelVersion, now - signalWindow, now);
    return rows.flatMap(row => {
      if (typeof row.id !== "string" || !hash.test(row.id) || typeof row.body !== "string" ||
          row.body.length > 20_000 || typeof row.symbol !== "string" || !/^[A-Z0-9]+USDT$/.test(row.symbol) ||
          typeof row.ts !== "number" || !Number.isSafeInteger(row.ts)) return [];
      const ID = createHash("sha256").update(row.body).digest("hex");
      if (ID !== row.id) return [];
      const v = JSON.parse(row.body);
      if (
        v.protocol !== "AXIOM_OPERATIONAL_SIGNAL_V1" || v.symbol !== row.symbol || v.generated_ms !== row.ts ||
        v.strategy_version !== proof.strategyVersion || v.model_hash !== proof.modelVersion || v.evidence_id !== proof.evidenceId ||
        !Number.isSafeInteger(v.minute_ms) || v.minute_ms % 60000 !== 0 || v.minute_ms > row.ts ||
        now - v.minute_ms > signalWindow || v.backlog !== false || v.late_records !== 0 ||
        !horizons.includes(v.horizon) || !Number.isSafeInteger(v.debit_cents) || v.debit_cents <= 0 || v.debit_cents > 200_000 ||
        !Number.isSafeInteger(v.book_sequence) || v.book_sequence < 0 ||
        !/^[a-zA-Z0-9:_-]{1,100}$/.test(v.run_id) || !/^[a-zA-Z0-9:_-]{1,100}$/.test(v.fx_snapshot_id) ||
        !number(v.coverage) || v.coverage < .85 || v.coverage > 1 ||
        !Number.isSafeInteger(v.mature_forecasts) || v.mature_forecasts < 200 ||
        !number(v.width) || v.width < 0 || !number(v.width_p90) || v.width > v.width_p90 ||
        !number(v.net_mean_lcb) || v.net_mean_lcb <= 0 ||
        !number(v.effective_tail) || v.effective_tail < 40 ||
        !number(v.drift_psi) || v.drift_psi < 0 || v.drift_psi >= .25 ||
        !number(v.utility_brl) || v.utility_brl <= 0
      ) return [];
      const quantity = toUnits(v.quantity, 8), fxAsk = toUnits(v.fx_ask, 8), maxCostPerUnit = toUnits(v.max_cost_brl_per_unit, 8);
      if (quantity <= 0 || fxAsk <= 0 || maxCostPerUnit <= 0) return [];
      const signal: Signal = {
        id: row.id, minuteMs: v.minute_ms, horizon: v.horizon, reserveCents: v.debit_cents, quantity,
        snapshotId: v.run_id, bookSequence: v.book_sequence, fxAsk, maxCostPerUnit,
      };
      return [{ signal, symbol: row.symbol }];
    });
  } catch {
    return [];
  } finally {
    db?.close();
  }
}

function exitsFromWorker(path: string, lots: AxiomLot[], now: number) {
  if (!lots.length) return [];
  let db: DatabaseSync | undefined;
  try {
    db = new DatabaseSync(path, {readOnly: true});
    const find = db.prepare(`
      SELECT x.id,x.ts,x.body,s.model_hash,s.evidence_id,s.symbol
      FROM operational_exits x JOIN operational_signals s ON s.id=substr(x.lot_id,7)
      WHERE x.lot_id=? AND x.ts BETWEEN ? AND ? ORDER BY x.ts DESC LIMIT 1
    `);
    return lots.flatMap(lot => {
      const row = find.get(lot.id, now - signalWindow, now);
      if (lot.due_ms <= now || !row || typeof row.id !== "string" || !hash.test(row.id) ||
          typeof row.body !== "string" || row.body.length > 3000 ||
          createHash("sha256").update(row.body).digest("hex") !== row.id) return [];
      const v = JSON.parse(row.body);
      if (v.protocol !== "AXIOM_OPERATIONAL_EXIT_V1" || v.lot_id !== lot.id || v.symbol !== lot.symbol ||
          v.symbol !== row.symbol || v.model_hash !== row.model_hash || v.evidence_id !== row.evidence_id ||
          v.generated_ms !== row.ts || !Number.isSafeInteger(v.minute_ms) || v.minute_ms % 60000 !== 0 ||
          v.minute_ms > v.generated_ms || now - v.minute_ms > signalWindow ||
          !["HYPOTHESIS_INVALIDATED", "RISK_INCREASED", "NO_NET_HOLD_ADVANTAGE"].includes(v.reason) ||
          (v.reason === "NO_NET_HOLD_ADVANTAGE" && (!number(v.net_hold_advantage) || v.net_hold_advantage > 0))) return [];
      return [{lot, reason: v.reason as string}];
    });
  } catch {
    return [];
  } finally {
    db?.close();
  }
}

function sellDeadline(from: number, horizon: number) {
  const day = localDay(from);
  const horizonEnd = from + horizon * 60_000;
  if (localDay(horizonEnd + 1_000) === day) return horizonEnd;
  let low = from, high = horizonEnd + 1000;
  while (high - low > 1) {
    const mid = low + Math.floor((high - low) / 2);
    if (localDay(mid) === day) low = mid;
    else high = mid;
  }
  return high - 1000;
}

type Exit = { lot: AxiomLot; decision: number; };
type Entry = { intent: PaperIntent; proof: AxiomProof; signal: Signal };
export function createAxiomPaperCycle(
  ledger: AxiomLedger,
  authority: ReturnType<typeof createAxiomAuthority>,
  sciencePath: string,
  market: (symbol: string) => PaperSnapshot | null,
  event: (kind: string, detail: string) => void,
  matcher?: Parameters<typeof createAxiomPaperExecution>[2],
  clock = Date.now,
) {
  let active: Entry | null = null;
  let pending: Entry | null = null;
  let exit: Exit | null = null;
  let running = false;
  let paused = true;
  let lastWarning = 0;
  const paper = createAxiomPaperExecution(ledger, {
    approved(strategy, model, now) {
      const proof = authority.approval(now);
      return !!active && proof?.evidenceId === active.proof.evidenceId &&
        proof.modelVersion === model && proof.strategyVersion === strategy;
    },
    checkEntry(intent, snapshot, state) {
      if (!active || paused || intent.id !== active.intent.id || intent.dueMs! <= clock() ||
          clock() - active.signal.minuteMs > signalWindow) return false;
      const original = active.signal;
      const current = market(intent.symbol);
      return current !== null && current.run_id === snapshot.run_id &&
        snapshot.run_id === original.snapshotId && snapshot.book.seq > original.bookSequence &&
        toUnits(snapshot.fx.ask, 8) <= original.fxAsk && toUnits(current.fx.ask, 8) <= original.fxAsk &&
        (intent.reserveCents % 5000 === 0 || intent.reserveCents === Math.min(state.remaining, state.availableCash));
    },
    checkFill(intent, cents, qty) {
      if (!active || active.intent.id !== intent.id || !Number.isSafeInteger(cents)) return false;
      // Price uses eight decimal places, quantity eight, and cents two.
      return BigInt(cents) * 100_000_000_000_000n <= BigInt(active.signal.maxCostPerUnit) * BigInt(qty);
    },
  }, matcher, clock);

  function pause() {
    paused = true;
    pending = null;
    paper.pause();
  }
  function resume() {
    paused = false;
    paper.resume();
  }
  function status(ts = clock()) {
    const lots = ledger.openLots();
    const state = paper.status(ts);
    const proof = authority.approval(ts);
    const ready = proof ? signalsFromWorker(sciencePath, proof, ts).length > 0 : false;
    return { ...state, execution: {...state.execution, ready}, openLots: lots.length, overdue: lots.filter(lot => lot.due_ms <= ts).length };
  }
  async function watchdog() {
    if (running) return;
    running = true;
    let symbol = "";
    try {
      const now = clock();
      const lots = ledger.openLots();
      for (const {lot, reason} of exitsFromWorker(sciencePath, lots, now)) {
        if (ledger.expediteLot(lot.id, now)) {
          lot.due_ms = now;
          event("EXIT_TRIGGER", lot.symbol + ": " + reason);
        }
      }
      const due = lots.find(lot => lot.due_ms <= now);
      if (due) {
        symbol = due.symbol;
        if (exit?.lot.id !== due.id || now - exit.decision >= 5000) exit = { lot: due, decision: now };
        const snapshot = market(due.symbol);
        if (!snapshot || now < exit.decision + latency || snapshot.book.receive_ms < exit.decision + latency) {
          if (!snapshot && now - lastWarning >= 60_000) {
            lastWarning = now;
            event("EXIT_BLOCKED", due.symbol + ": aguardando livro e FX válidos");
          }
          return;
        }
        const qty = Math.min(due.qty, toUnits(snapshot.rules.max_qty, 8));
        const id = "exit:" + createHash("sha256").update(due.id + ":" + exit.decision).digest("hex");
        const intent: PaperIntent = {
          id, symbol: due.symbol, side: "sell", quantity: fromUnits(qty, QTY_SCALE),
          decision_ms: exit.decision, expiry_ms: exit.decision + 5000, reserveCents: 0, lotId: due.id,
          strategyVersion: "watchdog", modelVersion: "watchdog", paperOnly: true,
        };
        exit = null;
        const receipt = await paper.execute(intent, snapshot);
        event(receipt.fill ? "PAPER_EXIT" : "EXIT_BLOCKED", due.symbol + ": " + receipt.reason);
        return;
      }
      exit = null;
      if (paused) return;
      const proof = authority.approval(now);
      if (!proof) return;
      if (!pending || now >= pending.intent.expiry_ms || pending.proof.evidenceId !== proof.evidenceId) {
        pending = null;
        const next = signalsFromWorker(sciencePath, proof, now).find(({signal, symbol}) => {
          const snapshot = market(symbol);
          return snapshot?.run_id === signal.snapshotId && snapshot.book.seq >= signal.bookSequence &&
            toUnits(snapshot.fx.ask, 8) <= signal.fxAsk &&
            !ledger.hasIoc("entry:" + signal.id);
        });
        if (!next) return;
        const {signal, symbol} = next;
        const dueMs = sellDeadline(signal.minuteMs, signal.horizon);
        if (dueMs <= now + 3000) return;
        pending = {
          signal, proof,
          intent: { id: "entry:" + signal.id, symbol, side: "buy", quantity: fromUnits(signal.quantity, QTY_SCALE),
            decision_ms: now, expiry_ms: Math.min(now + 5000, dueMs, signal.minuteMs + signalWindow), dueMs, reserveCents: signal.reserveCents,
            strategyVersion: proof.strategyVersion, modelVersion: proof.modelVersion, paperOnly: true },
        };
        return;
      }
      symbol = pending.intent.symbol;
      const snapshot = market(symbol);
      if (!snapshot || now < pending.intent.decision_ms + latency ||
          snapshot.book.receive_ms < pending.intent.decision_ms + latency) return;
      active = pending;
      pending = null;
      const receipt = await paper.execute(active.intent, snapshot);
      event(receipt.fill ? "PAPER_ENTRY" : "PAPER_CANCEL", symbol + ": " + receipt.reason);
    } catch (error) {
      if (clock() - lastWarning >= 60_000) {
        lastWarning = clock();
        event("PAPER_VETO", (symbol ? symbol + ": " : "") + (error instanceof Error ? error.message : "Falha do ciclo paper"));
      }
    } finally {
      active = null;
      running = false;
    }
  }
  return {pause, resume, status, watchdog, hasPositions: () => ledger.openLots().length > 0};
}
