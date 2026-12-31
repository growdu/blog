'use strict';
// 寻找 PID 1 的程序 —— 轨迹逻辑
module.exports = function run(n, missing, step) {
      const paths=['/sbin/init','/etc/init','/bin/init','/bin/sh'].slice(0,n?1:4);
      const state={'PID':1,'待试程序':paths.join(' → '),'结果':'尚未执行'};
      step(0,'内核准备交给用户态',n?'命令行只指定了一个程序。':'逐个尝试默认路径。',state);
      for (const [i,path] of paths.entries()) {
        state['待试程序']=path;
        state['结果']=i<missing?'不可执行':'已装入';
        step(1,'尝试 '+path,'成功会替换当前任务的程序映像，PID 不变。',state);
        if (i>=missing) { step(2,'进入用户态','不再尝试后面的程序。',state); return path; }
      }
      state['结果']='panic';
      step(3,'启动中止','允许尝试的路径都失败了。',state);
      return 'panic';
    };
