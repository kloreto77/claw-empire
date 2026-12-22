import { test } from 'node:test';
import assert from 'node:assert/strict';
import { axiomOfficeStatus } from '../src/components/mesa-v3/axiom-office-status.ts';

test('unavailable status is never claimed as active', () => {
  assert.deepEqual(axiomOfficeStatus(null), {label:'Estado indisponível', working:false});
});
test('only real collection and simulated operation count as working', () => {
  assert.deepEqual(axiomOfficeStatus({stage:'COLLECT_ONLY'}), {label:'Coletando dados',working:true});
  assert.deepEqual(axiomOfficeStatus({stage:'PAPER_RUNNING'}), {label:'Operação simulada',working:true});
  assert.deepEqual(axiomOfficeStatus({stage:'RECONNECTING'}), {label:'Reconectando',working:false});
  assert.deepEqual(axiomOfficeStatus({stage:'STOPPED'}), {label:'Parado',working:false});
  assert.deepEqual(axiomOfficeStatus({stage:'BLOCKED'}), {label:'Bloqueado',working:false});
  assert.deepEqual(axiomOfficeStatus({stage:'future'}), {label:'Estado desconhecido',working:false});
});
