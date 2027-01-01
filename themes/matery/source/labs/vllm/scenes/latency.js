'use strict';
// 首 token 与解码延迟 —— 轨迹逻辑
module.exports = function run(n, length, step) {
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
    };
