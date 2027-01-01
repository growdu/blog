'use strict';
// 配置覆盖 —— 轨迹逻辑
module.exports = function run(n, value, step) {
      const state = {'来源':'默认值','端口':6379,'监听':'尚未开始'};
      step(0,'装载默认值','此时尚未绑定套接字。',state);
      Object.assign(state,{'来源':'配置文件','端口':6380});
      step(1,'读取 port 6380','先读配置文件，再处理命令行。',state);
      if (n) {
        const port = n===1 ? 6381 : 70000;
        state['来源'] = `--port ${port}`;
        if (port > 65535) {
          state['监听'] = '配置报错';
          step(2,'参数越界','启动失败，6380 也没有开始监听。',state);
          return '配置报错';
        }
        state['端口'] = port;
        step(2,'应用命令行参数','同一指令的后一次赋值生效。',state);
      }
      state['监听'] = `:${state['端口']}`;
      step(3,'开始监听','现在才能用对应的端口连接。',state);
      return String(state['端口']);
    };
