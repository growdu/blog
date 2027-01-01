'use strict';
// 并发测试排列 —— 轨迹逻辑
module.exports = function run(n, end, step) {
      const state={'行 1':'空闲','行 2':'空闲','等待边':'无'};
      step(0,'开始排列','两会话尚未执行更新。',state);
      for (let i=0;i<end;i++) {
        if (i===0) state['行 1']='A';
        if (i===1) state['行 2']='B';
        if (i===2) state['等待边']='A → B';
        if (i===3) {
          if (n) { state['行 2']='A'; state['等待边']='无'; }
          else state['等待边']='A → B → A';
        }
        step(i,['A 更新行 1','B 更新行 2','A 请求行 2',n?'B 提交':'B 请求行 1'][i],
          i<2?'目标行空闲。':i===2?'A 被 B 挡住，测试器仍能调度 B。':n?'释放行 2，A 继续。':'双方都依赖对方释放资源。',state);
      }
      return state['等待边']==='无'?'没有等待':end===3?'单向等待':'形成环';
    };
