'use strict';
// 矩阵分块 —— 轨迹逻辑
module.exports = function run(n, t, step) {
      const state={'输出元素数':t*t,'全局读元素':0,'C[0,0]':0,'独立读取基线':12*t*t};
      step(0,'清零累加器','每个输出都需要跨越六个 k。',state);
      for (let base=0;base<6;base+=t) {
        state['全局读元素']+=2*t*t*(n?1:t);
        step(1,`读入 k = ${base} … ${base+t-1}`,n?'两个输入块各读一次。':'每个输出都读两条长度为 T 的向量。',state);
        for (let k=base;k<base+t;k++) state['C[0,0]']+=(k+1)**2;
        step(2,'乘加并保留部分和','分块只改变数据复用方式，乘加项没有减少。',state);
      }
      const ratio=state['独立读取基线']/state['全局读元素'];
      step(3,'比较同一输出区域',`独立读取的元素数是当前的 ${ratio} 倍。`,state);
      return ['不变','一半','三分之一'][ratio-1];
    };
