'use strict';
// 一位一次还是真排队 —— 轨迹逻辑
module.exports = function run(n, sends, step) {
      const state={'已发':0,'位图位':'未置','队列节点':0,'已投递':0,'屏蔽':n===2?'是':'否'};
      step(0,'挑队列','kill 用 PIDTYPE_TGID，信号落在线程组共享队列。',state);
      for (let i=1;i<=sends;i++) {
        state['已发']=i;
        if (n===1) {
          state['队列节点']++; state['位图位']='已置';
          step(2,`第 ${i} 次发送`,'实时信号不走 legacy_queue，每次都分配节点并置位。',state);
        } else if (i===1) {
          state['队列节点']=1; state['位图位']='已置';
          step(2,'第 1 次发送','位图里还没有这一位，分配节点并置位。',state);
        } else {
          step(1,`第 ${i} 次发送`,'legacy_queue 命中：普通信号且位图已置，直接丢掉。',state);
        }
      }
      if (n===2) {
        step(3,'回到用户态前那道门','待处理位图去掉屏蔽位后为空，TIF_SIGPENDING 不置位。',state);
        step(4,'next_signal 取号','x = *s &~ *m 为 0，被屏蔽的信号在这一层就被跳过。',state);
        return 0;
      }
      while (state['队列节点']>0) {
        state['队列节点']--; state['已投递']++;
        const last=state['队列节点']===0;
        if (last) state['位图位']='未置';
        step(last?5:4,`第 ${state['已投递']} 轮取信号`,last?'链表里没有同号节点了，sigdelset 清掉位图这一位。':'还有同号节点在排队，跳过 sigdelset，位图位留着。',state);
      }
      step(4,'队列已空','get_signal 取不到信号，直接返回用户态。',state);
      return state['已投递'];
    };
