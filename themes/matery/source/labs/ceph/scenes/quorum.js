'use strict';
// MON 多数派 —— 轨迹逻辑
module.exports = function run(n, a, step) {
      const total=4+n,b=total-a,need=Math.floor(total/2)+1;
      const state={'总成员':total,'多数门槛':need,'A 票数':'—','B 票数':'—'};
      step(0,'读取同一版 MonMap','恰好半数不够。',state);
      state['A 票数']=a;
      step(1,'统计 A 侧',a>=need?'A 侧已有多数。':`还差 ${need-a} 票。`,state);
      state['B 票数']=b;
      step(2,'统计 B 侧',b>=need?'B 侧已有多数。':'B 侧没有多数。',state);
      return a>=need?'A':b>=need?'B':'都没有';
    };
