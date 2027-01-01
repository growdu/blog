'use strict';
// 显存块复用 —— 轨迹逻辑
module.exports = function run(n, size, step) {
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
    };
