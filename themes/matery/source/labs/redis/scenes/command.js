'use strict';
// 命令执行 —— 轨迹逻辑
module.exports = function run(n, value, step) {
      const state = {'请求':n===1?'INCR':'INCR hits','hits':n===3?'abc':7,'dirty 增量':0};
      step(0,'找到命令实现','查到命令不等于已经修改键。',state);
      for (const [i,name] of ['参数检查','权限检查','整数解析'].entries()) {
        const fail = n===i+1;
        step(i+1,name,fail?['缺少键名。','此用户不能执行 INCR。','abc 不是整数。'][i]:'通过，进入下一步。',state);
        if (fail) return name;
      }
      state.hits++; state['dirty 增量']++;
      step(4,'写入计数器','键发生变化，可进入后续传播处理。',state);
      return '写入成功';
    };
