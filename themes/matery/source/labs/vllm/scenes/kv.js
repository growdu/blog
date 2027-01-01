'use strict';
// KV 块预算 —— 轨迹逻辑
module.exports = function run(n, pool, step) {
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
    };
