'use strict';
// KNN 下界 —— 轨迹逻辑
module.exports = function run(n, near, step) {
      const estimate=n?(near+14)/2:near;
      const state={'当前最近点':5,'子树估计距离':'待算','访问子树':'待定','全扫最近点':'待算'};
      step(0,'先找到一个候选','要提前停止，须能排除所有更近的点。',state);
      state['子树估计距离']=estimate;
      step(1,'估计未访问子树',n?'质心是两点的均值。':'区间完全在查询点右边，最近端点给出下界。',state);
      const visit=estimate<=state['当前最近点'];
      state['访问子树']=visit?'是':'否';
      if (visit) state['当前最近点']=Math.min(5,near,14);
      step(2,'根据估计决定是否继续',visit?'这个区域仍可能改写结果。':'估计已比当前候选远，提前停止。',state);
      state['全扫最近点']=Math.min(5,near,14);
      step(3,'用全扫核对','即使某次猜对了，也不能证明估计总是合法下界。',state);
      return state['当前最近点']>state['全扫最近点']?'会':'不会';
    };
