'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const run = require('../themes/matery/source/labs/shared/systems');
const gpu = require('../themes/matery/source/labs/gpu-systems/simulation');
const torch = require('../themes/matery/source/labs/pytorch/simulation');
const vllm = require('../themes/matery/source/labs/vllm/simulation');
const pg = require('../themes/matery/source/labs/pgvector/simulation');
const answer = (...args) => run(...args).quiz[2];
const last = (...args) => Object.fromEntries(run(...args).frames.at(-1).rows);

for (const [id,scenes] of Object.entries({gpu,torch,vllm,pg})) {
  test(`${id}：所有分支可单步，滑块覆盖每个答案`,()=>{
    for (const scene of Object.values(scenes)) {
      assert.ok(scene.options.length>=2);
      const {min,max,step=1,initial}=scene.control;
      assert.ok(min<max && min<=initial && initial<=max && (initial-min)%step===0);
      const answers=new Set();
      for (const n of scene.options.keys()) {
        assert.deepEqual(run(scene,n),run(scene,n,initial));
        for (let v=min;v<=max;v+=step) {
          const {frames,quiz}=run(scene,n,v);
          answers.add(quiz[2]);
          assert.ok(frames.length>=2);
          for (const {line,action,reason,rows} of frames) {
            assert.ok(scene.code[line] && action && reason && rows.length,scene.name);
            assert.ok(rows.every(([k,val])=>k && val && !/undefined|NaN|Infinity/.test(val)),scene.name);
          }
        }
      }
      assert.deepEqual(answers,new Set(scene.answers),scene.name);
    }
  });
}

test('CUDA：末块保护覆盖不足整块的所有长度，warp 按组统计分歧',()=>{
  for (let size=1;size<=24;size++) for (const n of [0,1,2]) {
    const width=n?8:4, state=last(gpu.index,n,size);
    const valid=(size-1)%width+1;
    assert.equal(+state['有效写入'],valid);
    assert.equal(+state['跳过线程'],n===2?0:width-valid);
    assert.equal(+state['越界线程'],n===2?width-valid:0);
  }
  assert.equal(answer(gpu.warp,0,32),'0');
  assert.equal(answer(gpu.warp,1,32),'2');
  assert.equal(answer(gpu.warp,1,63),'1');
  assert.equal(answer(gpu.warp,1,64),'0');
});

test('GPU：跨扇区、分块复用和相同输出值',()=>{
  assert.deepEqual([0,1,7,8].map(v=>answer(gpu.sectors,0,v)),['4','5','5','4']);
  assert.equal(answer(gpu.sectors,1,2),'9');
  assert.equal(answer(gpu.sectors,2,0),'32');
  for (const t of [1,2,3]) {
    const direct=last(gpu.tile,0,t), shared=last(gpu.tile,1,t);
    assert.equal(direct['C[0,0]'],'91');
    assert.equal(shared['C[0,0]'],'91');
    assert.equal(+direct['全局读元素'],t*shared['全局读元素']);
  }
});

test('GPU：四卡常驻占用、分页尾部不可共享、每卡发送量',()=>{
  assert.deepEqual([0,1,2,3].map(n=>last(gpu.zero,n,4)['单卡合计 GB']),['64','28','22','16']);
  assert.equal(answer(gpu.zero,3,6),'刚好用尽');
  assert.equal(answer(gpu.pages,0,16),'刚好无空页');
  assert.equal(answer(gpu.pages,1,15),'页数不足');
  assert.equal(last(gpu.pages,1,15)['B 页数'],'0');
  assert.equal(last(gpu.pages,1,12)['已分配页内空位'],'3');
  assert.equal(last(gpu.ring,1,4)['每卡发送 MiB'],'192.00');
  assert.equal(last(gpu.ring,1,8)['每卡发送 MiB'],'224.00');
});

test('PyTorch：收缩维不广播；广播只清除单例维的步长',()=>{
  assert.equal(answer(torch.linear,0,2),'形状不匹配');
  assert.equal(answer(torch.linear,0,3),'[4, 5]');
  assert.equal(answer(torch.linear,1,3),'[3, 6]');
  assert.equal(last(torch.broadcast,0,3)['B 步长'],'0,1');
  assert.equal(last(torch.broadcast,1,2)['B 步长'],'1,0');
  assert.equal(answer(torch.broadcast,1,3),'无法广播');
  assert.equal(answer(torch.broadcast,1,1),'0');
});

test('autograd：前向相同，detach、梯度累加和保存值版本分开判断',()=>{
  for (let x=-5;x<=5;x++) {
    const states=[0,1,2].map(n=>last(torch.backward,n,x));
    assert.ok(states.every(s=>+s['前向值']===x*x+3*x && s['尚欠梯度数']==='0'));
    assert.deepEqual(states.map(s=>+s['x.grad']),[2*x+3,2*x,2*x+8]);
  }
  assert.equal(answer(torch.version,0,0),'正常');
  assert.equal(answer(torch.version,0,1),'报错');
  assert.equal(last(torch.version,1,2)['x 版本'],'0');
  assert.equal(last(torch.version,2,2)['反向'],'梯度 3');
});

test('PyTorch：可复用空间依赖合并与事件，桶发起按序，融合减少读写',()=>{
  for (const [n,limit] of [12,8,4].entries()) {
    assert.equal(answer(torch.allocator,n,limit),'命中缓存');
    assert.equal(answer(torch.allocator,n,limit+1),'没有合适的块');
  }
  for (const n of [0,1]) for (let v=1;v<=8;v++) {
    const state=last(torch.buckets,n,v);
    assert.equal(+state['桶 1 等待 ms'],Math.max(0,(n?6:3)-v));
    assert.equal(state['已发起'],'0 → 1');
  }
  assert.deepEqual([0,1,2].map(n=>last(torch.fusion,n,256)['累计写入 B']),['3072','2048','1024']);
});

test('vLLM：采样累计区间左闭右开，截断重新归一化',()=>{
  assert.deepEqual([49,50,79,80].map(v=>answer(vllm.sample,0,v)),['A','B','B','C']);
  assert.equal(answer(vllm.sample,1,62),'A');
  assert.equal(answer(vllm.sample,1,63),'B');
  assert.equal(answer(vllm.sample,2,99),'A');
});

test('vLLM：不超 token 预算，补位不改变每条请求的解码量',()=>{
  for (const n of [0,1]) {
    for (let v=2;v<=10;v++) {
      const s=last(vllm.budget,n,v);
      assert.equal(+s['剩余预算']+ +s['解码 token']+ +s['预填充 token'],v);
      assert.equal(+s['预填充 token'],n && v<8?0:Math.min(6,v-2));
    }
    for (let a=1;a<=7;a++) {
      const s=last(vllm.batch,n,a);
      assert.equal(+s['C 首轮'],(n?Math.min(a,2):Math.max(a,2))+1);
      assert.equal(s['剩余 A/B/C'],'0 / 0 / 0');
    }
  }
});

test('vLLM：KV 块取整、末 token 不能复用、缺口截断、离散槽地址',()=>{
  assert.equal(last(vllm.kv,0,512)['完整序列数'],'0');
  assert.equal(last(vllm.kv,1,512)['完整序列数'],'3');
  assert.deepEqual([1,4,5,12,13].map(v=>last(vllm.prefix,0,v)['本次计算']),['1','4','1','4','1']);
  assert.equal(last(vllm.prefix,1,16)['命中 token'],'4');
  assert.equal(last(vllm.prefix,2,16)['命中 token'],'0');
  assert.deepEqual([3,4,7,8].map(v=>last(vllm.slot,1,v)['物理槽']),['11','20','23','4']);
});

test('vLLM：查询头切分先于 KV 复制，首枚输出没有后续间隔',()=>{
  assert.equal(answer(vllm.parallel,1,3),'不能等分');
  assert.equal(answer(vllm.parallel,1,2),'均分');
  assert.equal(answer(vllm.parallel,1,4),'复制 KV 头');
  assert.equal(last(vllm.parallel,1,4)['全组 KV 头副本总数'],'4');
  assert.equal(last(vllm.latency,0,1)['总耗时 ms'],'100');
  assert.equal(answer(vllm.latency,1,3),'一样长');
});

test('pgvector：距离并列、负内积方向、稠密索引维度上限',()=>{
  assert.deepEqual([0,1,2,3].map(n=>answer(pg.distance,n,2)),['并列','B','B','并列']);
  assert.equal(answer(pg.distance,1,1),'并列');
  assert.equal(answer(pg.distance,0,3),'A');
  for (const [n,limit] of [2000,4000].entries()) {
    assert.equal(answer(pg.dimensions,n,limit),'可以');
    assert.equal(answer(pg.dimensions,n,limit+1),'超过索引上限');
  }
});

test('HNSW：窄搜索丢掉桥接点，改变入口或加宽候选均可抵达 C',()=>{
  assert.equal(answer(pg.hnsw,0,1),'A');
  assert.equal(answer(pg.hnsw,0,2),'C');
  assert.equal(answer(pg.hnsw,1,1),'C');
  for (const n of [0,1]) for (let ef=1;ef<=4;ef++) {
    for (const {rows} of run(pg.hnsw,n,ef).frames) {
      const best=Object.fromEntries(rows)['保留结果'].split(' ');
      assert.ok(best.length<=ef && new Set(best).size===best.length);
    }
  }
});

test('IVFFlat：探测列表增加只会缩小或保持查询最小距离',()=>{
  for (const [n,q] of [49,79].entries()) {
    const nearest=[1,2,3].map(probes=>+answer(pg.probes,n,probes));
    assert.equal(nearest[0],n?51:40);
    assert.equal(nearest[1],51);
    assert.equal(nearest[2],51);
    assert.ok(Math.abs(nearest[0]-q)>=Math.abs(nearest[1]-q));
  }
});

test('pgvector：平均值按行加权，下界误判和过滤后缺失的 ID',()=>{
  assert.equal(last(pg.average,0,2)['最终均值'],'[3.667, 1.333]');
  assert.equal(answer(pg.average,1,3),'等于 3');
  for (let d=1;d<=9;d++) {
    assert.equal(answer(pg.bound,0,d),'不会');
    assert.equal(answer(pg.bound,1,d),d<5?'会':'不会');
  }
  assert.equal(last(pg.recall,1,3)['通过过滤'],'B,E,G');
  assert.deepEqual([0,1,2].map(n=>last(pg.recall,n,3)['Recall@3']),['1/3','2/3','3/3']);
});
