'use strict';
// ring 批量入队 —— 轨迹逻辑
module.exports = function run(n, count, step) {
      const state={cons_tail:2,prod_head:6,prod_tail:6,'写入槽':'—','可见对象':4};
      const free=7-(state.prod_head-state.cons_tail);
      step(0,'计算剩余容量',`仍能接纳 ${free} 个对象，不是四个。`,state);
      const accepted=n?Math.min(count,free):count<=free?count:0;
      const start=state.prod_head;
      state.prod_head+=accepted;
      step(1,'预留生产者区间',accepted?'尚未发布，消费者仍只看见原有对象。':'放不下整批，预留失败。',state);
      if (accepted) {
        state['写入槽']=Array.from({length:accepted},(_,i)=>(start+i)&7).join(', ');
        step(2,'写入对象指针','数组下标绕回，逻辑序号继续增长。',state);
        state.prod_tail=state.prod_head; state['可见对象']=state.prod_tail-state.cons_tail;
        step(3,'发布新尾指针','消费者现在可以看到新增对象。',state);
      }
      return accepted;
    };
