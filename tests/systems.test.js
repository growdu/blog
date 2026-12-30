'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const base = path.resolve(__dirname,'../themes/matery/source/labs');
const run = require('../themes/matery/source/labs/shared/systems');
const redis = require('../themes/matery/source/labs/redis/simulation');

test('rehash moves each key exactly once and preserves lookups',()=>{
  for (let count=1; count<=4; count++) for (const n of [0,1,2]) {
    const {frames,quiz} = run(redis.rehash,n,count);
    for (const {rows} of frames) {
      const keys = (rows[0][1]+rows[1][1]).replace(/[ ·]/g,'');
      assert.equal([...keys].sort().join(''),'ABCD');
    }
    assert.equal(quiz[2],['新表',count===4?'新表':'旧表','都没有'][n]);
  }
});

test('PSYNC starts after processed bytes and respects both inclusive bounds',()=>{
  for (let offset=97; offset<=111; offset++) for (const n of [0,1,2,3]) {
    const {frames,quiz} = run(redis.psync,n,offset);
    const accepted = n<2 && offset>=99 && offset<=(n===1?104:109);
    assert.equal(quiz[2],accepted?'CONTINUE':'FULLRESYNC');
    assert.equal(Object.fromEntries(frames.at(-1).rows)['回复'],quiz[2]);
  }
});

// Discover every lab that loads the shared player, including collections without
// a hard-coded baseline here. Standalone players have their own simulation API.
for (const id of fs.readdirSync(base)) {
  const page=path.join(base,id,'index.html');
  if (!fs.existsSync(page) || !fs.readFileSync(page,'utf8').includes('shared/systems.js')) continue;
  const scenes=require(path.join(base,id,'simulation.js'));
  assert.ok(Object.keys(scenes).length,id);
  for (const [key,scene] of Object.entries(scenes)) test(`${id}/${key} · 全分支与参数范围`,()=>{
    const {min=0,max=0,step=1,initial=0}=scene.control || {};
    assert.ok(step>0 && min<=initial && initial<=max);
    assert.ok(scene.options.length>=2 && scene.answers.length>=2);
    for (const field of ['series','name','question','predict','hint','boundary']) assert.ok(scene[field]?.trim(),field);
    scene.options.forEach((_,n)=>{
      assert.ok(scene.answers.includes(run(scene,n).quiz[2]));
      for (let v=min;v<=max;v+=step) {
        const result = run(scene,n,v);
        assert.deepEqual(result,run(scene,n,v));
        assert.ok(scene.answers.includes(result.quiz[2]));
        assert.ok(result.frames.length>=2);
        for (const f of result.frames) {
          assert.ok(scene.code[f.line] && f.reason && f.action && f.rows.length);
          assert.ok(f.rows.every(([k,value])=>k && value && !/undefined|NaN/.test(value)));
        }
      }
    });
  });
}
function verify(scenes, outcomes) {
  assert.deepEqual(Object.keys(scenes).sort(),Object.keys(outcomes).sort());
  for (const [key,expected] of Object.entries(outcomes)) {
    const scene=scenes[key];
    assert.deepEqual(scene.options.map((_,n)=>run(scene,n).quiz[2]),expected,key);
  }
}
verify(redis,{
  config:['6380','6381','配置报错'], sds:['需求翻倍','需求翻倍'],
  rehash:['新表','旧表','都没有'], encoding:['listpack','hashtable'],
  command:['写入成功','参数检查','权限检查','整数解析'], events:['按时','延迟','按时'],
  persistence:['10','11','10','11'], psync:['CONTINUE','CONTINUE','FULLRESYNC','FULLRESYNC'],
  cluster:['本地处理','ASK','MOVED'], sentinel:['客观下线但票不足','仅主观下线'],
  slowlog:['不记录','记录','不记录']
});
test('Redis 阈值：刚好放下、预分配、编码、慢日志与多数派',()=>{
  assert.equal(run(redis.sds,0,4).quiz[2],'原地追加');
  assert.equal(run(redis.sds,1,8).quiz[2],'需求加 1 MiB');
  assert.equal(run(redis.encoding,0,65).quiz[2],'hashtable');
  assert.equal(run(redis.slowlog,1,1500).quiz[2],'记录');
  assert.equal(run(redis.slowlog,1,1600).quiz[2],'不记录');
  assert.equal(run(redis.sentinel,0,3).quiz[2],'可以切换');
  assert.equal(run(redis.sentinel,1,3).quiz[2],'仅主观下线');
});

const pg = require('../themes/matery/source/labs/postgresql/simulation');
verify(pg,{
  clock:['C','B','没有可用缓冲区'], hot:['不需要','需要'], mvcc:['120','100','100'],
  locks:['读到一行','等待','立即报错','跳过此行'], btree:['左页','右页','未命中'],
  wal:['100','100','120','120'], join:[4,4,4], cost:['顺序扫描','索引扫描'],
  sync:['本地刷盘','备库写入','备库刷盘','备库回放'],
  slots:['拒绝','接受','接受'], bgwriter:['写了一部分','写了一部分'], visibility:[1,4],
  path:['app','public','public'], drop:['全保留','全部删除'], context:['已释放','还在'],
  stats:[1,2,2], pruning:[0,2], samples:['A','B'], isolation:['形成环','没有等待']
});
test('PG：索引入口、时钟扫描和扫描成本的翻转点',()=>{
  assert.equal(run(pg.clock,0,1).quiz[2],'A');
  assert.equal(run(pg.clock,1,0).quiz[2],'A');
  assert.equal(run(pg.hot,0,95).quiz[2],'需要');
  assert.equal(run(pg.hot,0,96).quiz[2],'不需要');
  assert.equal(run(pg.cost,0,24).quiz[2],'索引扫描');
  assert.equal(run(pg.cost,0,25).quiz[2],'顺序扫描');
});
test('三种内连接保留全部重复键行对，包括空结果',()=>{
  for (let copies=0; copies<=4; copies++) {
    for (let n=0; n<3; n++) assert.equal(run(pg.join,n,copies).quiz[2],copies*2);
  }
});
test('物理重做不决定事务可见性，备库持久化不等于回放',()=>{
  for (let n=0;n<4;n++) {
    const recovery = run(pg.wal,n).frames;
    assert.equal(Object.fromEntries(recovery.at(-1).rows)['磁盘页 LSN'],'20');
    assert.equal(Object.fromEntries(recovery.at(-1).rows)['查询'],n<2?'100':'120');
    const progress = run(pg.sync,n).frames.map(f=>Object.fromEntries(f.rows));
    assert.equal(progress.findIndex(s=>s['客户端']==='已返回'),n);
    assert.equal(progress.findIndex(s=>s['备库新查询']==='可见'),3);
  }
});
