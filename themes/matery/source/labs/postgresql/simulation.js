'use strict';
const scenes = {
  clock: {
    series:'L03', name:'缓冲区时钟扫描', question:'一个页面刚被访问过，扫描指针会选中它吗？',
    options:['B 被固定','B 已释放','全部被固定'], control:{label:'A 的初始 usage_count',min:0,max:5,initial:2},
    predict:'先选中哪个缓冲区？',answers:['A','B','C','没有可用缓冲区'],
    hint:'先看引用计数。未固定且使用计数已经是零，才能当轮选中。',
    boundary:'假设三个缓冲区均有效、无并发变化，指针从 A 开始。不模拟访问策略环、脏页写回及重新检查。',
    code:['i = next clock position','if pinned: skip','else if usage > 0: usage--','else: choose victim'],
    run(n, usage, step) {
      const slots = ['A','B','C'], counts = [usage,0,1];
      const pinned = slots.map(k=>n===2 || (n===0 && k==='B'));
      let skipped = 0;
      for (let i=0;;i=(i+1)%3) {
        const show = (line,title,reason) => step(line,title,reason,{
          '指针':slots[i], ...Object.fromEntries(slots.map((s,j)=>[s,`${pinned[j]?'固定':'空闲'} · ${counts[j]}`]))
        });
        show(0,`检查 ${slots[i]}`,'页面旁的数字是 usage_count。');
        if (pinned[i]) {
          skipped++;
          show(1,'跳过已固定页',skipped===3?'完整一圈都被固定，没有可用缓冲区。':'不能替换，也不递减使用计数。');
          if (skipped===3) return '没有可用缓冲区';
        } else if (counts[i]) {
          skipped=0;
          counts[i]--;
          show(2,'消耗一次使用计数','即使刚减到零，也要等指针下次走到这里。');
        } else {
          show(3,`选中 ${slots[i]}`,'这里只选候选页，不代表新数据已经读入。');
          return slots[i];
        }
      }
    }
  },
  hot: {
    series:'L04', name:'HOT 更新',question:'更新的列没有索引，新版本一定能走 HOT 吗？',
    options:['改备注','改 B-tree 键'],control:{label:'原页可用空间（字节）',min:72,max:120,initial:96},
    predict:'这次要给普通索引新增条目吗？',answers:['需要','不需要'],
    hint:'原页能容纳新版本，且未改变阻止 HOT 的索引属性，才可沿原索引入口查找。',
    boundary:'假设新版本含对齐和行指针共需 96 字节，可用空间已考虑清理及保留空间；只有一个普通 B-tree 索引，不含表达式和部分索引。',
    code:['old = (7,1)','samePage = free ≥ 96','hot = samePage && !indexedChange','if !hot: insert index entry'],
    run(n, free, step) {
      const state = {'原页空间':free,'旧元组 t_ctid':'(7,1)','新版本':'无','索引入口':'(7,1)'};
      step(0,'从唯一的索引入口开始','读者先定位到第 7 页的第 1 个行指针。',state);
      const same = free>=96, tid = same?'(7,2)':'(8,1)';
      state['新版本']=tid;
      if (same) state['原页空间']-=96;
      step(1,'为新版本选择位置',same?'旧页容得下新版本。':'这里假设改放到第 8 页。',state);
      const hot = same && !n;
      state['旧元组 t_ctid']=tid;
      step(2,hot?'建立 HOT 链':'普通更新','普通更新也可设置 t_ctid。不能只凭这个指针判断 HOT。',state);
      if (!hot) state['索引入口']+='、'+tid;
      step(3,'检查索引维护',hot?'原入口仍可沿页内 HOT 链找到新版本。':'为新版本建索引项，旧入口稍后清理。',state);
      return hot?'不需要':'需要';
    }
  },
  mvcc: {
    series:'L05', name:'MVCC 与隔离级别',question:'同一事务查两次，会看到另一会话刚提交的修改吗？',
    options:['READ COMMITTED','REPEATABLE READ','写事务回滚'],
    predict:'读事务第二次 SELECT 看到多少？',answers:['100','120'],
    hint:'写事务的最终状态与它在读快照中的状态要分开看。',
    boundary:'普通 SELECT，无自身写入。写事务 42 在第一次读取时仍活跃，旧版本的插入者早已提交；不涉及子事务或 XID 回绕。',
    code:['UPDATE: old.xmax = new.xmin = 42','S1: inProgress = {42}','finish writer','S2 = repeatable ? S1 : fresh()','visible = committed && !inProgress(42)'],
    run(n, value, step) {
      const state = {'旧版 100':'xmax=42','新版 120':'xmin=42','事务 42':'进行中','读快照':'未取得','查询结果':'—'};
      step(0,'写事务生成新元组','旧版仍在，更新者尚未提交。',state);
      state['读快照']='S1 · 包含活跃 42'; state['查询结果']=100;
      step(1,'读事务第一次查询','在 S1 看来，新版插入和旧版删除都尚未生效。',state);
      const committed = n!==2, reuse = n===1;
      state['事务 42']=committed?'已提交':'已回滚';state['查询结果']='—';
      step(2,'写事务结束','已经取得的 S1 不会随事务状态自动更新。',state);
      if (!reuse) state['读快照']='S2 · 无活跃 42';
      step(3,'决定是否换快照',reuse?'可重复读沿用事务快照。':'读已提交在新语句开始时重新取快照。',state);
      state['查询结果']=committed && !reuse?120:100;
      step(4,'第二次 SELECT',!committed?'回滚版本对新快照也不可见。':reuse?'42 对 S1 而言仍在进行中。':'新快照看见已经提交的 120。',state);
      return String(state['查询结果']);
    }
  },
  locks: {
    series:'L05',name:'行锁与等待',question:'A 持有 FOR UPDATE，B 的查询一定要等吗？',
    options:['普通 SELECT','FOR UPDATE','FOR UPDATE NOWAIT','FOR UPDATE SKIP LOCKED'],
    predict:'B 第一次尝试的结果？',answers:['读到一行','等待','立即报错','跳过此行'],
    hint:'普通快照读不请求冲突行锁；锁定读取还要看等待策略。',
    boundary:'READ COMMITTED，仅一行，A 只加锁未修改数据。假定表级锁兼容，不含锁超时或死锁。',
    code:['A: SELECT FOR UPDATE','B: read or try lock','if conflict: apply wait policy','A: COMMIT; wake waiter'],
    run(n, value, step) {
      const state = {'A':'持有排他行锁','B':'未开始','锁的持有者':'A'};
      step(0,'A 锁住目标行','A 还没有结束事务。',state);
      state.B=n?'请求行锁':'读到一行';
      step(1,'B 访问同一行',n?'锁模式冲突。':'按快照读取，不等待这把行锁。',state);
      if (n) {
        state.B=['','等待','立即报错','跳过此行'][n];
        step(2,'处理锁冲突','NOWAIT 不排队，SKIP LOCKED 不返回这行。',state);
      }
      const answer = state.B;
      state.A='已提交'; state['锁的持有者']=n===1?'B':'无';
      if (n===1) state.B='获得锁，读到一行';
      step(3,'A 释放锁','只有等待中的 B 会继续这次锁请求。',state);
      return answer;
    }
  },
  btree: {
    series:'L07',name:'B-tree 页分裂',question:'父页还没更新，读者怎样找到刚移到右页的键？',
    options:['查 20','查 50','查 60'],
    predict:'从旧父页出发，在哪里命中？',answers:['左页','右页','未命中'],
    hint:'单列唯一键示例中，目标严格大于左页 high key 时向右移动。',
    boundary:'演示已有叶页的非最右侧并发查找规则。简化为等长键、示意分裂点，不模拟真实页容量、重复键或后缀截断。',
    code:['leaf = descend(oldParent)','split; install high key and right link','if target > highKey: move right','search leaf; finish parent insertion'],
    run(n, value, step) {
      const target = [20,50,60][n], left=[10,20,30,40];
      const state = {'目标':target,'左页':left.join(' '),'右页':'无','左页 high key':'无','读者':'左页'};
      step(0,'读者记住旧下行链接','父页此刻还只指向原来的叶页。',state);
      left.push(50);
      const right=left.splice(3), high=right[0];
      Object.assign(state,{'左页':left.join(' '),'右页':right.join(' '),'左页 high key':high});
      step(1,'写者插入 50 并分裂','先建立右链和分隔键，然后才向父页插入下行链接。',state);
      const move=target>high;
      if (move) state['读者']='右页';
      step(2,'检查叶页上界',move?'目标大于分隔键，沿右链前进。':'目标在左页范围内。',state);
      const answer=(move?right:left).includes(target)?state['读者']:'未命中';
      step(3,answer==='未命中'?'没有目标键':`命中${answer}`,'父页随后补上新链接，本次读者不依赖它。',state);
      return answer;
    }
  },
  wal: {
    series:'L09',name:'WAL 崩溃恢复',question:'堆页写过了，崩溃重启后这笔更新就可见吗？',
    options:['只有更新日志','堆页已写，提交未刷','提交已刷，堆页未写','提交与堆页均已刷'],
    predict:'恢复后的新查询看到多少？',answers:['100','120'],
    hint:'页 LSN 决定是否需要重做，提交记录决定事务是否提交。这是两个问题。',
    boundary:'示意记录末端 LSN。最近完成的检查点 REDO 起点为 10，忽略全页镜像、其他事务和部分写入；假定持久化设备可靠。',
    code:['checkpoint.redo = 10','flush WAL through update(20)','write data page only after WAL','if committed: flush commit(30)','if pageLSN < 20: redo update','check transaction status'],
    run(n, value, step) {
      const state = {'持久 WAL 末端':10,'磁盘页 LSN':10,'提交记录':'无','查询':'—'};
      step(0,'从检查点开始','初始可见金额为 100。',state);
      state['持久 WAL 末端']=20;
      step(1,'更新日志先落盘','新版金额为 120。此时提交记录尚未持久化。',state);
      if (n===1 || n===3) {
        state['磁盘页 LSN']=20;
        step(2,'写回脏页','WAL 已先行落盘，未提交的物理变化也能写回数据文件。',state);
      }
      if (n>=2) {
        state['持久 WAL 末端']=30; state['提交记录']='已持久化';
        step(3,'持久化提交记录','提交不要求把对应数据页也同步刷出。',state);
      }
      const redo=state['磁盘页 LSN']<20;
      state['磁盘页 LSN']=20;
      step(4,'崩溃后重放 WAL',redo?'页落后，重做更新记录。':'页已覆盖更新记录，跳过这次重做。',state);
      state['查询']=state['持久 WAL 末端']>=30?120:100;
      step(5,'恢复完成，读取可见版本','没有持久提交记录时，即使物理新版存在也不可见。',state);
      return String(state['查询']);
    }
  },
  join: {
    series:'L10',name:'连接执行',question:'两边都有重复键，三种内连接会返回相同行数吗？',
    options:['Nested Loop','Hash Join','Merge Join'],control:{label:'右表中键 2 的行数',min:0,max:4,initial:2},
    predict:'最后输出几行？',answers:[0,2,4,6,8],hint:'左表有两个 2，每一个都要配对右表中全部的 2。',
    boundary:'等值内连接，非空整数，输入已按键排序；忽略内存溢出、哈希冲突和并行。批量展示重复键分组。',
    code:['left = [1,2,2,4]; right = [2…2,3]','nested: rescan right for each left row','hash: build right buckets; probe left','merge: align keys; expand equal groups','return matched pairs'],
    run(n, copies, step) {
      const left=[1,2,2,4],right=[...Array(copies).fill(2),3];
      let rows=0;
      const show=(line,action,reason,work)=>step(line,action,reason,{'左表':left.join(' '),'右表':right.join(' '),'当前操作':work,'已输出行数':rows});
      show(0,'读取输入','相同键可以对应多条不同的记录。','初始化');
      if (n===0) {
        for (const x of left) {
          for (const y of right) if (x===y) rows++;
          show(1,`外表键 ${x}`,'对当前外表行扫描一遍内表。','扫描右表');
        }
      } else if (n===1) {
        const buckets=new Map();
        for (const y of right) buckets.set(y,(buckets.get(y)||0)+1);
        show(2,'右表建表','本例仅计数，用每个桶内的行数代表匹配项。',`键 2：${buckets.get(2)||0} 行`);
        for (const x of left) {
          rows+=buckets.get(x)||0;
          show(2,`探测键 ${x}`,'访问该键对应的桶。','探测');
        }
      } else {
        let i=0,j=0;
        while (i<left.length && j<right.length) {
          const x=left[i],y=right[j];
          if (x<y) i++;
          else if (x>y) j++;
          else {
            const start=i,mark=j;
            while (left[i]===x) i++;
            while (right[j]===y) j++;
            rows+=(i-start)*(j-mark);
          }
          show(3,`对齐 ${x} 和 ${y}`,x===y?'展开两组行的所有组合。':'较小的键向前走。','归并');
        }
      }
      show(4,'连接完成','访问顺序不同，满足等值条件的行对相同。','结束');
      return rows;
    }
  },
  cost: {
    series:'L11',name:'选择率与扫描成本',question:'有索引，为什么还可能选顺序扫描？',
    options:['随机页代价 4','随机页代价 1.1'],control:{label:'估计命中率（%）',min:1,max:100,initial:30},
    predict:'按这个简化模型，哪个方案代价低？',answers:['顺序扫描','索引扫描'],
    hint:'命中越多，逐页访问的成本可能超过整表扫描。',
    boundary:'仅为算术演示，不是 PostgreSQL 的 cost_index 公式。假设 100 个堆页各一行、索引启动成本 3、顺序页成本 1，不计缓存与 CPU；平局选顺序扫描。',
    code:['seq = 100 × 1','pages = 100 × selectivity','index = 3 + pages × random_page_cost','prefer index if index < seq'],
    run(n, percent, step) {
      const random=n?1.1:4;
      const state={'顺序成本':100,'估计访问页':'—','索引成本':'—','选择':'未定'};
      step(0,'先给全表扫描定价','本例无论命中几行，顺序扫描都读 100 页。',state);
      state['估计访问页']=percent;
      step(1,'由选择率估算页数','示例把每个命中行映射到不同的堆页。',state);
      const cost=3+percent*random;
      state['索引成本']=cost.toFixed(1);
      step(2,'加上索引启动成本',`3 + ${percent} × ${random}。`,state);
      state['选择']=cost<100?'索引扫描':'顺序扫描';
      step(3,'比较两条路径','调节滑块，观察估计变化在何处改变选择。',state);
      return state['选择'];
    }
  },
  sync: {
    series:'L13', name:'同步复制',question:'备库收到了 WAL，主库就能向客户端返回吗？',
    options:['local','remote_write','on','remote_apply'],
    predict:'提交最早在哪一步返回？',answers:['本地刷盘','备库写入','备库刷盘','备库回放'],
    hint:'写入、持久化和回放是不同进度。只有 remote_apply 要等到回放。',
    boundary:'假设已配置一个正常的同步备库，各进度依次到达并及时反馈，事务有写入。示例不含跨时间线切换。',
    code:['flush primary WAL','standby write → OS','standby fsync','standby replay'],
    run(n, value, step) {
      const names=['本地刷盘','备库写入','备库刷盘','备库回放'];
      names.forEach((name,i)=>step(i,name,[
        'local 只要求主库本地持久化。','备库操作系统已收到写入，断电保障尚不同于 fsync。',
        'on 等到同步备库持久化。','现在备库上的新快照才能读到这次提交。'
      ][i],{'主库刷盘':'完成','备库进度':i?name:'未反馈','客户端':i>=n?'已返回':'等待','备库新查询':i===3?'可见':'不可见'}));
      return names[n];
    }
  }
};
if (typeof module !== 'undefined') module.exports = scenes;
else mountSystemsLab('postgresql',scenes);
