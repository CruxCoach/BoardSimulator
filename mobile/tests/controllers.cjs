'use strict';
const assert=require('node:assert/strict');
require('../shared/protocols.js');require('../shared/quantum.js');
const {BoardSession,controllerProfile,WriteGuard,receivingFlags,shinyProfile}=require('../shared/session.js');
const fixtures=require('./generated-fixtures.json');
const catalog=require('../shared/generated/catalog.json');
const profile=catalog.find(p=>p.id==='kilter/original/10');
const frames=fixtures.find(t=>t.id===profile.id && t.api===3);
// Pick complete short messages from the independent Python trace.
const short=frames.writes[frames.writes.length-2],clear=frames.writes[frames.writes.length-1];
let output=[];
const board=new BoardSession(profile,3,h=>output.push(h));
board.feed('controller A',short.slice(0,4));
board.feed('controller B',clear);
assert.deepEqual(output,[[]],'B clear must not consume A partial frame');
board.feed('controller A',short.slice(4));
assert.deepEqual(output[1].sort((a,b)=>a[0]-b[0]),frames.states.at(-2));
board.feed('controller A',short.slice(0,3));
board.feed('controller B',short.slice(0,5));
board.disconnect('controller A');
board.feed('controller B',short.slice(5));
assert.equal(output.length,3,'Disconnecting A must not reset B');
const second=new BoardSession(profile,3,()=>assert.fail('Other board changed'));
assert.equal(second.peers.size,0);

for(const profile of catalog.filter(p=>p.family==='quantum')) {
  const trace=fixtures.find(t=>t.id===profile.id);
  let state=[];
  const first=new BoardSession(profile,3,h=>state=h);
  const independent=new BoardSession(profile,3,()=>assert.fail('Quantum board isolation'));
  const a=trace.writes[0],b=trace.writes[3];
  first.feed('A',a.slice(0,21));
  assert.deepEqual(state,[],'Partial route must not publish');
  first.feed('B',b);
  assert.equal(first.stateValue[2],1);
  first.feed('A',a.slice(21));
  assert.equal(first.stateValue[2],2,'Roster must be shared across controller decoders');
  assert.equal(first.stateValue.length,4+2*37);
  first.feed('A',trace.writes[1]);
  assert.equal(state.length,113,'92+18 continuation must survive another controller route');
  first.disconnect('B');
  first.feed('A',trace.writes[2]);
  assert.equal(first.stateValue[2],2,'Disconnect preserves board roster');
  assert.deepEqual(independent.stateValue,[1,71,0,0]);
}
// Kilter-built LED box: bare name, API 2, write-only RX; the catalog stays untouched.
const built=controllerProfile(profile,'kilter-built','0001',3);
assert.equal(built.name,profile.boardName);assert.equal(built.name,'Kilter Board');
assert.equal(built.api,2);assert.equal(built.minWriteGapMs,100);
assert.deepEqual(receivingFlags(built),['write']);
assert.deepEqual(receivingFlags(profile),['write','write-without-response'],'catalog entry must not change');
assert.equal(controllerProfile(profile,'aurora','b002',2).name,'Kilter Board#b002@2');
const moon=catalog.find(p=>p.family==='moonboard');
assert.equal(controllerProfile(moon,'kilter-built','0001',3).name,moon.name,'only Aurora boards have controller generations');
// Write guard: same rules as the Linux WriteGuard.
let reports=[];const paced=new WriteGuard(['write'],100,false,m=>reports.push(m));
for(const at of [0,100,200,280])assert.ok(paced.accept(20,'request','A',at));
assert.equal(paced.unpaced,0,'80 ms is within the 75 % tolerance');
for(const at of [285,290])paced.accept(20,'request','A',at);
paced.accept(20,'request','A',3000);paced.accept(20,'request','A',3005);
assert.equal(paced.unpaced,3);assert.equal(reports.filter(r=>r.includes('expects 100 ms')).length,2,'one report per burst');
const strict=new WriteGuard(['write'],100,true,()=>{});
assert.ok(strict.accept(20,'request','A',0));assert.ok(!strict.accept(20,'request','A',10));
assert.ok(strict.accept(20,'request','B',10),'centrals are paced independently');
assert.ok(strict.accept(20,'request','A',105),'gap counts from the last accepted chunk');assert.equal(strict.dropped,1);
reports=[];const commands=new WriteGuard(['write'],0,false,m=>reports.push(m));
commands.accept(20,'command','A',0);commands.accept(20,'command','A',1);
assert.equal(reports.length,1,'write without response to a write-only RX is reported once per central');
reports=[];new WriteGuard(['write','write-without-response'],0,false,m=>reports.push(m)).accept(20,'command','A',0);
assert.equal(reports.length,0);
// Shiny Wall: exact name, optional advertised UUID, per-central partial vectors.
const wall=catalog.find(p=>p.id==='shinywall/st1/-');
assert.equal(shinyProfile(wall).name,'ShinyWall_STP_0001');
const custom=shinyProfile(wall,{name:'ShinyWall_STP_ABC123',advertiseUuid:false,ack:true});
assert.equal(custom.name,'ShinyWall_STP_ABC123');assert.equal(custom.advertised,'');
assert.deepEqual(custom.shiny,{length:'lenient',codes:'reject',scheme:'official',ack:true});
assert.equal(shinyProfile(wall,{legacy:true}).shiny.scheme,'legacy');
assert.equal(wall.advertised,'4fafc201-1fb5-459e-8fcc-c5c9c331914b','catalog entry must not change');
assert.throws(()=>shinyProfile(wall,{name:'x'.repeat(30)}),/at most 29/);
assert.equal(shinyProfile(moon,{name:'x'}).name,moon.name,'only the Shiny Wall takes a name');
const shinyReports=[];let lit=[];
const shinyBoard=new BoardSession(custom,3,h=>lit=h,m=>shinyReports.push(m));
const vector=Array.from(Buffer.from('+1'+'0'.repeat(309)+'4.'));
shinyBoard.feed('A',vector.slice(0,100));
assert.deepEqual(shinyBoard.feed('B',[45]),[{notify:[79,75]}],'B clears and is acknowledged');
assert.deepEqual(shinyBoard.feed('A',vector.slice(100)),[{notify:[79,75]}]);
assert.deepEqual(lit.map(h=>h[0]),[0,310],'A finishes its route despite B');
shinyBoard.feed('B',Array.from(Buffer.from('*4005.')));
assert.deepEqual(lit.map(h=>h[0]),[0,5,310],"B's route-editor hold lands on A's route (one wall)");
shinyBoard.feed('A',vector.slice(0,10));shinyBoard.disconnect('A');
assert.ok(shinyReports.some(r=>r.includes("ABORT link ended inside a state vector")));
{const {ShinyWall}=require('../shared/protocols.js');let wall=[];
  // Official codes 1/3/4 = start/foot/top; colours follow the role.
  new ShinyWall(3,h=>wall=h,()=>{}).feed(Array.from(Buffer.from('+134.')));
  assert.deepEqual(wall,[[0,34,221,68],[1,255,210,31],[2,255,59,59]]);
  // Legacy 2/6/8 is the same route and the same colours.
  let legacy=[];new ShinyWall(3,h=>legacy=h,()=>{},{scheme:'legacy'}).feed(Array.from(Buffer.from('+268.')));
  assert.deepEqual(legacy,wall);
  // Under official, 6 and 8 are unknown codes (left off), 2 is a hand.
  const officialReports=[];let misread=[];
  new ShinyWall(3,h=>misread=h,m=>officialReports.push(m)).feed(Array.from(Buffer.from('+268.')));
  assert.deepEqual(misread,[[0,58,140,255]]);
  assert.ok(officialReports.some(r=>r.startsWith('UNKNOWN-CODE 2 unknown code(s) for the official scheme')&&r.endsWith('1=6, 2=8')));
  assert.throws(()=>new ShinyWall(3,()=>{},()=>{},{scheme:'2468'}),/code scheme/);}
console.log('Shiny Wall: exact name, optional UUID, OK acknowledgements and per-central vectors passed');
console.log('Interleaved controllers: independent frame buffers, disconnect isolation, Quantum shared roster/layers and independent boards passed');
console.log('Kilter-built box: bare name, API 2, write-only RX and write-guard pacing passed');
