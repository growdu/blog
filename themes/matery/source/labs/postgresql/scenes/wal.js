'use strict';
// WAL 崩溃恢复 —— 轨迹逻辑
module.exports = function run(n, value, step) {
      const state = {'持久 WAL 末端':10,'磁盘页 LSN':10,'提交记录':'无','查询':'—'};
      step(0,'从检查点开始','初始可见金额为 100。',state);
      state['持久 WAL 末端']=20;
      step(1,'更新日志先落盘','新版金额为 120。此时提交记录尚未持久化。',state);
      if (n===1 || n===3) {
        state['磁盘页 LSN']=20;
        step(2,'写回脏页','WAL 已先行落盘，未提交的物理变化也能写回数据文件。',state);
      }
      if (n>=2) {
        state['持久 WAL 末端']=30; state['提交记录']='已持久化';
        step(3,'持久化提交记录','提交不要求把对应数据页也同步刷出。',state);
      }
      const redo=state['磁盘页 LSN']<20;
      state['磁盘页 LSN']=20;
      step(4,'崩溃后重放 WAL',redo?'页落后，重做更新记录。':'页已覆盖更新记录，跳过这次重做。',state);
      state['查询']=state['持久 WAL 末端']>=30?120:100;
      step(5,'恢复完成，读取可见版本','没有持久提交记录时，即使物理新版存在也不可见。',state);
      return String(state['查询']);
    };
