'use strict';
// 级联删除 —— 轨迹逻辑
module.exports = function run(n, depth, step) {
      const plan=['t','idx'];
      const state={'待删':plan.join('、'),'仍存在':depth+2,'结果':'检查中'};
      step(0,'找到自动依赖','idx 不能独立于 t 存在。',state);
      for (let i=1;i<=depth;i++) {
        plan.push('v'+i); state['待删']=plan.join('、');
        step(1,`发现 v${i}`,`它引用 ${i===1?'t':'v'+(i-1)}，也在影响范围内。`,state);
      }
      const reject=!n && depth>0;
      if (!reject) state['仍存在']=0;
      state['结果']=reject?'全保留':'全部删除';
      step(reject?2:3,reject?'依赖检查失败':'执行删除',reject?'没有先删掉索引再报错。':'待删列表包含所有依赖对象，一并移除。',state);
      return state['结果'];
    };
