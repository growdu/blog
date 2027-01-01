'use strict';
// 慢日志 —— 轨迹逻辑
module.exports = function run(n, limit, step) {
      const execution = n?1500:300, threshold = n===2?-1:limit;
      const state = {'总耗时 μs':5000,'传输 μs':5000-execution,'执行 μs':execution,'阈值 μs':threshold,'慢日志':'待定'};
      step(0,'分解耗时','两个客户端都等了 5 ms，但服务器忙碌的时间不同。',state);
      step(1,'读取阈值',n===2?'配置为 -1 时忽略滑块。':'只拿执行时间与阈值比较。',state);
      state['慢日志']=threshold>=0 && execution>=threshold?'记录':'不记录';
      step(2,'检查记录条件','查不到慢日志不能排除传输延迟。',state);
      return state['慢日志'];
    };
