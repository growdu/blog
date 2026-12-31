'use strict';
// 分层任务配额 —— 轨迹逻辑
module.exports = function run(n, current, step) {
      const parent=current+(n?3:1);
      const state={'子组 / 5':current,'父组 / 7':parent,'创建':'尚未开始'};
      step(0,'读取当前计数','父组包含兄弟组已有的任务。',state);
      state['子组 / 5']++;
      step(0,'子组试记一笔','恰好达到上限仍允许。',state);
      const childOK=state['子组 / 5']<=5;
      if (childOK) {
        state['父组 / 7']++;
        step(1,'检查父组','还要计入整棵子树。',state);
      }
      const ok=childOK && state['父组 / 7']<=7;
      if (!ok) { state['子组 / 5']=current; state['父组 / 7']=parent; }
      state['创建']=ok?'成功':childOK?'父组超限':'子组超限';
      step(ok?3:2,ok?'保留记账':'撤销记账',ok?'新增一个任务。':'返回 EAGAIN，原计数不变。',state);
      return state['创建'];
    };
