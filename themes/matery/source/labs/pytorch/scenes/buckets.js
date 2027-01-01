'use strict';
// DDP 桶顺序 —— 轨迹逻辑
module.exports = function run(n, ready, step) {
      const times=[n?6:3,ready], seen=[false,false];
      const state={'时刻 ms':0,'已就绪':'无','已发起':'无','桶 1 等待 ms':'待定'};
      let next=0;
      step(0,'约定桶序','所有 rank 从编号 0 开始。',state);
      for (const i of [0,1].sort((a,b)=>times[a]-times[b])) {
        state['时刻 ms']=times[i];
        seen[i]=true;
        state['已就绪']=seen.every(Boolean)?'0、1':String(i);
        step(1,`桶 ${i} 就绪`,i===next?'轮到这个桶发起归约。':'前面的桶还有梯度没到。',state);
        while (seen[next]) {
          state['已发起']=next?'0 → 1':'0';
          if (next===1) state['桶 1 等待 ms']=times[i]-ready;
          step(2,`发起桶 ${next} 的归约`,'接着检查下一个编号，不必等本次归约完成。',state);
          next++;
        }
      }
      return state['桶 1 等待 ms']?'等待':'不等待';
    };
