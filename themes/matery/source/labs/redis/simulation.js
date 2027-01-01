'use strict';
// 由 tools/build-lab-scenes.cjs 从 scenes/ 聚合生成，请勿手改。
const scenes = {
  config: {
    series: "L1",
    name: "配置覆盖",
    question: "配置文件里的端口和启动参数冲突，监听哪个端口？",
    options: [
      "只读配置文件",
      "再传 --port 6381",
      "传入非法端口"
    ],
    predict: "启动结果是什么？",
    answers: [
      "6380",
      "6381",
      "配置报错"
    ],
    hint: "启动参数作为后续配置处理，非法值不会静默退回旧值。",
    boundary: "只演示一次普通启动的 port 指令，假设端口空闲且无其他配置。",
    code: [
      "port = 6379",
      "apply(file.port)",
      "validate(cli.port); apply(cli.port)",
      "listen(port)"
    ],
    run: function run(n, value, step) {
      const state = {'来源':'默认值','端口':6379,'监听':'尚未开始'};
      step(0,'装载默认值','此时尚未绑定套接字。',state);
      Object.assign(state,{'来源':'配置文件','端口':6380});
      step(1,'读取 port 6380','先读配置文件，再处理命令行。',state);
      if (n) {
        const port = n===1 ? 6381 : 70000;
        state['来源'] = `--port ${port}`;
        if (port > 65535) {
          state['监听'] = '配置报错';
          step(2,'参数越界','启动失败，6380 也没有开始监听。',state);
          return '配置报错';
        }
        state['端口'] = port;
        step(2,'应用命令行参数','同一指令的后一次赋值生效。',state);
      }
      state['监听'] = `:${state['端口']}`;
      step(3,'开始监听','现在才能用对应的端口连接。',state);
      return String(state['端口']);
    }
  },
  sds: {
    series: "L2",
    name: "SDS 追加",
    question: "还剩 4 字节空间，追加第 5 字节会申请多少容量？",
    options: [
      "原长 12 B",
      "原长 1 MiB − 8 B"
    ],
    control: {"label":"追加字节数","min":1,"max":16,"initial":5},
    predict: "哪种容量策略生效？",
    answers: [
      "原地追加",
      "需求翻倍",
      "需求加 1 MiB"
    ],
    hint: "剩余空间足够时不扩容；否则按新长度而非旧容量选策略。",
    boundary: "演示 SDS 贪心预分配的请求值，不含头部、结束符、分配器取整。",
    code: [
      "need = len + append",
      "if need > alloc:",
      "  alloc = need < 1 MiB ? 2*need : need + 1 MiB",
      "len = need"
    ],
    run: function run(n, add, step) {
      const mb = 1024*1024, len = n ? mb-8 : 12, need = len+add;
      let cap = len+4;
      const show = (line,title,why,size=len) => step(line,title,why,{'长度 B':size,'容量 B':cap,'剩余 B':cap-size,'需求 B':need});
      show(0,'计算新长度','已有空间可容纳四个新字节。');
      const grow = need>cap;
      show(1,'比较需求与容量',grow?'原容量不足。':'不需要申请额外空间。');
      const answer = !grow?'原地追加':need<mb?'需求翻倍':'需求加 1 MiB';
      if (grow) {
        cap = need<mb ? 2*need : need+mb;
        show(2,'预留容量',answer+'，此时尚未写入新字节。');
      }
      show(3,'追加完成','长度只增加实际写入的字节数。',need);
      return answer;
    }
  },
  rehash: {
    series: "L3",
    name: "渐进式 rehash",
    question: "搬过一部分桶之后，要去哪里找一个键？",
    options: [
      "查 A",
      "查 B",
      "查不存在的 E"
    ],
    control: {"label":"本轮迁移的桶数","min":1,"max":4,"initial":2},
    predict: "哪张表能找到目标键？",
    answers: [
      "旧表",
      "新表",
      "都没有"
    ],
    hint: "比较键的旧桶号和迁移游标。旧桶已空时可以跳过旧表。",
    boundary: "示例指定哈希值 A=4、B=3、C=1、D=2、E=7。按低位分桶，忽略实际桶布局和查找触发的额外迁移。",
    code: [
      "old[hash & 3] → new[hash & 7]",
      "move bucket; cursor++",
      "if oldIndex ≥ cursor: probe old",
      "if not found: probe new"
    ],
    run: function run(n, count, step) {
      const hash = {A:4,B:3,C:1,D:2,E:7};
      const target = ['A','B','E'][n];
      const old = ['A','C','D','B'], next = Array(8).fill('·');
      let cursor = 0;
      const show = (line,what,why,result='未查找') => step(line,what,why,{
        '旧表 0–3':old.join(' '),'新表 0–7':next.join(' '),'游标':cursor,['查找 '+target]:result
      });
      show(0,'分配新表','哈希值不变，但掩码从 3 变成 7。A 的新桶号不再是 0。');
      while (cursor < count) {
        const key = old[cursor], dest = hash[key]&7;
        next[dest] = key;
        old[cursor++] = '·';
        show(1,`搬走 ${key}`,`旧桶 ${cursor-1} 已清空，${key} 现在位于新桶 ${dest}。`);
      }
      const idx = hash[target]&3;
      if (idx >= cursor) {
        const found = old[idx] === target;
        show(2,`检查旧桶 ${idx}`,found?'命中后不用再查新表。':'即使桶号相同也要比较键。',found?'旧表':'未命中');
        if (found) return '旧表';
      }
      const answer = next[hash[target]&7] === target ? '新表' : '都没有';
      show(3,'检查新表',idx < cursor?'旧桶已经迁走，直接按新掩码定位。':'旧表未命中，再查新桶。',answer);
      return answer;
    }
  },
  encoding: {
    series: "L3",
    name: "Hash 编码转换",
    question: "只有一个新字段，为什么整个 Hash 换了编码？",
    options: [
      "已有 511 对",
      "已有 512 对"
    ],
    control: {"label":"新值字节数","min":60,"max":68,"initial":64},
    predict: "新增后用什么编码？",
    answers: [
      "listpack",
      "hashtable"
    ],
    hint: "字段数量和单值长度任一越界就足够。",
    boundary: "示例仅新增一对短字段名和字符串值，不含字段过期，假定 listpack 总体大小安全。",
    code: [
      "fields += 1",
      "tooLong = bytes > 64",
      "if fields > 512 || tooLong: convert()"
    ],
    run: function run(n, bytes, step) {
      const fields = 512+n, state = {'预计字段数':fields,'单值字节':bytes,'编码':'listpack'};
      step(0,'检查新增字段','更新已有字段和新增不同，这里一定多一对。',state);
      const long = bytes>64;
      step(1,'先看值长度',long?'超过 64 字节。':'恰好 64 字节也可用紧凑编码。',state);
      if (long || fields>512) state['编码']='hashtable';
      step(2,'判定最终编码',fields>512?'字段数已越界。':'数量未超限，结果由长度决定。',state);
      return state['编码'];
    }
  },
  command: {
    series: "L4",
    name: "命令执行",
    question: "INCR 到了服务端，计数器一定会增加吗？",
    options: [
      "正常执行",
      "参数缺失",
      "ACL 拒绝",
      "值不是整数"
    ],
    predict: "在哪一步结束？",
    answers: [
      "参数检查",
      "权限检查",
      "整数解析",
      "写入成功"
    ],
    hint: "通过命令分派检查之后，命令实现仍然可能拒绝数据。",
    boundary: "单机、已认证、非事务，只跟踪一条 INCR 的参数、权限、数值和传播资格。",
    code: [
      "lookup(INCR)",
      "check argc",
      "check ACL",
      "parse integer",
      "save(value+1); dirty++"
    ],
    run: function run(n, value, step) {
      const state = {'请求':n===1?'INCR':'INCR hits','hits':n===3?'abc':7,'dirty 增量':0};
      step(0,'找到命令实现','查到命令不等于已经修改键。',state);
      for (const [i,name] of ['参数检查','权限检查','整数解析'].entries()) {
        const fail = n===i+1;
        step(i+1,name,fail?['缺少键名。','此用户不能执行 INCR。','abc 不是整数。'][i]:'通过，进入下一步。',state);
        if (fail) return name;
      }
      state.hits++; state['dirty 增量']++;
      step(4,'写入计数器','键发生变化，可进入后续传播处理。',state);
      return '写入成功';
    }
  },
  events: {
    series: "L5",
    name: "事件循环",
    question: "定时任务到期了，为什么还要等客户端？",
    options: [
      "仅 A 就绪",
      "A、B 均就绪",
      "没有文件事件"
    ],
    control: {"label":"A 回调耗时（ms）","min":1,"max":12,"initial":4},
    predict: "定时任务能按时开始吗？",
    answers: [
      "按时",
      "延迟"
    ],
    hint: "检查定时事件前，会先完成这一批文件回调。",
    boundary: "单线程简化时钟，A、B 按此顺序就绪，B 耗时 3 ms。假定无其他回调或调度开销，定时器在 5 ms 到期。",
    code: [
      "poll(until = 5)",
      "for ready client: run callback",
      "if now < 5: wait next poll",
      "process time event"
    ],
    run: function run(n, cost, step) {
      const ready = [['A'],['A','B'],[]][n];
      let now = ready.length?0:5;
      const show = (line,title,why) => step(line,title,why,{'时间 ms':now,'本批待处理':ready.join('、')||'无','定时器到期 ms':5,'超期 ms':Math.max(0,now-5)});
      show(0,'轮询返回',ready.length?'有文件事件，立即处理。':'没有客户端就绪，等到定时器超时。');
      while (ready.length) {
        const client = ready.shift();
        now += client==='A'?cost:3;
        show(1,`处理 ${client}`,'到期的定时任务不会抢占正在运行的回调。');
      }
      if (now<5) { now=5; show(2,'下一轮等待','这一轮定时器还未到期。'); }
      show(3,'运行定时任务',`实际开始时间比目标晚 ${now-5} ms。`);
      return now>5?'延迟':'按时';
    }
  },
  persistence: {
    series: "L6",
    name: "RDB 与 AOF",
    question: "写入已经返回，整机掉电后还能读到新值吗？",
    options: [
      "仅旧 RDB",
      "AOF always",
      "AOF everysec · 同步前",
      "AOF everysec · 同步后"
    ],
    predict: "从现有持久化文件恢复，值是多少？",
    answers: [
      "10",
      "11"
    ],
    hint: "区分写入系统缓存、完成同步和应用收到回复。",
    boundary: "只考虑成功写入和一次掉电，假定未同步的尾部全部丢失。真实系统也可能保留部分尚未显式同步的写入。",
    code: [
      "load initial value",
      "SET k 11",
      "if AOF: write()",
      "fsync completed",
      "recover from durable image"
    ],
    run: function run(n, value, step) {
      const state = {'内存值':10,'已写 AOF':n?10:'关闭','已持久化值':10};
      step(0,'已有持久化基线','初始文件可以恢复出 10。',state);
      state['内存值']=11;
      step(1,'执行 SET','此时客户端读到的是内存里的新值。',state);
      if (n) {
        state['已写 AOF']=11;
        step(2,'写入操作系统缓存','write 返回不等于设备已经持久保存。',state);
        if (n!==2) {
          state['已持久化值']=11;
          step(3,'同步完成',n===1?'always 在本次回复前同步。':'后台同步已经覆盖这次写入。',state);
        }
      }
      state['内存值']=state['已持久化值'];
      if (n) state['已写 AOF']=state['内存值'];
      step(4,'收到回复后掉电，重启恢复',n?'只读取保留下来的 AOF 内容。':'上一次 RDB 之后没有新快照。',state);
      return String(state['内存值']);
    }
  },
  psync: {
    series: "L6",
    name: "PSYNC 续传",
    question: "只差一个字节，为什么要重新传整份数据？",
    options: [
      "当前 ID",
      "上任 ID",
      "无关 ID",
      "无积压缓冲区"
    ],
    control: {"label":"副本已处理到的偏移","min":97,"max":111,"initial":99},
    predict: "主节点会怎样回复？",
    answers: [
      "CONTINUE",
      "FULLRESYNC"
    ],
    hint: "请求从已处理位置加一开始。上任 ID 还受第二复制 ID 截止位置约束。",
    boundary: "积压数据为字节 100–109，上任 ID 允许请求到 105。假设已完成握手且主节点可提供全量同步。",
    code: [
      "request = processed + 1",
      "valid = current || (previous && request ≤ 105)",
      "available = backlog && 100 ≤ request ≤ 110",
      "valid && available ? CONTINUE : FULLRESYNC"
    ],
    run: function run(n, processed, step) {
      const request = processed+1, valid = n===0 || n===3 || (n===1 && request<=105);
      const available = n!==3 && request>=100 && request<=110;
      const view = {'请求偏移':request,'复制 ID':'待核验','可请求范围':'待检查','回复':'等待'};
      step(0,'副本申请下一字节',`已处理 ${processed}，不需要重传这一字节。`,view);
      view['复制 ID'] = valid?'匹配':'不匹配';
      step(1,'核对复制历史',n===1?'上任 ID 只覆盖分叉前的共同历史。':'偏移相同并不能证明复制历史相同。',view);
      if (valid) {
        view['可请求范围'] = n===3?'无':'100 … 110';
        step(2,'检查积压缓冲区','请求 110 表示已经追平，仍可接续。',view);
      }
      const answer = valid && available?'CONTINUE':'FULLRESYNC';
      view['回复'] = answer;
      step(3,'决定同步方式',answer==='CONTINUE'?`需要补发 ${110-request} 字节。`:'无法从指定历史和位置续传，改走全量同步。',view);
      return answer;
    }
  },
  cluster: {
    series: "L7",
    name: "槽迁移",
    question: "请求仍发给 A，要永久改写槽位表吗？",
    options: [
      "迁移中，键仍在 A",
      "迁移中，键已到 B",
      "B 已接管"
    ],
    predict: "A 的响应是什么？",
    answers: [
      "本地处理",
      "ASK",
      "MOVED"
    ],
    hint: "ASK 只重试一次，MOVED 表示负责该槽的节点已经变化。",
    boundary: "经典单键 GET，忽略多键请求和原子迁移模式。此处假设没有其他配置变化。",
    code: [
      "read cached owner",
      "if owner != A: MOVED",
      "else if migrating && missing: ASK",
      "retry or read locally"
    ],
    run: function run(n, value, step) {
      const state = {'客户端槽表':'A','当前槽主':n===2?'B':'A','键所在节点':n?'B':'A','响应':'等待'};
      step(0,'按本地槽表发给 A','客户端还不知道这次迁移。',state);
      state['响应']=n===2?'MOVED':n?'ASK':'本地处理';
      step(n===2?1:2,'检查槽主与键位置',n===2?'A 已不负责该槽。':'迁移期间要看这个键是否仍在源节点。',state);
      if (n===2) state['客户端槽表']='B';
      step(3,'完成本次读取',n===1?'向 B 发送 ASKING，再重试 GET；保留槽表。':n?'更新映射后重试 B。':'A 直接返回数据。',state);
      return state['响应'];
    }
  },
  sentinel: {
    series: "L7",
    name: "Sentinel 选举",
    question: "已经客观下线，为什么仍不能切换？",
    options: [
      "quorum = 2",
      "quorum = 4"
    ],
    control: {"label":"同意下线且投给本候选者的 Sentinel 数","min":1,"max":5,"initial":2},
    predict: "候选者可以启动故障转移吗？",
    answers: [
      "仅主观下线",
      "客观下线但票不足",
      "可以切换"
    ],
    hint: "客观下线看 quorum，选举还需要全部已知 Sentinel 的多数票。",
    boundary: "共五个 Sentinel，含当前节点。假定本轮报告下线者都投给同一候选者，存在合格副本，不模拟后续提升是否成功。",
    code: [
      "mark SDOWN",
      "odown = reports ≥ quorum",
      "leader = votes ≥ max(quorum, 3)"
    ],
    run: function run(n, votes, step) {
      const quorum = n?4:2;
      const state = {'下线报告':votes,'quorum':quorum,'所需选票':Math.max(3,quorum),'状态':'SDOWN'};
      step(0,'本地判定超时','一个节点的判断不足以直接提升副本。',state);
      if (votes>=quorum) state['状态']='ODOWN';
      step(1,'汇总下线报告',votes>=quorum?'达到客观下线阈值。':'没有达到 quorum。',state);
      if (votes<quorum) return '仅主观下线';
      const ok = votes>=state['所需选票'];
      state['状态']=ok?'取得授权':'等待选票';
      step(2,'检查选举授权','五个节点的多数是三个，quorum 更高时还须达到 quorum。',state);
      return ok?'可以切换':'客观下线但票不足';
    }
  },
  slowlog: {
    series: "L8",
    name: "慢日志",
    question: "客户端等了很久，SLOWLOG 一定有记录吗？",
    options: [
      "慢在传输",
      "慢在命令",
      "关闭记录"
    ],
    control: {"label":"命令耗时阈值（μs）","min":500,"max":2000,"step":100,"initial":1000},
    predict: "这次会记入慢日志吗？",
    answers: [
      "记录",
      "不记录"
    ],
    hint: "命令执行达到阈值才入列，传输时间不计入。负阈值禁用记录。",
    boundary: "单条可记录命令，慢日志容量非零。端到端耗时用传输与执行两项相加，不模拟排队。",
    code: [
      "total = network + execution",
      "threshold = enabled ? setting : -1",
      "log if threshold ≥ 0 && execution ≥ threshold"
    ],
    run: function run(n, limit, step) {
      const execution = n?1500:300, threshold = n===2?-1:limit;
      const state = {'总耗时 μs':5000,'传输 μs':5000-execution,'执行 μs':execution,'阈值 μs':threshold,'慢日志':'待定'};
      step(0,'分解耗时','两个客户端都等了 5 ms，但服务器忙碌的时间不同。',state);
      step(1,'读取阈值',n===2?'配置为 -1 时忽略滑块。':'只拿执行时间与阈值比较。',state);
      state['慢日志']=threshold>=0 && execution>=threshold?'记录':'不记录';
      step(2,'检查记录条件','查不到慢日志不能排除传输延迟。',state);
      return state['慢日志'];
    }
  }
};
if (typeof module !== 'undefined') module.exports = scenes;
else mountSystemsLab('redis', scenes);
