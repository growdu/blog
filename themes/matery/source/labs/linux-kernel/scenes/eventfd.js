'use strict';
// eventfd 计数 —— 轨迹逻辑
module.exports = function run(n, writes, step) {
      const state={'计数':writes,'读出':'—','可读':writes?'是':'否'};
      step(0,'汇总写入','写入的值累加，不保存独立的消息。',state);
      if (!writes) {
        state['读出']='EAGAIN'; step(1,'不能立即读取','空计数且没有阻塞等待。',state);
        return '首次即 EAGAIN';
      }
      state['读出']=n?1:writes;
      step(2,'确定返回值',n?'取一个单位。':'一次取走全部计数。',state);
      state['计数']-=state['读出']; state['可读']=state['计数']?'是':'否';
      step(3,'更新就绪状态','只要计数大于零仍可读。',state);
      return state['计数']?'仍可读':'不再可读';
    };
