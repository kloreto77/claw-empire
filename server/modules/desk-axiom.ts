import type { Express } from "express";
import type { DatabaseSync } from "node:sqlite";
import { mkdirSync, readdirSync, statSync, appendFileSync } from "node:fs";
import { join } from "node:path";
import { randomUUID } from "node:crypto";
import WebSocket from "ws";
import {MinuteFeatures} from "./axiom-features.ts";
import {AxiomLedger} from "./axiom-ledger.ts";
import type { PaperSnapshot } from "./axiom-paper.ts";
import {createAxiomAuthority} from "./axiom-authority.ts";
import {createAxiomPaperCycle} from "./axiom-paper-cycle.ts";
import {createAxiomWorker} from "./axiom-worker.ts";

export const AXIOM_ID = "axiom-01";
const REST="https://data-api.binance.vision/api/v3";
const STREAM="wss://data-stream.binance.vision/stream?streams=";
const CAP=2*1024*1024*1024;
const BANDS=[5,10,25,50];
type Level=[string,string];
type Diff={U:number;u:number;E:number;b:Level[];a:Level[]};
type Snapshot={lastUpdateId:number;bids:Level[];asks:Level[]};
type Book={seq:number;bid:Map<number,number>;ask:Map<number,number>;received:number;event:number;flow:number;tradeId:number};
export function makeBook(s:Snapshot):Book{
  if(!Number.isSafeInteger(s.lastUpdateId)||s.lastUpdateId<0)throw Error("snapshot inválido");
  const b:Book={seq:s.lastUpdateId,bid:new Map(),ask:new Map(),received:0,event:0,flow:0,tradeId:-1};
  levels(b.bid,s.bids);levels(b.ask,s.asks);return b;
}
function levels(target:Map<number,number>,rows:Level[]){
  if(!Array.isArray(rows))throw Error("níveis inválidos");
  for(const [p,q] of rows){const price=Number(p),qty=Number(q);if(!Number.isFinite(price)||price<=0||!Number.isFinite(qty)||qty<0)throw Error("nível inválido");if(qty===0)target.delete(price);else target.set(price,qty);}
}
export function applyDepth(b:Book,d:Diff,now:number){
  if(!Number.isSafeInteger(d.U)||!Number.isSafeInteger(d.u)||d.U>d.u||!Number.isFinite(d.E))throw Error("sequência inválida");
  if(d.u<=b.seq)return false;
  if(d.U>b.seq+1)throw Error("MARKET_GAP");
  if(d.E>now+2000||now-d.E>3000)throw Error("relógio ou evento atrasado");
  levels(b.bid,d.b);levels(b.ask,d.a);
  if(b.bid.size>30000||b.ask.size>30000)throw Error("limite de níveis");
  b.seq=d.u;b.event=d.E;b.received=now;return true;
}
export function features(b:Book,now:number){
  if(!b.received||now-b.received>3000||now-b.event>3000)return null;
  let bid=0,ask=Infinity,low=Infinity,high=0;
  for(const p of b.bid.keys()){bid=Math.max(bid,p);low=Math.min(low,p);}
  for(const p of b.ask.keys()){ask=Math.min(ask,p);high=Math.max(high,p);}
  if(!bid||!Number.isFinite(ask)||bid>=ask)return null;
  const mid=(bid+ask)/2;
  if(low>mid*(1-.005)||high<mid*(1+.005))return null;
  const side=(m:Map<number,number>)=>BANDS.map((max,i)=>{let sum=0;const min=BANDS[i-1]??0;for(const [p,q] of m){const d=Math.abs(p/mid-1)*10000;if(d<=max&&(i===0||d>min))sum+=p*q;}return sum;});
  const bids=side(b.bid),asks=side(b.ask);
  const mass=[...bids,...asks].reduce((a,v)=>a+v,0);
  if(!Number.isFinite(mass)||mass<=0)return null;
  const entropy=(a:number[])=>{const sum=a.reduce((x,y)=>x+y,0);return sum?-a.reduce((x,y)=>y>0?x+(y/sum)*Math.log(y/sum):x,0)/Math.log(a.length):null;};
  return {seq:b.seq,event:b.event,received:b.received,bid,ask,mid,spread_bps:(ask-bid)/mid*10000,bids,asks,imbalance:(bids.reduce((a,v)=>a+v,0)-asks.reduce((a,v)=>a+v,0))/mass,entropy_bid:entropy(bids),entropy_ask:entropy(asks),flow:b.flow};
}
type Info={filters?:({filterType:string;[key:string]:unknown})[];symbol:string;status:string;baseAsset:string;quoteAsset:string;isSpotTradingAllowed:boolean};
type Ticker={symbol:string;quoteVolume:string};
export function universe(info:Info[],tickers:Ticker[]){
 const stable=new Set(["USDT","USDC","FDUSD","TUSD","DAI","USDP","USD1","USDS","BUSD","PYUSD","EUR","BRL","GBP","TRY","EURI","AEUR","XUSD","USDE"]);
 const volume=new Map(tickers.map(t=>[t.symbol,Number(t.quoteVolume)]));
 const eligible=info.filter(s=>s.status==="TRADING"&&s.isSpotTradingAllowed===true&&s.quoteAsset==="USDT"&&!stable.has(s.baseAsset)&&!/(UP|DOWN|BULL|BEAR)$/.test(s.baseAsset)&&Number.isFinite(volume.get(s.symbol))&&(volume.get(s.symbol)??0)>0);
 const ranked=eligible.sort((a,b)=>(volume.get(b.symbol)??0)-(volume.get(a.symbol)??0)||a.symbol.localeCompare(b.symbol));
 return [...new Set([...["BTCUSDT","ETHUSDT"].filter(x=>ranked.some(s=>s.symbol===x)),...ranked.map(s=>s.symbol)])].slice(0,20);
}
export function installAxiom(app:Express,db:DatabaseSync,logsDir:string){
  const root=join(logsDir,"axiom-01");mkdirSync(root,{recursive:true});
  db.exec("CREATE TABLE IF NOT EXISTS axiom_events(id TEXT PRIMARY KEY,ts INTEGER NOT NULL,kind TEXT NOT NULL,detail TEXT NOT NULL); CREATE INDEX IF NOT EXISTS axiom_event_ts ON axiom_events(ts); CREATE TABLE IF NOT EXISTS axiom_runtime_preferences(id INTEGER PRIMARY KEY CHECK(id=1), resume_collection INTEGER NOT NULL CHECK(resume_collection IN (0,1)));");
  const saveResume = (enabled:boolean) => db.prepare("INSERT INTO axiom_runtime_preferences(id,resume_collection) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET resume_collection=excluded.resume_collection").run(enabled?1:0);
  const resumeRequested = () => (db.prepare("SELECT resume_collection FROM axiom_runtime_preferences WHERE id=1").get() as {resume_collection:number}|undefined)?.resume_collection === 1;
  const minuteFeatures=new MinuteFeatures(),ledger=new AxiomLedger(db),worker=createAxiomWorker(root,join(root,"science"),()=>{disk=diskUsage();});
  const sciencePath=join(root,"science","science.sqlite");
  const authority=createAxiomAuthority(db,sciencePath);
  const paper=createAxiomPaperCycle(ledger,authority,sciencePath,market,event);
  const paperTimer=setInterval(()=>{if(desired)void paper.watchdog();},1000);paperTimer.unref();
  let monitorOnly=false, entryRequested=false;
  let marketRules: Record<string,PaperSnapshot["rules"]>={};
  const scanTimer=setInterval(()=>{if((desired||stage==="BLOCKED")&&worker.status().available)worker.tick();},5*60*1000);scanTimer.unref();
  let minutes=0,liquidityMinutes=0,lastCycleMinute=-1;
  let desired=false,stage="STOPPED",error="",symbols:string[]=[],lastSample=0,valid=0,samples=0,fx:{symbol:string;bid:number;ask:number;ts:number;id:string}|null=null;
  let ws:WebSocket|null=null,retry:ReturnType<typeof setTimeout>|null=null,sampler:ReturnType<typeof setInterval>|null=null,abort:AbortController|null=null,epoch=0,backoff=10000,runId="";
  function diskUsage(){return readdirSync(root).filter(f=>/\.ndjson(?:\.gz)?$/.test(f)).reduce((n,f)=>n+(statSync(join(root,f),{throwIfNoEntry:false})?.size??0),0);}
  let disk=diskUsage();
  let queue:string[]=[],queueBytes=0; const books=new Map<string,Book>(),buffers=new Map<string,Diff[]>();
  function event(kind:string,detail:string){db.prepare("INSERT INTO axiom_events VALUES(?,?,?,?)").run(randomUUID(),Date.now(),kind,detail.slice(0,2000));}
  function market(symbol:string):PaperSnapshot|null{
    const now=Date.now(),book=books.get(symbol),rules=marketRules[symbol];
    if(stage!=="COLLECT_ONLY"||!book||!rules||!fx||
       now-book.event<0||now-book.event>3000||
       now-book.received<0||now-book.received>3000||
       now-fx.ts<0||now-fx.ts>60000)return null;
    return {
      run_id:runId,
      book:{symbol,seq:book.seq,event_ms:book.event,receive_ms:book.received,
        bids:[...book.bid].map(([price,qty])=>[String(price),String(qty)]),
        asks:[...book.ask].map(([price,qty])=>[String(price),String(qty)])},
      fx:{bid:fx.bid.toFixed(8),ask:fx.ask.toFixed(8),snapshot_id:fx.id,receive_ms:fx.ts},
      rules,
    };
  }
  function operationalInput(ts:number){
    if(stage!=="COLLECT_ONLY")return;
    const entriesAllowed=entryRequested&&!monitorOnly;
    const lots=ledger.openLots();
    if(!entriesAllowed&&!lots.length)return;
    const proof=authority.approval(ts);
    if(!proof)return;
    const state=ledger.status(ts);
    const levels=(list:string[][],descending:boolean)=>list.sort(([a],[b])=>descending?Number(b)-Number(a):Number(a)-Number(b)).slice(0,500);
    const markets=Object.fromEntries(symbols.flatMap(symbol=>{
      const m=market(symbol);
      if(!m)return [];
      m.book.bids=levels(m.book.bids,true);
      m.book.asks=levels(m.book.asks,false);
      return [[symbol,m]];
    }));
    return {protocol:"AXIOM_HOST_CYCLE_V1",ts,proof,markets,lots,entriesAllowed,
      ledger:{remaining:Math.max(0,state.remaining),availableCash:Math.max(0,state.availableCash)}};
  }
  function record(kind:string,data:unknown,ts=Date.now()){
    const line=JSON.stringify({schema_version:1,operator_id:AXIOM_ID,run_id:runId,strategy_version:"1.0.0-draft",ts_receive_utc:ts,kind,data})+"\n";
    const size=Buffer.byteLength(line);if(disk+queueBytes+size>CAP)disk=diskUsage();
    if(disk+queueBytes+size>CAP||queueBytes+size>16*1024*1024)throw Error("limite de armazenamento; preservar histórico e interromper coleta");
    queue.push(line);queueBytes+=size;
  }
  function flush(){
    if(!queue.length)return;
    // UTC-hour segments keep active writes separate from verified archive maintenance.
    appendFileSync(join(root,new Date().toISOString().slice(0,13)+".ndjson"),queue.join(""),"utf8");
    disk+=queueBytes;queue=[];queueBytes=0;
  }
  function clear(){epoch++;abort?.abort();abort=null;if(retry)clearTimeout(retry);retry=null;if(sampler)clearInterval(sampler);sampler=null;if(ws){ws.removeAllListeners();ws.on("error",()=>{});ws.terminate();ws=null;}books.clear();buffers.clear();minuteFeatures.reset();valid=0;fx=null;marketRules={};}
  function stop(reason:string){entryRequested=false;paper.pause();try{saveResume(false);}catch(e){error=`Falha ao persistir parada: ${String(e)}`;}
    if(paper.hasPositions()){
      monitorOnly=true;
      event("PAUSED",reason+" Mantendo o acompanhamento das posições abertas.");
      return;
    }
    monitorOnly=false;
    desired=false;clear();try{flush();}catch(e){error=String(e);}stage="STOPPED";event("STOP",reason);}
  function fault(e:unknown,delay?:number){
    error=e instanceof Error?e.message:String(e);paper.pause();clear();
    try{flush();event("MARKET_GAP",error);}catch{desired=false;}
    if(!desired||/armazenamento|ENOSPC|EDQUOT/.test(error)){desired=false;try{saveResume(false);}catch{/* database may be full */}stage="BLOCKED";return;}
    stage="RECONNECTING";const wait=Math.max(delay??0,backoff)+Math.floor(Math.random()*2000);backoff=Math.min(300000,backoff*2);
    retry=setTimeout(()=>{if(desired)void connect();},wait);retry.unref();
  }
  async function get<T>(path:string,signal:AbortSignal):Promise<T>{
    const resp=await fetch(REST+path,{signal:AbortSignal.any([signal,AbortSignal.timeout(20000)]),redirect:"error"});
    if(!resp.ok){const e=new Error("Binance HTTP "+resp.status);if(resp.status===429||resp.status===418){const delay=Number(resp.headers.get("retry-after"));Object.assign(e,{wait:Number.isFinite(delay)&&delay>0?delay*1000:300000});}throw e;}
    return await resp.json() as T;
  }
  async function connect(){
    clear();const gen=epoch;abort=new AbortController();const signal=abort.signal;stage="CONNECTING";error="";runId=randomUUID();
    try{
      const before=Date.now(),time=await get<{serverTime:number}>("/time",signal),after=Date.now();
      if(!Number.isFinite(time.serverTime)||Math.abs(time.serverTime-(before+after)/2)>2000||after-before>3000)throw Error("relógio fora de tolerância");
      const info=await get<{symbols:Info[]}>("/exchangeInfo",signal),tickers=await get<Ticker[]>("/ticker/24hr",signal);
      if(gen!==epoch||!desired)return;
      const held=ledger.openLots().map(lot=>lot.symbol);
      symbols=[...new Set([...universe(info.symbols,tickers),...held])];
      if(symbols.length<12)throw Error("menos de 12 pares elegíveis");
      const fxSymbol=info.symbols.find(s=>s.symbol==="USDTBRL"&&s.status==="TRADING"&&s.isSpotTradingAllowed===true&&s.baseAsset==="USDT"&&s.quoteAsset==="BRL")?.symbol;
      const exchangeRules=Object.fromEntries(info.symbols.filter(row=>symbols.includes(row.symbol)).flatMap(row=>{
        const lot=row.filters?.find(f=>f.filterType==="LOT_SIZE");
        const market=row.filters?.find(f=>f.filterType==="MARKET_LOT_SIZE");
        const notional=row.filters?.find(f=>f.filterType==="NOTIONAL"||f.filterType==="MIN_NOTIONAL");
        if(!lot||!notional)return [];
        const compatible=typeof market?.stepSize==="string"&&Number(market.stepSize)>0;
        if(compatible&&Number(market.stepSize)!==Number(lot.stepSize))return [];
        const minimum=Number(market?.minQty)>Number(lot.minQty)?market?.minQty:lot.minQty;
        const maximum=Number(market?.maxQty)>0&&Number(market?.maxQty)<Number(lot.maxQty)?market?.maxQty:lot.maxQty;
        const values=[lot.stepSize,minimum,notional.minNotional,maximum];
        if(!values.every(value=>typeof value==="string"&&/^\d+(?:\.\d+)?$/.test(value)&&Number(value)>0))return [];
        return [[row.symbol,{qty_step:lot.stepSize,min_qty:minimum,min_notional:notional.minNotional,max_qty:maximum}]];
      }));
      marketRules=exchangeRules as Record<string,PaperSnapshot["rules"]>;
      record("UNIVERSE",{symbols,exchangeRules,selection:"provisória por volume; filtro de spread/profundidade e histórico ainda pendentes",fxSymbol:fxSymbol??null});
      const channels=symbols.flatMap(s=>[s.toLowerCase()+"@depth@100ms",s.toLowerCase()+"@aggTrade"]);
      if(fxSymbol)channels.push(fxSymbol.toLowerCase()+"@bookTicker");
      for(const s of symbols)buffers.set(s,[]);
      const socket=new WebSocket(STREAM+channels.join("/"),{handshakeTimeout:20000,maxPayload:4*1024*1024});ws=socket;
      let started=Date.now(),lastMessage=Date.now(),syncing=false;
      socket.on("error",e=>{if(gen===epoch)fault(e);});socket.on("close",()=>{if(gen===epoch)fault(Error("stream encerrado"));});
      socket.on("message",raw=>{
        if(gen!==epoch||!desired)return;
        try{
          const msg=JSON.parse(raw.toString()),d=msg.data,now=Date.now();if(!d||typeof d.s!=="string")return;
          lastMessage=now;record("WS",d,now);
          if(fxSymbol&&d.s===fxSymbol&&msg.stream.endsWith("@bookTicker")){
            const bid=Number(d.b),ask=Number(d.a);fx=bid>0&&ask>=bid&&Number.isFinite(ask)&&Number.isSafeInteger(d.u)?{symbol:fxSymbol,bid,ask,ts:now,id:"fx:"+d.u}:null;return;
          }
          if(!buffers.has(d.s))return;
          if(d.e==="depthUpdate"){
            const book=books.get(d.s);if(book)applyDepth(book,d as Diff,now);
            else{const buf=buffers.get(d.s)!;buf.push(d);if(buf.length>10000)throw Error("buffer de livro excedido");}
          }else if(d.e==="aggTrade"){
            const book=books.get(d.s);if(!book)return;
            if(!Number.isSafeInteger(d.a)||!Number.isFinite(Number(d.p)*Number(d.q))||typeof d.m!=="boolean")throw Error("trade inválido");
            if(d.a<=book.tradeId)return;
            if(book.tradeId>=0&&d.a>book.tradeId+1)throw Error("gap de aggTrades");
            book.tradeId=d.a;book.flow+=(d.m?-1:1)*Number(d.p)*Number(d.q);
          }
        }catch(e){fault(e);}
      });
      socket.on("open",()=>{
        if(gen!==epoch||syncing)return;syncing=true;stage="SYNCING";
        void (async()=>{
          try{
            for(const symbol of symbols){
              let applied=false;
              for(let attempt=0;attempt<4&&!applied;attempt++){
                if(gen!==epoch||!desired)return;
                const snap=await get<Snapshot>("/depth?symbol="+symbol+"&limit=1000",signal);
                if(gen!==epoch||!desired)return;
                const buf=buffers.get(symbol)!;
                if(!buf.length||snap.lastUpdateId<buf[0].U-1){await new Promise(r=>setTimeout(r,500));continue;}
                const b=makeBook(snap);record("SNAPSHOT",{symbol,snapshot:snap});
                // Buffered updates can be old while snapshots are downloaded. Replay the sequence
                // with event-time checks, then require fresh updates before emitting features.
                for(const d of buf)applyDepth(b,d,d.E);
                b.received=Date.now();books.set(symbol,b);buf.length=0;applied=true;
              }
              if(!applied)throw Error("snapshot sem ponte de sequência: "+symbol);
            }
            if(gen!==epoch||!desired)return;
            stage="COLLECT_ONLY";backoff=10000;
            if(entryRequested&&!monitorOnly&&authority.approval(Date.now()))paper.resume();
            event("COLLECT_ONLY","Feed sincronizado; entradas dependem de validação científica e vetos matemáticos.");
          }catch(e){if(gen===epoch)fault(e,(e as {wait?:number})?.wait);}
        })();
      });
      sampler=setInterval(()=>{
        if(gen!==epoch||!desired)return;
        try{
          const now=Date.now();
          if(now-lastMessage>30000)throw Error("stream sem mensagens");
          if(now-started>23*3600000+50*60000)throw Error("rotação preventiva do stream");
          let n=0;if(stage==="COLLECT_ONLY"){
            for(const [symbol,b] of books){const f=features(b,now);b.flow=0;if(f){record("FEATURE_1S",{symbol,...f,fx:fx&&now-fx.ts<=60000?fx:null},now);n++;samples++;const result=minuteFeatures.push(symbol,now,f);if(result){record("FEATURE_1M",{symbol,...result.minute},now);minutes++;if(result.liquidity){record("LIQUIDITY_W1",{symbol,minute_end:result.minute.end,...result.liquidity,method:"grouped_band_midpoints"},now);liquidityMinutes++;}}}}
            valid=n;if(n)lastSample=now;
          }
          flush();
          const cycleMinute=Math.floor(now/60_000);
          if(stage==="COLLECT_ONLY"&&now%60_000>=6000&&cycleMinute!==lastCycleMinute&&worker.status().available&&!worker.status().cycling){
            lastCycleMinute=cycleMinute;
            worker.cycle(operationalInput(now));
          }
          if(monitorOnly&&!paper.hasPositions())stop("Monitoramento de saídas concluído.");
        }catch(e){fault(e);}
      },1000);sampler.unref();
    }catch(e){if(gen===epoch)fault(e,(e as {wait?:number})?.wait);}
  }
  const status=()=>{
    const installed=Boolean(db.prepare("SELECT 1 FROM agents WHERE id=?").get(AXIOM_ID));
    const ledgerState=installed?paper.status():null;
    const approved=installed?authority.approval(Date.now()):null;
    const paperEnabled=Boolean(approved&&stage==="COLLECT_ONLY"&&ledgerState?.execution.ready&&!ledgerState.execution.paused&&worker.status().available);
    const state=paperEnabled?"PAPER_RUNNING":monitorOnly&&stage==="COLLECT_ONLY"?"PAUSED":stage;
    return {installed,stage:state,desired,error,symbols,valid,samples,lastSample,minutes,liquidityMinutes,worker:worker.status(),
      ledger:ledgerState,fx:fx&&Date.now()-fx.ts<=60000?fx:null,disk_bytes:disk+queueBytes,disk_limit:CAP,paper_enabled:paperEnabled,
      approved,blockers:approved?(ledgerState?.execution.ready?[]:["Aguardando produtor de sinais operacionais validados"]):
        ["Validação prospectiva, replay com custos e aprovação humana exigidos"],
      events:db.prepare("SELECT id,ts,kind,detail FROM axiom_events ORDER BY ts DESC LIMIT 30").all()};
  };
  app.get("/api/desk/axiom/status",(_req,res)=>res.json(status()));
  app.post("/api/desk/axiom/scan",(_req,res)=>{if(!db.prepare("SELECT 1 FROM agents WHERE id=?").get(AXIOM_ID))return res.status(409).json({error:"Cadastre AXIOM primeiro."});worker.scan();return res.json(status());});
  app.post("/api/desk/axiom/start",(_req,res)=>{
    if(!db.prepare("SELECT 1 FROM agents WHERE id=?").get(AXIOM_ID)){
      const duplicate=db.prepare("SELECT id FROM agents WHERE lower(name)='axiom'").get();if(duplicate)return res.status(409).json({error:"Já existe AXIOM com outro ID; não sobrescrevemos agentes."});
      const count=db.prepare("SELECT COUNT(*) n FROM agents WHERE workflow_pack_key='development'").get() as {n:number};if(count.n>=12)return res.status(409).json({error:"Libere uma estação antes de cadastrar AXIOM."});
      const department=db.prepare("SELECT id FROM departments WHERE id='operations'").get()?"operations":null;
      db.prepare("INSERT INTO agents(id,name,name_ko,name_ja,name_zh,department_id,workflow_pack_key,role,personality) VALUES(?,?,?,?,?,?,?,?,?)").run(AXIOM_ID,"AXIOM","AXIOM","AXIOM","AXIOM",department,"development","junior","AXIOM V1: operador quantitativo em COLLECT_ONLY. Dados reais, execução exclusivamente simulada; IA não autoriza ordens. Método completo exige treinamento, calibração, ledger e aprovação humana.");
      event("REGISTERED","Operador registrado sem modelo ou autorização de ordens.");
    }
    saveResume(true);
    if(!desired){desired=true;event("START","Coleta pública solicitada.");void connect();if(worker.status().available){worker.tick();worker.cycle();}}
    monitorOnly=false;
    entryRequested=true;
    if(authority.approval(Date.now()))paper.resume();
    return res.json(status());
  });
  app.post("/api/desk/axiom/stop",(_req,res)=>{stop("Coleta interrompida pelo operador.");return res.json(status());});
  function control(message:unknown){
    if(!message||typeof message!=="object"||!process.connected)return;
    const request=message as {type?:unknown;id?:unknown;arm?:unknown;evidenceId?:unknown};
    if(typeof request.id!=="string"||request.id.length>80||typeof request.type!=="string")return;
    const reply=(result:unknown)=>process.send?.({type:"mesa-axiom-reply",id:request.id,result});
    try{
      const now=Date.now();
      if(request.type==="mesa-axiom-proof"){
        reply({proofs:authority.evidence(now)});
      }else if(request.type==="mesa-axiom-approve"){
        if(typeof request.evidenceId!=="string"||typeof request.arm!=="string")throw Error("Dossiê inválido.");
        const proof=authority.approve(request.evidenceId,request.arm,now);
        entryRequested=desired&&!monitorOnly;
        if(entryRequested)paper.resume();
        event("PAPER_APPROVED",proof.evidenceId+":"+proof.arm);
        reply({ok:true});
      }else if(request.type==="mesa-axiom-revoke"){
        entryRequested=false;
        paper.pause();
        authority.revoke(now);
        event("PAPER_REVOKED","Aprovação revogada pelo operador local.");
        reply({ok:true});
      }
    }catch(error){reply({error:error instanceof Error?error.message:"Controle AXIOM indisponível."});}
  }
  if(process.connected&&process.env.MESA_LOCAL_MODE==="true")process.on("message",control);
  setImmediate(()=>{
    const resume=resumeRequested();
    if(!desired && db.prepare("SELECT 1 FROM agents WHERE id=?").get(AXIOM_ID) && (resume || paper.hasPositions())){
      monitorOnly=!resume;desired=true;
      event("START",resume?"Retomando coleta solicitada anteriormente; novas entradas permanecem pausadas.":"Retomando acompanhamento de posições simuladas abertas; novas entradas permanecem pausadas.");
      void connect();if(worker.status().available){worker.tick();worker.cycle();}
    }
  });
  const close=()=>{paper.pause();desired=false;clearInterval(paperTimer);clearInterval(scanTimer);process.off("message",control);worker.stop();clear();try{flush();}catch(e){console.error("[AXIOM] flush",e);}};
  process.once("SIGTERM",close);process.once("SIGINT",close);
}
