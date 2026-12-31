'use strict';
// 回收水位 —— 轨迹逻辑
module.exports = function run(n, free, step) {
      const mark=n?12:8;
      const state={'空闲页':free,'检查水位':mark,'通过检查':'待定','后台':n?'工作':'休眠'};
      step(0,'选择水位',n?'正在回收，检查是否达到停止条件。':'分配时检查是否需要唤醒后台。',state);
      state['通过检查']=free>mark?'是':'否';
      step(1,'比较可用页与水位','本例必须严格大于水位才算通过。',state);
      state['后台']=free>mark?'休眠':'工作';
      step(2,'更新后台状态','在两个水位之间，原先状态会影响结果。',state);
      return state['后台'];
    };
