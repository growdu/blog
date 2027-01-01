'use strict';
// 选择率与扫描成本 —— 轨迹逻辑
module.exports = function run(n, percent, step) {
      const random=n?1.1:4;
      const state={'顺序成本':100,'估计访问页':'—','索引成本':'—','选择':'未定'};
      step(0,'先给全表扫描定价','本例无论命中几行，顺序扫描都读 100 页。',state);
      state['估计访问页']=percent;
      step(1,'由选择率估算页数','示例把每个命中行映射到不同的堆页。',state);
      const cost=3+percent*random;
      state['索引成本']=cost.toFixed(1);
      step(2,'加上索引启动成本',`3 + ${percent} × ${random}。`,state);
      state['选择']=cost<100?'索引扫描':'顺序扫描';
      step(3,'比较两条路径','调节滑块，观察估计变化在何处改变选择。',state);
      return state['选择'];
    };
