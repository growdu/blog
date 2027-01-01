'use strict';
// 由 tools/build-lab-scenes.cjs 从 scenes/ 聚合生成，请勿手改。
const scenes = {
  poll: {
    series: "L2",
    name: "消息批次",
    question: "同一线程收到九条消息，第一次 poll 会把它们都跑完吗？",
    options: [
      "每轮最多 8 条",
      "每轮最多 4 条"
    ],
    control: {"label":"普通消息积压条数","min":1,"max":16,"initial":9},
    predict: "排在最后的消息在哪一轮被处理？",
    answers: [
      1,
      2,
      3,
      4
    ],
    hint: "普通消息一次只取一批，剩余消息等待下一次线程轮询。",
    boundary: "同一 spdk_thread，队列先进先出，不再入队，无 critical message，消息回调不会嵌套轮询。轮次不是时间单位。",
    code: [
      "remaining = queued",
      "take = min(batch, remaining)",
      "invoke callbacks; remaining -= take",
      "run pollers; return to reactor"
    ],
    run: function run(n, queued, step) {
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
    }
  },
  tracker: {
    series: "L3",
    name: "NVMe 请求槽",
    question: "设备写回了完成项，排队的请求就能拿到 tracker 吗？",
    options: [
      "尚未轮询 CQ",
      "已轮询全部完成项"
    ],
    control: {"label":"设备已完成的请求数","min":0,"max":4,"initial":2},
    predict: "第六个请求已经提交到 SQ 吗？",
    answers: [
      "已提交",
      "仍排队"
    ],
    hint: "硬件写 CQ 后还要软件消费完成项，回收的 tracker 才能供后续请求使用。",
    boundary: "同一个 PCIe qpair，四个 tracker、六次单命令读取。假设请求对象充足、无重试或拆分，回收后按序补交，补交的命令本轮不完成。",
    code: [
      "submit 1..4; queue 5,6",
      "device posts completions",
      "on poll: reclaim tracker",
      "if waiting: resubmit oldest"
    ],
    run: function run(n, completed, step) {
      const waiting=[5,6];
      const state={'已提交至':4,'等待队列':'5,6','空闲 tracker':0,'CQ 未消费':0};
      step(0,'占满请求槽','前四个命令拿走全部 tracker。',state);
      state['CQ 未消费']=completed;
      step(1,'检查设备进度',n?'接下来由线程轮询 CQ。':'软件没有消费完成项，槽位尚未回收。',state);
      while (n && state['CQ 未消费']) {
        state['CQ 未消费']--; state['空闲 tracker']++;
        step(2,'消费一个完成项','执行完成处理，回收一个槽位。',state);
        if (waiting.length) {
          state['已提交至']=waiting.shift(); state['等待队列']=waiting.join(',')||'空'; state['空闲 tracker']--;
          step(3,'补交队首请求','新命令立即占用刚回收的槽位。',state);
        }
      }
      return waiting.length?'仍排队':'已提交';
    }
  }
};
if (typeof module !== 'undefined') module.exports = scenes;
else mountSystemsLab('spdk', scenes);
