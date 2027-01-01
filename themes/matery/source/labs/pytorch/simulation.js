'use strict';
// 由 tools/build-lab-scenes.cjs 从 scenes/ 聚合生成，请勿手改。
const scenes = {
  linear: {
    series: "L1",
    name: "Linear 前向",
    question: "权重形状是 [2,3]，为什么输入最后一维要是 3？",
    options: [
      "Linear(3,2)",
      "Linear(3,2, bias=False)"
    ],
    control: {"label":"输入向量长度","min":1,"max":5,"initial":3},
    predict: "输入为 [1,2,…] 时会得到什么？",
    answers: [
      "形状不匹配",
      "[4, 5]",
      "[3, 6]"
    ],
    hint: "每个输出取权重的一行与输入点乘，再选择是否加偏置。",
    boundary: "单样本，权重两行为 [1,1,0] 和 [0,0,2]，偏置为 [1,−1]，不模拟底层 kernel 选择。",
    code: [
      "X = [1,…,width]",
      "require width == W.size(1)",
      "Y = X @ W.T",
      "if bias: Y += b"
    ],
    run: function run(n, width, step) {
      const x=Array.from({length:width},(_,i)=>i+1), weights=[[1,1,0],[0,0,2]];
      const state={'输入':x.join(', '),'权重形状':'2 × 3','输出':'待算'};
      step(0,'构造输入','最后一维是每个样本的特征数。',state);
      const ok=width===weights[0].length;
      step(1,'检查收缩维',ok?'两行各消费三个特征。':'特征数不相等，不能做矩阵乘。',state);
      if (!ok) return '形状不匹配';
      const y=weights.map(row=>row.reduce((sum,w,i)=>sum+w*x[i],0));
      state['输出']=`[${y.join(', ')}]`;
      step(2,'逐行点乘','输出特征数等于权重行数。',state);
      if (!n) state['输出']=`[${y[0]+1}, ${y[1]-1}]`;
      step(3,'处理偏置',n?'该层没有偏置。':'两个输出分别加 1 和 −1。',state);
      return state['输出'];
    }
  },
  broadcast: {
    series: "L2",
    name: "张量广播与步长",
    question: "给 [2,3] 张量加一个向量，需要把向量复制两份吗？",
    options: [
      "行向量 [1,n]",
      "列向量 [n,1]"
    ],
    control: {"label":"向量长度 n","min":1,"max":5,"initial":3},
    predict: "结果右下角会读向量存储中的哪个下标？",
    answers: [
      "0",
      "1",
      "2",
      "无法广播"
    ],
    hint: "从尾维对齐，长度 1 可扩展，扩展维的步长为 0。",
    boundary: "连续存储，起始偏移为 0，步长按元素计。只推演逻辑广播，不模拟 TensorIterator 后续的维度重排与合并。",
    code: [
      "B = contiguous(shape)",
      "for axis in [1,0]: check size or 1",
      "if size == 1: stride[axis] = 0",
      "offset = 1 * stride[0] + 2 * stride[1]"
    ],
    run: function run(n, length, step) {
      const target=[2,3], shape=n?[length,1]:[1,length], stride=[shape[1],1];
      const state={'B 形状':shape.join(' × '),'B 步长':stride,'读取下标':'待算'};
      step(0,'查看原始存储','B 只有一个向量的空间。',state);
      for (const axis of [1,0]) {
        const expand=shape[axis]===1, ok=expand || shape[axis]===target[axis];
        step(1,`对齐维度 ${axis}`,ok?'尺寸相等或允许扩展。':'两个不同的非单例尺寸不能对齐。',state);
        if (!ok) return '无法广播';
        if (expand) {
          stride[axis]=0;
          step(2,'将扩展维步长清零','沿此维移动不改变读取地址。',state);
        }
      }
      state['读取下标']=stride[0]+2*stride[1];
      step(3,'定位输出 [1,2] 对应的输入','用输出坐标乘以广播后的步长，再求和。',state);
      return String(state['读取下标']);
    }
  },
  backward: {
    series: "L3",
    name: "反向图与梯度累加",
    question: "对 y = x² + 3x 做反向，两条边的梯度如何汇合？",
    options: [
      "普通反向",
      "第二项用 x.detach()",
      "反向前 x.grad = 5"
    ],
    control: {"label":"叶张量 x","min":-5,"max":5,"initial":-2},
    predict: "backward 后 x.grad 的符号是什么？",
    answers: [
      "负",
      "零",
      "正"
    ],
    hint: "先把本轮到达叶节点的梯度相加，再累加进已有的 .grad。",
    boundary: "单个标量，输出梯度为 1。固定展示平方项先返回，不代表引擎的必然调度顺序。",
    code: [
      "y = square(x) + 3 * other",
      "pending += 2*x",
      "if connected: pending += 3",
      "x.grad += pending"
    ],
    run: function run(n, x, step) {
      const state={'前向值':x*x+3*x,'尚欠梯度数':n===1?1:2,'本轮合计':0,'x.grad':n===2?5:'None'};
      step(0,'记录依赖',n===1?'detach 保留前向数值，但不向 x 连边。':'平方和线性项都依赖 x。',state);
      state['本轮合计']=2*x;
      state['尚欠梯度数']--;
      step(1,'平方项返回','上游传来的 1 乘以局部导数 2x。',state);
      if (n!==1) {
        state['本轮合计']+=3;
        state['尚欠梯度数']--;
        step(2,'线性项返回','两条边贡献相加，不能用后到的值覆盖先到的值。',state);
      }
      state['x.grad']=(n===2?5:0)+state['本轮合计'];
      step(3,'写入叶节点','依赖收齐后，已有梯度仍会保留并参与累加。',state);
      const grad=state['x.grad'];
      return grad<0?'负':grad>0?'正':'零';
    }
  },
  version: {
    series: "L3",
    name: "view 版本检查",
    question: "前向结束后改动 view，为什么有时反向还能成功？",
    options: [
      "x²，改 view",
      "x²，改 clone",
      "3x，改 view"
    ],
    control: {"label":"no_grad 内原地更新次数","min":0,"max":4,"initial":1},
    predict: "反向会触发保存张量的版本错误吗？",
    answers: [
      "报错",
      "正常"
    ],
    hint: "只有反向需要取回保存张量时，才会检查它的版本。clone 不共享计数器。",
    boundary: "单元素叶张量 x 初值 2，view 为 x 的切片；每次在 no_grad 中加 1，排除叶张量原地写本身的限制。",
    code: [
      "save x if square",
      "target.add_(1); bump version",
      "if saved: check version",
      "return derivative"
    ],
    run: function run(n, updates, step) {
      const state={'x':2,'x 版本':0,'目标版本':0,'保存版本':n===2?'不保存':0,'反向':'尚未执行'};
      step(0,'完成前向',n===2?'线性项的导数是常数。':'平方项的导数需要前向时的 x。',state);
      for (let i=0;i<updates;i++) {
        state['目标版本']++;
        if (n!==1) { state.x++; state['x 版本']++; }
        step(1,'执行原地加法',n===1?'clone 写入自己的存储。':'view 与原张量共享版本。',state);
      }
      const error=n!==2 && state['保存版本']!==state['x 版本'];
      state['反向']=error?'版本不匹配':'可继续';
      step(2,'尝试取回保存值',error?'前向所需的值已被覆盖。':'没有失效的保存值。',state);
      if (error) return '报错';
      state['反向']='梯度 '+(n===2?3:2*state.x);
      step(3,'计算导数','线性项的梯度与输入当前值无关。',state);
      return '正常';
    }
  },
  allocator: {
    series: "L4",
    name: "显存块复用",
    question: "缓存里明明有 12 MiB，为什么还接不下 10 MiB 的申请？",
    options: [
      "两块相邻且可合并",
      "中间隔着活跃块",
      "8 MiB 块等跨流事件"
    ],
    control: {"label":"申请大小（MiB）","min":2,"max":14,"initial":10},
    predict: "能直接从当前缓存分配吗？",
    answers: [
      "命中缓存",
      "没有合适的块"
    ],
    hint: "先剔除尚不可复用的块，再看同段相邻块能否合并，最后找最小的足够大块。",
    boundary: "同池同分配流，两个空闲候选块为 4 和 8 MiB；假设允许拆分与合并。不模拟驱动申请、释放重试和尺寸取整，未命中不等于 OOM。",
    code: [
      "blocks = [4,8]",
      "exclude pending events",
      "merge adjacent free blocks",
      "choose smallest block ≥ request",
      "split and return remainder"
    ],
    run: function run(n, size, step) {
      let blocks=[4,8];
      const state={'候选块 MiB':blocks,'等事件 MiB':0,'取用块 MiB':'未选','新分配 MiB':0};
      step(0,'应用释放两块','张量不再使用与缓存块立刻可用是两件事。',state);
      if (n===2) state['等事件 MiB']=blocks.pop();
      step(1,'检查其他流',n===2?'事件完成之前不能重用这 8 MiB。':'没有未完成的跨流访问。',state);
      if (!n) blocks=[blocks[0]+blocks[1]];
      state['候选块 MiB']=blocks;
      step(2,'检查连续空间',n?'不能将两个候选块合并。':'同段相邻的两块合成 12 MiB。',state);
      const idx=blocks.findIndex(b=>b>=size);
      state['取用块 MiB']=idx<0?'无':blocks[idx];
      step(3,'尝试最佳匹配',idx<0?'需要另找空间，不能把零散空闲量相加。':'找到能满足请求的最小块。',state);
      if (idx<0) return '没有合适的块';
      blocks[idx]-=size;
      state['候选块 MiB']=blocks.filter(Boolean).join(',') || '无';
      state['新分配 MiB']=size;
      step(4,'归还余量','分配后剩余块仍可用于后续申请。',state);
      return '命中缓存';
    }
  },
  buckets: {
    series: "L5",
    name: "DDP 桶顺序",
    question: "第二个梯度桶先就绪，它能先发起归约吗？",
    options: [
      "桶 0 在第 3 ms 就绪",
      "桶 0 在第 6 ms 就绪"
    ],
    control: {"label":"桶 1 就绪时刻（ms）","min":1,"max":8,"initial":2},
    predict: "桶 1 会因桶序等待吗？",
    answers: [
      "等待",
      "不等待"
    ],
    hint: "就绪只是条件之一。各 rank 必须以一致的桶序发起集合通信。",
    boundary: "固定两个桶，各 rank 就绪时刻一致。只看主机发起，不计通信本身耗时；同一毫秒内先处理桶 0。",
    code: [
      "next = 0",
      "on ready(i): mark i",
      "while ready(next): launch(next++)"
    ],
    run: function run(n, ready, step) {
      const times=[n?6:3,ready], seen=[false,false];
      const state={'时刻 ms':0,'已就绪':'无','已发起':'无','桶 1 等待 ms':'待定'};
      let next=0;
      step(0,'约定桶序','所有 rank 从编号 0 开始。',state);
      for (const i of [0,1].sort((a,b)=>times[a]-times[b])) {
        state['时刻 ms']=times[i];
        seen[i]=true;
        state['已就绪']=seen.every(Boolean)?'0、1':String(i);
        step(1,`桶 ${i} 就绪`,i===next?'轮到这个桶发起归约。':'前面的桶还有梯度没到。',state);
        while (seen[next]) {
          state['已发起']=next?'0 → 1':'0';
          if (next===1) state['桶 1 等待 ms']=times[i]-ready;
          step(2,`发起桶 ${next} 的归约`,'接着检查下一个编号，不必等本次归约完成。',state);
          next++;
        }
      }
      return state['桶 1 等待 ms']?'等待':'不等待';
    }
  },
  fusion: {
    series: "L6",
    name: "逐点算子融合",
    question: "计算 relu(2x+1)，中间结果写回多少次？",
    options: [
      "三次独立发射",
      "只融合乘加",
      "三步融合"
    ],
    control: {"label":"FP32 张量元素数","min":64,"max":512,"step":64,"initial":256},
    predict: "全张量中间结果写回几次？",
    answers: [
      "0",
      "1",
      "2"
    ],
    hint: "每跨一次 kernel 边界，下一步就得重新读上一步写回的张量。",
    boundary: "假设给定融合方案合法，每个 kernel 读一个输入并写一个输出；常数在寄存器中。不模拟缓存、编译成本或 Inductor 实际打分。",
    code: [
      "partition [mul, add, relu]",
      "load N floats",
      "compute group; store N floats"
    ],
    run: function run(n, length, step) {
      const groups=[['乘','加','ReLU'],['乘加','ReLU'],['乘加与 ReLU']][n];
      const state={'发射次数':0,'累计读取 B':0,'累计写入 B':0,'中间写回次数':0};
      step(0,'划定 kernel 边界',groups.join(' → '),state);
      groups.forEach((op,i)=>{
        state['发射次数']++;
        state['累计读取 B']+=length*4;
        step(1,'读取输入',i?'读回上一次的中间量。':'读取原始张量。',state);
        state['累计写入 B']+=length*4;
        if (i+1<groups.length) state['中间写回次数']++;
        step(2,`执行${op}并写回`,i+1<groups.length?'下一个 kernel 还需要这个结果。':'本次写回是最终输出。',state);
      });
      return String(state['中间写回次数']);
    }
  }
};
if (typeof module !== 'undefined') module.exports = scenes;
else mountSystemsLab('pytorch', scenes);
