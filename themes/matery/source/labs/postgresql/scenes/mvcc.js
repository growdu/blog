'use strict';
// MVCC 与隔离级别 —— 轨迹逻辑
module.exports = function run(n, value, step) {
      const state = {'旧版 100':'xmax=42','新版 120':'xmin=42','事务 42':'进行中','读快照':'未取得','查询结果':'—'};
      step(0,'写事务生成新元组','旧版仍在，更新者尚未提交。',state);
      state['读快照']='S1 · 包含活跃 42'; state['查询结果']=100;
      step(1,'读事务第一次查询','在 S1 看来，新版插入和旧版删除都尚未生效。',state);
      const committed = n!==2, reuse = n===1;
      state['事务 42']=committed?'已提交':'已回滚';state['查询结果']='—';
      step(2,'写事务结束','已经取得的 S1 不会随事务状态自动更新。',state);
      if (!reuse) state['读快照']='S2 · 无活跃 42';
      step(3,'决定是否换快照',reuse?'可重复读沿用事务快照。':'读已提交在新语句开始时重新取快照。',state);
      state['查询结果']=committed && !reuse?120:100;
      step(4,'第二次 SELECT',!committed?'回滚版本对新快照也不可见。':reuse?'42 对 S1 而言仍在进行中。':'新快照看见已经提交的 120。',state);
      return String(state['查询结果']);
    };
