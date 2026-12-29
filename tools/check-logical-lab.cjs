// Run with node tools/check-logical-lab.cjs. No browser or database required.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const dir = path.join(__dirname, '../themes/matery/source/labs/logical-replication');
const context = vm.createContext({TextEncoder, TextDecoder});
for (const file of ['source','protocol','kernel','workshop','wire','practice','simulation']) {
  vm.runInContext(fs.readFileSync(path.join(dir,file+'.js'),'utf8'),context,{filename:file+'.js'});
}
const {simulate,lessons,pgSource}=vm.runInContext('({simulate,lessons,pgSource})',context);
let branches=0,steps=0;
function run(mode,option,value){
  const frames=simulate(mode,option,undefined,768,value);
  assert.ok(frames.length);
  for(const f of frames){
    assert.ok(pgSource.snippets[f.line]?.lines[5],mode+' / '+f.stage+' / '+f.line);
  }
  return frames;
}
for(const [mode,lesson] of Object.entries(lessons)){
  lesson[2].forEach((_,n)=>{
    steps+=run(mode,n).length;
    branches++;
  });
}
for(let limit=96;limit<=352;limit+=16){
  for(const n of [0,1]){
    const frames=run('memory',n,limit);
    for(const [i,f] of frames.entries()){
      if(f.meter.used>=limit) assert.ok(frames[i+1].meter.used<limit);
    }
    assert.equal(frames.at(-1).meter.used,0);
    assert.equal(frames.at(-1).lanes[3][1],n?'B1 → B2':'B1 → B2 → A1 → A2 → A3');
  }
}
for(let position=256;position<=768;position++){
  const frames=run('flush',1,position);
  const n=position<384?0:position<576?1:position<768?2:3;
  assert.equal(frames[2].lanes[3][1],['0/800','0/900','0/A00','0/B00'][n]);
  assert.equal(frames[3].lanes[0][1],['无','A','A · B','A · B · C'][n]);
  assert.equal(frames[4].lanes[0][1],'A · B · C');
}
for(const n of [0,1,2]){
  const frames=run('prepared',n);
  assert.equal(frames[1].lanes[3][1],'7 · 8');
  assert.equal(frames.at(-1).lanes[3][1],n===1?'7 · 8 · 9':'7 · 8');
}
console.log(Object.keys(lessons).length+' scenarios, '+branches+' branches, '+steps+' default steps. Workshop boundaries passed.');
const {parsePayload,capturedWire}=vm.runInContext('({parsePayload,capturedWire})',context);
assert.equal(capturedWire.map(x=>parsePayload(x).type).join(''),'BRIUDRTCBRICBUC');
assert.throws(()=>parsePayload(capturedWire[2].slice(0,-2)));
assert.equal(parsePayload(capturedWire[2]).fields.at(-1).value,'海');
assert.equal(parsePayload(capturedWire[13]).fields.at(-1).value,'u');
assert.equal(parsePayload('490000002a000040004e0001740000000131',true).fields[1].value,'42');
for(const [mode,branch,expected] of [['plugin',2,'无'],['oid',1,'无'],['consumer',1,'0'],['probe',1,'ERROR']]){
  assert.equal(run(mode,branch).at(-1).lanes.at(-1)[1],expected);
}
const consume=require('./logical-replication/consume.cjs');
(async()=>{
  const results=[];
  await consume(capturedWire,tx=>results.push(tx.changes.map(c=>c.type).join('')));
  assert.deepEqual(results,['IUDT','I','U']);
  await assert.rejects(consume(capturedWire.slice(0,3),assert.fail),/COMMIT/);
  await assert.rejects(consume([capturedWire[0],capturedWire[2]],assert.fail),/Relation/);
})().catch(err=>{console.error(err);process.exitCode=1});
