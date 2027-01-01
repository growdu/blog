'use strict';
// Sentinel 选举 —— 轨迹逻辑
module.exports = function run(n, votes, step) {
      const quorum = n?4:2;
      const state = {'下线报告':votes,'quorum':quorum,'所需选票':Math.max(3,quorum),'状态':'SDOWN'};
      step(0,'本地判定超时','一个节点的判断不足以直接提升副本。',state);
      if (votes>=quorum) state['状态']='ODOWN';
      step(1,'汇总下线报告',votes>=quorum?'达到客观下线阈值。':'没有达到 quorum。',state);
      if (votes<quorum) return '仅主观下线';
      const ok = votes>=state['所需选票'];
      state['状态']=ok?'取得授权':'等待选票';
      step(2,'检查选举授权','五个节点的多数是三个，quorum 更高时还须达到 quorum。',state);
      return ok?'可以切换':'客观下线但票不足';
    };
