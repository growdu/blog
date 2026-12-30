// Each branch produces immutable-by-convention snapshots. WAL positions are illustrative.
const lessons = {
  update: ['一次更新', '发布端已提交，报表库何时能读到 120？', ['提交', '回滚'], 1],
  decode: ['事务重组', 'A 先写，B 先提交。订阅端先看到谁？', ['A 提交', 'A 回滚'], 2],
  memory: ['解码内存','两个事务争用内存，谁先被写入文件？',['B 先提交','A 最终回滚'],2],
  child: ['保存点','释放和回滚保存点，哪些行会发出去？',['RELEASE','ROLLBACK TO'],2],
  snapshot: ['目录快照','为什么建槽有时要等两批事务？',['有旧事务','无旧事务'],2],
  wire:['协议分析','一笔事务有哪些字节？',['增删改与清空','外置大字段','只改主键'],8],
  toast:['TOAST','6000 字节怎样从分片回到一列？',['完整值','未修改','缺少分片'],8],
  filter: ['行过滤', '一条 UPDATE 会变成哪种行消息？', ['进入范围','离开范围','始终在内','始终在外'], 3],
  slot: ['复制槽', '消费已经确认，为什么旧 WAL 仍要保留？', ['反馈到达', '反馈中断'], 3],
  sync: ['初始同步', 'COPY 和并发更新如何交接？', ['快照后提交', '快照前提交'], 4],
  stream: ['大事务', '内存吃紧时，变更暂存在哪里？', ['parallel · 有空闲', 'parallel · 无空闲', 'on', 'off'], 5],
  parallel: ['并行回放','A 的两个片段之间插入 B，谁来处理第二段？',['两个名额','一个名额','发送超时'],5],
  conflict: ['回放冲突', '同一笔事务的其他行会怎样？', ['缺少目标行', '主键重复'], 4],
  flush: ['刷盘映射','本地刷到哪里，才能确认远端的 B？',['正常反馈','反馈后掉电'],4],
  prepared: ['两阶段提交','门店 9 已准备，报表库能读到它吗？',['等待决议','提交','回滚'],4],
  recovery: ['崩溃恢复','重启后，事务 41 会只剩一半吗？消费者会收到两次吗？',['提交前中断','刷盘后中断','槽位置回退','槽已保存'],4],
  failover: ['主备切换','备库有了订单，为什么还不能接管逻辑订阅？',['计划切换','目录版本不足','缺少一致快照'],5],
  ...practice,
  schema: ['表结构', '发布端加了一列，订阅端会自动跟上吗？', ['先改发布端', '先改订阅端'], 6]
};

function simulate(mode, option, amounts, ack=768,setting) {
  const frames = [];
  const state = {pub:'100', sub:'100', buffer:'空', wire:'等待', worker:'等待', slot:'待反馈'};
  function step(node, stage, title, text, line, patch = {}) {
    Object.assign(state, patch);
    frames.push({node, stage, title, text, line, ...state});
  }
  const alt = option === 1;
  function update() {
    step(0,'写入','写入 120，等待事务结局','UPDATE orders SET amount = 120 WHERE id = 1。堆表修改产生 WAL。写入者看见 120，其他会话的新查询仍读到 100。',9361);
    step(1,'解码','按事务收下这行变化','假设解码器已经读到 UPDATE 记录。按 XID 暂存行变化，普通非流式路径等待事务结局。',1017,{buffer:'A · 1 行'});
    if (alt) {
      step(1,'回滚','A 回滚，撤掉待输出变化','WAL 中保留历史记录。解码器处理 ABORT 后丢弃事务 A，订阅端无需撤销任何行。',887,{buffer:'空',wire:'无行消息'});
      return;
    }
    step(0,'提交','发布端提交事务 A','业务库的新查询能读到 120。订阅端还需要接收消息、找到行并完成自己的提交。',6015,{pub:'120'});
    step(1,'重组','重放缓存中的变化','DecodeCommit 把事务交给 ReorderBuffer。以下假设表在发布范围内，第一次发送，主键不变。',734,{buffer:'A · 输出中'});
    step(2,'协议','B · 打开事务边界','BEGIN 携带该事务的 final_lsn、提交时间和 XID。订阅端可以预先获知提交记录位置。',54,{wire:'B · BEGIN'});
    step(2,'协议','R · 描述表和列','RELATION 让接收端知道远端表的名字、列和键。映射可复用，后续更新不一定再发 R。',673,{wire:'R · orders'});
    step(2,'协议','U · 发送新行','pgoutput 编码 UPDATE。主键没有改变，接收端可以从新元组 (1,120) 取出 id。',1617,{wire:'U · (1,120)'});
    step(3,'回放','找到 id = 1，写入本地事务','本地执行器更新目标行。即使变化已经执行，其他会话的新快照仍看不到未提交的值。',2745,{worker:'未提交 · 120'});
    step(2,'协议','C · 收到提交消息','发布端发送 COMMIT，携带提交记录位置与事务结束位置。这里按接收端处理顺序展示。',654,{wire:'C · COMMIT',buffer:'空'});
    step(4,'可见','报表库终于读到 120','apply worker 设置复制来源进度并提交本地事务。旧快照可能继续看见 100。',2304,{sub:'120',worker:'已提交'});
    step(3,'反馈','进度返回发布端','接收、写入和刷盘进度可分别推进。此处假设本地已刷盘且反馈到达。',3940,{slot:'已确认',wire:'← feedback'});
  }
  function decode() {
    Object.assign(state,{pub:'100 / 50',sub:'100 / 50'});
    step(1,'写入','A 修改订单 1','两个会话各改一行。数字依次表示订单 1 和 2 的金额。A 把 100 改成 120，先不提交。',1017,{buffer:'A → 120'});
    step(1,'写入','B 修改订单 2','B 把 50 改成 70。两条记录先后写入 WAL，解码器分别维护各事务的变化。',1017,{buffer:'A 120 · B 70'});
    step(2,'先提交','B 先越过提交边界','B 的提交记录先出现，普通解码路径可先输出 B。A 留在缓存里。这里省略关系描述。',734,{pub:'100 / 70',wire:'B · U · C',buffer:'A → 120'});
    step(4,'可见','订单 2 先变成 70','让 A 保持打开，等待订阅端提交 B。看到的两笔金额来自不同事务。',2304,{sub:'100 / 70',worker:'已提交 B',wire:'空闲'});
    if (alt) step(1,'回滚','A 回滚，B 不受影响','ABORT 只清理 A 的待输出变化。订单 1 仍为 100。',887,{buffer:'空'});
    else {
      step(2,'再提交','现在才轮到 A','先后次序由提交决定。原来较早写入的那一行，反而较晚到达。',734,{pub:'120 / 70',buffer:'空',wire:'B · U · C'});
      step(4,'可见','两端终于一致','若两行必须一起可见，应把它们写入同一个事务。',2304,{sub:'120 / 70',worker:'已提交 A'});
    }
  }
  function slot() {
    Object.assign(state,{pub:'120',buffer:'A · 长事务',positions:[0x100,0x180,0x300],slot:'保留旧 WAL'});
    step(1,'保留','长事务挡住回收边界','下方刻度均为发布端 WAL 地址。A 仍需早期记录，B 已提交，发送位置可以继续前进。',1017);
    step(4,'消费','B 已在订阅端持久化','报表库能看到 B 的结果。发布端只能根据收到的反馈更新槽，无法直接观察订阅端磁盘。',2304,{sub:'120',worker:'已刷盘'});
    step(3,'反馈',alt?'反馈包未到达':'确认消费到 0/280',alt?'模拟反馈中断。报表库可见性不变，槽里的确认位置仍旧。':'确认点前进到 0/280。长事务 A 仍未结束，较早的 WAL 仍有用。',alt?3940:1946,{wire:alt?'反馈中断':'← 0/280',positions:[256,alt?384:640,768]});
    step(1,'候选','新的重启位置还要等待确认','假设 A 已结束，解码器找到可从 0/240 重新开始的安全点，其生效条件是确认到 0/300。候选值由解码状态决定。',1881,{buffer:'候选 0/240',wire:'待确认',positions:[256,alt?384:640,768]});
    const ready=!alt && ack>=0x300;
    const confirmed=alt?0x180:Math.max(0x280,ack);
    const reason=alt?'反馈中断，确认位置仍是 0/180。':ready?'确认到 0/300，采用候选 0/240。':
      ack<0x280?'过旧的反馈不能让确认点倒退。':'确认位置还没达到 0/300。';
    step(1,'边界',ready?'重启位置推进':'候选继续等待',reason+'拖动末次反馈，比较门槛前后相差一个字节的结果。',alt?1972:ready?1976:ack<640?1946:1972,{
      positions:[ready?576:256,confirmed,768],wire:alt?'反馈中断':'← 0/'+ack.toString(16).toUpperCase(),
      slot:ready?'边界推进':'仍保留',buffer:ready?'候选已采用':'候选 0/240'
    });
  }
  function sync() {
    Object.assign(state,{pub:alt?'120':'100',sub:'空表',worker:'d · COPY',slot:'表同步槽'});
    step(0,'快照','建立与解码起点配套的快照',alt?'更新在快照前提交。快照起点记为 10，直接读到 120。':'快照起点记为 8，读到 100。位置 8 和 10 只表示先后顺序。',1493,{wire:alt?'COPY 120':'COPY 100'});
    step(3,'复制','COPY 读完，主 apply 尚未接管',alt?'同步进程从 10 起步，主 apply 还在 8。':'COPY 期间发布端在 10 提交了更新。固定快照仍复制 100，主 apply 已读到 10，先过滤这张表。',1572,{pub:'120',sub:alt?'120':'100',worker:'f · 拷贝结束',buffer:alt?'主 8 · 同步 10':'主 10 · 同步 8'});
    step(3,'协调','把较大位置定为追赶目标','SYNCWAIT 和 CATCHUP 只存在于共享内存。此时查 pg_subscription_rel 看到的仍可为 f。',548,{worker:'CATCHUP',wire:'目标 10'});
    step(3,'追赶',alt?'已在目标处，无须重复更新':'表同步 worker 补做更新',alt?'快照已经覆盖 120，追赶阶段可以处理零行。':'表同步进程从自己的槽取得更新并应用，达到目标后写入实际完成位置。',305,{sub:'120',worker:'s · SYNCDONE',wire:alt?'零行':'U · 120',buffer:'同步到 10'});
    step(3,'交接','同步完成位置划分责任','普通主 apply 在 SYNCDONE 时比较表同步完成位置和远端事务 final_lsn。允许相等，避免遗漏恰好位于边界的提交。',481,{wire:'按位置过滤'});
    step(4,'就绪','主 apply 接管后续变更','主 apply 到达同步完成位置，将表置为 READY。此后无需每次再做交接位置判断。',479,{worker:'r · READY',buffer:'主 10',slot:'主订阅槽',wire:'正常增量'});
  }
  function stream() {
    const off=option===3, parallel=option===0;
    step(1,'积累','同一笔事务持续更新','以订单 1 为观察行。假定同一大事务还修改许多其他订单，缓存达到 logical_decoding_work_mem。',4056,{buffer:'达到阈值'});
    step(1,'释放',off?'发布端将变化写到磁盘':'提前发送未提交片段',off?'关闭 streaming 后，解码器可以把变化序列化到发布端磁盘，等待提交。':'假设插件支持流式传输且有可发送的完整变化。解码器选择事务发出片段，最终结局仍未知。',off?4086:4067,{buffer:off?'发布端 spill':'释放部分缓存',wire:off?'等待提交':'Stream Start'});
    if (!off) {
      if (option<2) step(3,'分配','尝试分配并行 worker',parallel?'条件满足，分配成功，主进程可以转发事务片段。':'本例没有可用的并行 worker，接下来走临时文件路径。',1533,{worker:parallel?'已分配':'无空闲'});
      step(3,'暂存',parallel?'并行执行，暂不可见':'订阅端写临时文件',parallel?'并行 worker 在本地事务中提前更新，其他会话仍看见 100。':'leader 将片段暂存在订阅端，提交消息到达后才回放。这里的临时文件和发布端 spill 位于不同机器。',parallel?2745:1599,{worker:parallel?'并行 · 未提交':'订阅端临时文件',wire:'U · Stream Stop'});
    }
    step(2,'提交','发布端提交大事务',off?'读取暂存的变化，按普通事务协议输出。':parallel?'收到 Stream Commit，协调并行事务按次序提交。':'收到 Stream Commit，leader 读取暂存片段并应用。',off?654:2165,{pub:'120',wire:off?'B · U · C':'Stream Commit',buffer:'空'});
    step(4,'可见','新查询读到 120','三条路径的资源消耗和执行时机不同，对外可见性都要等本地提交。',2304,{worker:'已提交',sub:'120'});
  }
  function conflict() {
    Object.assign(state,{pub:alt?'空 / 50':'100 / 50',sub:alt?'90 / 50':'空 / 50'});
    step(0,'提交','一笔事务同时改两笔订单','金额按订单 1、2 排列。发布端先把订单 2 改为 70，再'+(alt?'插入订单 1。订阅端已有相同主键。':'更新订单 1。订阅端缺少这行。'),6015,{pub:'120 / 70'});
    step(3,'写入','订单 2 已更新但未提交','订阅端先执行第一条 UPDATE，其他会话仍看到订单 2 的旧金额 50。',2745,{worker:'订单 2 → 70',wire:'U · (2,70)'});
    if (alt) step(3,'失败','主键重复，整笔事务回滚','执行器报告 insert_exists，订单 2 也回到 50。先核对冲突数据。默认重试，disable_on_error 可使订阅停用。',626,{wire:'I · (1,120)',worker:'ERROR · 回滚',slot:'等待修复'});
    else {
      step(3,'跳行','找不到订单 1','报告 update_missing 并跳过这一行，不会自动补 INSERT。',2759,{wire:'U · (1,120)',worker:'LOG · 缺行'});
      step(4,'提交','订单 2 生效，订单 1 仍缺失','进度可以继续前进。用 pg_stat_subscription_stats 和数据对账排查这种差异。',2304,{sub:'空 / 70',worker:'已提交'});
    }
  }
  function schema() {
    Object.assign(state,{pub:'2 列',sub:alt?'3 列':'2 列',worker:'表已就绪'});
    step(0,'改表','orders 增加可空列 note',alt?'订阅端已提前添加相同列。发布端也执行 ADD COLUMN，下一次 DML 会带来新的关系描述。':'假定发布全部列。发布端执行 ADD COLUMN，内置逻辑复制不会替订阅端执行这条 DDL。观察下一次 DML。',673,{pub:'3 列'});
    step(2,'映射','下一笔 UPDATE 携带新的列信息','RELATION 描述 id、amount 和 note。订阅端必须把远端列映射到已有的本地列。',673,{wire:'R · 3 列'});
    if (!alt) {
      step(3,'失败','缺少 note，应用报错','检查报错的表名和列名。先在订阅端添加兼容的可空列，再恢复回放。',262,{worker:'缺少 note',wire:'U · 120'});
      step(3,'修复','补列并重试','在订阅端执行 ALTER TABLE public.orders ADD COLUMN note text。假设 worker 重启且映射已刷新。',2584,{sub:'3 列',worker:'重试'});
    }
    step(3,'更新','映射成立，更新本地行','订阅端现在能接收三个字段。这里假定类型兼容且没有约束冲突。',2745,{worker:'未提交',wire:'U · 120'});
    step(4,'提交','结构兼容，数据继续同步','添加可空列时可以先改订阅端。删除、改名或变更类型需要单独规划兼容窗口。',2304,{worker:'已提交',wire:'C · COMMIT'});
  }
  const filter = () => filterFrames(step,...(amounts || filterCases[option]));
  const lesson={update,decode,filter,slot,sync,stream,conflict,schema}[mode];
  const workshop={wire:wireFrames,toast:toastFrames,memory:memoryFrames,flush:flushFrames,prepared:preparedFrames}[mode];
  if(practice[mode]) practiceFrames(mode,option,step);
  else if(workshop) workshop(step,option,setting);
  else if(lesson) lesson();
  else kernelFrames(mode,option,step);
  return frames;
}
