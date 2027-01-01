'use strict';
// 反向图与梯度累加 —— 轨迹逻辑
module.exports = function run(n, x, step) {
      const state={'前向值':x*x+3*x,'尚欠梯度数':n===1?1:2,'本轮合计':0,'x.grad':n===2?5:'None'};
      step(0,'记录依赖',n===1?'detach 保留前向数值，但不向 x 连边。':'平方和线性项都依赖 x。',state);
      state['本轮合计']=2*x;
      state['尚欠梯度数']--;
      step(1,'平方项返回','上游传来的 1 乘以局部导数 2x。',state);
      if (n!==1) {
        state['本轮合计']+=3;
        state['尚欠梯度数']--;
        step(2,'线性项返回','两条边贡献相加，不能用后到的值覆盖先到的值。',state);
      }
      state['x.grad']=(n===2?5:0)+state['本轮合计'];
      step(3,'写入叶节点','依赖收齐后，已有梯度仍会保留并参与累加。',state);
      const grad=state['x.grad'];
      return grad<0?'负':grad>0?'正':'零';
    };
