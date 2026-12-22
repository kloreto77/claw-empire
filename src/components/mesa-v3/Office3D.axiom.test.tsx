import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import Office3D from './Office3D';
import type { ComponentProps } from 'react';

const request = vi.hoisted(() => vi.fn());
vi.mock('../../api/core', () => ({ request }));
afterEach(() => { cleanup(); vi.resetAllMocks(); });

function props(): ComponentProps<typeof Office3D> {
  const noop = () => {};
  return {
    agents: [{id:'axiom-01', name:'AXIOM', created_at:1, role:'junior', status:'idle'}] as ComponentProps<typeof Office3D>['agents'],
    tasks: [], meetings: [], deliveries: [], calls: [], market: null,
    connected: true, inlineCreate: true,
    onTeam:noop, onRanking:noop, onConnections:noop, onSelect:noop,
    onMeeting:noop, onDeliveryDone:noop, onCallDone:noop, onMarket:noop,
    onCreateAgent: vi.fn(),
  };
}

describe('AXIOM no escritório 3D', () => {
  it('envia o estado real ao avatar e encaminha seleção do agente original', async () => {
    request.mockResolvedValue({stage:'COLLECT_ONLY'});
    const p = props(), select = vi.fn(); p.onSelect = select;
    render(<Office3D {...p}/>);
    const frame = screen.getByTitle('Escritório 3D · Imersão Nitidez') as HTMLIFrameElement;
    const send = vi.spyOn(frame.contentWindow!, 'postMessage');
    await waitFor(() => expect(send).toHaveBeenCalledWith(expect.objectContaining({agents: [expect.objectContaining({name:'AXIOM',operational:'Coletando dados',working:true})]}), window.location.origin));
    window.dispatchEvent(new MessageEvent('message', {origin: window.location.origin, source:frame.contentWindow, data:{type:'mesa:configure',id:1}}));
    expect(select).toHaveBeenCalledWith(p.agents[0]);
  });
  it('ocupa um avatar padrão vazio, sem alterar os outros sete nem apagar o registro', async () => {
    request.mockResolvedValue({stage:'COLLECT_ONLY'});
    const p = props();
    const axiom = p.agents[0];
    const defaults = Array.from({length:8}, (_,i) => ({id:`seed-${i}`,name:`Agente ${String(i+1).padStart(2,'0')}`,created_at:i+1,role:'junior',status:'idle',cli_provider:null,personality:null,current_task_id:null,stats_tasks_done:0,stats_xp:0,sprite_number:i+1})) as unknown as typeof p.agents;
    p.agents = [...defaults,{...axiom,created_at:20}];
    const select = vi.fn(); p.onSelect = select;
    render(<Office3D {...p}/>);
    const frame = screen.getByTitle('Escritório 3D · Imersão Nitidez') as HTMLIFrameElement;
    const send = vi.spyOn(frame.contentWindow!, 'postMessage');
    frame.dispatchEvent(new Event('load'));
    await waitFor(() => expect(send).toHaveBeenCalledWith(expect.objectContaining({agents:expect.arrayContaining([expect.objectContaining({id:8,name:'AXIOM'})])}),window.location.origin));
    const snapshot = send.mock.calls.at(-1)?.[0] as {agents:{name:string}[]};
    expect(snapshot.agents).toHaveLength(8);
    expect(snapshot.agents.slice(0,7).map(a=>a.name)).toEqual(defaults.slice(0,7).map(a=>a.name));
    expect(p.agents).toHaveLength(9);
    window.dispatchEvent(new MessageEvent('message', {origin:window.location.origin,source:frame.contentWindow,data:{type:'mesa:configure',id:8}}));
    expect(select).toHaveBeenCalledWith(expect.objectContaining({id:'axiom-01'}));
  });
  it('não exibe trabalho se o estado real falha', async () => {
    request.mockRejectedValue(new Error('offline'));
    render(<Office3D {...props()}/>);
    const frame = screen.getByTitle('Escritório 3D · Imersão Nitidez') as HTMLIFrameElement;
    const send = vi.spyOn(frame.contentWindow!, 'postMessage');
    frame.dispatchEvent(new Event('load'));
    await waitFor(() => expect(send).toHaveBeenCalledWith(expect.objectContaining({agents: [expect.objectContaining({operational:'Estado indisponível',working:false})]}), window.location.origin));
  });
});
