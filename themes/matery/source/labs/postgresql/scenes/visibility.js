'use strict';
// 索引与回表 —— 轨迹逻辑
module.exports = function run(n, visible, step) {
      const state = {'扫描':n?'Index Scan':'Index Only Scan','堆页':'—','VM 位':'—','回表次数':0};
      step(0,'核对输出列',n?'索引给不出全部字段。':'索引能提供所有字段，接下来还要判断可见性。',state);
      for (let i=0;i<4;i++) {
        state['堆页']=i; state['VM 位']=n?'不检查':Number(i<visible);
        const skip = !n && i<visible;
        if (!skip) state['回表次数']++;
        step(skip?2:3,skip?'直接读索引':'访问堆元组',n?'从堆中取缺少的列。':skip?'整页可见，可略过堆访问。':'VM 位没置上不表示不可见，要去堆里核实。',state);
      }
      return state['回表次数'];
    };
