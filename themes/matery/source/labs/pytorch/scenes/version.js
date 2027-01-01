'use strict';
// view 版本检查 —— 轨迹逻辑
module.exports = function run(n, updates, step) {
      const state={'x':2,'x 版本':0,'目标版本':0,'保存版本':n===2?'不保存':0,'反向':'尚未执行'};
      step(0,'完成前向',n===2?'线性项的导数是常数。':'平方项的导数需要前向时的 x。',state);
      for (let i=0;i<updates;i++) {
        state['目标版本']++;
        if (n!==1) { state.x++; state['x 版本']++; }
        step(1,'执行原地加法',n===1?'clone 写入自己的存储。':'view 与原张量共享版本。',state);
      }
      const error=n!==2 && state['保存版本']!==state['x 版本'];
      state['反向']=error?'版本不匹配':'可继续';
      step(2,'尝试取回保存值',error?'前向所需的值已被覆盖。':'没有失效的保存值。',state);
      if (error) return '报错';
      state['反向']='梯度 '+(n===2?3:2*state.x);
      step(3,'计算导数','线性项的梯度与输入当前值无关。',state);
      return '正常';
    };
