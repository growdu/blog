'use strict';
// 上下文重置 —— 轨迹逻辑
module.exports = function run(n, rows, step) {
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
    };
