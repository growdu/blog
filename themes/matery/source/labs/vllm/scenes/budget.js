'use strict';
// 分块预填充 —— 轨迹逻辑
module.exports = function run(n, budget, step) {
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
    };
