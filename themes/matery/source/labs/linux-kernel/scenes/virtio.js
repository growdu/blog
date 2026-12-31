'use strict';
// 要不要敲门铃 —— 轨迹逻辑
module.exports = function run(n, added, step) {
      const shadow=100, event=98, old=shadow-added, u16=v=>v&0xffff;
      const state={'本批新增':added,'影子索引':shadow,'已发布 avail->idx':old,
        '宿主约定':n===2?'avail_event=98':n===1?'used->flags=NO_NOTIFY':'used->flags=0','门铃':'待定'};
      step(0,'填好描述符与 ring[]','本批 '+added+' 个描述符已写进 avail->ring[]，virtio_wmb 之后才发布。',state);
      state['已发布 avail->idx']=shadow;
      step(1,'发布 avail->idx','宿主看到 idx 变成 '+shadow+' 时，ring[] 里的内容一定已经就绪。',state);
      step(2,'取出 old 与 new','old = '+shadow+' - '+added+' = '+old+'，new = '+shadow+'，num_added 清零。',state);
      let need;
      if (n===2) {
        need=u16(shadow-event-1)<u16(shadow-old);
        state['门铃']=need?'需要 kick':'不必 kick';
        step(3,'按事件索引判断','vring_need_event('+event+', '+shadow+', '+old+')：'+(need?'new 跨过了 avail_event。':'new 还没跨过 avail_event。'),state);
      } else {
        need=n===0;
        state['门铃']=need?'需要 kick':'不必 kick';
        step(4,'看宿主的抑制位',n===1?'used->flags 里 NO_NOTIFY 置位，这次不必通知宿主。':'used->flags 没有 NO_NOTIFY，宿主等着被叫醒。',state);
      }
      state['门铃']=need?'已写门铃':'未写门铃';
      step(need?5:6,need?'写门铃':'不写门铃',need?'vp_notify 往通知寄存器写队列号，宿主侧的等待者被唤醒。':'宿主下次自己来看 avail->idx，省下一次 MMIO 写。',state);
      return state['门铃'];
    };
