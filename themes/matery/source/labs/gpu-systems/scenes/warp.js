'use strict';
// warp 分支 —— 轨迹逻辑
module.exports = function run(n, count, step) {
      const state = {'重活线程':count,'warp 0 重 / 轻':'待分配','warp 1 重 / 轻':'待分配','路径总数':0};
      step(0,'按线程号分组','0–31 和 32–63 各组成一个 warp。',state);
      for (let w=0;w<2;w++) {
        let heavy=0;
        for (let lane=0;lane<32;lane++) if ((n ? lane*2+w : w*32+lane)<count) heavy++;
        state[`warp ${w} 重 / 轻`]=`${heavy} / ${32-heavy}`;
        step(1,`检查 warp ${w}`,n?'按 0、32、1、33 … 的顺序分配重活。':'从编号最小的线程开始连续分配。',state);
        const mixed=heavy>0 && heavy<32;
        state['路径总数']+=mixed?2:1;
        step(2,'统计非空路径',mixed?'两组 lane 各走一条路径。':'整个 warp 只走一条路径。',state);
      }
      return String(state['路径总数']-2);
    };
