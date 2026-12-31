'use strict';
// 系统调用号分发 —— 轨迹逻辑
module.exports = function run(n, value, step) {
      const nr=n?0x40000000+value:value;
      const x64ok=nr<473;
      const x32ok=n!==2&&nr>=0x40000000&&nr-0x40000000<548;
      const inX64=value<=336||(value>=424&&value<=472);
      const inX32=inX64||(value>=512&&value<=547);
      const state={'号 nr':nr,'x64 范围':'—','x32 范围':'—','分发到':'—','regs->ax':'-ENOSYS（入口预置）'};
      step(0,'进入 do_syscall_64','入口汇编把号按 int 符号扩展后放进 rsi，当第二个参数传进来。',state);
      state['x64 范围']=x64ok?'通过':'不通过';
      step(1,'先按 x64 范围判断','NR_syscalls 是 473，号必须小于它。',state);
      if (x64ok) {
        state['分发到']='x64_sys_call'; state['regs->ax']=inX64?'由实现写回':'-ENOSYS（ni_syscall）';
        step(4,'交给 x64_sys_call 的 switch',inX64?'syscall_64.tbl 里有这一行，按号跳到对应实现。':'号在范围内，但 337~423 是空号，switch 的 default 落到 ni_syscall。',state);
        return 'x64_sys_call';
      }
      state['x32 范围']=x32ok?'通过':'不通过';
      step(2,'再按 x32 范围判断',n===2?'内核没编 x32 ABI，do_syscall_x32 直接返回 false。':'先减去 __X32_SYSCALL_BIT = 0x40000000，再和 548 比。',state);
      if (x32ok) {
        state['分发到']='x32_sys_call'; state['regs->ax']=inX32?'由实现写回':'-ENOSYS（ni_syscall）';
        step(4,'交给 x32_sys_call 的 switch',inX32?'syscalls_x32.h 里有这一行，按号跳转。':'这个号在 x32 表里是空号，default 落到 ni_syscall。',state);
        return 'x32_sys_call';
      }
      state['分发到']='不分发'; state['regs->ax']='-ENOSYS';
      step(3,'两个范围都不认','号不是 -1，所以直接改写 regs->ax。',state);
      return '直接写 -ENOSYS';
    };
