'use strict';
// 环形 AllReduce —— 轨迹逻辑
module.exports = function run(n, ranks, step) {
      const state={'每片 MiB':(128/ranks).toFixed(2),'已发片数':0,'每卡发送 MiB':0};
      step(0,'等分梯度','卡数越多，每片越小，但轮数也越多。',state);
      for (let phase=0;phase<=n;phase++) {
        state['已发片数']+=ranks-1;
        state['每卡发送 MiB']=(128*state['已发片数']/ranks).toFixed(2);
        step(phase+1,phase?'AllGather':'ReduceScatter',phase?'交换归约好的分片，拼回完整结果。':'每卡得到一片归约结果。',state);
      }
      return state['已发片数']>ranks?'更多':state['已发片数']===ranks?'相等':'更少';
    };
