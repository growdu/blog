'use strict';
// HOT 更新 —— 轨迹逻辑
module.exports = function run(n, free, step) {
      const state = {'原页空间':free,'旧元组 t_ctid':'(7,1)','新版本':'无','索引入口':'(7,1)'};
      step(0,'从唯一的索引入口开始','读者先定位到第 7 页的第 1 个行指针。',state);
      const same = free>=96, tid = same?'(7,2)':'(8,1)';
      state['新版本']=tid;
      if (same) state['原页空间']-=96;
      step(1,'为新版本选择位置',same?'旧页容得下新版本。':'这里假设改放到第 8 页。',state);
      const hot = same && !n;
      state['旧元组 t_ctid']=tid;
      step(2,hot?'建立 HOT 链':'普通更新','普通更新也可设置 t_ctid。不能只凭这个指针判断 HOT。',state);
      if (!hot) state['索引入口']+='、'+tid;
      step(3,'检查索引维护',hot?'原入口仍可沿页内 HOT 链找到新版本。':'为新版本建索引项，旧入口稍后清理。',state);
      return hot?'不需要':'需要';
    };
