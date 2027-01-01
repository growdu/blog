'use strict';
// 事件循环与定时器 —— 轨迹逻辑
module.exports = function run(n, arrival, step) {
      const state={'时刻 ms':0,'到期 ms':5,'连接':'未处理','超期 ms':0};
      step(0,'查看最早的定时器','决定这次最多等 5 ms。',state);
      state['时刻 ms']=Math.min(arrival,5);
      step(1,'epoll_wait 返回',arrival<=5?'取到了就绪连接。':'没有就绪事件，等待到期。',state);
      if (arrival<=5) {
        state['时刻 ms']+=n?4:1; state['连接']='已处理';
        step(2,'运行就绪回调','到期的定时器不会抢占回调。',state);
      }
      const early=state['时刻 ms']<5;
      state['时刻 ms']=Math.max(5,state['时刻 ms']); state['超期 ms']=state['时刻 ms']-5;
      step(3,'运行定时回调',early?'还有时间，下一轮等到定时器到期。':'完成当前事件处理后检查到期时间。',state);
      return state['超期 ms']?'延迟':'按时';
    };
