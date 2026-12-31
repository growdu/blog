'use strict';
// 写时复制 —— 轨迹逻辑
module.exports = function run(n, writes, step) {
      const state={'数据页总数':6,'已复制':0,'子任务改动':0,'父任务可见改动':0};
      step(0,'创建子任务',n?'CLONE_VM 让两个任务使用同一份地址空间。':'两份页表仍指向相同的六个物理页。',state);
      for (let page=0;page<writes;page++) {
        if (!n) {
          state['数据页总数']++; state['已复制']++;
          step(1,`第 ${page} 页写保护缺页`,'原页仍有其他映射，为子任务复制一页。',state);
        }
        state['子任务改动']++;
        if (n) state['父任务可见改动']++;
        step(2,`写第 ${page} 页`,n?'父任务看到相同改动。':'父任务仍读原页。',state);
      }
      step(3,'核对页数','总页数只统计不同的物理页。',state);
      return state['已复制'];
    };
