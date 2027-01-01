'use strict';
// 由 tools/build-lab-scenes.cjs 从 scenes/ 聚合生成，请勿手改。
const scenes = {
  ring: {
    series: "L2",
    name: "ring 批量入队",
    question: "队列只剩三个名额，提交四个对象会接收几个？",
    options: [
      "enqueue_bulk",
      "enqueue_burst"
    ],
    control: {"label":"提交对象数","min":1,"max":6,"initial":4},
    predict: "这次入队成功几个？",
    answers: [
      0,
      1,
      2,
      3
    ],
    hint: "bulk 要么全收要么全退，burst 可以只收空位能容纳的部分。",
    boundary: "普通 8 槽 rte_ring，未启用精确容量，可用 7 槽，当前已有 4 个对象。单生产者，消费者不动，指针使用递增序号。",
    code: [
      "free = 7 - (prod_head - cons_tail)",
      "reserve all or min(free, count)",
      "copy at (head + i) & 7",
      "publish prod_tail = prod_head"
    ],
    run: function run(n, count, step) {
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
    }
  },
  tx: {
    series: "L7",
    name: "TX 所有权",
    question: "提交六个 mbuf，tx_burst 返回四个，哪些还归应用？",
    options: [
      "未发部分留待重试",
      "未发部分直接释放"
    ],
    control: {"label":"PMD 本次接收的包数","min":0,"max":6,"initial":4},
    predict: "应用最终保留几个待重试包？",
    answers: [
      0,
      1,
      2,
      3,
      4,
      5,
      6
    ],
    hint: "驱动接管已接受的前缀，应用只处理返回值之后的后缀。",
    boundary: "六个独立、单段、单引用 mbuf。只看一次调用返回到应用处置完毕，不假定硬件已送出或驱动已回收。",
    code: [
      "packets = [0..5]",
      "sent = rte_eth_tx_burst(packets)",
      "for i in [sent,6): retain or free"
    ],
    run: function run(n, sent, step) {
      const state={'应用持有':6,'交给 PMD':0,'应用释放':0,'应用持有编号':'0–5'};
      step(0,'准备一批包','调用前六个包都由应用管理。',state);
      state['交给 PMD']=sent; state['应用持有']-=sent;
      state['应用持有编号']=sent===6?'无':Array.from({length:6-sent},(_,i)=>sent+i).join(', ');
      step(1,'读取返回值',`PMD 接受了前 ${sent} 个包，不代表已经上网线。`,state);
      if (n) { state['应用释放']=state['应用持有']; state['应用持有']=0; state['应用持有编号']='无'; }
      step(2,'处理剩余部分',n?'只释放未被接收的包。':'保存后缀，下一轮再尝试发送。',state);
      return state['应用持有'];
    }
  }
};
if (typeof module !== 'undefined') module.exports = scenes;
else mountSystemsLab('dpdk', scenes);
