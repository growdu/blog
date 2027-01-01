'use strict';
// Linear 前向 —— 轨迹逻辑
module.exports = function run(n, width, step) {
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
    };
