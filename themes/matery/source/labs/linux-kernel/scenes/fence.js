'use strict';
// GPU 作业依赖 —— 轨迹逻辑
module.exports = function run(n, now, step) {
      const ready=n?3:0;
      const state={'时间 ms':0,'作业':'已提交','完成 fence':'未触发'};
      step(0,'提交返回','用户态不必等到硬件跑完。',state);
      if (n) {
        state['时间 ms']=Math.min(ready,now); state['作业']='等依赖';
        step(1,'检查前序完成信号',now<ready?'前序尚未完成。':'到达依赖解除时刻。',state);
        if (now<ready) return state['作业'];
      }
      state['时间 ms']=ready; state['作业']='执行中';
      step(2,'下发到引擎',`还要运行 3 ms，预计 ${ready+3} ms 完成。`,state);
      const done=now>=ready+3;
      state['时间 ms']=now;
      if (done) { state['完成 fence']='已触发'; state['作业']='已完成'; }
      step(done?3:2,'检查完成信号',done?'硬件执行完毕，等待者可以继续。':'运行时间还不够。',state);
      return state['作业'];
    };
