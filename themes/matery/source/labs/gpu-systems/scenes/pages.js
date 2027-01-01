'use strict';
// KV 分页 —— 轨迹逻辑
module.exports = function run(n, b, step) {
      const a=8+n, need=Math.ceil(b/4);
      const state={'A 页数':0,'B 页数':0,'空页':6,'已分配页内空位':0};
      step(0,'初始化页池',`A 和 B 共请求 ${a+b} 个位置。`,state);
      state['A 页数']=Math.ceil(a/4);
      state['空页']-=state['A 页数'];
      state['已分配页内空位']=state['A 页数']*4-a;
      step(1,'分配 A','尾页空位只留给 A 继续生成。',state);
      const fits=state['空页']>=need;
      step(2,'估算 B 的需求',`B 要 ${need} 个独立物理页。`,state);
      if (fits) {
        state['空页']-=need;
        state['B 页数']=need;
        state['已分配页内空位']+=need*4-b;
      }
      step(3,'检查准入',fits?'一次性分配 B 的全部页。':'不做部分分配，B 需要等待。',state);
      return !fits?'页数不足':state['空页']?'还有空页':'刚好无空页';
    };
