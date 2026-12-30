'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const run = require('../themes/matery/source/labs/shared/systems');
const pg = require('../themes/matery/source/labs/postgresql/simulation');
const linux = require('../themes/matery/source/labs/linux-kernel/simulation');
const nginx = require('../themes/matery/source/labs/nginx/simulation');
const ceph = require('../themes/matery/source/labs/ceph/simulation');
const dpdk = require('../themes/matery/source/labs/dpdk/simulation');
const spdk = require('../themes/matery/source/labs/spdk/simulation');
const ebpf = require('../themes/matery/source/labs/ebpf/simulation');

const result = (scene,n,v) => run(scene,n,v).quiz[2];
const states = (scene,n,v) => run(scene,n,v).frames.map(f=>Object.fromEntries(f.rows));
const last = (scene,n,v) => states(scene,n,v).at(-1);
const outcomes = (scene,v) => scene.options.map((_,n)=>result(scene,n,v));

test('PG: connection reservations are inclusive after admission',()=>{
  for (const [n,reserved] of [5,3,0].entries()) {
    assert.equal(result(pg.slots,n,reserved),'拒绝');
    assert.equal(result(pg.slots,n,reserved+1),'接受');
    assert.equal(+last(pg.slots,n,reserved+1)['空闲槽'],reserved);
  }
});

test('PG: bgwriter limits writes rather than inspections; VM can suppress only covering heap visits',()=>{
  assert.equal(result(pg.bgwriter,0,0),'停写');
  assert.equal(result(pg.bgwriter,0,4),'全部写完');
  const partial=last(pg.bgwriter,1,2);
  assert.equal(partial['扫描位置'],'D');
  assert.equal(partial['已写'],'2');
  for (let v=0;v<=4;v++) assert.deepEqual(outcomes(pg.visibility,v),[4-v,4]);
});

test('PG: search filters unusable schemas; RESTRICT leaves even auto dependencies intact',()=>{
  assert.deepEqual(outcomes(pg.path,1),['app','app','没有找到']);
  assert.deepEqual(outcomes(pg.path,3),['app','public','public']);
  assert.deepEqual(outcomes(pg.drop,0),['全部删除','全部删除']);
  assert.equal(last(pg.drop,0,3)['仍存在'],'5');
  assert.equal(last(pg.drop,1,3)['仍存在'],'0');
});

test('PG: per-row allocations, query identity and inclusive block ranges',()=>{
  assert.equal(last(pg.context,0,8)['逐行 KiB'],'0');
  assert.equal(last(pg.context,1,8)['查询 KiB'],'16');
  for (const v of [1,9]) assert.deepEqual(outcomes(pg.stats,v),[1,2,2]);
  for (let v=0;v<=10;v++) {
    const match=Number([1,2,3,5,8,9].includes(v));
    for (const n of [0,1]) assert.equal(+last(pg.pruning,n,v)['命中行数'],match);
  }
  assert.deepEqual(outcomes(pg.pruning,4),[0,2]);
  assert.deepEqual(outcomes(pg.pruning,5),[1,2]);
});

test('PG: self samples can tie; one blocked step is not a cycle',()=>{
  assert.deepEqual(outcomes(pg.samples,4),['A','一样多']);
  assert.deepEqual(outcomes(pg.samples,8),['一样多','B']);
  assert.deepEqual(outcomes(pg.isolation,3),['单向等待','单向等待']);
  assert.deepEqual(outcomes(pg.isolation,4),['形成环','没有等待']);
  assert.equal(last(pg.isolation,1,4)['行 2'],'A');
});

test('Linux: explicit init failure, default fallback and deferred probes',()=>{
  assert.deepEqual(outcomes(linux.init,0),['/sbin/init','/sbin/init']);
  assert.deepEqual(outcomes(linux.init,3),['/bin/sh','panic']);
  assert.deepEqual(outcomes(linux.init,4),['panic','panic']);
  assert.deepEqual(outcomes(linux.probe,1),['等待重试','等待重试','探测失败']);
  assert.deepEqual(outcomes(linux.probe,2),['已绑定','等待重试','探测失败']);
  assert.equal(last(linux.probe,1,5)['轮次'],'4');
  assert.equal(last(linux.probe,2,5)['轮次'],'1');
});

test('Linux: shared mappings do not allocate COW pages; writeback alone need not persist everything',()=>{
  for (let count=0;count<=6;count++) {
    assert.deepEqual(outcomes(linux.cow,count),[count,0]);
    assert.equal(+last(linux.cow,0,count)['数据页总数'],6+count);
    assert.equal(+last(linux.cow,1,count)['父任务可见改动'],count);
  }
  for (let count=0;count<=4;count++) assert.deepEqual(outcomes(linux.writeback,count),[count,4]);
});

test('Linux: signaling a dependency does not finish the job; a changed even sequence needs a retry',()=>{
  assert.deepEqual(outcomes(linux.fence,2),['执行中','等依赖']);
  assert.deepEqual(outcomes(linux.fence,3),['已完成','执行中']);
  assert.equal(result(linux.fence,1,6),'已完成');
  assert.deepEqual(outcomes(linux.sequence,0),['接受','接受']);
  assert.deepEqual(outcomes(linux.sequence,1),['重读','接受']);
  assert.equal(last(linux.sequence,0,1)['当前序号'],'4');
});

test('Linux: eventfd zero, single and multiple units; failed hierarchical pids charge rolls back',()=>{
  assert.deepEqual(outcomes(linux.eventfd,0),['首次即 EAGAIN','首次即 EAGAIN']);
  assert.deepEqual(outcomes(linux.eventfd,1),['不再可读','不再可读']);
  assert.deepEqual(outcomes(linux.eventfd,2),['不再可读','仍可读']);
  assert.deepEqual(outcomes(linux.pids,4),['成功','父组超限']);
  const trace=states(linux.pids,1,4);
  for (const key of ['子组 / 5','父组 / 7']) assert.equal(trace[0][key],trace.at(-1)[key]);
  assert.equal(result(linux.pids,0,5),'子组超限');
});

test('Linux: hysteresis, two translation layers and exact token refill',()=>{
  assert.deepEqual(outcomes(linux.watermark,8),['工作','工作']);
  assert.deepEqual(outcomes(linux.watermark,9),['休眠','工作']);
  assert.deepEqual(outcomes(linux.watermark,12),['休眠','工作']);
  assert.deepEqual(outcomes(linux.watermark,13),['休眠','休眠']);
  assert.equal(last(linux.ept,0,3)['宿主地址 KiB'],'47');
  assert.equal(last(linux.ept,0,4)['宿主地址 KiB'],'36');
  assert.deepEqual(outcomes(linux.ept,4),['访问宿主页','EPT violation','客体缺页']);
  assert.deepEqual(outcomes(linux.tokens,5),['排队等待','丢弃']);
  assert.deepEqual(outcomes(linux.tokens,6),['立即通过','立即通过']);
  assert.equal(last(linux.tokens,0,10)['令牌 B'],'200');
});

test('nginx: events just before and after timeout, chain split and EOF',()=>{
  assert.deepEqual(outcomes(nginx.timer,1),['按时','按时']);
  assert.deepEqual(outcomes(nginx.timer,2),['按时','延迟']);
  assert.deepEqual(outcomes(nginx.timer,6),['按时','按时']);
  assert.deepEqual(outcomes(nginx.chain,4),['B','A']);
  assert.equal(last(nginx.chain,0,5)['B pos/last'],'1/6');
  assert.deepEqual(outcomes(nginx.chain,10),['链已空','链已空']);
});

test('nginx: exact match, prefix, regex, CRLF and malformed ending',()=>{
  assert.deepEqual(outcomes(nginx.location,0),['精确匹配','精确匹配']);
  assert.deepEqual(outcomes(nginx.location,4),['前缀匹配','前缀匹配']);
  assert.deepEqual(outcomes(nginx.location,5),['正则匹配','前缀匹配']);
  assert.deepEqual(outcomes(nginx.parser,15),['等待更多数据','等待更多数据']);
  assert.deepEqual(outcomes(nginx.parser,16),['请求行完成','请求行非法']);
});

test('nginx: smooth weights reset over full cycles, cache expiration is strict',()=>{
  for (const [n,order] of ['AABAAABA','ABABABAB','AAAAAAAA'].entries()) {
    const final=last(nginx.roundrobin,n,8);
    assert.equal(final['已分配'],order);
    assert.equal(+final['A 累计'] + +final['B 累计'],0);
  }
  assert.deepEqual(outcomes(nginx.cache,10),['返回新鲜副本','返回新鲜副本']);
  assert.deepEqual(outcomes(nginx.cache,11),['回源更新','返回旧副本']);
});

test('Ceph: strict MON majority and half-open RBD ranges preserve every byte',()=>{
  assert.deepEqual(outcomes(ceph.quorum,2),['都没有','B']);
  assert.deepEqual(outcomes(ceph.quorum,3),['A','A']);
  assert.deepEqual(outcomes(ceph.rbd,4092),[2,1]);
  assert.deepEqual(outcomes(ceph.rbd,4096),[1,1]);
  for (const [n,length] of [8,4].entries()) for (let start=4086;start<=4098;start++) {
    let cursor=start;
    for (const row of states(ceph.rbd,n,start).filter(s=>+s['本段 KiB'])) {
      assert.equal(cursor,+row['对象号']*4096 + +row['对象内偏移 KiB']);
      assert.ok(+row['对象内偏移 KiB'] + +row['本段 KiB']<=4096);
      cursor+=+row['本段 KiB'];
    }
    assert.equal(cursor,start+length);
  }
});

test('DPDK: wrapped slots stay private until published; every TX buffer has one owner',()=>{
  assert.deepEqual(outcomes(dpdk.ring,3),[3,3]);
  assert.deepEqual(outcomes(dpdk.ring,4),[0,3]);
  const trace=states(dpdk.ring,1,4);
  assert.equal(trace.at(-2)['写入槽'],'6, 7, 0');
  assert.equal(trace.at(-2)['可见对象'],'4');
  assert.equal(trace.at(-1)['可见对象'],'7');
  for (let sent=0;sent<=6;sent++) {
    assert.deepEqual(outcomes(dpdk.tx,sent),[6-sent,0]);
    for (const n of [0,1]) for (const row of states(dpdk.tx,n,sent)) {
      assert.equal(+row['应用持有'] + +row['交给 PMD'] + +row['应用释放'],6);
    }
  }
});

test('SPDK: batch boundary and tracker reuse only after completion polling',()=>{
  assert.deepEqual(outcomes(spdk.poll,8),[1,2]);
  assert.deepEqual(outcomes(spdk.poll,9),[2,3]);
  assert.deepEqual(outcomes(spdk.tracker,1),['仍排队','仍排队']);
  assert.deepEqual(outcomes(spdk.tracker,2),['仍排队','已提交']);
  assert.equal(last(spdk.tracker,1,4)['空闲 tracker'],'2');
  assert.equal(last(spdk.tracker,0,4)['CQ 未消费'],'4');
});

test('eBPF: paired byte counts cannot exceed the result; configuration is frozen at map creation',()=>{
  for (let v=-1;v<=8;v++) {
    assert.equal(+last(ebpf.accounting,0,v)['新增 KiB'],Math.max(0,v));
    assert.equal(result(ebpf.accounting,1,v),'无法配对');
  }
  assert.equal(result(ebpf.accounting,0,8),'完整写入');
  assert.deepEqual(outcomes(ebpf.capacity,4),['全部容纳','全部容纳']);
  assert.deepEqual(outcomes(ebpf.capacity,8),['全部容纳','容量不足']);
  assert.deepEqual(outcomes(ebpf.capacity,9),['容量不足','容量不足']);
});
