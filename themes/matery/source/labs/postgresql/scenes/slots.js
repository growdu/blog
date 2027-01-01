'use strict';
// 连接槽位 —— 轨迹逻辑
module.exports = function run(n, free, step) {
      const reserve = [5,3,0][n];
      const state = {'空闲槽':free,'须留给其他角色':'待定','新连接':'等待'};
      step(0,'检查可用名额','已有连接占据的槽不参与这次分配。',state);
      state['须留给其他角色']=reserve;
      step(1,'按角色计算门槛',`分配后至少还要剩 ${reserve} 个。`,state);
      const ok = free>reserve;
      if (ok) state['空闲槽']--;
      state['新连接']=ok?'接受':'拒绝';
      step(2,'决定是否分配',ok?'新会话占用一个槽。':free?'空闲槽已在保留范围内。':'没有剩余槽位。',state);
      return state['新连接'];
    };
