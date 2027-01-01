'use strict';
// 行锁与等待 —— 轨迹逻辑
module.exports = function run(n, value, step) {
      const state = {'A':'持有排他行锁','B':'未开始','锁的持有者':'A'};
      step(0,'A 锁住目标行','A 还没有结束事务。',state);
      state.B=n?'请求行锁':'读到一行';
      step(1,'B 访问同一行',n?'锁模式冲突。':'按快照读取，不等待这把行锁。',state);
      if (n) {
        state.B=['','等待','立即报错','跳过此行'][n];
        step(2,'处理锁冲突','NOWAIT 不排队，SKIP LOCKED 不返回这行。',state);
      }
      const answer = state.B;
      state.A='已提交'; state['锁的持有者']=n===1?'B':'无';
      if (n===1) state.B='获得锁，读到一行';
      step(3,'A 释放锁','只有等待中的 B 会继续这次锁请求。',state);
      return answer;
    };
