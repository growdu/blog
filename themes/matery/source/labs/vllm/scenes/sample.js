'use strict';
// 采样与 top-k —— 轨迹逻辑
module.exports = function run(n, u, step) {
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
    };
