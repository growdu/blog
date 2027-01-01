'use strict';
// 平滑加权轮询 —— 轨迹逻辑
module.exports = function run(n, count, step) {
      const a=n===1?1:3,b=n===2?0:1;
      const state={'A 累计':0,'B 累计':0,'已分配':'—'};
      let order='';
      step(0,'初始化累计权重',b?'两台都在候选集合。':'B 不参与本轮计算。',state);
      for (let i=1;i<=count;i++) {
        state['A 累计']+=a; state['B 累计']+=b;
        step(1,`第 ${i} 个请求`,`本轮有效权重总和为 ${a+b}。`,state);
        const key=b && state['B 累计']>state['A 累计']?'B':'A';
        state[key+' 累计']-=a+b; state['已分配']=order+=key;
        step(2,'选中 '+key,'扣减后的累计值将留给下一次选择。',state);
      }
      return order.at(-1);
    };
