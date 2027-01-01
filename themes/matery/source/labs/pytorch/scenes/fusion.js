'use strict';
// 逐点算子融合 —— 轨迹逻辑
module.exports = function run(n, length, step) {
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
    };
