'use strict';
// 脏页回写 —— 轨迹逻辑
module.exports = function run(n, count, step) {
      const state={'缓存中新页':4,'待写页':4,'持久化新页':0};
      step(0,'write 返回','现在读缓存能看到四页新数据。',state);
      state['待写页']-=count; state['持久化新页']+=count;
      step(1,'后台推进回写',`还有 ${4-count} 页未完成。`,state);
      if (n) {
        state['持久化新页']+=state['待写页']; state['待写页']=0;
        step(2,'fsync 成功返回','设备已确认剩余数据持久化。',state);
      }
      state['缓存中新页']=0; state['待写页']=0;
      step(3,'断电后重启','缓存内容丢失，从设备重新读取。',state);
      return state['持久化新页'];
    };
