'use strict';
// 槽迁移 —— 轨迹逻辑
module.exports = function run(n, value, step) {
      const state = {'客户端槽表':'A','当前槽主':n===2?'B':'A','键所在节点':n?'B':'A','响应':'等待'};
      step(0,'按本地槽表发给 A','客户端还不知道这次迁移。',state);
      state['响应']=n===2?'MOVED':n?'ASK':'本地处理';
      step(n===2?1:2,'检查槽主与键位置',n===2?'A 已不负责该槽。':'迁移期间要看这个键是否仍在源节点。',state);
      if (n===2) state['客户端槽表']='B';
      step(3,'完成本次读取',n===1?'向 B 发送 ASKING，再重试 GET；保留槽表。':n?'更新映射后重试 B。':'A 直接返回数据。',state);
      return state['响应'];
    };
