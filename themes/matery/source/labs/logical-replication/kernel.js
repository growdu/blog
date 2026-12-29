// Values in each lane form a snapshot, so seeking backwards needs no undo log.
function kernelFrames(mode, option, step) {
  const emit = (labels, actor) => (stage,title,text,line,...values) =>
    step(actor,stage,title,text,line,{lanes:labels.map((name,i)=>[name,values[i]])});

  if(mode==='recovery'){
    if(option<2){
      const put=emit(['订阅端本地事务','新查询 · 订单 / 回执','Origin 远端进度','接下来'],3);
      put('第一行','发布端已提交，订阅端先写订单','两表在同一订阅下，初始同步已经完成。两个数字代表同一快照可见的行数。',2513,'订单已写','0 / 0','旧位置','写回执');
      if(!option){
        put('等待锁','回执表上的锁挡住第二次写入','另一个会话允许查询但阻止写入。第一行仍在未提交事务内。此时模拟实例异常停止。',2428,'等待回执表','0 / 0','旧位置','异常停止');
        put('恢复','丢弃未提交的结果，重新请求','实例恢复后原持锁会话已退出。按旧进度重新取得整笔事务。',4616,'重新执行','0 / 0','旧位置','写入两表');
      }
      put('提交','本地提交关联远端结束位置','两行一起可见。这里的 0/1757550 来自一次真实实验，地址随实例变化。',1456,'已提交','1 / 1','0/1757550','检查刷盘');
      put('刷盘','本地 WAL 已覆盖这次提交','对比本地刷盘位置和 Origin 的 local_lsn。只有本地地址之间才可直接比较。',3530,'已持久化','1 / 1','0/1757550',option?'异常停止':'继续消费');
      if(option) put('重启','恢复提交与来源进度','重做带来源信息的提交记录时可以恢复进度。重新连接后，下一笔订单 42 仍能到达。',6252,'已恢复','1 / 1','0/1757550','等待新事务');
    }else{
      const saved=option===3;
      const put=emit(['SQL 消费者 · 收到 I 次数','当前确认位置','已保存位置','业务键'],1);
      const old='0/1757708',next='0/17578A0';
      put('起点','换成独立的 SQL 消费者','此分支使用另一条逻辑槽，不依赖内置订阅的 Origin。两条路径共用教学地址。',651,0,old,old,'—');
      put('消费','读到订单 43，推进槽确认位置','get_binary_changes 调用确认函数。当前读到的确认位置和磁盘中已保存的位置可能不同。',291,1,next,old,43);
      put('中断',saved?'槽状态已经写盘':'新确认尚未保存',saved?'例如更新候选重启点或目录下限时触发保存。这里模拟保存已完成时异常退出。':'只有内存确认点前进。此时模拟发布端异常退出。',saved?2000:2166,1,next,saved?next:old,43);
      put('恢复','从磁盘恢复槽状态','比较异常停止前后的确认位置。SQL 消费者未指定更靠后的起点。',651,1,saved?next:old,saved?next:old,43);
      put('再读',saved?'没有再次收到订单 43':'同一条 INSERT 再次到达',saved?'从已保存位置恢复。本次没有重复，不代表其他时间窗口也不会发生。':'恢复旧位置后再次读取。业务键、XID 和消息内容都没变。消费端需要能识别重复。',291,saved?1:2,next,saved?next:old,43);
    }
  }else if(mode==='child'){
    const put=emit(['父事务 · 行 ID','保存点内 · 行 ID','归并输出 · 仅 I'],1);
    const [a,b,c]=option?[4,5,6]:[1,2,3];
    put('入队','父事务写入 '+a,'只观察非流式 INSERT。每个队列按 WAL 顺序前进。',948,a,'—','—');
    put('保存点','SAVEPOINT s 后写入 '+b,'第二次写入属于子事务。此时顶层事务还没有结局。',948,a,b,'—');
    if(option) put('撤销','ROLLBACK TO s 清掉 '+b,'解码子事务的 ABORT 后清理队列。随后释放保存点，回到父事务。',3151,a,'已撤销','—');
    put('继续','释放保存点后写入 '+c,'RELEASE 不会产生独立提交。第三次写入又回到父队列。',948,a+' → '+c,option?'—':b,'—');
    if(!option) put('提交','顶层提交列出存活子事务','解码提交记录时关联子事务。直接拼接两条队列会把第 2 行排到第 3 行后面。',717,'1 → 3',2,'—');
    const parent=[a,c], child=option?[]:[b], out=[];
    while(parent.length || child.length){
      // The IDs in this fixture increase in WAL order.
      const queue=child.length && child[0]<parent[0]?child:parent;
      out.push(queue.shift());
      put('取 '+out.at(-1),'按 LSN 取出下一行','顶层已提交。堆顶指向最早的队首变更。这里 ID 恰好随写入递增，内核比较的是 WAL 位置。',1423,parent.join(' → ')||'—',child.join('')||'—',out.join(' → '));
    }
  } else if(mode==='snapshot'){
    const put=emit(['oldestRunningXid','nextXid','next_phase_at','快照状态'],1);
    put('起点','从运行事务记录开始','新建槽，假设已满足初始 xmin 下限。观察最老活跃 XID 和下一个待分配 XID。',1334,option?100:90,100,'—','START');
    if(option) return put('快路径','没有需要等待的旧事务','两个值相等，直接建立一致快照。后续还要按解码起点判断具体事务。',1349,100,100,'—','CONSISTENT');
    put('第一道边界','记下 100，等待旧事务结束','90 可能在解码开始前就改过目录。先等这一批事务退出。',1387,90,100,100,'BUILDING_SNAPSHOT');
    put('等待','90 仍在运行','等候期间沿用刚才的记录。时间过去并不能代替新的运行事务记录。',1407,90,100,100,'BUILDING_SNAPSHOT');
    put('第二道边界','100 ≥ 100，更新门槛到 110','可以构造完整的目录快照。但过渡期间启动的事务可能缺少早期行变化，还需等它们结束。',1419,100,110,110,'FULL_SNAPSHOT');
    put('一致','110 ≥ 110，两批都已退出','清除下一阶段的门槛。此处忽略 XID 回卷，实际代码用事务号比较函数。',1446,110,120,'—','CONSISTENT');
  } else if(mode==='parallel'){
    const put=emit(['Leader','Worker 1','Worker 2','已提交顺序'],3);
    const busy=option===1, partial=option===2;
    put('A 首段','为 A 选择一个进程','仅首段尝试分配。示例里 A 和 B 修改不同的行，两个事务都已触发流式传输。',1533,'A₁ → W1','A₁',busy?'无名额':'空闲','—');
    put('B 首段',busy?'B 暂存到文件':'B 可以与 A 同时执行',busy?'没有可用进程，leader 保存 B 的消息，待提交时读取。':'记录 XID 到 worker 的映射。两个事务都还没有提交。',busy?1549:511,busy?'B → 文件':'B → W2','A₁',busy?'无名额':'B','—');
    put('A 后段','A₂ 仍归 W1','按 XID 找回原来的进程。即使另有空闲名额，也不会把 A 的后半段分出去。',1561,'A₂ → W1','A₁ → A₂',busy?'无名额':'B','—');
    put('B 提交','发布端先提交 B',busy?'leader 回读文件并应用 B。A 仍由 W1 处理。':'leader 把提交消息发给 W2，等待该事务完成。',busy?2193:2210,busy?'回读 B':'等待 W2','A₁ → A₂',busy?'无名额':'提交中','—');
    put('A 提交',partial?'A 的提交消息发送失败':'轮到 A 提交',partial?'假设发送超时，leader 把提交消息写入文件并标记写完。W1 接手剩余消息，保留此前已做的工作。':'B 已完成。leader 发出 A 的提交消息后，在 pa_xact_finish 内等待 W1 完成。',partial?2227:1649,partial?'文件 → W1':'等待 W1','提交中',busy?'无名额':'已完成','B');
    put('完成','新查询可见 A 和 B','W1 完成本地提交。leader 等待结束后才能登记远端与本地位置的对应关系。',2242,'结束等待','已完成',busy?'无名额':'已完成','B → A');
  }
}
