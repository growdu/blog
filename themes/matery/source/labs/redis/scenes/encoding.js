'use strict';
// Hash 编码转换 —— 轨迹逻辑
module.exports = function run(n, bytes, step) {
      const fields = 512+n, state = {'预计字段数':fields,'单值字节':bytes,'编码':'listpack'};
      step(0,'检查新增字段','更新已有字段和新增不同，这里一定多一对。',state);
      const long = bytes>64;
      step(1,'先看值长度',long?'超过 64 字节。':'恰好 64 字节也可用紧凑编码。',state);
      if (long || fields>512) state['编码']='hashtable';
      step(2,'判定最终编码',fields>512?'字段数已越界。':'数量未超限，结果由长度决定。',state);
      return state['编码'];
    };
