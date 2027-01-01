'use strict';
// RDB 与 AOF —— 轨迹逻辑
module.exports = function run(n, value, step) {
      const state = {'内存值':10,'已写 AOF':n?10:'关闭','已持久化值':10};
      step(0,'已有持久化基线','初始文件可以恢复出 10。',state);
      state['内存值']=11;
      step(1,'执行 SET','此时客户端读到的是内存里的新值。',state);
      if (n) {
        state['已写 AOF']=11;
        step(2,'写入操作系统缓存','write 返回不等于设备已经持久保存。',state);
        if (n!==2) {
          state['已持久化值']=11;
          step(3,'同步完成',n===1?'always 在本次回复前同步。':'后台同步已经覆盖这次写入。',state);
        }
      }
      state['内存值']=state['已持久化值'];
      if (n) state['已写 AOF']=state['内存值'];
      step(4,'收到回复后掉电，重启恢复',n?'只读取保留下来的 AOF 内容。':'上一次 RDB 之后没有新快照。',state);
      return String(state['内存值']);
    };
