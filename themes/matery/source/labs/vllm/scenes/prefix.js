'use strict';
// 前缀缓存 —— 轨迹逻辑
module.exports = function run(n, length, step) {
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
    };
