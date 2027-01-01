'use strict';
// 事件循环 —— 轨迹逻辑
module.exports = function run(n, cost, step) {
      const ready = [['A'],['A','B'],[]][n];
      let now = ready.length?0:5;
      const show = (line,title,why) => step(line,title,why,{'时间 ms':now,'本批待处理':ready.join('、')||'无','定时器到期 ms':5,'超期 ms':Math.max(0,now-5)});
      show(0,'轮询返回',ready.length?'有文件事件，立即处理。':'没有客户端就绪，等到定时器超时。');
      while (ready.length) {
        const client = ready.shift();
        now += client==='A'?cost:3;
        show(1,`处理 ${client}`,'到期的定时任务不会抢占正在运行的回调。');
      }
      if (now<5) { now=5; show(2,'下一轮等待','这一轮定时器还未到期。'); }
      show(3,'运行定时任务',`实际开始时间比目标晚 ${now-5} ms。`);
      return now>5?'延迟':'按时';
    };
