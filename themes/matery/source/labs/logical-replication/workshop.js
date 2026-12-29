'use strict';
// Teaching workloads. Numbers are accounted KiB, not on-disk tuple lengths.
function memoryFrames(step, option, limit=192) {
  const ram={A:[],B:[]}, disk={A:[],B:[]}, output=[];
  const size=x=>ram[x].reduce((n,row)=>n+row.kb,0);
  let writes=0;
  function show(stage,title,text,line) {
    const used=size('A')+size('B');
    const lanes=['A','B'].map(x=>['XID '+x+' · '+size(x)+' KiB',ram[x].map(r=>r.id).join(' → ')||'空']);
    lanes.push(['文件 · '+writes+' 次溢写',[...disk.A,...disk.B].map(r=>r.id).join(' · ')||'空'],
      ['已输出',output.join(' → ')||'等待提交']);
    step(1,stage,title,text,line,{lanes,meter:{used,limit,writes}});
  }
  show('起点','两个事务共享解码内存','关闭流式输出。每条变化标注模拟记账开销。拖动阈值会重新计算整个时间轴。',4034);
  for(const [id,kb] of [['A1',64],['B1',32],['A2',80],['B2',48],['A3',96]]) {
    ram[id[0]].push({id,kb});
    show(id,id+' 入队，增加 '+kb+' KiB','先按 XID 找队列，再检查全部事务的内存总量。达到阈值时，下一步选择占用最大的事务。',948);
    if(size('A')+size('B')>=limit){
      const x=size('A')>=size('B')?'A':'B';
      disk[x].push(...ram[x]);
      ram[x]=[];
      writes++;
      show('溢写 '+x,'把 '+x+' 的内存变化写入文件','本次选择依据是内存占用。文件仍归这个事务，消费者还看不到它。这里只统计内存压力触发的溢写。',4086);
    }
  }
  for(const x of ['B','A']){
    const abort=x==='A' && option===1;
    const spilled=disk[x].length>0;
    if(!abort) output.push(...[...disk[x],...ram[x]].map(r=>r.id));
    disk[x]=[];
    ram[x]=[];
    show(x+(abort?' 回滚':' 提交'),abort?'清理 A，保留 B 的输出':x+' 提交，按事务内顺序输出',
      abort?'即使 A 曾溢写，也没有 A 的行消息。':'B 先提交。'+(spilled?'读回文件并按顺序迭代。这里把尾部序列化、回读和输出合并为一步。':'本事务的变化均在内存中。'),
      abort?3151:spilled?1358:1423);
  }
}

function flushFrames(step, option, local=0x200){
  const hex=n=>'0/'+n.toString(16).toUpperCase();
  const pairs=[[0x180,0x900],[0x240,0xA00],[0x300,0xB00]];
  const covered=pairs.filter(([end])=>end<=local).length;
  const ack=covered?pairs[covered-1][1]:0x800;
  const keys=n=>['A','B','C'].slice(0,n).join(' · ')||'无';
  function show(stage,title,text,line,rows,progress,feedback,pending){
    step(3,stage,title,text,line,{lanes:[['新查询可见',keys(rows)],['Origin · 远端',hex(progress)],
      ['待刷盘映射',pending],['已反馈 · 远端',hex(feedback)]],mapping:{local,pairs,covered}});
  }
  show('提交','三个本地事务已异步提交','初始远端反馈为 0/800。下表为三次提交的本地与远端位置。假设没有其他消息，刷盘只推进到滑块位置。',2314,3,0xB00,0x800,'A · B · C');
  const waiting=['A','B','C'].slice(covered).join(' · ')||'无';
  show('比对','已有 '+covered+' 笔提交被本地刷盘覆盖','按顺序比较 local_end 和 local_flush。只有已覆盖的条目才可以从队首移除。',3542,3,0xB00,0x800,waiting);
  show('反馈','本次安全反馈到 '+hex(ack),'反馈使用远端地址。试试把本地位置从 0/23F 推到 0/240，观察 B 的映射。',3939,3,0xB00,ack,waiting);
  if(option){
    show('掉电','只保留刷盘已覆盖的提交','教学假设未刷盘 WAL 全部丢失、持久 WAL 完整，发布端保留所需记录。实际故障可能保住更多数据。',6252,covered,ack,ack,'进程已退出');
    show('重连','从恢复的 Origin 请求后续事务','假设正常重连并完成回放、刷盘和反馈。需要补回 '+(3-covered)+' 笔。',4616,3,0xB00,0xB00,'无');
  }
}

function preparedFrames(step,option){
  const put=(stage,title,text,line,state,wire,visible)=>step(3,stage,title,text,line,{
    lanes:[['订阅状态','e · 已启用'],['收到的消息',wire],['本地预备事务',state],['新查询 · 门店',visible]]});
  put('写入','增加门店 9','假设双方允许预备事务，已完成初始同步，协议版本至少为 3。',1053,'无','BEGIN PREPARE · I','7 · 8');
  put('准备','本地准备完成，等待最终决定','此时锁可能仍被持有。可以选择提交或回滚，观察同一个准备状态如何走向不同结局。',1112,'pg_gid_16391_758','PREPARE','7 · 8');
  if(option===0) return;
  const commit=option===1;
  put('决议',commit?'门店 9 对新查询可见':'撤销门店 9','两种情况下预备记录都会消失。还要查业务行，才能判断这次的结局。',commit?1212:1269,'无',commit?'COMMIT PREPARED':'ROLLBACK PREPARED',commit?'7 · 8 · 9':'7 · 8');
}
