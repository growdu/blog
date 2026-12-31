'use strict';
// 多层进程号 —— 轨迹逻辑
module.exports = function run(n, level, step) {
      const nums=['4242','1','7'];
      const state={'查询方 level':n,'进程 level':level,'numbers[]':nums.slice(0,level+1).join(' / '),'槽位':'待定','返回值':'—'};
      step(0,'确定查询方',['查询方在第 0 层 pid namespace。','查询方在第 1 层 pid namespace。','查询方在第 2 层 pid namespace。'][n],state);
      if (n>level) {
        state['槽位']='无对应槽位';
        step(1,'比较层级','ns->level 大于 pid->level，numbers[] 里没有这一层。',state);
        state['返回值']='0';
        step(3,'返回 0','更内层的 pid namespace 里没有这个进程的槽位。',state);
        return '查不到';
      }
      state['槽位']='numbers['+n+']';
      step(1,'比较层级','ns->level 不超过 pid->level，可以索引。',state);
      state['槽位']='numbers['+n+'] = '+nums[n];
      step(2,'取出 upid','pid->numbers['+n+'] 记录着这一层的号。',state);
      state['返回值']=nums[n];
      step(3,'核对 upid->ns','upid->ns 与查询方是同一个 namespace，取出 nr。',state);
      return state['返回值'];
    };
