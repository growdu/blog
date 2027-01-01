'use strict';
// 由 tools/build-lab-scenes.cjs 从 scenes/ 聚合生成，请勿手改。
const scenes = {
  sample: {
    series: "L1",
    name: "采样与 top-k",
    question: "同一个随机数，截断候选以后还会选中同一个 token 吗？",
    options: [
      "全部候选",
      "top-k = 2",
      "贪心"
    ],
    control: {"label":"固定随机数 u（百分位，0 起）","min":0,"max":99,"initial":55},
    predict: "下一枚 token 是谁？",
    answers: [
      "A",
      "B",
      "C"
    ],
    hint: "先去掉候选，再用剩余权重归一化。随机数恰好落在分界时取右侧。",
    boundary: "三个 token 的 logits 为 ln 5、ln 3、ln 2，温度 1。随机分支用逆累积分布演示等价概率，不复现实际采样内核的随机序列。",
    code: [
      "weights = exp(logits)",
      "keep top k; total = sum(kept)",
      "return first cumulative > u * total"
    ],
    run: function run(n, u, step) {
      const weights=[5,3,2].slice(0,3-n), total=weights.reduce((a,b)=>a+b,0);
      const state={'候选':'A:5 B:3 C:2','权重和':10,'累计概率':'0%','选择':'待定'};
      step(0,'取指数权重','这些是相对权重，原概率依次为 50%、30%、20%。',state);
      state['候选']='ABC'.slice(0,weights.length);
      state['权重和']=total;
      step(1,'筛选候选',n===2?'贪心直接取最大值，不使用随机数。':'保留项重新分配全部概率。',state);
      let sum=0;
      for (const [i,w] of weights.entries()) {
        sum+=w;
        const hit=100*sum>u*total;
        state['累计概率']=100*sum/total+'%';
        if (hit) state['选择']='ABC'[i];
        step(2,`检查 ${'ABC'[i]}`,n===2?'最大权重唯一。':`比较累计概率和 ${u}%。`,state);
        if (hit) return state['选择'];
      }
    }
  },
  budget: {
    series: "L2",
    name: "分块预填充",
    question: "两个请求正在解码，新来的六个 prompt token 还能排进本轮吗？",
    options: [
      "允许分块",
      "整段准入"
    ],
    control: {"label":"本轮 token 预算","min":2,"max":10,"initial":5},
    predict: "新请求本轮能算多少？",
    answers: [
      "等待",
      "部分预填充",
      "整段预填充"
    ],
    hint: "先扣除运行中请求各自的一枚 token，再检查余量是否足够。",
    boundary: "两条普通 decode 加一条等待中的 prefill，序列数和 KV 块充足。只比较本轮两种准入策略，不模拟优先级或抢占。",
    code: [
      "remaining = budget",
      "schedule two decode tokens",
      "take = chunked ? min(6, remaining) : (remaining ≥ 6 ? 6 : 0)",
      "remaining -= take"
    ],
    run: function run(n, budget, step) {
      const state={'剩余预算':budget,'解码 token':0,'预填充 token':0,'尚欠 prompt':6};
      step(0,'读取本轮上限','预算单位是 token，不是请求数。',state);
      for (const id of ['A','B']) {
        state['剩余预算']--;
        state['解码 token']++;
        step(1,`为 ${id} 排入一枚 token`,'先处理运行队列。',state);
      }
      const left=state['剩余预算'], take=n && left<6?0:Math.min(6,left);
      step(2,'检查新请求',n?'只有余量足够才接纳整个 prompt。':'本轮只处理装得下的部分。',state);
      state['预填充 token']=take;
      state['尚欠 prompt']-=take;
      state['剩余预算']-=take;
      step(3,'交付本轮 batch',`新请求本轮获分 ${take} 枚 token。`,state);
      return !take?'等待':take===6?'整段预填充':'部分预填充';
    }
  },
  batch: {
    series: "L2",
    name: "连续批处理",
    question: "短请求完成后，队尾请求什么时候能进场？",
    options: [
      "固定批次",
      "连续补位"
    ],
    control: {"label":"请求 A 的解码步数","min":1,"max":7,"initial":5},
    predict: "C 能否在 A 结束前开始解码？",
    answers: [
      "能",
      "不能"
    ],
    hint: "每轮开始时检查空位。固定批次要等同批所有请求结束。",
    boundary: "两个槽位，按 A、B、C 排队，B 需要两步，C 需要三步。假设都已预填充，每步各生成一枚 token，忽略抢占与变长步骤耗时。",
    code: [
      "queue = [A,B,C]",
      "if continuous or empty: fill slots",
      "decode one token each",
      "remove finished requests"
    ],
    run: function run(n, a, step) {
      const queue=['A','B','C'], left={A:a,B:2,C:3};
      let active=[], round=0, firstC=0;
      const snapshot=(line,title,reason)=>step(line,title,reason,{'轮次':round,'运行':active.join('、')||'无','等待':queue.join('、')||'无','剩余 A/B/C':Object.values(left).join(' / '),'C 首轮':firstC||'尚未开始'});
      snapshot(0,'准备三个请求','开始时只有两个可用槽位。');
      while (queue.length || active.length) {
        round++;
        if (n || !active.length) while (queue.length && active.length<2) active.push(queue.shift());
        if (active.includes('C') && !firstC) firstC=round;
        snapshot(1,'确定本轮成员',n?'允许替换已完成的请求。':'上一批全部退出才组新批。');
        for (const id of active) left[id]--;
        snapshot(2,'执行一轮解码','每个运行中的序列各走一步。');
        if (active.some(id=>!left[id])) {
          active=active.filter(id=>left[id]);
          snapshot(3,'回收完成请求的槽位','下一轮才能使用刚空出的槽位。');
        }
      }
      return firstC<=a?'能':'不能';
    }
  },
  kv: {
    series: "L3",
    name: "KV 块预算",
    question: "同样是 32 层，改成 GQA 后能同时放下几条 1025 token 的序列？",
    options: [
      "MHA：32 个 KV 头",
      "GQA：8 个 KV 头"
    ],
    control: {"label":"可用 KV 池（MiB）","min":128,"max":1024,"step":16,"initial":512},
    predict: "至少能放两条完整序列吗？",
    answers: [
      "能",
      "不能"
    ],
    hint: "K 和 V 各一份，按 KV 头数而非查询头数算。每条序列单独按块向上取整。",
    boundary: "单卡全注意力，32 层，头维 128，FP16，每块 16 个位置。只算 KV 数据，已扣除非 KV 开销，不含分片、前缀共享和保留水位。",
    code: [
      "tokenKiB = 2 * layers * kvHeads * dim * 2 / 1024",
      "blockMiB = tokenKiB * 16 / 1024",
      "blocks = floor(pool / blockMiB)",
      "capacity = floor(blocks / ceil(1025 / 16))"
    ],
    run: function run(n, pool, step) {
      const token=2*32*(n?8:32)*128*2/1024, block=token*16/1024;
      const state={'每 token KiB':token,'每块 MiB':'待算','可用块':'待算','完整序列数':'待算'};
      step(0,'逐层累计 K 与 V','每个头每层都保存两组 128 维向量。',state);
      state['每块 MiB']=block;
      step(1,'换算整块占用','每个物理块容纳 16 个 token。',state);
      state['可用块']=Math.floor(pool/block);
      step(2,'计算池容量','只能分配完整块。',state);
      state['完整序列数']=Math.floor(state['可用块']/Math.ceil(1025/16));
      step(3,'检查并发上限','第 1025 枚 token 让每条请求多占一块，共需 65 块。',state);
      return state['完整序列数']>=2?'能':'不能';
    }
  },
  prefix: {
    series: "L3",
    name: "前缀缓存",
    question: "输入与缓存完全一样，为什么还要重算最后一整块？",
    options: [
      "已有全部前缀",
      "第二块未命中",
      "首块未命中"
    ],
    control: {"label":"输入长度（token）","min":1,"max":16,"initial":12},
    predict: "本次至少要重算多少？",
    answers: [
      "不足一块",
      "恰好一块",
      "多于一块"
    ],
    hint: "先保留末尾 token 以取 logits，再从头逐块匹配，遇到缺口就停。",
    boundary: "块长和哈希粒度均为 4，普通全注意力，不含滑窗和推测解码。未命中表示该物理块已不在缓存中。",
    code: [
      "limit = floor((length−1) / 4)",
      "for i in range(limit):",
      "  if miss(i): break",
      "  hit += 4",
      "compute = length − hit"
    ],
    run: function run(n, length, step) {
      const limit=Math.floor((length-1)/4), miss=[-1,1,0][n];
      const state={'可查整块':limit,'检查块号':'未开始','命中 token':0,'本次计算':'待算'};
      step(0,'保留最后一个位置','即使缓存齐全，也要在本轮获得采样用的 logits。',state);
      for (let i=0;i<limit;i++) {
        state['检查块号']=i;
        step(1,'按前缀顺序检查','块号从 0 开始。',state);
        if (i===miss) { step(2,'停止查找','后面的块不能跨过缺口单独复用。',state); break; }
        state['命中 token']+=4;
        step(3,'复用命中块','当前连续前缀增加四个位置。',state);
      }
      const work=length-state['命中 token'];
      state['本次计算']=work;
      step(4,'计算剩余工作量','命中量只能是块长的整数倍。',state);
      return work<4?'不足一块':work===4?'恰好一块':'多于一块';
    }
  },
  slot: {
    series: "L4",
    name: "Attention 槽映射",
    question: "序列位置加一，写入 KV 的物理地址也只加一吗？",
    options: [
      "连续块表 [2,3,4]",
      "离散块表 [2,5,1]"
    ],
    control: {"label":"新 token 的逻辑位置（从 0 起）","min":1,"max":11,"initial":4},
    predict: "与前一枚相比，物理槽号怎样变化？",
    answers: [
      "加一",
      "向前跳过多个槽",
      "减小"
    ],
    hint: "先在逻辑空间做商和余数，用商查表，余数仍然是块内偏移。",
    boundary: "块长 4，三块都已分配，槽号按 token 计，不涉及单个头内部的字节布局。",
    code: [
      "load block_table",
      "logical, offset = divmod(pos, 4)",
      "physical = table[logical]",
      "slot = physical * 4 + offset"
    ],
    run: function run(n, pos, step) {
      const table=n?[2,5,1]:[2,3,4];
      const state={'位置':'待算','逻辑块 / 偏移':'待算','物理块':'待查','物理槽':'待算'};
      step(0,'读取块表',`物理块号依次为 ${table.join('、')}。`,state);
      const slots=[];
      for (const p of [pos-1,pos]) {
        const logical=Math.floor(p/4), offset=p%4;
        state['位置']=p;
        state['物理块']='待查';
        state['物理槽']='待算';
        state['逻辑块 / 偏移']=`${logical} / ${offset}`;
        step(1,'拆分逻辑位置','每隔四个位置切换逻辑块。',state);
        state['物理块']=table[logical];
        step(2,'按逻辑块查表','相邻逻辑块不要求相邻物理块。',state);
        state['物理槽']=table[logical]*4+offset;
        slots.push(state['物理槽']);
        step(3,'得到写入槽号',slots.length===1?'物理块起点加块内偏移。':`从槽 ${slots[0]} 到槽 ${slots[1]}，变化量为 ${slots[1]-slots[0]}。`,state);
      }
      const delta=slots[1]-slots[0];
      return delta===1?'加一':delta>1?'向前跳过多个槽':'减小';
    }
  },
  parallel: {
    series: "L5",
    name: "TP 头切分",
    question: "张量并行度超过 KV 头数后，每卡 KV 还会继续变小吗？",
    options: [
      "8 个 KV 头",
      "2 个 KV 头"
    ],
    control: {"label":"张量并行度 TP","min":1,"max":8,"initial":4},
    predict: "这组头如何放到各 rank？",
    answers: [
      "均分",
      "复制 KV 头",
      "不能等分"
    ],
    hint: "32 个查询头必须整分；KV 头够多就分片，不够时按整数倍复制。",
    boundary: "采用常见 QKV 并行线性层的等分规则，假设 32 个查询头。每个 rank 至少持有一个 KV 头，不含不均匀分片。",
    code: [
      "require 32 % TP == 0",
      "if KV ≥ TP: require KV % TP == 0",
      "else: require TP % KV == 0",
      "localKV = max(1, KV / TP)"
    ],
    run: function run(n, tp, step) {
      const kv=n?2:8, state={'TP':tp,'本地查询头':'待算','本地 KV 头':'待算','全组 KV 头副本总数':'待算'};
      step(0,'检查查询头',`32 个头要分给 ${tp} 个 rank。`,state);
      if (32%tp) {
        state['本地查询头']='无法整分';
        step(0,'停止初始化','该并行度不满足查询头约束。',state);
        return '不能等分';
      }
      state['本地查询头']=32/tp;
      const replicate=kv<tp;
      step(replicate?2:1,'选择 KV 分布',replicate?`每个 KV 头供 ${tp/kv} 个 rank 使用。`:'各 rank 领取不同 KV 头。',state);
      state['本地 KV 头']=Math.max(1,kv/tp);
      state['全组 KV 头副本总数']=state['本地 KV 头']*tp;
      step(3,'汇总物理份数','查询头继续减少时，本地 KV 头数可能已到下限。',state);
      return replicate?'复制 KV 头':'均分';
    }
  },
  latency: {
    series: "L6",
    name: "首 token 与解码延迟",
    question: "总耗时相近，先排查排队还是逐 token 解码？",
    options: [
      "排队 80 ms，解码间隔 5 ms",
      "排队 20 ms，解码间隔 20 ms"
    ],
    control: {"label":"输出 token 数","min":1,"max":16,"initial":6},
    predict: "总耗时里哪段更长？",
    answers: [
      "首 token 之前",
      "后续解码",
      "一样长"
    ],
    hint: "第一枚由预填充产出，后续间隔只有输出长度减一份。",
    boundary: "首 token 时间含排队与固定 20 ms 预填充，忽略网络与流式缓冲。单枚输出没有可计算的平均解码间隔。",
    code: [
      "time = queue",
      "TTFT = time + prefill",
      "tail = (tokens−1) * interval",
      "total = TTFT + tail"
    ],
    run: function run(n, length, step) {
      const queue=n?20:80, ttft=queue+20, tail=(length-1)*(n?20:5);
      const state={'排队 ms':queue,'首 token ms':'待测','后续解码 ms':0,'总耗时 ms':'待测'};
      step(0,'进入引擎','排队结束后才能计算 prompt。',state);
      state['首 token ms']=ttft;
      step(1,'产出首枚','预填充结束时已经有第一枚输出。',state);
      state['后续解码 ms']=tail;
      step(2,'累加后续间隔',`首枚之后还有 ${length-1} 个间隔。`,state);
      state['总耗时 ms']=ttft+tail;
      step(3,'核对端到端时间',length===1?'只有一枚输出，不能用零个间隔做除数。':`平均间隔 ${tail/(length-1)} ms。`,state);
      return ttft>tail?'首 token 之前':ttft<tail?'后续解码':'一样长';
    }
  }
};
if (typeof module !== 'undefined') module.exports = scenes;
else mountSystemsLab('vllm', scenes);
