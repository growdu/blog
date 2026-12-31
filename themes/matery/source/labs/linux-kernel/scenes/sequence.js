'use strict';
// 序号锁读快照 —— 轨迹逻辑
module.exports = function run(n, writes, step) {
      const state={'起始序号':2,'当前序号':2,'内存 (x,y)':'0,0','读到 (x,y)':'0,—'};
      step(0,'先取 x','序号为偶数，可以开始读取。',state);
      function update() {
        state['当前序号']+=2*writes; state['内存 (x,y)']=`${writes},${writes}`;
        step(1,'写者完成更新',`每轮写入使序号增加 2，共 ${writes} 轮。`,state);
      }
      if (!n) update();
      state['读到 (x,y)']=`0,${n?0:writes}`;
      step(2,'再取 y','两个字段不是一次原子读取。',state);
      const retry=state['当前序号']!==state['起始序号'];
      step(3,'核对序号',retry?'序号变了，丢弃整份结果。':'本次读取未被写者打断。',state);
      if (n) update();
      return retry?'重读':'接受';
    };
