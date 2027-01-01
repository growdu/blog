'use strict';
// HNSW 维度上限 —— 轨迹逻辑
module.exports = function run(n, dim, step) {
      const limit=n?4000:2000;
      const state={'列维度':dim,'元素区 B':'待算','索引上限':'待查','检查':'列类型通过'};
      step(0,'先检查列类型','两种类型在这个滑块范围内都允许建列。',state);
      state['元素区 B']=dim*(n?2:4);
      step(1,'核算元素区',n?'每个 half 元素占两字节。':'每个 float4 占四字节。',state);
      state['索引上限']=limit;
      state['检查']=dim>limit?'超过索引上限':'可以';
      step(2,'读取适配表','与所选类型的 HNSW 上限比较，等于上限也通过。',state);
      return state['检查'];
    };
