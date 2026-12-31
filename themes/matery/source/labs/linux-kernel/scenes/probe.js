'use strict';
// 延迟探测 —— 轨迹逻辑
module.exports = function run(n, rounds, step) {
      const state={'轮次':0,'返回值':'—','绑定状态':'匹配成功'};
      step(0,'总线完成匹配','匹配只选出候选驱动。',state);
      for (let i=1;i<=rounds;i++) {
        const defer=n!==2 && i<(n?4:2);
        state['轮次']=i; state['返回值']=defer?'-EPROBE_DEFER':n===2?'-ENODEV':0;
        step(1,'调用 probe',defer?'所需资源还没注册。':n===2?'驱动不接受该设备。':'资源已齐。',state);
        state['绑定状态']=defer?'等待重试':n===2?'探测失败':'已绑定';
        step(defer?2:3,state['绑定状态'],defer?'退出本次探测，等待后续触发。':'不再进入延迟队列。',state);
        if (!defer) break;
      }
      return state['绑定状态'];
    };
