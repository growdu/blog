'use strict';
// 由 tools/build-lab-scenes.cjs 从 scenes/ 聚合生成，请勿手改。
const scenes = {
  slots: {
    series: "L01",
    name: "连接槽位",
    question: "还有空闲连接槽，普通客户端为什么进不去？",
    options: [
      "普通角色",
      "有 pg_use_reserved_connections 权限",
      "超级用户"
    ],
    control: {"label":"连接前的空闲槽数","min":0,"max":8,"initial":4},
    predict: "新连接能完成启动吗？",
    answers: [
      "接受",
      "拒绝"
    ],
    hint: "保留配额是入场门槛，不是另外增加的连接数。",
    boundary: "只看普通数据库连接。设 reserved_connections=2、superuser_reserved_connections=3，忽略角色连接上限、认证失败与并发变化。",
    code: [
      "count free slots",
      "reserve = superuser ? 0 : privileged ? 3 : 5",
      "if free > reserve: free--"
    ],
    run: function run(n, free, step) {
      const reserve = [5,3,0][n];
      const state = {'空闲槽':free,'须留给其他角色':'待定','新连接':'等待'};
      step(0,'检查可用名额','已有连接占据的槽不参与这次分配。',state);
      state['须留给其他角色']=reserve;
      step(1,'按角色计算门槛',`分配后至少还要剩 ${reserve} 个。`,state);
      const ok = free>reserve;
      if (ok) state['空闲槽']--;
      state['新连接']=ok?'接受':'拒绝';
      step(2,'决定是否分配',ok?'新会话占用一个槽。':free?'空闲槽已在保留范围内。':'没有剩余槽位。',state);
      return state['新连接'];
    }
  },
  bgwriter: {
    series: "L02",
    name: "后台写脏页",
    question: "扫过四个缓冲区，bgwriter 就要写四页吗？",
    options: [
      "A、B、C、D 都冷",
      "B 被固定，C 刚用过"
    ],
    control: {"label":"bgwriter_lru_maxpages","min":0,"max":5,"initial":3},
    predict: "这一轮能写完四个脏页吗？",
    answers: [
      "停写",
      "写了一部分",
      "全部写完"
    ],
    hint: "上限管写出的页，不管跳过的页。",
    boundary: "只走一圈。四页都脏，可复用页目标足够大，不模拟分配速率估计、并发和 WAL 等待。",
    code: [
      "written = 0",
      "if limit == 0: stop",
      "skip pinned or recently used",
      "write page; written++",
      "stop at limit or end of scan"
    ],
    run: function run(n, limit, step) {
      const state = {'扫描位置':'起点','上限':limit,'已写':0,'仍脏':4};
      step(0,'估算后开始扫描','本例的目标是尽量攒够四个可复用页。',state);
      if (!limit) {
        step(1,'本轮不写','配成零会停掉这条后台清理路径，不影响检查点写页。',state);
        return '停写';
      }
      for (const page of 'ABCD') {
        state['扫描位置']=page;
        if (n && 'BC'.includes(page)) {
          step(2,'跳过 '+page,page==='B'?'仍有引用。':'使用计数非零。',state);
          continue;
        }
        state['已写']++; state['仍脏']--;
        step(3,'写出 '+page,'未被固定且使用计数为零，可以清理。',state);
        if (state['已写']===limit) break;
      }
      step(4,'本轮结束',state['已写']===limit?'触及写页上限。':'扫完了指定范围。',state);
      return state['仍脏']?'写了一部分':'全部写完';
    }
  },
  clock: {
    series: "L03",
    name: "缓冲区时钟扫描",
    question: "一个页面刚被访问过，扫描指针会选中它吗？",
    options: [
      "B 被固定",
      "B 已释放",
      "全部被固定"
    ],
    control: {"label":"A 的初始 usage_count","min":0,"max":5,"initial":2},
    predict: "先选中哪个缓冲区？",
    answers: [
      "A",
      "B",
      "C",
      "没有可用缓冲区"
    ],
    hint: "先看引用计数。未固定且使用计数已经是零，才能当轮选中。",
    boundary: "假设三个缓冲区均有效、无并发变化，指针从 A 开始。不模拟访问策略环、脏页写回及重新检查。",
    code: [
      "i = next clock position",
      "if pinned: skip",
      "else if usage > 0: usage--",
      "else: choose victim"
    ],
    run: function run(n, usage, step) {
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
    series: "L04",
    name: "HOT 更新",
    question: "更新的列没有索引，新版本一定能走 HOT 吗？",
    options: [
      "改备注",
      "改 B-tree 键"
    ],
    control: {"label":"原页可用空间（字节）","min":72,"max":120,"initial":96},
    predict: "这次要给普通索引新增条目吗？",
    answers: [
      "需要",
      "不需要"
    ],
    hint: "原页能容纳新版本，且未改变阻止 HOT 的索引属性，才可沿原索引入口查找。",
    boundary: "假设新版本含对齐和行指针共需 96 字节，可用空间已考虑清理及保留空间；只有一个普通 B-tree 索引，不含表达式和部分索引。",
    code: [
      "old = (7,1)",
      "samePage = free ≥ 96",
      "hot = samePage && !indexedChange",
      "if !hot: insert index entry"
    ],
    run: function run(n, free, step) {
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
    series: "L05",
    name: "MVCC 与隔离级别",
    question: "同一事务查两次，会看到另一会话刚提交的修改吗？",
    options: [
      "READ COMMITTED",
      "REPEATABLE READ",
      "写事务回滚"
    ],
    predict: "读事务第二次 SELECT 看到多少？",
    answers: [
      "100",
      "120"
    ],
    hint: "写事务的最终状态与它在读快照中的状态要分开看。",
    boundary: "普通 SELECT，无自身写入。写事务 42 在第一次读取时仍活跃，旧版本的插入者早已提交；不涉及子事务或 XID 回绕。",
    code: [
      "UPDATE: old.xmax = new.xmin = 42",
      "S1: inProgress = {42}",
      "finish writer",
      "S2 = repeatable ? S1 : fresh()",
      "visible = committed && !inProgress(42)"
    ],
    run: function run(n, value, step) {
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
    series: "L05",
    name: "行锁与等待",
    question: "A 持有 FOR UPDATE，B 的查询一定要等吗？",
    options: [
      "普通 SELECT",
      "FOR UPDATE",
      "FOR UPDATE NOWAIT",
      "FOR UPDATE SKIP LOCKED"
    ],
    predict: "B 第一次尝试的结果？",
    answers: [
      "读到一行",
      "等待",
      "立即报错",
      "跳过此行"
    ],
    hint: "普通快照读不请求冲突行锁；锁定读取还要看等待策略。",
    boundary: "READ COMMITTED，仅一行，A 只加锁未修改数据。假定表级锁兼容，不含锁超时或死锁。",
    code: [
      "A: SELECT FOR UPDATE",
      "B: read or try lock",
      "if conflict: apply wait policy",
      "A: COMMIT; wake waiter"
    ],
    run: function run(n, value, step) {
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
  visibility: {
    series: "L06",
    name: "索引与回表",
    question: "执行计划是 Index Only Scan，Heap Fetches 为什么不一定为零？",
    options: [
      "覆盖查询列",
      "还要读非索引列"
    ],
    control: {"label":"四个命中页中标为 all-visible 的页数","min":0,"max":4,"initial":3},
    predict: "需要访问几个堆页？",
    answers: [
      0,
      1,
      2,
      3,
      4
    ],
    hint: "索引能提供列值与可以免做元组可见性检查，是两个条件。",
    boundary: "B-tree，四条命中记录在不同堆页且对本快照可见。只比较 Index Only Scan 与普通 Index Scan，不估计物理读次数。",
    code: [
      "choose scan according to projection",
      "for each matching TID:",
      "  if covered and VM[page]: use index",
      "  else: fetch heap tuple"
    ],
    run: function run(n, visible, step) {
      const state = {'扫描':n?'Index Scan':'Index Only Scan','堆页':'—','VM 位':'—','回表次数':0};
      step(0,'核对输出列',n?'索引给不出全部字段。':'索引能提供所有字段，接下来还要判断可见性。',state);
      for (let i=0;i<4;i++) {
        state['堆页']=i; state['VM 位']=n?'不检查':Number(i<visible);
        const skip = !n && i<visible;
        if (!skip) state['回表次数']++;
        step(skip?2:3,skip?'直接读索引':'访问堆元组',n?'从堆中取缺少的列。':skip?'整页可见，可略过堆访问。':'VM 位没置上不表示不可见，要去堆里核实。',state);
      }
      return state['回表次数'];
    }
  },
  btree: {
    series: "L07",
    name: "B-tree 页分裂",
    question: "父页还没更新，读者怎样找到刚移到右页的键？",
    options: [
      "查 20",
      "查 50",
      "查 60"
    ],
    predict: "从旧父页出发，在哪里命中？",
    answers: [
      "左页",
      "右页",
      "未命中"
    ],
    hint: "单列唯一键示例中，目标严格大于左页 high key 时向右移动。",
    boundary: "演示已有叶页的非最右侧并发查找规则。简化为等长键、示意分裂点，不模拟真实页容量、重复键或后缀截断。",
    code: [
      "leaf = descend(oldParent)",
      "split; install high key and right link",
      "if target > highKey: move right",
      "search leaf; finish parent insertion"
    ],
    run: function run(n, value, step) {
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
  path: {
    series: "L08",
    name: "同名表解析",
    question: "同样是 SELECT * FROM t，调换 search_path 会读哪一张表？",
    options: [
      "app 在前",
      "public 在前",
      "app 缺少 USAGE"
    ],
    control: {"label":"app、public、archive 中前几个已建 t","min":0,"max":3,"initial":2},
    predict: "最终命中哪个 schema？",
    answers: [
      "app",
      "public",
      "没有找到"
    ],
    hint: "先确定有效路径，再按序寻找第一个匹配；建表顺序不决定优先级。",
    boundary: "只找未限定的关系名。archive 不在路径上，临时命名空间和 pg_catalog 没有 t，假设表的 SELECT 权限充足。",
    code: [
      "path = configured schemas with USAGE",
      "for schema in path: look up t",
      "return first match or error"
    ],
    run: function run(n, count, step) {
      const schemas=['app','public','archive'], tables=schemas.slice(0,count);
      const path=[['app','public'],['public','app'],['public']][n];
      const state={'有 t 的 schema':tables.join(', ')||'无','有效候选':path.join(' → '),'检查':'—','结果':'待定'};
      step(0,'生成候选列表',n===2?'app 没有 USAGE，被跳过。':'只列出可能命中的路径项。',state);
      for (const schema of path) {
        state['检查']=schema;
        const hit=tables.includes(schema);
        step(1,'查找 '+schema+'.t',hit?'找到了对应的关系 OID。':'此处没有 t。',state);
        if (hit) { state['结果']=schema; break; }
      }
      if (state['结果']==='待定') state['结果']='没有找到';
      step(2,'解析结束','不会为了找同名表而搜索路径之外的 schema。',state);
      return state['结果'];
    }
  },
  wal: {
    series: "L09",
    name: "WAL 崩溃恢复",
    question: "堆页写过了，崩溃重启后这笔更新就可见吗？",
    options: [
      "只有更新日志",
      "堆页已写，提交未刷",
      "提交已刷，堆页未写",
      "提交与堆页均已刷"
    ],
    predict: "恢复后的新查询看到多少？",
    answers: [
      "100",
      "120"
    ],
    hint: "页 LSN 决定是否需要重做，提交记录决定事务是否提交。这是两个问题。",
    boundary: "示意记录末端 LSN。最近完成的检查点 REDO 起点为 10，忽略全页镜像、其他事务和部分写入；假定持久化设备可靠。",
    code: [
      "checkpoint.redo = 10",
      "flush WAL through update(20)",
      "write data page only after WAL",
      "if committed: flush commit(30)",
      "if pageLSN < 20: redo update",
      "check transaction status"
    ],
    run: function run(n, value, step) {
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
    series: "L10",
    name: "连接执行",
    question: "两边都有重复键，三种内连接会返回相同行数吗？",
    options: [
      "Nested Loop",
      "Hash Join",
      "Merge Join"
    ],
    control: {"label":"右表中键 2 的行数","min":0,"max":4,"initial":2},
    predict: "最后输出几行？",
    answers: [
      0,
      2,
      4,
      6,
      8
    ],
    hint: "左表有两个 2，每一个都要配对右表中全部的 2。",
    boundary: "等值内连接，非空整数，输入已按键排序；忽略内存溢出、哈希冲突和并行。批量展示重复键分组。",
    code: [
      "left = [1,2,2,4]; right = [2…2,3]",
      "nested: rescan right for each left row",
      "hash: build right buckets; probe left",
      "merge: align keys; expand equal groups",
      "return matched pairs"
    ],
    run: function run(n, copies, step) {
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
    series: "L11",
    name: "选择率与扫描成本",
    question: "有索引，为什么还可能选顺序扫描？",
    options: [
      "随机页代价 4",
      "随机页代价 1.1"
    ],
    control: {"label":"估计命中率（%）","min":1,"max":100,"initial":30},
    predict: "按这个简化模型，哪个方案代价低？",
    answers: [
      "顺序扫描",
      "索引扫描"
    ],
    hint: "命中越多，逐页访问的成本可能超过整表扫描。",
    boundary: "仅为算术演示，不是 PostgreSQL 的 cost_index 公式。假设 100 个堆页各一行、索引启动成本 3、顺序页成本 1，不计缓存与 CPU；平局选顺序扫描。",
    code: [
      "seq = 100 × 1",
      "pages = 100 × selectivity",
      "index = 3 + pages × random_page_cost",
      "prefer index if index < seq"
    ],
    run: function run(n, percent, step) {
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
  drop: {
    series: "L12",
    name: "级联删除",
    question: "表上既有索引又有视图，DROP TABLE 需要 CASCADE 吗？",
    options: [
      "RESTRICT",
      "CASCADE"
    ],
    control: {"label":"依次引用上一层的视图数","min":0,"max":4,"initial":2},
    predict: "语句结束后哪些对象还在？",
    answers: [
      "全保留",
      "全部删除"
    ],
    hint: "索引随表自动删除；视图这样的普通依赖会拦住 RESTRICT。",
    boundary: "只看一张表、一个普通索引和一串视图。将视图重写规则折叠到所属视图，不模拟锁与并发 DDL。",
    code: [
      "plan = [table, index]",
      "follow normal dependencies recursively",
      "if restricted and views: abort",
      "delete dependent objects and table"
    ],
    run: function run(n, depth, step) {
      const plan=['t','idx'];
      const state={'待删':plan.join('、'),'仍存在':depth+2,'结果':'检查中'};
      step(0,'找到自动依赖','idx 不能独立于 t 存在。',state);
      for (let i=1;i<=depth;i++) {
        plan.push('v'+i); state['待删']=plan.join('、');
        step(1,`发现 v${i}`,`它引用 ${i===1?'t':'v'+(i-1)}，也在影响范围内。`,state);
      }
      const reject=!n && depth>0;
      if (!reject) state['仍存在']=0;
      state['结果']=reject?'全保留':'全部删除';
      step(reject?2:3,reject?'依赖检查失败':'执行删除',reject?'没有先删掉索引再报错。':'待删列表包含所有依赖对象，一并移除。',state);
      return state['结果'];
    }
  },
  sync: {
    series: "L13",
    name: "同步复制",
    question: "备库收到了 WAL，主库就能向客户端返回吗？",
    options: [
      "local",
      "remote_write",
      "on",
      "remote_apply"
    ],
    predict: "提交最早在哪一步返回？",
    answers: [
      "本地刷盘",
      "备库写入",
      "备库刷盘",
      "备库回放"
    ],
    hint: "写入、持久化和回放是不同进度。只有 remote_apply 要等到回放。",
    boundary: "假设已配置一个正常的同步备库，各进度依次到达并及时反馈，事务有写入。示例不含跨时间线切换。",
    code: [
      "flush primary WAL",
      "standby write → OS",
      "standby fsync",
      "standby replay"
    ],
    run: function run(n, value, step) {
      const names=['本地刷盘','备库写入','备库刷盘','备库回放'];
      names.forEach((name,i)=>step(i,name,[
        'local 只要求主库本地持久化。','备库操作系统已收到写入，断电保障尚不同于 fsync。',
        'on 等到同步备库持久化。','现在备库上的新快照才能读到这次提交。'
      ][i],{'主库刷盘':'完成','备库进度':i?name:'未反馈','客户端':i>=n?'已返回':'等待','备库新查询':i===3?'可见':'不可见'}));
      return names[n];
    }
  },
  context: {
    series: "L16",
    name: "上下文重置",
    question: "每行都申请临时内存，为什么有的查询越跑占用越大？",
    options: [
      "在逐行上下文申请",
      "在查询上下文申请"
    ],
    control: {"label":"处理的行数","min":1,"max":8,"initial":3},
    predict: "最后一次逐行重置后，临时对象还在吗？",
    answers: [
      "已释放",
      "还在"
    ],
    hint: "重置子上下文不会释放挂在父上下文的对象。",
    boundary: "只计每行新增的 2 KiB 活对象，不计分配器保留块和进程 RSS。观测点在查询结束清理前。",
    code: [
      "create query → row context",
      "allocate 2 KiB in selected context",
      "reset(row)",
      "inspect live allocations"
    ],
    run: function run(n, rows, step) {
      const state={'行号':0,'查询 KiB':0,'逐行 KiB':0};
      step(0,'创建父子上下文','在谁名下申请，决定对象能活多久。',state);
      for (let i=1;i<=rows;i++) {
        state['行号']=i; state[n?'查询 KiB':'逐行 KiB']+=2;
        step(1,'为本行分配','本轮新增 2 KiB。',state);
        state['逐行 KiB']=0;
        step(2,'准备下一行','仅逐行上下文被重置。',state);
      }
      step(3,'检查父上下文',`此时仍有 ${state['查询 KiB']} KiB 活对象。`,state);
      return state['查询 KiB']?'还在':'已释放';
    }
  },
  stats: {
    series: "L17",
    name: "查询统计归并",
    question: "两次查询只改了常量，pg_stat_statements 会多一行吗？",
    options: [
      "相同用户与表",
      "换用户",
      "换到另一张表"
    ],
    control: {"label":"第二次查询的整数常量","min":1,"max":9,"initial":5},
    predict: "完成两次执行后有几条统计？",
    answers: [
      1,
      2
    ],
    hint: "常量值一般不参与查询标识，关系 OID 和统计键里的用户仍有影响。",
    boundary: "同一数据库、顶层 SELECT、相同整数类型，两张表结构相同。Q1/Q2 代表不同结构标识，不模拟碰撞、淘汰或归一化文本细节。",
    code: [
      "record (user A, Q1)",
      "resolve relation, ignore integer value",
      "group by (db, user, queryid, toplevel)"
    ],
    run: function run(n, value, step) {
      const state={'条件':'t.id = 1','用户':'A','查询标识':'Q1','A / Q1 次数':1,'其他条目次数':0};
      step(0,'统计第一条查询','此时只有 A 的一条统计。',state);
      state['条件']=`${n===2?'u':'t'}.id = ${value}`;
      state['用户']=n===1?'B':'A'; state['查询标识']=n===2?'Q2':'Q1';
      step(1,'分析第二条查询',n===2?'解析出的表 OID 变了。':'整数常量用同一类型的占位符表示。',state);
      const match=state['用户']==='A' && state['查询标识']==='Q1';
      state[match?'A / Q1 次数':'其他条目次数']++;
      step(2,'按完整统计键聚合',match?'原条目的 calls 加一。':'新建条目，原条目不变。',state);
      return match?1:2;
    }
  },
  pruning: {
    series: "L18",
    name: "列块裁剪",
    question: "等值过滤没有匹配行，为什么仍要读一个列块？",
    options: [
      "按值聚集",
      "交错存放"
    ],
    control: {"label":"要查找的值","min":0,"max":10,"initial":4},
    predict: "有多少块需要读数据？",
    answers: [
      0,
      1,
      2
    ],
    hint: "min/max 只能排除范围外的块，不能确认范围内一定有这个值。",
    boundary: "两个非空块各有三个整数，区间端点来自真实块内容。只计算读取过滤列的块数，不计元数据与解压成本。",
    code: [
      "read block min, max",
      "if x < min or x > max: skip",
      "else: read block and test rows"
    ],
    run: function run(n, x, step) {
      const blocks=n?[[1,3,8],[2,5,9]]:[[1,2,3],[5,8,9]];
      const state={'目标':x,'块范围':'—','读取内容':'—','已读块数':0,'命中行数':0};
      for (const [i,block] of blocks.entries()) {
        const lo=Math.min(...block), hi=Math.max(...block);
        state['块范围']=`${i}: [${lo}, ${hi}]`; state['读取内容']='—';
        step(0,'查看块元数据','不用先解压就能比较端点。',state);
        if (x<lo || x>hi) step(1,'排除整块','没有一行能满足条件。',state);
        else {
          state['已读块数']++; state['读取内容']=block.join(', ');
          state['命中行数']+=block.filter(v=>v===x).length;
          step(2,'逐行验证','落在闭区间内只是必要条件。',state);
        }
      }
      return state['已读块数'];
    }
  },
  samples: {
    series: "L19",
    name: "采样栈归因",
    question: "父函数占了八成样本，先优化它自己的代码吗？",
    options: [
      "按含子调用的样本数",
      "只按栈顶样本数"
    ],
    control: {"label":"8 个 A 样本中停在子函数 B 的个数","min":0,"max":8,"initial":6},
    predict: "按选定口径，A 和 B 谁占得更多？",
    answers: [
      "A",
      "B",
      "一样多"
    ],
    hint: "B 运行时，调用栈上也有 A，但 CPU 没在执行 A 自己的指令。",
    boundary: "十个等权 CPU 样本，另两个不经过 A 或 B。只比较样本数，不推断请求墙钟时间、调用次数或实际加速比。",
    code: [
      "collect stacks A, A→B, other",
      "inclusive(A) = self(A) + self(B)",
      "compare selected counts"
    ],
    run: function run(n, child, step) {
      const state={'仅 A':8-child,'A → B':child,'其他':2,'A 计数':'—','B 计数':'—'};
      step(0,'按完整调用栈分桶','每个样本只进一个桶。',state);
      const a=n?8-child:8;
      state['A 计数']=a; state['B 计数']=child;
      step(1,'选择统计口径',n?'只归给采样时正在执行的函数。':'嵌套调用在父子两层各计一次。',state);
      const result=a===child?'一样多':a>child?'A':'B';
      step(2,'核对样本差值',`两者相差 ${Math.abs(a-child)} 个样本。`,state);
      return result;
    }
  },
  isolation: {
    series: "L22",
    name: "并发测试排列",
    question: "两个会话各锁一行，下一条 UPDATE 等待就说明死锁了吗？",
    options: [
      "交叉申请另一行",
      "B 先提交"
    ],
    control: {"label":"执行到第几步","min":1,"max":4,"initial":4},
    predict: "此时等待图是什么形状？",
    answers: [
      "没有等待",
      "单向等待",
      "形成环"
    ],
    hint: "先出现等待边，再看另一端是否反过来等自己。",
    boundary: "事务已开启，两行互异，只看行锁冲突。停在死锁检测器选择牺牲者之前；提交后假定等待者立即获锁。",
    code: [
      "A locks 1",
      "B locks 2",
      "A requests 2",
      "B commits or requests 1"
    ],
    run: function run(n, end, step) {
      const state={'行 1':'空闲','行 2':'空闲','等待边':'无'};
      step(0,'开始排列','两会话尚未执行更新。',state);
      for (let i=0;i<end;i++) {
        if (i===0) state['行 1']='A';
        if (i===1) state['行 2']='B';
        if (i===2) state['等待边']='A → B';
        if (i===3) {
          if (n) { state['行 2']='A'; state['等待边']='无'; }
          else state['等待边']='A → B → A';
        }
        step(i,['A 更新行 1','B 更新行 2','A 请求行 2',n?'B 提交':'B 请求行 1'][i],
          i<2?'目标行空闲。':i===2?'A 被 B 挡住，测试器仍能调度 B。':n?'释放行 2，A 继续。':'双方都依赖对方释放资源。',state);
      }
      return state['等待边']==='无'?'没有等待':end===3?'单向等待':'形成环';
    }
  }
};
if (typeof module !== 'undefined') module.exports = scenes;
else mountSystemsLab('postgresql', scenes);
