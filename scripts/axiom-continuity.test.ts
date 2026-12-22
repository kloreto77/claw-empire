import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import express from 'express';
import supertest from 'supertest';
import { installAxiom } from '../server/modules/desk-axiom.ts';

const nextTurn = () => new Promise(resolve => setTimeout(resolve, 30));
test('retoma coleta solicitada, respeita parada e não habilita operações simuladas', async () => {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async () => { throw new Error('rede bloqueada para o teste'); };
  const dir = mkdtempSync(join(tmpdir(), 'axiom-continuity-'));
  const db = new DatabaseSync(':memory:');
  db.exec("CREATE TABLE agents(id TEXT PRIMARY KEY,name TEXT,role TEXT); INSERT INTO agents VALUES('axiom-01','AXIOM','junior');");
  const first = express(); first.use(express.json()); installAxiom(first, db, dir);
  const firstHttp = supertest(first);
  try {
    await nextTurn();
    assert.equal((await firstHttp.get('/api/desk/axiom/status')).body.desired, false);
    await firstHttp.post('/api/desk/axiom/start').send({}).expect(200);
    const second = express(); second.use(express.json()); installAxiom(second, db, dir);
    const secondHttp = supertest(second); await nextTurn();
    const resumed = (await secondHttp.get('/api/desk/axiom/status').expect(200)).body;
    assert.equal(resumed.desired, true);
    assert.equal(resumed.paper_enabled, false);
    await secondHttp.post('/api/desk/axiom/stop').send({}).expect(200);
    const third = express(); third.use(express.json()); installAxiom(third, db, dir);
    await nextTurn();
    const stopped = (await supertest(third).get('/api/desk/axiom/status').expect(200)).body;
    assert.equal(stopped.desired, false);
    assert.equal(stopped.paper_enabled, false);
    await firstHttp.post('/api/desk/axiom/stop').send({}).expect(200);
  } finally { globalThis.fetch = originalFetch; db.close(); rmSync(dir, { recursive: true, force: true }); }
});
