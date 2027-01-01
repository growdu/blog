'use strict';
// 缓冲区时钟扫描 —— 轨迹逻辑
module.exports = function run(n, usage, step) {
      const slots = ['A','B','C'], counts = [usage,0,1];
      const pinned = slots.map(k=>n===2 || (n===0 && k==='B'));
      let skipped = 0;
      for (let i=0;;i=(i+1)%3) {
        const show = (line,title,reason) => step(line,title,reason,{
          '指针':slots[i], ...Object.fromEntries(slots.map((s,j)=>[s,`${pinned[j]?'固定':'空闲'} · ${counts[j]}`]))
        });
        show(0,`检查 ${slots[i]}`,'页面旁的数字是 usage_count。');
        if (pinned[i]) {
          skipped++;
          show(1,'跳过已固定页',skipped===3?'完整一圈都被固定，没有可用缓冲区。':'不能替换，也不递减使用计数。');
          if (skipped===3) return '没有可用缓冲区';
        } else if (counts[i]) {
          skipped=0;
          counts[i]--;
          show(2,'消耗一次使用计数','即使刚减到零，也要等指针下次走到这里。');
        } else {
          show(3,`选中 ${slots[i]}`,'这里只选候选页，不代表新数据已经读入。');
          return slots[i];
        }
      }
    };
