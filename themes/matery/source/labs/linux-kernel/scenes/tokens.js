'use strict';
// 令牌不足时 —— 轨迹逻辑
module.exports = function run(n, idle, step) {
      const credit=Math.min(800,idle*100);
      const state={'令牌 B':credit,'等待 ms':0,'包':'刚到达'};
      step(0,'按时间补充令牌','超过桶容量的部分不会累积。',state);
      if (credit>=600) {
        state['令牌 B']-=600; state['包']='立即通过';
        step(1,'扣除包长','恰好够也能通过。',state);
      } else if (n) {
        state['包']='丢弃'; step(2,'执行超限动作','此处不保存待发包。',state);
      } else {
        state['包']='排队等待'; step(3,'先留在队列里',`缺少 ${600-credit} B。`,state);
        state['等待 ms']=(600-credit)/100; state['令牌 B']=0; state['包']='已发送';
        step(3,'补足后发送','新令牌和原余额刚好付清包长。',state);
        return '排队等待';
      }
      return state['包'];
    };
