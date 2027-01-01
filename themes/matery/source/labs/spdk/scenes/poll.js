'use strict';
// 消息批次 —— 轨迹逻辑
module.exports = function run(n, queued, step) {
      const batch=n?4:8;
      const state={'轮次':0,'本批消息编号':'—','尚未执行':queued,'已处理':0};
      step(0,'消息已排入目标线程','发送方入队不等于回调已执行。',state);
      while (state['尚未执行']) {
        const take=Math.min(batch,state['尚未执行']);
        state['轮次']++; state['本批消息编号']=`${state['已处理']+1} 至 ${state['已处理']+take}`;
        step(1,'取出本轮消息',`本次最多处理 ${batch} 条。`,state);
        state['已处理']+=take; state['尚未执行']-=take;
        step(2,'执行回调',`本轮完成 ${take} 条。`,state);
        step(3,'继续本轮 poller 调度',state['尚未执行']?'剩余消息需等下一轮。':'最后一条消息已处理。',state);
      }
      return state['轮次'];
    };
