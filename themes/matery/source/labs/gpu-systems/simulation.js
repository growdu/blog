'use strict';
// 由 tools/build-lab-scenes.cjs 从 scenes/ 聚合生成，请勿手改。
const scenes = {
  warp: {
    series: "L1",
    name: "warp 分支",
    question: "同样数量的线程做重活，分到几个 warp 有区别吗？",
    options: [
      "重活排在前面",
      "两个 warp 交替分配重活"
    ],
    control: {"label":"64 个线程中做重活的个数","min":0,"max":64,"initial":32},
    predict: "有几个 warp 同时含两条路径？",
    answers: [
      "0",
      "1",
      "2"
    ],
    hint: "逐个检查 32 个 lane 的条件，不要只数整个 block。",
    boundary: "两个满 warp，各有两条互斥的非空路径。只数路径和活跃 lane，不推断编译器谓词化或硬件耗时。",
    code: [
      "split block into two warps",
      "mask = heavy(lane, warp)",
      "paths += any(mask) + any(!mask)"
    ],
    run: function run(n, count, step) {
      const state = {'重活线程':count,'warp 0 重 / 轻':'待分配','warp 1 重 / 轻':'待分配','路径总数':0};
      step(0,'按线程号分组','0–31 和 32–63 各组成一个 warp。',state);
      for (let w=0;w<2;w++) {
        let heavy=0;
        for (let lane=0;lane<32;lane++) if ((n ? lane*2+w : w*32+lane)<count) heavy++;
        state[`warp ${w} 重 / 轻`]=`${heavy} / ${32-heavy}`;
        step(1,`检查 warp ${w}`,n?'按 0、32、1、33 … 的顺序分配重活。':'从编号最小的线程开始连续分配。',state);
        const mixed=heavy>0 && heavy<32;
        state['路径总数']+=mixed?2:1;
        step(2,'统计非空路径',mixed?'两组 lane 各走一条路径。':'整个 warp 只走一条路径。',state);
      }
      return String(state['路径总数']-2);
    }
  },
  index: {
    series: "L2",
    name: "CUDA 索引",
    question: "向量加最后一个 block 里，哪些线程可以写回？",
    options: [
      "每块 4 线程",
      "每块 8 线程",
      "每块 8 线程，漏掉保护"
    ],
    control: {"label":"向量长度 n","min":1,"max":24,"initial":18},
    predict: "末块的写入会怎样？",
    answers: [
      "全部有效",
      "部分跳过",
      "越界"
    ],
    hint: "最大有效下标是 n−1；启动线程数向上取整，访问必须再检查。",
    boundary: "沿用文中向量加的一维网格，每线程一个元素。未保护时只统计非法访问意图，不执行越界写。",
    code: [
      "blocks = ceil(n / threads)",
      "i = blockIdx.x * threads + threadIdx.x",
      "if guarded && i ≥ n: skip",
      "C[i] = A[i] + B[i]"
    ],
    run: function run(n, size, step) {
      const width=n?8:4, blocks=Math.ceil(size/width), start=(blocks-1)*width;
      const state = {'块数':blocks,'末块下标':'待算','跳过线程':0,'越界线程':0,'有效写入':0};
      step(0,'向上取整',`共启动 ${blocks*width} 个线程，前 ${start} 个下标都有效。`,state);
      state['末块下标']=`${start} … ${start+width-1}`;
      step(1,'展开末块线程号',`blockIdx.x = ${blocks-1}，块内线程号从 0 开始。`,state);
      const extra=blocks*width-size;
      if (n!==2) state['跳过线程']=extra;
      step(2,'检查写入条件',n===2?'本分支没有边界保护。':`下标从 ${size} 起的线程返回。`,state);
      state['有效写入']=size-start;
      state['越界线程']=extra-state['跳过线程'];
      step(3,'核对末块写入','恰好整除时，即使忘了保护也不一定暴露问题。',state);
      return state['越界线程']?'越界':extra?'部分跳过':'全部有效';
    }
  },
  sectors: {
    series: "L3",
    name: "合并访存",
    question: "一个 warp 只读 128 B，为什么会碰到第五个扇区？",
    options: [
      "连续读取",
      "步长 2 个元素",
      "步长 8 个元素"
    ],
    control: {"label":"相对对齐地址的偏移（float 个数）","min":0,"max":8,"initial":1},
    predict: "总共触及多少个 32 B 扇区？",
    answers: [
      "4",
      "5",
      "8",
      "9",
      "32"
    ],
    hint: "用字节地址整除 32，再对扇区编号去重。",
    boundary: "基址按 32 B 对齐，32 个 lane 各读一个对齐的 float。只统计单次访存指令覆盖的扇区，不计缓存命中和实际 DRAM 流量。",
    code: [
      "base = offset * 4",
      "addr = base + lane * stride * 4",
      "sectors.add(floor(addr / 32))",
      "bytes = sectors.size * 32"
    ],
    run: function run(n, offset, step) {
      const stride=[1,2,8][n], sectors=new Set();
      const state={'起点 B':offset*4,'地址范围 B':'待算','扇区数':0,'覆盖字节':0};
      step(0,'定位首地址',`相邻 lane 的地址相差 ${stride*4} B。`,state);
      for (let start=0;start<32;start+=8) {
        const first=(offset+start*stride)*4;
        state['地址范围 B']=`${first} … ${first+7*stride*4+3}`;
        step(1,`查看 lane ${start}–${start+7}`,'每八个 lane 展示一次，中间可能有未读的空隙。',state);
        for (let j=0;j<8;j++) sectors.add(Math.floor((first+j*stride*4)/32));
        state['扇区数']=sectors.size;
        step(2,'合并相同编号','整个 warp 共用这份扇区集合。',state);
      }
      state['覆盖字节']=32*sectors.size;
      step(3,'核对有效载荷',`实际请求 128 B，占扇区覆盖量的 ${(400/sectors.size).toFixed(1)}%。`,state);
      return String(sectors.size);
    }
  },
  tile: {
    series: "L3",
    name: "矩阵分块",
    question: "算同一个输出块，把输入搬进共享内存能少读多少次？",
    options: [
      "每个输出独立读",
      "块内协作加载"
    ],
    control: {"label":"6 × 6 矩阵的方形 tile 边长","min":1,"max":3,"initial":2},
    predict: "相对独立读取，全局读元素数降到多少？",
    answers: [
      "不变",
      "一半",
      "三分之一"
    ],
    hint: "在一个输出块内，每个 A 元素供同一行复用，每个 B 元素供同一列复用。",
    boundary: "沿用文中 6 × 6 矩阵左上角输出块。A[i,k]=k+1，B[k,j]=k+1。只数显式全局读元素，不含缓存、写回、同步开销。",
    code: [
      "C = zeros(T,T)",
      "load A and B for next T values of k",
      "C[i,j] += sum(A[i,k] * B[k,j])",
      "compare reads with 2 * T² * 6"
    ],
    run: function run(n, t, step) {
      const state={'输出元素数':t*t,'全局读元素':0,'C[0,0]':0,'独立读取基线':12*t*t};
      step(0,'清零累加器','每个输出都需要跨越六个 k。',state);
      for (let base=0;base<6;base+=t) {
        state['全局读元素']+=2*t*t*(n?1:t);
        step(1,`读入 k = ${base} … ${base+t-1}`,n?'两个输入块各读一次。':'每个输出都读两条长度为 T 的向量。',state);
        for (let k=base;k<base+t;k++) state['C[0,0]']+=(k+1)**2;
        step(2,'乘加并保留部分和','分块只改变数据复用方式，乘加项没有减少。',state);
      }
      const ratio=state['独立读取基线']/state['全局读元素'];
      step(3,'比较同一输出区域',`独立读取的元素数是当前的 ${ratio} 倍。`,state);
      return ['不变','一半','三分之一'][ratio-1];
    }
  },
  zero: {
    series: "L4",
    name: "训练显存分片",
    question: "四卡训练时，只切 Adam 状态能把单卡静态占用压到 24 GB 吗？",
    options: [
      "DDP",
      "ZeRO-1",
      "ZeRO-2",
      "ZeRO-3"
    ],
    control: {"label":"参数量（十亿）","min":1,"max":10,"initial":4},
    predict: "单卡静态占用相对 24 GB 怎么样？",
    answers: [
      "低于预算",
      "刚好用尽",
      "超过预算"
    ],
    hint: "从优化器状态开始切，之后依次切梯度和参数。",
    boundary: "四等分，十进制 GB；半精度参数和梯度各 2 B，Adam 含主权重共 12 B。忽略激活、临时聚合与通信，静态装得下不保证可训练。",
    code: [
      "perRank = 0",
      "add weights / (stage ≥ 3 ? 4 : 1)",
      "add grads / (stage ≥ 2 ? 4 : 1)",
      "add Adam / (stage ≥ 1 ? 4 : 1)"
    ],
    run: function run(n, params, step) {
      const state={'参数 GB':0,'梯度 GB':0,'Adam GB':0,'单卡合计 GB':0};
      step(0,'列出三类常驻数据','先只计算一个数据并行成员的份额。',state);
      ['参数 GB','梯度 GB','Adam GB'].forEach((key,i)=>{
        const split=n>=3-i;
        state[key]=params*[2,2,12][i]/(split?4:1);
        state['单卡合计 GB']+=state[key];
        step(i+1,'计入 '+key,split?'此项四张卡均分。':'此项每张卡都有完整副本。',state);
      });
      const used=state['单卡合计 GB'];
      return used>24?'超过预算':used===24?'刚好用尽':'低于预算';
    }
  },
  pages: {
    series: "L5",
    name: "KV 分页",
    question: "六个物理页能容下两个序列的 24 个 token 吗？",
    options: [
      "A 先占 8 个 token",
      "A 先占 9 个 token"
    ],
    control: {"label":"B 请求的 token 数","min":1,"max":17,"initial":15},
    predict: "给 B 分配后，页池怎样？",
    answers: [
      "还有空页",
      "刚好无空页",
      "页数不足"
    ],
    hint: "每个序列单独向上取整；A 的尾页不能直接塞入 B。",
    boundary: "沿用内嵌实验的六页池和每页四个位置。请求整批准入，无前缀共享、释放和抢占。",
    code: [
      "free = 6",
      "allocate ceil(A / 4)",
      "need = ceil(B / 4)",
      "if need ≤ free: allocate B"
    ],
    run: function run(n, b, step) {
      const a=8+n, need=Math.ceil(b/4);
      const state={'A 页数':0,'B 页数':0,'空页':6,'已分配页内空位':0};
      step(0,'初始化页池',`A 和 B 共请求 ${a+b} 个位置。`,state);
      state['A 页数']=Math.ceil(a/4);
      state['空页']-=state['A 页数'];
      state['已分配页内空位']=state['A 页数']*4-a;
      step(1,'分配 A','尾页空位只留给 A 继续生成。',state);
      const fits=state['空页']>=need;
      step(2,'估算 B 的需求',`B 要 ${need} 个独立物理页。`,state);
      if (fits) {
        state['空页']-=need;
        state['B 页数']=need;
        state['已分配页内空位']+=need*4-b;
      }
      step(3,'检查准入',fits?'一次性分配 B 的全部页。':'不做部分分配，B 需要等待。',state);
      return !fits?'页数不足':state['空页']?'还有空页':'刚好无空页';
    }
  },
  ring: {
    series: "L6",
    name: "环形 AllReduce",
    question: "把 128 MiB 的梯度拆给更多卡，每卡发送量会减半吗？",
    options: [
      "只做 ReduceScatter",
      "完整 AllReduce"
    ],
    control: {"label":"环中 GPU 数","min":2,"max":8,"initial":4},
    predict: "每卡发送量相对原梯度是多少？",
    answers: [
      "更少",
      "相等",
      "更多"
    ],
    hint: "每轮发一片，每个阶段走卡数减一轮。",
    boundary: "理想单环，按等大分片估算，不计字节取整、协议头和拓扑。只算每卡发送量，不叠加接收量。",
    code: [
      "chunk = 128 / ranks",
      "send chunk for ranks−1 reduction rounds",
      "if allReduce: repeat for gather"
    ],
    run: function run(n, ranks, step) {
      const state={'每片 MiB':(128/ranks).toFixed(2),'已发片数':0,'每卡发送 MiB':0};
      step(0,'等分梯度','卡数越多，每片越小，但轮数也越多。',state);
      for (let phase=0;phase<=n;phase++) {
        state['已发片数']+=ranks-1;
        state['每卡发送 MiB']=(128*state['已发片数']/ranks).toFixed(2);
        step(phase+1,phase?'AllGather':'ReduceScatter',phase?'交换归约好的分片，拼回完整结果。':'每卡得到一片归约结果。',state);
      }
      return state['已发片数']>ranks?'更多':state['已发片数']===ranks?'相等':'更少';
    }
  }
};
if (typeof module !== 'undefined') module.exports = scenes;
else mountSystemsLab('gpu-systems', scenes);
