'use strict';
// 提交环消费 —— 轨迹逻辑
module.exports = function run(n, queued, step) {
      const take=Math.min(4,queued);
      const state={'SQ head':0,'SQ tail':queued,'已提交 SQE':0,'enter 返回值':'—','等完成':'否'};
      step(0,'读 SQ 环','用户写 tail，内核从 head 开始消费。',state);
      if (n===1) {
        state['enter 返回值']=4;
        step(3,'唤醒 iou-sqp 线程','SQPOLL 模式不调 io_submit_sqes，只 wake_up。',state);
        step(3,'enter 立即返回 to_submit','SQ 环原样留给内核线程，head 没有前进。',state);
        return 0;
      }
      state['SQ head']=take; state['已提交 SQE']=take;
      step(1,'io_submit_sqes 消费','entries 取 to_submit 与环里个数的较小值。',state);
      state['enter 返回值']=take; state['等完成']=take===4?'是':'否';
      step(2,'比较返回值与 to_submit',take===4?'两者相等，继续往下走。':'不相等，直接跳到返回，不等完成。',state);
      if (take===4) step(4,'io_cqring_wait 等完成','CQ 环里至少攒够 min_complete 个才返回。',state);
      return take;
    };
