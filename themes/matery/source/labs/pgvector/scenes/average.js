'use strict';
// 并行向量平均 —— 轨迹逻辑
module.exports = function run(n, b, step) {
      const a=n?3:1, left=[a,a,4*a], right=[b,5*b,0];
      const state={'A 状态':left,'B 状态':'待算','合并状态':'待算','最终均值':'待算'};
      step(0,'收集 A','第一项记录行数，后面是两维之和。',state);
      state['B 状态']=right;
      step(1,'收集 B','若直接平均两个局部均值，会恒得 [3,2]。',state);
      const merged=left.map((v,i)=>v+right[i]);
      state['合并状态']=merged;
      step(2,'执行合并函数','把计数也相加，保留每个分区的实际权重。',state);
      const [count,x,y]=merged;
      state['最终均值']=`[${(x/count).toFixed(3)}, ${(y/count).toFixed(3)}]`;
      step(3,'逐维除以总行数','两边行数一样时，直接平均才碰巧正确。',state);
      return x===3*count?'等于 3':x>3*count?'大于 3':'小于 3';
    };
