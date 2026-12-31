'use strict';
// 中断后半段交给谁 —— 轨迹逻辑
module.exports = function run(n, sleeps, step) {
      const state={'上下文':'硬中断','抢占计数':'HARDIRQ','剩余睡眠':sleeps,'结果':'handler 运行中'};
      step(0,'进入硬中断上下文','入口先把抢占计数加上 HARDIRQ_OFFSET。',state);
      step(1,'调用 action->handler','handler 运行时中断是关着的，开了会 WARN。',state);
      if (!n) {
        state['结果']=sleeps?'非法：这里不能睡':'就地做完';
        step(1,'在 handler 里做重活儿',sleeps?'抢占计数非零，睡眠会触发 scheduling while atomic。':'不睡眠就能在这里做完。',state);
        state['上下文']='被打断的代码';
        step(2,'返回 IRQ_HANDLED','没有后续动作，中断直接返回。',state);
      } else if (n===1) {
        state['结果']='已置 pending 位';
        step(4,'handler 里 raise_softirq_irqoff(NET_RX)','只往 per-CPU pending 位图置一位。',state);
        state['结果']='不唤醒 ksoftirqd';
        step(5,'检查 in_interrupt()','在中断里，什么都不做，等退出时统一处理。',state);
        state['上下文']='软中断'; state['抢占计数']='SOFTIRQ';
        state['结果']=sleeps?'非法：这里不能睡':'退出中断时跑完';
        step(6,'退出中断时跑 NET_RX','抢占计数换成 SOFTIRQ_OFFSET，仍然不能睡。',state);
      } else {
        state['结果']='已唤醒 irq 线程';
        step(3,'返回 IRQ_WAKE_THREAD','__irq_wake_thread 置 IRQTF_RUNTHREAD 并唤醒线程。',state);
        state['上下文']='irq 线程'; state['抢占计数']='0';
        step(7,'线程被调度上来','irq/N-name 是普通内核线程，跑在进程上下文。',state);
        state['剩余睡眠']=0; state['结果']='交给 irq 线程，能睡';
        step(7,'执行 action->thread_fn','需要等慢总线时可以直接睡眠。',state);
      }
      return state['结果'];
    };
