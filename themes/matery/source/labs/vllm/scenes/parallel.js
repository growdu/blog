'use strict';
// TP 头切分 —— 轨迹逻辑
module.exports = function run(n, tp, step) {
      const kv=n?2:8, state={'TP':tp,'本地查询头':'待算','本地 KV 头':'待算','全组 KV 头副本总数':'待算'};
      step(0,'检查查询头',`32 个头要分给 ${tp} 个 rank。`,state);
      if (32%tp) {
        state['本地查询头']='无法整分';
        step(0,'停止初始化','该并行度不满足查询头约束。',state);
        return '不能等分';
      }
      state['本地查询头']=32/tp;
      const replicate=kv<tp;
      step(replicate?2:1,'选择 KV 分布',replicate?`每个 KV 头供 ${tp/kv} 个 rank 使用。`:'各 rank 领取不同 KV 头。',state);
      state['本地 KV 头']=Math.max(1,kv/tp);
      state['全组 KV 头副本总数']=state['本地 KV 头']*tp;
      step(3,'汇总物理份数','查询头继续减少时，本地 KV 头数可能已到下限。',state);
      return replicate?'复制 KV 头':'均分';
    };
