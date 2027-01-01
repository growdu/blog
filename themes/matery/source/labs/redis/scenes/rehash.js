'use strict';
// 渐进式 rehash —— 轨迹逻辑
module.exports = function run(n, count, step) {
      const hash = {A:4,B:3,C:1,D:2,E:7};
      const target = ['A','B','E'][n];
      const old = ['A','C','D','B'], next = Array(8).fill('·');
      let cursor = 0;
      const show = (line,what,why,result='未查找') => step(line,what,why,{
        '旧表 0–3':old.join(' '),'新表 0–7':next.join(' '),'游标':cursor,['查找 '+target]:result
      });
      show(0,'分配新表','哈希值不变，但掩码从 3 变成 7。A 的新桶号不再是 0。');
      while (cursor < count) {
        const key = old[cursor], dest = hash[key]&7;
        next[dest] = key;
        old[cursor++] = '·';
        show(1,`搬走 ${key}`,`旧桶 ${cursor-1} 已清空，${key} 现在位于新桶 ${dest}。`);
      }
      const idx = hash[target]&3;
      if (idx >= cursor) {
        const found = old[idx] === target;
        show(2,`检查旧桶 ${idx}`,found?'命中后不用再查新表。':'即使桶号相同也要比较键。',found?'旧表':'未命中');
        if (found) return '旧表';
      }
      const answer = next[hash[target]&7] === target ? '新表' : '都没有';
      show(3,'检查新表',idx < cursor?'旧桶已经迁走，直接按新掩码定位。':'旧表未命中，再查新桶。',answer);
      return answer;
    };
