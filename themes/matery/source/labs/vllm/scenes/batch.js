'use strict';
// 连续批处理 —— 轨迹逻辑
module.exports = function run(n, a, step) {
      const queue=['A','B','C'], left={A:a,B:2,C:3};
      let active=[], round=0, firstC=0;
      const snapshot=(line,title,reason)=>step(line,title,reason,{'轮次':round,'运行':active.join('、')||'无','等待':queue.join('、')||'无','剩余 A/B/C':Object.values(left).join(' / '),'C 首轮':firstC||'尚未开始'});
      snapshot(0,'准备三个请求','开始时只有两个可用槽位。');
      while (queue.length || active.length) {
        round++;
        if (n || !active.length) while (queue.length && active.length<2) active.push(queue.shift());
        if (active.includes('C') && !firstC) firstC=round;
        snapshot(1,'确定本轮成员',n?'允许替换已完成的请求。':'上一批全部退出才组新批。');
        for (const id of active) left[id]--;
        snapshot(2,'执行一轮解码','每个运行中的序列各走一步。');
        if (active.some(id=>!left[id])) {
          active=active.filter(id=>left[id]);
          snapshot(3,'回收完成请求的槽位','下一轮才能使用刚空出的槽位。');
        }
      }
      return firstC<=a?'能':'不能';
    };
