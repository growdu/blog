'use strict';
// NVMe 请求槽 —— 轨迹逻辑
module.exports = function run(n, completed, step) {
      const waiting=[5,6];
      const state={'已提交至':4,'等待队列':'5,6','空闲 tracker':0,'CQ 未消费':0};
      step(0,'占满请求槽','前四个命令拿走全部 tracker。',state);
      state['CQ 未消费']=completed;
      step(1,'检查设备进度',n?'接下来由线程轮询 CQ。':'软件没有消费完成项，槽位尚未回收。',state);
      while (n && state['CQ 未消费']) {
        state['CQ 未消费']--; state['空闲 tracker']++;
        step(2,'消费一个完成项','执行完成处理，回收一个槽位。',state);
        if (waiting.length) {
          state['已提交至']=waiting.shift(); state['等待队列']=waiting.join(',')||'空'; state['空闲 tracker']--;
          step(3,'补交队首请求','新命令立即占用刚回收的槽位。',state);
        }
      }
      return waiting.length?'仍排队':'已提交';
    };
